# Coverage Parity Verification (Cutover Checklist Condition 4)

Date: 2026-12-13. Branch: `claude/coverage-parity-*`. Companion to PR #29
§④/PR #30's cutover checklist — condition 4: "every spot the frontend can
request a forecast for must be in the batch job's target set."

## Two sets identified (file:line confirmed)

**Frontend-requestable set** — the spots the UI actually offers the user
to pick from (`/api/forecast` itself takes raw `lat`/`lon`/`name` query
params with no validation against any list at all — `start.py:1409-1414` —
so the practical set is what the UI *offers*, not the endpoint's unbounded
technical acceptance range):

- `all_spots_array.js`, loaded by `kelp_drying_map.html:29`
  (`<script src="all_spots_array.js">`), is the map's own primary spot
  source (`kelp_drying_map.html:4141`'s "Loaded N hoshiba spots from
  all_spots_array.js" log line; `kelp_drying_map.html:1553,1903,2439`).
- `start.py`'s own `GET /api/spots` (`start.py:2347-2364`) independently
  reads `hoshiba_spots.csv` (`CSV_FILE = os.path.join(BASE_DIR,
  "hoshiba_spots.csv")`, `start.py:73`), with no name/prefix filter, and
  is also fetched directly by the frontend (`kelp_drying_map.html:3897`).

**Batch-target set** — `jobs/compute_forecast.py`'s own `load_spots()`
(`jobs/compute_forecast.py:161` `SPOTS_CSV = ROOT / "hoshiba_spots.csv"`,
`:190-206`), which reads the exact same file with an equivalent,
unfiltered `csv.DictReader` pass. `jobs/fetch_all_spots_forecast_cache.py`
(the upstream prefetch job `compute_forecast.py` depends on) reads the
identical file too (`:132`).

**Same source, same file**: `start.py`'s `BASE_DIR` (`os.path.dirname
(os.path.abspath(__file__))`, start.py:43) and `jobs/compute_forecast.py`'s
`ROOT` (`Path(__file__).resolve().parents[1]`, line 154) both resolve to
the repository root, so `CSV_FILE` and `SPOTS_CSV` are the same path:
`<repo root>/hoshiba_spots.csv`.

## Comparison result: no gap, as checked into this repository

Verified empirically (2026-12-13):

```
CSV row count: 334 (331 H_, 2 A_, 1 R_, 0 duplicate names)
all_spots_array.js name count: 334
Names in CSV but not JS: []
Names in JS but not CSV: []
```

`jobs.compute_forecast.load_spots()` is called directly (not re-implemented)
by `tests/test_coverage_parity.py`, and its output set is compared against
`all_spots_array.js`'s own parsed name set — both are **334/334, identical,
zero gap in either direction**. The 3 special spots (`A_1783_1383`,
`A_2417_1867`, `R_1800_2392`) are included in both sets, matching
CLAUDE.md's own "予報データは通常通り取得可能" statement for special spots
(no prefix-based filter exists anywhere in `load_spots()`).

**Nothing was added to the batch's scope in this PR** — there is no
enumerable missing spot name in the file as currently committed to git.

## Important caveat: a structural (timing) risk, not a static gap

This is confirmed from code, **not** independently verified against
Render's live runtime — this sandbox's network policy does not permit
reaching `rishiri-kelp-forecast-system.onrender.com`, so the following is
marked explicitly as what the *code* shows, not a live observation:

- `start.py`'s `add_spot()` (`start.py:3093-3158`) persists a newly added
  spot with `df.to_csv(CSV_FILE, ...)` (line 3135) — a plain local-disk
  write on whatever machine is running the Flask process.
- `render.yaml` defines no `disk:` / persistent-disk block for this
  service. Render's free-tier containers have an ephemeral filesystem
  that resets on every deploy — this is the exact, already-documented
  reason this repo moved other data (forecast history, nowcast snapshots)
  to Upstash Redis instead of local files (CLAUDE.md's v2.6.16-19
  changelog entry explicitly cites "Renderのエフェメラルファイルシステム
  はデプロイ毎にリセットされる" as the reason).
- `git log --oneline --follow -- hoshiba_spots.csv` shows only **one**
  commit has ever touched this file in the current history. No workflow
  or script in this repository was found that commits `add_spot()`'s CSV
  changes back to git (`.github/workflows/rishiri-sheets-sync.yml` only
  pushes data *to* Google Sheets, one-way, and does not touch the git
  working tree).
- `render.yaml`'s `autoDeploy: true` means every merge to `main` redeploys
  the service.

**Conclusion**: a spot added live via the UI's "add spot" flow, between
commits to `hoshiba_spots.csv`, exists on Render's live disk (visible
there via `/api/spots` and the live-regenerated `all_spots_array.js`,
per `sync_all_files_from_csv()` at `start.py:503-529`) but is **not**
present in the git-tracked CSV `jobs/compute_forecast.py`'s GitHub Actions
checkout reads, and is **lost outright** on the next `main`-branch-triggered
redeploy. This is a real, structural risk for the eventual cutover (once
read, a stale/incomplete batch snapshot would silently omit such a spot's
forecast), but it is a *timing/architecture* gap — nothing is missing from
the file as committed *right now*, so there is no row to add in this PR.
Fixing it (e.g., persisting spot additions to Redis, or syncing them back
into git) is a separate, materially larger change than "add missing rows,"
and is out of this PR's minimal-change scope — flagged as a follow-up (see
this PR's own description for the spun-off task).

## Regression test

`tests/test_coverage_parity.py` — 4 tests, calling the real
`jobs.compute_forecast.load_spots()` (not a hand-copied list) and parsing
`all_spots_array.js` directly:

- `test_frontend_requestable_spots_are_a_subset_of_batch_target_spots` —
  the actual required property (⊆), will fail the moment a future spot
  addition desyncs the two sets.
- `test_current_spot_counts_match_and_are_fully_in_sync` — documents
  today's stricter zero-gap state (==) as an explicit regression marker.
- `test_csv_file_and_js_array_agree_on_names_independent_of_load_spots` —
  a second, independent check using raw `csv.DictReader`, so a bug
  introduced inside `load_spots()` itself couldn't make the above pass
  vacuously.
- `test_special_spots_are_included_in_batch_target_set` — confirms the 3
  special spots are never excluded by prefix.
