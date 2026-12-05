#!/usr/bin/env python3
"""One-off shadow-validation script for jobs/compute_forecast.py (Phase 1
Step 3, item 5).

For a small sample of real spots, this script:
  1. Reads the SAME all_spots_forecast prefetch snapshot
     jobs/compute_forecast.py's main() reads, and computes each sampled
     spot's forecast via compute_spot_forecasts() -- WITHOUT writing
     anything to Redis (this script never calls shadow_redis_set()).
  2. Fetches the live Render /api/forecast response for the same spot
     (lat/lon/name) over plain HTTPS -- no secret needed, it's the public
     production endpoint.
  3. Compares the two, day-by-day (0-6), on drying_score and the
     daily_summary breakdown fields a human would actually look at, and
     reports: per-spot/day exact-match / numeric max-deviation, and an
     explicit root-cause bucket for every numeric mismatch.

This is NOT part of the recurring prefetch/compute schedule -- wired into
compute-forecast-batch.yml behind a `workflow_dispatch` input
(run_shadow_compare), same convention as
jobs/shadow_compare_field_grid.py / fetch-field-grid-cache.yml.

IMPORTANT -- this script needs live network access to BOTH Upstash (to read
the prefetch snapshot) and the production Render URL. Neither is reachable
from the sandbox this job was written in (confirmed via direct 403s through
the agent proxy to both hosts), so this script could not be executed while
writing the Step 3 PR. tests/test_compute_forecast_equivalence.py is the
local, fully-offline substitute used instead (see its own docstring) --
it proves the computation itself is correct by calling the real
start.get_forecast() in-process with mocked-identical input. This script is
for Yuhei to run for real after merging, via the documented
workflow_dispatch steps in the PR body.

A deviation here is EXPECTED, not necessarily a bug, for two independently
documented reasons (see compute_forecast.py's module docstring):
  (a) Time skew: this script's computed value is derived from whatever
      all_spots_forecast prefetch snapshot was most recently stored,
      while Render's live answer always calls Open-Meteo at request time
      (or reads its OWN prefetch bundle for canary/LINE-registered spots --
      see (b)). Different fetch times -> different raw weather data is the
      single most likely cause of any deviation, not a logic error.
  (b) Elevation-source skew: for any spot NOT currently taking Render's
      enhanced-prefetch path (_enhanced_prefetch_enabled() -- off by
      default via OPEN_METEO_ENHANCED_PREFETCH_ENABLED, or on only for the
      static canary allowlist / spots with an active LINE subscription),
      Render's live path calls get_elevation() (a real Open-Meteo
      Elevation API value), while this job always uses
      _approximate_elevation_no_network() -- a deliberately different,
      network-free approximation. For a spot that IS currently on the
      enhanced-prefetch path, Render uses the SAME approximation (or a
      manually-verified CANARY_SPOT_ELEVATIONS_M override), so this source
      does not apply to that spot.

Any deviation NOT explained by (a) or (b) is reported as unexplained --
per the task's own instruction, Step 3b should not proceed while
unexplained deviations remain open.
"""
from __future__ import annotations

import json
import sys
import time
from pathlib import Path

import requests

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import compute_forecast as cfore  # noqa: E402  (jobs/compute_forecast.py)
import start  # noqa: E402
import open_meteo_prefetch as omp  # noqa: E402

RENDER_BASE_URL = "https://rishiri-kelp-forecast-system.onrender.com"

# Representative sample, not the full 334 spots -- enough to tell whether
# this job's computation tracks production, spread across different
# districts/directions so a bug tied to one terrain classification
# (forest/coastal/elevation band) would show up. H_1631_1434 is the spot
# the real-measured drying-threshold data (THRESHOLD_UPDATE_SUMMARY.md)
# comes from, so it is always included.
SAMPLE_SPOT_NAMES = [
    "H_1631_1434",  # 沓形 (measured-threshold reference spot)
    "A_1783_1383",  # アメダス沓形 (special point)
    "A_2417_1867",  # アメダス本泊 (special point, island north)
]

# Numeric daily_summary fields worth a max-abs-deviation comparison.
# Categorical/text fields (suitability, estimated_drying_time, wind_warning,
# fog_risk_summary, stage_analysis, local_risk_adjustments) are compared for
# exact equality only, since "deviation" has no numeric meaning for them.
_NUMERIC_FIELDS = (
    "drying_score", "wind_speed", "precipitation", "avg_solar_radiation",
    "foehn_bonus", "sea_surface_temperature",
)
_EXACT_FIELDS = ("suitability", "fog_risk_summary", "sst_fog_risk")

# Conservative, DELIBERATELY SMALL tolerances (code-review finding,
# 2026-12-05): a possible cause existing (elevation-source difference,
# prefetch-vs-live time skew) is not evidence it explains a GIVEN
# deviation's actual size -- that was this script's original bug, which
# made every comparison with any deviation auto-"explained" and the
# unexplained-deviation gate in main() unreachable. These numbers have no
# measured correlation data behind them yet (none exists until this script
# is actually run against production); they are a conservative starting
# point only, meant to flag anything beyond a small, plausible wobble as
# unexplained by default. A field not listed here always falls through to
# unexplained for ANY nonzero deviation. Tune these once real deviation
# data exists (see this PR's shadow-comparison section).
_PLAUSIBLY_EXPLAINED_TOLERANCE = {
    "drying_score": 10,
    "wind_speed": 2.0,
    "precipitation": 2.0,
    "avg_solar_radiation": 100.0,
    "foehn_bonus": 5,
}


def log_event(**fields) -> None:
    safe = {k: v for k, v in fields.items() if v is not None}
    print(json.dumps(safe, ensure_ascii=False, sort_keys=True))


def _fetch_live(lat: float, lon: float, name: str) -> dict | None:
    try:
        resp = requests.get(
            f"{RENDER_BASE_URL}/api/forecast",
            params={"lat": lat, "lon": lon, "name": name}, timeout=30,
        )
        resp.raise_for_status()
        data = resp.json()
        if data.get("status") != "success":
            return None
        return data
    except Exception as e:
        log_event(event="live_fetch_error", spot=name, error=str(e)[:200])
        return None


def _classify_possible_causes(numeric_deviations: dict, exact_mismatches: list,
                               elevation_source_may_differ: bool) -> list:
    """Only attribute a deviation to the known candidate causes (time skew,
    elevation-source difference) when EVERY deviating field's magnitude is
    within _PLAUSIBLY_EXPLAINED_TOLERANCE -- a field not in that table, or
    exceeding its tolerance, keeps this comparison unexplained regardless
    of whether a candidate cause exists in principle. Any categorical
    (exact-field) mismatch is ALWAYS left unexplained: elevation/time-skew
    differences are not expected to flip a category outright, so a flip is
    worth a human look, not an automatic pass."""
    if exact_mismatches:
        return []
    if not numeric_deviations:
        return []
    for field, deviation in numeric_deviations.items():
        tolerance = _PLAUSIBLY_EXPLAINED_TOLERANCE.get(field)
        if tolerance is None or deviation > tolerance:
            return []
    causes = ["prefetch_vs_live_time_skew"]
    if elevation_source_may_differ:
        causes.append("elevation_source_difference")
    return causes


def _compare_day(ours: dict, theirs: dict) -> dict:
    o = ours["daily_summary"]
    t = theirs["daily_summary"]
    numeric_deviations = {}
    for field in _NUMERIC_FIELDS:
        a, b = o.get(field), t.get(field)
        if a is None or b is None:
            continue
        if a != b:
            numeric_deviations[field] = round(abs(a - b), 4)
    exact_mismatches = [f for f in _EXACT_FIELDS if o.get(f) != t.get(f)]
    return {
        "numeric_deviations": numeric_deviations,
        "exact_mismatches": exact_mismatches,
        "ours_drying_score": o.get("drying_score"),
        "theirs_drying_score": t.get("drying_score"),
    }


def main(argv=None) -> int:
    spots = cfore.load_spots()
    by_name = {s["name"]: s for s in spots}

    all_spots_req = omp.all_spots_forecast_request(spots)
    point_data_list, all_spots_meta = omp.load_all_spots_forecast_prefetch(
        all_spots_req, expected_points=len(spots),
    )
    if point_data_list is None:
        log_event(event="skip_run", reason=f"all_spots_forecast_{all_spots_meta.get('reason', 'miss')}")
        return 1

    summit_req = omp.summit_forecast_request(omp.SUMMIT_LAT, omp.SUMMIT_LON)
    summit_data, summit_meta = omp.load_prefetch(summit_req)
    summit_hourly = summit_data.get("hourly", {}) if summit_data is not None else None

    marine_req = omp.marine_forecast_request(omp.ISLAND_CENTER_LAT, omp.ISLAND_CENTER_LON)
    marine_data, marine_meta = omp.load_prefetch(
        marine_req, fresh_max_age_minutes=omp.MARINE_FRESH_MAX_AGE_MINUTES,
        stale_max_age_minutes=omp.MARINE_STALE_MAX_AGE_MINUTES,
    )
    hourly_sst = (marine_data.get("hourly", {}).get("sea_surface_temperature") or []) if marine_data is not None else []
    sst_list = start._reduce_hourly_sst_to_daily(hourly_sst) if hourly_sst else [None] * 7

    index_by_name = {s["name"]: i for i, s in enumerate(spots)}

    results = []
    for name in SAMPLE_SPOT_NAMES:
        spot = by_name.get(name)
        if spot is None:
            log_event(event="sample_spot_not_found", spot=name)
            continue
        idx = index_by_name[name]
        point_data = point_data_list[idx]

        t0 = time.perf_counter()
        try:
            ours = cfore.compute_spot_forecasts(spot, point_data, summit_hourly, sst_list)
        except Exception as e:
            log_event(event="compute_error", spot=name, error=str(e)[:200])
            continue
        elapsed_ms = int((time.perf_counter() - t0) * 1000)

        theirs = _fetch_live(spot["lat"], spot["lon"], name)
        if theirs is None:
            log_event(event="live_miss", spot=name, elapsed_ms=elapsed_ms)
            continue

        elevation_source_may_differ = not start._enhanced_prefetch_enabled(name)
        our_days = ours["forecasts"]
        their_days = theirs["forecasts"]
        n = min(len(our_days), len(their_days))
        for day in range(n):
            comparison = _compare_day(our_days[day], their_days[day])
            comparison.update(
                spot=name, day=day,
                elapsed_ms=elapsed_ms,
                all_spots_forecast_age_minutes=all_spots_meta.get("age_minutes"),
                possible_causes=_classify_possible_causes(
                    comparison["numeric_deviations"], comparison["exact_mismatches"],
                    elevation_source_may_differ,
                ),
            )
            log_event(event="comparison", **comparison)
            results.append(comparison)

    unexplained = [
        r for r in results
        if (r["numeric_deviations"] or r["exact_mismatches"]) and not r["possible_causes"]
    ]
    exact_match_days = sum(
        1 for r in results if not r["numeric_deviations"] and not r["exact_mismatches"]
    )
    log_event(
        event="summary",
        spots_compared=len(SAMPLE_SPOT_NAMES),
        day_comparisons=len(results),
        exact_match_days=exact_match_days,
        match_rate=round(exact_match_days / len(results), 4) if results else None,
        max_drying_score_deviation=round(
            max((r["numeric_deviations"].get("drying_score", 0.0) for r in results), default=0.0), 4
        ),
        unexplained_deviation_count=len(unexplained),
    )
    return 0 if results and not unexplained else 1


if __name__ == "__main__":
    raise SystemExit(main())
