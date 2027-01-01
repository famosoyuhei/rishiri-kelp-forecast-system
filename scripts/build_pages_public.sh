#!/usr/bin/env bash
# Builds public/, the Cloudflare Pages static-asset output directory, by
# copying an explicit allowlist of files out of the repository root.
#
# Why an allowlist instead of pointing Pages at the repo root directly:
# the repo root also holds hoshiba_spots.csv / hoshiba_records.csv (raw
# data), rishiri_terrain.db / forecast_accuracy.db (SQLite files),
# start.py and other source, and files such as konbu_flask_full_app.env --
# none of which Render's start.py exposes today (Flask only serves what a
# route explicitly returns). Pointing Pages at the root would publish all
# of that. public/ is rebuilt by this script, is not committed to git
# (see .gitignore), and contains only what start.py already serves as a
# static file -- see docs/cloudflare_delivery_migration_design.md §1.3 for
# the file-by-file inventory this list mirrors.
#
# Run from the repository root. Cloudflare Pages invokes this via the
# "Build command" project setting (see docs/cloudflare_slice1_pages_setup.md).

set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PUBLIC_DIR="$ROOT_DIR/public"

cd "$ROOT_DIR"

rm -rf "$PUBLIC_DIR"
mkdir -p "$PUBLIC_DIR/static/icons" "$PUBLIC_DIR/static/js"

# Top-level static files start.py serves as-is (docs/cloudflare_delivery_migration_design.md §1.3).
TOP_LEVEL_FILES=(
  kelp_drying_map.html
  dashboard.html
  rishiri_island_lp.html
  offline.html
  manifest.json
  service-worker.js
  all_spots_array.js
  favicon.svg
  app_icon.png
)

for f in "${TOP_LEVEL_FILES[@]}"; do
  if [[ ! -f "$f" ]]; then
    echo "build_pages_public.sh: expected file '$f' is missing from repo root" >&2
    exit 1
  fi
  cp "$f" "$PUBLIC_DIR/$f"
done

# PWA icons served from /static/icons/<filename> (start.py: serve_icon()).
ICON_FILES=(
  static/icons/icon.svg
  static/icons/icon-192x192.png
  static/icons/badge-72x72.png
)

for f in "${ICON_FILES[@]}"; do
  if [[ ! -f "$f" ]]; then
    echo "build_pages_public.sh: expected icon '$f' is missing from repo root" >&2
    exit 1
  fi
  cp "$f" "$PUBLIC_DIR/$f"
done

# The 3D map, loaded only when the user picks it (Flask serves static/ itself).
MAP3D_FILE=static/js/map3d.js
if [[ ! -f "$MAP3D_FILE" ]]; then
  echo "build_pages_public.sh: expected file '$MAP3D_FILE' is missing from repo root" >&2
  exit 1
fi
cp "$MAP3D_FILE" "$PUBLIC_DIR/$MAP3D_FILE"

# Clean-URL rewrites (/, /map, /dashboard, ... -> the files above).
cp "$ROOT_DIR/cloudflare/_redirects" "$PUBLIC_DIR/_redirects"

# Forces /all_spots_array.js through functions/all_spots_array.js.js instead
# of the static all_spots_array.js copied above, when SPOTS_D1_ENABLED=true
# (Cloudflare Slice 2, docs/cloudflare_slice2_d1_spots_setup.md §3). See that
# function file's own comments for the Cloudflare routing assumptions this
# depends on -- not independently verified against a live deploy in this task.
cp "$ROOT_DIR/cloudflare/_routes.json" "$PUBLIC_DIR/_routes.json"

echo "build_pages_public.sh: wrote $(find "$PUBLIC_DIR" -type f | wc -l) files to $PUBLIC_DIR"
