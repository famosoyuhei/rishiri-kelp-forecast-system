#!/usr/bin/env python3
"""GitHub Actions job: Phase 1 Step 3 (shadow mode) -- batch-compute
start.py's get_forecast() equivalent for all 334 real spots (331 hoshiba +
3 special points, from hoshiba_spots.csv), 7 days each.

See docs/phase0_inventory_and_design.md's migration-step table for the
overall plan. Step 3 (2026-12-05) and Step 3b elevation/SST/cutover-scaffold
work (PR #29, 2026-12-11) kept this job's scope to "new job + shadow
comparison only" -- it wrote ONLY to the shadow namespace (SHADOW_KEY_PREFIX)
and never to start.py's production `_fc_redis_*` key space (prefix `fc2:`).

Cutover-prep (2026-12-12, this PR's task A): ADDS an opt-in, default-OFF
second write path -- gated by COMPUTE_WRITE_PRODUCTION_KEYS (see
_production_keys_enabled() below), completely separate from
FORECAST_CUTOVER_ENABLED (start.py's READ-side flag, added in PR #29) --
that writes the full (untrimmed) per-spot result to start.py's own
production key space (`fc2:forecast:{spot_name}`, via start._fc_redis_set(),
the SAME helper _compute_score_field()'s 49-point grid already uses) instead
of (in addition to, see below) the shadow namespace. With the flag unset
(its default, and the only state this PR actually ships -- no code here or
elsewhere sets it, and Render's environment is untouched by this PR), this
job's behavior is 100% identical to before this change: shadow-only writes,
nothing touches `fc2:*`. Turning BOTH this job's COMPUTE_WRITE_PRODUCTION_KEYS
AND start.py's FORECAST_CUTOVER_ENABLED on at the same time is what actually
changes what /api/forecast serves -- this PR does not do that (see the PR
body's explicit statement that merging it alone changes nothing user-facing).
The shadow-namespace write (comparison artifact, unaffected by any of this)
continues to run every time, independent of COMPUTE_WRITE_PRODUCTION_KEYS.

get_forecast() does now have a cache-read path for its computed result
(_forecast_cutover_enabled()/_read_forecast_cutover_cache(), start.py,
added in PR #29/Step 3b task ⑥) -- but it is only ever consulted when
FORECAST_CUTOVER_ENABLED is set, which nothing in this codebase does today.
With that flag unset (the only state in production today), get_forecast()
always computes live on every request, exactly as before PR #29.

Also CRITICAL: this job never calls start.py's _save_forecast_history() --
that writes to the protected forecast-history key space (feeds 精度データ)
and already runs on every live /api/forecast request; calling it again from
this batch job would write a second, differently-timed copy of forecast
history data, which the hard constraints for this workstream forbid. This
still holds with COMPUTE_WRITE_PRODUCTION_KEYS on: the new write path
(_write_production_keys() below) only ever calls start._fc_redis_set(), a
pure Redis-write helper with no side effects beyond the one HTTP call --
see tests/test_compute_forecast.py's
test_main_never_calls_save_forecast_history_even_with_production_keys_enabled.

Documented input-equivalence gaps vs. the live per-request path (see the
Step 3 PR's input-inventory table for the full list and reasoning):
  1. Elevation (UPDATED 2026-12-11, Phase 1 Step 3b -- see
     docs/shadow_compare_deviation_investigation_2026-12-07.md's "標高の
     違い" finding, the primary cause of Run #12's shadow-comparison
     deviations): now uses spot_elevation.lookup_spot_elevation_m(), the
     SAME single source of truth start.py's _load_enhanced_prefetch_bundle()
     and jobs/fetch_open_meteo_for_notifications.py's canary-bundle builder
     use -- manually-verified table, else a value already documented as
     fact in CLAUDE.md, else rishiri_terrain.db's nearest point (a
     network-free, already-committed local DEM dataset), else
     start._approximate_elevation_no_network() (the old distance-from-
     island-center decay formula, kept only as the final fallback -- known
     to return 0.0 for any spot far from the island center, which is the
     bug this change fixes for the 3 layers above it). Never a live
     Open-Meteo Elevation API call, for the same reason as before: Open-
     Meteo's multi-location endpoint has no comma-separated `elevation`
     param (confirmed against field_grid_request(), which omits it too), so
     even a "live" multi-location call could not pass real per-spot
     elevation values -- Open-Meteo would fall back to its own DEM lookup
     server-side for each point, which is NOT the value get_forecast()
     passes in the live (non-prefetch-bundle) path either. This remains an
     approximation relative to a true live get_elevation() call per spot,
     but it is now the SAME approximation (and, for the 3 layers above the
     final fallback, the same REAL value) every consumer of elevation uses,
     which is this change's actual goal -- not necessarily "exactly what
     Open-Meteo's live Elevation API returns today" (未確認 -- that API's
     daily quota was exhausted while investigating this; see spot_elevation.py's
     module docstring).
  2. Sea-surface temperature (CONFIRMED 2026-12-11, Phase 1 Step 3b task
     ③ -- read start.py's get_sea_surface_temperature()/
     _load_enhanced_prefetch_bundle()/_compute_score_field() before
     trusting this, since it is a real, two-sided split, not one unified
     "SST policy"): this job reuses the single island-center Marine API
     snapshot jobs/fetch_field_grid_cache.py already prefetches (Step 2b),
     instead of 334 separate per-spot Marine API calls -- the SAME
     simplification start.py's own _compute_score_field() (49-point grid)
     already uses (see open_meteo_prefetch.py's ISLAND_CENTER_LAT/LON
     comment: "SST's island-wide spatial variation is small enough that
     one point represents" the whole grid). This is a genuine divergence
     from get_forecast()'s OWN live-network and enhanced-prefetch-bundle
     paths, both of which fetch SST at the requesting spot's own lat/lon
     (a real per-spot Marine API value, not the island center) -- i.e.
     this job's elevation-style "single source of truth" unification does
     NOT apply to SST; it deliberately matches the field-grid's existing
     simplification instead. tests/test_sst_seasonal_threshold.py checks
     the shared assess_sst_fog_risk() threshold function itself (the one
     function every path calls), not this per-spot-vs-island-center split.
  3. Main forecast data's fetch time: this job's raw data comes from
     jobs/fetch_all_spots_forecast_cache.py's prefetch snapshot (fetched at
     some point in the past, within its freshness window), not a
     request-time Open-Meteo call -- the same timing-skew the shadow
     comparison (jobs/shadow_compare_forecast.py) must account for, exactly
     as Step 2's shadow_compare_field_grid.py already documents.

Freshness gate (item 3, same principle as Step 2b's compute_field_grid.py
fix): if the all_spots_forecast prefetch snapshot is older than
ALL_SPOTS_FORECAST_STALE_MAX_AGE_MINUTES, this run skips writing/comparing
entirely and logs the reason -- it never computes-and-writes a "fresh"-
looking result stamped from stale underlying data. This existing gate is
unchanged and still governs the shadow write.

Cutover-prep task A adds a SECOND, STRICTER freshness gate that applies only
to the new production-key write path: it also skips (skips writing
production keys only -- the shadow write above is unaffected) whenever
all_spots_meta['stale'] is True, i.e. whenever the input snapshot is in the
"stale but still within ALL_SPOTS_FORECAST_STALE_MAX_AGE_MINUTES, so still
usable for a shadow comparison" window (6h-12h old) that the existing gate
above tolerates. This mirrors jobs/compute_field_grid.py's own documented
fix (see that module's docstring) for exactly the same reason: a value
served straight to users should not be stamped "fresh" from input that is
already known to be stale, even if the gap between "the newest usable
recompute" and "nothing at all" is one this job's existing shadow-only
behavior has always tolerated.

All-or-nothing policy for production-key writes (task A): if ANY of the 334
spots' compute_spot_forecasts() call raises, this run skips writing
production keys for ALL 334 spots (not just the one that failed) -- see
_write_production_keys() below. This is enforced only at the COMPUTE level:
once writing begins, each of the (up to) 334 start._fc_redis_set() calls is
still its own independent HTTP request (Upstash's REST API offers no
multi-key atomic command this job could use instead without materially
growing its scope), so a transient network failure partway through a write
pass can still leave some spots freshly written and others holding an
older entry from a previous successful run. This residual gap is mitigated,
not eliminated, by every production entry's own `generated_at`/
`source_fetched_at` fields: a spot a failed write pass left behind keeps ITS
OWN correct, older timestamps rather than ever being mislabeled with this
run's newer one (the same principle jobs/compute_field_grid.py's own
docstring documents for its 182 derived-grid entries). See the PR body's
task-A section for the full reasoning and the numbers from this PR's own
test run.
"""
from __future__ import annotations

import csv
import hashlib
import json
import math
import os
from pathlib import Path
import sys
import time

import requests

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import start  # noqa: E402  (heavy import: Flask app, pandas, numpy -- same pattern as jobs/compute_field_grid.py)
import open_meteo_prefetch as _omp  # noqa: E402
import spot_elevation as _spot_elevation  # noqa: E402

SPOTS_CSV = ROOT / "hoshiba_spots.csv"

# Shadow-only namespace -- NEVER start.py's _FC_KEY_PREFIX ('fc2:'). A short
# TTL because this is a comparison artifact, not a cache meant to serve
# traffic; nothing reads this key except jobs/shadow_compare_forecast.py and
# a human inspecting Redis directly.
SHADOW_KEY_PREFIX = "shadow:forecast:v1:"
SHADOW_TTL_SECONDS = 2 * 3600  # 2h -- long enough to run shadow_compare after this job, short enough to self-clean

# Deterministic day-reliability table, copied verbatim from get_forecast()
# (start.py ~L1328) -- pure data, not a function, so there's nothing in
# start.py to import here; duplicating it is the plain-data equivalent of
# importing a constant.
_RELIABILITY_TABLE = {
    0: {'accuracy': 100, 'confidence': '最高', 'usage': '作業決定'},
    1: {'accuracy': 95, 'confidence': '高', 'usage': '作業計画'},
    2: {'accuracy': 85, 'confidence': '良', 'usage': '準備検討'},
    3: {'accuracy': 70, 'confidence': '中', 'usage': '参考情報'},
    4: {'accuracy': 70, 'confidence': '中', 'usage': '参考情報'},
    5: {'accuracy': 50, 'confidence': '低', 'usage': '傾向把握'},
    6: {'accuracy': 50, 'confidence': '低', 'usage': '傾向把握'},
}
_RELIABILITY_STARS = [5, 5, 3, 3, 2, 2, 1]


def log_event(**fields) -> None:
    print(json.dumps({"job": "compute_forecast", **fields}, ensure_ascii=False, sort_keys=True))


def load_spots(csv_path: Path = SPOTS_CSV) -> list[dict]:
    """Same row order/field set as jobs/fetch_all_spots_forecast_cache.py's
    load_spots() -- MUST stay identical, since the prefetch response array
    this job reads is ordered by that function's CSV row order."""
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


# ---------------------------------------------------------------------------
# Shadow-namespace Redis write (never start.py's _fc_redis_set / _FC_KEY_PREFIX)
# ---------------------------------------------------------------------------

def _redis_url() -> str:
    return os.environ.get("UPSTASH_REDIS_REST_URL", "").strip().rstrip("/")


def _redis_token() -> str:
    return os.environ.get("UPSTASH_REDIS_REST_TOKEN", "")


def shadow_key(spot_name: str) -> str:
    return f"{SHADOW_KEY_PREFIX}{spot_name}"


def shadow_redis_set(key: str, data, ttl: int = SHADOW_TTL_SECONDS, requests_module=requests) -> bool:
    """Writes ONLY under SHADOW_KEY_PREFIX -- see assert below, which exists
    so a future edit here cannot silently start writing to a production-
    shaped key without this function refusing outright."""
    assert key.startswith(SHADOW_KEY_PREFIX), f"refusing to write non-shadow key {key!r}"
    rest_url = _redis_url()
    token = _redis_token()
    if not rest_url or not token:
        return False
    try:
        payload = json.dumps(data, ensure_ascii=False)
        resp = requests_module.post(
            rest_url,
            headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
            json=["SET", key, payload, "EX", str(ttl)],
            timeout=5,
        )
        if resp.status_code != 200:
            return False
        return resp.json().get("result") == "OK"
    except Exception:
        return False


# Shadow-write payload shape (item 4, bandwidth): measured on 2026-12-05
# with a 334-spot smoke test using synthetic-but-structurally-real input
# (see the Step 3 PR body's bandwidth table for the full numbers). The full
# per-spot result (including `hourly_details`, 13 hours x 7 days of
# per-hour breakdown) averaged ~112.6KB/spot -> ~35.9MB for all 334 spots in
# ONE run. At the proposed "a few times a day" frequency (illustrated at
# 2/4/6 runs/day) that alone is ~2.2-6.5GB/month, which, stacked on top of
# the ~7.8MB raw-snapshot read this job ALSO does every run (see main()),
# risks repeating the Step 2 Upstash-overage incident this workstream's
# predecessor (Step 2b) was created to fix. `hourly_details` is NOT needed
# for item 5's shadow comparison (drying score + daily_summary breakdown
# fields only, per the task's own wording), so this job writes the TRIMMED
# shape (daily_summary + top-level fields, hourly_details dropped) to the
# shadow namespace -- ~14.5KB/spot -> ~4.6MB/run, an 87% cut. This is a
# decision about THIS job's own shadow-only comparison artifact, not a
# change to get_forecast()'s real output shape (unaffected) or a silent
# spec change to Step 3b's eventual production payload, which still needs
# its own explicit decision (see the PR's open-points section).
def _trim_for_shadow(result: dict) -> dict:
    trimmed = dict(result)
    trimmed["forecasts"] = [
        {k: v for k, v in day.items() if k != "hourly_details"}
        for day in result["forecasts"]
    ]
    return trimmed


# ---------------------------------------------------------------------------
# Production-key Redis write (cutover-prep task A, 2026-12-12) -- writes to
# start.py's OWN production key space (_FC_KEY_PREFIX = 'fc2:'), the exact
# key space start._read_forecast_cutover_cache() reads from and
# _compute_score_field()'s 49-point grid already writes to via
# start._fc_redis_set(). NEVER called unless _production_keys_enabled()
# (COMPUTE_WRITE_PRODUCTION_KEYS) is on -- a SEPARATE flag from start.py's
# own FORECAST_CUTOVER_ENABLED (that one gates the READ side; this one gates
# the WRITE side; both default off and neither is set anywhere by this PR).
# ---------------------------------------------------------------------------

def _production_keys_enabled() -> bool:
    """
    Cutover-prep task A: opt-in gate for THIS job writing to start.py's
    production key space (`fc2:forecast:{spot_name}`) in addition to the
    shadow namespace it has always written to. Off by default
    (COMPUTE_WRITE_PRODUCTION_KEYS unset/anything other than 1/true/yes/on)
    -- same truthy-value parsing as start._forecast_cutover_enabled(), for
    consistency, but intentionally a DIFFERENT env var name: this job's own
    write-side opt-in is independent of start.py's read-side
    FORECAST_CUTOVER_ENABLED, and either one can be flipped without the
    other having any effect (see this module's docstring's task-A section).
    Not set anywhere by this PR -- no Render environment change, no code
    elsewhere sets it.
    """
    return os.environ.get("COMPUTE_WRITE_PRODUCTION_KEYS", "").strip().lower() in ("1", "true", "yes", "on")


def production_key_suffix(spot_name: str) -> str:
    """The key SUFFIX passed to start._fc_redis_set()/_fc_redis_get() --
    those functions prepend start._FC_KEY_PREFIX ('fc2:') themselves, so
    this must stay exactly `forecast:{spot_name}` to match the literal
    string start._read_forecast_cutover_cache() builds
    (`_fc_redis_get(f'forecast:{spot_name}')`)."""
    return f"forecast:{spot_name}"


# Production entries use start.py's OWN _FIELD_CACHE_STALE_TTL (12h) --
# the SAME TTL jobs/compute_field_grid.py already writes its own derived
# grid entries with via the same start._fc_redis_set() helper (see that
# module's docstring's "Fix" paragraph) -- long enough to survive a delayed
# next run without expiring mid-gap, short enough that a permanently-stopped
# job eventually ages its last entries out rather than serving them forever.
def _write_production_keys(payloads: dict[str, dict]) -> tuple[int, int]:
    """
    Writes every (spot_name -> full untrimmed result dict, with
    generated_at/source_fetched_at already added by the caller) pair in
    `payloads` to start.py's production key space. Returns
    (written_count, failed_count).

    NOT atomic across keys (see module docstring's all-or-nothing-policy
    paragraph for why) -- callers are expected to have already decided,
    at the COMPUTE level, whether this run is allowed to write production
    keys at all (all 334 spots computed successfully, input not stale);
    this function itself does not re-check either condition, and does not
    decide IF to write, only HOW -- one start._fc_redis_set() call per spot,
    continuing past any individual failure so a single bad write does not
    abort the rest of an otherwise-healthy run.
    """
    written = 0
    failed = 0
    for spot_name, payload in payloads.items():
        key_suffix = production_key_suffix(spot_name)
        if start._fc_redis_set(key_suffix, payload, ttl=start._FIELD_CACHE_STALE_TTL):
            written += 1
        else:
            failed += 1
    return written, failed


# ---------------------------------------------------------------------------
# Per-spot, per-day forecast computation -- mirrors get_forecast()'s loop
# body (start.py L1344-1676) exactly, calling the same pure functions in the
# same order. Does NOT call _save_forecast_history() (protected data; see
# module docstring) and does NOT read/write start.py's _fc_redis_* keys.
# ---------------------------------------------------------------------------

def compute_spot_forecasts(spot: dict, point_data: dict, summit_hourly: dict | None,
                           sst_list: list) -> dict:
    lat, lon = spot["lat"], spot["lon"]
    # 2026-12-11 (Phase 1 Step 3b): elevation の単一の真実の源。
    # spot_elevation.lookup_spot_elevation_m() が、手動検証済みテーブル →
    # CLAUDE.md記載値 → rishiri_terrain.db の最近傍点 → 最終手段として
    # start._approximate_elevation_no_network()（旧来の0m寄りの近似）の順で
    # 値を返す。elevation_source はログ用（このジョブが実際どの層の値を
    # 使ったかを run_summary で確認できるようにする）。
    elevation, elevation_source = _spot_elevation.lookup_spot_elevation_m(
        spot.get("name", ""), lat, lon, start._approximate_elevation_no_network)
    spot_theta = start.calculate_spot_theta(lat, lon)
    mountain_az = start.mountain_azimuth(lat, lon)
    is_forest = start.is_forest_area(lat, lon)
    is_coastal = start.is_coastal_area(lat, lon)

    daily = point_data.get("daily", {})
    hourly = point_data.get("hourly", {})

    forecasts = []
    for i in range(min(7, len(daily.get("time", [])))):
        date_str = daily["time"][i]

        temp_max = daily["temperature_2m_max"][i]
        temp_min = daily["temperature_2m_min"][i]
        humidity = daily["relative_humidity_2m_mean"][i]
        wind_speed = daily["wind_speed_10m_max"][i] / 3.6
        pop_max = (daily["precipitation_probability_max"][i]
                   if "precipitation_probability_max" in daily and daily["precipitation_probability_max"][i] is not None
                   else None)

        start_hour = i * 24 + 4
        end_hour = start_hour + 13
        _ph = hourly.get("precipitation", [])
        precipitation = round(sum(p for p in _ph[start_hour:end_hour] if p is not None), 2)

        daily_wind_directions = []
        for h in range(start_hour, min(end_hour, len(hourly.get("wind_direction_10m", [])))):
            if h < len(hourly["wind_direction_10m"]) and hourly["wind_direction_10m"][h] is not None:
                daily_wind_directions.append(hourly["wind_direction_10m"][h])

        representative_wind_dir = None
        if daily_wind_directions:
            sin_sum = sum(math.sin(math.radians(d)) for d in daily_wind_directions)
            cos_sum = sum(math.cos(math.radians(d)) for d in daily_wind_directions)
            if cos_sum != 0 or sin_sum != 0:
                mean_rad = math.atan2(sin_sum, cos_sum)
                representative_wind_dir = (math.degrees(mean_rad) + 360) % 360

        hourly_data = []
        for h in range(start_hour, min(end_hour, len(hourly.get("temperature_2m", [])))):
            if h < len(hourly["temperature_2m"]):
                wind_dir = hourly["wind_direction_10m"][h] if hourly["wind_direction_10m"][h] is not None else None
                if wind_dir is not None:
                    wind_toward = (wind_dir + 180) % 360
                    angle_diff = abs(wind_toward - mountain_az)
                    if angle_diff > 180:
                        angle_diff = 360 - angle_diff
                    wind_mountain_angle_diff = angle_diff
                else:
                    wind_mountain_angle_diff = None

                hour_data = {
                    "time": f"{h % 24:02d}:00",
                    "temperature": hourly["temperature_2m"][h] if hourly["temperature_2m"][h] is not None else None,
                    "humidity": hourly["relative_humidity_2m"][h] if hourly["relative_humidity_2m"][h] is not None else None,
                    "wind_speed": hourly["wind_speed_10m"][h] / 3.6 if hourly["wind_speed_10m"][h] is not None else None,
                    "wind_direction": wind_dir,
                    "wind_angle_diff": wind_mountain_angle_diff,
                    "wind_mountain_angle_diff": wind_mountain_angle_diff,
                    "cloud_cover": hourly["cloud_cover"][h] if hourly["cloud_cover"][h] is not None else None,
                    "solar_radiation": (hourly.get("shortwave_radiation", [None])[h]
                                         if h < len(hourly.get("shortwave_radiation", [])) and hourly.get("shortwave_radiation", [None])[h] is not None
                                         else hourly["direct_radiation"][h] if hourly["direct_radiation"][h] is not None else None),
                    "pressure": hourly["pressure_msl"][h] if hourly["pressure_msl"][h] is not None else None,
                    "precipitation": hourly["precipitation"][h] if hourly["precipitation"][h] is not None else 0.0,
                    "temp_700hpa": hourly["temperature_700hPa"][h] if h < len(hourly.get("temperature_700hPa", [])) and hourly["temperature_700hPa"][h] is not None else None,
                    "humidity_700hpa": hourly["relative_humidity_700hPa"][h] if h < len(hourly.get("relative_humidity_700hPa", [])) and hourly["relative_humidity_700hPa"][h] is not None else None,
                    "wind_speed_700hpa": hourly["wind_speed_700hPa"][h] / 3.6 if h < len(hourly.get("wind_speed_700hPa", [])) and hourly["wind_speed_700hPa"][h] is not None else None,
                    "wind_direction_700hpa": hourly["wind_direction_700hPa"][h] if h < len(hourly.get("wind_direction_700hPa", [])) and hourly["wind_direction_700hPa"][h] is not None else None,
                    "temp_850hpa": hourly["temperature_850hPa"][h] if h < len(hourly.get("temperature_850hPa", [])) and hourly["temperature_850hPa"][h] is not None else None,
                    "humidity_850hpa": hourly["relative_humidity_850hPa"][h] if h < len(hourly.get("relative_humidity_850hPa", [])) and hourly["relative_humidity_850hPa"][h] is not None else None,
                    "wind_speed_850hpa": hourly["wind_speed_850hPa"][h] / 3.6 if h < len(hourly.get("wind_speed_850hPa", [])) and hourly["wind_speed_850hPa"][h] is not None else None,
                    "wind_direction_850hpa": hourly["wind_direction_850hPa"][h] if h < len(hourly.get("wind_direction_850hPa", [])) and hourly["wind_direction_850hPa"][h] is not None else None,
                    "dewpoint": hourly["dewpoint_2m"][h] if h < len(hourly.get("dewpoint_2m", [])) and hourly["dewpoint_2m"][h] is not None else None,
                    "surface_pressure": hourly["surface_pressure"][h] if h < len(hourly.get("surface_pressure", [])) and hourly["surface_pressure"][h] is not None else None,
                    "cape": hourly["cape"][h] if h < len(hourly.get("cape", [])) and hourly["cape"][h] is not None else None,
                    "precipitation_probability": hourly["precipitation_probability"][h] if h < len(hourly.get("precipitation_probability", [])) and hourly["precipitation_probability"][h] is not None else None,
                }
                temp_val = hour_data.get("temperature")
                dew_val = hour_data.get("dewpoint")
                if temp_val is not None and dew_val is not None:
                    depression = temp_val - dew_val
                    if depression < 2:
                        hour_data["fog_risk"] = "high"
                    elif depression < 5:
                        hour_data["fog_risk"] = "medium"
                    else:
                        hour_data["fog_risk"] = "low"
                else:
                    hour_data["fog_risk"] = "unknown"
                hourly_data.append(hour_data)

        for hour_data in hourly_data:
            angle_diff = hour_data.get("wind_mountain_angle_diff")
            is_onshore = (angle_diff is not None and angle_diff < 90)
            if hour_data.get("humidity") is not None:
                if is_forest:
                    hour_data["humidity"] = min(100, hour_data["humidity"] + 10.0)
                if is_coastal and is_onshore:
                    hour_data["humidity"] = min(100, hour_data["humidity"] + 5.0)
                if elevation > 10:
                    hour_data["humidity"] = max(0, hour_data["humidity"] - (elevation / 100) * 1.0)
            if hour_data.get("wind_speed") is not None:
                if is_forest:
                    hour_data["wind_speed"] = max(0, hour_data["wind_speed"] - 2.5)
                if is_coastal and is_onshore:
                    hour_data["wind_speed"] += 1.0

        for j, hour_data in enumerate(hourly_data):
            omega = start.estimate_vertical_p_velocity_700hpa(hourly_data, j, hourly, start_hour + j)
            hour_data["vertical_p_velocity"] = omega
            ssi = start.estimate_ssi_simplified(hour_data, hourly_data, j)
            hour_data["ssi"] = ssi
            theta_e = start.calculate_equivalent_potential_temperature_850hpa(
                hour_data["temp_850hpa"], hour_data["humidity_850hpa"], 850.0,
            )
            hour_data["equivalent_potential_temperature"] = theta_e
            vorticity = start.calculate_500hpa_vorticity(hourly_data, j)
            hour_data["vorticity_500hpa"] = vorticity
            pwv = start.calculate_pwv_from_dewpoint(
                hour_data.get("temperature"), hour_data.get("dewpoint"), hour_data.get("surface_pressure"),
            )
            hour_data["precipitable_water"] = pwv
            pblh = start.estimate_pblh_from_conditions(
                hour_data.get("temperature"), hour_data.get("wind_speed"),
                hour_data.get("solar_radiation", 0), hour_data.get("cloud_cover", 0),
                int(hour_data["time"].split(":")[0]),
            )
            hour_data["boundary_layer_height"] = pblh
            pwv_pblh_analysis = start.calculate_pwv_pblh_combined_score(pwv, pblh)
            hour_data["pwv_pblh_analysis"] = pwv_pblh_analysis

        solar_values = [h.get("solar_radiation") for h in hourly_data if h.get("solar_radiation") is not None]
        avg_solar = sum(solar_values) / len(solar_values) if solar_values else None

        _hour_0600 = next((h for h in hourly_data if h.get("time") == "06:00"), None)
        _summit_temp_0600 = None
        if summit_hourly is not None:
            _summit_time_str = f"{date_str}T06:00"
            try:
                _s_idx = summit_hourly["time"].index(_summit_time_str)
                _summit_temp_0600 = summit_hourly["temperature_2m"][_s_idx]
            except (ValueError, IndexError, KeyError):
                _summit_temp_0600 = None

        foehn_hours = start._compute_foehn_intensity_hours(
            angle_diff_0600=_hour_0600.get("wind_mountain_angle_diff") if _hour_0600 else None,
            wind_speed_ms_0600=_hour_0600.get("wind_speed") if _hour_0600 else None,
            spot_temp_0600=_hour_0600.get("temperature") if _hour_0600 else None,
            spot_elevation=elevation,
            summit_temp_0600=_summit_temp_0600,
            total_hours=len(hourly_data),
        )

        avg_solar_for_score = start._apply_leeward_solar_boost(avg_solar, foehn_hours, len(hourly_data))

        # elevation を明示的に渡す（2026-12-11, Phase 1 Step 3b）。渡さないと
        # start.calculate_enhanced_drying_score() 内で get_elevation() が
        # 隠れて live 呼び出しされ、このジョブ全体が前提としている「標高は
        # spot_elevation の単一の真実の源から」という方針が崩れる。
        score = start.calculate_enhanced_drying_score(
            temp_max, humidity, wind_speed, precipitation, lat, lon,
            avg_solar_radiation=avg_solar_for_score, pop_max=pop_max,
            elevation=elevation,
        )

        stage_analysis = start.calculate_stage_based_drying_assessment(hourly_data, i)
        remoistening_risk = start.calculate_remoistening_risk(hourly_data)

        cape_values = [h.get("cape") for h in hourly_data if h.get("cape") is not None]
        max_cape = max(cape_values) if cape_values else None
        cape_risk = start.assess_cape_risk(max_cape)

        foehn_bonus = min(15, foehn_hours * 3)
        fog_summary, _fog_note_fc = start._compute_fog_from_hourly_flags(hourly_data)

        sst_today = sst_list[i] if i < len(sst_list) else None
        sst_fog_risk = start.assess_sst_fog_risk(sst_today, temp_max)

        score, local_risk_adjustments = start._apply_local_risk_adjustments(
            score, cape_risk=cape_risk, fog_summary=fog_summary, fog_note=_fog_note_fc,
            foehn_hours=foehn_hours, sst_fog_risk=sst_fog_risk,
        )

        try:
            target_dt = start.datetime.strptime(date_str, "%Y-%m-%d")
            solunar_score, moon_phase_name, moon_age = start.calculate_solunar_score(target_dt)
        except Exception:
            solunar_score, moon_phase_name, moon_age = 0, "不明", 0.0

        reliability_stars = _RELIABILITY_STARS[i] if i < 7 else 1

        if score >= 80:
            suitability = "excellent"
            drying_time = stage_analysis["predicted_completion_time"]
        elif score >= 60:
            suitability = "good"
            drying_time = stage_analysis["predicted_completion_time"]
        elif score >= 40:
            suitability = "fair"
            drying_time = stage_analysis["predicted_completion_time"]
        else:
            suitability = "poor"
            drying_time = "乾燥困難、延期推奨"

        _max_wind = stage_analysis.get("conditions_summary", {}).get("max_wind") or wind_speed or 0
        wind_warning = start._make_wind_warning(_max_wind)

        forecast_day = {
            "date": date_str,
            "day_number": i,
            "reliability": _RELIABILITY_TABLE.get(i, _RELIABILITY_TABLE[6]),
            "reliability_stars": reliability_stars,
            "daily_summary": {
                "temperature_max": temp_max,
                "temperature_min": temp_min,
                "humidity": humidity,
                "wind_speed": wind_speed,
                "wind_direction": representative_wind_dir,
                "precipitation": precipitation,
                "precipitation_probability": pop_max,
                "avg_solar_radiation": round(avg_solar, 1) if avg_solar is not None else None,
                "drying_score": score,
                "suitability": suitability,
                "estimated_drying_time": drying_time,
                "stage_analysis": stage_analysis,
                "remoistening_risk": remoistening_risk,
                "cape_risk": cape_risk,
                "wind_warning": wind_warning,
                "fog_risk_summary": fog_summary,
                "foehn_bonus": foehn_bonus,
                "sea_surface_temperature": sst_today,
                "sst_fog_risk": sst_fog_risk,
                "local_risk_adjustments": local_risk_adjustments,
                "solunar": {
                    "score": solunar_score,
                    "moon_phase": moon_phase_name,
                    "moon_age_days": moon_age,
                },
            },
            "hourly_details": hourly_data,
        }
        forecasts.append(forecast_day)

    return {
        "location": "Rishiri Island",
        "coordinates": {"lat": lat, "lon": lon},
        "elevation": elevation,
        "elevation_source": elevation_source,
        "spot_theta": round(spot_theta, 1),
        "mountain_azimuth": round(mountain_az, 1),
        "forecasts": forecasts,
        "timestamp": start.datetime.now(tz=start.JST).isoformat(),
        "status": "success",
    }


def main(argv=None) -> int:
    t_start = time.perf_counter()
    spots = load_spots()

    all_spots_req = _omp.all_spots_forecast_request(spots)
    point_data_list, all_spots_meta = _omp.load_all_spots_forecast_prefetch(
        all_spots_req, expected_points=len(spots),
    )
    if point_data_list is None:
        log_event(event="skip_run", reason=f"all_spots_forecast_{all_spots_meta.get('reason', 'miss')}",
                   age_minutes=all_spots_meta.get("age_minutes"))
        return 0  # not a failure -- the prefetch job just hasn't populated/refreshed this yet

    summit_req = _omp.summit_forecast_request(_omp.SUMMIT_LAT, _omp.SUMMIT_LON)
    summit_data, summit_meta = _omp.load_prefetch(summit_req)
    summit_hourly = summit_data.get("hourly", {}) if summit_data is not None else None

    # SST: reuse Step 2b's existing island-center Marine prefetch (read-only
    # here -- this job never writes it). Missing/stale degrades to [None]*7,
    # the same fallback get_forecast()'s own except-block already uses.
    marine_req = _omp.marine_forecast_request(_omp.ISLAND_CENTER_LAT, _omp.ISLAND_CENTER_LON)
    marine_data, marine_meta = _omp.load_prefetch(
        marine_req, fresh_max_age_minutes=_omp.MARINE_FRESH_MAX_AGE_MINUTES,
        stale_max_age_minutes=_omp.MARINE_STALE_MAX_AGE_MINUTES,
    )
    hourly_sst = (marine_data.get("hourly", {}).get("sea_surface_temperature") or []) if marine_data is not None else []
    sst_list = start._reduce_hourly_sst_to_daily(hourly_sst) if hourly_sst else [None] * 7

    # Cutover-prep task A: decide up front whether this run may even ATTEMPT
    # a production-key write. Checked before the compute loop so we can
    # skip building production payloads entirely when already blocked by
    # input staleness (no point copying 334 dicts that will never be
    # written) -- see module docstring's "SECOND, STRICTER freshness gate"
    # paragraph. A partial-compute-failure block can only be decided AFTER
    # the loop, since compute_fail_count isn't known until then.
    production_keys_enabled = _production_keys_enabled()
    production_blocked_reason = None
    if production_keys_enabled and all_spots_meta.get("stale"):
        production_blocked_reason = "input_stale"

    # One wall-clock stamp for every production entry this run writes --
    # same pattern as jobs/compute_field_grid.py's own `generated_at`,
    # computed once before its loop, not re-fetched per entry.
    run_generated_at = start.datetime.now(tz=start.JST).isoformat()
    production_payloads: dict[str, dict] = {}

    write_count = 0
    fail_count = 0
    compute_fail_count = 0  # task B: subset of fail_count that is a COMPUTE
                             # failure (vs. a shadow-write failure) -- needed
                             # to drive the production all-or-nothing gate
                             # below, and useful on its own for the success-
                             # rate accounting the cutover checklist's
                             # condition 2 needs.
    total_written_bytes = 0
    total_full_bytes = 0  # not written anywhere -- logged only, so the PR's
                           # bandwidth table can be checked against a real
                           # run, not just the smoke-test numbers.
    elevation_source_counts: dict[str, int] = {}
    for spot, point_data in zip(spots, point_data_list):
        try:
            result = compute_spot_forecasts(spot, point_data, summit_hourly, sst_list)
        except Exception as e:
            fail_count += 1
            compute_fail_count += 1
            log_event(event="compute_error", spot=spot["name"], error=type(e).__name__)
            continue
        _src = result.get("elevation_source", "unknown")
        elevation_source_counts[_src] = elevation_source_counts.get(_src, 0) + 1
        total_full_bytes += len(json.dumps(result, ensure_ascii=False).encode("utf-8"))
        shadow_payload = _trim_for_shadow(result)
        key = shadow_key(spot["name"])
        if shadow_redis_set(key, shadow_payload):
            write_count += 1
            total_written_bytes += len(json.dumps(shadow_payload, ensure_ascii=False).encode("utf-8"))
        else:
            fail_count += 1

        if production_keys_enabled and production_blocked_reason is None:
            # Full (untrimmed) result -- this IS the payload
            # start._read_forecast_cutover_cache() will hand straight back
            # as get_forecast()'s own response if this is ever read with
            # FORECAST_CUTOVER_ENABLED on, so it must keep hourly_details
            # (unlike the shadow payload above). dict(result) copies rather
            # than mutates `result` in place, since `shadow_payload` above
            # is a shallow copy of the SAME dict and must not see these
            # extra keys.
            production_payload = dict(result)
            production_payload["generated_at"] = run_generated_at
            production_payload["source_fetched_at"] = all_spots_meta.get("fetched_at")
            production_payloads[spot["name"]] = production_payload

    # Cutover-prep task A: the compute-level all-or-nothing decision -- if
    # even one of the 334 spots failed to compute, this run writes NO
    # production keys at all this time (the shadow write above already ran
    # per-spot, best-effort, independent of this and unaffected by it). See
    # module docstring's all-or-nothing-policy paragraph.
    if production_keys_enabled and production_blocked_reason is None and compute_fail_count > 0:
        production_blocked_reason = "partial_compute_failure"

    production_write_count = 0
    production_write_fail_count = 0
    if production_keys_enabled and production_blocked_reason is None:
        production_write_count, production_write_fail_count = _write_production_keys(production_payloads)

    log_event(
        event="run_summary",
        spots_total=len(spots),
        spots_written=write_count,
        spots_failed=fail_count,
        compute_fail_count=compute_fail_count,
        total_written_bytes=total_written_bytes,
        total_full_bytes_not_written=total_full_bytes,
        all_spots_forecast_age_minutes=all_spots_meta.get("age_minutes"),
        all_spots_forecast_fetched_at=all_spots_meta.get("fetched_at"),
        all_spots_forecast_stale=all_spots_meta.get("stale"),
        summit_reason=summit_meta.get("reason"),
        marine_reason=marine_meta.get("reason"),
        elevation_source_counts=elevation_source_counts,
        production_keys_enabled=production_keys_enabled,
        production_blocked_reason=production_blocked_reason,
        production_spots_written=production_write_count,
        production_spots_failed=production_write_fail_count,
        elapsed_seconds=round(time.perf_counter() - t_start, 2),
    )

    # 2026-12-14 fix: the exit code previously ignored production_write_fail_count
    # entirely -- a run where EVERY production-key write failed (Upstash SET
    # failures for all 334 spots, say) still returned 0 (success) as long as the
    # shadow-write loop itself had fail_count == 0, because this return statement
    # never looked at production_write_count/production_write_fail_count at all.
    # That matters once production_keys_enabled is ever turned on for real: CI's
    # own job-failure signal (and anything that gates on it, e.g. a future
    # auto-rollback) would stay silently green while the production cache went
    # completely unwritten. Mirrors the existing shadow-write convention just
    # above (any per-spot write failure increments fail_count and flips this to
    # 1) by treating any production-write failure the same way, but only when
    # production writes were actually attempted (production_blocked_reason is
    # None) -- a deliberate block (input_stale/partial_compute_failure) is
    # already surfaced via production_blocked_reason in run_summary above and
    # already checked by jobs/monitor_compute_forecast.py, so it is not
    # additionally folded into this job's own exit code here.
    production_write_failed = (
        production_keys_enabled and production_blocked_reason is None and production_write_fail_count > 0
    )
    return 0 if fail_count == 0 and not production_write_failed else 1


if __name__ == "__main__":
    sys.exit(main())
