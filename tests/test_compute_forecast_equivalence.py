"""
Local, offline equivalence check for jobs/compute_forecast.py (Phase 1 Step
3, 2026-12-05): proves compute_spot_forecasts() produces the SAME computed
output as the real start.get_forecast() route, given byte-identical raw
input, by calling get_forecast() itself (never modified, imported as-is)
through Flask's app.test_request_context -- the exact pattern start.py's own
get_enhanced_forecasts_for_line() already uses to call get_forecast()
in-process.

This is item 5's local-equivalence substitute for a true shadow comparison
against live Render: the sandbox this job was written in has no network
access to Open-Meteo or Render (confirmed via direct 403s through the agent
proxy), so jobs/shadow_compare_forecast.py (the real, network-touching
comparison script) cannot be run here -- see that script's own docstring
and the Step 3 PR body for the live workflow_dispatch steps Yuhei runs
post-merge instead.

To make the two code paths genuinely comparable, every live network call
get_forecast() would make is mocked to return EXACTLY the same raw data
compute_spot_forecasts() is given, including elevation: get_forecast()'s
live path normally calls get_elevation() (a real Open-Meteo Elevation API
call in production), which is a DIFFERENT elevation source than this job's
_approximate_elevation_no_network() -- a documented, expected deviation
source for the real shadow comparison (see compute_forecast.py's module
docstring, input-equivalence gap #1). Mocking get_elevation() to return the
same approximated value here removes that one known difference so this
test isolates the thing it actually needs to prove: that the REST of the
computation (terrain correction, foehn, fog, CAPE, SST, drying score, the
whole _apply_local_risk_adjustments chain) behaves identically between the
two code paths when fed the same inputs.

Run from project root:
    python -m pytest tests/test_compute_forecast_equivalence.py -v
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import start  # noqa: E402
import open_meteo_prefetch as omp  # noqa: E402
import jobs.compute_forecast as cf  # noqa: E402

TEST_LAT = 45.1631
TEST_LON = 141.1434
TEST_NAME = "H_1631_1434"

_HOURLY_VARS = omp._split_vars(omp.ENHANCED_HOURLY_VARS)
_DAILY_VARS = omp._split_vars(omp.ENHANCED_DAILY_VARS)
_N_HOURS = 24 * 7


def _make_fixed_point_data(seed: int = 0) -> dict:
    """One deterministic raw daily+hourly payload, same shape as a single
    entry of all_spots_forecast_request()'s multi-location response (and
    thus the same shape get_forecast()'s own live /v1/forecast response
    has for its daily/hourly sections). Deterministic but not flat/uniform
    (varies with hour and day) so a bug that mixed up indices would show up
    as a mismatch rather than trivially cancelling out."""
    daily = {"time": [f"2026-08-{d + 1:02d}" for d in range(7)]}
    for var in _DAILY_VARS:
        daily[var] = [8.0 + seed + d * 1.3 for d in range(7)]
    daily["precipitation_sum"] = [0.0] * 7
    hourly = {"time": [f"2026-08-{(h // 24) + 1:02d}T{h % 24:02d}:00" for h in range(_N_HOURS)]}
    for var in _HOURLY_VARS:
        hourly[var] = [4.0 + seed + (h % 17) * 0.25 for h in range(_N_HOURS)]
    return {"daily": daily, "hourly": hourly}


def _make_fixed_summit_hourly(seed: int = 0) -> dict:
    return {
        "time": [f"2026-08-{(h // 24) + 1:02d}T{h % 24:02d}:00" for h in range(_N_HOURS)],
        "temperature_2m": [12.0 + seed + (h % 13) * 0.2 for h in range(_N_HOURS)],
    }


class _FakeResponse:
    def __init__(self, payload: dict):
        self._payload = payload

    def raise_for_status(self) -> None:
        return None

    def json(self) -> dict:
        return self._payload


@pytest.fixture
def mocked_live_path(monkeypatch, tmp_path):
    """Mocks every live-network call on get_forecast()'s default (non-
    prefetch-bundle) code path to return fixed data, and forces
    _enhanced_prefetch_enabled() off so that path is actually taken (it is
    already off by default via OPEN_METEO_ENHANCED_PREFETCH_ENABLED, but
    this makes the test's assumption explicit rather than relying on an
    env var nobody set).

    Code-review finding (2026-12-05): get_forecast() unconditionally calls
    _save_forecast_history() at the end of its live path (start.py L1679),
    which writes BOTH a local file under FORECAST_HISTORY_DIR/<spot_name>/
    and a `forecast:hist:{spot_name}:{date}` Redis key -- real 予報履歴
    persistence this PR's hard constraints say must never be touched. This
    fixture must redirect both before calling the real get_forecast(), the
    same isolation tests/test_accuracy_sheets_api.py already uses for the
    same function, or running this test writes synthetic August forecast
    data into the real forecast_history/H_1631_1434/ directory on disk (and,
    if real Upstash credentials happen to be in the environment, into real
    production Redis keys)."""
    monkeypatch.setattr(start, "_enhanced_prefetch_enabled", lambda name: False)
    monkeypatch.setattr(start, "FORECAST_HISTORY_DIR", str(tmp_path / "forecast_history"))
    monkeypatch.setattr(start, "_obs_redis_get", lambda key: None)
    monkeypatch.setattr(start, "_obs_redis_set", lambda key, value: True)

    point_data = _make_fixed_point_data(seed=0)
    summit_hourly = _make_fixed_summit_hourly(seed=0)
    hourly_sst = [13.0 + (h % 5) * 0.3 for h in range(_N_HOURS)]
    sst_list = start._reduce_hourly_sst_to_daily(hourly_sst)

    fixed_elevation = start._approximate_elevation_no_network(TEST_LAT, TEST_LON)
    monkeypatch.setattr(start, "get_elevation", lambda lat, lon, source=None: fixed_elevation)

    def _fake_guarded_get(url: str, *, source, logger=None, **kwargs):
        if "/v1/marine" in url:
            return _FakeResponse({"hourly": {"sea_surface_temperature": hourly_sst}})
        if f"latitude={start.SUMMIT_LAT}" in url or f"latitude={omp.SUMMIT_LAT}" in url:
            return _FakeResponse({"hourly": summit_hourly})
        # Default: the main per-spot /v1/forecast call.
        return _FakeResponse({"daily": point_data["daily"], "hourly": point_data["hourly"]})

    monkeypatch.setattr(start, "guarded_get", _fake_guarded_get)

    return {
        "point_data": point_data,
        "summit_hourly": summit_hourly,
        "sst_list": sst_list,
        "elevation": fixed_elevation,
    }


def _forecast_days_payload(result: dict) -> list[dict]:
    """Strip the one field that legitimately differs between two
    independent calls (top-level wall-clock timestamp); everything under
    forecasts[] -- drying_score, daily_summary breakdown, stage_analysis,
    local_risk_adjustments, solunar, etc. -- must match exactly."""
    return result["forecasts"]


def test_calling_real_get_forecast_does_not_touch_real_forecast_history_dir(mocked_live_path):
    """Regression guard for the isolation fixed above: calling the real
    get_forecast() through this fixture must never create anything under
    the repository's actual forecast_history/ directory."""
    import start as start_module

    real_dir = Path(start_module.__file__).resolve().parent / "forecast_history" / TEST_NAME
    before = set(real_dir.glob("*.json")) if real_dir.exists() else set()

    with start.app.test_request_context(
        "/api/forecast", query_string={"lat": str(TEST_LAT), "lon": str(TEST_LON), "name": TEST_NAME}
    ):
        start.get_forecast()

    after = set(real_dir.glob("*.json")) if real_dir.exists() else set()
    assert after == before, f"get_forecast() wrote into the real forecast_history dir: {after - before}"


def test_compute_spot_forecasts_matches_live_get_forecast(mocked_live_path):
    fixed = mocked_live_path

    with start.app.test_request_context(
        "/api/forecast", query_string={"lat": str(TEST_LAT), "lon": str(TEST_LON), "name": TEST_NAME}
    ):
        live_result = start.get_forecast()
    assert not isinstance(live_result, tuple), f"get_forecast() errored: {live_result}"
    assert live_result["status"] == "success"

    job_result = cf.compute_spot_forecasts(
        {"name": TEST_NAME, "lat": TEST_LAT, "lon": TEST_LON},
        fixed["point_data"], fixed["summit_hourly"], fixed["sst_list"],
    )

    assert job_result["coordinates"] == live_result["coordinates"]
    assert job_result["spot_theta"] == live_result["spot_theta"]
    assert job_result["mountain_azimuth"] == live_result["mountain_azimuth"]

    live_days = _forecast_days_payload(live_result)
    job_days = _forecast_days_payload(job_result)
    assert len(live_days) == len(job_days) == 7

    mismatches = []
    for i, (live_day, job_day) in enumerate(zip(live_days, job_days)):
        if live_day != job_day:
            mismatches.append((i, live_day, job_day))
    assert mismatches == [], (
        f"{len(mismatches)}/7 day(s) diverged between get_forecast() and "
        f"compute_spot_forecasts() given identical input; first mismatch: {mismatches[0] if mismatches else None}"
    )


def test_compute_spot_forecasts_drying_score_is_deterministic_given_same_input(mocked_live_path):
    """Sanity check for the test fixture itself: calling compute_spot_forecasts()
    twice with the SAME input must give the same drying_score (no hidden
    wall-clock or randomness dependency that would make the main equivalence
    test flaky rather than a real signal)."""
    fixed = mocked_live_path
    spot = {"name": TEST_NAME, "lat": TEST_LAT, "lon": TEST_LON}
    r1 = cf.compute_spot_forecasts(spot, fixed["point_data"], fixed["summit_hourly"], fixed["sst_list"])
    r2 = cf.compute_spot_forecasts(spot, fixed["point_data"], fixed["summit_hourly"], fixed["sst_list"])
    assert [d["daily_summary"]["drying_score"] for d in r1["forecasts"]] == \
           [d["daily_summary"]["drying_score"] for d in r2["forecasts"]]
