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
import start  # noqa: E402


# ---------------------------------------------------------------------------
# No duplicate forecast-history writes (Phase 1 Step 3b task ⑤, 2026-12-11):
# this job must never call start._save_forecast_history() -- that writes
# the protected forecast:hist:{spot_name}:{YYYYMMDD} key space (feeds
# accuracy/精度データ), and get_forecast() already calls it once per live
# request; a second, differently-timed call from this batch job would
# create a duplicate, inconsistently-timed history entry, which the hard
# constraints for this workstream forbid outright (see this module's own
# docstring).
# ---------------------------------------------------------------------------

def test_compute_spot_forecasts_never_calls_save_forecast_history(monkeypatch):
    calls = []
    monkeypatch.setattr(start, "_save_forecast_history", lambda *a, **kw: calls.append((a, kw)))

    spot = {"name": "H_0001_0001", "lat": 45.1, "lon": 141.1}
    point_data = {
        "daily": {
            "time": ["2026-08-01"],
            "temperature_2m_max": [20.0], "temperature_2m_min": [15.0],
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
    cf.compute_spot_forecasts(spot, point_data, summit_hourly=None, sst_list=[None])

    assert calls == []


def test_main_never_calls_save_forecast_history(monkeypatch):
    calls = []
    monkeypatch.setattr(start, "_save_forecast_history", lambda *a, **kw: calls.append((a, kw)))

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
    monkeypatch.setattr(
        cf, "compute_spot_forecasts",
        lambda *a, **kw: {"forecasts": [{"daily_summary": {"drying_score": 80}, "hourly_details": []}],
                           "elevation_source": "approximate"},
    )
    monkeypatch.setattr(cf, "shadow_redis_set", lambda *a, **kw: True)

    exit_code = cf.main([])

    assert exit_code == 0
    assert calls == []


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
    import start
    assert cf.SHADOW_KEY_PREFIX != start._FC_KEY_PREFIX
    assert not cf.SHADOW_KEY_PREFIX.startswith(start._FC_KEY_PREFIX)
    assert not start._FC_KEY_PREFIX.startswith(cf.SHADOW_KEY_PREFIX)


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
# Cutover-prep task A (2026-12-12): opt-in production-key write path
# (COMPUTE_WRITE_PRODUCTION_KEYS, default OFF, separate from start.py's own
# read-side FORECAST_CUTOVER_ENABLED). Covers: flag default/parsing, flag-off
# shadow-only behavior (unchanged), flag-on writes matching the reader's
# expected shape (round-trip, both directions), the stale-input gate, the
# compute-level all-or-nothing gate, the freshness fields on the payload,
# and no forecast-history duplication even with the flag on.
# ---------------------------------------------------------------------------

def test_production_keys_disabled_by_default(monkeypatch):
    monkeypatch.delenv("COMPUTE_WRITE_PRODUCTION_KEYS", raising=False)
    assert cf._production_keys_enabled() is False


@pytest.mark.parametrize("value", ["", "0", "false", "no", "off", "garbage"])
def test_production_keys_disabled_for_falsy_or_unrecognized_values(monkeypatch, value):
    monkeypatch.setenv("COMPUTE_WRITE_PRODUCTION_KEYS", value)
    assert cf._production_keys_enabled() is False


@pytest.mark.parametrize("value", ["1", "true", "True", "yes", "on"])
def test_production_keys_enabled_for_recognized_truthy_values(monkeypatch, value):
    monkeypatch.setenv("COMPUTE_WRITE_PRODUCTION_KEYS", value)
    assert cf._production_keys_enabled() is True


def test_production_key_suffix_matches_what_the_reader_builds():
    """start._read_forecast_cutover_cache() builds its Redis lookup as
    _fc_redis_get(f'forecast:{spot_name}') -- this job's own key-naming
    helper must produce the exact same suffix string, or a write here would
    silently go to a key the reader never looks at."""
    assert cf.production_key_suffix("H_1631_1434") == "forecast:H_1631_1434"


def _fresh_prefetch_meta(stale: bool = False) -> dict:
    return {"reason": "stale_hit" if stale else "hit", "age_minutes": 400 if stale else 5,
            "fetched_at": "2026-12-12T00:00:00+09:00", "stale": stale}


def test_main_writes_only_shadow_when_production_flag_is_off(monkeypatch):
    """The default (and only state this PR actually ships): flag unset ->
    jobs/compute_forecast.py never even calls start._fc_redis_set(), not
    just 'calls it and it happens to no-op'."""
    monkeypatch.delenv("COMPUTE_WRITE_PRODUCTION_KEYS", raising=False)
    spot = {"name": "H_0001_0001", "lat": 45.1, "lon": 141.1, "town": "", "district": "", "buraku": ""}
    monkeypatch.setattr(cf, "load_spots", lambda: [spot])
    monkeypatch.setattr(cf._omp, "all_spots_forecast_request", lambda spots: object())
    monkeypatch.setattr(
        cf._omp, "load_all_spots_forecast_prefetch",
        lambda req, **kw: ([{"daily": {}, "hourly": {}}], _fresh_prefetch_meta()),
    )
    monkeypatch.setattr(cf._omp, "summit_forecast_request", lambda lat, lon: object())
    monkeypatch.setattr(cf._omp, "load_prefetch", lambda req, **kw: (None, {"reason": "miss"}))
    monkeypatch.setattr(cf._omp, "marine_forecast_request", lambda lat, lon: object())
    monkeypatch.setattr(
        cf, "compute_spot_forecasts",
        lambda *a, **kw: {"forecasts": [{"daily_summary": {"drying_score": 80}, "hourly_details": [1]}],
                           "elevation_source": "approximate", "status": "success"},
    )
    monkeypatch.setattr(cf, "shadow_redis_set", lambda *a, **kw: True)
    production_calls = []
    monkeypatch.setattr(start, "_fc_redis_set", lambda *a, **kw: production_calls.append((a, kw)) or True)

    exit_code = cf.main([])

    assert exit_code == 0
    assert production_calls == []  # never even attempted while the flag is off


def test_main_writes_production_keys_when_flag_on_and_all_spots_succeed(monkeypatch):
    monkeypatch.setenv("COMPUTE_WRITE_PRODUCTION_KEYS", "true")
    spots = [
        {"name": "H_0001_0001", "lat": 45.1, "lon": 141.1, "town": "", "district": "", "buraku": ""},
        {"name": "H_0002_0002", "lat": 45.2, "lon": 141.2, "town": "", "district": "", "buraku": ""},
    ]
    monkeypatch.setattr(cf, "load_spots", lambda: spots)
    monkeypatch.setattr(cf._omp, "all_spots_forecast_request", lambda spots: object())
    monkeypatch.setattr(
        cf._omp, "load_all_spots_forecast_prefetch",
        lambda req, **kw: ([{"daily": {}, "hourly": {}}, {"daily": {}, "hourly": {}}], _fresh_prefetch_meta()),
    )
    monkeypatch.setattr(cf._omp, "summit_forecast_request", lambda lat, lon: object())
    monkeypatch.setattr(cf._omp, "load_prefetch", lambda req, **kw: (None, {"reason": "miss"}))
    monkeypatch.setattr(cf._omp, "marine_forecast_request", lambda lat, lon: object())

    def _fake_compute(spot, point_data, summit_hourly, sst_list):
        return {"forecasts": [{"daily_summary": {"drying_score": 80}, "hourly_details": [1, 2, 3]}],
                "elevation_source": "approximate", "status": "success", "location": "Rishiri Island"}

    monkeypatch.setattr(cf, "compute_spot_forecasts", _fake_compute)
    monkeypatch.setattr(cf, "shadow_redis_set", lambda *a, **kw: True)

    production_writes = {}
    monkeypatch.setattr(
        start, "_fc_redis_set",
        lambda key, data, ttl: production_writes.update({key: (data, ttl)}) or True,
    )

    exit_code = cf.main([])

    assert exit_code == 0
    assert set(production_writes.keys()) == {"forecast:H_0001_0001", "forecast:H_0002_0002"}
    for key, (data, ttl) in production_writes.items():
        # Shape the reader needs: a dict, status == 'success'.
        assert isinstance(data, dict)
        assert data["status"] == "success"
        # hourly_details must survive -- the production entry is get_forecast()'s
        # OWN full response shape, unlike the trimmed shadow payload.
        assert data["forecasts"][0]["hourly_details"] == [1, 2, 3]
        # Freshness fields (task A's explicit requirement).
        assert "generated_at" in data and data["generated_at"]
        assert data["source_fetched_at"] == "2026-12-12T00:00:00+09:00"
        # Same TTL start.py's own compute_field_grid.py writer already uses
        # for this exact purpose (12h stale-fallback window).
        assert ttl == start._FIELD_CACHE_STALE_TTL


def test_main_exit_code_reflects_production_write_failures(monkeypatch):
    """2026-12-14 fix: previously `return 0 if fail_count == 0 else 1` never
    consulted production_write_fail_count at all, so a run where EVERY
    production-key write failed (compute succeeded, shadow writes succeeded,
    but start._fc_redis_set() failed for every spot) still exited 0. That
    left CI's own job-failure signal silently green on a run that wrote
    nothing to the production cache. Here all spots compute and shadow-write
    successfully, but every _fc_redis_set() call fails -- the job must now
    exit 1 despite fail_count (shadow-side) being 0."""
    monkeypatch.setenv("COMPUTE_WRITE_PRODUCTION_KEYS", "true")
    spots = [
        {"name": "H_0001_0001", "lat": 45.1, "lon": 141.1, "town": "", "district": "", "buraku": ""},
        {"name": "H_0002_0002", "lat": 45.2, "lon": 141.2, "town": "", "district": "", "buraku": ""},
    ]
    monkeypatch.setattr(cf, "load_spots", lambda: spots)
    monkeypatch.setattr(cf._omp, "all_spots_forecast_request", lambda spots: object())
    monkeypatch.setattr(
        cf._omp, "load_all_spots_forecast_prefetch",
        lambda req, **kw: ([{"daily": {}, "hourly": {}}, {"daily": {}, "hourly": {}}], _fresh_prefetch_meta()),
    )
    monkeypatch.setattr(cf._omp, "summit_forecast_request", lambda lat, lon: object())
    monkeypatch.setattr(cf._omp, "load_prefetch", lambda req, **kw: (None, {"reason": "miss"}))
    monkeypatch.setattr(cf._omp, "marine_forecast_request", lambda lat, lon: object())
    monkeypatch.setattr(
        cf, "compute_spot_forecasts",
        lambda *a, **kw: {"forecasts": [{"daily_summary": {"drying_score": 80}, "hourly_details": [1]}],
                           "elevation_source": "approximate", "status": "success"},
    )
    monkeypatch.setattr(cf, "shadow_redis_set", lambda *a, **kw: True)  # shadow side: all succeed
    monkeypatch.setattr(start, "_fc_redis_set", lambda *a, **kw: False)  # production side: all fail

    exit_code = cf.main([])

    assert exit_code == 1


def test_main_exit_code_stays_zero_when_production_writes_all_succeed(monkeypatch):
    """Companion to the above: the fix must not make a genuinely healthy
    run (production writes all succeed) exit non-zero."""
    monkeypatch.setenv("COMPUTE_WRITE_PRODUCTION_KEYS", "true")
    spots = [{"name": "H_0001_0001", "lat": 45.1, "lon": 141.1, "town": "", "district": "", "buraku": ""}]
    monkeypatch.setattr(cf, "load_spots", lambda: spots)
    monkeypatch.setattr(cf._omp, "all_spots_forecast_request", lambda spots: object())
    monkeypatch.setattr(
        cf._omp, "load_all_spots_forecast_prefetch",
        lambda req, **kw: ([{"daily": {}, "hourly": {}}], _fresh_prefetch_meta()),
    )
    monkeypatch.setattr(cf._omp, "summit_forecast_request", lambda lat, lon: object())
    monkeypatch.setattr(cf._omp, "load_prefetch", lambda req, **kw: (None, {"reason": "miss"}))
    monkeypatch.setattr(cf._omp, "marine_forecast_request", lambda lat, lon: object())
    monkeypatch.setattr(
        cf, "compute_spot_forecasts",
        lambda *a, **kw: {"forecasts": [{"daily_summary": {"drying_score": 80}, "hourly_details": [1]}],
                           "elevation_source": "approximate", "status": "success"},
    )
    monkeypatch.setattr(cf, "shadow_redis_set", lambda *a, **kw: True)
    monkeypatch.setattr(start, "_fc_redis_set", lambda *a, **kw: True)

    assert cf.main([]) == 0


def test_main_skips_production_write_when_input_is_stale(monkeypatch):
    """Cutover-prep task A's SECOND, stricter freshness gate: even though
    the existing shadow-write gate tolerates 'stale but still within the
    12h ceiling' input (stale_hit), the production-key path must not."""
    monkeypatch.setenv("COMPUTE_WRITE_PRODUCTION_KEYS", "true")
    spot = {"name": "H_0001_0001", "lat": 45.1, "lon": 141.1, "town": "", "district": "", "buraku": ""}
    monkeypatch.setattr(cf, "load_spots", lambda: [spot])
    monkeypatch.setattr(cf._omp, "all_spots_forecast_request", lambda spots: object())
    monkeypatch.setattr(
        cf._omp, "load_all_spots_forecast_prefetch",
        lambda req, **kw: ([{"daily": {}, "hourly": {}}], _fresh_prefetch_meta(stale=True)),
    )
    monkeypatch.setattr(cf._omp, "summit_forecast_request", lambda lat, lon: object())
    monkeypatch.setattr(cf._omp, "load_prefetch", lambda req, **kw: (None, {"reason": "miss"}))
    monkeypatch.setattr(cf._omp, "marine_forecast_request", lambda lat, lon: object())
    monkeypatch.setattr(
        cf, "compute_spot_forecasts",
        lambda *a, **kw: {"forecasts": [{"daily_summary": {"drying_score": 80}, "hourly_details": [1]}],
                           "elevation_source": "approximate", "status": "success"},
    )
    shadow_calls = []
    monkeypatch.setattr(cf, "shadow_redis_set", lambda key, data, **kw: shadow_calls.append(key) or True)
    production_calls = []
    monkeypatch.setattr(start, "_fc_redis_set", lambda *a, **kw: production_calls.append(a) or True)

    exit_code = cf.main([])

    assert exit_code == 0
    assert production_calls == []  # blocked by input staleness
    assert shadow_calls == [cf.shadow_key("H_0001_0001")]  # shadow write unaffected


def test_main_skips_production_write_when_any_spot_compute_fails(monkeypatch):
    """Compute-level all-or-nothing: one spot's compute_spot_forecasts()
    raising must block production writes for every spot this run, not just
    the one that failed. The shadow write for the spot(s) that DID succeed
    is unaffected -- it already happened per-spot, independent of this."""
    monkeypatch.setenv("COMPUTE_WRITE_PRODUCTION_KEYS", "true")
    spots = [
        {"name": "H_OK", "lat": 45.1, "lon": 141.1, "town": "", "district": "", "buraku": ""},
        {"name": "H_BAD", "lat": 45.2, "lon": 141.2, "town": "", "district": "", "buraku": ""},
    ]
    monkeypatch.setattr(cf, "load_spots", lambda: spots)
    monkeypatch.setattr(cf._omp, "all_spots_forecast_request", lambda spots: object())
    monkeypatch.setattr(
        cf._omp, "load_all_spots_forecast_prefetch",
        lambda req, **kw: ([{"daily": {}, "hourly": {}}, {"daily": {}, "hourly": {}}], _fresh_prefetch_meta()),
    )
    monkeypatch.setattr(cf._omp, "summit_forecast_request", lambda lat, lon: object())
    monkeypatch.setattr(cf._omp, "load_prefetch", lambda req, **kw: (None, {"reason": "miss"}))
    monkeypatch.setattr(cf._omp, "marine_forecast_request", lambda lat, lon: object())

    def _fake_compute(spot, point_data, summit_hourly, sst_list):
        if spot["name"] == "H_BAD":
            raise ValueError("synthetic compute failure")
        return {"forecasts": [{"daily_summary": {"drying_score": 80}, "hourly_details": [1]}],
                "elevation_source": "approximate", "status": "success"}

    monkeypatch.setattr(cf, "compute_spot_forecasts", _fake_compute)
    shadow_calls = []
    monkeypatch.setattr(cf, "shadow_redis_set", lambda key, data, **kw: shadow_calls.append(key) or True)
    production_calls = []
    monkeypatch.setattr(start, "_fc_redis_set", lambda *a, **kw: production_calls.append(a) or True)

    exit_code = cf.main([])

    assert exit_code == 1  # the existing exit-code contract (fail_count > 0) is unchanged
    assert production_calls == []  # blocked -- H_OK alone must not get a production write
    assert shadow_calls == [cf.shadow_key("H_OK")]  # H_OK's shadow write still happened


def test_production_write_payload_is_readable_by_read_forecast_cutover_cache(monkeypatch):
    """Both directions of task A's round-trip requirement: write via
    jobs/compute_forecast.py's own _write_production_keys() (the exact
    function main() calls), then read the SAME stored value back through
    start._read_forecast_cutover_cache() -- the real function, not a
    mock -- and confirm it is accepted as a hit. Proves the writer's key
    suffix and the reader's key suffix are the same string, and that the
    writer's payload shape (status == 'success') is exactly what the
    reader requires."""
    fake_store: dict[str, dict] = {}

    def _fake_fc_redis_set(key: str, data, ttl: int) -> bool:
        fake_store[f"{start._FC_KEY_PREFIX}{key}"] = data
        return True

    monkeypatch.setattr(start, "_fc_redis_set", _fake_fc_redis_set)

    payload = {
        "location": "Rishiri Island",
        "forecasts": [{"daily_summary": {"drying_score": 80}, "hourly_details": [1, 2, 3]}],
        "status": "success",
        "generated_at": "2026-12-12T09:00:00+09:00",
        "source_fetched_at": "2026-12-12T08:30:00+09:00",
    }
    written, failed = cf._write_production_keys({"H_0001_0001": payload})
    assert written == 1
    assert failed == 0

    def _fake_fc_redis_get(key: str):
        return fake_store.get(f"{start._FC_KEY_PREFIX}{key}")

    monkeypatch.setattr(start, "_fc_redis_get", _fake_fc_redis_get)

    result = start._read_forecast_cutover_cache("H_0001_0001")

    assert result == payload
    assert result["status"] == "success"
    assert result["forecasts"][0]["hourly_details"] == [1, 2, 3]


def test_write_production_keys_continues_past_individual_write_failures(monkeypatch):
    """_write_production_keys() itself is NOT atomic across keys (documented
    limitation, see module docstring) -- one failed start._fc_redis_set()
    call must not stop the rest of the batch from being attempted."""
    call_count = {"n": 0}

    def _flaky_fc_redis_set(key, data, ttl):
        call_count["n"] += 1
        return call_count["n"] != 2  # the 2nd call fails, all others succeed

    monkeypatch.setattr(start, "_fc_redis_set", _flaky_fc_redis_set)

    payloads = {f"H_{i:04d}": {"status": "success", "forecasts": []} for i in range(5)}
    written, failed = cf._write_production_keys(payloads)

    assert written == 4
    assert failed == 1
    assert call_count["n"] == 5  # all 5 were attempted despite the 1 failure


def test_run_summary_log_includes_production_and_compute_fail_accounting_fields(monkeypatch):
    """Task B's run_summary audit: the fields a human (or a future
    automated check) needs for success-rate accounting -- spots_total vs.
    spots_written, compute_fail_count split out from the combined
    fail_count, all_spots_forecast_stale, and the new production_* fields --
    must all be present on every run_summary line, flag on or off."""
    monkeypatch.setenv("COMPUTE_WRITE_PRODUCTION_KEYS", "true")
    spots = [
        {"name": "H_OK", "lat": 45.1, "lon": 141.1, "town": "", "district": "", "buraku": ""},
        {"name": "H_BAD", "lat": 45.2, "lon": 141.2, "town": "", "district": "", "buraku": ""},
    ]
    monkeypatch.setattr(cf, "load_spots", lambda: spots)
    monkeypatch.setattr(cf._omp, "all_spots_forecast_request", lambda spots: object())
    monkeypatch.setattr(
        cf._omp, "load_all_spots_forecast_prefetch",
        lambda req, **kw: ([{"daily": {}, "hourly": {}}, {"daily": {}, "hourly": {}}], _fresh_prefetch_meta()),
    )
    monkeypatch.setattr(cf._omp, "summit_forecast_request", lambda lat, lon: object())
    monkeypatch.setattr(cf._omp, "load_prefetch", lambda req, **kw: (None, {"reason": "miss"}))
    monkeypatch.setattr(cf._omp, "marine_forecast_request", lambda lat, lon: object())

    def _fake_compute(spot, point_data, summit_hourly, sst_list):
        if spot["name"] == "H_BAD":
            raise ValueError("synthetic compute failure")
        return {"forecasts": [{"daily_summary": {"drying_score": 80}, "hourly_details": [1]}],
                "elevation_source": "approximate", "status": "success"}

    monkeypatch.setattr(cf, "compute_spot_forecasts", _fake_compute)
    monkeypatch.setattr(cf, "shadow_redis_set", lambda *a, **kw: True)
    monkeypatch.setattr(start, "_fc_redis_set", lambda *a, **kw: True)

    log_events = []
    monkeypatch.setattr(cf, "log_event", lambda **fields: log_events.append(fields))

    exit_code = cf.main([])

    assert exit_code == 1  # unaffected by adding this logging -- same contract as before
    run_summary = [e for e in log_events if e.get("event") == "run_summary"]
    assert len(run_summary) == 1
    summary = run_summary[0]
    assert summary["spots_total"] == 2
    assert summary["compute_fail_count"] == 1
    assert summary["all_spots_forecast_stale"] is False
    assert summary["production_keys_enabled"] is True
    # Blocked by the compute failure -- the all-or-nothing gate, confirmed via the log line.
    assert summary["production_blocked_reason"] == "partial_compute_failure"
    assert summary["production_spots_written"] == 0
    assert summary["production_spots_failed"] == 0


def test_run_summary_log_reports_input_stale_block_reason(monkeypatch):
    monkeypatch.setenv("COMPUTE_WRITE_PRODUCTION_KEYS", "true")
    spot = {"name": "H_0001_0001", "lat": 45.1, "lon": 141.1, "town": "", "district": "", "buraku": ""}
    monkeypatch.setattr(cf, "load_spots", lambda: [spot])
    monkeypatch.setattr(cf._omp, "all_spots_forecast_request", lambda spots: object())
    monkeypatch.setattr(
        cf._omp, "load_all_spots_forecast_prefetch",
        lambda req, **kw: ([{"daily": {}, "hourly": {}}], _fresh_prefetch_meta(stale=True)),
    )
    monkeypatch.setattr(cf._omp, "summit_forecast_request", lambda lat, lon: object())
    monkeypatch.setattr(cf._omp, "load_prefetch", lambda req, **kw: (None, {"reason": "miss"}))
    monkeypatch.setattr(cf._omp, "marine_forecast_request", lambda lat, lon: object())
    monkeypatch.setattr(
        cf, "compute_spot_forecasts",
        lambda *a, **kw: {"forecasts": [{"daily_summary": {"drying_score": 80}, "hourly_details": [1]}],
                           "elevation_source": "approximate", "status": "success"},
    )
    monkeypatch.setattr(cf, "shadow_redis_set", lambda *a, **kw: True)
    monkeypatch.setattr(start, "_fc_redis_set", lambda *a, **kw: True)

    log_events = []
    monkeypatch.setattr(cf, "log_event", lambda **fields: log_events.append(fields))

    exit_code = cf.main([])

    assert exit_code == 0
    summary = [e for e in log_events if e.get("event") == "run_summary"][0]
    assert summary["all_spots_forecast_stale"] is True
    assert summary["production_blocked_reason"] == "input_stale"
    assert summary["production_spots_written"] == 0


def test_run_summary_log_fields_present_with_production_flag_off(monkeypatch):
    """Even with the flag off (the default), the new accounting fields must
    still be present on the log line -- just with values that make the
    'disabled' state unambiguous (enabled=False, blocked_reason=None,
    written=0, failed=0) -- never simply absent."""
    monkeypatch.delenv("COMPUTE_WRITE_PRODUCTION_KEYS", raising=False)
    spot = {"name": "H_0001_0001", "lat": 45.1, "lon": 141.1, "town": "", "district": "", "buraku": ""}
    monkeypatch.setattr(cf, "load_spots", lambda: [spot])
    monkeypatch.setattr(cf._omp, "all_spots_forecast_request", lambda spots: object())
    monkeypatch.setattr(
        cf._omp, "load_all_spots_forecast_prefetch",
        lambda req, **kw: ([{"daily": {}, "hourly": {}}], _fresh_prefetch_meta()),
    )
    monkeypatch.setattr(cf._omp, "summit_forecast_request", lambda lat, lon: object())
    monkeypatch.setattr(cf._omp, "load_prefetch", lambda req, **kw: (None, {"reason": "miss"}))
    monkeypatch.setattr(cf._omp, "marine_forecast_request", lambda lat, lon: object())
    monkeypatch.setattr(
        cf, "compute_spot_forecasts",
        lambda *a, **kw: {"forecasts": [{"daily_summary": {"drying_score": 80}, "hourly_details": [1]}],
                           "elevation_source": "approximate", "status": "success"},
    )
    monkeypatch.setattr(cf, "shadow_redis_set", lambda *a, **kw: True)
    production_calls = []
    monkeypatch.setattr(start, "_fc_redis_set", lambda *a, **kw: production_calls.append(a) or True)

    log_events = []
    monkeypatch.setattr(cf, "log_event", lambda **fields: log_events.append(fields))

    exit_code = cf.main([])

    assert exit_code == 0
    assert production_calls == []
    summary = [e for e in log_events if e.get("event") == "run_summary"][0]
    assert summary["production_keys_enabled"] is False
    assert summary["production_blocked_reason"] is None
    assert summary["production_spots_written"] == 0
    assert summary["production_spots_failed"] == 0
    assert summary["compute_fail_count"] == 0


def test_main_never_calls_save_forecast_history_even_with_production_keys_enabled(monkeypatch):
    monkeypatch.setenv("COMPUTE_WRITE_PRODUCTION_KEYS", "true")
    calls = []
    monkeypatch.setattr(start, "_save_forecast_history", lambda *a, **kw: calls.append((a, kw)))

    spot = {"name": "H_0001_0001", "lat": 45.1, "lon": 141.1, "town": "", "district": "", "buraku": ""}
    monkeypatch.setattr(cf, "load_spots", lambda: [spot])
    monkeypatch.setattr(cf._omp, "all_spots_forecast_request", lambda spots: object())
    monkeypatch.setattr(
        cf._omp, "load_all_spots_forecast_prefetch",
        lambda req, **kw: ([{"daily": {}, "hourly": {}}], _fresh_prefetch_meta()),
    )
    monkeypatch.setattr(cf._omp, "summit_forecast_request", lambda lat, lon: object())
    monkeypatch.setattr(cf._omp, "load_prefetch", lambda req, **kw: (None, {"reason": "miss"}))
    monkeypatch.setattr(cf._omp, "marine_forecast_request", lambda lat, lon: object())
    monkeypatch.setattr(
        cf, "compute_spot_forecasts",
        lambda *a, **kw: {"forecasts": [{"daily_summary": {"drying_score": 80}, "hourly_details": []}],
                           "elevation_source": "approximate", "status": "success"},
    )
    monkeypatch.setattr(cf, "shadow_redis_set", lambda *a, **kw: True)
    monkeypatch.setattr(start, "_fc_redis_set", lambda *a, **kw: True)

    exit_code = cf.main([])

    assert exit_code == 0
    assert calls == []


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
