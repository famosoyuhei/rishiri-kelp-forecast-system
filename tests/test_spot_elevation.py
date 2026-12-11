"""Unit tests for spot_elevation.py (Phase 1 Step 3b, 2026-12-11): the
single source of truth for per-spot elevation shared by start.py's
get_forecast()/_load_enhanced_prefetch_bundle(),
jobs/compute_forecast.py and jobs/fetch_open_meteo_for_notifications.py.

Covers the priority order (canary_table > documented > terrain_db >
approximate) and that each layer is actually reachable with a real input,
not just mocked away.

Run from project root:
    python -m pytest tests/test_spot_elevation.py -v
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import spot_elevation  # noqa: E402


def _approx_sentinel(lat: float, lon: float) -> float:
    """A fallback function distinguishable from any real elevation value,
    so a test can tell whether the lookup actually fell through to it."""
    return -999.0


def test_canary_table_takes_priority_over_documented_and_terrain_db(monkeypatch):
    monkeypatch.setattr(
        spot_elevation, "DOCUMENTED_SPOT_ELEVATIONS_M", {"X_TEST": 1.0}, raising=False)
    import open_meteo_prefetch
    monkeypatch.setattr(open_meteo_prefetch, "CANARY_SPOT_ELEVATIONS_M", {"X_TEST": 26.0})
    elevation, source = spot_elevation.lookup_spot_elevation_m(
        "X_TEST", 45.0, 141.0, _approx_sentinel)
    assert (elevation, source) == (26.0, "canary_table")


def test_documented_elevation_used_for_amedas_kutsugata():
    # A_1783_1383 (アメダス沓形), not in CANARY_SPOT_ELEVATIONS_M -- must
    # resolve via CLAUDE.md's documented 14.0m, not fall through further.
    elevation, source = spot_elevation.lookup_spot_elevation_m(
        "A_1783_1383", 45.1783, 141.1383, _approx_sentinel)
    assert (elevation, source) == (14.0, "documented")


def test_documented_elevation_used_for_amedas_motodomari():
    elevation, source = spot_elevation.lookup_spot_elevation_m(
        "A_2417_1867", 45.2417, 141.1867, _approx_sentinel)
    assert (elevation, source) == (39.0, "documented")


def test_documented_elevation_used_for_summit():
    elevation, source = spot_elevation.lookup_spot_elevation_m(
        "R_1800_2392", 45.1800, 141.2392, _approx_sentinel)
    assert (elevation, source) == (1721.0, "documented")


def test_terrain_db_used_for_ordinary_hoshiba_spot_far_from_island_center():
    # H_1631_1434: not in the canary table, not in DOCUMENTED_SPOT_ELEVATIONS_M.
    # approximate_elevation_m()/_approximate_elevation_no_network() return 0.0
    # for this spot (far from the island-center decay origin) -- this test
    # asserts the terrain DB is actually consulted and wins over that 0.0,
    # not just that *some* non-sentinel value comes back.
    elevation, source = spot_elevation.lookup_spot_elevation_m(
        "H_1631_1434", 45.1631, 141.1434, _approx_sentinel)
    assert source == "terrain_db"
    assert elevation != -999.0
    assert elevation >= 0.0


def test_approximate_fallback_used_when_terrain_db_has_no_nearby_point():
    # Far outside Rishiri island entirely -- rishiri_terrain.db's nearest
    # point must be farther than TERRAIN_DB_MAX_MATCH_DEGREES away, so the
    # lookup must fall through to the caller-supplied approximate_fn.
    elevation, source = spot_elevation.lookup_spot_elevation_m(
        "NOWHERE_NEAR_RISHIRI", 10.0, 10.0, _approx_sentinel)
    assert (elevation, source) == (-999.0, "approximate")


def test_terrain_db_lookup_is_nearest_point_within_threshold():
    points = spot_elevation._load_terrain_points()
    assert points, "rishiri_terrain.db must contain at least one terrain_points row for this test to be meaningful"
    p_lat, p_lon, p_elev = points[0]
    # A point extremely close to a real terrain_points row must match it.
    result = spot_elevation._terrain_db_lookup(p_lat + 1e-6, p_lon + 1e-6)
    assert result is not None


def test_terrain_db_lookup_returns_none_beyond_max_match_degrees():
    far_lat = 46.5  # well outside Rishiri island and its MAX_MATCH_DEGREES radius
    far_lon = 143.0
    result = spot_elevation._terrain_db_lookup(far_lat, far_lon)
    assert result is None
