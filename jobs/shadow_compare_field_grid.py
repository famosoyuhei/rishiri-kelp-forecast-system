#!/usr/bin/env python3
"""One-off shadow-validation script for jobs/compute_field_grid.py (Phase 0
design doc §4.2 Step 2).

For a sample of (type, day[, hour]) combinations, this script:
  1. Computes the field exactly as jobs/compute_field_grid.py does (same
     prefetch-only code path, same monkeypatches -- see that module's
     docstring), WITHOUT writing anything to Redis.
  2. Fetches the live Render /api/analysis/field response for the same
     combination over plain HTTPS (no secret needed -- it's the public
     production endpoint).
  3. Compares the two point-by-point (both sides iterate the same
     deterministic 49-point grid in the same order, so index-based pairing
     is safe) and reports, per type: point count, exact-match count/rate,
     and max absolute deviation of the numeric `value` field.

This is NOT part of the recurring prefetch/compute schedule -- it is wired
into fetch-field-grid-cache.yml behind a `workflow_dispatch` input
(run_shadow_compare) so it only runs when explicitly requested, since it
makes a handful of live requests to the production Render URL purely for
comparison and is meant to be run a small number of times while validating
this step, not on every ~20-45 minute cycle.

A deviation here is expected, not necessarily a bug: this job's computed
value is derived from whatever snapshot jobs/fetch_field_grid_cache.py most
recently stored in Redis, while Render's live answer (for any (type, day)
not already covered by Render's own FIELD_PREFETCH_* allowlist, which
defaults to only type=score/day=0) comes from its own independent, later
Open-Meteo call -- so some drift from "different snapshot time" is the
single most likely explained cause of any mismatch, not a logic error. See
the companion PR description for how this script's actual output was read.
"""
from __future__ import annotations

import json
import sys
import time
from pathlib import Path

import requests

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import compute_field_grid as cfg  # noqa: E402  (jobs/compute_field_grid.py)

RENDER_BASE_URL = "https://rishiri-kelp-forecast-system.onrender.com"

# Representative sample -- not the full 182-entry scope. One score day plus
# one (day, hour) for each of the other five types is enough to tell whether
# this job's computation matches production; the companion PR description
# explains why a full-scope comparison wasn't necessary for this check.
SAMPLE: list[tuple[str, int, int]] = [
    ("score", 0, cfg._SCORE_CACHE_HOUR),
    ("wind", 0, 10),
    ("humidity", 0, 10),
    ("temperature", 0, 10),
    ("solar", 0, 10),
    ("precipitation", 0, 10),
]


def log_event(**fields) -> None:
    safe = {k: v for k, v in fields.items() if v is not None}
    print(json.dumps(safe, ensure_ascii=False, sort_keys=True))


def _fetch_live(field_type: str, day: int, hour: int) -> dict | None:
    params = {"type": field_type, "day": day}
    if field_type != "score":
        params["hour"] = hour
    try:
        resp = requests.get(f"{RENDER_BASE_URL}/api/analysis/field", params=params, timeout=30)
        resp.raise_for_status()
        data = resp.json()
        if data.get("status") != "success":
            return None
        return data
    except Exception as e:
        log_event(event="live_fetch_error", type=field_type, day=day, hour=hour, error=str(e)[:200])
        return None


def _points_key(field_type: str) -> str:
    return "vectors" if field_type == "wind" else "points"


def _compare(field_type: str, day: int, hour: int, ours: dict, theirs: dict) -> dict:
    key = _points_key(field_type)
    ours_points = ours.get(key, [])
    theirs_points = theirs.get(key, [])
    n = min(len(ours_points), len(theirs_points))
    exact = 0
    max_dev = 0.0
    compared = 0
    value_field = "speed" if field_type == "wind" else "value"
    for i in range(n):
        a = ours_points[i].get(value_field)
        b = theirs_points[i].get(value_field)
        if a is None or b is None:
            continue
        compared += 1
        dev = abs(a - b)
        if dev == 0:
            exact += 1
        if dev > max_dev:
            max_dev = dev
    return {
        "type": field_type, "day": day, "hour": hour,
        "ours_points": len(ours_points), "theirs_points": len(theirs_points),
        "compared": compared, "exact_match": exact,
        "match_rate": round(exact / compared, 4) if compared else None,
        "max_abs_deviation": round(max_dev, 4),
        "ours_generated_at": ours.get("generated_at"),
        "theirs_generated_at": theirs.get("generated_at"),
        "theirs_cache_hit": (theirs.get("cache") or {}).get("hit"),
    }


def main(argv=None) -> int:
    generated_at = cfg.start.datetime.now(cfg.start.JST)
    results = []
    for field_type, day, hour in SAMPLE:
        t0 = time.perf_counter()
        if field_type == "score":
            compute_fn = lambda d=day: cfg.start._compute_score_field(d)
        else:
            compute_fn = lambda ft=field_type, d=day, h=hour: cfg._DISPATCH[ft](d, h)
        try:
            data = compute_fn()
        except Exception as e:
            log_event(event="compute_error", type=field_type, day=day, hour=hour, error=str(e)[:200])
            continue
        if "error" in data:
            log_event(event="compute_miss", type=field_type, day=day, hour=hour, reason=str(data["error"])[:200])
            continue
        ours = cfg._build_response(field_type, day, data, generated_at)
        elapsed_ms = int((time.perf_counter() - t0) * 1000)

        theirs = _fetch_live(field_type, day, hour)
        if theirs is None:
            log_event(event="live_miss", type=field_type, day=day, hour=hour, elapsed_ms=elapsed_ms)
            continue

        comparison = _compare(field_type, day, hour, ours, theirs)
        comparison["elapsed_ms"] = elapsed_ms
        log_event(event="comparison", **comparison)
        results.append(comparison)

    log_event(event="summary", compared_types=len(results),
              types=[r["type"] for r in results],
              max_deviation_overall=round(max((r["max_abs_deviation"] for r in results), default=0.0), 4))
    return 0 if results else 1


if __name__ == "__main__":
    raise SystemExit(main())
