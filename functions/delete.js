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
//     recordsCsvTextOrNull/recordsCsvContainsSpot) reads Upstash directly,
//     which is the SAME authoritative source start.py's own
//     _load_records()/_records_redis_restore() use since the 2026-08-04
//     fix (start.py:3204-3205's own comment) -- Render's local file copy
//     is secondary. An Upstash read failure here is NOT swallowed (unlike
//     the LINE check below): it propagates to the outer catch and returns
//     500, matching start.py's own fail-closed behavior for this specific
//     check (the records check at start.py:3206-3208 has no try/except of
//     its own, so an exception there is caught only by delete_spot()'s
//     outer handler at start.py:3273-3274, which returns 500).
//   - The LINE-subscription check (isSpotLineSubscribed) swallows all
//     errors and returns false (no block) on failure, exactly matching
//     start.py:3213-3226's own bare try/except (the code's own comment:
//     "Upstash接続失敗時は安全側に倒してスキップ" -- skip the check, don't
//     block the delete).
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
import { spotsD1Enabled, getSpotByName, deleteSpotByName } from './_shared/d1.js';
import { PROTECTED_SPOT_NAMES } from './_shared/spots.js';
import { isSpotLineSubscribed, recordsCsvTextOrNull, recordsCsvContainsSpot } from './_shared/redis.js';

const PROTECTED_SPOT_DESCRIPTIONS = {
  A_1783_1383: 'アメダス沓形（公式観測点）',
  A_2417_1867: 'アメダス本泊（公式観測点）',
  R_1800_2392: '利尻山頂（基準点）',
};

export async function onRequest({ request, env }) {
  if (request.method !== 'POST') {
    return proxyToRender(request, env, '/delete');
  }

  if (!spotsD1Enabled(env)) {
    return proxyToRender(request, env, '/delete');
  }

  try {
    const data = await request.json();
    const name = data && data.name;

    if (!name) {
      return json({ status: 'error', message: '干場名が指定されていません' }, 400);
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

    const spot = await getSpotByName(env, name);
    if (!spot) {
      return json({ status: 'error', message: '指定された干場が見つかりません' }, 404);
    }

    const blockReasons = [];

    // 制限1 (records) -- not wrapped in try/catch: a Redis failure here
    // propagates to the outer catch below and returns 500, matching
    // start.py's fail-closed behavior for this specific check.
    const recordsCsv = await recordsCsvTextOrNull(env);
    if (recordsCsv && recordsCsvContainsSpot(recordsCsv, name)) {
      blockReasons.push('乾燥記録がある');
    }

    // 制限3 (LINE) -- isSpotLineSubscribed() swallows its own errors
    // (fail-open), matching start.py:3213-3226.
    if (await isSpotLineSubscribed(env, name)) {
      blockReasons.push('LINE通知に登録しているユーザーがいる');
    }

    if (blockReasons.length > 0) {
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

    // edit_locks (制限4) intentionally not replicated -- see file header.

    const deleted = await deleteSpotByName(env, name);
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
  }
}

function json(body, status) {
  return new Response(JSON.stringify(body), { status, headers: { 'Content-Type': 'application/json' } });
}
