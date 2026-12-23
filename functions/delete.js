// POST /delete -- Cloudflare Slice 2 (docs/cloudflare_slice2_d1_spots_setup.md §3/§5).
//
// Flag OFF or no D1 binding: proxies to Render unchanged (Slice 1
// behavior, start.py:3161 delete_spot()).
//
// Flag ON: replicates delete_spot()'s 3-condition restriction
// (start.py:3160-3274) against D1 + Upstash Redis instead of
// hoshiba_spots.csv + local records/edit_locks. Differences from Render,
// each deliberately chosen and documented here and in the PR body rather
// than silently ported or silently dropped:
//
//   - Protected-spot check and records/LINE block-reason collection are
//     reproduced with the exact same error shapes, messages and status
//     codes (403) as start.py:3178-3235.
//   - The records check (functions/_shared/redis.js's
//     recordsCsvTextOrThrow/recordsCsvContainsSpot) reads Upstash directly,
//     which is the SAME authoritative source start.py's own
//     _load_records()/_records_redis_restore() use since the 2026-08-04
//     fix (start.py:3204-3205's own comment) -- Render's local file copy
//     is secondary. An Upstash read failure here is NOT swallowed (unlike
//     the LINE check below): it propagates to the outer catch and returns
//     500, matching start.py's own fail-closed behavior for this specific
//     check (the records check at start.py:3206-3208 has no try/except of
//     its own, so an exception there is caught only by delete_spot()'s
//     outer handler at start.py:3273-3274, which returns 500).
//   - The LINE-subscription check (isSpotLineSubscribed) used to swallow
//     all errors and return false (no block) on failure, exactly matching
//     start.py:3213-3226's own bare try/except (the code's own comment:
//     "Upstash接続失敗時は安全側に倒してスキップ" -- skip the check, don't
//     block the delete). 2026-12-21 (Astraレビュー・修正2、ユーザー指示に
//     より意図的にRenderの挙動から分岐): isSpotLineSubscribed() now THROWS
//     on a genuine Upstash fetch/parse failure instead of swallowing it, so
//     it is NOT wrapped in its own try/catch here either -- a failure now
//     propagates to the outer catch below and returns 500, blocking the
//     delete, rather than silently allowing it through as before.
//   - edit_locks (start.py:3237-3256, a local-disk 5-minute lock file) has
//     NO D1 equivalent in this change. A Cloudflare Pages Function has no
//     shared local disk across invocations/edge locations to replicate
//     this with. This slice does NOT implement a D1-based lock table as a
//     replacement -- the task's own item 5 allows either an alternative or
//     a documented justification, and a lock table is new application
//     state this slice was not asked to design. Risk if omitted: two
//     concurrent D1-mode delete requests for the same spot could both
//     proceed (there is no window where Render's own lock would have
//     blocked a concurrent EDIT request specifically, since edit_locks is
//     written by a different, unrelated edit flow this task did not
//     investigate) -- documented as an accepted gap for this slice, not a
//     silent omission.
//   - KML regeneration (sync_kml_file(), start.py:503-529's kml branch) is
//     explicitly NOT performed in D1 mode -- see the PR body.
import { proxyToRender } from './_shared/proxy.js';
import { spotsD1Enabled, spotsD1Misconfigured, spotsD1WritesEnabled, getSpotByName, deleteSpotByName, d1WriteDeadlineResponse } from './_shared/d1.js';
import { PROTECTED_SPOT_NAMES } from './_shared/spots.js';
import { isSpotLineSubscribed, recordsCsvTextOrThrow, recordsCsvContainsSpot, overlayContainsSpot, acquireSpotLock, spotBusyResponse, markSpotDeleted, clearDeletedMark } from './_shared/redis.js';

const PROTECTED_SPOT_DESCRIPTIONS = {
  A_1783_1383: 'アメダス沓形（公式観測点）',
  A_2417_1867: 'アメダス本泊（公式観測点）',
  R_1800_2392: '利尻山頂（基準点）',
};

export async function onRequest({ request, env }) {
  const startedAtMs = Date.now();
  let lock = null;
  let undoMark = null;
  if (request.method !== 'POST') {
    return proxyToRender(request, env, '/delete');
  }

  // 2026-12-26 (記録消失対応・項目3): see the identical check in
  // functions/add.js -- stop with an explicit error rather than silently
  // falling back to Render when SPOTS_D1_ENABLED=true but SPOTS_DB is
  // missing.
  if (spotsD1Misconfigured(env)) {
    return json(
      {
        status: 'error',
        message: 'SPOTS_D1_ENABLEDがtrueですが、D1バインディング(SPOTS_DB)が見つかりません。設定を確認してください。',
        restriction_type: 'd1_binding_missing',
      },
      500,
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
      return json(
        {
          status: 'error',
          message: 'D1への地点書き込みは現在一時停止中です（SPOTS_D1_WRITES_ENABLEDが未設定）。しばらくしてから再試行するか、管理者に連絡してください。',
          restriction_type: 'd1_writes_paused',
        },
        503,
      );
    }
    return proxyToRender(request, env, '/delete');
  }

  // 2026-12-25 (P0-2): see the identical comment in functions/add.js at
  // its own write-pause check -- a same-request re-check of
  // spotsD1WritesEnabled(env) right before deleteSpotByName() below was
  // considered and deliberately NOT added, for the same reason: it cannot
  // observe a flag change that happens after this request was already
  // dispatched. The code only bounds how late the write can be issued
  // (d1WriteDeadlineResponse() below); the rest is procedural, see
  // confirmConvergedSnapshot() in scripts/test_d1_rollback_e2e.mjs and
  // docs/cloudflare_slice2_d1_spots_setup.md §6.
  try {
    const data = await request.json();
    const name = data && data.name;

    if (!name) {
      return json({ status: 'error', message: '干場名が指定されていません' }, 400);
    }

    // 2026-12-23 (推奨修正5): `!name` alone only rejects falsy values
    // (undefined/null/''/0/false/NaN) -- a truthy NON-STRING body.name
    // (a number, an object, an array, a boolean) used to sail straight
    // through to PROTECTED_SPOT_NAMES.includes(name) (always false for a
    // non-string) and then into getSpotByName()/recordsCsvContainsSpot(),
    // which both ultimately compare it against string spot names. No real
    // spot name is ever anything but a string, so this is rejected here
    // with the same 400 shape as the empty-name case, rather than being
    // let through to fail confusingly (or not at all) several calls later.
    if (typeof name !== 'string') {
      return json({ status: 'error', message: '干場名の形式が不正です' }, 400);
    }

    if (PROTECTED_SPOT_NAMES.includes(name)) {
      return json(
        {
          status: 'error',
          message: `この地点は${PROTECTED_SPOT_DESCRIPTIONS[name]}のため削除できません`,
          restriction_type: 'protected_reference_point',
        },
        403,
      );
    }

    // Held from before the checks until after the write, so that no /record
    // can slip in between. If Upstash is unreachable this throws, like the
    // checks below: no lock, no delete.
    lock = await acquireSpotLock(env, name);
    if (!lock) return spotBusyResponse();

    const spot = await getSpotByName(env, name);
    if (!spot) {
      return json({ status: 'error', message: '指定された干場が見つかりません' }, 404);
    }

    const blockReasons = [];

    // 制限1 (records) -- not wrapped in try/catch: a Redis failure here
    // propagates to the outer catch below and returns 500, matching
    // start.py's fail-closed behavior for this specific check.
    //
    // 2026-12-26 (記録消失対応): a record written through
    // functions/record.js's D1-fallback path (upsertRecordAndPersist(),
    // functions/_shared/redis.js) lives in the SEPARATE fallback-overlay
    // hash, not in this CSV, until a human-run reconciliation merges it in
    // (see that file's 2026-12-26 header comment). Checking the CSV alone
    // would let a spot with only an overlay record be deleted despite
    // having a record -- overlayContainsSpot() closes that gap.
    if (await hasRecords(env, name)) {
      blockReasons.push('乾燥記録がある');
    }

    // 制限3 (LINE) -- 2026-12-21修正2: isSpotLineSubscribed() is no longer
    // fail-open; a genuine Upstash failure now throws and propagates to the
    // outer catch (500), blocking the delete. Not wrapped in its own
    // try/catch here, same treatment as the records check above.
    if (await isSpotLineSubscribed(env, name)) {
      blockReasons.push('LINE通知に登録しているユーザーがいる');
    }

    if (blockReasons.length > 0) return blockedResponse(blockReasons);

    // From here on no record can be saved for this spot, by Pages, Render or
    // LINE, so "no records" stays true until the DELETE. The check above only
    // keeps spots that have records from being marked at all.
    const mark = await markSpotDeleted(env, name);
    undoMark = () => clearDeletedMark(env, name, mark);
    if (await hasRecords(env, name)) return blockedResponse(['乾燥記録がある']);

    // edit_locks (制限4) intentionally not replicated -- see file header.

    // Must stay immediately before the write: see D1_WRITE_DEADLINE_MS.
    const tooLate = d1WriteDeadlineResponse(startedAtMs);
    if (tooLate) return tooLate;

    // The mark stays from here on, whatever happens: the DELETE may take
    // effect even if we never hear back.
    undoMark = null;
    let deleted;
    try {
      deleted = await deleteSpotByName(env, name);
    } catch (err) {
      // The DELETE may still take effect in D1: let the lock expire instead of
      // letting a /record in now.
      lock = null;
      throw err;
    }
    if (!deleted) {
      return json({ status: 'error', message: '指定された干場が見つかりません' }, 404);
    }

    const syncResult = { csv: true, kml: false, js: false, total_spots: null };
    return json(
      {
        status: 'success',
        message: `干場 ${name} が削除されました（D1、KML/JS静的ファイルの同期は別途必要です）`,
        sync_status: syncResult,
      },
      207,
    );
  } catch (err) {
    return json({ status: 'error', message: String(err) }, 500);
  } finally {
    if (undoMark) {
      await undoMark().catch((err) => console.log(`[delete] a stale deleted-spot mark remains: ${err}`));
    }
    if (lock) await lock.release();
  }
}

async function hasRecords(env, name) {
  return recordsCsvContainsSpot(await recordsCsvTextOrThrow(env), name) || overlayContainsSpot(env, name);
}

function blockedResponse(blockReasons) {
  const reasonText = '・' + blockReasons.join('\n・');
  return json(
    {
      status: 'error',
      message: `この干場は削除できません。\n\n理由：\n${reasonText}`,
      restriction_type: 'blocked',
      block_reasons: blockReasons,
    },
    403,
  );
}

function json(body, status) {
  return new Response(JSON.stringify(body), { status, headers: { 'Content-Type': 'application/json' } });
}
