#!/usr/bin/env python3
"""Export a live D1 `spots` table dump back into hoshiba_spots.csv.

Cloudflare Slice 2 (docs/cloudflare_slice2_d1_spots_setup.md §4, "CSV/batch
sync design"). This is the manual procedure that keeps
jobs/compute_forecast.py's load_spots() (which reads hoshiba_spots.csv, not
D1) aware of any spot added or deleted through the D1-mode /add and /delete
(functions/add.js, functions/delete.js) once SPOTS_D1_ENABLED=true.

This script makes NO network call of its own, exactly like
scripts/compare_d1_to_csv.py -- it only reads a JSON file produced by a real
`wrangler d1 execute` call (Yuhei's own Cloudflare login; not run by this
task) and rewrites hoshiba_spots.csv to match it.

Manual procedure (run whenever D1's spots table has changed and the CSV
needs to catch up -- there is no automatic trigger for this in this slice):

1. Dump the live D1 table:

    wrangler d1 execute <DATABASE_NAME> --remote \
      --command "SELECT name, lat, lon, town, district, buraku FROM spots ORDER BY name" \
      --json > /tmp/d1_spots_dump.json

2. Rewrite hoshiba_spots.csv from it:

    python3 scripts/export_d1_to_csv.py /tmp/d1_spots_dump.json

3. Review the diff (`git diff hoshiba_spots.csv`), then commit and push to
   main (or open a PR) as you would any other hoshiba_spots.csv edit.
   Render's existing auto-deploy on `main` picks up the new file; the next
   scheduled jobs/compute_forecast.py run then includes the new/removed
   spots. GET /api/integration/spots/sheets (start.py:2373) and the KML
   file (hoshiba_spots_named.kml) are NOT updated by this script -- see
   docs/cloudflare_slice2_d1_spots_setup.md §4 for why those are left out
   of this slice.

This script refuses to write a CSV with duplicate names or a materially
different row count drop (more than half the rows disappearing) without
--force, since either would likely indicate a bad/partial wrangler dump
rather than a real intentional mass-deletion.

Row order: this script writes rows sorted alphabetically by name, which
does NOT match the current hoshiba_spots.csv's row order (that file is
ordered roughly by geography/creation history, not alphabetically). A
round-trip test (dumping the current CSV's own content back through this
script, verified in this task) confirmed this only reorders rows -- every
row's content is otherwise byte-for-byte unchanged. No code that reads
this CSV (start.py, jobs/compute_forecast.py) depends on row order, so
this is safe, but the first real use of this script will produce a
large-looking `git diff` that is actually just a reordering; review it
with that in mind.
"""
from __future__ import annotations

import argparse
import csv
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CSV_PATH = ROOT / "hoshiba_spots.csv"
CSV_COLUMNS = ["name", "lat", "lon", "town", "district", "buraku"]


def _load_d1_rows(dump_path: Path) -> list[dict]:
    """Parses `wrangler d1 execute ... --json` output.

    Same documented-but-unverified wrangler JSON shape assumption as
    scripts/compare_d1_to_csv.py: a list of result-set objects, each with a
    "results" list of row dicts. See that script's docstring for the same
    caveat -- this has not been run against a live wrangler call in this
    task.
    """
    data = json.loads(dump_path.read_text(encoding="utf-8"))
    if isinstance(data, dict):
        data = [data]
    rows: list[dict] = []
    seen_names: set[str] = set()
    for result_set in data:
        for row in result_set.get("results", []):
            name = row["name"]
            if name in seen_names:
                raise ValueError(f"duplicate name in D1 dump: {name!r}")
            seen_names.add(name)
            rows.append({col: row.get(col, "") for col in CSV_COLUMNS})
    rows.sort(key=lambda r: r["name"])
    return rows


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("dump_path", type=Path, help="wrangler d1 execute ... --json output file")
    parser.add_argument(
        "--force",
        action="store_true",
        help="skip the row-count sanity check (more than half the existing rows would disappear)",
    )
    args = parser.parse_args()

    new_rows = _load_d1_rows(args.dump_path)
    if not new_rows:
        print("export_d1_to_csv.py: D1 dump contained zero rows, refusing to write an empty CSV", file=sys.stderr)
        return 1

    if CSV_PATH.exists():
        with open(CSV_PATH, "r", encoding="utf-8") as f:
            old_row_count = sum(1 for _ in csv.DictReader(f))
        if not args.force and len(new_rows) < old_row_count / 2:
            print(
                f"export_d1_to_csv.py: new row count ({len(new_rows)}) is less than half the "
                f"current CSV's row count ({old_row_count}) -- this looks like a bad/partial D1 "
                f"dump rather than an intentional mass deletion. Re-run with --force to proceed anyway.",
                file=sys.stderr,
            )
            return 1

    with open(CSV_PATH, "w", encoding="utf-8", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=CSV_COLUMNS)
        writer.writeheader()
        writer.writerows(new_rows)

    print(f"export_d1_to_csv.py: wrote {len(new_rows)} rows to {CSV_PATH}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
