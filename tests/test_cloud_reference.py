"""Regression against independent, higher-stream liquid-cloud solver columns.

libRadtran 2.0.6, plane-parallel DISORT 16 streams (runtime LUT uses 8),
AFGL midlatitude summer, water 20 mm, ozone 320 DU, 500 m surface,
AOD550 0.1 / Angstrom 1.3 / SSA 0.95 / g 0.7, gray albedo 0.05,
liquid cloud 1-2 km above surface, radius 10 um, Hu optical properties.
SW uses Kato2; UV uses 0.5 nm sampling, atlas_plus_modtran, and the
erythemal action spectrum. Fluxes are at 1 AU on a horizontal surface.

These fixed references protect the central cloud-conversion calculation;
they do not validate broken clouds, ice/snow or actual weather forecasts.
The wider cloud stress experiment is summarized in docs/validation.md.
"""
import numpy as np
import pytest

from icon_uv.radiation import RadiationTable

# SZA, reference cloud tau550, reference SW (W/m2), reference UVI.
REFERENCE_COLUMNS = [
    (30, 2, 808.9730400000001, 6.91031697492582),
    (30, 20, 325.23720004880704, 3.5247201038879705),
    (30, 100, 79.91624, 1.0542939501726183),
    (45, 2, 607.64685, 4.005154384919602),
    (45, 20, 234.89210000019304, 2.0172121823384432),
    (45, 100, 57.82194, 0.6088829039752413),
    (65, 2, 281.50345599999997, 1.0899084104243681),
    (65, 20, 106.0379, 0.5473687121301305),
    (65, 100, 26.20001, 0.16758346456442627),
]


@pytest.mark.parametrize('sza,reference_tau,shortwave,reference_uvi', REFERENCE_COLUMNS)
def test_liquid_cloud_conversion_against_direct_solver(sza, reference_tau, shortwave, reference_uvi):
    table = RadiationTable()
    pressure = 101325*np.exp(-500/8434)
    tau, scale, flags = table.cloud(
        np.array([[sza]]), np.ones((1, 1)), np.array([320.]),
        np.array([pressure]), np.array([.1]), np.array([.05]), np.array([shortwave]))
    flux = table.at(sza, 320, pressure, .1, .05, tau[0])*scale[0]
    # Numerical inversion closes SW independently of the UV reference check.
    assert abs(flux[:2].sum()-shortwave) < .001
    assert abs(40*flux[2:].sum()-reference_uvi) < .15
    assert np.isfinite(tau[0]) and 0 <= tau[0] <= 150


def test_batched_cloud_knots_match_individual_interpolations():
    table = RadiationTable()
    rng = np.random.default_rng(47)
    z = rng.uniform(10, 110, (12, 37))
    z[0, :4] = [0, 78, 89, 90]
    drivers = [rng.uniform(axis[0], axis[-1], z.shape[1])
               for axis in list(table.axes.values())[1:-1]]
    expected = np.stack([table.at(z, *drivers, tau)[..., :2] for tau in table.axes['tau550']], axis=2)
    np.testing.assert_array_equal(table._flux(table._shortwave, z, *drivers), expected)


def test_compiled_flux_matches_scipy(monkeypatch):
    from icon_uv import radiation
    if radiation.interpolate is None:
        pytest.skip('requires the fast extra')
    table = RadiationTable()
    rng = np.random.default_rng(18)
    z = rng.uniform(0, 110, (12, 73))
    drivers = [rng.uniform(axis[0], axis[-1], z.shape[1])
               for axis in list(table.axes.values())[1:]]
    drivers[-1][:8] = table.axes['tau550']
    sw = table.at(z, *drivers)[..., :2].sum(axis=-1).mean(axis=0)
    args = (z, 1., *drivers[:-1], sw)
    flux, cloud = table.at(z, *drivers), table.cloud(*args)
    monkeypatch.setattr(radiation, 'interpolate', None)
    np.testing.assert_array_equal(flux, table.at(z, *drivers))
    for actual, expected in zip(cloud, table.cloud(*args)):
        np.testing.assert_array_equal(actual, expected)
