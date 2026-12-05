"""
Local, offline equivalence check for jobs/compute_field_grid.py after the
2026-12-05 bandwidth/correctness follow-up (items 1 SST prefetch, 2
freshness gate, 3a in-process memoization). The real end-to-end check
(comparing this job's output against Render's live /api/analysis/field) is
jobs/shadow_compare_field_grid.py, which needs live network access to both
Upstash and the production Render URL -- neither available in a sandboxed
CI/dev environment. This file instead proves, with fixed mocked inputs,
that the three changes are behaviorally equivalent to the pre-fix code
exactly where they are supposed to be, and only diverge where the fix is
intentionally changing behavior:

  - Item 3a (memoization) must be a pure performance change: for a FIXED
    raw prefetch snapshot, compute_and_cache_all() must produce byte-for-
    byte identical output whether the memoizing wrapper is active or every
    (type, day[, hour]) entry independently calls the real loader (the
    pre-3a behavior). This is the main equivalence claim for item 5.

  - Item 1 (SST) must degrade to the exact pre-fix output ([None] * 7, the
    same unconditional stub compute_field_grid.py used before) whenever no
    SST prefetch snapshot exists yet (cold start) -- i.e. it is a strict
    superset of the old behavior, never a regression for the common case
    where the dedicated SST prefetch (added alongside this fix, in the
    same PR) hasn't run yet.

  - Item 2 (freshness gate) is an intentional behavior CHANGE, not
    something to prove equivalent -- its own tests
    (tests/test_compute_field_grid_freshness.py) already cover the new
    behavior directly.

Uses the shared `compute_field_grid_module` fixture (tests/conftest.py).

Run from project root:
    python -m pytest tests/test_compute_field_grid_equivalence.py -v
"""
import copy


def _make_fixed_field_grid_snapshot(cfg):
    """One deterministic, fully-populated 49-point raw response -- same
    shape jobs/fetch_field_grid_cache.py stores, same shape
    tests/test_open_meteo_prefetch.py's sample_field_grid_response() uses."""
    import open_meteo_prefetch as omp
    grid = omp.build_rishiri_grid()
    vars_ = omp._split_vars(omp.FIELD_GRID_HOURLY_VARS)
    hours = []
    for day in range(omp.FIELD_GRID_FORECAST_DAYS):
        for h in range(24):
            hours.append(f"2026-08-{day + 1:02d}T{h:02d}:00")
    n = len(hours)
    data = []
    for i, _point in enumerate(grid):
        # Deterministic per-point variation (not every point identical) so
        # a bug that mixed up point ordering would show up as a mismatch.
        point = {"hourly": {"time": hours}}
        for var in vars_:
            point["hourly"][var] = [10.0 + (i % 7) + (h % 5) * 0.1 for h in range(n)]
        data.append(point)
    return data


def _capture_written_payloads(cfg, monkeypatch):
    """Capture the actual response_data dict passed to _fc_redis_set() for
    every cache_key, keyed by cache_key -- this is the real computed field
    data, unlike compute_and_cache_all()'s own return value (which only
    carries ok/redis_write bookkeeping flags, not the computed values)."""
    written = {}

    def _fake_fc_redis_set(key, data, ttl):
        written[key] = copy.deepcopy(data)
        return True

    monkeypatch.setattr(cfg.start, "_fc_redis_set", _fake_fc_redis_set)
    return written


def test_memoization_does_not_change_computed_output(compute_field_grid_module, monkeypatch):
    """Run compute_and_cache_all() twice against the SAME fixed snapshot:
    once through the real memoizing load_field_grid_prefetch (current
    code), once with the cache forcibly cleared before every single
    downstream call (simulating the pre-3a "182 independent real loads"
    behavior). The actual computed+written payloads must be identical."""
    cfg = compute_field_grid_module
    snapshot = _make_fixed_field_grid_snapshot(cfg)
    meta = {"reason": "hit", "stale": False, "age_minutes": 5}

    def _real_load(req, **kwargs):
        return snapshot, meta

    monkeypatch.setattr(cfg, "_real_load_field_grid_prefetch", _real_load)
    monkeypatch.setattr(cfg, "load_prefetch", lambda req, **kw: (None, {"reason": "miss"}))

    generated_at = cfg.start.datetime.now(cfg.start.JST)

    written_with_cache = _capture_written_payloads(cfg, monkeypatch)
    cfg._field_grid_prefetch_cache.clear()
    cfg.compute_and_cache_all(generated_at)

    # Simulate the pre-3a world: clear the memoization cache before every
    # single entry is computed, forcing a fresh "real" load each time
    # (still returning the same fixed snapshot -- the point is call count,
    # not data staleness).
    call_count = {"n": 0}
    real_wrapper = cfg.load_field_grid_prefetch

    def _uncached_load(req, **kwargs):
        cfg._field_grid_prefetch_cache.clear()
        call_count["n"] += 1
        return real_wrapper(req, **kwargs)

    monkeypatch.setattr(cfg._omp, "load_field_grid_prefetch", _uncached_load)
    written_without_cache = _capture_written_payloads(cfg, monkeypatch)
    cfg._field_grid_prefetch_cache.clear()
    cfg.compute_and_cache_all(generated_at)

    assert call_count["n"] > 1  # sanity: the "uncached" path really did re-load repeatedly
    assert written_with_cache.keys() == written_without_cache.keys()
    assert len(written_with_cache) > 0
    for key in written_with_cache:
        assert written_with_cache[key] == written_without_cache[key], key


def test_sst_cold_start_matches_pre_fix_unconditional_none_stub(compute_field_grid_module, monkeypatch):
    """Before this fix, compute_field_grid.py always monkeypatched
    start.get_sea_surface_temperature to unconditionally return
    [None] * 7. After this fix, _sst_from_prefetch() returns the exact
    same [None] * 7 whenever the dedicated SST prefetch hasn't populated
    anything yet -- i.e. day-one/cold-start behavior is unchanged."""
    cfg = compute_field_grid_module
    monkeypatch.setattr(cfg, "load_prefetch", lambda req, **kw: (None, {"reason": "miss"}))

    old_stub_result = [None] * 7
    new_result = cfg.start.get_sea_surface_temperature(45.18, 141.24, source="field")

    assert new_result == old_stub_result


def test_sst_available_only_adds_data_never_changes_unrelated_fields(compute_field_grid_module, monkeypatch):
    """With a real SST snapshot present, only the score type's SST-derived
    input changes (assess_sst_fog_risk gets real data instead of None) --
    every other field type (wind/humidity/temperature/solar/precipitation)
    must be byte-for-byte identical to the SST-unavailable run, since none
    of them read get_sea_surface_temperature() at all."""
    cfg = compute_field_grid_module
    snapshot = _make_fixed_field_grid_snapshot(cfg)
    meta = {"reason": "hit", "stale": False, "age_minutes": 5}
    monkeypatch.setattr(cfg, "_real_load_field_grid_prefetch", lambda req, **kw: (snapshot, meta))

    generated_at = cfg.start.datetime.now(cfg.start.JST)

    # Run 1: no SST data at all (cold start).
    monkeypatch.setattr(cfg, "load_prefetch", lambda req, **kw: (None, {"reason": "miss"}))
    written_no_sst = _capture_written_payloads(cfg, monkeypatch)
    cfg._field_grid_prefetch_cache.clear()
    cfg.compute_and_cache_all(generated_at)

    # Run 2: a real SST snapshot available.
    hourly_sst = [12.0 + (i % 3) for i in range(24 * 7)]
    sst_data = {"hourly": {"sea_surface_temperature": hourly_sst}}
    monkeypatch.setattr(cfg, "load_prefetch", lambda req, **kw: (sst_data, {"reason": "hit"}))
    written_with_sst = _capture_written_payloads(cfg, monkeypatch)
    cfg._field_grid_prefetch_cache.clear()
    cfg.compute_and_cache_all(generated_at)

    assert written_no_sst.keys() == written_with_sst.keys()
    assert len(written_no_sst) > 0

    score_keys = [k for k in written_no_sst if k.startswith("score:")]
    non_score_keys = [k for k in written_no_sst if not k.startswith("score:")]
    assert len(non_score_keys) > 0

    for key in non_score_keys:
        assert written_no_sst[key] == written_with_sst[key], key

    # Sanity: SST presence must actually be reachable from score's
    # computation (otherwise the "non-score untouched" assertion above
    # would trivially pass for the wrong reason -- e.g. if the SST wiring
    # were silently broken, every score entry would also be unaffected).
    # This synthetic SST (12-14C) crosses assess_sst_fog_risk()'s "high"
    # threshold (<15C) from the cold-start "unknown" classification, so
    # every score entry is expected to move.
    assert len(score_keys) > 0
    assert any(written_no_sst[k] != written_with_sst[k] for k in score_keys)
