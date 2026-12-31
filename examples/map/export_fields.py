"""Export four days of native-terrain UV fields as compact map rasters."""

import argparse
import hashlib
from pathlib import Path

import xarray as xr

from icon_uv.daily import write_json_atomic
from icon_uv.map_fields import export_fields


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--grid', type=Path, required=True)
    parser.add_argument('--issued-at', required=True)
    parser.add_argument('--output', type=Path, default=Path('work/meteoswiss-map.fields.json'))
    parser.add_argument('--width', type=int, default=360, help='Raster columns; native model resolution is unchanged')
    parser.add_argument('--ensemble-quantile', type=float, default=.5, help='Quantile of member daily peaks (default: median)')
    args = parser.parse_args()
    if args.grid.resolve() == args.output.resolve():
        parser.error('Input grid and output JSON must differ')
    with args.grid.open('rb') as stream:
        digest = hashlib.file_digest(stream, 'sha256').hexdigest()
    with xr.open_dataset(args.grid) as grid:
        fields = export_fields(grid.load(), args.issued_at, digest, width=args.width, ensemble_quantile=args.ensemble_quantile)
    write_json_atomic(fields, args.output)
    print(args.output)


if __name__ == '__main__':
    main()
