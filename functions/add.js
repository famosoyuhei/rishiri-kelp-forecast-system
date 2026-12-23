// POST /add -- Cloudflare Slice 2 (docs/cloudflare_slice2_d1_spots_setup.md §3/§5).
//
// Flag OFF or no D1 binding: proxies to Render unchanged (Slice 1 behavior,
// start.py:3094 add_spot()), exactly as before this file was touched.
//
// Flag ON: replicates add_spot()'s validation/response shape against D1
// instead of hoshiba_spots.csv. This is a faithful behavioral port,
// including one pre-existing Render-side quirk that is NOT fixed here
// (Render is not modified in this task, and fixing it only on the Workers
// side would make the two paths diverge instead of matching):
//
//   generate_spot_name() (start.py:343-347) is `H_{int(lat*10000):04d}_
//   {int(lon*10000):04d}`, with NO extraction of the coordinate's
//   fractional part. For any lat in Rishiri's valid range (45.0-45.3),
//   int(lat*10000) is a 6-digit number (e.g. 451021), not a 4-digit one --
//   so this produces names like "H_451021_1412473", not the "H_XXXX_XXXX"
//   4-digit form used by all 331 existing H_ spots in hoshiba_spots.csv
//   and documented in CLAUDE.md ("地点命名規則"). CONFIRMED by direct
//   execution of this exact Python code against both real CSV coordinates
//   and 2005 random/boundary lat/lon pairs in the valid range (see PR
//   body) -- not a guess. The JS port below (generateSpotName() in
//   functions/_shared/spots.js) was cross-checked byte-for-byte against
//   that same Python function's output on all 2005 cases and matches
//   exactly, so this file reproduces Render's actual current behavior,
//   bug included.
//
//   Why this was never visible before: Render's /add writes to an
//   ephemeral disk (render.yaml has no `disk:` block) and are lost on
//   every redeploy -- the entire reason this D1 migration exists. No
//   spot ever added through today's add_spot() has durably survived to
//   appear in the committed hoshiba_spots.csv, so this naming mismatch
//   has had no visible effect so far. Once D1 writes become durable
//   (this change), it WILL start producing visibly malformed spot names
//   the first time someone uses /add with the flag on -- flagged here for
//   Yuhei's attention; fixing it is out of scope for this slice (it would
//   require either changing Render, which is forbidden here, or leaving
//   Render and Workers with two different naming rules, which is worse).
import { proxyToRender } from './_shared/proxy.js';
import { spotsD1Enabled, spotsD1Misconfigured, spotsD1WritesEnabled, getSpotByName, insertSpot, d1WriteDeadlineResponse } from './_shared/d1.js';
import { clearDeletedMark, overlayConfigured, readDeletedMark } from './_shared/redis.js';
import { generateSpotName, validateTerrainForSpot, sanitizeCsvField } from './_shared/spots.js';

export async function onRequest({ request, env }) {
  const startedAtMs = Date.now();
  if (request.method !== 'POST') {
    return proxyToRender(request, env, '/add');
  }

  // 2026-12-26 (記録消失対応・項目3): SPOTS_D1_ENABLED=true だが SPOTS_DB
  // バインディングが欠落している場合、spotsD1Enabled(env) は単に false を
  // 返し、以降の `if (!spotsD1Enabled(env))` が通常のロールバックと区別
  // できないままRenderへ無言でフォールバックしてしまう -- 明示的エラーで
  // 停止する。functions/_shared/d1.js の spotsD1Misconfigured() 参照。
  if (spotsD1Misconfigured(env)) {
    return new Response(
      JSON.stringify({
        status: 'error',
        message: 'SPOTS_D1_ENABLEDがtrueですが、D1バインディング(SPOTS_DB)が見つかりません。設定を確認してください。',
        restriction_type: 'd1_binding_missing',
      }),
      { status: 500, headers: { 'Content-Type': 'application/json' } },
    );
  }

  // 2026-12-21 (ブロッカー②の第一歩、修正3で503化): 読み取り（spotsD1Enabled）
  // とは独立に、D1への書き込みだけを一時停止できるようspotsD1WritesEnabled()を
  // 参照する -- functions/_shared/d1.js の spotsD1WritesEnabled() のdocstring参照。
  // D1読み取り自体がOFF（spotsD1Enabled()がfalse）のときは従来どおりRenderへ
  // 無言でプロキシ（Slice 1の既定挙動と区別しない）。D1読み取りはONだが書き込み
  // だけが一時停止中（spotsD1Enabled()がtrue、spotsD1WritesEnabled()がfalse）の
  // ときは、Renderへのプロキシに回さず503を直接返す -- 呼び出し元が「書き込み
  // 一時停止」を「通常のSlice 1フォールバック」と混同しないようにするため。
  if (!spotsD1WritesEnabled(env)) {
    if (spotsD1Enabled(env)) {
      return new Response(
        JSON.stringify({
          status: 'error',
          message: 'D1への地点書き込みは現在一時停止中です（SPOTS_D1_WRITES_ENABLEDが未設定）。しばらくしてから再試行するか、管理者に連絡してください。',
          restriction_type: 'd1_writes_paused',
        }),
        { status: 503, headers: { 'Content-Type': 'application/json' } },
      );
    }
    return proxyToRender(request, env, '/add');
  }

  // 2026-12-25 (P0-2, Astra必須残条件対応・書き込み停止と切り戻しの競合対策):
  // this check at function entry is NOT re-run again right before
  // insertSpot() below. That was considered as the "code-level
  // mitigation" docs/cloudflare_slice2_d1_spots_setup.md's rollback
  // section asks about for the race where a request already in flight
  // when a write-pause takes effect still lands its write after a human
  // has taken what they believe is the final rollback baseline. It was
  // NOT added because it cannot work: spotsD1WritesEnabled(env) only reads
  // env.SPOTS_D1_WRITES_ENABLED (functions/_shared/d1.js:47-49), a plain
  // string binding Cloudflare Pages Functions bind once per deployment --
  // it is provably identical for the whole lifetime of one already-
  // dispatched invocation, so re-reading it later in this SAME function
  // would always return the exact value it returned here, closing nothing.
  // What the code does guarantee is an upper bound: d1WriteDeadlineResponse()
  // right before the write. The rest of the mitigation is procedural (wait
  // out that bound, then confirm two
  // consecutive D1 snapshots agree before trusting a rollback baseline,
  // not a single snapshot taken right after a 503 is observed) -- see
  // confirmConvergedSnapshot() and e2e_17/e2e_18/e2e_19 in
  // scripts/test_d1_rollback_e2e.mjs, and docs/cloudflare_slice2_d1_spots_setup.md
  // §6's rollback procedure, for the actual fix and its tested boundary.
  try {
    const data = await request.json();
    const lat = Number(data && data.lat !== undefined ? data.lat : 0);
    const lon = Number(data && data.lon !== undefined ? data.lon : 0);

    const terrainCheck = validateTerrainForSpot(lat, lon);
    if (!terrainCheck.valid) {
      return new Response(JSON.stringify({ status: 'error', message: terrainCheck.message }), {
        status: 400,
        headers: { 'Content-Type': 'application/json' },
      });
    }

    const name = generateSpotName(lat, lon);
    const town = sanitizeCsvField(data && data.town);
    const district = sanitizeCsvField(data && data.district);
    const buraku = sanitizeCsvField(data && data.buraku);

    const existing = await getSpotByName(env, name);
    if (existing) {
      // Mirrors start.py:3131 exactly: no explicit status code is passed
      // to jsonify() here, so Flask returns HTTP 200 for this "error".
      return new Response(
        JSON.stringify({ status: 'error', message: '同じ座標の干場が既に存在します' }),
        { status: 200, headers: { 'Content-Type': 'application/json' } },
      );
    }

    // A spot deleted earlier still carries its mark, which makes every record
    // for it be refused. Read before the insert so that only that old mark is
    // removed, never one set by a /delete running after it.
    const oldMark = overlayConfigured(env) ? await readDeletedMark(env, name) : null;

    // Must stay immediately before the write: see D1_WRITE_DEADLINE_MS.
    const tooLate = d1WriteDeadlineResponse(startedAtMs);
    if (tooLate) return tooLate;

    await insertSpot(env, { name, lat, lon, town, district, buraku });
    if (oldMark) {
      // On failure the next /record through Pages removes it.
      await clearDeletedMark(env, name, oldMark).catch((err) => console.log(`[add] stale deleted-spot mark remains: ${err}`));
    }

    // sync_all_files_from_csv()'s KML/JS regeneration (start.py:503-529) has
    // no D1-mode equivalent in this slice -- see the PR body's "KML/sync"
    // section. This response's sync_status always reports kml/js as not
    // performed so callers can tell this apart from Render's real sync
    // result rather than fabricating a misleading "success".
    const syncResult = { csv: true, kml: false, js: false, total_spots: null };
    return new Response(
      JSON.stringify({
        status: 'success',
        message: '新しい干場が追加されました（D1、KML/JS静的ファイルの同期は別途必要です）',
        spot: { name, lat, lon, town, district, buraku },
        sync_status: syncResult,
      }),
      { status: 207, headers: { 'Content-Type': 'application/json' } },
    );
  } catch (err) {
    return new Response(JSON.stringify({ status: 'error', message: String(err) }), {
      status: 500,
      headers: { 'Content-Type': 'application/json' },
    });
  }
}
