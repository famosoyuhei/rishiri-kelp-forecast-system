// POST /record (drying-record add/update, start.py:4237-4341 add_record()).
// GET/DELETE on /record/<name>/<date> are handled separately by
// functions/record/[[path]].js and are NOT touched by this file.
//
// Cloudflare Slice 2, P0-1 (2026-12-25, Astra必須残条件対応):
//
// SPOTS_D1_ENABLED OFF (D1 reads off, or no D1 binding): unchanged Slice 1
// behavior -- proxy to Render unmodified, exactly as before this fix. This
// satisfies the task's explicit compatibility requirement
// ("D1読み取りOFF時は従来どおりCSV基準で動くこと（切り戻し時の互換）").
//
// SPOTS_D1_ENABLED ON: D1 becomes the AUTHORITATIVE source for whether the
// named spot exists, closing the two divergences Astra flagged against
// Render's own CSV-based check (start.py:4265-4274's `pd.read_csv(CSV_FILE)`
// existence check, which only sees whatever the last manual CSV export
// contained -- docs/cloudflare_slice2_d1_spots_setup.md's "D1・CSVの同期
// 方式・正本の決定と開放の前提条件" section):
//
//   1. A spot deleted from D1 but not yet CSV-exported would otherwise
//      still pass Render's stale CSV check and accept the record (an
//      orphan record for a spot that no longer exists in the authoritative
//      store). Fixed by checking D1 FIRST, before even proxying: if D1
//      says the spot does not exist, this file rejects the request itself
//      with the same 400 shape Render would use, and Render never sees it.
//   2. A spot added to D1 but not yet CSV-exported would otherwise be
//      wrongly rejected by Render's stale CSV check (400 "存在しません"),
//      even though it legitimately exists in the authoritative store.
//      Fixed, but only as a NARROW FALLBACK (see upsertRecordAndPersist()
//      below for why this is deliberately not the primary path): Render is
//      still tried first (preserving its own validation and its
//      `_record_forecast_feedback()` accuracy-bookkeeping side effect for
//      every request where Render's CSV already agrees with D1 -- the
//      overwhelming majority of real traffic). Only when Render rejects
//      with EXACTLY this one message, for a name we have already confirmed
//      exists in D1, does this file perform the write itself by persisting
//      straight to Upstash (upsertRecordAndPersist(), functions/_shared/
//      redis.js) instead of through Render.
//
// Fail-closed (task requirement "検証不能時はfail-closed"): a D1 lookup
// failure (getSpotByName() throwing -- a genuine D1 infrastructure error,
// not "not found") returns 500 immediately, WITHOUT proxying to Render --
// Render's CSV might say the opposite of the truth this request can no
// longer confirm, so letting the request through on an unconfirmable D1
// error would reintroduce exactly the kind of fail-open gap this fix
// exists to close.
//
// 2026-12-26 update (記録消失の解消, Astra再レビュー2026-12-23対応):
// upsertRecordAndPersist() no longer read-modify-writes the same
// hoshiba_records:csv key Render's own _records_redis_save() unconditionally
// overwrites in full on every /record call -- that was reproduced as a
// genuine data-loss race (a Render write for an unrelated spot could wipe
// out a record this fallback had already returned success for). It now
// writes to its own Redis HASH key instead, one atomic HSET per record,
// which also fixes a second reproduced race (two concurrent fallback
// writes for different spots losing one via a shared read-modify-write).
// See functions/_shared/redis.js's file-level comment above
// upsertRecordAndPersist() for the full explanation, and
// scripts/test_pages_functions_record_overlay.mjs for the reproductions.
import { proxyToRender } from './_shared/proxy.js';
import { spotsD1Enabled, spotsD1Misconfigured, getSpotByName } from './_shared/d1.js';
import { upsertRecordAndPersist, acquireSpotLock, spotBusyResponse, reconcileDeletedMark, VALID_RESULTS, VALID_STOP_CAUSES, VALID_CORRECTION_REASONS } from './_shared/redis.js';
import { mergeOverlayRecord } from './_shared/records_overlay.js';

// Python's default repr() of a list of str -- single-quoted, comma-space
// separated -- which is what start.py's f"...有効値: {VALID_RESULTS}"
// (start.py:4277, 4280) actually renders. Replicated here only so this
// fallback's error messages for a request Render never got to validate
// itself match Render's own wording exactly, not merely in meaning.
function pyListRepr(arr) {
  return `[${arr.map((s) => `'${s}'`).join(', ')}]`;
}

function json(body, status) {
  return new Response(JSON.stringify(body), { status, headers: { 'Content-Type': 'application/json' } });
}

export async function onRequest({ request, env }) {
  if (request.method !== 'POST') {
    return proxyToRender(request, env, '/record');
  }

  // 2026-12-26 (記録消失対応・項目3): see the identical check in
  // functions/add.js/delete.js/api/spots.js -- stop with an explicit
  // error rather than silently falling back to Render's stale-CSV check
  // when SPOTS_D1_ENABLED=true but SPOTS_DB is missing. For THIS file in
  // particular, a silent fallback here would defeat the whole P0-1 fix
  // above with no visible error.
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

  if (!spotsD1Enabled(env)) {
    return proxyToRender(request, env, '/record');
  }

  // Clone BEFORE reading the body: Request bodies are single-use streams,
  // and proxyToRender() below (on both the primary-path and the
  // name-missing/non-string paths) needs to read this same request's body
  // again via request.arrayBuffer() -- the clone keeps an independent,
  // still-unread copy for that.
  const forwardRequest = request.clone();

  let data;
  try {
    data = await request.json();
  } catch (_err) {
    // Malformed JSON: let Render's own existing error handling for this
    // (start.py:4241's request.get_json(), ultimately start.py:4339-4340's
    // outer except -> 500) produce its usual response, unchanged.
    return proxyToRender(forwardRequest, env, '/record');
  }

  const name = data && data.name;
  if (typeof name !== 'string' || !name) return saveRecord(env, data, forwardRequest);

  let lock;
  try {
    lock = await acquireSpotLock(env, name);
  } catch (err) {
    // Without Upstash, recording through Render must keep working. The lock
    // only protects correction counts; see "Deleted-spot marks" in redis.js.
    console.log(`[record] continuing without the spot lock: ${err}`);
    return saveRecord(env, data, forwardRequest);
  }
  if (!lock) return spotBusyResponse();
  try {
    return await saveRecord(env, data, forwardRequest);
  } finally {
    await lock.release();
  }
}

async function saveRecord(env, data, forwardRequest) {
  const name = data && data.name;
  if (typeof name === 'string' && name) {
    let spot;
    try {
      spot = await getSpotByName(env, name);
    } catch (err) {
      return json({ status: 'error', message: `D1の地点存在確認に失敗しました: ${err}` }, 500);
    }
    if (!spot) {
      return json(
        { status: 'error', message: `干場 '${name}' は存在しません。先に干場を登録してください。` },
        400,
      );
    }
  }

  // If this spot/day was first recorded through the fallback and its spot has
  // since reached Render's CSV, hand that earlier row to Render first, so
  // this request is applied as a correction of it instead of creating a
  // second, contradictory record. Best effort: on failure the entry simply
  // stays in the overlay, where readers prefer the newer of the two and
  // scripts/merge_records_overlay.mjs can still resolve it.
  if (typeof name === 'string' && name && typeof data.date === 'string') {
    try {
      await mergeOverlayRecord(env, name, data.date);
    } catch (err) {
      console.log(`[record] overlay merge skipped: ${err}`);
    }
  }

  const retryRequest = forwardRequest.clone();
  let renderResponse = await proxyToRender(forwardRequest, env, '/record');

  if (renderResponse.status !== 400 || typeof name !== 'string' || !name) {
    return renderResponse;
  }

  // We already confirmed above that D1 has this spot, so Render's 400 can
  // only be its own CSV not having caught up yet with a D1-only addition
  // -- but confirm by inspecting the exact message before falling back, so
  // a genuinely different 400 (e.g. a bad `result` value Render itself
  // rejected) is passed through to the caller unchanged instead of being
  // silently reinterpreted as the stale-CSV case.
  const spotMissingMessage = `干場 '${name}' は存在しません。先に干場を登録してください。`;
  const saysSpotMissing = async (response) => {
    try {
      return response.status === 400 && (await response.clone().json()).message === spotMissingMessage;
    } catch (_err) {
      return false;
    }
  };
  if (!(await saysSpotMissing(renderResponse))) return renderResponse;

  // Render gives the same answer when the spot carries a deleted-spot mark.
  try {
    const state = await reconcileDeletedMark(env, name, () => getSpotByName(env, name));
    if (state === 'busy') return spotBusyResponse();
    if (state === 'deleted') return renderResponse;
    if (state === 'cleared') {
      renderResponse = await proxyToRender(retryRequest, env, '/record');
      if (!(await saysSpotMissing(renderResponse))) return renderResponse;
    }
  } catch (err) {
    return json({ status: 'error', message: `地点の状態を確認できませんでした: ${err}` }, 500);
  }

  // Render never reached its own VALID_* checks for this request (they run
  // AFTER the existence check that just rejected it, start.py:4276-4283) --
  // perform them here before writing, so this fallback cannot accept data
  // Render itself would have refused.
  const { date, result, stop_cause, did_dry, collection_time, correction_reason } = data;
  if (!VALID_RESULTS.includes(result)) {
    return json({ status: 'error', message: `無効な記録結果です。有効値: ${pyListRepr(VALID_RESULTS)}` }, 400);
  }
  if (stop_cause !== undefined && stop_cause !== null && !VALID_STOP_CAUSES.includes(stop_cause)) {
    return json({ status: 'error', message: `無効な主因です。有効値: ${pyListRepr(VALID_STOP_CAUSES)}` }, 400);
  }
  if (correction_reason !== undefined && correction_reason !== null && !VALID_CORRECTION_REASONS.includes(correction_reason)) {
    return json({ status: 'error', message: '無効な訂正理由です。' }, 400);
  }

  try {
    const { message, redisPersisted, refused } = await upsertRecordAndPersist(env, {
      name, date, result, stop_cause, did_dry, collection_time, correction_reason,
    });
    if (refused) return spotBusyResponse(); // a /delete started just now
    return json({ status: 'success', message, redis_persisted: redisPersisted }, 200);
  } catch (err) {
    return json({ status: 'error', message: String(err) }, 500);
  }
}
