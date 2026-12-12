"""
Cutover checklist condition 4: coverage parity between the spots the
frontend can request a forecast for, and the spots jobs/compute_forecast.py
computes.

Background / investigation (2026-12-13, file:line confirmed):
  - The frontend's own spot source is all_spots_array.js (loaded via
    kelp_drying_map.html:29's `<script src="all_spots_array.js">`, and
    read by name throughout the map/chatbot UI -- see e.g.
    kelp_drying_map.html:4141's "Loaded N hoshiba spots from
    all_spots_array.js" log line). start.py's own `/api/spots`
    (start.py:2347-2364) independently reads the SAME file,
    `hoshiba_spots.csv` (start.py:73's `CSV_FILE = os.path.join(BASE_DIR,
    "hoshiba_spots.csv")`), with no name/prefix filtering.
  - jobs/compute_forecast.py's batch target set comes from its own
    load_spots() (jobs/compute_forecast.py:161 `SPOTS_CSV = ROOT /
    "hoshiba_spots.csv"`, :190-206), which reads the exact same file via
    an equivalent, unfiltered csv.DictReader pass --
    jobs/fetch_all_spots_forecast_cache.py:132's SPOTS_CSV does too.
  - `/api/forecast` itself (start.py:1409-1414) takes raw lat/lon/name
    query params with NO validation against this CSV at all -- it will
    compute a forecast for ANY coordinates. The practical
    "frontend-requestable set" is therefore whatever spot list the UI
    actually *offers* the user to pick from (all_spots_array.js), not the
    endpoint's own unbounded technical acceptance range.
  - Verified empirically (2026-12-13): hoshiba_spots.csv currently holds
    334 rows (331 H_, 2 A_, 1 R_, zero duplicates) and all_spots_array.js
    currently names exactly the same 334 spots -- zero names in either
    set but not the other. As checked into this git repository, there is
    currently NO coverage gap.
  - IMPORTANT CAVEAT (confirmed from code, NOT independently verified
    against Render's live runtime, which this sandbox's network policy
    does not permit reaching): start.py's add_spot() (start.py:3093-3158)
    writes new spots with `df.to_csv(CSV_FILE, ...)` (start.py:3135) to
    Render's OWN local filesystem -- render.yaml defines no `disk:` /
    persistent-disk block for this service, so per Render's own free-tier
    behavior (and this repo's own stated rationale for moving other data,
    e.g. forecast_history/nowcast, to Redis specifically BECAUSE "Render
    のエフェメラルファイルシステムはデプロイ毎にリセットされる" --
    CLAUDE.md's changelog, v2.6.16-19 entry) that write is not durable
    across a redeploy. git history shows only ONE commit has ever touched
    hoshiba_spots.csv (`git log --oneline --follow -- hoshiba_spots.csv`),
    and no workflow or script in this repo was found that commits
    add_spot()'s CSV changes back to git. So a spot added live via the
    UI, between commits to this file, exists on Render's live disk (and
    is visible there via /api/spots and the live-regenerated
    all_spots_array.js) but is NOT present in THIS git-tracked CSV that
    jobs/compute_forecast.py's GitHub Actions checkout reads -- and is
    lost outright on the next Render redeploy (autoDeploy: true on every
    main-branch merge, per render.yaml). This is a real, structural risk
    for the eventual cutover, but it is a TIMING/architecture gap, not an
    enumerable missing-row gap this PR can "fix" by adding CSV rows (there
    is nothing missing in the file AS COMMITTED right now) -- see this
    PR's own body for the follow-up this finding was spun off as.

This test file's job is narrower and durable: assert, directly against
the real functions (not a hand-copied list), that every spot name
all_spots_array.js offers is present in jobs.compute_forecast.load_spots()'s
own batch-target set -- so if a FUTURE change ever desyncs the two (e.g.
a new spot gets added to the CSV/JS pair but SPOTS_CSV's path or a future
filter in load_spots() stops picking it up), this test starts failing
immediately rather than that going unnoticed until cutover.

Run from project root:
    python -m pytest tests/test_coverage_parity.py -v
"""
from __future__ import annotations

import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import jobs.compute_forecast as cf  # noqa: E402

ALL_SPOTS_JS_PATH = ROOT / "all_spots_array.js"


def _frontend_requestable_spot_names() -> set[str]:
    """The frontend's own offered-spot set: every `name: "..."` entry in
    all_spots_array.js, parsed the same way the file is structured (a
    `const hoshibaSpots = [ {name: "...", ...}, ... ];` literal) --
    mirrors what kelp_drying_map.html actually loads and iterates over to
    populate the map / let a user pick a spot to request a forecast for."""
    text = ALL_SPOTS_JS_PATH.read_text(encoding="utf-8")
    names = re.findall(r'name:\s*"([^"]+)"', text)
    assert names, "all_spots_array.js parsed to zero spot names -- regex or file format changed"
    return set(names)


def _batch_target_spot_names() -> set[str]:
    """The batch job's own target set: jobs.compute_forecast.load_spots()'s
    real output (the exact function main() iterates over), not a
    hand-copied list -- so this test tracks the real code, not a
    snapshot of it."""
    spots = cf.load_spots()
    return {s["name"] for s in spots}


def test_frontend_requestable_spots_are_a_subset_of_batch_target_spots():
    frontend_set = _frontend_requestable_spot_names()
    batch_set = _batch_target_spot_names()

    missing_from_batch = frontend_set - batch_set
    assert not missing_from_batch, (
        f"{len(missing_from_batch)} spot(s) the frontend offers are NOT in the batch "
        f"job's target set (would be unreachable after cutover): {sorted(missing_from_batch)}"
    )


def test_current_spot_counts_match_and_are_fully_in_sync():
    """Stricter than the subset test above: documents today's actual
    state (zero gap in either direction, 334 spots) as a regression
    marker. If this ever starts failing while the subset test above still
    passes, it means the batch now computes spots the frontend doesn't
    offer -- harmless per the task's own wording, but worth noticing."""
    frontend_set = _frontend_requestable_spot_names()
    batch_set = _batch_target_spot_names()

    extra_in_batch = batch_set - frontend_set
    assert frontend_set == batch_set, (
        f"frontend/batch spot sets differ -- missing_from_batch="
        f"{sorted(frontend_set - batch_set)}, extra_in_batch_only={sorted(extra_in_batch)}"
    )
    assert len(frontend_set) == 334


def test_csv_file_and_js_array_agree_on_names_independent_of_load_spots():
    """A second, independent check of the same claim using raw csv.DictReader
    directly on hoshiba_spots.csv (bypassing load_spots() entirely), so a
    bug introduced inside load_spots() itself couldn't accidentally make
    the tests above pass vacuously."""
    import csv

    with open(ROOT / "hoshiba_spots.csv", "r", encoding="utf-8") as f:
        csv_names = {row["name"] for row in csv.DictReader(f)}

    js_names = _frontend_requestable_spot_names()
    assert csv_names == js_names


def test_special_spots_are_included_in_batch_target_set():
    """The 3 special points (2 AMeDAS + 1 summit reference, per CLAUDE.md's
    "特別地点システム") are not excluded by name prefix anywhere in
    load_spots() -- confirms the batch computes forecasts for them too,
    matching CLAUDE.md's own "予報データは通常通り取得可能" statement for
    special spots."""
    batch_set = _batch_target_spot_names()
    assert "A_1783_1383" in batch_set
    assert "A_2417_1867" in batch_set
    assert "R_1800_2392" in batch_set
