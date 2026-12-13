-- Cloudflare Slice 2 (docs/cloudflare_delivery_migration_design.md §3.2 決定事項2, §4 Slice 2行).
--
-- D1版の地点マスタテーブル。既存の hoshiba_spots.csv（start.py:73 CSV_FILE、
-- 334行、列: name,lat,lon,town,district,buraku。列定義は start.py の
-- get_spots()〔:2347-2364〕・add_spot()〔:3093-3158〕・delete_spot()
-- 〔:3160-3274〕が読み書きする列と1対1で一致させている）を置き換える
-- ことを目的とした地点ストア。
--
-- 実行方法（Yuheiの手作業。このSQL自体はこのリポジトリのコミットが
-- 作成するだけで、Cloudflareリソースは一切作成しない）:
--   wrangler d1 execute <DATABASE_NAME> --file=d1/migrations/0001_create_spots_table.sql [--remote]
--
-- name を主キーにしているのは、既存CSV側にも重複が一切ないことを
-- 2026-12-13 時点で確認済みのため（`tail -n +2 hoshiba_spots.csv | cut -d',' -f1 | sort | uniq -d`
-- の結果が0件）。IF NOT EXISTS は、本スライドの切替フラグ運用中に
-- 誤って同じmigrationを複数回流しても失敗しないようにするための保険。
CREATE TABLE IF NOT EXISTS spots (
  name       TEXT PRIMARY KEY,
  lat        REAL NOT NULL,
  lon        REAL NOT NULL,
  town       TEXT NOT NULL DEFAULT '',
  district   TEXT NOT NULL DEFAULT '',
  buraku     TEXT NOT NULL DEFAULT '',
  -- CSVには存在しない列。D1側でいつ追加/変更された行かを追えるように
  -- するための運用上の追加列（start.pyのCSV側ロジックは参照しない）。
  created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
  updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
);

-- 座標からの重複判定（start.py:3130 の `if name in df["name"].values:` と
-- 同じ判定をD1側でも維持するため）は主キー制約（name）で代替できるので
-- 追加のUNIQUE制約は不要。
