"""
Unit tests for jobs/fetch_all_spots_forecast_cache.py's spot-chunking fix
(Phase 1 Step 3 follow-up, 2026-12-05).

Background: this job's first real run (workflow run #47567969796) failed
with HTTP 414 (URI Too Long) -- a single comma-separated lat/lon query
string for all 334 spots measures ~8.3KB, past what Open-Meteo's endpoint
accepts. The fix splits spots into ALL_SPOTS_CHUNK_SIZE-sized chunks (same
chunk size line_integration.py's SIMPLE_FORECAST_BATCH_CHUNK_SIZE already
uses for this exact problem), fetches each chunk as its own request, and
merges the per-chunk response arrays back into one ordered array before
writing -- under the SAME Redis key the full-spot-list identity hash would
produce, so jobs/compute_forecast.py / jobs/shadow_compare_forecast.py (which
derive that key independently via all_spots_forecast_request(full_spots))
need no change.

These tests cover:
  - Chunk count/size for a realistic spot count, and that chunks concatenate
    back to the original list in order with no gaps or duplicates (item 4's
    "merged result must include every spot/day without gaps" requirement).
  - A real, measured URL-length check (not a guessed number): one chunk's
    URL must stay comfortably under common URL-length limits, and the
    un-chunked 334-point URL must exceed what actually 414'd.
  - All-or-nothing failure handling (item 3): if any chunk fails for any
    reason, nothing is written to Redis this run, and the run's exit code
    matches the single-request version's per-failure-type policy exactly
    (transient failures -> 0, hard failures -> 1).
  - The write, when it does happen, uses the FULL spot list's identity/
    redis_key (never a per-chunk key), and contains every spot exactly once
    in original order.

Run from project root:
    python -m pytest tests/test_fetch_all_spots_forecast_cache.py -v
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import open_meteo_prefetch as omp  # noqa: E402
import jobs.fetch_all_spots_forecast_cache as f  # noqa: E402


def _make_spots(n: int) -> list[dict]:
    return [
        {"name": f"H_{i:04d}_{i:04d}", "lat": 45.10 + i * 0.001, "lon": 141.10 + i * 0.001,
         "town": "", "district": "", "buraku": ""}
        for i in range(n)
    ]


def _fake_point(seed: int = 0) -> dict:
    """One minimal-but-structurally-valid point object: both `daily` and
    `hourly` sections, with every variable validate_forecast_response()
    checks for present (matching ENHANCED_DAILY_VARS/ENHANCED_HOURLY_VARS),
    one element per day/hour so the response "looks real" rather than just
    passing isinstance checks."""
    daily_vars = omp._split_vars(omp.ENHANCED_DAILY_VARS)
    hourly_vars = omp._split_vars(omp.ENHANCED_HOURLY_VARS)
    daily = {"time": [f"2026-08-{d + 1:02d}" for d in range(7)]}
    for var in daily_vars:
        daily[var] = [1.0 + seed + d for d in range(7)]
    hourly = {"time": [f"2026-08-{(h // 24) + 1:02d}T{h % 24:02d}:00" for h in range(24 * 7)]}
    for var in hourly_vars:
        hourly[var] = [1.0 + seed + h * 0.01 for h in range(24 * 7)]
    return {"daily": daily, "hourly": hourly}


class _FakeResponse:
    def __init__(self, status_code: int = 200, json_data=None, headers: dict | None = None):
        self.status_code = status_code
        self._json_data = json_data
        self.headers = headers or {}
        self.content = b"x" * 100  # arbitrary non-empty payload for byte-length logging

    def json(self):
        if isinstance(self._json_data, Exception):
            raise self._json_data
        return self._json_data


# ---------------------------------------------------------------------------
# Chunking / merge correctness (item 4)
# ---------------------------------------------------------------------------

def test_chunk_spots_splits_334_into_expected_chunk_sizes():
    spots = _make_spots(334)
    chunks = f._chunk_spots(spots)
    assert len(chunks) == 7  # ceil(334/50)
    assert [len(c) for c in chunks] == [50, 50, 50, 50, 50, 50, 34]


def test_chunk_spots_merge_round_trip_preserves_order_and_completeness():
    for n in (0, 1, 49, 50, 51, 334):
        spots = _make_spots(n)
        chunks = f._chunk_spots(spots)
        merged = [spot for chunk in chunks for spot in chunk]
        assert merged == spots, f"chunk/merge round trip failed for n={n}"
        # No chunk is empty, and no chunk exceeds the configured size.
        assert all(0 < len(c) <= f.ALL_SPOTS_CHUNK_SIZE for c in chunks)


def test_chunk_spots_respects_custom_size():
    spots = _make_spots(7)
    chunks = f._chunk_spots(spots, size=3)
    assert [len(c) for c in chunks] == [3, 3, 1]


# ---------------------------------------------------------------------------
# Real, measured URL-length check (item 4: the exact bug being fixed)
# ---------------------------------------------------------------------------

def test_one_chunk_url_is_comfortably_under_common_length_limits():
    """A single ALL_SPOTS_CHUNK_SIZE-point chunk's URL must leave a large
    safety margin under widely-used URL-length limits (the commonly-cited
    ~2000-char client/proxy threshold), not just barely avoid 414."""
    spots = _make_spots(f.ALL_SPOTS_CHUNK_SIZE)
    req = omp.all_spots_forecast_request(spots)
    url_len = len(req.url())
    assert url_len < 2000, f"one chunk's URL is {url_len} chars -- too close to common limits"


def test_full_334_point_url_exceeds_the_length_that_actually_414d():
    """Regression anchor: the un-chunked, full-334-spot URL really is the
    large request that 414'd in production (workflow run #47567969796,
    measured there at 414 after 238ms) -- confirms chunking is fixing a
    real, reproduced-length problem, not a hypothetical one."""
    spots = _make_spots(334)
    req = omp.all_spots_forecast_request(spots)
    url_len = len(req.url())
    assert url_len > 8000, f"expected the full 334-point URL to reproduce the ~8.3KB measured length, got {url_len}"


def test_chunking_cuts_url_length_by_a_large_margin():
    spots = _make_spots(334)
    full_len = len(omp.all_spots_forecast_request(spots).url())
    chunk_len = len(omp.all_spots_forecast_request(spots[:f.ALL_SPOTS_CHUNK_SIZE]).url())
    assert chunk_len < full_len / 3


# ---------------------------------------------------------------------------
# _prefetch_all_spots_forecast(): all-or-nothing failure handling (item 3)
# ---------------------------------------------------------------------------

def test_prefetch_merges_all_chunks_and_writes_under_full_list_redis_key(monkeypatch):
    spots = _make_spots(120)  # 3 chunks: 50/50/20
    chunk_sizes_seen = []

    def _fake_get(url, timeout=None):
        # Infer which chunk this is from how many times we've been called.
        n = len(chunk_sizes_seen)
        chunk_sizes_seen.append(n)
        size = [50, 50, 20][n]
        return _FakeResponse(200, json_data=[_fake_point(seed=n * 1000 + i) for i in range(size)])

    monkeypatch.setattr(f.requests, "get", _fake_get)

    written = {}

    def _fake_redis_set_json(key, value, ttl, requests_module=None):
        written["key"] = key
        written["value"] = value
        return True

    monkeypatch.setattr(f, "redis_set_json", _fake_redis_set_json)
    monkeypatch.setattr(f.time, "sleep", lambda s: None)  # skip the 0.5s inter-chunk pacing in tests

    exit_code = f._prefetch_all_spots_forecast(spots)

    assert exit_code == 0
    expected_key = omp.all_spots_forecast_request(spots).redis_key
    assert written["key"] == expected_key
    assert len(written["value"]["data"]) == 120
    assert len(chunk_sizes_seen) == 3


def test_prefetch_aborts_and_writes_nothing_when_a_middle_chunk_http_errors(monkeypatch):
    spots = _make_spots(120)
    calls = []

    def _fake_get(url, timeout=None):
        calls.append(url)
        if len(calls) == 2:
            return _FakeResponse(500)
        return _FakeResponse(200, json_data=[_fake_point() for _ in range(50)])

    monkeypatch.setattr(f.requests, "get", _fake_get)
    write_calls = []
    monkeypatch.setattr(f, "redis_set_json", lambda *a, **kw: write_calls.append(1) or True)
    monkeypatch.setattr(f.time, "sleep", lambda s: None)

    exit_code = f._prefetch_all_spots_forecast(spots)

    assert exit_code == 1  # http_error -> hard failure, same as the old single-request version
    assert write_calls == []  # nothing written -- all-or-nothing
    assert len(calls) == 2  # third chunk never attempted


def test_prefetch_aborts_and_writes_nothing_on_chunk_network_error(monkeypatch):
    import requests as _requests_pkg
    spots = _make_spots(60)

    def _fake_get(url, timeout=None):
        raise _requests_pkg.exceptions.ConnectionError("boom")

    monkeypatch.setattr(f.requests, "get", _fake_get)
    write_calls = []
    monkeypatch.setattr(f, "redis_set_json", lambda *a, **kw: write_calls.append(1) or True)
    monkeypatch.setattr(f.time, "sleep", lambda s: None)

    exit_code = f._prefetch_all_spots_forecast(spots)

    assert exit_code == 0  # network_error -> treated as transient, same as before chunking
    assert write_calls == []


def test_prefetch_aborts_and_writes_nothing_on_chunk_point_count_mismatch(monkeypatch):
    spots = _make_spots(60)

    def _fake_get(url, timeout=None):
        # Chunk asked for 50 points but response only has 49 -- a corrupted
        # or truncated upstream response, not a transport-level failure.
        return _FakeResponse(200, json_data=[_fake_point() for _ in range(49)])

    monkeypatch.setattr(f.requests, "get", _fake_get)
    write_calls = []
    monkeypatch.setattr(f, "redis_set_json", lambda *a, **kw: write_calls.append(1) or True)
    monkeypatch.setattr(f.time, "sleep", lambda s: None)

    exit_code = f._prefetch_all_spots_forecast(spots)

    assert exit_code == 1
    assert write_calls == []


def test_prefetch_aborts_and_writes_nothing_on_chunk_rate_limit(monkeypatch):
    spots = _make_spots(60)

    def _fake_get(url, timeout=None):
        return _FakeResponse(429, headers={"Retry-After": "30"})

    monkeypatch.setattr(f.requests, "get", _fake_get)
    write_calls = []
    monkeypatch.setattr(f, "redis_set_json", lambda *a, **kw: write_calls.append(1) or True)
    monkeypatch.setattr(f.time, "sleep", lambda s: None)

    exit_code = f._prefetch_all_spots_forecast(spots)

    assert exit_code == 0  # rate_limited -> transient, same as before chunking
    assert write_calls == []


def test_prefetch_aborts_and_writes_nothing_on_chunk_invalid_json(monkeypatch):
    spots = _make_spots(60)

    def _fake_get(url, timeout=None):
        return _FakeResponse(200, json_data=ValueError("not json"))

    monkeypatch.setattr(f.requests, "get", _fake_get)
    write_calls = []
    monkeypatch.setattr(f, "redis_set_json", lambda *a, **kw: write_calls.append(1) or True)
    monkeypatch.setattr(f.time, "sleep", lambda s: None)

    exit_code = f._prefetch_all_spots_forecast(spots)

    assert exit_code == 0
    assert write_calls == []


def test_prefetch_merged_data_preserves_spot_order_across_chunk_boundaries(monkeypatch):
    """Each fake point is tagged with a unique seed derived from its global
    index; after merging, point i's tag must equal i -- catching an
    off-by-one or chunk-ordering bug that a same-shaped-but-shuffled
    response wouldn't."""
    spots = _make_spots(110)  # 3 chunks: 50/50/10

    def _fake_get(url, timeout=None):
        # Decode which chunk based on call count (deterministic call order).
        idx = _fake_get.calls
        _fake_get.calls += 1
        starts = [0, 50, 100]
        sizes = [50, 50, 10]
        start, size = starts[idx], sizes[idx]
        return _FakeResponse(200, json_data=[_fake_point(seed=start + i) for i in range(size)])
    _fake_get.calls = 0

    monkeypatch.setattr(f.requests, "get", _fake_get)
    written = {}
    monkeypatch.setattr(f, "redis_set_json", lambda key, value, ttl, **kw: written.update(key=key, value=value) or True)
    monkeypatch.setattr(f.time, "sleep", lambda s: None)

    exit_code = f._prefetch_all_spots_forecast(spots)

    assert exit_code == 0
    merged = written["value"]["data"]
    assert len(merged) == 110
    for i, point in enumerate(merged):
        # daily temperature_2m_max was set to 1.0 + seed + d; at d=0 it's 1.0 + seed.
        assert point["daily"]["temperature_2m_max"][0] == 1.0 + i
