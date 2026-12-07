#!/usr/bin/env python3
"""Prefetch the raw Open-Meteo enhanced-forecast response for every real
hoshiba/special spot (334 points from hoshiba_spots.csv), plus the summit
reference point's hourly temperature.

Phase 1 Step 3 (2026-12-05) -- see docs/phase0_inventory_and_design.md's
migration-step table. This script is intended for GitHub Actions. It does
not call Render and does not compute drying scores, foehn adjustments, or
any other domain logic -- just fetches and validates the raw multi-location
Forecast API response and the summit's hourly temperature, then stores both
in Upstash Redis, mirroring jobs/fetch_field_grid_cache.py's structure.

Deliberately does NOT fetch sea-surface-temperature: jobs/compute_forecast.py
(the Step 3 compute job that reads this prefetch) reuses the island-center
SST snapshot jobs/fetch_field_grid_cache.py already writes every ~20-45 min
(Step 2b, 2026-12-05) rather than making 334 separate per-spot Marine API
calls -- the same single-point simplification Step 2's 49-point grid job
already uses for its SST fog-risk input (see open_meteo_prefetch.py's
ISLAND_CENTER_LAT/LON comment). See jobs/compute_forecast.py's module
docstring for the full input-equivalence tradeoff.

CHUNKED FIX (2026-12-05 follow-up): the first real run of this job
(workflow run #47567969796, triggered right after PR #26 merged) failed with
HTTP 414 (URI Too Long) -- confirmed from the run's actual logs, not just
local reasoning: `{"api_type": "all_spots_forecast", "elapsed_ms": 238,
"event": "http_error", "status": 414}`. A single comma-separated
latitude/longitude list for all 334 spots measures ~8.3KB (measured locally
via all_spots_forecast_request(load_spots()).url()), well past what
Open-Meteo's own endpoint accepts in one query string -- PR #26's own report
("2 Open-Meteo calls per run, regardless of spot count") never actually
exercised this against a real, un-mocked 334-point URL, only against
synthetic single-point-sized test fixtures, so the problem went undetected
until this first live run.

Note on the original bug report for this follow-up: the GitHub Actions log
excerpt above is the real one (confirmed via `gh api .../actions/jobs/<id>/logs`).
A description of this failure that circulated before this fix named a
different script (`jobs/prefetch_forecast_batch.py`, which does not exist in
this repo), a Render endpoint (`/forecast/batch?points=334&days=7`, which
does not exist either -- there is no such route in start.py), and "3 retries,
each ~0.33s". None of that matches the actual log: the real failing script
is THIS file (`jobs/fetch_all_spots_forecast_cache.py`), the request target
is Open-Meteo directly (the run's `OPEN_METEO_BASE_URL` env var was empty,
so the code's own fallback -- Open-Meteo's own host, never Render -- was
used, confirmed from the log's env dump), there was exactly ONE attempt (not
three; this script has no retry loop at all), and it failed in 238ms. The
underlying 414-from-a-334-point-URL problem this follow-up fixes is real and
reproducible either way; only those specific identifying details in the
earlier report were wrong, and are corrected here for the record.

Fix: split the 334 spots into chunks (ALL_SPOTS_CHUNK_SIZE, same chunk size
and inter-chunk pacing already established in line_integration.py's
get_simple_forecasts_batch() / SIMPLE_FORECAST_BATCH_CHUNK_SIZE for this
EXACT same multi-location URL-length problem), fetch each chunk as its own
multi-location request, and concatenate the per-chunk response arrays back
into one 334-point array in original spot order before writing -- the stored
Redis record's shape and cache key are byte-identical to what a single
334-point call would have produced, so jobs/compute_forecast.py and
jobs/shadow_compare_forecast.py (which both derive the same cache key via
all_spots_forecast_request(spots) with the FULL spot list) need no change.
If any chunk fails, nothing is written this run (see
_prefetch_all_spots_forecast()'s all-or-nothing handling below) -- consistent
with this job's existing freshness-gate principle of never writing a
partial/incomplete snapshot.

RATE-LIMIT RETRY FIX (2026-12-07 follow-up): three consecutive post-merge
runs (workflow runs #47930561874, #47932380617, #47934465411) all failed the
SAME way: the chunked all-spots fetch hit chunk index 5/7 with HTTP 429
(`rate_limited`), and the summit fetch hit the same 429 in the same run --
confirmed from each run's actual logs (`gh api .../actions/jobs/<id>/logs`):
`{"chunk_index": 5, "chunk_count": 7, "event": "rate_limited", "retry_after":
"47", "status": 429}` (run #1 of 3; `retry_after` was "57" and "1" in the
other two runs). Before this fix, a single 429 ended the whole run
immediately (exit code 0, nothing written) with no retry at all. Since
`retry_after` shrank to 1 second in the third run, waiting out the server's
own requested grace period and retrying the SAME chunk would likely have
succeeded.

Fix: on `rate_limited` (429) ONLY, retry the same chunk/summit request up to
RATE_LIMIT_MAX_ATTEMPTS total attempts, sleeping for the response's
`Retry-After` header value in seconds between attempts (default
RATE_LIMIT_DEFAULT_RETRY_AFTER_SECONDS if the header is missing or not a
number, capped at RATE_LIMIT_MAX_RETRY_AFTER_SECONDS so a pathological
header value can't stall the job). Every other failure reason
(`network_error`, `http_error`, `invalid_json`, `point_count_mismatch`) is
NOT retried -- same single-attempt behavior as before this fix. If every
attempt is exhausted, behavior is unchanged from before this fix: log
`rate_limited` and return the same exit code (0), writing nothing this run.
This 429-retry behavior is local to this script only -- it does not touch
jobs/fetch_field_grid_cache.py (the grid-cache workflow, currently disabled
and left that way) or jobs/compute_forecast.py / jobs/shadow_compare_forecast.py.

Open-Meteo API calls per run, regardless of spot count:
  1. all_spots_forecast_request() -- ceil(334 / ALL_SPOTS_CHUNK_SIZE) chunked
     multi-location calls for all 334 spots' daily+hourly forecast
     (comma-separated lat/lon per chunk, same trick field_grid_request()
     uses for the 49-point grid, which stays small enough to need no
     chunking of its own).
  2. summit_forecast_request() -- the shared summit reference point,
     fetched unconditionally every run (unlike
     fetch_open_meteo_for_notifications.py's canary-gated summit fetch) so
     this batch job never depends on whether any spot currently has an
     active LINE registration.
"""
from __future__ import annotations

import csv
import json
from pathlib import Path
import sys
import time

import requests

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from open_meteo_prefetch import (  # noqa: E402
    ALL_SPOTS_FORECAST_STALE_MAX_AGE_MINUTES,
    STALE_MAX_AGE_MINUTES,
    SUMMIT_HOURLY_VARS,
    SUMMIT_LAT,
    SUMMIT_LON,
    all_spots_forecast_request,
    make_prefetch_record,
    redis_set_json,
    summit_forecast_request,
    validate_all_spots_forecast_response,
    validate_forecast_response,
)

SPOTS_CSV = ROOT / "hoshiba_spots.csv"
ALL_SPOTS_TTL_SECONDS = ALL_SPOTS_FORECAST_STALE_MAX_AGE_MINUTES * 60
SUMMIT_TTL_SECONDS = STALE_MAX_AGE_MINUTES * 60

# Chunk size for the 334-spot multi-location forecast call (fix for the
# HTTP 414 this job hit on its first real run -- see module docstring).
# Deliberately the SAME value as line_integration.py's
# SIMPLE_FORECAST_BATCH_CHUNK_SIZE, which already solves this identical
# "334 points in one comma-separated lat/lon query string" URL-length
# problem for a different caller -- reusing its already-field-tested chunk
# size rather than picking a new one. Measured locally (2026-12-05): a
# 334-point URL is ~8.3KB (the real failing request); a 50-point chunk is
# ~1.8KB, a >4x margin under common URL-length limits (lower than the
# ~2000-char threshold many HTTP clients/proxies are built around).
ALL_SPOTS_CHUNK_SIZE = 50
# Same inter-chunk pacing line_integration.py's get_simple_forecasts_batch()
# already uses for this exact chunking pattern ("チャンク間ペーシング").
ALL_SPOTS_CHUNK_PACING_SECONDS = 0.5

# 429 (rate_limited) retry policy -- see module docstring's "RATE-LIMIT RETRY
# FIX" section. Applies ONLY to a rate_limited failure; every other failure
# reason is still a single attempt, unchanged from before this fix.
RATE_LIMIT_MAX_ATTEMPTS = 3  # 1 initial try + up to 2 retries
RATE_LIMIT_DEFAULT_RETRY_AFTER_SECONDS = 5.0
RATE_LIMIT_MAX_RETRY_AFTER_SECONDS = 120.0


def log_event(**fields) -> None:
    safe = {k: v for k, v in fields.items() if v is not None}
    print(json.dumps(safe, ensure_ascii=False, sort_keys=True))


def _parse_retry_after_seconds(retry_after) -> float:
    """Parse a `Retry-After` header value (a string, or None if the header
    was absent) into a sleep duration in seconds. Falls back to
    RATE_LIMIT_DEFAULT_RETRY_AFTER_SECONDS when the value is missing,
    unparseable, or negative, and caps the result at
    RATE_LIMIT_MAX_RETRY_AFTER_SECONDS so an extreme header value (e.g. a
    3600-second Retry-After) can't stall this job far past its own run
    budget -- see module docstring's "RATE-LIMIT RETRY FIX" section."""
    try:
        seconds = float(retry_after)
    except (TypeError, ValueError):
        return RATE_LIMIT_DEFAULT_RETRY_AFTER_SECONDS
    if seconds < 0:
        return RATE_LIMIT_DEFAULT_RETRY_AFTER_SECONDS
    return min(seconds, RATE_LIMIT_MAX_RETRY_AFTER_SECONDS)


def load_spots(csv_path: Path = SPOTS_CSV) -> list[dict]:
    """Read hoshiba_spots.csv in file order -- same fields as start.py's
    get_spots(), but as a plain list (no Flask jsonify). Row order IS the
    contract: all_spots_forecast_request()'s response array order matches
    this list's order 1:1, and jobs/compute_forecast.py must read this CSV
    the same way to zip the two back together correctly."""
    spots = []
    with open(csv_path, "r", encoding="utf-8") as f:
        reader = csv.DictReader(f)
        for row in reader:
            spots.append({
                "name": row["name"],
                "lat": float(row["lat"]),
                "lon": float(row["lon"]),
                "town": row["town"],
                "district": row["district"],
                "buraku": row["buraku"],
            })
    return spots


def _chunk_spots(spots: list[dict], size: int = ALL_SPOTS_CHUNK_SIZE) -> list[list[dict]]:
    """Split spots into ordered, non-overlapping chunks of at most `size`.
    Concatenating the chunks back in order reconstructs the original list
    exactly -- the property _prefetch_all_spots_forecast() relies on to
    merge per-chunk responses back into one 334-point array."""
    return [spots[i:i + size] for i in range(0, len(spots), size)]


def _fetch_all_spots_forecast_chunk(chunk: list[dict]) -> tuple[list | None, dict]:
    """Fetch ONE chunk (<=ALL_SPOTS_CHUNK_SIZE points) as a single
    multi-location request. Returns (data_array, info) where data_array is
    the parsed per-point array on success, or None on ANY failure (network
    error, rate limit, non-2xx, invalid JSON, wrong point count) -- `info`
    always carries enough fields for the caller to log the specific reason
    and decide the run's exit code, mirroring the single-request version's
    per-failure-type return codes exactly (see _prefetch_all_spots_forecast)."""
    req = all_spots_forecast_request(chunk)
    started = time.perf_counter()
    try:
        resp = requests.get(req.url(), timeout=60)
    except requests.exceptions.RequestException as e:
        elapsed_ms = int((time.perf_counter() - started) * 1000)
        return None, {"reason": "network_error", "status": type(e).__name__, "elapsed_ms": elapsed_ms}

    elapsed_ms = int((time.perf_counter() - started) * 1000)
    if resp.status_code == 429:
        return None, {"reason": "rate_limited", "status": 429, "elapsed_ms": elapsed_ms,
                       "retry_after": resp.headers.get("Retry-After")}

    if resp.status_code < 200 or resp.status_code >= 300:
        return None, {"reason": "http_error", "status": resp.status_code, "elapsed_ms": elapsed_ms}

    try:
        data = resp.json()
    except Exception:
        return None, {"reason": "invalid_json", "elapsed_ms": elapsed_ms}

    if not isinstance(data, list) or len(data) != len(chunk):
        return None, {
            "reason": "point_count_mismatch", "elapsed_ms": elapsed_ms,
            "expected": len(chunk),
            "got": len(data) if isinstance(data, list) else type(data).__name__,
        }

    return data, {"reason": "ok", "elapsed_ms": elapsed_ms, "response_bytes": len(resp.content)}


def _fetch_all_spots_forecast_chunk_with_retry(chunk: list[dict], *, chunk_index: int, chunk_count: int,
                                                api_type: str) -> tuple[list | None, dict]:
    """Wraps _fetch_all_spots_forecast_chunk() with the 429-only retry policy
    (see module docstring's "RATE-LIMIT RETRY FIX" section). Any failure
    reason OTHER than `rate_limited` returns immediately after the first
    attempt, unchanged from before this fix. On `rate_limited`, retries the
    SAME chunk up to RATE_LIMIT_MAX_ATTEMPTS total attempts, sleeping
    `Retry-After` seconds (parsed/capped by _parse_retry_after_seconds())
    between attempts and logging a `rate_limited_retry` event before each
    retry. If every attempt is exhausted, returns the last (still
    rate_limited) result -- the caller logs/exits exactly as it did before
    this fix."""
    info: dict = {}
    for attempt in range(1, RATE_LIMIT_MAX_ATTEMPTS + 1):
        chunk_data, info = _fetch_all_spots_forecast_chunk(chunk)
        if chunk_data is not None:
            return chunk_data, info
        if info["reason"] != "rate_limited" or attempt == RATE_LIMIT_MAX_ATTEMPTS:
            return None, info
        sleep_seconds = _parse_retry_after_seconds(info.get("retry_after"))
        log_event(event="rate_limited_retry", api_type=api_type, chunk_index=chunk_index,
                  chunk_count=chunk_count, attempt=attempt, sleep_seconds=sleep_seconds)
        time.sleep(sleep_seconds)
    return None, info


# A chunk failure's `reason` maps to the SAME exit code the old single-request
# version returned for that failure type (0 = transient/will retry on the next
# scheduled run, not worth failing the Actions job over; 1 = a real failure
# worth surfacing). Chunking must not change this run-level exit-code policy.
# Also reused by _prefetch_summit() for its own per-attempt failure reasons
# (`invalid_response` is summit-only; `point_count_mismatch` is chunk-only --
# both are hard failures, so they share the same exit code).
_CHUNK_FAILURE_EXIT_CODE = {
    "network_error": 0,
    "rate_limited": 0,
    "invalid_json": 0,
    "http_error": 1,
    "point_count_mismatch": 1,
    "invalid_response": 1,
}


def _prefetch_all_spots_forecast(spots: list[dict]) -> int:
    # This full-spot-list request is used ONLY to derive the cache identity/
    # redis_key (a hash of ALL 334 ordered (lat,lon) pairs) -- the same key
    # jobs/compute_forecast.py and jobs/shadow_compare_forecast.py look up by
    # calling all_spots_forecast_request() with the SAME full spot list.
    # Its .url() is NEVER fetched directly -- that 334-point URL is exactly
    # the ~8.3KB request that 414'd (see module docstring).
    req = all_spots_forecast_request(spots)
    chunks = _chunk_spots(spots)
    started = time.perf_counter()
    log_event(event="request", api_type=req.api_type, status="start",
              points=len(spots), chunk_size=ALL_SPOTS_CHUNK_SIZE, chunk_count=len(chunks))

    merged_data: list = []
    for i, chunk in enumerate(chunks):
        chunk_data, info = _fetch_all_spots_forecast_chunk_with_retry(
            chunk, chunk_index=i, chunk_count=len(chunks), api_type=req.api_type)
        if chunk_data is None:
            # All-or-nothing (item 3's hard constraint): one failed chunk
            # means this run writes NOTHING, exactly like the existing
            # freshness gate never stamps a partial/stale result as fresh.
            # merged_data from any earlier-succeeding chunks is discarded.
            log_event(event=info["reason"], api_type=req.api_type, chunk_index=i,
                      chunk_count=len(chunks), chunk_points=len(chunk),
                      status=info.get("status"), elapsed_ms=info.get("elapsed_ms"),
                      retry_after=info.get("retry_after"),
                      expected=info.get("expected"), got=info.get("got"))
            return _CHUNK_FAILURE_EXIT_CODE[info["reason"]]
        merged_data.extend(chunk_data)
        if i < len(chunks) - 1:
            time.sleep(ALL_SPOTS_CHUNK_PACING_SECONDS)

    elapsed_ms = int((time.perf_counter() - started) * 1000)
    ok, reason = validate_all_spots_forecast_response(merged_data, expected_points=len(spots))
    if not ok:
        log_event(event="invalid_response", api_type=req.api_type, status=reason, elapsed_ms=elapsed_ms)
        return 1

    payload_bytes = len(json.dumps(merged_data, ensure_ascii=False).encode("utf-8"))
    record = make_prefetch_record(req, merged_data, ttl_seconds=ALL_SPOTS_TTL_SECONDS)
    if not redis_set_json(req.redis_key, record, ALL_SPOTS_TTL_SECONDS):
        log_event(event="cache_write", api_type=req.api_type, status="failed", elapsed_ms=elapsed_ms)
        return 1

    log_event(
        event="success", api_type=req.api_type, status="ok",
        elapsed_ms=elapsed_ms, fetched_at=record["fetched_at"],
        points=len(spots), response_bytes=payload_bytes, chunk_count=len(chunks),
    )
    return 0


def _fetch_summit_once(req) -> tuple[dict | None, dict]:
    """Single-attempt summit fetch. Returns (data, info) in the same shape as
    _fetch_all_spots_forecast_chunk(): data is the parsed/validated JSON
    response on success, or None on ANY failure, with info["reason"] carrying
    the failure type _prefetch_summit() logs and maps to an exit code via
    _CHUNK_FAILURE_EXIT_CODE."""
    started = time.perf_counter()
    try:
        resp = requests.get(req.url(), timeout=15)
    except requests.exceptions.RequestException as e:
        elapsed_ms = int((time.perf_counter() - started) * 1000)
        return None, {"reason": "network_error", "status": type(e).__name__, "elapsed_ms": elapsed_ms}

    elapsed_ms = int((time.perf_counter() - started) * 1000)
    if resp.status_code == 429:
        return None, {"reason": "rate_limited", "status": 429, "elapsed_ms": elapsed_ms,
                       "retry_after": resp.headers.get("Retry-After")}

    if resp.status_code < 200 or resp.status_code >= 300:
        return None, {"reason": "http_error", "status": resp.status_code, "elapsed_ms": elapsed_ms}

    try:
        data = resp.json()
    except Exception:
        return None, {"reason": "invalid_json", "elapsed_ms": elapsed_ms}

    ok, validation_reason = validate_forecast_response(data, daily_vars=None, hourly_vars=SUMMIT_HOURLY_VARS)
    if not ok:
        return None, {"reason": "invalid_response", "status": validation_reason, "elapsed_ms": elapsed_ms}

    return data, {"reason": "ok", "elapsed_ms": elapsed_ms}


def _fetch_summit_with_retry(req) -> tuple[dict | None, dict]:
    """Same 429-only retry policy as _fetch_all_spots_forecast_chunk_with_retry()
    (see module docstring's "RATE-LIMIT RETRY FIX" section), applied to the
    summit fetch. Logs `rate_limited_retry` with `attempt`/`sleep_seconds`
    only -- no `chunk_index`, since the summit fetch is a single point, not
    chunked."""
    info: dict = {}
    for attempt in range(1, RATE_LIMIT_MAX_ATTEMPTS + 1):
        data, info = _fetch_summit_once(req)
        if data is not None:
            return data, info
        if info["reason"] != "rate_limited" or attempt == RATE_LIMIT_MAX_ATTEMPTS:
            return None, info
        sleep_seconds = _parse_retry_after_seconds(info.get("retry_after"))
        log_event(event="rate_limited_retry", api_type=req.api_type, attempt=attempt, sleep_seconds=sleep_seconds)
        time.sleep(sleep_seconds)
    return None, info


def _prefetch_summit() -> int:
    req = summit_forecast_request(SUMMIT_LAT, SUMMIT_LON)
    started = time.perf_counter()
    log_event(event="request", api_type=req.api_type, status="start")

    data, info = _fetch_summit_with_retry(req)
    elapsed_ms = int((time.perf_counter() - started) * 1000)
    if data is None:
        log_event(event=info["reason"], api_type=req.api_type, status=info.get("status"),
                  elapsed_ms=info.get("elapsed_ms"), retry_after=info.get("retry_after"))
        return _CHUNK_FAILURE_EXIT_CODE[info["reason"]]

    record = make_prefetch_record(req, data, ttl_seconds=SUMMIT_TTL_SECONDS)
    if not redis_set_json(req.redis_key, record, SUMMIT_TTL_SECONDS):
        log_event(event="cache_write", api_type=req.api_type, status="failed", elapsed_ms=elapsed_ms)
        return 1

    log_event(event="success", api_type=req.api_type, status="ok", elapsed_ms=elapsed_ms, fetched_at=record["fetched_at"])
    return 0


def main(argv=None) -> int:
    spots = load_spots()
    all_spots_result = _prefetch_all_spots_forecast(spots)
    summit_result = _prefetch_summit()
    return 1 if (all_spots_result or summit_result) else 0


if __name__ == "__main__":
    sys.exit(main())
