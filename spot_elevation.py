"""Single source of truth for per-spot elevation across the forecast
pipeline (Phase 1 Step 3b, 2026-12-11).

Background (see docs/shadow_compare_deviation_investigation_2026-12-07.md
and the Step 3b follow-up investigation it names): Run #12's shadow
comparison showed the batch path's foehn/humidity corrections using 0m for
all 3 sample spots (start.py's _approximate_elevation_no_network() /
open_meteo_prefetch.py's approximate_elevation_m() both return 0.0 for any
spot far from the island center), while the live path can end up using a
DIFFERENT elevation at fetch-time (the value baked into an enhanced-forecast
prefetch bundle's Open-Meteo request) versus calc-time (a fresh
get_elevation() call inside get_forecast()'s day loop) for the SAME spot in
the SAME request -- the root cause this module exists to remove.

This module does not call any network API. It is deliberately
Flask-independent (importable from both start.py and jobs/*.py) and used as
a single, explicit elevation lookup that every consumer calls with the SAME
inputs and gets the SAME answer -- no consumer should fall back to its own
local approximation silently.

Priority order (highest first):
  1. open_meteo_prefetch.CANARY_SPOT_ELEVATIONS_M -- manually-verified real
     elevations for the LINE enhanced-forecast canary allowlist (currently
     just H_2088_1443: 26.0m, confirmed via Open-Meteo's Elevation API
     2026-07-27 per that table's own comment).
  2. DOCUMENTED_SPOT_ELEVATIONS_M (below) -- elevations already recorded as
     fact in this project's own CLAUDE.md ("3つの特別地点" section), not
     derived or approximated here.
  3. rishiri_terrain.db's nearest terrain_points row (elevation column) --
     an existing, already-committed local DEM-derived dataset (27,352
     points, ~0.001 degree resolution, covers all 334 hoshiba_spots.csv
     points within ~0.0044 degrees worst case -- measured directly against
     hoshiba_spots.csv during this change). Used only when the nearest
     point is within TERRAIN_DB_MAX_MATCH_DEGREES; otherwise treated as no
     match.
  4. The caller's own network-free approximation function (passed in as
     `approximate_fn`) -- i.e. start.py's _approximate_elevation_no_network()
     or open_meteo_prefetch.py's approximate_elevation_m(), which are the
     same distance-from-island-center decay formula under different names.
     This is the last resort and is known to return 0.0 for any spot more
     than ~0.02 degrees from the island center (45.1821, 141.2421) -- see
     the investigation report cited above for why that is a known-bad
     stand-in for a real coastal/forest spot's elevation.

NOT in scope here: fetching real elevations for all 334 spots from
Open-Meteo's live Elevation API. That was attempted during this change and
hit the API's daily rate limit (confirmed via a real 429 response with
`X-RateLimit-Remaining: 0` from this session) partway through a single
batch attempt, so it is left as an explicit future option (see this
module's module-level TODO note and the PR body's "Step 3b 条件6件" table) --
layer 3 (terrain.db) is a reasonable, already-available, zero-network
stand-in in the meantime, not claimed to be exactly what the live Elevation
API would return.
"""
from __future__ import annotations

import sqlite3
from pathlib import Path

ROOT = Path(__file__).resolve().parent
TERRAIN_DB_PATH = ROOT / "rishiri_terrain.db"

# Elevations already documented as fact elsewhere in this repository
# (CLAUDE.md's "3つの特別地点" section, lines 615/620/625 as of 2026-12-11)
# -- not derived, not approximated, just carried into code so the forecast
# pipeline uses the same numbers the project's own documentation states.
# R_1800_2392's 1721.0m is this *registered spot's* documented elevation
# (hoshiba_spots.csv entry), distinct from start.py's SUMMIT_ELEVATION_M
# constant, which is the JMA-corrected TRUE summit elevation used by the
# foehn formula's SUMMIT_LAT/SUMMIT_LON reference point -- the two happen to
# share the same 1721.0 value but are conceptually different quantities
# (see CLAUDE.md's "山頂座標の修正" note for why the two coordinates differ).
DOCUMENTED_SPOT_ELEVATIONS_M: dict[str, float] = {
    "A_1783_1383": 14.0,    # アメダス沓形 (CLAUDE.md L615)
    "A_2417_1867": 39.0,    # アメダス本泊 (CLAUDE.md L620)
    "R_1800_2392": 1721.0,  # 利尻山頂・基準点 (CLAUDE.md L625)
}

# Beyond this distance (degrees, ~1.1km), rishiri_terrain.db's nearest point
# is not treated as a trustworthy stand-in for a spot's real elevation --
# falls through to the caller's approximate_fn instead. The measured
# worst-case distance across all 334 current hoshiba_spots.csv points is
# ~0.0044 degrees, well under this margin.
TERRAIN_DB_MAX_MATCH_DEGREES = 0.01

_terrain_points_cache: list[tuple[float, float, float]] | None = None


def _load_terrain_points() -> list[tuple[float, float, float]]:
    global _terrain_points_cache
    if _terrain_points_cache is not None:
        return _terrain_points_cache
    points: list[tuple[float, float, float]] = []
    try:
        conn = sqlite3.connect(str(TERRAIN_DB_PATH))
        try:
            cur = conn.execute("SELECT latitude, longitude, elevation FROM terrain_points")
            points = [(float(r[0]), float(r[1]), float(r[2])) for r in cur.fetchall()]
        finally:
            conn.close()
    except Exception:
        points = []
    _terrain_points_cache = points
    return points


def _terrain_db_lookup(lat: float, lon: float) -> float | None:
    points = _load_terrain_points()
    if not points:
        return None
    best_dist_sq = None
    best_elevation = None
    for p_lat, p_lon, p_elev in points:
        dist_sq = (p_lat - lat) ** 2 + (p_lon - lon) ** 2
        if best_dist_sq is None or dist_sq < best_dist_sq:
            best_dist_sq = dist_sq
            best_elevation = p_elev
    if best_dist_sq is None or best_dist_sq ** 0.5 > TERRAIN_DB_MAX_MATCH_DEGREES:
        return None
    return best_elevation


def lookup_spot_elevation_m(name: str, lat: float, lon: float, approximate_fn) -> tuple[float, str]:
    """Return (elevation_m, source) for one spot, trying each layer in the
    priority order documented in this module's docstring. `approximate_fn`
    is the caller's own network-free last-resort approximation
    (start.py._approximate_elevation_no_network or
    open_meteo_prefetch.approximate_elevation_m) -- passed in rather than
    imported here to avoid this module depending on either of those two
    (already near-duplicate) implementations directly.

    `source` is one of 'canary_table', 'documented', 'terrain_db',
    'approximate' -- callers that log/compare elevation provenance (e.g.
    jobs/compute_forecast.py's run_summary) should surface this, not just
    the numeric value, per the Step 3b task's "推測で断定しないこと" rule.
    """
    try:
        from open_meteo_prefetch import CANARY_SPOT_ELEVATIONS_M
    except ImportError:
        CANARY_SPOT_ELEVATIONS_M = {}
    if name in CANARY_SPOT_ELEVATIONS_M:
        return CANARY_SPOT_ELEVATIONS_M[name], "canary_table"
    if name in DOCUMENTED_SPOT_ELEVATIONS_M:
        return DOCUMENTED_SPOT_ELEVATIONS_M[name], "documented"
    terrain_elevation = _terrain_db_lookup(lat, lon)
    if terrain_elevation is not None:
        return terrain_elevation, "terrain_db"
    return approximate_fn(lat, lon), "approximate"
