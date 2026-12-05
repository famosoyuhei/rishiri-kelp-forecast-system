"""
Unit tests for jobs/compute_field_grid.py's main()-level freshness gate
(2026-12-05 bandwidth/correctness follow-up, item 2).

Background: before this fix, main() stamped every one of its 182 derived
cache entries with its own run-time wall-clock `generated_at`, regardless of
how old the raw field_grid prefetch it computed from actually was.
get_analysis_field() (start.py) only ever checks `generated_at` -- never the
raw snapshot's true age -- to decide whether a cached entry is "fresh". So a
raw prefetch that was stale-but-still-within-its-12h-ceiling (a routine,
designed-for outcome whenever jobs/fetch_field_grid_cache.py's own prefetch
step has been failing softly) would still get computed into a full, valid-
looking result and re-published as "fresh as of right now" -- silently
serving day(s)-old forecasts forever and starving Render's own live-fallback
of any chance to run.

Fix: skip writing anything for the whole run whenever the raw snapshot
itself is stale. These tests check that gate in isolation via main(), not
the full 182-entry compute path.

Uses the shared `compute_field_grid_module` fixture (tests/conftest.py) --
see that fixture's docstring for why a bare module-level import is unsafe
here.

Run from project root:
    python -m pytest tests/test_compute_field_grid_freshness.py -v
"""


def test_main_skips_writing_when_source_prefetch_is_stale(compute_field_grid_module, monkeypatch):
    cfg = compute_field_grid_module
    monkeypatch.setattr(
        cfg, "load_field_grid_prefetch",
        lambda req: (["dummy_point"] * 49, {"reason": "stale_hit", "stale": True, "age_minutes": 400}),
    )
    write_calls = []
    monkeypatch.setattr(cfg.start, "_fc_redis_set", lambda key, data, ttl: write_calls.append(key) or True)

    exit_code = cfg.main([])

    assert exit_code == 0
    assert write_calls == []  # nothing written -- the previous (fresh) entry, if any, stays in place


def test_main_proceeds_to_compute_when_source_prefetch_is_fresh(compute_field_grid_module, monkeypatch):
    """A fresh raw snapshot must not be blocked by the new gate -- main()
    should go on to its normal 182-entry compute_and_cache_all() run (which
    will then fail per-entry here since no real prefetch data is mocked in,
    but that's compute_and_cache_all()'s own existing miss-handling, not the
    freshness gate under test)."""
    cfg = compute_field_grid_module
    monkeypatch.setattr(
        cfg, "load_field_grid_prefetch",
        lambda req: (["dummy_point"] * 49, {"reason": "hit", "stale": False, "age_minutes": 5}),
    )
    compute_calls = []
    monkeypatch.setattr(
        cfg, "compute_and_cache_all",
        lambda generated_at: compute_calls.append(generated_at) or [],
    )

    exit_code = cfg.main([])

    assert len(compute_calls) == 1  # the gate let main() proceed to compute
    assert exit_code == 1  # compute_and_cache_all() returned [] -> "nothing written"


def test_main_does_not_require_the_gate_check_itself_to_hit_redis_twice(compute_field_grid_module, monkeypatch):
    """The freshness-gate check must reuse load_field_grid_prefetch() (one
    Redis read) rather than adding a second, separate lookup of its own."""
    cfg = compute_field_grid_module
    call_count = {"n": 0}

    def _fake_load(req):
        call_count["n"] += 1
        return ["dummy_point"] * 49, {"reason": "stale_hit", "stale": True, "age_minutes": 400}

    monkeypatch.setattr(cfg, "load_field_grid_prefetch", _fake_load)

    cfg.main([])

    assert call_count["n"] == 1
