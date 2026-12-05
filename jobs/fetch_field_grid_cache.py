#!/usr/bin/env python3
"""Prefetch the 49-point island-distribution grid's raw Open-Meteo response,
plus one island-center sea-surface-temperature (SST) point for the grid's
fog-risk input.

This script is intended for GitHub Actions. It does not call Render and does
not compute drying scores, foehn adjustments, or any other domain logic --
just fetches and validates the raw multi-location Forecast API response (and,
separately, the single-point Marine API SST response) and stores both in
Upstash Redis, mirroring jobs/fetch_open_meteo_for_notifications.py's
structure. See docs/OPEN_METEO_TEMPORARY_PREFETCH.md for the wider prefetch
mitigation this is part of.

The SST prefetch (2026-12-05 bandwidth/correctness follow-up, item 1) is ONE
extra single-location Marine API request per run -- jobs/compute_field_grid.py
reads it instead of its previous `[None] * 7` monkeypatch, so the grid's
fog-risk term (previously always "unknown") now matches the live Render
computation's input whenever the prefetch is fresh/stale-but-usable. See
jobs/compute_field_grid.py's module docstring for how it's consumed, and
open_meteo_prefetch.py's ISLAND_CENTER_LAT/LON comment for why this uses the
same point as start.py's live _compute_score_field() SST call.
"""
from __future__ import annotations

from datetime import timedelta, timezone
from email.utils import parsedate_to_datetime
import json
from pathlib import Path
import sys
import time

import requests

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from open_meteo_prefetch import (  # noqa: E402
    FIELD_GRID_STALE_MAX_AGE_MINUTES,
    GITHUB_ACTIONS_CIRCUIT_KEY,
    ISLAND_CENTER_LAT,
    ISLAND_CENTER_LON,
    MARINE_HOURLY_VARS,
    MARINE_STALE_MAX_AGE_MINUTES,
    build_rishiri_grid,
    field_grid_request,
    iso_utc,
    make_prefetch_record,
    marine_forecast_request,
    parse_iso_utc,
    redis_set_json,
    utc_now,
    validate_field_grid_response,
    validate_forecast_response,
)

TTL_SECONDS = FIELD_GRID_STALE_MAX_AGE_MINUTES * 60
SST_TTL_SECONDS = MARINE_STALE_MAX_AGE_MINUTES * 60


def log_event(**fields) -> None:
    safe = {k: v for k, v in fields.items() if v is not None}
    print(json.dumps(safe, ensure_ascii=False, sort_keys=True))


def _open_github_circuit(retry_after: str | None) -> None:
    now = utc_now()
    retry_at = None
    if retry_after:
        try:
            seconds = int(retry_after)
            retry_at = now + timedelta(seconds=max(0, seconds))
        except ValueError:
            try:
                parsed = parsedate_to_datetime(retry_after)
                if parsed.tzinfo is None:
                    parsed = parsed.replace(tzinfo=timezone.utc)
                retry_at = parsed.astimezone(timezone.utc)
            except Exception:
                retry_at = parse_iso_utc(retry_after)
    retry_at = (retry_at or (now + timedelta(minutes=30))) + timedelta(minutes=5)
    payload = {
        "opened_at": iso_utc(now),
        "retry_after_at": iso_utc(retry_at),
        "reason": "429",
        "source": "github_actions",
        "consecutive_429_count": 1,
    }
    ttl = max(1, int((retry_at - now).total_seconds()))
    redis_set_json(GITHUB_ACTIONS_CIRCUIT_KEY, payload, ttl)


def _prefetch_field_grid() -> int:
    req = field_grid_request()
    expected_points = len(build_rishiri_grid())
    started = time.perf_counter()
    log_event(event="request", api_type=req.api_type, status="start", points=expected_points)

    try:
        resp = requests.get(req.url(), timeout=30)
    except requests.exceptions.RequestException as e:
        elapsed_ms = int((time.perf_counter() - started) * 1000)
        log_event(event="network_error", api_type=req.api_type, status=type(e).__name__, elapsed_ms=elapsed_ms)
        # A transient network error just means this run's data doesn't get
        # refreshed -- the previous prefetch stays valid until its own TTL
        # expires, and the next scheduled run tries again. Not worth a
        # "Run failed" email (same rationale as fetch_open_meteo_for_notifications.py).
        return 0

    elapsed_ms = int((time.perf_counter() - started) * 1000)
    if resp.status_code == 429:
        retry_after = resp.headers.get("Retry-After")
        _open_github_circuit(retry_after)
        log_event(
            event="rate_limited", api_type=req.api_type, status=429,
            elapsed_ms=elapsed_ms, retry_after=retry_after,
        )
        # A 429 is an expected, designed-for outcome (this prefetch exists
        # specifically to survive a sustained Open-Meteo 429) -- not a bug.
        return 0

    if resp.status_code < 200 or resp.status_code >= 300:
        log_event(event="http_error", api_type=req.api_type, status=resp.status_code, elapsed_ms=elapsed_ms)
        return 1

    try:
        data = resp.json()
    except Exception:
        log_event(event="invalid_json", api_type=req.api_type, elapsed_ms=elapsed_ms)
        # 2026-09-02: confirmed live (2 of 100 runs that day) -- a 2xx response
        # whose body doesn't parse as JSON is a transport-layer hiccup
        # (truncated/malformed body for this particular large 49-point
        # multi-location payload), not a real API or logic error, and both
        # observed occurrences self-healed on the very next run (this job
        # re-runs every ~15-45 min via cron-job.org/schedule). Same rationale
        # as the network_error case above: not worth a "Run failed" email --
        # the previous prefetch entry just stays valid until its own TTL.
        return 0

    ok, reason = validate_field_grid_response(data, expected_points=expected_points)
    if not ok:
        log_event(event="invalid_response", api_type=req.api_type, status=reason, elapsed_ms=elapsed_ms)
        return 1

    record = make_prefetch_record(req, data, ttl_seconds=TTL_SECONDS)
    if not redis_set_json(req.redis_key, record, TTL_SECONDS):
        log_event(event="cache_write", api_type=req.api_type, status="failed", elapsed_ms=elapsed_ms)
        return 1

    log_event(
        event="success", api_type=req.api_type, status="ok",
        elapsed_ms=elapsed_ms, fetched_at=record["fetched_at"],
    )
    return 0


def _prefetch_island_sst() -> int:
    """
    One single-point Marine API request for the island-center SST
    (ISLAND_CENTER_LAT/ISLAND_CENTER_LON -- the same point start.py's
    _compute_score_field() already uses for its one live SST call per run;
    see open_meteo_prefetch.py's comment on these constants). This is the
    only new Open-Meteo API call this job's 2026-12-05 SST follow-up adds.

    Same soft/hard failure split as _prefetch_field_grid(): a transient
    network error, a 429, or an unparseable body just means this run's SST
    doesn't get refreshed (the previous prefetch entry -- if any -- stays
    valid under its own stale TTL); a genuine HTTP error, a structurally
    invalid body, or a Redis write failure is reported as a failure.
    """
    req = marine_forecast_request(ISLAND_CENTER_LAT, ISLAND_CENTER_LON)
    started = time.perf_counter()
    log_event(event="request", api_type=req.api_type, status="start")

    try:
        resp = requests.get(req.url(), timeout=15)
    except requests.exceptions.RequestException as e:
        elapsed_ms = int((time.perf_counter() - started) * 1000)
        log_event(event="network_error", api_type=req.api_type, status=type(e).__name__, elapsed_ms=elapsed_ms)
        return 0

    elapsed_ms = int((time.perf_counter() - started) * 1000)
    if resp.status_code == 429:
        retry_after = resp.headers.get("Retry-After")
        _open_github_circuit(retry_after)
        log_event(
            event="rate_limited", api_type=req.api_type, status=429,
            elapsed_ms=elapsed_ms, retry_after=retry_after,
        )
        return 0

    if resp.status_code < 200 or resp.status_code >= 300:
        log_event(event="http_error", api_type=req.api_type, status=resp.status_code, elapsed_ms=elapsed_ms)
        return 1

    try:
        data = resp.json()
    except Exception:
        log_event(event="invalid_json", api_type=req.api_type, elapsed_ms=elapsed_ms)
        return 0

    ok, reason = validate_forecast_response(data, daily_vars=None, hourly_vars=MARINE_HOURLY_VARS)
    if not ok:
        log_event(event="invalid_response", api_type=req.api_type, status=reason, elapsed_ms=elapsed_ms)
        return 1

    record = make_prefetch_record(req, data, ttl_seconds=SST_TTL_SECONDS)
    if not redis_set_json(req.redis_key, record, SST_TTL_SECONDS):
        log_event(event="cache_write", api_type=req.api_type, status="failed", elapsed_ms=elapsed_ms)
        return 1

    log_event(
        event="success", api_type=req.api_type, status="ok",
        elapsed_ms=elapsed_ms, fetched_at=record["fetched_at"],
    )
    return 0


def main(argv=None) -> int:
    # Both prefetches run independently of each other's outcome -- a miss on
    # one (e.g. a 429 on the big field_grid request) must not skip the other.
    field_grid_result = _prefetch_field_grid()
    sst_result = _prefetch_island_sst()
    return 1 if (field_grid_result or sst_result) else 0


if __name__ == "__main__":
    raise SystemExit(main())
