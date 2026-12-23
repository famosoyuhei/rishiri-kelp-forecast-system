// GET /api/records/recent (admin only, start.py's list_recent_records()).
// Adds records held in the D1-fallback overlay, which Render cannot see, to
// Render's answer. Render performs the authentication: nothing is added
// unless it answered 200. D1 reads off: plain proxy. D1 binding missing: an
// error, since a list without the overlay records would look complete. The
// same goes for missing Upstash settings: the overlay read below throws.
import { proxyToRender } from '../../_shared/proxy.js';
import { spotsD1Enabled, spotsD1Misconfigured, d1BindingMissingResponse } from '../../_shared/d1.js';
import { readRecordsFallbackOverlay } from '../../_shared/redis.js';
import { overlayRowIsNewer } from '../../_shared/records_overlay.js';

const json = (body, status) => new Response(JSON.stringify(body), {
  status, headers: { 'Content-Type': 'application/json' },
});
const keyOf = (row) => `${row.name}|${row.date}`;

export async function onRequest({ request, env }) {
  if (spotsD1Misconfigured(env)) return d1BindingMissingResponse();
  const response = await proxyToRender(request, env, '/api/records/recent');
  if (request.method !== 'GET' || response.status !== 200 || !spotsD1Enabled(env)) {
    return response;
  }
  try {
    // Render emits bare NaN for empty cells, which is not valid JSON.
    const text = (await response.text()).replace(/(:\s*)NaN(?=\s*[,}])/g, '$1null');
    const body = JSON.parse(text);

    // Same parsing and clamping as start.py: default 24 h, 1 h to 30 days.
    const requested = parseInt(new URL(request.url).searchParams.get('hours') ?? '24', 10);
    const cutoff = Date.now() - Math.min(Math.max(requested, 1), 24 * 30) * 3600 * 1000;

    const merged = new Map(body.records.map((row) => [keyOf(row), row]));
    for (const row of await readRecordsFallbackOverlay(env)) {
      const isRecent = Date.parse(row.recorded_at) >= cutoff;
      if (isRecent && overlayRowIsNewer(row, merged.get(keyOf(row)))) merged.set(keyOf(row), row);
    }
    const records = [...merged.values()].sort((a, b) => (a.recorded_at < b.recorded_at ? -1 : 1));
    return json({ ...body, count: records.length, records }, 200);
  } catch (err) {
    return json({ status: 'error', message: `記録一覧の統合に失敗しました: ${err}` }, 500);
  }
}
