#!/usr/bin/env python3
"""Compute the 49-point island-distribution grid's derived fields (score /
wind / humidity / temperature / solar / precipitation) from the raw
Open-Meteo data jobs/fetch_field_grid_cache.py already prefetched into
Upstash Redis, and write the results into start.py's existing field-cache key
space (``_field_cache_get``/``_field_cache_set``'s Redis keys, same
``fc2:{type}:{day}:{hour}`` naming and JSON payload shape ``get_analysis_field()``
writes today) so that Render's ``/api/analysis/field`` becomes a pure cache
read for every (type, day, hour) combination the frontend actually requests.

This script is intended for GitHub Actions, run right after the existing
prefetch step/job in the same workflow. It makes ZERO new Open-Meteo API
calls of its own -- see "Why no new API calls can happen here" below.

Scope (see docs/phase0_inventory_and_design.md §4.2 Step 2 and this job's
companion PR description for how this was determined from
kelp_drying_map.html):
    - type=score:                    day 0-6               (hour fixed at the
      cache key's default of 10, matching get_analysis_field()'s behavior
      when the frontend omits ``hour`` for type=score -- see loadFieldScore())
    - type=wind/humidity/temperature/solar/precipitation:
                                      day 0-6 x hour in {4, 7, 10, 13, 16}
      (kelp_drying_map.html's _ALLOWED_HOURS chips -- the only hours its UI
      can ever request; start._ALLOWED_HOURS is the same list on the Render
      side, imported here rather than re-declared so the two can never drift)
That is 7 + (5 * 7 * 5) = 182 cache entries per run.

Why `import start` rather than extracting the computation into a separate
module
--------------------------------------------------------------------------
Verified empirically (see this job's companion PR description) that
``import start`` alone -- unlike running wsgi.py -- never calls
``start._start_background_threads()`` (wsgi.py calls that separately after
import) and completes in under 2 seconds with no extra threads started, even
with no Upstash/network env vars set. It does construct the Flask app / CORS
/ Limiter objects at import time, but those stay inert until an HTTP request
actually arrives -- nothing here binds a port, spawns a server, or blocks.

Extracting ``_compute_score_field`` and friends into a standalone module
would have meant also extracting on the order of 15 interdependent pure
helper functions (``calculate_enhanced_drying_score``,
``_apply_local_risk_adjustments``, ``_compute_foehn_intensity_hours``,
``_apply_leeward_solar_boost``, ``mountain_azimuth``, ``assess_cape_risk``,
``_compute_fog_from_dewpoint``, ``assess_sst_fog_risk``, ``is_forest_area``,
``is_coastal_area``, ``get_onshore_wind_factor``, and six colour/category
helpers) -- each a chance to fork the logic. CLAUDE.md's score-unification
rule (``_apply_local_risk_adjustments()`` as the *only* place score
corrections may be applied) exists precisely because this logic already
drifted out of sync once between call sites. Importing start.py directly
and calling its functions unmodified guarantees byte-for-byte identical
results with zero duplication risk, at the cost of a heavier (Flask/pandas/
numpy/scipy) dependency footprint for this job than the minimal-deps
raw-data prefetch job uses.

Why no new Open-Meteo API calls can happen here
--------------------------------------------------------------------------
``start._field_prefetch_allowed(field_type, day)`` -- the existing gate that
makes start.py's own ``_fetch_field_grid_data()`` / ``_get_field_grid_elevations()``
prefer the GitHub-Actions-prefetched Redis data over a live call -- is
env-var gated (``FIELD_PREFETCH_ENABLED`` / ``FIELD_PREFETCH_TYPES`` /
``FIELD_PREFETCH_DAYS``), defaulting in production to *only* type=score,
day=0. This script sets those three env vars to cover every (type, day) in
its own scope before calling any ``_compute_*_field()``, so every weather
fetch inside them resolves via ``open_meteo_prefetch.load_field_grid_prefetch()``
(an Upstash Redis GET, no network) and every elevation lookup resolves via
the network-free ``_approximate_elevation_no_network()`` approximation.

Two monkeypatches are a safety net in case that gate is ever misconfigured
or the prefetch entry is missing/stale enough to count as a outright miss:
    - ``start._fetch_open_meteo_multi`` is replaced so it raises instead of
      making a live multi-location Forecast API call. A prefetch miss then
      surfaces as one caught, logged error for that single (type, day[, hour])
      combination -- exactly as a live-fetch failure already does in each
      ``_compute_*_field()``'s existing ``except Exception as e: return
      {'error': ...}`` -- rather than silently falling back to the network.
    - ``start.get_sea_surface_temperature`` (used only by
      ``_compute_score_field()``'s fog-risk input, via ``_get_field_sst()``)
      is replaced to always return ``[None] * 7``. There is no existing
      Actions prefetch for the grid's SST input (jobs/fetch_field_grid_cache.py
      only prefetches the Forecast API variables, not Marine API SST), so
      this field's fog-risk term is always 'unknown' in this job's computed
      output -- the exact same degraded-but-safe shape
      ``get_sea_surface_temperature()`` itself already falls back to on any
      non-rate-limit exception, and ``assess_sst_fog_risk(None, ...)``
      already handles it by design. This is a known, reported limitation of
      this job's output relative to a live Render computation (see the
      companion PR description's shadow-comparison results), not a bug.
"""
from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

# Force every (type, day) this job computes down start.py's existing
# Redis-prefetch-only code path -- must be set before `import start` reads
# them (it reads os.environ at call time via _field_prefetch_allowed(), not
# at import time, but setting them first keeps the intent obvious and avoids
# any ordering risk if that ever changes).
_ALL_FIELD_TYPES = ("score", "wind", "humidity", "temperature", "solar", "precipitation")
os.environ["FIELD_PREFETCH_ENABLED"] = "true"
os.environ["FIELD_PREFETCH_TYPES"] = ",".join(_ALL_FIELD_TYPES)
os.environ["FIELD_PREFETCH_DAYS"] = ",".join(str(d) for d in range(7))

import start  # noqa: E402  (must follow the env vars set above)


def _no_live_open_meteo_multi(lats, lons, hourly_vars):
    raise RuntimeError(
        "field_grid prefetch miss -- jobs/compute_field_grid.py never makes "
        "a live Open-Meteo call (see module docstring)"
    )


def _no_live_sst(lat, lon, source=None):
    return [None] * 7


start._fetch_open_meteo_multi = _no_live_open_meteo_multi
start.get_sea_surface_temperature = _no_live_sst

_DISPATCH = {
    "wind": start._compute_wind_field,
    "humidity": start._compute_humidity_field,
    "temperature": start._compute_temperature_field,
    "solar": start._compute_solar_field,
    "precipitation": start._compute_precipitation_field,
}

# get_analysis_field()'s cache key for type=score always resolves to this
# hour, because the frontend's loadFieldScore() never sends an `hour` query
# param and the route's `hour = int(request.args.get('hour', 10))` defaults
# to 10 regardless -- so `score`'s cache key is always `score:{day}:10`.
_SCORE_CACHE_HOUR = 10


def log_event(**fields) -> None:
    safe = {k: v for k, v in fields.items() if v is not None}
    print(json.dumps(safe, ensure_ascii=False, sort_keys=True))


def _build_response(field_type: str, day: int, data: dict, generated_at) -> dict:
    """Mirror get_analysis_field()'s response_data construction exactly
    (start.py L6189-6202) -- duplicated here deliberately rather than
    imported, since it is three lines of dict literal glue (not computation
    logic) and start.py's live route is explicitly out of scope to touch in
    this step."""
    target_date = start._field_target_date(day)
    return {
        "status": "success",
        "type": field_type,
        "day": day,
        "target_date": target_date,
        "timezone": "Asia/Tokyo",
        "generated_at": generated_at.isoformat(),
        "cache": {"hit": False, "stale": False},
        "data_resolution": {
            "source_model": "Open-Meteo JMA MSM/GSM",
            "note": "利尻島内はMSMで概ね5kmメッシュ。干場間の差は地形補正による推定値",
            "rendering": "client_leaflet",
        },
        **data,
    }


def _compute_and_write(field_type: str, day: int, hour: int, generated_at, compute_fn) -> dict:
    t0 = time.perf_counter()
    cache_key = f"{field_type}:{day}:{hour}"
    try:
        data = compute_fn()
    except Exception as e:
        elapsed_ms = int((time.perf_counter() - t0) * 1000)
        log_event(event="compute_error", type=field_type, day=day, hour=hour,
                  elapsed_ms=elapsed_ms, error=str(e)[:200])
        return {"type": field_type, "day": day, "hour": hour, "ok": False, "reason": "exception"}

    if "error" in data:
        elapsed_ms = int((time.perf_counter() - t0) * 1000)
        log_event(event="compute_miss", type=field_type, day=day, hour=hour,
                  elapsed_ms=elapsed_ms, reason=str(data["error"])[:200])
        return {"type": field_type, "day": day, "hour": hour, "ok": False, "reason": str(data["error"])}

    response_data = _build_response(field_type, day, data, generated_at)
    # Call _fc_redis_set() directly (not _field_cache_set()) so this job can
    # see whether the Redis write actually succeeded -- _field_cache_set()
    # always also writes its process-local in-memory fallback and returns
    # nothing, which would hide a Redis failure. The in-memory fallback is
    # irrelevant here since this process exits right after this run.
    redis_ok = start._fc_redis_set(cache_key, response_data, ttl=start._FIELD_CACHE_STALE_TTL)
    elapsed_ms = int((time.perf_counter() - t0) * 1000)
    log_event(event="write", type=field_type, day=day, hour=hour,
              elapsed_ms=elapsed_ms, redis_write=redis_ok)
    return {"type": field_type, "day": day, "hour": hour, "ok": True, "redis_write": redis_ok}


def compute_and_cache_all(generated_at) -> list[dict]:
    results = []
    for day in range(7):
        results.append(_compute_and_write(
            "score", day, _SCORE_CACHE_HOUR, generated_at,
            lambda d=day: start._compute_score_field(d),
        ))
    for day in range(7):
        for hour in start._ALLOWED_HOURS:
            for field_type in _DISPATCH:
                results.append(_compute_and_write(
                    field_type, day, hour, generated_at,
                    lambda ft=field_type, d=day, h=hour: _DISPATCH[ft](d, h),
                ))
    return results


def main(argv=None) -> int:
    generated_at = start.datetime.now(start.JST)
    t_start = time.perf_counter()
    results = compute_and_cache_all(generated_at)
    elapsed_ms = int((time.perf_counter() - t_start) * 1000)

    written = [r for r in results if r.get("ok") and r.get("redis_write")]
    computed_but_not_cached = [r for r in results if r.get("ok") and not r.get("redis_write")]
    missed = [r for r in results if not r.get("ok")]

    log_event(
        event="summary",
        total=len(results),
        written=len(written),
        computed_but_not_cached=len(computed_but_not_cached),
        missed=len(missed),
        elapsed_ms=elapsed_ms,
    )

    if not written:
        # Nothing could be cached at all this run -- either Redis is
        # unreachable/misconfigured, or the raw field_grid prefetch has no
        # usable entry yet (e.g. first run before fetch_field_grid_cache.py
        # has ever succeeded). Either way, worth a visibly failed CI run
        # rather than silently running at a 0% success rate forever. A
        # single/partial miss (the common case: one stale prefetch entry
        # among many) is NOT treated as a failure -- the previous cache
        # entry for that key just stays valid under its own stale TTL,
        # exactly like fetch_field_grid_cache.py's own miss handling.
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
