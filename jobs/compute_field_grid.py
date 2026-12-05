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
      is replaced to read jobs/fetch_field_grid_cache.py's single-point
      island-center SST prefetch from Redis (2026-12-05 follow-up; see
      ``_sst_from_prefetch()`` below) instead of making a live Marine API
      call. Before this, there was no Actions prefetch for the grid's SST
      input at all, so this field's fog-risk term was always 'unknown' in
      this job's computed output -- a known, reported gap relative to a live
      Render computation (see the Step 2 PR description's shadow-comparison
      results). It still degrades to ``[None] * 7`` -- the exact same shape
      ``get_sea_surface_temperature()`` itself already falls back to on any
      non-rate-limit exception -- whenever no fresh/stale-but-usable SST
      prefetch entry exists yet; ``assess_sst_fog_risk(None, ...)`` already
      handles that shape by design.

Freshness/staleness propagation (2026-12-05 bandwidth/correctness follow-up,
item 2)
--------------------------------------------------------------------------
``get_analysis_field()`` (start.py) decides whether a cached derived entry is
"fresh" (served immediately, no live recompute attempt) purely by comparing
its own ``generated_at`` field against a 60-minute window
(``_FIELD_CACHE_TTL``) -- it never looks at how old the *raw* Open-Meteo data
behind that entry actually is. Before this fix, ``main()`` stamped
``generated_at`` with this run's own wall-clock time for every one of the
182 entries it writes, regardless of how old the raw
jobs/fetch_field_grid_cache.py prefetch snapshot it computed from actually
was. ``open_meteo_prefetch.load_field_grid_prefetch()`` happily returns a
*stale* snapshot (``FIELD_GRID_FRESH_MAX_AGE_MINUTES`` < age <=
``FIELD_GRID_STALE_MAX_AGE_MINUTES``, i.e. up to 12h old, ``meta['stale'] ==
True``) as ordinary, non-None data -- so every ``_compute_*_field()`` call
would still succeed normally on day(s)-old input, and this job would
cheerfully stamp that result "fresh as of right now" and write it into the
exact Redis key space Render reads. If jobs/fetch_field_grid_cache.py's own
prefetch step then kept failing softly for hours (its documented, intentional
behavior for a transient network error/429/invalid body -- see that module's
docstring), this job would keep re-publishing the SAME stale underlying
forecast as "fresh" on every run, and Render's live-recompute fallback would
never get a chance to run either, since ``get_analysis_field()`` never saw a
cache entry old enough to distrust.

Fix: before computing anything, check the raw field_grid prefetch's own
freshness via ``load_field_grid_prefetch()``'s ``meta['stale']`` (one extra
Redis read of the same key compute_and_cache_all() would otherwise read
piecemeal up to 13 times over its run -- see jobs/fetch_field_grid_cache.py's
sibling bandwidth-reduction work for the broader fix to that duplication). If
the raw snapshot is stale, skip writing anything at all this run -- this is
the minimal fix that needs no start.py reader-side change: whatever derived
entry a *previous* run wrote from a genuinely fresh raw snapshot stays in
place with its own correct (older) ``generated_at``, so
``get_analysis_field()``'s existing freshness check correctly ages it out on
its own and falls through to a live-fallback attempt / stale-serving, exactly
as it would if this job didn't exist. A hard miss (no raw snapshot at all, or
one past its own 12h ceiling) needs no separate handling here: every
``_compute_*_field()`` call already raises through the
``_no_live_open_meteo_multi`` monkeypatch in that case, so nothing gets
written and the existing "if not written: return 1" check at the end of
``main()`` already reports it.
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

import open_meteo_prefetch as _omp  # noqa: E402
from open_meteo_prefetch import (  # noqa: E402
    ISLAND_CENTER_LAT,
    ISLAND_CENTER_LON,
    MARINE_FRESH_MAX_AGE_MINUTES,
    MARINE_STALE_MAX_AGE_MINUTES,
    field_grid_request,
    load_prefetch,
    marine_forecast_request,
)
from open_meteo_prefetch import load_field_grid_prefetch as _real_load_field_grid_prefetch  # noqa: E402


def _no_live_open_meteo_multi(lats, lons, hourly_vars):
    raise RuntimeError(
        "field_grid prefetch miss -- jobs/compute_field_grid.py never makes "
        "a live Open-Meteo call (see module docstring)"
    )


# 2026-12-05 bandwidth follow-up, item 3a (the single largest contributor to
# that incident -- see module docstring). field_grid_request() always builds
# the one, fixed, deterministic 49-point grid request, so the raw ~660KB
# JSON blob it fetches never changes within a single run of this job -- but
# every one of this job's ~182 _compute_*_field() calls was independently
# re-fetching it fresh from Upstash (start.py's _fetch_field_grid_data() does
# `from open_meteo_prefetch import load_field_grid_prefetch` *inside its own
# function body*, re-resolved on every single call, not once at module load).
# Measured: ~182 x ~660KB =~ 118MB of Redis egress per compute run before this
# fix. Memoized here for the lifetime of this one process/run only -- nothing
# needs to survive past it, so a plain in-memory dict is enough. This name
# intentionally shadows the plain import above (and is also installed onto
# open_meteo_prefetch.load_field_grid_prefetch itself below) so that BOTH this
# module's own freshness-gate check in main() (item 2) and start.py's
# per-field-type re-imports converge on the same single real fetch.
_field_grid_prefetch_cache: dict = {}


def load_field_grid_prefetch(req, **kwargs):
    cache_key = (req.redis_key, tuple(sorted(kwargs.items())))
    if cache_key not in _field_grid_prefetch_cache:
        _field_grid_prefetch_cache[cache_key] = _real_load_field_grid_prefetch(req, **kwargs)
    return _field_grid_prefetch_cache[cache_key]


_omp.load_field_grid_prefetch = load_field_grid_prefetch


# jobs/fetch_field_grid_cache.py prefetches this one island-center point
# (ISLAND_CENTER_LAT/LON -- same point start.py's _compute_score_field() uses
# for its one live Marine API call per run). Built once since it never varies.
_SST_REQ = marine_forecast_request(ISLAND_CENTER_LAT, ISLAND_CENTER_LON)


def _sst_from_prefetch(lat, lon, source=None):
    """
    Replaces this job's previous ``[None] * 7`` monkeypatch (2026-12-05 SST
    prefetch follow-up). Reads jobs/fetch_field_grid_cache.py's island-center
    SST prefetch from Redis via ``open_meteo_prefetch.load_prefetch()`` --
    the same freshness/staleness windows (``MARINE_FRESH_MAX_AGE_MINUTES`` /
    ``MARINE_STALE_MAX_AGE_MINUTES``) the live ``get_sea_surface_temperature()``
    Marine API call is paired with -- instead of making a live call.

    ``lat``/``lon`` are accepted only to match
    ``get_sea_surface_temperature()``'s signature exactly (this function
    replaces it via monkeypatch): ``_get_field_sst()`` in start.py always
    calls it with the single island-center point, so they're ignored here;
    the prefetch request built above is keyed to that same point.

    Degrades to ``[None] * 7`` -- the exact same shape
    ``get_sea_surface_temperature()`` itself already falls back to -- when no
    fresh/stale-but-usable prefetch entry exists yet (e.g. before the first
    successful SST prefetch run, or once the prefetch has lapsed past its
    stale-fallback TTL). ``assess_sst_fog_risk(None, ...)`` already handles
    that shape by design.
    """
    data, meta = load_prefetch(
        _SST_REQ,
        fresh_max_age_minutes=MARINE_FRESH_MAX_AGE_MINUTES,
        stale_max_age_minutes=MARINE_STALE_MAX_AGE_MINUTES,
    )
    if data is None:
        log_event(event="sst_prefetch_miss", reason=meta.get("reason"))
        return [None] * 7
    hourly_sst = data.get("hourly", {}).get("sea_surface_temperature", [])
    return start._reduce_hourly_sst_to_daily(hourly_sst)


start._fetch_open_meteo_multi = _no_live_open_meteo_multi
start.get_sea_surface_temperature = _sst_from_prefetch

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
    # 2026-12-05 freshness-bug fix (item 2 -- see module docstring): if the
    # raw field_grid prefetch behind every one of this run's 182 derived
    # entries is itself stale (usable per load_field_grid_prefetch()'s own
    # 12h ceiling, but past its 60min "fresh" window), computing and
    # writing anyway would stamp day(s)-old underlying data with *this
    # run's* wall-clock time, making get_analysis_field() treat it as fresh
    # forever. Skip the whole run instead -- the previous (fresh) write, if
    # any, stays in place with its own correct, older generated_at.
    _, source_meta = load_field_grid_prefetch(field_grid_request())
    if source_meta.get("stale"):
        log_event(
            event="source_prefetch_stale_skip_write",
            reason=source_meta.get("reason"),
            age_minutes=source_meta.get("age_minutes"),
        )
        return 0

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
