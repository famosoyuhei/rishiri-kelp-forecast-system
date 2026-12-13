// Upstash Redis REST helpers used by the D1-mode /delete implementation
// (functions/delete.js) to reproduce start.py's delete_spot() 3-condition
// restriction (start.py:3160-3274) without talking to Render.
//
// Cloudflare Slice 2 (docs/cloudflare_slice2_d1_spots_setup.md §5). These
// are plain fetch() calls to Upstash's REST API -- the exact same HTTP
// surface start.py's line_integration.py (_upstash_get/_upstash_set,
// line_integration.py:168-228) and start.py's own
// _obs_redis_get/_obs_redis_set (start.py:4618-4653) already use, so no new
// Redis client/library is needed. Pages Functions env vars this module
// reads (same Upstash project as Render's, but registered SEPARATELY as
// Cloudflare Pages secrets -- Render's environment variables are not
// shared with Cloudflare):
//   UPSTASH_REDIS_REST_URL
//   UPSTASH_REDIS_REST_TOKEN
// See docs/cloudflare_slice2_d1_spots_setup.md §5 for the exact
// registration steps (Yuhei's manual work; not done by this task).

const LINE_SUBSCRIPTIONS_KEY = 'line_subscriptions';
const RECORDS_CSV_KEY = 'hoshiba_records:csv';

function upstashConfigured(env) {
  return Boolean(env && env.UPSTASH_REDIS_REST_URL && env.UPSTASH_REDIS_REST_TOKEN);
}

async function upstashGetRaw(env, key) {
  const url = String(env.UPSTASH_REDIS_REST_URL).replace(/\/+$/, '');
  const resp = await fetch(`${url}/get/${encodeURIComponent(key)}`, {
    headers: { Authorization: `Bearer ${env.UPSTASH_REDIS_REST_TOKEN}` },
  });
  if (!resp.ok) {
    throw new Error(`Upstash GET ${key} -> HTTP ${resp.status}`);
  }
  const body = await resp.json();
  return body && Object.prototype.hasOwnProperty.call(body, 'result') ? body.result : null;
}

/**
 * Reproduces line_integration.py's load_subscriptions() + the check inside
 * start.py's delete_spot() (start.py:3212-3226): is any enabled LINE
 * subscription registered for this spot (by name or by nickname)?
 *
 * Mirrors the Python code's own fail-open behavior EXACTLY: start.py:3213's
 * `try: ... except Exception: pass` means an Upstash outage or parse error
 * silently SKIPS this check rather than blocking the delete (comment at
 * start.py:3225-3226, "Upstash接続失敗時は安全側に倒してスキップ" -- the
 * project's own stated choice, not something this port should "improve" on
 * by making it fail-closed instead). Returns false (no block) on any
 * failure or when Upstash is not configured.
 */
export async function isSpotLineSubscribed(env, name) {
  if (!upstashConfigured(env)) return false;
  try {
    const raw = await upstashGetRaw(env, LINE_SUBSCRIPTIONS_KEY);
    if (!raw) return false;
    const subs = typeof raw === 'string' ? JSON.parse(raw) : raw;
    for (const sub of Object.values(subs || {})) {
      if (!sub || !sub.notify_enabled) continue;
      const registered = Array.isArray(sub.spots) ? sub.spots : [];
      const nicknames = sub.spot_nicknames && typeof sub.spot_nicknames === 'object'
        ? Object.values(sub.spot_nicknames)
        : [];
      if (registered.includes(name) || nicknames.includes(name)) {
        return true;
      }
    }
    return false;
  } catch (_err) {
    return false;
  }
}

/**
 * gzip+base64 decode, mirroring start.py's _redis_blob_decode()
 * (start.py:3306-3315) exactly, including its backward-compat fallback:
 * if the value doesn't decode as gzip+base64 (pre-2026-09-10 records, saved
 * as a plain uncompressed CSV string), return it unchanged.
 */
async function decodeRecordsBlob(raw) {
  try {
    const binary = atob(raw);
    const bytes = new Uint8Array(binary.length);
    for (let i = 0; i < binary.length; i++) bytes[i] = binary.charCodeAt(i);
    const ds = new DecompressionStream('gzip');
    const stream = new Blob([bytes]).stream().pipeThrough(ds);
    const decompressed = await new Response(stream).arrayBuffer();
    return new TextDecoder('utf-8').decode(decompressed);
  } catch (_err) {
    return raw;
  }
}

/**
 * Reproduces the records-existence check inside start.py's delete_spot()
 * (start.py:3203-3208): does hoshiba_records.csv (as restored from Redis,
 * start.py:3354-3383's _records_redis_restore(), the AUTHORITATIVE copy
 * since the 2026-08-04 fix noted at start.py:3321-3324 -- Render's local
 * disk copy is secondary/ephemeral) contain a row for this spot name?
 *
 * Unlike isSpotLineSubscribed() above, this does NOT swallow errors: in
 * start.py, the records check (start.py:3206-3208) has no try/except of
 * its own, so a failure there propagates to delete_spot()'s outer
 * try/except (start.py:3157-3158) and returns HTTP 500 -- i.e. the
 * ORIGINAL behavior is fail-CLOSED for this specific check (an
 * infrastructure error blocks the delete, rather than silently allowing
 * it). This function reproduces that by letting its caller's exception
 * handling decide what happens on failure; do not wrap this call in a
 * try/catch that swallows errors.
 *
 * Returns null (not an error) when Redis has no records key at all --
 * start.py's own _load_records() treats "no Redis data" as "zero
 * records", not a failure (start.py:4162-4172 falls through to an empty
 * DataFrame when both the local file and Redis are empty).
 */
export async function recordsCsvTextOrNull(env) {
  if (!upstashConfigured(env)) {
    // start.py's _obs_redis_get returns None when Upstash env vars are
    // unset (start.py:4622-4623), which _load_records() also treats as
    // "no records" rather than an error -- mirrored here the same way.
    return null;
  }
  const raw = await upstashGetRaw(env, RECORDS_CSV_KEY);
  if (!raw || typeof raw !== 'string') return null;
  return decodeRecordsBlob(raw);
}

// RECORD_COLUMNS, start.py:3276-3277: "name" is column INDEX 1 (second
// column, "date" is first) -- NOT column 0. Confirmed by direct read of
// start.py; do not assume "name" is first without checking this constant
// again if RECORD_COLUMNS is ever reordered.
const RECORDS_NAME_COLUMN_INDEX = 1;

/**
 * Minimal RFC4180-style CSV line splitter: handles double-quoted fields
 * with embedded commas and "" escaped quotes, which is what pandas'
 * to_csv() produces for any field containing a comma, quote or newline
 * (e.g. a stop_cause or correction_reason value, in principle -- those
 * are drawn from fixed Japanese phrase lists with no commas today, but
 * this parser does not rely on that staying true).
 */
function parseCsvLine(line) {
  const fields = [];
  let field = '';
  let inQuotes = false;
  for (let i = 0; i < line.length; i++) {
    const ch = line[i];
    if (inQuotes) {
      if (ch === '"') {
        if (line[i + 1] === '"') {
          field += '"';
          i++;
        } else {
          inQuotes = false;
        }
      } else {
        field += ch;
      }
    } else if (ch === '"' && field === '') {
      inQuotes = true;
    } else if (ch === ',') {
      fields.push(field);
      field = '';
    } else {
      field += ch;
    }
  }
  fields.push(field);
  return fields;
}

/**
 * Checks whether `name` appears in the "name" column (RECORD_COLUMNS
 * index 1, start.py:3276-3277 -- "date" is index 0) of any data row in
 * `csvText`.
 */
export function recordsCsvContainsSpot(csvText, name) {
  const lines = csvText.split(/\r\n|\n/);
  // lines[0] is the header row.
  for (let i = 1; i < lines.length; i++) {
    const line = lines[i];
    if (!line) continue;
    const fields = parseCsvLine(line);
    if (fields[RECORDS_NAME_COLUMN_INDEX] === name) return true;
  }
  return false;
}
