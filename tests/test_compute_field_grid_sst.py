"""
Unit tests for jobs/compute_field_grid.py's SST-prefetch reader
(_sst_from_prefetch), added 2026-12-05 to replace the previous
`[None] * 7` monkeypatch (which made the island-distribution grid's
fog-risk input always "unknown").

Uses the shared `compute_field_grid_module` fixture (tests/conftest.py) --
see that fixture's docstring for why a bare module-level import is unsafe
here.

Run from project root:
    python -m pytest tests/test_compute_field_grid_sst.py -v
"""
import start


def test_sst_from_prefetch_returns_none_list_on_miss(compute_field_grid_module, monkeypatch):
    cfg = compute_field_grid_module
    monkeypatch.setattr(cfg, "load_prefetch", lambda req, **kw: (None, {"reason": "miss"}))

    result = cfg._sst_from_prefetch(0, 0)

    assert result == [None] * 7


def test_sst_from_prefetch_reduces_hourly_to_daily_on_hit(compute_field_grid_module, monkeypatch):
    cfg = compute_field_grid_module
    hourly_sst = [12.0] * (24 * 7)  # 7 days x 24h, constant 12.0C
    data = {"hourly": {"sea_surface_temperature": hourly_sst}}
    monkeypatch.setattr(cfg, "load_prefetch", lambda req, **kw: (data, {"reason": "hit"}))

    result = cfg._sst_from_prefetch(0, 0)

    assert len(result) == 7
    assert all(v == 12.0 for v in result)


def test_sst_from_prefetch_matches_start_reduction_helper(compute_field_grid_module, monkeypatch):
    """The reader must use start.py's own _reduce_hourly_sst_to_daily() --
    not a re-implementation -- so this job's SST aggregation can never
    drift from the live get_sea_surface_temperature() path."""
    cfg = compute_field_grid_module
    hourly_sst = [10.0 + (i % 5) for i in range(24 * 7)]
    data = {"hourly": {"sea_surface_temperature": hourly_sst}}
    monkeypatch.setattr(cfg, "load_prefetch", lambda req, **kw: (data, {"reason": "hit"}))

    expected = cfg.start._reduce_hourly_sst_to_daily(hourly_sst)
    result = cfg._sst_from_prefetch(0, 0)

    assert result == expected


def test_sst_from_prefetch_accepts_but_ignores_lat_lon_source(compute_field_grid_module, monkeypatch):
    """Must match get_sea_surface_temperature()'s call signature exactly
    (it replaces it via monkeypatch) -- _get_field_sst() calls it with
    positional lat/lon plus source='field'."""
    cfg = compute_field_grid_module
    monkeypatch.setattr(cfg, "load_prefetch", lambda req, **kw: (None, {"reason": "miss"}))

    result = cfg._sst_from_prefetch(45.1821, 141.2421, source="field")

    assert result == [None] * 7


def test_sst_monkeypatch_is_wired_into_start(compute_field_grid_module):
    """compute_field_grid.py must point start.get_sea_surface_temperature at
    _sst_from_prefetch (not the old always-None stub) so
    _get_field_sst()/_compute_score_field() actually read the prefetch."""
    assert start.get_sea_surface_temperature is compute_field_grid_module._sst_from_prefetch
