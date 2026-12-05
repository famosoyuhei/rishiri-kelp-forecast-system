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

Only TWO Open-Meteo API calls per run, regardless of spot count:
  1. all_spots_forecast_request() -- ONE multi-location call for all 334
     spots' daily+hourly forecast (comma-separated lat/lon, same trick
     field_grid_request() uses for the 49-point grid).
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


def log_event(**fields) -> None:
    safe = {k: v for k, v in fields.items() if v is not None}
    print(json.dumps(safe, ensure_ascii=False, sort_keys=True))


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


def _prefetch_all_spots_forecast(spots: list[dict]) -> int:
    req = all_spots_forecast_request(spots)
    started = time.perf_counter()
    log_event(event="request", api_type=req.api_type, status="start", points=len(spots))

    try:
        resp = requests.get(req.url(), timeout=60)
    except requests.exceptions.RequestException as e:
        elapsed_ms = int((time.perf_counter() - started) * 1000)
        log_event(event="network_error", api_type=req.api_type, status=type(e).__name__, elapsed_ms=elapsed_ms)
        return 0

    elapsed_ms = int((time.perf_counter() - started) * 1000)
    if resp.status_code == 429:
        log_event(event="rate_limited", api_type=req.api_type, status=429, elapsed_ms=elapsed_ms,
                   retry_after=resp.headers.get("Retry-After"))
        return 0

    if resp.status_code < 200 or resp.status_code >= 300:
        log_event(event="http_error", api_type=req.api_type, status=resp.status_code, elapsed_ms=elapsed_ms)
        return 1

    try:
        data = resp.json()
    except Exception:
        log_event(event="invalid_json", api_type=req.api_type, elapsed_ms=elapsed_ms)
        return 0

    ok, reason = validate_all_spots_forecast_response(data, expected_points=len(spots))
    if not ok:
        log_event(event="invalid_response", api_type=req.api_type, status=reason, elapsed_ms=elapsed_ms)
        return 1

    payload_bytes = len(resp.content)
    record = make_prefetch_record(req, data, ttl_seconds=ALL_SPOTS_TTL_SECONDS)
    if not redis_set_json(req.redis_key, record, ALL_SPOTS_TTL_SECONDS):
        log_event(event="cache_write", api_type=req.api_type, status="failed", elapsed_ms=elapsed_ms)
        return 1

    log_event(
        event="success", api_type=req.api_type, status="ok",
        elapsed_ms=elapsed_ms, fetched_at=record["fetched_at"],
        points=len(spots), response_bytes=payload_bytes,
    )
    return 0


def _prefetch_summit() -> int:
    req = summit_forecast_request(SUMMIT_LAT, SUMMIT_LON)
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
        log_event(event="rate_limited", api_type=req.api_type, status=429, elapsed_ms=elapsed_ms,
                   retry_after=resp.headers.get("Retry-After"))
        return 0

    if resp.status_code < 200 or resp.status_code >= 300:
        log_event(event="http_error", api_type=req.api_type, status=resp.status_code, elapsed_ms=elapsed_ms)
        return 1

    try:
        data = resp.json()
    except Exception:
        log_event(event="invalid_json", api_type=req.api_type, elapsed_ms=elapsed_ms)
        return 0

    ok, reason = validate_forecast_response(data, daily_vars=None, hourly_vars=SUMMIT_HOURLY_VARS)
    if not ok:
        log_event(event="invalid_response", api_type=req.api_type, status=reason, elapsed_ms=elapsed_ms)
        return 1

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
