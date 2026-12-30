"""Versioned six-dimensional RT table and vectorized effective-cloud inversion.

Units: pressure Pa, ozone DU, AOD550 dimensionless, irradiances W/m².
All direct components are horizontal. No personal exposure interpretation.
"""
from pathlib import Path
import hashlib
import json

import numpy as np
from scipy.interpolate import RegularGridInterpolator

try:
    from ._linear import interpolate
except ModuleNotFoundError as exc:
    if exc.name != "numba":
        raise
    interpolate = None

AXES = ("sza", "ozone_du", "pressure_pa", "aod550", "albedo", "tau550")
DEFAULT_TABLE = Path(__file__).with_name("data") / "rt.npz"
# Values below 89 degrees are interpolated; the tiny 89–90 tail is faded to zero.
DEFAULT_AXES = {
    "sza": [0, 20, 35, 45, 55, 65, 72, 78, 82, 85, 87, 89],
    "ozone_du": [200, 320, 500],
    "pressure_pa": [50000, 70000, 85000, 105000],
    "aod550": [0, .25, 1],
    "albedo": [0, .5, .85],
    "tau550": [0, .5, 2, 5, 10, 20, 50, 150],
}
FLAG_MEANINGS = {
    1: "shortwave_above_clear_sky",
    2: "shortwave_below_cloud_table_minimum",
    4: "weak_solar_signal",
    8: "nonmonotonic_cloud_response",
    16: "local_column_approximation",
    32: "terrain_screening_approximation",
    64: "low_sun_plane_parallel_approximation",
    128: "missing_member_input",
}


def erythema(wavelength_nm):
    w = np.asarray(wavelength_nm, float)
    return np.where((w < 250) | (w > 400), 0., np.where(w <= 298, 1.,
        np.where(w <= 328, 10. ** (.094 * (298 - w)), 10. ** (.015 * (140 - w)))))


def solar_geometry(times, latitude, longitude):
    """Vectorized NOAA fractional-year approximation, times as UTC datetime64.

    Broadcast time and position arrays explicitly (e.g. time[:,None], lat[None,:]).
    Returns geometric zenith, azimuth clockwise from north, Earth-distance factor.
    """
    t = np.asarray(times, dtype="datetime64[ns]")
    if np.any(np.isnat(t)):
        raise ValueError("Missing UTC time")
    day = (t.astype("datetime64[D]") - t.astype("datetime64[Y]")).astype(float) + 1
    hour = (t - t.astype("datetime64[D]")) / np.timedelta64(1, "h")
    year = t.astype("datetime64[Y]")
    days_in_year = ((year + np.timedelta64(1, "Y")).astype("datetime64[D]")
                    - year.astype("datetime64[D]")).astype(float)
    g = 2 * np.pi / days_in_year * (day - 1 + (hour - 12) / 24)
    eq = 229.18 * (.000075 + .001868*np.cos(g) - .032077*np.sin(g)
                  - .014615*np.cos(2*g) - .040849*np.sin(2*g))
    dec = (.006918 - .399912*np.cos(g) + .070257*np.sin(g)
           - .006758*np.cos(2*g) + .000907*np.sin(2*g)
           - .002697*np.cos(3*g) + .00148*np.sin(3*g))
    ha = np.deg2rad((hour*60 + eq + 4*np.asarray(longitude))/4 - 180)
    lat = np.deg2rad(latitude)
    mu = np.sin(lat)*np.sin(dec) + np.cos(lat)*np.cos(dec)*np.cos(ha)
    z = np.rad2deg(np.arccos(np.clip(mu, -1, 1)))
    az = (np.rad2deg(np.arctan2(np.sin(ha), np.cos(ha)*np.sin(lat)
                               - np.tan(dec)*np.cos(lat))) + 180) % 360
    distance = (1.00011 + .034221*np.cos(g) + .00128*np.sin(g)
                + .000719*np.cos(2*g) + .000077*np.sin(2*g))
    return z, az, distance


def _coordinate(name, x):
    # Log ozone is closer to its power-law UV response; tau uses log(1+tau).
    if name == "ozone_du":
        return np.log(x)
    if name == "tau550":
        return np.log1p(x)
    return x


class RadiationTable:
    def __init__(self, path=DEFAULT_TABLE):
        self.sha256 = hashlib.sha256(Path(path).read_bytes()).hexdigest()
        with np.load(path, allow_pickle=False) as data:
            self.axes = {k: data[k].copy() for k in AXES}
            self.values = data["flux"].copy()
            self.metadata = json.loads(str(data["metadata"]))
        if self.metadata.get("schema") == 1:
            raise ValueError("Rejected prototype RT table (schema 1); regenerate with the current builder")
        if self.values.shape != tuple(len(self.axes[k]) for k in AXES) + (4,):
            raise ValueError("Invalid RT table shape")
        if not np.all(np.isfinite(self.values)) or np.any(self.values < 0):
            raise ValueError("Invalid RT table values")
        for a in self.axes.values():
            if a.ndim != 1 or len(a) < 2 or not np.all(np.diff(a) > 0):
                raise ValueError("RT table axes must increase")
        if self.metadata.get("schema", 0) >= 2:
            z = self.axes["sza"][:, None, None, None, None, None]
            albedo = self.axes["albedo"][None, None, None, None, :, None]
            if np.any(self.values[..., :2].sum(axis=-1)*(1-albedo)
                      > 1400*np.cos(np.deg2rad(z))+1e-3):
                raise ValueError("RT table violates solar energy bound")
        # Interpolate totals and direct beams, then recover diffuse by difference.
        # Separate log interpolation of diffuse creates a large negative bias as
        # aerosol scattering transfers energy between direct and diffuse beams.
        channels = np.stack([self.values[..., :2].sum(axis=-1), self.values[..., 0],
                             self.values[..., 2:].sum(axis=-1), self.values[..., 2]], axis=-1)
        self.metadata["runtime_interpolation"] = "log total/direct flux; log ozone; log1p tau; multilinear"
        axes = tuple(_coordinate(k, self.axes[k]) for k in AXES)
        logs = np.log(np.maximum(channels, 1e-20))
        self._interpolate = RegularGridInterpolator(axes, logs)
        # At the cloud knots the last interpolation weight is exactly 0 or 1.
        # Interpolate all shortwave pairs together, in the same corner order.
        self._shortwave = RegularGridInterpolator(axes[:-1], np.ascontiguousarray(logs[..., :2]))

    def _flux(self, interpolator, *inputs):
        arrays = np.broadcast_arrays(*inputs)
        if any(not np.all(np.isfinite(a)) for a in arrays):
            raise ValueError("Nonfinite radiation input")
        if np.any((arrays[0] < 0) | (arrays[0] > 180)):
            raise ValueError("Invalid solar zenith")
        for k, a in zip(AXES[1:], arrays[1:]):
            if np.any((a < self.axes[k][0]) | (a > self.axes[k][-1])):
                raise ValueError(f"{k} outside RT table [{self.axes[k][0]}, {self.axes[k][-1]}]")
        z = arrays[0]
        shape = z.shape + interpolator.values.shape[len(inputs):]
        daylight = (z < 90).ravel()
        if not daylight.any():
            return np.zeros(shape)
        query = np.column_stack([_coordinate(k, np.minimum(a, 89) if k == "sza" else a).ravel()
                                 for k, a in zip(AXES, arrays)])
        # Skip entire dark samples, including mixed sunrise and sunset hours.
        if not daylight.all():
            query = query[daylight]
        if interpolate is None:
            flux = np.exp(interpolator(query))
        else:
            values = interpolator.values
            channels = int(np.prod(values.shape[len(inputs):]))
            flat = values.reshape(-1, channels)
            flux = np.exp(interpolate(interpolator.grid, flat, query))
        flux[..., 0::2] = np.maximum(flux[..., 0::2] - flux[..., 1::2], 0)
        flux = flux.reshape(len(query), -1, 2)[..., ::-1].copy()
        fade = np.clip(np.cos(np.deg2rad(z.ravel()[daylight]))/np.cos(np.deg2rad(89)), 0, 1)
        flux *= fade[:, None, None]
        if daylight.all():
            return flux.reshape(shape)
        result = np.zeros(shape)
        result.reshape(z.size, -1)[daylight] = flux.reshape(len(query), -1)
        return result

    def at(self, sza, ozone_du, pressure_pa, aod550, albedo, tau550):
        """Return [..., sw_direct, sw_diffuse, erythemal_direct, erythemal_diffuse].

        No silent clipping of atmospheric inputs or extrapolation. Night output is
        zero; daylight outside the scientific table bounds is rejected.
        """
        return self._flux(self._interpolate, sza, ozone_du, pressure_pa, aod550, albedo, tau550)

    def cloud(self, sza, distance, ozone, pressure, aod, sw_albedo, sw_mean):
        """One effective cloud per interval/cell. sza is [sample,cell].

        Returns tau, scalar extension factor, bit flags. Branch selection is
        explicit; neither this inversion nor excess-clear scaling resolves 3-D
        cloud enhancement or subhourly cloud variability.
        """
        sza = np.asarray(sza)
        sw_mean = np.asarray(sw_mean)
        if sza.ndim != 2 or sw_mean.shape != sza.shape[1:]:
            raise ValueError("Expected solar samples [sample,cell] and mean [cell]")
        if np.any(~np.isfinite(sw_mean)) or np.any(sw_mean < 0):
            raise ValueError("Invalid shortwave mean")
        if np.any(np.all(sza >= 90, axis=0) & (sw_mean > 5)):
            raise ValueError("Substantial shortwave at night: check time/coordinates/radiation semantics")
        tau_axis = self.axes["tau550"]
        sw = self._flux(self._shortwave, sza, ozone, pressure, aod, sw_albedo).sum(axis=-1)
        distance = np.broadcast_to(distance, sza.shape)
        curve = (sw * distance[..., None]).mean(axis=0).T
        flags = np.zeros(len(sw_mean), dtype=np.uint16)
        flags[np.any((sza > 78) & (sza < 90), axis=0)] |= 64
        flags[np.any(np.diff(curve, axis=0) > 1e-5, axis=0)] |= 8
        weak = curve[0] < 5
        high = (~weak) & (sw_mean > curve[0])
        minimum_index = np.argmin(curve, axis=0)
        minimum = curve[minimum_index, np.arange(len(sw_mean))]
        low = (~weak) & (sw_mean < minimum)
        flags[weak] |= 4
        flags[high] |= 1
        flags[low] |= 2
        result = np.full(len(sw_mean), np.nan)
        scale = np.ones(len(sw_mean))
        result[weak | high] = 0
        result[low] = tau_axis[minimum_index[low]]
        scale[high] = sw_mean[high]/curve[0, high]
        scale[low] = sw_mean[low]/minimum[low]
        # Flux interpolation is log-linear at a single SZA, but the interval
        # average is a sum of exponentials. Bisect the earliest bracketing branch.
        mask = np.isnan(result)
        if mask.any():
            a, b = curve[:-1, mask], curve[1:, mask]
            target = sw_mean[mask]
            brackets = (target >= np.minimum(a, b)) & (target <= np.maximum(a, b))
            if not brackets.any(axis=0).all():
                raise ValueError("No bracketed effective cloud solution")
            i = brackets.argmax(axis=0)
            j = np.flatnonzero(mask)
            descending = curve[i, j] > curve[i+1, j]
            knots = np.log1p(tau_axis)
            low, high = knots[i], knots[i+1]
            lo, hi = low, high
            left = np.log(np.maximum(sw[:, j, i], 1e-20))
            delta = np.log(np.maximum(sw[:, j, i+1], 1e-20)) - left
            factor = distance[:, mask]
            for _ in range(24):
                mid = (lo+hi)/2
                fraction = (mid-low)/(high-low)
                sample = np.exp(left + fraction[None, :]*delta)
                value = (sample * factor).mean(axis=0)
                move_lo = (value > target) == descending
                lo = np.where(move_lo, mid, lo)
                hi = np.where(move_lo, hi, mid)
            result[mask] = np.expm1((lo+hi)/2)
        return result, scale, flags
