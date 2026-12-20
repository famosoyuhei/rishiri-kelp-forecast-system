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
  // and recordsCsvTextOrThrow() below call this with no third argument, so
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
 * Decodes the raw string value Upstash GET returns for hoshiba_records:csv
 * into CSV text, or THROWS if the value cannot be confidently interpreted.
 *
 * 2026-12-20 fix: start.py's _obs_redis_set() (start.py:4674-4691) ALWAYS
 * calls json.dumps(data) before SET, even when `data` is already a string
 * (the gzip+base64 blob _redis_blob_encode() produces for this key). So the
 * value actually held at this Redis key is a JSON-ENCODED STRING -- e.g.
 * the literal bytes `"H4sI...=="`, quotes included -- not the bare base64
 * text. start.py's own read side, _obs_redis_get() (start.py:4656-4669),
 * does `json.loads(result)` BEFORE handing the value to
 * _redis_blob_decode() (start.py:3306-3315) -- confirmed at the call site
 * in _records_redis_restore(): `raw = _obs_redis_get(...)` then
 * `csv_str = _redis_blob_decode(raw)`, i.e. the JSON-unwrap already
 * happened, so _redis_blob_decode() only ever sees the bare base64 string.
 *
 * The PREVIOUS version of this function skipped that JSON-unwrap step and
 * called atob() directly on the raw (still JSON-quoted) Upstash value. That
 * is not valid base64, atob() threw, and the old catch block silently
 * treated the quoted blob as "legacy uncompressed plain-text CSV" (this
 * function's own back-compat fallback for pre-2026-09-10 data) -- which
 * obviously contains no `H_xxxx_xxxx` rows, so recordsCsvContainsSpot()
 * always returned false regardless of whether the spot actually had
 * records. PR #40 (2026-12-14) investigated this exact claim and concluded
 * "does not reproduce", but that verification fed this function a BARE
 * (un-json.dumps'd) blob, which is not what Render actually stores; see
 * scripts/test_pages_functions_delete_records_fix.mjs's
 * test_1_reproduces_against_real_stored_format, which reproduces the bug
 * against the real format and was confirmed failing against the unfixed
 * version of this function before this fix was written.
 *
 * Unlike the old version, a JSON-unwrap failure here is NOT silently treated
 * as "legacy plain CSV" against the quoted garbage -- it is instead retried
 * as a RAW (not JSON-wrapped) base64+gzip blob, per this fix's requirement
 * that both storage shapes be supported (JSON-string-wrapped, Render's
 * actual current format, and a bare/raw blob, for any writer that stores
 * the value without _obs_redis_set()'s json.dumps() wrapping). If that raw
 * attempt also fails to decode, this throws, so that
 * recordsCsvTextOrThrow()'s caller (functions/delete.js, which does not wrap
 * this call in its own try/catch by design) fails CLOSED: the delete is
 * blocked with a 500, not silently allowed.
 *
 * A gzip-decompress failure AFTER a successful JSON-unwrap is still treated
 * as the known pre-2026-09-10 legacy uncompressed format and returned
 * as-is (matching _redis_blob_decode()'s own fallback exactly) -- that is a
 * real, documented historical format for the JSON-wrapped shape. There is
 * no equivalent "uncompressed but still a bare blob" legacy format, so a
 * decode failure in the raw-blob branch is NOT given the same plain-text
 * fallback -- it throws instead, consistent with this fix's broader
 * fail-closed direction (2026-12-20, second pass): only a value that
 * actually decodes to something, by one of the two supported shapes, is
 * trusted as real records data.
 */
async function decodeBase64Gzip(base64Text) {
  const binary = atob(base64Text);
  const bytes = new Uint8Array(binary.length);
  for (let i = 0; i < binary.length; i++) bytes[i] = binary.charCodeAt(i);
  const ds = new DecompressionStream('gzip');
  const stream = new Blob([bytes]).stream().pipeThrough(ds);
  const decompressed = await new Response(stream).arrayBuffer();
  return new TextDecoder('utf-8').decode(decompressed);
}

async function decodeRecordsBlob(raw) {
  let unwrapped;
  let isJsonWrapped = true;
  try {
    unwrapped = JSON.parse(raw);
  } catch (_err) {
    isJsonWrapped = false;
  }

  if (isJsonWrapped) {
    if (typeof unwrapped !== 'string') {
      throw new Error(`records blob JSON did not decode to a string (got ${typeof unwrapped})`);
    }
    try {
      return await decodeBase64Gzip(unwrapped);
    } catch (_err) {
      // Pre-2026-09-10 records were saved uncompressed -- still json.dumps()-
      // wrapped, since they also went through _obs_redis_set(), just not
      // gzip-compressed. Matches _redis_blob_decode()'s own fallback exactly:
      // this is a known legacy format, not a failure.
      return unwrapped;
    }
  }

  // Not JSON-wrapped at all: treat as a RAW base64+gzip blob (requirement:
  // support both storage shapes). Unlike the JSON-wrapped branch above,
  // there is no known legacy "uncompressed raw blob" format to fall back
  // to, so a decode failure here is genuinely undecodable and must throw.
  try {
    return await decodeBase64Gzip(raw);
  } catch (_err) {
    throw new Error('records blob is neither a JSON-wrapped string nor a decodable raw base64+gzip blob');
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
 * Returns the decoded CSV text on success. THROWS in every other case --
 * including when the records key does not exist at all (GET result ===
 * null) -- so the only way functions/delete.js's records check can
 * conclude "no records" is by actually decoding CSV text and finding no
 * matching row in it (recordsCsvContainsSpot() below), never by trusting
 * an absent/unreadable Redis value as a stand-in for "confirmed zero
 * records".
 *
 * 2026-12-20 fix (first pass): previously returned null as a CONFIRMED
 * "no records" signal when Upstash GET genuinely returned result === null,
 * reasoning that start.py's own _load_records() treats "no Redis data" as
 * "zero records" (start.py:4162-4172, empty DataFrame fallback). That
 * reasoning does not hold for this Worker: unlike start.py, which falls
 * back to a local on-disk CSV copy whenever Redis is unreachable or empty
 * and can independently corroborate "truly zero records", this Worker has
 * no such fallback and cannot distinguish "the key was never written"
 * from "the key existed and was lost/misread". Treating a bare null as
 * confirmation was therefore too permissive for this fail-closed design,
 * so every uncertain case -- not configured, decode failure, non-string
 * value, AND a missing key -- now throws and propagates to
 * functions/delete.js's outer catch (500), blocking the delete. The
 * delete is allowed to proceed only when this function returns actual CSV
 * text and recordsCsvContainsSpot() finds no row for the spot in it.
 */
export async function recordsCsvTextOrThrow(env) {
  if (!upstashConfigured(env)) {
    throw new Error('Upstash is not configured; cannot confirm whether this spot has drying records');
  }
  const raw = await upstashGetRaw(env, RECORDS_CSV_KEY);
  if (raw === null) {
    throw new Error('records key does not exist in Upstash; cannot confirm whether this spot has drying records');
  }
  if (typeof raw !== 'string') {
    throw new Error(`unexpected records value type from Upstash: ${typeof raw}`);
  }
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
