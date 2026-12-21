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


# ---------------------------------------------------------------------------
# Cutover-prep task B (2026-12-12): observability logging, zero behavior
# change. Covers: _log_forecast_cache_event() itself never raises; the three
# top-level decisions get_forecast() logs (flag_off/cache_hit/cache_miss);
# _read_forecast_cutover_cache()'s own, more detailed per-call reason log;
# and that every return value from this scaffold is completely unchanged by
# adding this logging (the functional tests above already prove this for
# get_forecast() itself -- these add the same proof for the reader).
# ---------------------------------------------------------------------------

def test_log_forecast_cache_event_never_raises_even_if_logger_raises(monkeypatch):
    monkeypatch.setattr(
        start._FORECAST_CACHE_LOGGER, "info", lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("boom"))
    )
    start._log_forecast_cache_event(reason="hit")  # must not raise


def test_log_forecast_cache_event_emits_one_json_line_via_dedicated_logger(monkeypatch):
    calls = []
    monkeypatch.setattr(start._FORECAST_CACHE_LOGGER, "info", lambda *args: calls.append(args))
    start._log_forecast_cache_event(layer="reader", spot_name="H_1631_1434", reason="hit")

    assert len(calls) == 1
    fmt, payload_json = calls[0]
    assert fmt == "[forecast_cache] %s"
    payload = start.json.loads(payload_json)
    assert payload["event"] == "forecast_cache_decision"
    assert payload["layer"] == "reader"
    assert payload["spot_name"] == "H_1631_1434"
    assert payload["reason"] == "hit"


def test_forecast_cache_logger_effective_level_is_info():
    # Regression test for the 2026-12-14 fix: app.logger.info() was
    # silently dropped under gunicorn in production because nothing set
    # its level below the Python default of WARNING. The dedicated
    # _FORECAST_CACHE_LOGGER must have an effective level of INFO
    # (configured once at module load by _configure_forecast_cache_logger())
    # so this observability logging actually surfaces in production, not
    # just in a test environment that happens to have DEBUG/INFO configured
    # some other way.
    assert start._FORECAST_CACHE_LOGGER.getEffectiveLevel() == start.logging.INFO
    assert start._FORECAST_CACHE_LOGGER.propagate is False


def test_forecast_cache_logger_handler_uses_jst_formatter():
    # Cloudflare切替前修正2 (2026-12-20, Codexレビュー指摘でPR #40未対応だった
    # 点): asctimeのタイムゾーンが明示されていなかった(Render本番のgunicorn
    # ワーカーはUTCで動くため、サーバーのローカル時刻をそのまま出していると
    # 実質UTCになり、JSTだと誤認されかねなかった)。_JstLogFormatterへの切替
    # を固定するリグレッションテスト。
    assert len(start._FORECAST_CACHE_LOGGER.handlers) >= 1
    # pytest's own log-capturing plugin may attach additional handlers of
    # its own (e.g. live-logging) directly to this logger regardless of
    # propagate=False -- only the handler _configure_forecast_cache_logger()
    # itself installed is asserted on here.
    assert any(
        isinstance(handler.formatter, start._JstLogFormatter)
        for handler in start._FORECAST_CACHE_LOGGER.handlers
    )


def test_jst_log_formatter_appends_explicit_jst_offset_regardless_of_local_tz():
    formatter = start._JstLogFormatter('%(asctime)s %(levelname)s %(message)s')
    record = start.logging.LogRecord(
        name='test', level=start.logging.INFO, pathname=__file__, lineno=1,
        msg='irrelevant', args=(), exc_info=None,
    )
    # A known UNIX timestamp: 2026-01-01T00:00:00Z == 2026-01-01T09:00:00+09:00.
    record.created = start.datetime(2026, 1, 1, 0, 0, 0, tzinfo=start.timezone.utc).timestamp()
    rendered = formatter.formatTime(record)
    assert rendered == '2026-01-01 09:00:00,000+09:00'


def test_jst_log_formatter_does_not_change_log_line_format_otherwise(monkeypatch):
    # The required format-preservation check: only asctime's own content
    # changes (now JST + explicit +09:00 offset); the overall log line
    # shape ('%(asctime)s %(levelname)s [forecast_cache] <json>') is
    # unchanged.
    calls = []
    monkeypatch.setattr(start._FORECAST_CACHE_LOGGER, 'info', lambda *args: calls.append(args))
    start._log_forecast_cache_event(layer='reader', spot_name='H_1631_1434', reason='hit')
    assert len(calls) == 1
    fmt, payload_json = calls[0]
    assert fmt == '[forecast_cache] %s'
    jst_handlers = [
        h for h in start._FORECAST_CACHE_LOGGER.handlers
        if isinstance(h.formatter, start._JstLogFormatter)
    ]
    assert len(jst_handlers) == 1
    assert jst_handlers[0].formatter._fmt == '%(asctime)s %(levelname)s %(message)s'


def test_read_cutover_cache_logs_no_cache_entry_on_genuine_miss(monkeypatch):
    log_calls = []
    monkeypatch.setattr(start, "_log_forecast_cache_event", lambda **fields: log_calls.append(fields))
    monkeypatch.setattr(start, "_fc_redis_get", lambda key: None)

    result = start._read_forecast_cutover_cache(TEST_NAME)

    assert result is None  # return value unchanged by adding this logging
    assert len(log_calls) == 1
    assert log_calls[0]["reason"] == "no_cache_entry"
    assert log_calls[0]["spot_name"] == TEST_NAME


def test_read_cutover_cache_logs_error_on_redis_exception(monkeypatch):
    log_calls = []
    monkeypatch.setattr(start, "_log_forecast_cache_event", lambda **fields: log_calls.append(fields))
    monkeypatch.setattr(start, "_fc_redis_get", lambda key: (_ for _ in ()).throw(RuntimeError("boom")))

    result = start._read_forecast_cutover_cache(TEST_NAME)

    assert result is None
    assert log_calls == [{"layer": "reader", "spot_name": TEST_NAME, "reason": "error", "detail": "redis_exception"}]


def test_read_cutover_cache_logs_malformed_for_non_dict_value(monkeypatch):
    log_calls = []
    monkeypatch.setattr(start, "_log_forecast_cache_event", lambda **fields: log_calls.append(fields))
    monkeypatch.setattr(start, "_fc_redis_get", lambda key: "not-a-dict")

    result = start._read_forecast_cutover_cache(TEST_NAME)

    assert result is None
    assert log_calls == [{"layer": "reader", "spot_name": TEST_NAME, "reason": "malformed", "detail": "not_a_dict"}]


def test_read_cutover_cache_logs_malformed_for_non_success_status(monkeypatch):
    log_calls = []
    monkeypatch.setattr(start, "_log_forecast_cache_event", lambda **fields: log_calls.append(fields))
    monkeypatch.setattr(start, "_fc_redis_get", lambda key: {"status": "error"})

    result = start._read_forecast_cutover_cache(TEST_NAME)

    assert result is None
    assert log_calls == [{"layer": "reader", "spot_name": TEST_NAME, "reason": "malformed", "detail": "non_success_status"}]


def test_read_cutover_cache_logs_malformed_for_empty_spot_name(monkeypatch):
    log_calls = []
    monkeypatch.setattr(start, "_log_forecast_cache_event", lambda **fields: log_calls.append(fields))

    result = start._read_forecast_cutover_cache("")

    assert result is None
    assert log_calls == [{"layer": "reader", "spot_name": "", "reason": "malformed", "detail": "empty_spot_name"}]


def test_read_cutover_cache_logs_hit_with_age_and_stale_false_for_fresh_entry(monkeypatch):
    log_calls = []
    monkeypatch.setattr(start, "_log_forecast_cache_event", lambda **fields: log_calls.append(fields))
    fresh_generated_at = start.datetime.now(start.JST).isoformat()
    cached = {"status": "success", "generated_at": fresh_generated_at, "forecasts": []}
    monkeypatch.setattr(start, "_fc_redis_get", lambda key: cached)

    result = start._read_forecast_cutover_cache(TEST_NAME)

    assert result == cached  # return value unchanged by adding this logging
    assert len(log_calls) == 1
    assert log_calls[0]["reason"] == "hit"
    assert log_calls[0]["generated_at"] == fresh_generated_at
    assert log_calls[0]["age_minutes"] == 0
    assert log_calls[0]["stale"] is False


def test_read_cutover_cache_logs_hit_with_stale_true_for_old_entry(monkeypatch):
    log_calls = []
    monkeypatch.setattr(start, "_log_forecast_cache_event", lambda **fields: log_calls.append(fields))
    old_generated_at = (start.datetime.now(start.JST) - start.timedelta(hours=3)).isoformat()
    cached = {"status": "success", "generated_at": old_generated_at, "forecasts": []}
    monkeypatch.setattr(start, "_fc_redis_get", lambda key: cached)

    result = start._read_forecast_cutover_cache(TEST_NAME)

    assert result == cached
    assert log_calls[0]["reason"] == "hit"
    assert log_calls[0]["age_minutes"] >= 179
    assert log_calls[0]["stale"] is True  # past _FORECAST_CUTOVER_LOG_STALE_THRESHOLD_MINUTES (60), purely descriptive


def test_read_cutover_cache_logs_hit_with_none_age_when_generated_at_missing(monkeypatch):
    log_calls = []
    monkeypatch.setattr(start, "_log_forecast_cache_event", lambda **fields: log_calls.append(fields))
    cached = {"status": "success", "forecasts": []}  # no generated_at at all
    monkeypatch.setattr(start, "_fc_redis_get", lambda key: cached)

    result = start._read_forecast_cutover_cache(TEST_NAME)

    assert result == cached  # still a valid hit -- missing generated_at is a logging-only gap, never a rejection
    assert log_calls[0]["reason"] == "hit"
    assert log_calls[0]["age_minutes"] is None
    assert log_calls[0]["stale"] is False


def test_get_forecast_logs_flag_off_decision_without_calling_reader(monkeypatch):
    log_calls = []
    monkeypatch.setattr(start, "_log_forecast_cache_event", lambda **fields: log_calls.append(fields))
    monkeypatch.delenv("FORECAST_CUTOVER_ENABLED", raising=False)
    reader_calls = []
    monkeypatch.setattr(start, "_read_forecast_cutover_cache", lambda name: reader_calls.append(name) or None)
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

    assert reader_calls == []  # core safety property unaffected by adding logging
    assert result["status"] == "success"
    assert log_calls == [{"layer": "caller", "spot_name": TEST_NAME, "decision": "flag_off", "path": "live"}]


def test_get_forecast_logs_cache_hit_decision(monkeypatch):
    log_calls = []
    monkeypatch.setattr(start, "_log_forecast_cache_event", lambda **fields: log_calls.append(fields))
    monkeypatch.setenv("FORECAST_CUTOVER_ENABLED", "true")
    cached = {"status": "success", "forecasts": [{"daily_summary": {"drying_score": 91}}]}
    monkeypatch.setattr(start, "_read_forecast_cutover_cache", lambda name: cached if name == TEST_NAME else None)
    monkeypatch.setattr(start, "_enhanced_prefetch_enabled", lambda name: False)

    with start.app.test_request_context(
        "/api/forecast", query_string={"lat": str(TEST_LAT), "lon": str(TEST_LON), "name": TEST_NAME}
    ):
        result = start.get_forecast()

    assert result is cached  # return value unchanged by adding this logging
    assert log_calls == [{"layer": "caller", "spot_name": TEST_NAME, "decision": "cache_hit", "path": "cache"}]


def test_get_forecast_logs_cache_miss_decision_then_falls_through(monkeypatch):
    log_calls = []
    monkeypatch.setattr(start, "_log_forecast_cache_event", lambda **fields: log_calls.append(fields))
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

    assert result["status"] == "success"
    assert log_calls == [{"layer": "caller", "spot_name": TEST_NAME, "decision": "cache_miss", "path": "live"}]
