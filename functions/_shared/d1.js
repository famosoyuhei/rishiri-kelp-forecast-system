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
 * 2026-12-26 (記録消失対応・項目3): spotsD1Enabled() folds "the operator
 * wants D1 off" and "the operator wants D1 on but the SPOTS_DB binding is
 * missing/misconfigured" into the same `false` -- every caller's existing
 * `if (!spotsD1Enabled(env)) return proxyToRender(...)` pattern therefore
 * treats a misconfigured deployment exactly like an intentional rollback
 * and silently serves Render's CSV-based answers instead, with no visible
 * error. For most routes that is merely stale data; for functions/record.js
 * it actively defeats the whole P0-1 fix (Render's CSV existence check
 * would run again as if D1 reads were never turned on), which is why this
 * is listed under the record-loss fix rather than treated as a cosmetic
 * gap. Callers that need to tell the two apart must check THIS first and
 * return an explicit error before ever consulting spotsD1Enabled()'s
 * collapsed boolean.
 */
export function spotsD1Misconfigured(env) {
  return Boolean(env && env.SPOTS_D1_ENABLED === 'true' && !env.SPOTS_DB);
}

/** The answer of the JSON routes when spotsD1Misconfigured(env). */
export function d1BindingMissingResponse() {
  return new Response(
    JSON.stringify({
      status: 'error',
      message: 'SPOTS_D1_ENABLEDがtrueですが、D1バインディング(SPOTS_DB)が見つかりません。設定を確認してください。',
      restriction_type: 'd1_binding_missing',
    }),
    { status: 500, headers: { 'Content-Type': 'application/json' } },
  );
}

/**
 * Cloudflare切替前修正3 (2026-12-21, Astraレビュー・ブロッカー②の第一歩):
 * D1への書き込み（/add・/delete）だけを一時停止できる、読み取りとは独立した
 * フラグ。`functions/api/spots.js`・`functions/all_spots_array.js.js`の読み取り
 * 系は従来どおり`spotsD1Enabled(env)`のみを見て判断する -- このフラグは
 * `functions/add.js`・`functions/delete.js`からのみ参照する。
 *
 * 背景（ブロッカー②）: D1とRenderのCSV（`hoshiba_spots.csv`、4ファイル同期・
 * KML・Google Sheets連携の正規データ源）は独立したストアで、自動的な
 * 双方向同期はまだ実装されていない（`docs/cloudflare_slice2_d1_spots_setup.md`
 * §6の手動エクスポート手順が現状の唯一の同期経路）。この状態で`SPOTS_D1_ENABLED`
 * を本番でONにすると、D1側の`/add`・`/delete`がRenderのCSV・KML・Sheets連携と
 * 無言で乖離していく（D1に追加/削除された地点がCSV側に反映されない、逆も然り）。
 *
 * この乖離は読み取り（`/api/spots`・`/all_spots_array.js`）には影響しない
 * （D1の内容をそのまま正しく返すだけ）ので、読み取りをD1へ先行移行しつつ
 * 書き込みはRenderのCSV（既存の4ファイル同期・KML・Sheets連携つき）に留める、
 * という段階的な移行ができるようにこのフラグを分離した。
 *
 * 既定（`SPOTS_D1_WRITES_ENABLED`未設定）は**書き込み停止側**＝`/add`・
 * `/delete`は`SPOTS_D1_ENABLED`の値に関わらずRenderへプロキシし続ける。
 * `spotsD1Enabled(env)`がfalseの場合はこちらも常にfalse（読み取り自体が
 * OFFならこのフラグに意味はない）。
 *
 * `/record`側の整合性設計・切り戻し手順は本関数の実装範囲外 --
 * `docs/cloudflare_slice2_d1_spots_setup.md`の「ブロッカー②: D1書き込みと
 * Render CSVの整合性（設計メモ、未実装）」節に設計メモとして記載した。
 */
export function spotsD1WritesEnabled(env) {
  return spotsD1Enabled(env) && Boolean(env && env.SPOTS_D1_WRITES_ENABLED === 'true');
}

/**
 * Upper bound on the time between /add or /delete passing its write-pause
 * gate and issuing its D1 write. An already-dispatched request cannot see the
 * flag change, but it can notice that it is late: past this limit it refuses
 * to write. This is what gives the rollback procedure (docs/
 * cloudflare_slice2_d1_spots_setup.md §6, step 2b) a wait time that follows
 * from the code rather than from an estimate of typical latency.
 */
export const D1_WRITE_DEADLINE_MS = 20_000;

/** A 503 Response if the deadline has passed, otherwise null. */
export function d1WriteDeadlineResponse(startedAtMs) {
  if (Date.now() - startedAtMs <= D1_WRITE_DEADLINE_MS) return null;
  return new Response(
    JSON.stringify({
      status: 'error',
      message: '処理に時間がかかりすぎたため、地点データは変更されていません。もう一度お試しください。',
      restriction_type: 'd1_write_deadline_exceeded',
    }),
    { status: 503, headers: { 'Content-Type': 'application/json' } },
  );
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
