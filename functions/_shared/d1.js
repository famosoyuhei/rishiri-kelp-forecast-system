// D1 access helpers for the spots table (d1/migrations/0001_create_spots_table.sql).
// Cloudflare Slice 2 (docs/cloudflare_slice2_d1_spots_setup.md §2/§3).
//
// All callers go through spotsD1Enabled(env) first: this module assumes a
// D1 binding named SPOTS_DB exists (Yuhei's manual dashboard step, see the
// setup doc) and does not itself fall back to Render.

/**
 * Whether this request should use D1 for spot reads/writes: both the
 * SPOTS_D1_ENABLED env var is "true" AND the SPOTS_DB D1 binding is
 * actually present. Either being false/missing means D1-mode is OFF and
 * callers must fall back to proxyToRender() -- this is the rollback
 * switch described in the task prompt (default OFF).
 */
export function spotsD1Enabled(env) {
  return Boolean(env && env.SPOTS_D1_ENABLED === 'true' && env.SPOTS_DB);
}

/**
 * All spots, ordered by name, as the same {name, lat, lon, town, district,
 * buraku} shape start.py's get_spots() (start.py:2347-2370) returns for
 * GET /api/spots, and the same shape sync_js_array_file() (start.py:464-500)
 * embeds into all_spots_array.js's hoshibaSpots array.
 */
export async function listSpots(env) {
  const { results } = await env.SPOTS_DB.prepare(
    'SELECT name, lat, lon, town, district, buraku FROM spots ORDER BY name',
  ).all();
  return results;
}

export async function getSpotByName(env, name) {
  return env.SPOTS_DB.prepare(
    'SELECT name, lat, lon, town, district, buraku FROM spots WHERE name = ?',
  )
    .bind(name)
    .first();
}

/**
 * Inserts a new spot row. Caller must have already checked for an existing
 * row with the same name (mirrors start.py's add_spot() duplicate check,
 * start.py:3123-3131) -- this function does not use INSERT OR IGNORE/REPLACE
 * so a duplicate-name insert fails loudly instead of silently overwriting.
 */
export async function insertSpot(env, { name, lat, lon, town, district, buraku }) {
  const nowIso = new Date().toISOString();
  await env.SPOTS_DB.prepare(
    `INSERT INTO spots (name, lat, lon, town, district, buraku, created_at, updated_at)
     VALUES (?, ?, ?, ?, ?, ?, ?, ?)`,
  )
    .bind(name, lat, lon, town, district, buraku, nowIso, nowIso)
    .run();
}

export async function deleteSpotByName(env, name) {
  const result = await env.SPOTS_DB.prepare('DELETE FROM spots WHERE name = ?').bind(name).run();
  return result && result.meta ? result.meta.changes > 0 : true;
}

/**
 * Builds the same `const hoshibaSpots = [...]` JS text that start.py's
 * sync_js_array_file() (start.py:464-500) writes to all_spots_array.js,
 * from a D1 row set instead of the CSV. Field order and JSON-escaping
 * approach differ cosmetically from the Python string-formatting version
 * (JSON.stringify here vs manual quoting there) but the resulting object
 * shape and array contents are the same; the frontend only reads this as
 * a JS array literal via a <script> tag (kelp_drying_map.html:29), so the
 * exact serialization syntax does not matter to any caller.
 */
export function renderSpotsArrayJs(spots) {
  const entries = spots
    .map((s) => `  ${JSON.stringify({ name: s.name, lat: s.lat, lon: s.lon, town: s.town, district: s.district, buraku: s.buraku })}`)
    .join(',\n');
  return `const hoshibaSpots = [\n${entries}\n];\n`;
}
