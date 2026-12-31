"""Export four days of native-terrain UV fields as compact map rasters."""

import base64
from datetime import timedelta
from functools import partial
import struct
import zlib
from zoneinfo import ZoneInfo

import numpy as np
from scipy.spatial import cKDTree

from .daily import PEAK_DEFINITION, daily_cells, utc_instant
from .ensemble import member_ids, ensemble_metadata, required_members

RADIUS = 6371000.0


def mercator(latitude, longitude):
    return np.column_stack((RADIUS*np.deg2rad(longitude),
                            RADIUS*np.arcsinh(np.tan(np.deg2rad(latitude)))))


def raster_support(grid, bbox=(5.9, 45.75, 10.6, 47.85), width=360):
    """Nearest native cell within 3 km; preserve holes in sparse source grids."""
    w, s, e, n = bbox
    if not (32 <= width <= 2048 and -180 <= w < e <= 180 and -85 < s < n < 85):
        raise ValueError('Invalid raster bounds or width (32..2048)')
    (x0, y0), (x1, y1) = mercator([s, n], [w, e])
    height = max(1, round(width*(y1-y0)/(x1-x0)))
    x = x0+(np.arange(width)+.5)*(x1-x0)/width
    y = y1-(np.arange(height)+.5)*(y1-y0)/height
    xx, yy = np.meshgrid(x, y)
    tree = cKDTree(mercator(grid.latitude.values, grid.longitude.values))
    distance, indices = tree.query(np.column_stack((xx.ravel(), yy.ravel())))
    latitude = np.arctan(np.sinh(yy.ravel()/RADIUS))
    inside = distance*np.cos(latitude) <= 3000
    return indices, inside, dict(width=width, height=height, bounds=[[s,w],[n,e]])


def png_values(values):
    """RGBA PNG: red/green hold unsigned UVI*100; alpha zero means unavailable.

    UVI is truncated to 0.01 to preserve integer/category boundaries.
    No palette, gamma correction or lossy image conversion. Browser code decodes
    these numerical bytes before applying the common UV category colours.
    """
    values = np.asarray(values)
    finite = np.isfinite(values)
    if np.any(values[finite] < 0) or np.any(values[finite] > 655.35):
        raise ValueError('UVI outside lossless raster encoding range')
    encoded = np.floor(np.where(finite, values, 0)*100+1e-9).astype(np.uint16)
    rgba = np.zeros(values.shape+(4,), dtype=np.uint8)
    rgba[..., 0] = encoded >> 8
    rgba[..., 1] = encoded & 255
    rgba[..., 3] = np.where(finite, 255, 0)
    height, width = values.shape
    # The reversible PNG Up filter exploits similarity between adjacent map rows.
    # uint8 subtraction wraps modulo 256, as required by the PNG specification.
    filtered = rgba.copy()
    filtered[1:] = rgba[1:]-rgba[:-1]
    raw = b''.join(b'\2'+row.tobytes() for row in filtered)

    def chunk(kind, content):
        return struct.pack('>I', len(content))+kind+content+struct.pack('>I', zlib.crc32(kind+content))

    png = (b'\x89PNG\r\n\x1a\n'+chunk(b'IHDR', struct.pack('>IIBBBBB', width, height, 8, 6, 0, 0, 0))
           +chunk(b'IDAT', zlib.compress(raw, 9))+chunk(b'IEND', b''))
    return 'data:image/png;base64,'+base64.b64encode(png).decode()


def _tile_peaks(grid, *, dates, quantile):
    """Reduce each native cell independently before sampling map pixels."""
    layers = []
    for date in dates:
        for clear in (False, True):
            result = daily_cells(grid, date, clear_sky=clear, ensemble_quantile=quantile)
            layers.append(result['uvi'])
            if 'member_count' in result:
                layers.append(result['member_count'])
    return np.stack(layers)


def export_fields(grid, issued_at, input_sha256, *, width=360, ensemble_quantile=.5, executor=None):
    """Daily 30-minute peaks on model terrain, with and without cloud effects."""
    ids = member_ids(grid)
    expected, fraction, _ = required_members(grid)
    ensemble = ensemble_metadata(ids or [], ensemble_quantile, expected=expected, fraction=fraction)
    issue = utc_instant(issued_at)
    for key, limit in [('forecast_reference_time', 24), ('cams_reference_time', 48)]:
        age = (issue-utc_instant(grid.attrs[key])).total_seconds()/3600
        if not 0 <= age <= limit:
            raise ValueError('Field export requires source cycles fresh at issuance')
    first = issue.astimezone(ZoneInfo('Europe/Zurich')).date()
    indices, inside, geometry = raster_support(grid, width=width)
    # Only calculate cells that contribute to a raster pixel.
    cells, inverse = np.unique(indices, return_inverse=True)
    dates = [str(first+timedelta(days=d)) for d in range(4)]
    calc = partial(_tile_peaks, dates=dates, quantile=ensemble_quantile)
    if executor is None:
        layers = iter(calc(grid.isel(cell=cells)))
    else:
        # Send only the saved atmospheric state needed to reconstruct daily UV.
        from .state import STATE_UNITS
        state = grid[[*STATE_UNITS, 'quality_flag', 'time_bounds', 'latitude', 'longitude', 'altitude_m']]
        tiles = (state.isel(cell=cells[i:i+1024]) for i in range(0, len(cells), 1024))
        layers = iter(np.concatenate(list(executor.map(calc, tiles)), axis=1))
    days = []
    for date in dates:
        day = {'valid_date': date}
        for mode in ('forecast', 'clear_sky'):
            values = np.where(inside, next(layers)[inverse], np.nan)
            day[mode] = png_values(values.reshape(geometry['height'], geometry['width']))
            if ids is not None:
                counts = np.where(inside, next(layers)[inverse], np.nan)
                day[mode+'_member_count'] = png_values(counts.reshape(geometry['height'], geometry['width']))
        days.append(day)
    result = dict(schema_version='uv-map-fields-v1', issued_at=issue.isoformat(),
                input_sha256=input_sha256, radiation_table_sha256=grid.attrs['radiation_table_sha256'],
                icon_reference_time=grid.attrs['forecast_reference_time'],
                cams_reference_time=grid.attrs['cams_reference_time'],
                peak_definition=PEAK_DEFINITION, projection='EPSG:3857',
                encoding='png-rg-uvi-times-100-alpha-valid',
                spatial_method='nearest native cell within 3 km; no gap filling',
                surface='native model terrain, horizontal open horizon',
                source_cells=int(grid.sizes['cell']), **geometry, days=days)
    if ids is not None:
        result['ensemble'] = ensemble
    return result


def validate_products(payload, fields=None):
    """Reject mixed source products before publishing a map bundle."""
    if payload.get('schema') != 'daily-uv' or not payload.get('entries'):
        raise ValueError('Expected a nonempty daily UV product')
    geometry = payload.get('uv_geometry')
    if geometry not in ('ambient_horizontal', 'terrain_screened'):
        raise ValueError('Expected explicit ambient_horizontal or terrain_screened UV geometry')
    if fields is not None:
        if fields.get('uv_geometry', 'ambient_horizontal') != geometry:
            raise ValueError('Field/location UV geometry mismatch: terrain-screened locations cannot use ambient map fields; render locations only')
        if fields.get('schema_version') != 'uv-map-fields-v1' or fields.get('encoding') != 'png-rg-uvi-times-100-alpha-valid':
            raise ValueError('Unsupported map fields')
        if fields.get('ensemble') != payload.get('ensemble'):
            raise ValueError('Field/location ensemble definition mismatch')
        for key in ('input_sha256', 'radiation_table_sha256', 'peak_definition'):
            if fields.get(key) != payload.get(key):
                raise ValueError(f'Field/location product mismatch: {key}')
        if utc_instant(fields['issued_at']) != utc_instant(payload['issued_at']):
            raise ValueError('Field/location issuance mismatch')
        if [d['valid_date'] for d in fields['days']] != sorted({r['valid_date'] for r in payload['entries']})[:4]:
            raise ValueError('Field/location dates mismatch')
