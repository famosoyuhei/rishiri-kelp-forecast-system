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

// Every Upstash call in this file is bounded. /delete performs three of them
// between its write-pause gate and its D1 DELETE; without a limit, a stalled
// read could keep an already-dispatched delete alive long after a rollback
// snapshot had been accepted as converged. A timeout throws, which callers
// already treat as fail-closed.
const UPSTASH_TIMEOUT_MS = 5000;

async function upstashGetRaw(env, key, { timeoutMs = UPSTASH_TIMEOUT_MS } = {}) {
  const url = String(env.UPSTASH_REDIS_REST_URL).replace(/\/+$/, '');
  const init = { headers: { Authorization: `Bearer ${env.UPSTASH_REDIS_REST_TOKEN}` } };
  let timer;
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
    // 2026-12-21 fix (Astraレビュー・修正2): Upstash's REST API always
    // returns a `result` field -- `{"result": null}` is its OWN, legitimate
    // representation of "key does not exist" (confirmed against Upstash's
    // documented REST contract; it never omits the field for a missing
    // key). The PREVIOUS version of this line collapsed that genuine
    // `result: null` and a `result` field that is MISSING ENTIRELY (a
    // malformed/unexpected response shape -- not real Upstash behavior, but
    // also not something a caller should silently treat as "key not
    // found") into the exact same JS `null`, so no caller could ever tell
    // the two apart. A response with no `result` field at all now THROWS
    // here instead, so it propagates as a genuine failure (functions using
    // this -- isSpotLineSubscribed(), recordsCsvTextOrThrow() via
    // decodeRecordsBlob(), readForecastCutoverCache() -- all fail-closed or
    // report an error reason on it). An explicit `result: null` still
    // returns `null`, unchanged from before.
    if (!body || typeof body !== 'object' || !Object.prototype.hasOwnProperty.call(body, 'result')) {
      throw new Error(`Upstash GET ${key} -> malformed response (missing "result" field)`);
    }
    return body.result;
  } finally {
    if (timer) clearTimeout(timer);
  }
}

/**
 * Reproduces line_integration.py's load_subscriptions() + the check inside
 * start.py's delete_spot() (start.py:3212-3226): is any enabled LINE
 * subscription registered for this spot (by name or by nickname)?
 *
 * 2026-12-21 fix (Astraレビュー・ブロッカー②に向けた任意修正、ユーザー
 * 指示により今回同時実施): start.py:3213's own `try: ... except Exception:
 * pass` (comment at start.py:3225-3226, "Upstash接続失敗時は安全側に倒し
 * てスキップ") deliberately fails OPEN -- an Upstash outage or parse error
 * silently SKIPS this check rather than blocking the delete. The PREVIOUS
 * version of this function mirrored that exactly. This fix DELIBERATELY
 * DIVERGES from that documented Render-side design, at the user's explicit
 * request: a fetch or JSON-parse failure here now THROWS instead of
 * swallowing the error, so functions/delete.js's outer catch blocks the
 * delete (HTTP 500) rather than silently letting it proceed as if no LINE
 * subscription existed. `upstashConfigured(env)` being false is still NOT
 * an error on its own (same as before) -- that is an intentional "Upstash
 * not registered for this Pages deployment yet" state, not a runtime
 * failure, and this check alone does not require Upstash to be configured
 * (unlike recordsCsvTextOrThrow(), which does). Only a GENUINE failure
 * while actually talking to a configured Upstash -- a non-2xx response, a
 * missing `result` field (now thrown by upstashGetRaw() itself), a
 * line_subscriptions value that is not valid JSON, or (2026-12-21修正2)
 * a value that decodes to something other than a plain object (a bare
 * string/number/array/boolean, OR a "double-JSON-encoded" value: the
 * stored value was itself a JSON string containing ANOTHER JSON string,
 * so after this function's one JSON.parse() the result is still a string,
 * not the expected dict) or whose `spots`/`spot_nicknames` field is
 * present but has the wrong type -- now blocks the delete. `raw === null`
 * is Upstash's OWN legitimate "key does not exist" representation (see
 * upstashGetRaw()'s updated docstring) and is NOT an error: it still means
 * "no subscriptions recorded", not "subscribed".
 *
 * PREVIOUSLY, a malformed (non-array) `sub.spots` was silently coerced to
 * an empty array (`Array.isArray(sub.spots) ? sub.spots : []`), which
 * quietly treated "this subscription's spots field is corrupted" the same
 * as "this subscription has no spots" -- exactly backwards for corrupted
 * data, which should block the delete (fail-closed), not silently let it
 * through. `spot_nicknames` is hardened the same way, for consistency.
 *
 * (2026-12-21, 再々レビュー修正2) Further hardened per follow-up instruction:
 * - A registrant VALUE that is not an object at all (a bare string, number,
 *   or array) now THROWS instead of being silently `continue`'d past.
 * - Each ELEMENT of `sub.spots` (not just the array itself) must be a
 *   string, or this throws.
 * - Each VALUE of `sub.spot_nicknames` (not just the object itself) must be
 *   a string, or this throws.
 *
 * (2026-12-23, 再確認対応) Two further gaps closed:
 * - `sub === null`/`undefined` is NO LONGER tolerated as a benign "no
 *   entry". Checked directly against the real writer code
 *   (line_integration.py): every registrant entry is created by
 *   upsert_subscription() (line_integration.py:274-292), which always
 *   builds a full dict (`source_id`, `source_type`, `spots: []`,
 *   `areas: []`, `notify_enabled: True`, timestamps) on first write and
 *   only ever `.update()`s it afterwards -- no code path in
 *   line_integration.py ever assigns `None`/`null` to an entry, and there
 *   is no "unsubscribe"/delete-entry function at all (disabling just sets
 *   `notify_enabled: False` via upsert_subscription, keeping the dict).
 *   So a `null` registrant is not a shape this system's own writers ever
 *   produce. It is also not a shape Render's own reference read handles
 *   gracefully: start.py's delete_spot() (start.py:3279-3280) does
 *   `sub.get('notify_enabled')` with NO null-guard at all, so a `null`
 *   entry there would raise `AttributeError`, caught by the surrounding
 *   bare `except Exception: pass` (start.py:3287-3289) -- which silently
 *   disables the WHOLE LINE-subscription check for every registrant on
 *   that delete request, not just a "skip this one corrupted entry"
 *   outcome. Since `null` is illegitimate on both sides and the closest
 *   thing to a "spec" for it (Render's behavior) is itself a known
 *   fail-open bug this file's design intentionally diverges from (see
 *   this function's main docstring above), a `null`/`undefined` registrant
 *   now throws here, the same as any other wrong-shaped value.
 * - The `spots`/`spot_nicknames` element-type checks used to run AFTER
 *   `if (!sub.notify_enabled) continue;`, so a DISABLED (or never-enabled,
 *   i.e. `notify_enabled` missing) registrant's corrupted inner data was
 *   silently skipped rather than rejected -- the data was validated only
 *   for registrants that happened to also be enabled. These checks now run
 *   unconditionally for every well-formed registrant object. The
 *   notify_enabled gate itself is UNCHANGED in effect: a disabled
 *   registrant still never blocks a delete (start.py:3280's own
 *   `if not sub.get('notify_enabled'): continue` has the identical
 *   semantics) -- what changed is only that corrupted data no longer slips
 *   through unflagged just because the registrant that held it happened to
 *   be disabled.
 */
export async function isSpotLineSubscribed(env, name) {
  if (!upstashConfigured(env)) return false;
  const raw = await upstashGetRaw(env, LINE_SUBSCRIPTIONS_KEY);
  // raw === null is Upstash's own legitimate representation of "key does
  // not exist" -- a genuinely missing "result" field is now caught earlier,
  // inside upstashGetRaw() itself, as a malformed response, and throws there.
  if (raw === null) return false;

  const subs = typeof raw === 'string' ? JSON.parse(raw) : raw;
  if (!subs || typeof subs !== 'object' || Array.isArray(subs)) {
    throw new Error(
      `line_subscriptions value did not decode to an object (got ${Array.isArray(subs) ? 'array' : typeof subs})`,
    );
  }

  for (const sub of Object.values(subs)) {
    if (sub === null || sub === undefined || typeof sub !== 'object' || Array.isArray(sub)) {
      throw new Error(
        `line_subscriptions registrant value is not an object (got ${
          sub === null ? 'null' : sub === undefined ? 'undefined' : Array.isArray(sub) ? 'array' : typeof sub
        })`,
      );
    }
    if (sub.spots !== undefined && sub.spots !== null && !Array.isArray(sub.spots)) {
      throw new Error(`line_subscriptions entry's "spots" field is not an array (got ${typeof sub.spots})`);
    }
    if (Array.isArray(sub.spots)) {
      for (const spot of sub.spots) {
        if (typeof spot !== 'string') {
          throw new Error(`line_subscriptions entry's "spots" array contains a non-string element (got ${typeof spot})`);
        }
      }
    }
    if (
      sub.spot_nicknames !== undefined
      && sub.spot_nicknames !== null
      && (typeof sub.spot_nicknames !== 'object' || Array.isArray(sub.spot_nicknames))
    ) {
      throw new Error(`line_subscriptions entry's "spot_nicknames" field is not an object (got ${typeof sub.spot_nicknames})`);
    }
    if (sub.spot_nicknames && typeof sub.spot_nicknames === 'object') {
      for (const nickname of Object.values(sub.spot_nicknames)) {
        if (typeof nickname !== 'string') {
          throw new Error(`line_subscriptions entry's "spot_nicknames" object contains a non-string value (got ${typeof nickname})`);
        }
      }
    }
    // Disabled/never-enabled registrants never block a delete (unchanged
    // spec, start.py:3280) -- but this decision is made only AFTER the
    // type checks above have already run, so corrupted data on a disabled
    // registrant is still rejected instead of silently skipped.
    if (!sub.notify_enabled) continue;
    const registered = Array.isArray(sub.spots) ? sub.spots : [];
    const nicknames = sub.spot_nicknames && typeof sub.spot_nicknames === 'object'
      ? Object.values(sub.spot_nicknames)
      : [];
    if (registered.includes(name) || nicknames.includes(name)) {
      return true;
    }
  }
  return false;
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
 * A gzip-decompress failure AFTER a successful JSON-unwrap is still
 * CONSIDERED for the known pre-2026-09-10 legacy uncompressed format
 * (matching _redis_blob_decode()'s own fallback intent) -- that is a real,
 * documented historical format for the JSON-wrapped shape. It is no longer
 * returned as-is unconditionally: it must first pass
 * validateLegacyRecordsCsv() below, which checks the exact RECORD_COLUMNS
 * header and every data row's column count, and throws otherwise. A string
 * that merely fails to gzip-decompress is not automatically real CSV -- it
 * could just as easily be corrupted or truncated gzip data, which must NOT
 * be silently treated as "confirmed records text" (see
 * validateLegacyRecordsCsv()'s own docstring for the exact failure mode this
 * closes). There is no equivalent "uncompressed but still a bare blob"
 * legacy format, so a decode failure in the raw-blob branch is not given
 * this plaintext fallback at all -- it throws instead.
 *
 * (2026-12-21, 再レビュー修正1) validateLegacyRecordsCsv() is NOT limited to
 * this gzip-decompress-FAILURE fallback path: decodeRecordsBlob() below
 * applies it to every successful decode outcome -- the JSON-wrapped
 * gzip-SUCCESS path and the raw (non-JSON-wrapped) blob's gzip-SUCCESS path
 * included, not only this plaintext-fallback case. A value that
 * successfully gzip-decompresses is still only CSV-shaped bytes, not yet
 * confirmed to actually BE the RECORD_COLUMNS records CSV; a successful
 * decompression that happens to produce a wrong header, a row with the
 * wrong column count, or an empty string must fail the same way a failed
 * decompression does, not be trusted unconditionally just because
 * decompression itself did not error. Only a value that actually decodes to
 * something AND structurally looks like real records CSV, from any of the
 * three successful-decode paths, is trusted as real records data.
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

// RECORD_COLUMNS, start.py:3339-3340's exact 9-column header, in order.
// "name" is index 1 ("date" is index 0) -- confirmed by direct read of
// start.py; matches RECORDS_NAME_COLUMN_INDEX below.
const RECORD_COLUMNS = [
  'date', 'name', 'result', 'stop_cause', 'did_dry',
  'collection_time', 'recorded_at', 'correction_count', 'correction_reason',
];

// RECORD_COLUMNS, start.py:3276-3277: "name" is column INDEX 1 (second
// column, "date" is first) -- NOT column 0. Confirmed by direct read of
// start.py; do not assume "name" is first without checking this constant
// again if RECORD_COLUMNS is ever reordered. Moved above
// validateLegacyRecordsCsv() (2026-12-21再々レビュー) so that function can
// also reference it directly for the empty-name check below, instead of
// only recordsCsvContainsSpot() further down the file.
const RECORDS_NAME_COLUMN_INDEX = 1;

/**
 * Validates that `text` -- the result of ANY successful decode of the
 * stored hoshiba_records.csv blob, whether that decode was a plaintext
 * legacy (pre-2026-09-10, uncompressed) fallback or an actual gzip
 * decompression that completed without error -- is structurally a real
 * RECORD_COLUMNS records CSV: an exact RECORD_COLUMNS header row, followed
 * by zero or more data rows each having exactly RECORD_COLUMNS.length
 * fields. Returns `text` unchanged on success; THROWS on any structural
 * problem -- empty string, missing/wrong header, or any data row with the
 * wrong column count.
 *
 * 2026-12-21 fix (Astraレビュー・ブロッカー①): decodeRecordsBlob()'s
 * gzip-decompress-failure fallback used to return the un-gzipped text
 * AS-IS, with no validation at all, as "legacy plain CSV". That meant ANY
 * string that merely failed to gzip-decompress -- including genuinely
 * corrupted or truncated gzip data that is not valid CSV at all -- was
 * silently trusted as confirmed records text. Garbage text is very
 * unlikely to contain any `H_xxxx_xxxx` row, so recordsCsvContainsSpot()
 * would then report "no record found for this spot" and let a delete
 * through -- exactly backwards for corrupted data, which should block the
 * delete (fail-closed), not permit it. This validator was introduced to
 * require that fallback value to pass before being trusted.
 *
 * 2026-12-21 再レビュー修正1: that first fix left validateLegacyRecordsCsv()
 * applied ONLY to the gzip-decompress-FAILURE fallback -- a value that
 * successfully gzip-decompressed (in either decodeRecordsBlob() branch,
 * JSON-wrapped or raw) was still returned unconditionally, with no
 * structural check of its own, simply because decompression itself did not
 * throw. That is the same class of bug the first fix closed, just gated on
 * decompression succeeding instead of failing: a successfully decompressed
 * but structurally wrong CSV (bad header, a row with the wrong column
 * count, or an empty string) was trusted as confirmed records text with no
 * check at all. decodeRecordsBlob() below now calls this validator on
 * EVERY successful decode outcome, gzip-success included, so this
 * function's name ("legacy") now describes its original motivating case,
 * not the limit of where it applies: any text that does not pass this
 * check throws and propagates to functions/delete.js's outer catch (HTTP
 * 500), blocking the delete, no matter which decode path produced it.
 *
 * A CSV with only the header row (zero data rows) is explicitly VALID --
 * it means "the records file exists but has zero entries", not
 * "corrupted" -- per this fix's completion requirement ("正常なヘッダー
 * だけのCSVは記録0件として許可").
 *
 * 2026-12-21 再々レビュー修正1: a data row with exactly RECORD_COLUMNS.length
 * fields but an EMPTY "name" column (RECORDS_NAME_COLUMN_INDEX) is now also
 * rejected. The previous version only checked the field COUNT, so a row
 * like `2026-01-01,,success,...` (right number of commas, but the name
 * field itself blank) passed validation -- recordsCsvContainsSpot() would
 * then simply never match it against any real spot name (an empty string
 * is never a valid `H_xxxx_xxxx` name), silently treating a row that is
 * arguably still corrupted data as if it just belonged to no one in
 * particular. Also newly enforced: parseCsvRows()'s own malformed-quoting
 * detection (an invalid character right after a closing quote, or an
 * unterminated quoted field) now propagates as a thrown error from this
 * function too, since parseCsvRows() itself throws on those cases.
 *
 * 2026-12-23 fix (N1): a data row whose "name" column is not EMPTY but is
 * WHITESPACE-ONLY (e.g. `"   "`) used to pass this check, since the
 * previous version only tested `=== ''`. A real `H_xxxx_xxxx`/`A_.../
 * R_...` spot name is never whitespace, so this is just as corrupted as an
 * empty name and is now rejected the same way (`.trim() === ''`).
 *
 * 2026-12-22 fix (embedded-newline bug): previously this function split
 * `text` into "lines" with `text.split(/\r\n|\n/)` BEFORE parsing each line
 * -- which incorrectly treated a literal newline INSIDE a quoted field
 * (e.g. a `collection_time` value, which start.py's add_record() accepts
 * with no restriction on its characters -- see parseCsvRows()'s docstring
 * for the full chain of evidence) as a row boundary, corrupting that row
 * and the one after it. Now uses parseCsvRows() below, which tokenizes the
 * whole text in one pass and only treats a newline as a row boundary when
 * it is OUTSIDE an open quoted field.
 */
function validateLegacyRecordsCsv(text) {
  if (typeof text !== 'string' || text.length === 0) {
    throw new Error('records CSV text is empty');
  }
  const rows = parseCsvRows(text);
  const header = rows[0] || [];
  const headerValid = header.length === RECORD_COLUMNS.length
    && RECORD_COLUMNS.every((col, i) => header[i] === col);
  if (!headerValid) {
    throw new Error(`records CSV header does not match RECORD_COLUMNS (got: ${JSON.stringify(header)})`);
  }
  for (let i = 1; i < rows.length; i++) {
    const fields = rows[i];
    if (fields.length === 1 && fields[0] === '') continue; // blank line, see parseCsvRows()
    if (fields.length !== RECORD_COLUMNS.length) {
      throw new Error(`records CSV row ${i} has ${fields.length} fields, expected ${RECORD_COLUMNS.length}`);
    }
    if (fields[RECORDS_NAME_COLUMN_INDEX].trim() === '') {
      throw new Error(`records CSV row ${i} has an empty or whitespace-only spot name (column ${RECORDS_NAME_COLUMN_INDEX})`);
    }
  }
  return text;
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
    let decoded;
    try {
      decoded = await decodeBase64Gzip(unwrapped);
    } catch (_err) {
      // Pre-2026-09-10 records were saved uncompressed -- still json.dumps()-
      // wrapped, since they also went through _obs_redis_set(), just not
      // gzip-compressed. Matches _redis_blob_decode()'s own fallback intent.
      // (2026-12-21, blocker ①) This plaintext fallback candidate is NOT
      // returned directly: it falls through to the shared
      // validateLegacyRecordsCsv() call below, same as the gzip-SUCCESS
      // case just above it -- a gzip failure alone no longer buys an
      // unvalidated free pass.
      decoded = unwrapped;
    }
    // (2026-12-21, 再レビュー修正1) validateLegacyRecordsCsv() used to be
    // applied ONLY in the gzip-decompress-FAILURE branch above, not here on
    // the gzip-decompress-SUCCESS path. That left a gap: a successfully
    // decompressed blob whose CSV structure was wrong (bad header, a row
    // with the wrong column count, or an empty string) was previously
    // trusted unconditionally, with no structural check at all, simply
    // because gzip decompression itself did not error. Applying the same
    // validator to BOTH outcomes closes that gap -- every successfully
    // decoded JSON-wrapped value, gzip or plaintext, must now actually look
    // like real RECORD_COLUMNS CSV before it is trusted.
    return validateLegacyRecordsCsv(decoded);
  }

  // Not JSON-wrapped at all: treat as a RAW base64+gzip blob (requirement:
  // support both storage shapes). Unlike the JSON-wrapped branch above,
  // there is no known legacy "uncompressed raw blob" format to fall back
  // to, so a decode failure here is genuinely undecodable and must throw.
  let decodedRaw;
  try {
    decodedRaw = await decodeBase64Gzip(raw);
  } catch (_err) {
    throw new Error('records blob is neither a JSON-wrapped string nor a decodable raw base64+gzip blob');
  }
  // (2026-12-21, 再レビュー修正1) Same gap as above, for the raw-blob
  // branch: a successfully gzip-decompressed raw blob used to be returned
  // as-is with no structural validation at all. Now subject to the same
  // validateLegacyRecordsCsv() check as every other successful-decode path.
  return validateLegacyRecordsCsv(decodedRaw);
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

/**
 * Minimal RFC4180-style CSV tokenizer: handles double-quoted fields with
 * embedded commas, "" escaped quotes, AND embedded newlines, which is what
 * pandas' to_csv() produces for any field containing a comma, quote or
 * newline (e.g. a stop_cause or correction_reason value, in principle --
 * those are drawn from fixed Japanese phrase lists with no commas today,
 * but this parser does not rely on that staying true -- and, confirmed
 * directly against start.py, `collection_time` in particular: start.py's
 * add_record() (start.py:4247) reads `collection_time` straight from the
 * request body with no restriction on its characters).
 *
 * Returns an array of rows, each row an array of field strings. Unlike a
 * naive "split the whole text on \n, then parse each resulting line"
 * design, a newline is only treated as a ROW boundary when it occurs
 * OUTSIDE an open quoted field -- a newline INSIDE a quoted field stays
 * part of that field's value, exactly as RFC4180 (and pandas' own CSV
 * writer/reader) intend.
 *
 * 2026-12-22 fix (embedded-newline bug, found by Astra/Codex review):
 * the PREVIOUS design (two functions: this file's old parseCsvLine(),
 * fed one "line" at a time by validateLegacyRecordsCsv() and
 * recordsCsvContainsSpot() each independently calling
 * `text.split(/\r\n|\n/)` BEFORE any CSV-aware parsing) was wrong for any
 * field that legitimately contains an embedded newline. Confirmed
 * directly against start.py: `_records_redis_save()` (start.py:3396)
 * persists records via `df.to_csv(index=False)`, and pandas' default CSV
 * quoting (QUOTE_MINIMAL) correctly wraps a field containing a literal
 * newline in quotes -- producing a valid, RFC4180-correct multi-line
 * quoted field in the real stored CSV whenever a `collection_time` value
 * (or, in principle, any other field) contains one.
 *
 * Splitting on raw newlines BEFORE parsing cuts such a field's physical
 * line in half: the first half looks to a per-line parser like an
 * unterminated quoted field -- which this file's parseCsvLine() (per its
 * own 再々レビュー修正1 hardening, see below) now correctly THROWS on.
 * Since validateLegacyRecordsCsv() validates the ENTIRE records file
 * before recordsCsvContainsSpot() ever checks the one specific spot being
 * deleted, a single such record ANYWHERE in the whole records file would
 * make every D1-mode /delete request return 500, for every spot, not just
 * the one with the odd record -- a correctness regression introduced by
 * the 再々レビュー修正1 "unterminated quote" check interacting with this
 * pre-existing line-splitting design. This function (parseCsvRows)
 * replaces that two-step (split-then-parse) design with a single pass
 * over the WHOLE text, so an embedded newline inside a quoted field is
 * correctly kept as part of that field's value instead of being
 * mistaken for a row boundary.
 *
 * Malformed-quoting detection (carried over from the old parseCsvLine(),
 * 2026-12-21 再々レビュー修正1): the PREVIOUS-PREVIOUS version silently
 * tolerated two malformed-quoting shapes instead of rejecting them -- a
 * closing quote not immediately followed by a comma or row boundary
 * (e.g. `"foo"bar,next`), and an unterminated quoted field (e.g.
 * `a,"never closed`). Both still THROW here, propagating up through
 * validateLegacyRecordsCsv() to functions/delete.js's outer catch (HTTP
 * 500), the same as a wrong header or wrong column count already does.
 *
 * A row consisting of exactly one empty-string field (`['']`) represents
 * a blank physical line (whether at the very end of the text, from a
 * single trailing newline, or anywhere in the middle) -- callers below
 * explicitly skip such rows, reproducing the old per-line design's
 * `if (!line) continue;` tolerance exactly.
 */
function parseCsvRows(text) {
  const rows = [];
  let fields = [];
  let field = '';
  let inQuotes = false;
  // True for the one iteration right after a quoted field's closing quote,
  // before the next character is consumed -- used to detect "closing quote
  // immediately followed by something other than a comma or row boundary".
  let justClosedQuote = false;

  const endField = () => {
    fields.push(field);
    field = '';
  };
  const endRow = () => {
    endField();
    rows.push(fields);
    fields = [];
  };

  for (let i = 0; i < text.length; i++) {
    const ch = text[i];
    if (inQuotes) {
      if (ch === '"') {
        if (text[i + 1] === '"') {
          field += '"';
          i++;
        } else {
          inQuotes = false;
          justClosedQuote = true;
        }
      } else {
        // A literal newline here is part of the quoted field's VALUE, not a
        // row boundary -- this is the entire point of this function.
        field += ch;
      }
      continue;
    }
    if (justClosedQuote) {
      justClosedQuote = false;
      if (ch === ',') {
        endField();
        continue;
      }
      if (ch === '\n') {
        endRow();
        continue;
      }
      if (ch === '\r') {
        if (text[i + 1] === '\n') i++;
        endRow();
        continue;
      }
      throw new Error(
        `records CSV row has an invalid character immediately after a closing quote (got ${JSON.stringify(ch)})`,
      );
    }
    if (ch === '"' && field === '') {
      inQuotes = true;
      continue;
    }
    if (ch === '"') {
      // 2026-12-23 fix (N1): a bare, unescaped double-quote appearing
      // anywhere in a field OTHER than its very first character (e.g.
      // `B"X`) is malformed RFC4180 -- a field that legitimately contains a
      // quote must be fully quoted from its first character (`"B""X"`),
      // with the inner quote doubled, exactly as pandas' to_csv() always
      // writes it. The PREVIOUS version had no check here at all: this
      // branch simply fell through to the final `field += ch` below and
      // silently kept the stray quote as a literal character, which let a
      // corrupted/truncated-quoting row through unflagged instead of being
      // rejected the same way the already-handled malformed-quoting shapes
      // (stray char after a closing quote, unterminated quote) are.
      throw new Error(
        `records CSV row has a stray double-quote in the middle of an unquoted field (got ${JSON.stringify(field)} before it)`,
      );
    }
    if (ch === ',') {
      endField();
      continue;
    }
    if (ch === '\n') {
      endRow();
      continue;
    }
    if (ch === '\r') {
      if (text[i + 1] === '\n') i++;
      endRow();
      continue;
    }
    field += ch;
  }
  if (inQuotes) {
    throw new Error('records CSV row has an unterminated quoted field (missing closing quote)');
  }
  // Emit the final row only if something was accumulated since the last row
  // boundary (a non-empty field buffer, or at least one field already
  // pushed via a comma) -- this is what makes a single trailing newline at
  // end-of-text NOT produce one bogus extra empty row, matching the
  // previous per-line design's tolerance of exactly one trailing blank
  // line from a final newline.
  if (field !== '' || fields.length > 0) {
    endRow();
  }
  return rows;
}

/**
 * Checks whether `name` appears in the "name" column (RECORD_COLUMNS
 * index 1, start.py:3276-3277 -- "date" is index 0) of any data row in
 * `csvText`.
 */
export function recordsCsvContainsSpot(csvText, name) {
  const rows = parseCsvRows(csvText);
  // rows[0] is the header row.
  for (let i = 1; i < rows.length; i++) {
    const fields = rows[i];
    if (fields.length === 1 && fields[0] === '') continue; // blank line, see parseCsvRows()
    if (fields[RECORDS_NAME_COLUMN_INDEX] === name) return true;
  }
  return false;
}

// ── 2026-12-25 (P0-1, Astra必須残条件対応): writing a drying record
// directly to Upstash, bypassing Render's own CSV-based /record handler --
// functions/record.js's fallback path for the one case Render's own
// hoshiba_spots.csv-based existence check gets wrong (a spot that exists in
// D1 but has not yet been synced to the CSV by the manual export procedure,
// docs/cloudflare_slice2_d1_spots_setup.md §6). start.py:3342-3345. ──
export const VALID_RESULTS = ['完全乾燥', '概ね乾燥', '半乾燥', 'ほぼ乾燥なし'];
export const VALID_STOP_CAUSES = [
  '雨が降った', '霧が出た・昆布が湿り戻った', '飛散リスク・強風', '曇り続きで乾かなかった', '天候以外',
];
export const VALID_CORRECTION_REASONS = ['記録の誤り（日付・干場の選択ミス）', '判断が変わった（再評価）', 'その他'];

/**
 * `datetime.now(jst).strftime("%Y-%m-%dT%H:%M:%S+09:00")` (start.py:4285-4287),
 * ported directly rather than via Intl/timezone APIs: JST has no DST and a
 * fixed +9h UTC offset, so adding 9h to the current UTC instant and reading
 * its UTC fields back out is exact.
 */
function nowJstIso() {
  const jst = new Date(Date.now() + 9 * 60 * 60 * 1000);
  const pad = (n) => String(n).padStart(2, '0');
  return `${jst.getUTCFullYear()}-${pad(jst.getUTCMonth() + 1)}-${pad(jst.getUTCDate())}`
    + `T${pad(jst.getUTCHours())}:${pad(jst.getUTCMinutes())}:${pad(jst.getUTCSeconds())}+09:00`;
}

// ── 2026-12-26 (P0-1フォローアップ, Astra再レビュー2026-12-23対応):
// upsertRecordAndPersist()'s FIRST implementation (2026-12-25) read the
// WHOLE hoshiba_records:csv blob, modified one row in memory, and wrote
// the whole blob back -- the exact same key Render's own _records_redis_
// save() (start.py:3398+) also unconditionally overwrites in full on every
// /record call, from whatever Render's own ephemeral local-disk CSV holds.
// Reproduced two real data-loss races against that implementation (see the
// commit this comment was added in, and scripts/test_pages_functions_
// record_overlay.mjs's reproduction tests):
//
//   1. Render's full-overwrite clobber: Render boots with disk CSV [B].
//      Pages writes spot C's record directly to Upstash -> Upstash becomes
//      [B, C]. Render later handles an unrelated /record for B (its own
//      disk CSV still only knows about B), and _records_redis_save() does
//      a FULL save of Render's own [B] back to Upstash -- wiping out C,
//      which had already returned success to its caller. Render's code is
//      out of scope (no Python changes), and there is no flag or API this
//      Pages Function can use to make Render's own full-overwrite "merge"
//      instead of replace -- so the only robust fix available here is to
//      make sure Render's writes and this fallback's writes NEVER target
//      the same key in the first place.
//   2. Lost update between two concurrent Pages-direct writes: both
//      requests read the same starting blob, each appends its own row in
//      memory, and whichever write lands second overwrites the first --
//      the first spot's successfully-acknowledged record is gone.
//
// Fix: this fallback now writes to its OWN Redis key, a HASH
// (RECORDS_FALLBACK_OVERLAY_KEY), never to hoshiba_records:csv itself.
//   - Fixes race 1 completely: Render has no knowledge of this key's
//     existence and never reads or writes it, so Render's full-overwrite
//     of hoshiba_records:csv can never touch anything stored here, no
//     matter the timing. This is a STRUCTURAL fix (physically separate
//     keys), not a smaller race window.
//   - Fixes race 2 completely for the reported scenario (two DIFFERENT
//     spots' records lost): each write is a single atomic HSET to its own
//     hash FIELD (`${name}|${date}`), not a read-modify-write of a shared
//     blob -- two concurrent HSETs to different fields cannot race each
//     other at all. A genuine double-write to the IDENTICAL (name, date)
//     field still has one simply overwrite the other, but that is
//     ordinary last-write-wins semantics for one primary key, not loss of
//     an unrelated record -- which is what was actually reproduced.
//
// Trade-off accepted and documented (not a regression -- the previous
// implementation already had the accepted _record_forecast_feedback() gap
// below; this adds one more of the same kind): records written through
// this fallback live ONLY in this overlay key until a human-run
// reconciliation merges them into hoshiba_records.csv proper:
// scripts/merge_records_overlay.mjs, built on ./records_overlay.js.
// Until then, Pages-side readers MUST consult this overlay in addition to
// Render: functions/delete.js (overlayContainsSpot()), functions/record/
// [[path]].js and functions/api/records/recent.js do. Code running inside
// Render (its own /delete, forecast-accuracy feedback) does not see these
// records until they are merged.
const RECORDS_FALLBACK_OVERLAY_KEY = 'hoshiba_records:d1_fallback_overlay';
// Entries leave the overlay only by being moved here (merged into Render's
// CSV, superseded by it, or removed by an admin), so the original row --
// including recorded_at/correction_count, which Render's /record cannot take
// over -- stays recoverable.
const RECORDS_FALLBACK_ARCHIVE_KEY = 'hoshiba_records:d1_fallback_overlay:archive';
const RECORDS_FALLBACK_OVERLAY_TTL_SECONDS = 365 * 24 * 3600;

function overlayFieldKey(name, date) {
  return `${name}|${date}`;
}

/**
 * Runs a full Upstash REST `/pipeline` request (one or more commands,
 * executed in order) and returns each command's own `result` as an array
 * in the same order. Generalizes the previous (removed) single-SET-only
 * upstashSetRecordsCsv() helper, since overlaySetField() below needs two
 * commands (HSET + EXPIRE) in one request. THROWS on any transport,
 * HTTP-status, or per-command error -- callers decide what fail-closed
 * means for them (functions/record.js wraps upsertRecordAndPersist() in
 * try/catch and returns 500, same as before this change).
 */
async function upstashPipeline(env, commands) {
  if (!upstashConfigured(env)) {
    throw new Error('Upstash is not configured (UPSTASH_REDIS_REST_URL / UPSTASH_REDIS_REST_TOKEN)');
  }
  const url = String(env.UPSTASH_REDIS_REST_URL).replace(/\/+$/, '');
  const resp = await fetch(`${url}/pipeline`, {
    method: 'POST',
    headers: {
      Authorization: `Bearer ${env.UPSTASH_REDIS_REST_TOKEN}`,
      'Content-Type': 'application/json',
    },
    body: JSON.stringify(commands),
    signal: AbortSignal.timeout(UPSTASH_TIMEOUT_MS),
  });
  const commandNames = commands.map((c) => c[0]).join(',');
  if (!resp.ok) {
    throw new Error(`Upstash pipeline (${commandNames}) -> HTTP ${resp.status}`);
  }
  const results = await resp.json();
  if (!Array.isArray(results) || results.length !== commands.length || results.some((r) => !r || r.error)) {
    throw new Error(`Upstash pipeline (${commandNames}) failed (got: ${JSON.stringify(results)})`);
  }
  return results.map((r) => r.result);
}

/**
 * Every record ever written through the Pages-direct fallback, regardless
 * of whether Render's own hoshiba_records.csv / the hoshiba_records:csv
 * Upstash key has caught up with them (it may never, without a human-run
 * reconciliation -- see the file-level comment above). Returns plain row
 * objects, never a CSV string -- nothing else needs to round-trip this
 * through CSV syntax.
 *
 * HGETALL on a missing/empty hash key is Upstash's own legitimate
 * representation of "nothing here yet" (same contract as upstashGetRaw()'s
 * `result: null` for a missing string key) -- treated as "no fallback
 * records", not an error, since an empty overlay is the expected common
 * case (most spots never go through this fallback). UNVERIFIED IN THIS
 * TASK (no live Upstash access from this environment): Upstash's REST API
 * is expected to return HGETALL as a flat `[field1, value1, field2,
 * value2, ...]` array (the raw RESP multi-bulk shape), per its documented
 * REST command contract, not a JSON object -- confirm this against the
 * Preview environment before relying on it in production (see the PR
 * body / verification checklist). A single field that fails to JSON.parse
 * is skipped rather than failing the whole read, so one corrupted overlay
 * entry cannot hide every other spot's fallback records. Callers that must
 * not miss corrupted entries use readOverlayEntries() instead.
 */
export async function readRecordsFallbackOverlay(env) {
  return (await readOverlayEntries(env)).map((entry) => entry.row).filter(Boolean);
}

function parseOverlayRow(raw) {
  try {
    const row = JSON.parse(raw);
    return row && typeof row === 'object' && !Array.isArray(row) ? row : null;
  } catch (_err) {
    return null;
  }
}

/**
 * Every overlay entry as `{ field, raw, row }`; `row` is null when the stored
 * value is not a JSON object. `raw` is what archiveOverlayEntry() compares
 * against. A reply that is not the flat HGETALL array THROWS: treating an
 * unexpected shape as "no records" would let /delete through.
 */
export async function readOverlayEntries(env) {
  const [flat] = await upstashPipeline(env, [['HGETALL', RECORDS_FALLBACK_OVERLAY_KEY]]);
  if (flat === null) return [];
  if (!Array.isArray(flat)) {
    throw new Error(`unexpected HGETALL reply for the records overlay (got ${typeof flat})`);
  }
  const entries = [];
  for (let i = 0; i + 1 < flat.length; i += 2) {
    entries.push({ field: flat[i], raw: flat[i + 1], row: parseOverlayRow(flat[i + 1]) });
  }
  return entries;
}

/** One overlay entry, or null when there is none. Same shape as above. */
export async function readOverlayEntry(env, name, date) {
  const field = overlayFieldKey(name, date);
  const [raw] = await upstashPipeline(env, [['HGET', RECORDS_FALLBACK_OVERLAY_KEY, field]]);
  return raw === null ? null : { field, raw, row: parseOverlayRow(raw) };
}

// Compare-and-move, atomic on the Redis server: if the entry was rewritten
// after the caller read it, nothing happens and the newer value stays.
const ARCHIVE_ENTRY_LUA = "if redis.call('HGET', KEYS[1], ARGV[1]) ~= ARGV[2] then return 0 end "
  + "redis.call('HSET', KEYS[2], ARGV[1], ARGV[2]) "
  + "redis.call('HDEL', KEYS[1], ARGV[1]) return 1";

/**
 * Moves one entry (as read above) from the overlay to the archive. Returns
 * false if it had changed meanwhile. The archive has no TTL.
 */
export async function archiveOverlayEntry(env, { field, raw }) {
  const [moved] = await upstashPipeline(env, [
    ['EVAL', ARCHIVE_ENTRY_LUA, '2', RECORDS_FALLBACK_OVERLAY_KEY, RECORDS_FALLBACK_ARCHIVE_KEY, field, raw],
  ]);
  return Number(moved) === 1;
}

// ── Per-spot lock ──
//
// /delete checks "no records" and then deletes; /record checks "the spot
// exists" and then saves. Interleaved, both can succeed and leave a record
// without a spot. Two corrections of one record can likewise both read the
// same correction_count. Each of these holds this lock for its duration.
//
// The lock is NOT what prevents orphan records: it can expire, fail to be
// taken, or be released while Render is still saving, and Render and LINE never
// take it. The deleted-spot mark below does that. The lock keeps correction
// counts right and keeps two /delete calls for one spot apart.
//
// The TTL only matters if a holder dies: it exceeds D1_WRITE_DEADLINE_MS plus
// D1's 30 s query limit (functions/_shared/d1.js). Requests sent directly to
// Render do not take the lock.
const SPOT_LOCK_TTL_SECONDS = 120;
const SPOT_LOCK_WAIT_MS = 5000;
const SPOT_LOCK_RETRY_MS = 150;
const RELEASE_LOCK_LUA = "if redis.call('GET', KEYS[1]) == ARGV[1] then return redis.call('DEL', KEYS[1]) end return 0";

/**
 * Waits up to 5 s for the lock on `name`. Returns `{ release }`, or null if
 * someone else still holds it. THROWS if Upstash cannot be reached.
 * release() never throws; an unreleased lock expires on its own.
 */
export async function acquireSpotLock(env, name) {
  const key = `lock:spot:${name}`;
  const token = crypto.randomUUID();
  const giveUpAt = Date.now() + SPOT_LOCK_WAIT_MS;
  for (;;) {
    // eslint-disable-next-line no-await-in-loop
    const [reply] = await upstashPipeline(env, [['SET', key, token, 'NX', 'EX', String(SPOT_LOCK_TTL_SECONDS)]]);
    if (reply === 'OK') {
      return {
        async release() {
          try {
            await upstashPipeline(env, [['EVAL', RELEASE_LOCK_LUA, '1', key, token]]);
          } catch (err) {
            console.log(`[spot-lock] release failed, will expire: ${err}`);
          }
        },
      };
    }
    if (Date.now() >= giveUpAt) return null;
    // eslint-disable-next-line no-await-in-loop
    await new Promise((resolve) => { setTimeout(resolve, SPOT_LOCK_RETRY_MS * (0.5 + Math.random())); });
  }
}

export function spotBusyResponse() {
  return new Response(
    JSON.stringify({
      status: 'error',
      message: 'この干場は別の操作を処理中です。少し待ってからもう一度お試しください。',
      restriction_type: 'spot_busy',
    }),
    { status: 409, headers: { 'Content-Type': 'application/json' } },
  );
}

// ── Deleted-spot marks ──
//
// Hash of spots deleted from D1: name -> `<ms>:<uuid>`. start.py uses the same
// key (_DELETED_SPOTS_KEY).
//
//   /delete:      set the mark, THEN look for records, then delete from D1.
//   every save:   store the record only if the spot is not marked, as one
//                 atomic step (Pages overlay below; start.py for Render, LINE).
//
// Redis orders the two: a record saved before the mark is seen by /delete, a
// record saved after it is refused. No timing, lock or lost connection can
// leave a record without a spot.
//
// A mark outlives its /delete (that is its purpose) and is removed when the
// spot is added again. If a /delete neither finished nor cleaned up, the mark
// is stale; reconcileDeletedMark() removes it once no D1 write can be pending.
const DELETED_SPOTS_KEY = 'spots:d1_deleted';
const MARK_SETTLED_MS = SPOT_LOCK_TTL_SECONDS * 1000;
const CLEAR_MARK_LUA = "if redis.call('HGET', KEYS[1], ARGV[1]) == ARGV[2] then return redis.call('HDEL', KEYS[1], ARGV[1]) end return 0";
const SAVE_OVERLAY_LUA = "if redis.call('HEXISTS', KEYS[2], ARGV[4]) == 1 then return 0 end "
  + "redis.call('HSET', KEYS[1], ARGV[1], ARGV[2]) redis.call('EXPIRE', KEYS[1], ARGV[3]) return 1";

/** Marks the spot and returns the mark. Throws, leaving no mark if possible. */
export async function markSpotDeleted(env, name) {
  const mark = `${Date.now()}:${crypto.randomUUID()}`;
  try {
    await upstashPipeline(env, [['HSET', DELETED_SPOTS_KEY, name, mark]]);
  } catch (err) {
    await clearDeletedMark(env, name, mark).catch(() => {});
    throw err;
  }
  return mark;
}

export async function readDeletedMark(env, name) {
  const [mark] = await upstashPipeline(env, [['HGET', DELETED_SPOTS_KEY, name]]);
  return mark;
}

/** Removes exactly this mark; a newer one set by another /delete stays. */
export async function clearDeletedMark(env, name, mark) {
  await upstashPipeline(env, [['EVAL', CLEAR_MARK_LUA, '1', DELETED_SPOTS_KEY, name, mark]]);
}

/**
 * For a spot whose record was refused although D1 listed it. Returns
 * 'none' (not marked), 'busy' (a /delete may still be running), 'deleted', or
 * 'cleared' (the mark was stale and is gone). `spotExists` must query D1 anew:
 * its answer counts only because the mark is already old when it is asked.
 */
export async function reconcileDeletedMark(env, name, spotExists) {
  const mark = await readDeletedMark(env, name);
  if (!mark) return 'none';
  if (!(Date.now() - parseInt(mark, 10) > MARK_SETTLED_MS)) return 'busy';
  if (!(await spotExists())) return 'deleted';
  await clearDeletedMark(env, name, mark);
  return 'cleared';
}

export function overlayConfigured(env) {
  return upstashConfigured(env);
}

/**
 * Whether `name` has any record in the fallback overlay -- the overlay
 * counterpart of recordsCsvContainsSpot() above. functions/delete.js's
 * 制限1 check (start.py's "乾燥記録がある" block reason) must consult both
 * this AND the main CSV, or a spot whose only record lives in the
 * overlay could be deleted despite having a record (see the file-level
 * comment above for why the overlay exists as a separate key at all).
 */
export async function overlayContainsSpot(env, name) {
  // Decided from the field name (`name|date`), not the value, so an entry
  // whose value is corrupted still counts as a record.
  const entries = await readOverlayEntries(env);
  return entries.some((entry) => entry.field.startsWith(`${name}|`));
}

async function overlaySetField(env, name, date, row) {
  const [saved] = await upstashPipeline(env, [[
    'EVAL', SAVE_OVERLAY_LUA, '2', RECORDS_FALLBACK_OVERLAY_KEY, DELETED_SPOTS_KEY,
    overlayFieldKey(name, date), JSON.stringify(row), String(RECORDS_FALLBACK_OVERLAY_TTL_SECONDS), name,
  ]]);
  return Number(saved) === 1;
}

/**
 * Upserts one drying record into the fallback overlay (NOT into
 * hoshiba_records.csv itself -- see the file-level 2026-12-26 comment
 * above for why), reproducing add_record()'s update-or-append logic
 * (start.py:4289-4323), INCLUDING the same-looking quirk at
 * start.py:4313 where a brand-new record's `correction_reason` is always
 * written as empty regardless of what the request supplied (only an
 * UPDATE of an existing record applies `correction_reason` from the
 * request) -- ported as-is, not "fixed", same as functions/add.js's
 * documented treatment of generate_spot_name()'s own pre-existing quirk.
 * "Existing" here means "already in the overlay" -- correct, because this
 * function only ever runs for a spot Render's own CSV does not yet know
 * about, so hoshiba_records.csv itself cannot possibly already hold a row
 * for it either.
 *
 * Caller's responsibility (functions/record.js): validate `name`/`date`/
 * `result` presence, the protected-spot check, and that `result`/
 * `stop_cause`/`correction_reason` are each in their VALID_* list above --
 * this function assumes all of that already passed, mirroring exactly
 * where those checks sit relative to the existence check in start.py's own
 * add_record() (the VALID_* checks, lines 4276-4283, run AFTER the
 * existence check this whole P0-1 fix is about, lines 4265-4274 -- so by
 * the time functions/record.js's fallback decides to call this function at
 * all, Render itself never reached its own VALID_* checks for this
 * request, and this function must perform them itself to not accept data
 * Render would have rejected).
 *
 * NOT replicated here (documented, accepted gap -- same precedent as
 * functions/delete.js's KML/JS-sync gap, docs/cloudflare_slice2_d1_spots_setup.md
 * §5 "KML再生成について"): start.py's `_record_forecast_feedback()`
 * (start.py:4331, forecast-accuracy auto-feedback bookkeeping) is NOT
 * called from this path. This function only ever runs as
 * functions/record.js's narrow fallback (D1 confirms the spot exists, but
 * Render's own CSV-based check rejected the request anyway because the
 * spot has not yet been synced to the CSV) -- the common case (a spot
 * already present in both D1 and the CSV) is still handled by Render
 * itself, feedback bookkeeping included.
 *
 * THROWS on any failure (Upstash read or write) -- functions/record.js
 * wraps this in try/catch and returns 500, matching the
 * "検証不能時はfail-closed" requirement for this whole fix.
 *
 * Returns `{ message, redisPersisted: true }` on success (`redisPersisted`
 * is always true here since this function throws instead of returning
 * false on a failed persist, unlike start.py's own `redis_persisted` field
 * which can legitimately be `false` after a logged, swallowed retry
 * failure -- this function has no such local-disk fallback to fall back
 * to, so a failed persist is a hard failure, not a soft one).
 */
export async function upsertRecordAndPersist(env, { name, date, result, stop_cause, did_dry, collection_time, correction_reason }) {
  const overlay = await readRecordsFallbackOverlay(env);
  const existing = overlay.find((row) => row.name === name && row.date === date);

  const didDryValue = did_dry === true ? true : did_dry === false ? false : (did_dry ?? null);
  let message;
  let row;

  if (existing) {
    const currentCount = Number(existing.correction_count) || 0;
    row = {
      date, name, result, stop_cause: stop_cause ?? null, did_dry: didDryValue,
      collection_time: collection_time ?? null, recorded_at: nowJstIso(),
      correction_count: currentCount + 1, correction_reason: correction_reason ?? null,
    };
    message = `記録が更新されました: ${name} (${date}) - ${result}`;
  } else {
    // start.py:4304-4314: correction_reason is always empty for a brand-new
    // record -- see this function's docstring.
    row = {
      date, name, result, stop_cause: stop_cause ?? null, did_dry: didDryValue,
      collection_time: collection_time ?? null, recorded_at: nowJstIso(),
      correction_count: 0, correction_reason: null,
    };
    message = `記録が追加されました: ${name} (${date}) - ${result}`;
  }

  if (!(await overlaySetField(env, name, date, row))) return { refused: true };

  return { message, redisPersisted: true };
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
