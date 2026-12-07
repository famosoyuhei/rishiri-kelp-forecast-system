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

2026-12-07 follow-up: added tests for the 429 (rate_limited) retry fix (see
jobs/fetch_all_spots_forecast_cache.py's "RATE-LIMIT RETRY FIX" module
docstring section) -- a chunk/summit fetch that gets 429 now retries the
SAME request up to RATE_LIMIT_MAX_ATTEMPTS times, sleeping the response's
Retry-After seconds (default/cap applied), before falling back to the
pre-fix behavior if every attempt is exhausted. These tests mock
`time.sleep` so they never actually wait.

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


def _capture_log_events(monkeypatch) -> list[dict]:
    """Replaces f.log_event with a version that records each call's fields
    instead of printing, so a test can assert on which events were logged
    (e.g. `rate_limited_retry`, `success`) without parsing stdout."""
    events: list[dict] = []
    monkeypatch.setattr(f, "log_event", lambda **fields: events.append(fields))
    return events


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


# ---------------------------------------------------------------------------
# 429 (rate_limited) retry fix (2026-12-07 follow-up) -- see
# jobs/fetch_all_spots_forecast_cache.py's "RATE-LIMIT RETRY FIX" docstring.
# ---------------------------------------------------------------------------

def test_chunk_rate_limited_then_succeeds_on_retry_merges_and_writes(monkeypatch):
    """Required case 1: a chunk that gets 429 then succeeds on retry -- all
    334 points are correctly merged and written, and a `success` event is
    logged. Reproduces the real shape of workflow runs #7-#9 (chunk index
    5 of 7 hit 429) but this time the retry succeeds."""
    spots = _make_spots(334)
    sizes = [len(c) for c in f._chunk_spots(spots)]  # [50]*6 + [34], 7 chunks
    RETRY_CHUNK = 5
    calls = []

    def _fake_get(url, timeout=None):
        call_idx = len(calls)
        calls.append(url)
        if call_idx < RETRY_CHUNK:
            chunk_idx = call_idx
            return _FakeResponse(200, json_data=[_fake_point(seed=chunk_idx * 1000 + i)
                                                  for i in range(sizes[chunk_idx])])
        if call_idx == RETRY_CHUNK:
            return _FakeResponse(429, headers={"Retry-After": "2"})  # first attempt at chunk 5
        if call_idx == RETRY_CHUNK + 1:
            return _FakeResponse(200, json_data=[_fake_point(seed=RETRY_CHUNK * 1000 + i)
                                                  for i in range(sizes[RETRY_CHUNK])])  # retry succeeds
        chunk_idx = call_idx - 1  # one extra call was consumed by the retry above
        return _FakeResponse(200, json_data=[_fake_point(seed=chunk_idx * 1000 + i)
                                              for i in range(sizes[chunk_idx])])

    monkeypatch.setattr(f.requests, "get", _fake_get)
    sleep_calls = []
    monkeypatch.setattr(f.time, "sleep", lambda s: sleep_calls.append(s))
    written = {}
    monkeypatch.setattr(f, "redis_set_json",
                         lambda key, value, ttl, **kw: written.update(key=key, value=value) or True)
    events = _capture_log_events(monkeypatch)

    exit_code = f._prefetch_all_spots_forecast(spots)

    assert exit_code == 0
    assert len(written["value"]["data"]) == 334
    assert len(calls) == 8  # 7 chunks + 1 extra retry attempt at chunk 5
    assert 2.0 in sleep_calls  # the Retry-After-based retry wait happened
    retry_events = [e for e in events if e.get("event") == "rate_limited_retry"]
    assert len(retry_events) == 1
    assert retry_events[0]["chunk_index"] == RETRY_CHUNK
    assert retry_events[0]["attempt"] == 1
    assert retry_events[0]["sleep_seconds"] == 2.0
    assert any(e.get("event") == "success" for e in events)


def test_chunk_rate_limited_exhausts_all_retries_then_aborts_with_nothing_written(monkeypatch):
    """Required case 2: a chunk that gets 429 all RATE_LIMIT_MAX_ATTEMPTS
    times -- exit code 0, nothing written, same as before this fix."""
    spots = _make_spots(60)  # 2 chunks: 50, 10
    calls = []

    def _fake_get(url, timeout=None):
        calls.append(url)
        return _FakeResponse(429, headers={"Retry-After": "3"})

    monkeypatch.setattr(f.requests, "get", _fake_get)
    sleep_calls = []
    monkeypatch.setattr(f.time, "sleep", lambda s: sleep_calls.append(s))
    write_calls = []
    monkeypatch.setattr(f, "redis_set_json", lambda *a, **kw: write_calls.append(1) or True)
    events = _capture_log_events(monkeypatch)

    exit_code = f._prefetch_all_spots_forecast(spots)

    assert exit_code == 0  # rate_limited exhaustion -> same exit code as before this fix
    assert write_calls == []
    assert len(calls) == f.RATE_LIMIT_MAX_ATTEMPTS  # exactly 3 attempts total, no 4th
    assert len(calls) == 3  # first (failed) chunk only -- the second chunk is never attempted
    retry_events = [e for e in events if e.get("event") == "rate_limited_retry"]
    assert len(retry_events) == f.RATE_LIMIT_MAX_ATTEMPTS - 1  # 2 retries logged before giving up
    final_events = [e for e in events if e.get("event") == "rate_limited"]
    assert len(final_events) == 1  # the final give-up is logged exactly once, same as before this fix


def test_chunk_rate_limited_retry_uses_default_wait_when_header_missing(monkeypatch):
    """Required case 3: no Retry-After header present -- retry waits the
    default duration (RATE_LIMIT_DEFAULT_RETRY_AFTER_SECONDS)."""
    spots = _make_spots(50)  # 1 chunk, no inter-chunk pacing sleep to interfere
    call_count = {"n": 0}

    def _fake_get(url, timeout=None):
        call_count["n"] += 1
        if call_count["n"] == 1:
            return _FakeResponse(429, headers={})  # Retry-After missing entirely
        return _FakeResponse(200, json_data=[_fake_point(seed=i) for i in range(50)])

    monkeypatch.setattr(f.requests, "get", _fake_get)
    sleep_calls = []
    monkeypatch.setattr(f.time, "sleep", lambda s: sleep_calls.append(s))
    monkeypatch.setattr(f, "redis_set_json", lambda *a, **kw: True)

    exit_code = f._prefetch_all_spots_forecast(spots)

    assert exit_code == 0
    assert sleep_calls == [f.RATE_LIMIT_DEFAULT_RETRY_AFTER_SECONDS]


def test_chunk_rate_limited_retry_wait_is_capped_at_120_seconds(monkeypatch):
    """Required case 4: an extreme Retry-After value (e.g. 3600) -- the
    wait is capped at RATE_LIMIT_MAX_RETRY_AFTER_SECONDS (120s)."""
    spots = _make_spots(50)  # 1 chunk
    call_count = {"n": 0}

    def _fake_get(url, timeout=None):
        call_count["n"] += 1
        if call_count["n"] == 1:
            return _FakeResponse(429, headers={"Retry-After": "3600"})
        return _FakeResponse(200, json_data=[_fake_point(seed=i) for i in range(50)])

    monkeypatch.setattr(f.requests, "get", _fake_get)
    sleep_calls = []
    monkeypatch.setattr(f.time, "sleep", lambda s: sleep_calls.append(s))
    monkeypatch.setattr(f, "redis_set_json", lambda *a, **kw: True)

    exit_code = f._prefetch_all_spots_forecast(spots)

    assert exit_code == 0
    assert sleep_calls == [f.RATE_LIMIT_MAX_RETRY_AFTER_SECONDS]
    assert sleep_calls[0] == 120.0


def test_summit_rate_limited_then_succeeds_on_retry_logs_success(monkeypatch):
    """Required case 5: summit fetch gets 429 then succeeds on retry -- a
    `success` event is logged (mirrors run #7-#9's summit_forecast 429,
    but this time the retry succeeds)."""
    call_count = {"n": 0}

    def _fake_get(url, timeout=None):
        call_count["n"] += 1
        if call_count["n"] == 1:
            return _FakeResponse(429, headers={"Retry-After": "4"})
        return _FakeResponse(200, json_data=_fake_point())

    monkeypatch.setattr(f.requests, "get", _fake_get)
    sleep_calls = []
    monkeypatch.setattr(f.time, "sleep", lambda s: sleep_calls.append(s))
    monkeypatch.setattr(f, "redis_set_json", lambda *a, **kw: True)
    events = _capture_log_events(monkeypatch)

    exit_code = f._prefetch_summit()

    assert exit_code == 0
    assert sleep_calls == [4.0]
    retry_events = [e for e in events if e.get("event") == "rate_limited_retry"]
    assert len(retry_events) == 1
    assert retry_events[0]["attempt"] == 1
    assert "chunk_index" not in retry_events[0]  # summit fetch is a single point, not chunked
    assert any(e.get("event") == "success" for e in events)


def test_chunk_non_429_failure_is_not_retried_and_exit_code_preserved(monkeypatch):
    """Required case 6: a non-429 failure (http_error 500) is NOT retried,
    and the existing exit code for that failure type is preserved."""
    spots = _make_spots(50)  # 1 chunk
    calls = []

    def _fake_get(url, timeout=None):
        calls.append(url)
        return _FakeResponse(500)

    monkeypatch.setattr(f.requests, "get", _fake_get)
    sleep_calls = []
    monkeypatch.setattr(f.time, "sleep", lambda s: sleep_calls.append(s))
    write_calls = []
    monkeypatch.setattr(f, "redis_set_json", lambda *a, **kw: write_calls.append(1) or True)
    events = _capture_log_events(monkeypatch)

    exit_code = f._prefetch_all_spots_forecast(spots)

    assert exit_code == 1  # http_error -> hard failure, unchanged by this fix
    assert len(calls) == 1  # no retry for a non-429 failure
    assert write_calls == []
    assert sleep_calls == []  # no retry wait at all
    assert not any(e.get("event") == "rate_limited_retry" for e in events)


def test_summit_non_429_failure_is_not_retried_and_exit_code_preserved(monkeypatch):
    """Same as above, but for the separately-coded summit retry path
    (_fetch_summit_with_retry) -- network_error must also skip retry and
    keep its existing exit code (0, transient)."""
    import requests as _requests_pkg
    calls = []

    def _fake_get(url, timeout=None):
        calls.append(url)
        raise _requests_pkg.exceptions.ConnectionError("boom")

    monkeypatch.setattr(f.requests, "get", _fake_get)
    sleep_calls = []
    monkeypatch.setattr(f.time, "sleep", lambda s: sleep_calls.append(s))
    events = _capture_log_events(monkeypatch)

    exit_code = f._prefetch_summit()

    assert exit_code == 0  # network_error -> transient, unchanged by this fix
    assert len(calls) == 1  # no retry for a non-429 failure
    assert sleep_calls == []
    assert not any(e.get("event") == "rate_limited_retry" for e in events)
