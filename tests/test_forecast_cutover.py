"""
Phase 1 Step 3b, task ⑥ (2026-12-11): production-cutover scaffold for
get_forecast() -- an opt-in, default-OFF flag (FORECAST_CUTOVER_ENABLED)
plus a read-only cache-check at the top of get_forecast(), implemented and
tested here, but NOT switched on: no code in this PR sets the env var, and
jobs/compute_forecast.py still writes ONLY to the shadow namespace
(SHADOW_KEY_PREFIX), never to this cache's key space -- see
start.py's _forecast_cutover_enabled()/_read_forecast_cutover_cache()
docstrings and jobs/compute_forecast.py's own module docstring.

Covers:
  - the flag is off by default and with any unrecognized value
  - when off, get_forecast() calls _read_forecast_cutover_cache() zero
    times (not just "ignores its result") -- proves the live/prefetch
    path below is truly unreached-by-this-change, not merely overridden
    by a cache miss
  - when on with a cache hit, get_forecast() returns the cached payload
    directly, with zero live Open-Meteo network calls
  - when on with a cache miss (or a malformed/non-success cached value),
    get_forecast() falls through to the pre-existing live path unchanged
  - _read_forecast_cutover_cache() never raises, even if the underlying
    Redis read raises

Run from project root:
    python -m pytest tests/test_forecast_cutover.py -v
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import start  # noqa: E402

TEST_LAT = 45.1631
TEST_LON = 141.1434
TEST_NAME = "H_1631_1434"


def test_cutover_disabled_by_default(monkeypatch):
    monkeypatch.delenv("FORECAST_CUTOVER_ENABLED", raising=False)
    assert start._forecast_cutover_enabled() is False


@pytest.mark.parametrize("value", ["", "0", "false", "no", "off", "garbage"])
def test_cutover_disabled_for_falsy_or_unrecognized_values(monkeypatch, value):
    monkeypatch.setenv("FORECAST_CUTOVER_ENABLED", value)
    assert start._forecast_cutover_enabled() is False


@pytest.mark.parametrize("value", ["1", "true", "True", "yes", "on"])
def test_cutover_enabled_for_recognized_truthy_values(monkeypatch, value):
    monkeypatch.setenv("FORECAST_CUTOVER_ENABLED", value)
    assert start._forecast_cutover_enabled() is True


def test_read_cutover_cache_returns_none_for_empty_spot_name():
    assert start._read_forecast_cutover_cache("") is None


def test_read_cutover_cache_returns_none_on_redis_exception(monkeypatch):
    monkeypatch.setattr(start, "_fc_redis_get", lambda key: (_ for _ in ()).throw(RuntimeError("boom")))
    assert start._read_forecast_cutover_cache(TEST_NAME) is None


def test_read_cutover_cache_returns_none_for_non_dict_value(monkeypatch):
    monkeypatch.setattr(start, "_fc_redis_get", lambda key: "not-a-dict")
    assert start._read_forecast_cutover_cache(TEST_NAME) is None


def test_read_cutover_cache_returns_none_for_non_success_status(monkeypatch):
    monkeypatch.setattr(start, "_fc_redis_get", lambda key: {"status": "error"})
    assert start._read_forecast_cutover_cache(TEST_NAME) is None


def test_read_cutover_cache_returns_dict_on_hit(monkeypatch):
    cached = {"status": "success", "forecasts": [{"daily_summary": {"drying_score": 77}}]}
    seen_keys = []
    monkeypatch.setattr(start, "_fc_redis_get", lambda key: seen_keys.append(key) or cached)
    result = start._read_forecast_cutover_cache(TEST_NAME)
    assert result == cached
    assert seen_keys == [f"forecast:{TEST_NAME}"]


def test_get_forecast_never_reads_cutover_cache_when_flag_is_off(monkeypatch):
    """The core safety property: with the flag off (the only state this PR
    actually ships), get_forecast() must not even ATTEMPT a cutover-cache
    read -- not "read it and ignore a miss", but never call it at all, so
    this change cannot alter behavior for any request in production today."""
    monkeypatch.delenv("FORECAST_CUTOVER_ENABLED", raising=False)
    calls = []
    monkeypatch.setattr(start, "_read_forecast_cutover_cache", lambda name: calls.append(name) or None)
    monkeypatch.setattr(start, "_enhanced_prefetch_enabled", lambda name: False)

    class _FakeResponse:
        def raise_for_status(self):
            return None

        def json(self):
            return {
                "daily": {
                    "time": ["2026-08-01"], "temperature_2m_max": [20.0], "temperature_2m_min": [15.0],
                    "relative_humidity_2m_mean": [60.0], "wind_speed_10m_max": [10.0],
                    "precipitation_probability_max": [10],
                },
                "hourly": {k: [0.0] * 24 for k in (
                    "temperature_2m", "relative_humidity_2m", "wind_speed_10m", "wind_direction_10m",
                    "cloud_cover", "shortwave_radiation", "direct_radiation", "pressure_msl",
                    "precipitation", "precipitation_probability", "cape",
                    "temperature_700hPa", "relative_humidity_700hPa", "wind_speed_700hPa", "wind_direction_700hPa",
                    "temperature_850hPa", "relative_humidity_850hPa", "wind_speed_850hPa", "wind_direction_850hPa",
                    "dewpoint_2m", "surface_pressure",
                )},
            }

    monkeypatch.setattr(start, "get_elevation", lambda lat, lon, source=None: 0.0)
    monkeypatch.setattr(start, "_get_summit_hourly_temps", lambda source=None: None)
    monkeypatch.setattr(start, "guarded_get", lambda url, *, source, logger=None, **kw: _FakeResponse())

    with start.app.test_request_context(
        "/api/forecast", query_string={"lat": str(TEST_LAT), "lon": str(TEST_LON), "name": TEST_NAME}
    ):
        result = start.get_forecast()

    assert calls == []  # never even attempted while the flag is off
    assert not isinstance(result, tuple)
    assert result["status"] == "success"


def test_get_forecast_returns_cached_payload_directly_when_flag_on_and_cache_hits(monkeypatch):
    monkeypatch.setenv("FORECAST_CUTOVER_ENABLED", "true")
    cached = {"status": "success", "forecasts": [{"daily_summary": {"drying_score": 91}}]}
    monkeypatch.setattr(start, "_read_forecast_cutover_cache", lambda name: cached if name == TEST_NAME else None)

    live_path_called = []
    monkeypatch.setattr(start, "_enhanced_prefetch_enabled", lambda name: live_path_called.append(1) or False)

    with start.app.test_request_context(
        "/api/forecast", query_string={"lat": str(TEST_LAT), "lon": str(TEST_LON), "name": TEST_NAME}
    ):
        result = start.get_forecast()

    assert result is cached
    assert live_path_called == []  # the whole live/prefetch path below was skipped entirely


def test_get_forecast_falls_through_to_live_path_when_flag_on_but_cache_misses(monkeypatch):
    monkeypatch.setenv("FORECAST_CUTOVER_ENABLED", "true")
    monkeypatch.setattr(start, "_read_forecast_cutover_cache", lambda name: None)
    monkeypatch.setattr(start, "_enhanced_prefetch_enabled", lambda name: False)

    class _FakeResponse:
        def raise_for_status(self):
            return None

        def json(self):
            return {
                "daily": {
                    "time": ["2026-08-01"], "temperature_2m_max": [20.0], "temperature_2m_min": [15.0],
                    "relative_humidity_2m_mean": [60.0], "wind_speed_10m_max": [10.0],
                    "precipitation_probability_max": [10],
                },
                "hourly": {k: [0.0] * 24 for k in (
                    "temperature_2m", "relative_humidity_2m", "wind_speed_10m", "wind_direction_10m",
                    "cloud_cover", "shortwave_radiation", "direct_radiation", "pressure_msl",
                    "precipitation", "precipitation_probability", "cape",
                    "temperature_700hPa", "relative_humidity_700hPa", "wind_speed_700hPa", "wind_direction_700hPa",
                    "temperature_850hPa", "relative_humidity_850hPa", "wind_speed_850hPa", "wind_direction_850hPa",
                    "dewpoint_2m", "surface_pressure",
                )},
            }

    monkeypatch.setattr(start, "get_elevation", lambda lat, lon, source=None: 0.0)
    monkeypatch.setattr(start, "_get_summit_hourly_temps", lambda source=None: None)
    monkeypatch.setattr(start, "guarded_get", lambda url, *, source, logger=None, **kw: _FakeResponse())

    with start.app.test_request_context(
        "/api/forecast", query_string={"lat": str(TEST_LAT), "lon": str(TEST_LON), "name": TEST_NAME}
    ):
        result = start.get_forecast()

    assert not isinstance(result, tuple)
    assert result["status"] == "success"
    assert len(result["forecasts"]) == 1
