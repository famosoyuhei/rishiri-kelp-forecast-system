// Reading and merging records held in the D1-fallback overlay (see the
// 2026-12-26 comment in ./redis.js for why that overlay exists).
//
// Merging always goes through Render's own POST /record. Writing
// hoshiba_records:csv from here would reintroduce the original loss: Render
// overwrites that key in full from its local copy on its next save. Going
// through Render also runs its forecast-accuracy feedback, which the fallback
// skips.
import { DEFAULT_RENDER_ORIGIN } from './proxy.js';
import { acquireSpotLock, archiveOverlayEntry, overlayConfigured, readOverlayEntries, readOverlayEntry } from './redis.js';

const RENDER_TIMEOUT_MS = 60_000; // Render may be cold-starting.

async function renderJson(env, path, init = {}) {
  const origin = ((env && env.RENDER_ORIGIN) || DEFAULT_RENDER_ORIGIN).replace(/\/+$/, '');
  const resp = await fetch(origin + path, { ...init, signal: AbortSignal.timeout(RENDER_TIMEOUT_MS) });
  return { status: resp.status, body: await resp.json() };
}

/**
 * Whether the overlay row should win over Render's row for the same spot and
 * day. Both timestamps are written as `YYYY-MM-DDTHH:MM:SS+09:00`, so string
 * order is time order. On a tie Render wins.
 */
export function overlayRowIsNewer(overlayRow, renderRow) {
  return String(overlayRow.recorded_at || '') > String((renderRow && renderRow.recorded_at) || '');
}

async function mergeEntry(env, entry, { apply }) {
  const { row } = entry;
  if (!row || !row.name || !row.date || !row.result) return 'corrupt';

  const current = await renderJson(env, `/record/${encodeURIComponent(row.name)}/${encodeURIComponent(row.date)}`);
  if (current.status !== 200 || typeof current.body.exists !== 'boolean') {
    throw new Error(`Render GET /record -> HTTP ${current.status}`);
  }
  if (current.body.exists && !overlayRowIsNewer(row, current.body.record)) {
    if (!apply) return 'would_archive_superseded';
    return (await archiveOverlayEntry(env, entry)) ? 'superseded' : 'changed_meanwhile';
  }
  if (!apply) return 'would_merge';

  const { name, date, result, stop_cause, did_dry, collection_time, correction_reason } = row;
  const saved = await renderJson(env, '/record', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ name, date, result, stop_cause, did_dry, collection_time, correction_reason }),
  });
  if (saved.status === 400 && saved.body.message === `干場 '${name}' は存在しません。先に干場を登録してください。`) {
    return 'pending_csv_export';
  }
  // Saved on Render's ephemeral disk only (HTTP 503): keep our durable copy.
  if (saved.body.redis_persisted === false) return 'render_not_persisted';
  // Changed or deleted on Render between our GET and POST. Keep our copy: the
  // next merge reads the new row and decides against that one.
  if (saved.status === 409) return 'render_conflict';
  if (saved.status !== 200 || saved.body.status !== 'success' || saved.body.redis_persisted !== true) {
    throw new Error(`Render POST /record -> HTTP ${saved.status}`);
  }
  return (await archiveOverlayEntry(env, entry)) ? 'merged' : 'changed_meanwhile';
}

/**
 * Merges one spot/day if the overlay holds it. Returns null if it does not.
 * The caller holds the spot's lock where possible (functions/record.js).
 */
export async function mergeOverlayRecord(env, name, date) {
  if (!overlayConfigured(env)) return null;
  const entry = await readOverlayEntry(env, name, date);
  return entry ? mergeEntry(env, entry, { apply: true }) : null;
}

// Re-reads the entry under the lock, so a correction made through Pages since
// the listing is neither missed nor overwritten with the older value.
async function mergeLocked(env, { name, date }) {
  const lock = await acquireSpotLock(env, name);
  if (!lock) return 'spot_busy';
  try {
    return (await mergeOverlayRecord(env, name, date)) ?? 'already_merged';
  } finally {
    await lock.release();
  }
}

/**
 * Merges every overlay entry, one at a time. `remaining` is re-read from
 * Redis at the end rather than derived, so 0 really means empty.
 */
export async function mergeAllOverlayRecords(env, { apply = false } = {}) {
  const results = [];
  for (const entry of await readOverlayEntries(env)) {
    let outcome;
    try {
      outcome = apply && entry.row && entry.row.name && entry.row.date
        // eslint-disable-next-line no-await-in-loop
        ? await mergeLocked(env, entry.row)
        // eslint-disable-next-line no-await-in-loop
        : await mergeEntry(env, entry, { apply });
    } catch (err) {
      outcome = `error: ${err.message}`;
    }
    results.push({ field: entry.field, outcome });
  }
  return { results, remaining: (await readOverlayEntries(env)).length };
}
