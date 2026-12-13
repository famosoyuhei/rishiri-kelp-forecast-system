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

async function upstashGetRaw(env, key, { timeoutMs } = {}) {
  const url = String(env.UPSTASH_REDIS_REST_URL).replace(/\/+$/, '');
  const init = { headers: { Authorization: `Bearer ${env.UPSTASH_REDIS_REST_TOKEN}` } };
  let timer;
  // timeoutMs is optional and defaults to unset (no AbortController, same
  // behavior as before this parameter existed) -- isSpotLineSubscribed()
  // and recordsCsvTextOrNull() below call this with no third argument, so
  // this change is a pure addition for readForecastCutoverCache()'s benefit
  // (Cloudflare Slice 3), not a behavior change for the existing callers.
  if (timeoutMs) {
    const controller = new AbortController();
    init.signal = controller.signal;
    timer = setTimeout(() => controller.abort(), timeoutMs);
  }
  try {
    const resp = await fetch(`${url}/get/${encodeURIComponent(key)}`, init);
    if (!resp.ok) {
      throw new Error(`Upstash GET ${key} -> HTTP ${resp.status}`);
    }
    const body = await resp.json();
    return body && Object.prototype.hasOwnProperty.call(body, 'result') ? body.result : null;
  } finally {
    if (timer) clearTimeout(timer);
  }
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

// ── Cloudflare Slice 3 (docs/cloudflare_slice3_forecast_setup.md §1-§3) ──
//
// Reads start.py's forecast cutover cache entry for one spot:
// key `fc2:forecast:{spot_name}` (start.py's _FC_KEY_PREFIX = 'fc2:',
// start.py:4546, + `_read_forecast_cutover_cache()`'s own
// f'forecast:{spot_name}' at start.py:1293).
//
// Encoding: start.py's _fc_redis_set() (start.py:4572-4611) stores
// `json.dumps(data)` -- a single JSON-encoded string -- as the Redis value,
// via Upstash's command-array POST. _fc_redis_get() (start.py:4549-4569)
// GETs it back and does exactly one `json.loads(result)`. This is NOT
// gzip+base64 like hoshiba_records:csv (decodeRecordsBlob() above) -- do
// not apply that decoding here. This function does the same single
// JSON.parse() on upstashGetRaw()'s raw string result.
const FORECAST_KEY_PREFIX = 'fc2:forecast:';

// Matches start.py's _fc_redis_get() timeout=2 (start.py:4560) -- the
// Workers read-side should fail no more slowly than the Render path it is
// meant to replace, since any failure here falls through to a SEPARATE live
// Render request (proxyToRender()), not a second local retry.
const FORECAST_READ_TIMEOUT_MS = 2000;

/**
 * Reproduces start.py's _read_forecast_cutover_cache() (start.py:1261-1312)
 * read-and-validate logic: Upstash not configured / empty name / network
 * error or timeout / missing key / undecodable JSON / not an object /
 * status !== 'success' are all treated as "no usable cache entry" (never
 * throws), matching that function's own "any problem -> None, caller falls
 * through to live computation" contract. The `reason` field mirrors (but
 * does not need to byte-for-byte match) that function's own log reasons,
 * for functions/api/forecast.js's console.log() fallback diagnostics.
 *
 * Returns { hit: true, data } on a genuine, well-formed cache hit, or
 * { hit: false, reason } otherwise. Deliberately returns no `detail`/stack
 * text for the 'error' case -- only this static reason tag -- so a caller
 * logging the reason can never accidentally leak part of a URL, token, or
 * other value a thrown error's message might contain.
 */
export async function readForecastCutoverCache(env, name) {
  if (!upstashConfigured(env)) {
    return { hit: false, reason: 'upstash_not_configured' };
  }
  if (!name) {
    return { hit: false, reason: 'empty_spot_name' };
  }
  try {
    const raw = await upstashGetRaw(env, `${FORECAST_KEY_PREFIX}${name}`, { timeoutMs: FORECAST_READ_TIMEOUT_MS });
    if (raw == null) {
      return { hit: false, reason: 'no_cache_entry' };
    }
    const parsed = typeof raw === 'string' ? JSON.parse(raw) : raw;
    if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) {
      return { hit: false, reason: 'malformed_not_an_object' };
    }
    if (parsed.status !== 'success') {
      return { hit: false, reason: 'malformed_non_success_status' };
    }
    return { hit: true, data: parsed };
  } catch (_err) {
    // Covers: upstashGetRaw() throwing on a non-2xx response, a network
    // failure, the AbortController firing on timeout, and JSON.parse()
    // throwing on undecodable content -- all become the same generic
    // 'error' reason, matching start.py's own reader collapsing its
    // analogous cases to 'error'/'redis_exception' (start.py:1294-1296).
    return { hit: false, reason: 'error' };
  }
}
