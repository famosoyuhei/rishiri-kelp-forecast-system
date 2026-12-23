// GET and DELETE /record/<name>/<date> (start.py's get_record() and
// delete_record()).
//
// D1 reads off: proxied to Render unchanged. D1 reads on: Render still
// answers first, but records that exist only in the D1-fallback overlay
// (functions/_shared/redis.js) are included, because Render cannot see them.
// D1 binding missing: an error before Render is asked, so that an overlay
// record is neither reported as absent nor left behind by a DELETE.
import { proxyToRender } from '../_shared/proxy.js';
import { spotsD1Enabled, spotsD1Misconfigured, d1BindingMissingResponse } from '../_shared/d1.js';
import { archiveOverlayEntry, overlayConfigured, readOverlayEntry } from '../_shared/redis.js';
import { overlayRowIsNewer } from '../_shared/records_overlay.js';

const json = (body, status) => new Response(JSON.stringify(body), {
  status, headers: { 'Content-Type': 'application/json' },
});

export async function onRequest({ request, env, params }) {
  if (spotsD1Misconfigured(env)) return d1BindingMissingResponse();
  const segments = Array.isArray(params.path) ? params.path : (params.path ? [params.path] : []);
  if (request.method === 'DELETE' && spotsD1Enabled(env) && !overlayConfigured(env)) {
    // Render would delete its copy while an overlay copy stays behind.
    return json({ status: 'error', message: 'Upstashの設定がないため、記録を削除できません。設定を確認してください。' }, 500);
  }
  const response = await proxyToRender(request, env, '/record/' + segments.join('/'));
  if (!spotsD1Enabled(env) || segments.length !== 2) return response;

  const [name, date] = segments;
  if (request.method === 'GET') return withOverlayRecord(response, env, name, date);
  if (request.method === 'DELETE') return withOverlayDelete(response, env, name, date);
  return response;
}

async function peekJson(response) {
  try {
    return await response.clone().json();
  } catch (_err) {
    return null;
  }
}

async function withOverlayRecord(response, env, name, date) {
  const body = await peekJson(response);
  if (response.status !== 200 || !body || typeof body.exists !== 'boolean') return response;

  let entry;
  try {
    entry = await readOverlayEntry(env, name, date);
    if (entry && !entry.row) throw new Error('stored overlay record is corrupted');
  } catch (err) {
    // Render's own record is still worth showing; "exists: false" is not,
    // since that is exactly what could not be confirmed.
    if (body.exists) return response;
    return json({ status: 'error', message: `記録の有無を確認できませんでした: ${err}` }, 503);
  }
  if (!entry || (body.exists && !overlayRowIsNewer(entry.row, body.record))) return response;
  return json({ exists: true, record: entry.row }, 200);
}

// Render checks the admin secret before looking the record up, so only its
// success, or its specific "record not found" answer, proves authorization.
async function withOverlayDelete(response, env, name, date) {
  const body = await peekJson(response);
  const deleted = response.status === 200 && body && body.status === 'success';
  const authorizedButMissing = response.status === 404 && body && body.message === '指定の記録が見つかりません';
  if (!deleted && !authorizedButMissing) return response;

  try {
    const entry = await readOverlayEntry(env, name, date);
    if (!entry) return response;
    if (!(await archiveOverlayEntry(env, entry))) throw new Error('record changed during deletion, retry');
    return json({
      status: 'success', message: `記録を削除しました: ${name} (${date})`, removed: entry.row, redis_persisted: true,
    }, 200);
  } catch (err) {
    return json({ status: 'error', message: `D1フォールバック側の記録を削除できませんでした: ${err}` }, 500);
  }
}
