"""
Unit tests for jobs/compute_forecast.py (Phase 1 Step 3, shadow mode,
2026-12-05).

Covers the two behaviors the task explicitly required minimal tests for:
  - Freshness-gate skip behavior (item 3): main() must skip the whole run
    (no compute, no write) and log the reason whenever the all_spots_forecast
    prefetch snapshot is missing/too-stale, mirroring compute_field_grid.py's
    own freshness gate (tests/test_compute_field_grid_freshness.py).
  - Shadow-namespace isolation (item 2): proof that shadow_redis_set() can
    NEVER write a key outside SHADOW_KEY_PREFIX, and that the real Redis
    write call this module issues is always shaped that way -- the
    mechanism the hard constraint ("never write production _fc_redis_*
    keys") actually relies on.

jobs/compute_forecast.py does not monkeypatch any start.py module-level
attribute at import time (unlike jobs/compute_field_grid.py), so it is safe
to import directly here without the compute_field_grid_module-style fixture
(tests/conftest.py's docstring explains why that one needs it; this module
has no such leak).

Run from project root:
    python -m pytest tests/test_compute_forecast.py -v
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import pytest  # noqa: E402

import jobs.compute_forecast as cf  # noqa: E402
import open_meteo_prefetch as omp  # noqa: E402
import start  # noqa: E402


# ---------------------------------------------------------------------------
# Shadow-namespace isolation (item 2's hard constraint)
# ---------------------------------------------------------------------------

def test_shadow_redis_set_refuses_a_non_shadow_key():
    """The actual safety mechanism: no caller, however it's reached, can
    make this module write to a key that doesn't start with
    SHADOW_KEY_PREFIX -- including a key shaped exactly like start.py's own
    production forecast-cache key space."""
    production_shaped_key = "fc2:" + "deadbeef" * 4  # start.py's real _FC_KEY_PREFIX shape
    with pytest.raises(AssertionError):
        cf.shadow_redis_set(production_shaped_key, {"any": "data"})


def test_shadow_redis_set_accepts_a_real_shadow_key(monkeypatch):
    captured = {}

    class _FakeResponse:
        status_code = 200

        def json(self):
            return {"result": "OK"}

    class _FakeRequests:
        def post(self, url, headers=None, json=None, timeout=None):
            captured["url"] = url
            captured["body"] = json
            return _FakeResponse()

    monkeypatch.setattr(cf, "_redis_url", lambda: "https://fake-upstash.example.invalid")
    monkeypatch.setattr(cf, "_redis_token", lambda: "fake-token")

    key = cf.shadow_key("H_1631_1434")
    assert key.startswith(cf.SHADOW_KEY_PREFIX)
    ok = cf.shadow_redis_set(key, {"forecasts": []}, requests_module=_FakeRequests())

    assert ok is True
    assert captured["body"][0] == "SET"
    assert captured["body"][1] == key
    assert captured["body"][1].startswith(cf.SHADOW_KEY_PREFIX)


def test_shadow_key_never_collides_with_production_prefix():
    """start.py's production key prefix and this job's shadow prefix must
    never be the same string, or SHADOW_KEY_PREFIX stops meaning anything."""
    assert cf.SHADOW_KEY_PREFIX != start._FC_KEY_PREFIX
    assert not cf.SHADOW_KEY_PREFIX.startswith(start._FC_KEY_PREFIX)
    assert not start._FC_KEY_PREFIX.startswith(cf.SHADOW_KEY_PREFIX)


# ---------------------------------------------------------------------------
# Elevation passthrough (code-review finding, 2026-12-05): compute_spot_forecasts()
# must pass its precomputed _approximate_elevation_no_network() value into
# calculate_enhanced_drying_score(elevation=...), or that function falls
# through to a LIVE get_elevation() Open-Meteo call per spot/day --
# defeating this job's "2 Open-Meteo calls per run, regardless of spot
# count" design and risking network timeouts on a fresh Actions runner
# (empty _elevation_cache). The equivalence test alone can't catch this:
# it mocks start.get_elevation() to the same approximated value on both
# sides, which makes a missing passthrough invisible there.
# ---------------------------------------------------------------------------

def test_compute_spot_forecasts_never_calls_live_get_elevation(monkeypatch):
    def _fail_if_called(lat, lon, source=None):
        raise AssertionError(
            "start.get_elevation() was called -- compute_spot_forecasts() must "
            "pass its precomputed elevation into calculate_enhanced_drying_score() "
            "instead of leaving it to default to a live API call"
        )

    monkeypatch.setattr(start, "get_elevation", _fail_if_called)

    hourly_vars = omp._split_vars(omp.ENHANCED_HOURLY_VARS)
    daily_vars = omp._split_vars(omp.ENHANCED_DAILY_VARS)
    n_hours = 24 * 7
    daily = {"time": [f"2026-08-{d + 1:02d}" for d in range(7)]}
    for var in daily_vars:
        daily[var] = [10.0 + d for d in range(7)]
    daily["precipitation_sum"] = [0.0] * 7
    hourly = {"time": [f"2026-08-{(h // 24) + 1:02d}T{h % 24:02d}:00" for h in range(n_hours)]}
    for var in hourly_vars:
        hourly[var] = [5.0 + (h % 11) * 0.3 for h in range(n_hours)]
    point_data = {"daily": daily, "hourly": hourly}
    summit_hourly = {
        "time": hourly["time"],
        "temperature_2m": [15.0 + (h % 13) * 0.2 for h in range(n_hours)],
    }

    # Spot deliberately well above the elevation score bonus's >100m
    # threshold (start.py's calculate_enhanced_drying_score()), so a bug
    # that dropped elevation entirely (rather than just mis-wiring it)
    # wouldn't accidentally produce a passing score by falling back to the
    # same bonus tier.
    spot = {"name": "H_TEST_ELEV", "lat": 45.1900, "lon": 141.2300}
    result = cf.compute_spot_forecasts(spot, point_data, summit_hourly, [None] * 7)

    assert result["forecasts"][0]["daily_summary"]["drying_score"] is not None


# ---------------------------------------------------------------------------
# Freshness gate (item 3): skip the whole run on missing/stale prefetch
# ---------------------------------------------------------------------------

def test_main_skips_run_when_all_spots_prefetch_is_missing(monkeypatch):
    monkeypatch.setattr(cf, "load_spots", lambda: [{"name": "H_0001_0001", "lat": 45.1, "lon": 141.1,
                                                      "town": "", "district": "", "buraku": ""}])
    monkeypatch.setattr(
        cf._omp, "all_spots_forecast_request", lambda spots: object(),
    )
    monkeypatch.setattr(
        cf._omp, "load_all_spots_forecast_prefetch",
        lambda req, **kw: (None, {"reason": "miss"}),
    )
    write_calls = []
    monkeypatch.setattr(cf, "shadow_redis_set", lambda key, data, **kw: write_calls.append(key) or True)
    compute_calls = []
    monkeypatch.setattr(cf, "compute_spot_forecasts", lambda *a, **kw: compute_calls.append(1) or {})

    exit_code = cf.main([])

    assert exit_code == 0  # not a failure -- the prefetch job just hasn't run/refreshed yet
    assert write_calls == []
    assert compute_calls == []


def test_main_skips_run_when_all_spots_prefetch_is_too_stale(monkeypatch):
    """load_all_spots_forecast_prefetch() itself returns None (not a stale-
    but-usable tuple) once a snapshot exceeds its stale ceiling -- same
    contract load_field_grid_prefetch()/load_prefetch() already use. main()
    must treat that exactly like a miss: skip the whole run, don't compute
    or write anything."""
    monkeypatch.setattr(cf, "load_spots", lambda: [{"name": "H_0001_0001", "lat": 45.1, "lon": 141.1,
                                                      "town": "", "district": "", "buraku": ""}])
    monkeypatch.setattr(cf._omp, "all_spots_forecast_request", lambda spots: object())
    monkeypatch.setattr(
        cf._omp, "load_all_spots_forecast_prefetch",
        lambda req, **kw: (None, {"reason": "stale_expired", "age_minutes": 900}),
    )
    write_calls = []
    monkeypatch.setattr(cf, "shadow_redis_set", lambda key, data, **kw: write_calls.append(key) or True)
    compute_calls = []
    monkeypatch.setattr(cf, "compute_spot_forecasts", lambda *a, **kw: compute_calls.append(1) or {})

    exit_code = cf.main([])

    assert exit_code == 0
    assert write_calls == []
    assert compute_calls == []


def test_main_proceeds_and_writes_when_prefetch_is_fresh(monkeypatch):
    spot = {"name": "H_0001_0001", "lat": 45.1, "lon": 141.1, "town": "", "district": "", "buraku": ""}
    monkeypatch.setattr(cf, "load_spots", lambda: [spot])
    monkeypatch.setattr(cf._omp, "all_spots_forecast_request", lambda spots: object())
    monkeypatch.setattr(
        cf._omp, "load_all_spots_forecast_prefetch",
        lambda req, **kw: ([{"daily": {}, "hourly": {}}], {"reason": "hit", "age_minutes": 5, "fetched_at": "2026-12-05T00:00:00+09:00"}),
    )
    monkeypatch.setattr(cf._omp, "summit_forecast_request", lambda lat, lon: object())
    monkeypatch.setattr(cf._omp, "load_prefetch", lambda req, **kw: (None, {"reason": "miss"}))
    monkeypatch.setattr(cf._omp, "marine_forecast_request", lambda lat, lon: object())

    fake_result = {"forecasts": [{"daily_summary": {"drying_score": 80}, "hourly_details": [1, 2, 3]}]}
    monkeypatch.setattr(cf, "compute_spot_forecasts", lambda *a, **kw: fake_result)

    write_calls = []

    def _fake_shadow_set(key, data, **kw):
        write_calls.append((key, data))
        return True

    monkeypatch.setattr(cf, "shadow_redis_set", _fake_shadow_set)

    exit_code = cf.main([])

    assert exit_code == 0
    assert len(write_calls) == 1
    key, written = write_calls[0]
    assert key == cf.shadow_key("H_0001_0001")
    # Bandwidth decision (item 4): the write must be the TRIMMED shape.
    assert "hourly_details" not in written["forecasts"][0]
    assert written["forecasts"][0]["daily_summary"]["drying_score"] == 80


# ---------------------------------------------------------------------------
# Shadow payload trimming (item 4's chosen bandwidth mitigation)
# ---------------------------------------------------------------------------

def test_trim_for_shadow_drops_hourly_details_keeps_daily_summary():
    result = {
        "location": "Rishiri Island",
        "forecasts": [
            {"date": "2026-08-01", "daily_summary": {"drying_score": 70}, "hourly_details": [{"h": 1}]},
            {"date": "2026-08-02", "daily_summary": {"drying_score": 60}, "hourly_details": [{"h": 2}]},
        ],
    }
    trimmed = cf._trim_for_shadow(result)

    assert all("hourly_details" not in day for day in trimmed["forecasts"])
    assert [d["daily_summary"]["drying_score"] for d in trimmed["forecasts"]] == [70, 60]
    # Original result must not be mutated (compute_spot_forecasts()'s return
    # value is also used for the in-memory full-size bandwidth log in main()).
    assert "hourly_details" in result["forecasts"][0]


# ---------------------------------------------------------------------------
# load_spots() order contract (shared with jobs/fetch_all_spots_forecast_cache.py)
# ---------------------------------------------------------------------------

def test_load_spots_reads_csv_in_file_order(tmp_path):
    csv_path = tmp_path / "spots.csv"
    csv_path.write_text(
        "name,lat,lon,town,district,buraku\n"
        "H_0001_0001,45.10,141.10,TownA,DistA,BurakuA\n"
        "H_0002_0002,45.20,141.20,TownB,DistB,BurakuB\n",
        encoding="utf-8",
    )
    spots = cf.load_spots(csv_path=csv_path)
    assert [s["name"] for s in spots] == ["H_0001_0001", "H_0002_0002"]
    assert spots[0]["lat"] == 45.10 and spots[0]["lon"] == 141.10
