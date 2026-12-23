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
import { proxyToRender } from './_shared/proxy.js';
import { spotsD1Enabled, getSpotByName } from './_shared/d1.js';
import { upsertRecordAndPersist, VALID_RESULTS, VALID_STOP_CAUSES, VALID_CORRECTION_REASONS } from './_shared/redis.js';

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

  const renderResponse = await proxyToRender(forwardRequest, env, '/record');

  if (renderResponse.status !== 400 || typeof name !== 'string' || !name) {
    return renderResponse;
  }

  // We already confirmed above that D1 has this spot, so Render's 400 can
  // only be its own CSV not having caught up yet with a D1-only addition
  // -- but confirm by inspecting the exact message before falling back, so
  // a genuinely different 400 (e.g. a bad `result` value Render itself
  // rejected) is passed through to the caller unchanged instead of being
  // silently reinterpreted as the stale-CSV case.
  let renderBody;
  try {
    renderBody = await renderResponse.clone().json();
  } catch (_err) {
    return renderResponse;
  }
  const staleCsvMessage = `干場 '${name}' は存在しません。先に干場を登録してください。`;
  if (!renderBody || renderBody.message !== staleCsvMessage) {
    return renderResponse;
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
    const { message, redisPersisted } = await upsertRecordAndPersist(env, {
      name, date, result, stop_cause, did_dry, collection_time, correction_reason,
    });
    return json({ status: 'success', message, redis_persisted: redisPersisted }, 200);
  } catch (err) {
    return json({ status: 'error', message: String(err) }, 500);
  }
}
