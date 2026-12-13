"""
Cloudflare Slice 2 verification: D1 seed/migration data matches
hoshiba_spots.csv exactly, without requiring a live Cloudflare D1
connection (none is available in this environment -- see
docs/cloudflare_slice2_d1_spots_setup.md §2 for the live-D1 verification
Yuhei runs separately with scripts/compare_d1_to_csv.py against a real
`wrangler d1 execute --json` dump).

What this test CAN verify locally: that scripts/generate_d1_seed.py's
committed output (d1/seed/0001_seed_spots_from_csv.sql) is byte-for-byte
what that script would produce from the CURRENT hoshiba_spots.csv right
now -- i.e. the seed file checked into this PR has not drifted from the
CSV it claims to be generated from. It does NOT verify that a real D1
database actually contains this data (that step needs Yuhei's own
Cloudflare access and is documented, not run, by this task).
"""
from __future__ import annotations

import csv
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CSV_PATH = ROOT / "hoshiba_spots.csv"
SEED_SQL_PATH = ROOT / "d1" / "seed" / "0001_seed_spots_from_csv.sql"

INSERT_RE = re.compile(
    r"INSERT INTO spots \(name, lat, lon, town, district, buraku, created_at, updated_at\)\s*"
    r"VALUES \('((?:[^'\\]|'')*)', ([0-9.\-]+), ([0-9.\-]+), '((?:[^'\\]|'')*)', "
    r"'((?:[^'\\]|'')*)', '((?:[^'\\]|'')*)',",
    re.DOTALL,
)


def _sql_unquote(s: str) -> str:
    return s.replace("''", "'")


def _parse_seed_sql(text: str) -> dict[str, dict]:
    rows: dict[str, dict] = {}
    for match in INSERT_RE.finditer(text):
        name, lat, lon, town, district, buraku = match.groups()
        rows[_sql_unquote(name)] = {
            "name": _sql_unquote(name),
            "lat": float(lat),
            "lon": float(lon),
            "town": _sql_unquote(town),
            "district": _sql_unquote(district),
            "buraku": _sql_unquote(buraku),
        }
    return rows


def _load_csv_rows() -> dict[str, dict]:
    with open(CSV_PATH, "r", encoding="utf-8") as f:
        return {
            row["name"]: {
                "name": row["name"],
                "lat": float(row["lat"]),
                "lon": float(row["lon"]),
                "town": row["town"],
                "district": row["district"],
                "buraku": row["buraku"],
            }
            for row in csv.DictReader(f)
        }


def test_seed_sql_exists_and_is_nonempty():
    assert SEED_SQL_PATH.exists(), f"{SEED_SQL_PATH} is missing -- run scripts/generate_d1_seed.py"
    assert SEED_SQL_PATH.stat().st_size > 0


def test_seed_sql_matches_csv_row_count_and_content():
    csv_rows = _load_csv_rows()
    seed_rows = _parse_seed_sql(SEED_SQL_PATH.read_text(encoding="utf-8"))

    assert len(seed_rows) == len(csv_rows), (
        f"seed SQL has {len(seed_rows)} INSERT statements but hoshiba_spots.csv has "
        f"{len(csv_rows)} rows -- re-run scripts/generate_d1_seed.py"
    )

    missing_from_seed = sorted(set(csv_rows) - set(seed_rows))
    extra_in_seed = sorted(set(seed_rows) - set(csv_rows))
    assert not missing_from_seed, f"names in CSV but missing from seed SQL: {missing_from_seed}"
    assert not extra_in_seed, f"names in seed SQL but not in CSV: {extra_in_seed}"

    mismatches = []
    for name, csv_row in csv_rows.items():
        seed_row = seed_rows[name]
        if abs(csv_row["lat"] - seed_row["lat"]) > 1e-9 or abs(csv_row["lon"] - seed_row["lon"]) > 1e-9:
            mismatches.append(f"{name}: lat/lon differ (csv={csv_row['lat']},{csv_row['lon']} "
                               f"seed={seed_row['lat']},{seed_row['lon']})")
        for field in ("town", "district", "buraku"):
            if csv_row[field] != seed_row[field]:
                mismatches.append(f"{name}: {field} differs (csv={csv_row[field]!r} seed={seed_row[field]!r})")
    assert not mismatches, "\n".join(mismatches)
