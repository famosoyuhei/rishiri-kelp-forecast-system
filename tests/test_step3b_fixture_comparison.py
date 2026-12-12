"""
Phase 1 Step 3b, task (2): fixture-based batch-vs-live comparison.

Builds ONE deterministic, synthetic (not a reproduction of any historical
run's actual values -- see the module docstring of
docs/shadow_compare_deviation_investigation_2026-12-07.md and
docs/shadow_compare_followup_investigation_2026-12-07.md for the real,
historical numbers this fixture is only *inspired by*, not required to
reproduce) raw Open-Meteo-shaped payload per spot, with day-by-day control
over the foehn (MeteoSwiss-style, _compute_foehn_intensity_hours()) signal:

  - day 0: foehn gate open (06:00 wind blows directly away from the
    summit -- angle_diff_0600 = 180°) AND the spot/summit potential-
    temperature difference saturates the ratio (signal comfortably above
    _FOEHN_SIGNAL_HIGH) AND 06:00 wind speed is >= 3 m/s (speed factor
    saturates too) -- so foehn_hours should hit its ceiling
    (== total_hours, 13), giving the maximum foehn_bonus (15 points,
    min(15, 13*3)). This deliberately echoes the follow-up investigation's
    report that day0's observed bonus was already at the 15-point
    ceiling for H_1631_1434's real Run #12 comparison -- but here it is
    independently derived from fixed, synthetic inputs, not copied from
    that run.
  - day 3: foehn gate open, but with a low (non-saturated, non-zero)
    potential-temperature signal and a sub-3-m/s 06:00 wind speed, so
    foehn_hours lands strictly between 0 and the ceiling -- this is the
    day explicitly named in the Step 3b task ("検証: 固定入力で、バッチ経路と
    ライブ経路が H の day0・day3 で同じフェーン bonus を出すことをテストで
    確認すること").
  - every other day: foehn gate closed (06:00 wind blows toward the
    summit -- angle_diff_0600 = 0°), so foehn_hours == 0 regardless of the
    temperature signal.

The same fixed point_data/summit_hourly/sst_list is fed to BOTH
start.get_forecast() (mocking only the live-network boundary, exactly as
tests/test_compute_forecast_equivalence.py already established) and
jobs/compute_forecast.py's compute_spot_forecasts(), for three spots:
H_1631_1434 (a 331-hoshiba spot, no documented/canary elevation -- resolved
via rishiri_terrain.db) and the two AMeDAS special points A_1783_1383 /
A_2417_1867 (both have a CLAUDE.md-documented elevation, resolved via
DOCUMENTED_SPOT_ELEVATIONS_M). Every field under daily_summary (drying_score,
foehn_bonus, suitability included) must match exactly for all 7 days, for
all 3 spots.

Run from project root:
    python -m pytest tests/test_step3b_fixture_comparison.py -v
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
import spot_elevation  # noqa: E402

_HOURLY_VARS = omp._split_vars(omp.ENHANCED_HOURLY_VARS)
_DAILY_VARS = omp._split_vars(omp.ENHANCED_DAILY_VARS)
_N_HOURS = 24 * 7

# day index -> foehn fixture role. day0 saturated, day3 mid-range, all
# others gate-closed (zero foehn). Explicitly NOT day6 (the task forbids
# re-investigating day6; this fixture doesn't touch it either, it simply
# gives it the same "gate closed" treatment as every other non-0/3 day).
_SATURATED_DAY = 0
_PARTIAL_DAY = 3


def _build_point_data_and_summit(lat: float, lon: float, elevation: float) -> tuple[dict, dict, list]:
    """One fixed raw payload for one spot, with days 0 and 3 engineered to
    produce a saturated and a partial (non-zero, non-ceiling) foehn signal
    respectively, and every other day engineered to produce zero foehn --
    see this module's docstring for the exact derivation."""
    mountain_az = start.mountain_azimuth(lat, lon)
    onshore_wind_dir = (mountain_az + 180) % 360   # angle_diff_0600 == 0  (gate closed)
    leeward_wind_dir = mountain_az % 360           # angle_diff_0600 == 180 (gate open)

    lapse = start._DRY_ADIABATIC_LAPSE
    summit_elev = start.SUMMIT_ELEVATION_M
    low, high = start._FOEHN_SIGNAL_LOW, start._FOEHN_SIGNAL_HIGH

    def _spot_temp_for_signal(signal: float, summit_temp: float) -> float:
        # signal = (spot_temp + lapse*elevation) - (summit_temp + lapse*summit_elev)
        return signal + lapse * summit_elev - lapse * elevation + summit_temp

    summit_temp_0600 = 0.0
    saturated_signal = high + 1.0              # comfortably above HIGH -> ratio == 1.0
    partial_signal = low + 0.2 * (high - low)  # ratio == 0.2 (low end, not the ceiling)
    saturated_spot_temp = _spot_temp_for_signal(saturated_signal, summit_temp_0600)
    partial_spot_temp = _spot_temp_for_signal(partial_signal, summit_temp_0600)

    daily = {"time": [f"2026-08-{d + 1:02d}" for d in range(7)]}
    for var in _DAILY_VARS:
        daily[var] = [8.0 + d * 1.3 for d in range(7)]
    daily["precipitation_sum"] = [0.0] * 7

    hourly = {"time": [f"2026-08-{(h // 24) + 1:02d}T{h % 24:02d}:00" for h in range(_N_HOURS)]}
    for var in _HOURLY_VARS:
        hourly[var] = [4.0 + (h % 17) * 0.25 for h in range(_N_HOURS)]
    hourly["precipitation"] = [0.0] * _N_HOURS

    summit_hourly = {
        "time": [f"2026-08-{(h // 24) + 1:02d}T{h % 24:02d}:00" for h in range(_N_HOURS)],
        "temperature_2m": [summit_temp_0600] * _N_HOURS,
    }

    for day in range(7):
        h06 = day * 24 + 6
        if day == _SATURATED_DAY:
            hourly["wind_direction_10m"][h06] = leeward_wind_dir
            hourly["wind_speed_10m"][h06] = 20.0  # km/h -> 5.556 m/s, >=3 m/s ceiling
            hourly["temperature_2m"][h06] = saturated_spot_temp
        elif day == _PARTIAL_DAY:
            hourly["wind_direction_10m"][h06] = leeward_wind_dir
            hourly["wind_speed_10m"][h06] = 9.0  # km/h -> 2.5 m/s, sub-ceiling speed factor
            hourly["temperature_2m"][h06] = partial_spot_temp
        else:
            hourly["wind_direction_10m"][h06] = onshore_wind_dir
            # temperature/speed irrelevant once the gate is closed.

    hourly_sst = [13.0 + (h % 5) * 0.3 for h in range(_N_HOURS)]
    sst_list = start._reduce_hourly_sst_to_daily(hourly_sst)

    return {"daily": daily, "hourly": hourly}, summit_hourly, sst_list


class _FakeResponse:
    def __init__(self, payload: dict):
        self._payload = payload

    def raise_for_status(self) -> None:
        return None

    def json(self) -> dict:
        return self._payload


def _run_both_paths(monkeypatch, name: str, lat: float, lon: float):
    elevation, elevation_source = spot_elevation.lookup_spot_elevation_m(
        name, lat, lon, start._approximate_elevation_no_network)
    point_data, summit_hourly, sst_list = _build_point_data_and_summit(lat, lon, elevation)

    monkeypatch.setattr(start, "_enhanced_prefetch_enabled", lambda spot_name: False)
    monkeypatch.setattr(start, "get_elevation", lambda lat_, lon_, source=None: elevation)

    # _get_summit_hourly_temps() sits behind a cross-request, process-wide
    # 30-minute cache (_field_cache_get/set(), shared with _compute_score_field()
    # -- see start.py's own docstring on that function). Mocking only
    # guarded_get() is not reliable here: whenever some OTHER test in the
    # same pytest process already populated that cache within the last 30
    # minutes (real wall-clock time, not something this test controls),
    # get_forecast() would silently get that stale cached summit forecast
    # instead of calling guarded_get() at all, decoupling this test's
    # fixture from what get_forecast() actually sees. Mock the function
    # itself so this test's result cannot depend on cache state left behind
    # by test execution order.
    monkeypatch.setattr(start, "_get_summit_hourly_temps", lambda source=None: summit_hourly)

    def _fake_guarded_get(url: str, *, source, logger=None, **kwargs):
        if "/v1/marine" in url:
            hourly_sst = [13.0 + (h % 5) * 0.3 for h in range(_N_HOURS)]
            return _FakeResponse({"hourly": {"sea_surface_temperature": hourly_sst}})
        return _FakeResponse({"daily": point_data["daily"], "hourly": point_data["hourly"]})

    monkeypatch.setattr(start, "guarded_get", _fake_guarded_get)

    with start.app.test_request_context(
        "/api/forecast", query_string={"lat": str(lat), "lon": str(lon), "name": name}
    ):
        live_result = start.get_forecast()
    assert not isinstance(live_result, tuple), f"get_forecast() errored for {name}: {live_result}"
    assert live_result["status"] == "success"

    job_result = cf.compute_spot_forecasts(
        {"name": name, "lat": lat, "lon": lon}, point_data, summit_hourly, sst_list,
    )
    return live_result, job_result, elevation_source


_SPOTS = [
    ("H_1631_1434", 45.1631, 141.1434),
    ("A_1783_1383", 45.1783, 141.1383),
    ("A_2417_1867", 45.2417, 141.1867),
]


@pytest.mark.parametrize("name,lat,lon", _SPOTS)
def test_batch_matches_live_for_all_7_days(monkeypatch, name, lat, lon):
    live_result, job_result, _source = _run_both_paths(monkeypatch, name, lat, lon)

    live_days = live_result["forecasts"]
    job_days = job_result["forecasts"]
    assert len(live_days) == len(job_days) == 7

    mismatches = []
    for i, (live_day, job_day) in enumerate(zip(live_days, job_days)):
        live_summary = live_day["daily_summary"]
        job_summary = job_day["daily_summary"]
        if live_summary != job_summary:
            mismatches.append((i, live_summary, job_summary))
    assert mismatches == [], (
        f"{name}: {len(mismatches)}/7 day(s) diverged between get_forecast() and "
        f"compute_spot_forecasts() given identical fixed input; first mismatch: "
        f"{mismatches[0] if mismatches else None}"
    )


@pytest.mark.parametrize("name,lat,lon", _SPOTS)
def test_h_day0_and_day3_foehn_bonus_matches_between_paths(monkeypatch, name, lat, lon):
    """Explicit check named in the Step 3b task: day0 (saturated foehn
    signal, by fixture design) and day3 (partial foehn signal) must give
    the SAME foehn_bonus on both code paths, and day0's bonus must be
    strictly greater than day3's (the fixture is designed to produce a
    non-trivial, non-saturated day3 so this assertion is not vacuous)."""
    live_result, job_result, _source = _run_both_paths(monkeypatch, name, lat, lon)

    live_day0 = live_result["forecasts"][_SATURATED_DAY]["daily_summary"]
    job_day0 = job_result["forecasts"][_SATURATED_DAY]["daily_summary"]
    live_day3 = live_result["forecasts"][_PARTIAL_DAY]["daily_summary"]
    job_day3 = job_result["forecasts"][_PARTIAL_DAY]["daily_summary"]

    assert live_day0["foehn_bonus"] == job_day0["foehn_bonus"]
    assert live_day3["foehn_bonus"] == job_day3["foehn_bonus"]
    assert live_day0["foehn_bonus"] == 15  # fixture saturates the ceiling by design
    assert 0 < live_day3["foehn_bonus"] < 15  # fixture is mid-range by design
