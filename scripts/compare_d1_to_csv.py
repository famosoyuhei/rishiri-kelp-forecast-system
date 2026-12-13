#!/usr/bin/env python3
"""Compare a live D1 `spots` table dump against hoshiba_spots.csv.

Cloudflare Slice 2 verification step (docs/cloudflare_delivery_migration_design.md
Slice 2 row: "既存CSVとD1の内容が一致することをSlice実施時に検証（件数・座標の完全一致）").

This script makes NO network call of its own -- it only reads a JSON file you
already produced with wrangler (a real Cloudflare CLI call, which needs
Yuhei's own Cloudflare login; not run by this task). This is Yuhei's manual
verification step after seeding D1, documented in
docs/cloudflare_slice2_d1_spots_setup.md.

1. Produce the dump (after running 0001_create_spots_table.sql and
   0001_seed_spots_from_csv.sql against the real D1 database):

    wrangler d1 execute <DATABASE_NAME> --remote \
      --command "SELECT name, lat, lon, town, district, buraku FROM spots ORDER BY name" \
      --json > /tmp/d1_spots_dump.json

2. Compare it against this repository's hoshiba_spots.csv:

    python3 scripts/compare_d1_to_csv.py /tmp/d1_spots_dump.json

Exit code 0 means an exact match (same row count, same name set, same
lat/lon/town/district/buraku for every name). Non-zero means a mismatch is
printed to stderr.
"""
from __future__ import annotations

import csv
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CSV_PATH = ROOT / "hoshiba_spots.csv"


def _load_csv_rows() -> dict[str, dict]:
    with open(CSV_PATH, "r", encoding="utf-8") as f:
        return {row["name"]: row for row in csv.DictReader(f)}


def _load_d1_rows(dump_path: Path) -> dict[str, dict]:
    """Parses `wrangler d1 execute ... --json` output.

    wrangler's --json output is a list of result-set objects, each with a
    "results" list of row dicts -- this is wrangler's own documented JSON
    shape for `d1 execute`, not something this task verified against a live
    call (no Cloudflare access here). If wrangler's actual output shape
    differs when Yuhei runs it for real, this parsing may need adjusting;
    report that back rather than silently mis-parsing.
    """
    data = json.loads(dump_path.read_text(encoding="utf-8"))
    if isinstance(data, dict):
        data = [data]
    rows: dict[str, dict] = {}
    for result_set in data:
        for row in result_set.get("results", []):
            rows[row["name"]] = row
    return rows


def main() -> int:
    if len(sys.argv) != 2:
        print(f"Usage: {sys.argv[0]} <d1_dump.json>", file=sys.stderr)
        return 2

    dump_path = Path(sys.argv[1])
    csv_rows = _load_csv_rows()
    d1_rows = _load_d1_rows(dump_path)

    csv_names = set(csv_rows)
    d1_names = set(d1_rows)

    ok = True

    missing_from_d1 = csv_names - d1_names
    if missing_from_d1:
        ok = False
        print(f"MISMATCH: {len(missing_from_d1)} name(s) in CSV but not in D1: {sorted(missing_from_d1)}", file=sys.stderr)

    extra_in_d1 = d1_names - csv_names
    if extra_in_d1:
        ok = False
        print(f"MISMATCH: {len(extra_in_d1)} name(s) in D1 but not in CSV: {sorted(extra_in_d1)}", file=sys.stderr)

    field_mismatches = []
    for name in sorted(csv_names & d1_names):
        csv_row = csv_rows[name]
        d1_row = d1_rows[name]
        if abs(float(csv_row["lat"]) - float(d1_row["lat"])) > 1e-9:
            field_mismatches.append(f"{name}: lat CSV={csv_row['lat']} D1={d1_row['lat']}")
        if abs(float(csv_row["lon"]) - float(d1_row["lon"])) > 1e-9:
            field_mismatches.append(f"{name}: lon CSV={csv_row['lon']} D1={d1_row['lon']}")
        for field in ("town", "district", "buraku"):
            if str(csv_row[field]) != str(d1_row.get(field, "")):
                field_mismatches.append(f"{name}: {field} CSV={csv_row[field]!r} D1={d1_row.get(field)!r}")

    if field_mismatches:
        ok = False
        print(f"MISMATCH: {len(field_mismatches)} field value(s) differ:", file=sys.stderr)
        for line in field_mismatches:
            print(f"  {line}", file=sys.stderr)

    if ok:
        print(f"OK: {len(csv_names)} spots match exactly between {CSV_PATH.name} and D1 dump {dump_path.name}.")
        return 0
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
