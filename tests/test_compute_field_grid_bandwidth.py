"""
Unit tests for jobs/compute_field_grid.py's in-process memoization of the
raw field_grid prefetch read (2026-12-05 bandwidth follow-up, item 3a -- the
single largest contributor to that incident: ~182 Redis GETs of the same
~660KB raw blob per compute run, one per (type, day[, hour]) entry, before
this fix).

Uses the shared `compute_field_grid_module` fixture (tests/conftest.py) --
see that fixture's docstring for why a bare module-level import is unsafe
here.

Run from project root:
    python -m pytest tests/test_compute_field_grid_bandwidth.py -v
"""


def test_load_field_grid_prefetch_calls_through_only_once(compute_field_grid_module, monkeypatch):
    """Repeated calls with the same request must hit the real loader only
    once -- this is the actual Redis-GET deduplication."""
    cfg = compute_field_grid_module
    cfg._field_grid_prefetch_cache.clear()
    call_count = {"n": 0}

    def _fake_real_load(req, **kwargs):
        call_count["n"] += 1
        return ["dummy_point"] * 49, {"reason": "hit", "stale": False, "age_minutes": 5}

    monkeypatch.setattr(cfg, "_real_load_field_grid_prefetch", _fake_real_load)

    req = cfg.field_grid_request()
    for _ in range(182):
        data, meta = cfg.load_field_grid_prefetch(req)
        assert data == ["dummy_point"] * 49
        assert meta["reason"] == "hit"

    assert call_count["n"] == 1


def test_load_field_grid_prefetch_is_installed_onto_open_meteo_prefetch_module(compute_field_grid_module):
    """start.py's _fetch_field_grid_data() re-imports
    open_meteo_prefetch.load_field_grid_prefetch *inside its own function
    body* on every call -- the dedup only works if the module attribute
    itself (not just this job's local name) is patched."""
    cfg = compute_field_grid_module
    assert cfg._omp.load_field_grid_prefetch is cfg.load_field_grid_prefetch


def test_main_gate_check_and_downstream_computes_share_one_real_fetch(compute_field_grid_module, monkeypatch):
    """main()'s own freshness-gate check (item 2) and every downstream
    _compute_*_field() call (via start.py's internal re-import) must
    converge on the exact same cached call -- not one real fetch for the
    gate check plus a second one on the first compute call."""
    cfg = compute_field_grid_module
    cfg._field_grid_prefetch_cache.clear()
    call_count = {"n": 0}

    def _fake_real_load(req, **kwargs):
        call_count["n"] += 1
        return ["dummy_point"] * 49, {"reason": "hit", "stale": False, "age_minutes": 5}

    monkeypatch.setattr(cfg, "_real_load_field_grid_prefetch", _fake_real_load)
    monkeypatch.setattr(cfg.start, "_fc_redis_set", lambda key, data, ttl: True)

    cfg.main([])  # runs the gate check, then the full 182-entry compute pass

    assert call_count["n"] == 1


def test_cache_keys_on_request_identity_not_just_object_identity(compute_field_grid_module, monkeypatch):
    """field_grid_request() builds a fresh PrefetchRequest instance each
    call (same field values every time, since the grid is fixed) -- the
    cache must key on the request's identity (redis_key), not Python object
    identity, or two logically-identical-but-distinct instances would each
    cause their own real fetch."""
    cfg = compute_field_grid_module
    cfg._field_grid_prefetch_cache.clear()
    call_count = {"n": 0}

    def _fake_real_load(req, **kwargs):
        call_count["n"] += 1
        return ["dummy_point"] * 49, {"reason": "hit", "stale": False, "age_minutes": 5}

    monkeypatch.setattr(cfg, "_real_load_field_grid_prefetch", _fake_real_load)

    req_a = cfg.field_grid_request()
    req_b = cfg.field_grid_request()
    assert req_a is not req_b  # distinct instances
    assert req_a.redis_key == req_b.redis_key  # same logical request

    cfg.load_field_grid_prefetch(req_a)
    cfg.load_field_grid_prefetch(req_b)

    assert call_count["n"] == 1
