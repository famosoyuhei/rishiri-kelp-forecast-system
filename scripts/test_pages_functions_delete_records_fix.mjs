// Reproduction + regression test for the D1-mode /delete records-check bug
// reported 2026-12-20 (and misdiagnosed as "does not reproduce" in PR #40):
// the records check in functions/_shared/redis.js's decodeRecordsBlob()
// never actually matched Render's real Upstash storage format, so it
// silently let through deletes of spots that genuinely have dry records.
//
// Root cause (confirmed directly against start.py, not assumed):
//   - start.py's _obs_redis_set() (start.py:4674-4691) ALWAYS calls
//     json.dumps(data) before SET, even when `data` is already a string
//     (the gzip+base64 blob _redis_blob_encode() produces for
//     _RECORDS_REDIS_KEY = 'hoshiba_records:csv'). So the value actually
//     held at that Redis key is a JSON-ENCODED STRING -- e.g. the literal
//     bytes `"H4sI...=="`, quotes included -- not the bare base64 text.
//   - start.py's own read side, _obs_redis_get() (start.py:4656-4669), does
//     `json.loads(result)` BEFORE handing the value to _redis_blob_decode()
//     (confirmed at the call site in _records_redis_restore(),
//     start.py:4208-ish / ~3410: `raw = _obs_redis_get(...)` then
//     `csv_str = _redis_blob_decode(raw)` -- the JSON-unwrap already
//     happened inside _obs_redis_get, so _redis_blob_decode() only ever
//     sees the bare base64 string on the Python side).
//   - The OLD functions/_shared/redis.js decodeRecordsBlob() skipped this
//     JSON-unwrap step entirely and called atob() directly on the raw
//     Upstash value -- i.e. on a string starting and ending with `"`. That
//     is not valid base64, atob() throws, and the old catch block
//     swallowed the error and returned the quoted JSON string UNCHANGED,
//     treating it as "legacy uncompressed plain-text CSV" (the function's
//     own documented back-compat fallback for pre-2026-09-10 data). That
//     quoted gzip garbage obviously contains no `H_xxxx_xxxx` rows, so
//     recordsCsvContainsSpot() always returned false -- the records check
//     never once blocked a delete for ANY spot, regardless of whether it
//     actually had dry records.
//   - PR #40 (2026-12-14) investigated this exact claim and concluded "does
//     not reproduce" -- but that verification fed decodeRecordsBlob() a
//     BARE (un-json.dumps'd) blob, which is not what Render actually
//     stores. test_1_reproduces_against_real_stored_format below proves
//     the bug against the REAL format and is run first, against the
//     UNFIXED code, specifically to confirm it fails before any fix is
//     applied (do not skip this step -- it is the only thing that
//     distinguishes this report from PR #40's).
//
// Second pass (same day, 2026-12-20): hardened further per follow-up
// instruction --
//   - A missing records key (Upstash GET result === null) is now ALSO
//     fail-closed (blocks the delete), not treated as confirmed "zero
//     records". This Worker has no local-disk fallback to independently
//     corroborate an absent key the way start.py's _load_records() can, so
//     an absent/unreadable key no longer counts as proof of "no records" --
//     only an actually-decoded CSV with no matching row does.
//   - decodeRecordsBlob() now supports BOTH storage shapes: the
//     JSON-string-wrapped format (Render's actual current format, used by
//     test_1 above) and a RAW (bare, not JSON-wrapped) base64+gzip blob
//     (test_5/test_6 below), per this fix's requirement 1. A value that is
//     neither still throws (fail-closed).
//
// Third pass (2026-12-21, Astraレビュー・ブロッカー①修正): the gzip-
// decompress-failure fallback inside decodeRecordsBlob() used to return the
// un-gzipped text AS-IS, unvalidated, as "legacy plain CSV" -- so ANY string
// that merely failed to gzip-decompress (corrupted/truncated gzip bytes
// included) was silently trusted as confirmed records text. Since garbage
// text rarely contains an `H_xxxx_xxxx` row, this let deletes through for
// spots whose records data had simply become corrupted -- backwards from
// fail-closed. functions/_shared/redis.js's validateLegacyRecordsCsv() now
// gates that fallback: it must see the exact RECORD_COLUMNS header (and
// every data row must have the right column count) before the text is
// trusted; otherwise it throws. test_7 through test_10 below cover this.
//
// Run: node scripts/test_pages_functions_delete_records_fix.mjs

import { deletedMarkCommand } from './fake_deleted_marks.mjs';
import assert from 'node:assert/strict';
import { onRequest as deleteOnRequest } from '../functions/delete.js';

let failures = 0;
let passed = 0;

function check(name, fn) {
  try {
    fn();
    console.log(`PASS: ${name}`);
    passed += 1;
  } catch (err) {
    console.error(`FAIL: ${name}`);
    console.error(err);
    failures += 1;
  }
}

async function withMockFetch(mock, fn) {
  const original = globalThis.fetch;
  globalThis.fetch = async (url, init) => mock(url, init);
  try {
    await fn();
  } finally {
    globalThis.fetch = original;
  }
}

function makeFakeD1(initialRows) {
  const rows = new Map(initialRows.map((r) => [r.name, { ...r }]));
  function statement(sql) {
    let boundArgs = [];
    const stmt = {
      bind(...args) { boundArgs = args; return stmt; },
      async first() {
        if (/SELECT .* FROM spots WHERE name = \?/.test(sql)) {
          const [name] = boundArgs;
          return rows.has(name) ? { ...rows.get(name) } : null;
        }
        throw new Error(`fake D1: unhandled .first() SQL: ${sql}`);
      },
      async run() {
        if (/DELETE FROM spots WHERE name = \?/.test(sql)) {
          const [name] = boundArgs;
          const existed = rows.delete(name);
          return { meta: { changes: existed ? 1 : 0 } };
        }
        throw new Error(`fake D1: unhandled .run() SQL: ${sql}`);
      },
    };
    return stmt;
  }
  return { prepare: statement, _rows: rows };
}

const SPOT = { name: 'H_1631_1434', lat: 45.1631035, lon: 141.1434784, town: '利尻町', district: '仙法志', buraku: '御崎' };

// The REAL value Upstash holds for hoshiba_records:csv when it contains one
// record for H_1631_1434: gzip+base64 of the CSV below, THEN json.dumps()'d
// by _obs_redis_set() -- i.e. JSON-string-wrapped, quotes and all. Computed
// directly from start.py's own _redis_blob_encode() + json.dumps(), not
// guessed (see this task's session for the exact Python commands run).
const REAL_STORED_RECORDS_VALUE =
  '"H4sIAFE7KGsC/1WKMQoCMRBF+z3LF5LdJYUn8BYhJFMEYkYmk8IDiI3XEKzsbTyNi9dwERvhVe+9FJRQw54g1HpRNOWDj6E3QsrJJzkicikUNXP1mr9nZEmUfNC1ifxa5F7/hFBoXIfRjG5jVix23rrJejtPM5b7ZTndXo/n+3wFVDrBuq0xgMHwAUX5DpuXAAAA"';

// "生blob形式" (raw/bare blob format) requirement: a base64+gzip blob
// stored WITHOUT the JSON-string wrapping _obs_redis_set() normally adds --
// i.e. no surrounding quotes. decodeRecordsBlob() must support this shape
// too (requirement 1), not just the JSON-wrapped shape above. Both blobs
// below are gzip+base64 of real CSV text, computed directly with Python
// (gzip.compress + base64.b64encode), not guessed.
//
// Contains a record for H_1631_1434 -> must block the delete.
const RAW_BLOB_WITH_RECORD =
  'H4sIAO48KGsC/1WKMQoCMRBF+z3LF5LdJYUn8BYhJFMEYkYmk8IDiI3XEKzsbTyNi9dwERvhVe+9FJRQw54g1HpRNOWDj6E3QsrJJzkicikUNXP1mr9nZEmUfNC1ifxa5F7/hFBoXIfRjG5jVix23rrJejtPM5b7ZTndXo/n+3wFVDrBuq0xgMHwAUX5DpuXAAAA';

// Contains a record for a DIFFERENT spot only (no H_1631_1434 row) -> the
// blob decodes successfully and confirms no record for OUR spot, so the
// delete must be allowed.
const RAW_BLOB_WITHOUT_OUR_RECORD =
  'H4sIAPY8KGsC/0tJLEnVyUvMTdUpSi0uzSnRKS7JL4hPTiwtTtVJyUyJTymq1EnOz8lJTS7JzM+LL8kEq0zOL0pJTYlPLAHKFRVB5ZLzS/NQBIpSE4vz87iMDIzMdA2AyFDHI94SCMCEztN1PU9bVzzZue95+1IdnZKi0lQdQzMrAwMdHQMdLgAQdFOylwAAAA==';

// ── Astraレビュー・ブロッカー①修正 (2026-12-21) fixtures ──
//
// A JSON-wrapped, base64-valid, but TRUNCATED/CORRUPT gzip stream: the
// first 15 bytes of a real gzip.compress() of a valid records CSV
// (computed directly with Python's gzip.compress + base64.b64encode in
// this task's session, then truncated and re-encoded -- not guessed).
// atob() succeeds (it is valid base64), but DecompressionStream('gzip')
// genuinely throws on the incomplete deflate stream (confirmed directly
// in this session with Node's own DecompressionStream before writing this
// fixture into the test). The resulting raw bytes, if trusted as plain-
// text CSV without validation, obviously do not match RECORD_COLUMNS --
// this is the exact "corrupted data treated as confirmed zero records"
// bug blocker ① targets.
const JSON_WRAPPED_BROKEN_GZIP = '"H4sIAHYkKWsC/1WKMQoC"';

// A JSON-wrapped EMPTY string. json.dumps('') is the literal two-character
// JSON string `""`. decodeBase64Gzip('') (atob('') succeeds, yielding 0
// bytes) throws when DecompressionStream tries to gzip-decompress an empty
// byte stream, so this also falls into the legacy-plaintext fallback --
// where validateLegacyRecordsCsv() must now explicitly reject an empty
// string rather than treating it as some kind of degenerate "valid" CSV.
const JSON_WRAPPED_EMPTY_STRING = '""';

// A JSON-wrapped string that is plain text with an invalid CSV structure
// (wrong header entirely) -- not base64 at all (comma/newline are not
// valid base64 characters, so atob() throws immediately, same as any
// other non-base64 legacy-plaintext fallback candidate). Exercises
// validateLegacyRecordsCsv()'s header-mismatch check specifically, as
// opposed to JSON_WRAPPED_BROKEN_GZIP's "binary noise" case above.
const JSON_WRAPPED_BAD_CSV_STRUCTURE =
  JSON.stringify('wrong_header,foo,bar\nnot,a,valid,row,at,all,here,too,many,columns');

// A JSON-wrapped, genuinely valid legacy (pre-2026-09-10, uncompressed)
// records CSV: the exact RECORD_COLUMNS header with zero data rows. Not
// base64 either (same reasoning as above), so it also goes through the
// legacy-plaintext fallback -- but this one must PASS validateLegacyRecordsCsv()
// and allow the delete, per this fix's explicit requirement that a
// header-only CSV counts as "confirmed zero records".
const JSON_WRAPPED_VALID_HEADER_ONLY_CSV = JSON.stringify(
  'date,name,result,stop_cause,did_dry,collection_time,recorded_at,correction_count,correction_reason\n',
);

// ── 再レビュー修正1 (2026-12-21) fixtures: validateLegacyRecordsCsv() is now
// applied to EVERY successful decode outcome, not only the gzip-FAILURE
// fallback (test_7/test_8/test_9 above all exercise decode-FAILURE cases).
// These three fixtures all decompress successfully via real gzip -- computed
// directly with Python's gzip.compress() + base64.b64encode(), then verified
// by actually running decodeBase64Gzip() against them with Node's own
// DecompressionStream in this task's session (not guessed) -- and prove the
// gzip-SUCCESS path is now validated too. ──

// (a) JSON-wrapped, valid gzip, decompresses successfully to CSV with the
// correct header but a data row with the WRONG column count ("too many
// columns" row). Must block the delete (500), not be trusted just because
// decompression itself did not throw.
const JSON_WRAPPED_VALID_GZIP_BAD_ROW_COUNT =
  '"H4sIAK4rKWsC/1VOQQoCMRC771sidPcg6At8gPdSpoMWdjsyM2Xd31tXQQwhhySQ5OSMmhaGsrXZYS6PSKkZI5ccs24gmWcmL1Kjl71JoplzTN4z1W9G0uqfoZxM6jCF6XgIYycu8dSxC6wRsRmwsWEM5xDwa14/RsDAT9cElRVr8TtWlXp7P2pLxb44vAD8iWekwwAAAA=="';

// (b) RAW (non-JSON-wrapped) blob, valid gzip, decompresses successfully but
// to a WRONG HEADER entirely ("wrong,header,here" -- a different
// malformation from (a), exercising the header check instead of the row
// check, and exercising the raw-blob branch instead of the JSON-wrapped
// branch, so both decodeRecordsBlob() branches' gzip-SUCCESS paths are
// covered). Must block the delete (500).
const RAW_VALID_GZIP_BAD_HEADER =
  'H4sIAK4rKWsC/ysvys9L18lITUxJLQJSRalciTpJOslcADWJl+kYAAAA';

// (c) JSON-wrapped, valid gzip of an EMPTY string -- decompresses
// successfully to "" (zero bytes), which validateLegacyRecordsCsv() must
// still reject as empty, not treat as some degenerate valid CSV.
const JSON_WRAPPED_VALID_GZIP_EMPTY_RESULT = '"H4sIAK4rKWsC/wMAAAAAAAAAAAA="';

// ── 再レビュー修正2 (2026-12-21) fixtures: isSpotLineSubscribed() hardening ──

// A line_subscriptions value whose decoded object has a subscription entry
// with `spots` as a STRING instead of an array -- must throw (and therefore
// block the delete, 500), not be silently coerced to an empty array.
const LINE_SPOTS_IS_A_STRING = JSON.stringify({
  user1: { notify_enabled: true, spots: 'H_1631_1434' },
});

// A "double-JSON-encoded" line_subscriptions value: the stored string is
// itself a JSON-encoded STRING containing another JSON string, so after
// isSpotLineSubscribed()'s one JSON.parse() the result is still a string
// (not the expected dict) -- must throw.
const LINE_DOUBLE_JSON_ENCODED = JSON.stringify(JSON.stringify({ user1: { notify_enabled: true, spots: [] } }));

// ── 再々レビュー修正2 (2026-12-21) fixtures: isSpotLineSubscribed() further
// hardening -- a registrant whose own value is not an object at all (not
// null/undefined, which is still tolerated as "no entry"), a `spots`
// array containing a non-string element, and a `spot_nicknames` object
// containing a non-string value. ──
const LINE_REGISTRANT_VALUE_WRONG_TYPE = JSON.stringify({ user1: 'not_an_object_at_all' });
const LINE_SPOTS_ARRAY_HAS_NON_STRING_ELEMENT = JSON.stringify({
  user1: { notify_enabled: true, spots: ['H_1631_1434', 42] },
});
const LINE_SPOT_NICKNAMES_HAS_NON_STRING_VALUE = JSON.stringify({
  user1: { notify_enabled: true, spots: [], spot_nicknames: { H_1631_1434: 42 } },
});

// ── 2026-12-23 (Item 2) fixtures ──
//
// A registrant value of literal `null`. Confirmed against line_integration.py:
// upsert_subscription() (line_integration.py:274-292) always creates a full
// dict on first write and only ever .update()s it -- no writer ever assigns
// None/null to an entry, so this is not a legitimate stored shape (see
// isSpotLineSubscribed()'s docstring for the full argument).
const LINE_REGISTRANT_VALUE_NULL = JSON.stringify({ user1: null });

// A registrant that is DISABLED (notify_enabled: false) but whose "spots"
// array still contains a non-string element. Before this fix, the type
// checks ran only AFTER the `if (!sub.notify_enabled) continue;` gate, so a
// disabled registrant's corrupted inner data was silently skipped rather
// than rejected -- this must now still throw.
const LINE_DISABLED_REGISTRANT_SPOTS_ELEMENT_NON_STRING = JSON.stringify({
  user1: { notify_enabled: false, spots: ['H_1631_1434', 42] },
});

// ── 再々レビュー修正1 (2026-12-21) fixtures: validateLegacyRecordsCsv()/
// parseCsvLine() further hardening -- an empty spot-name field, and
// malformed quoting (a closing quote immediately followed by an invalid
// character, and an unterminated quoted field). All three go through the
// legacy-plaintext fallback (none of these are valid base64, so
// decodeBase64Gzip() throws immediately and decodeRecordsBlob() falls
// through to the plaintext candidate, same as JSON_WRAPPED_BAD_CSV_STRUCTURE
// above). ──

// A data row with the correct column COUNT but an EMPTY name field (column
// index 1) -- must be rejected even though parseCsvLine() itself has
// nothing to complain about.
const JSON_WRAPPED_EMPTY_SPOT_NAME = JSON.stringify(
  'date,name,result,stop_cause,did_dry,collection_time,recorded_at,correction_count,correction_reason\n'
  + '2026-01-01,,success,,yes,10:00,2026-01-01T10:00,0,\n',
);

// A data row whose quoted "stop_cause" field (3rd column after date/name/
// result) is immediately followed by an invalid character instead of a
// comma: `"風が強い"X,...` -- must throw inside parseCsvLine(), not be
// silently tolerated by folding the stray "X" into the field's value.
const JSON_WRAPPED_INVALID_CHAR_AFTER_CLOSING_QUOTE = JSON.stringify(
  'date,name,result,stop_cause,did_dry,collection_time,recorded_at,correction_count,correction_reason\n'
  + '2026-01-01,H_1631_1434,stopped,"風が強い"X,no,,,0,\n',
);

// A data row with an unterminated quoted field (the "stop_cause" column
// opens a quote that never closes before the line ends) -- must throw
// inside parseCsvLine() rather than silently returning whatever text
// happened to accumulate.
const JSON_WRAPPED_UNTERMINATED_QUOTE = JSON.stringify(
  'date,name,result,stop_cause,did_dry,collection_time,recorded_at,correction_count,correction_reason\n'
  + '2026-01-01,H_1631_1434,stopped,"風が強くて止めた,no,,,0,\n',
);

// ── 2026-12-22 fixture (embedded-newline fix, found by Astra/Codex review
// of the PR that introduced JSON_WRAPPED_UNTERMINATED_QUOTE above): a
// record for an UNRELATED spot (H_9999_9999, not the H_1631_1434 being
// deleted) whose "collection_time" field is a PROPERLY quoted value that
// genuinely contains an embedded newline -- exactly what pandas'
// df.to_csv() produces for such a value (start.py's add_record(),
// start.py:4247, accepts collection_time from the request body with no
// restriction on its characters). Before the embedded-newline fix, the
// old split-the-whole-text-on-\n-first design would cut this quoted
// field's physical line in half mid-value, which parseCsvLine() (the old
// per-line parser) would then misreport as an unterminated quoted field --
// throwing and blocking EVERY D1-mode delete, not just one for this
// unrelated spot. This fixture is still valid (non-base64) JSON-wrapped
// plain text, so it goes through the same legacy-plaintext fallback path
// as JSON_WRAPPED_VALID_HEADER_ONLY_CSV above.
const JSON_WRAPPED_RECORD_WITH_EMBEDDED_NEWLINE_IN_COLLECTION_TIME = JSON.stringify(
  'date,name,result,stop_cause,did_dry,collection_time,recorded_at,correction_count,correction_reason\n'
  + '2026-01-01,H_9999_9999,success,,yes,"10:00\n追記あり",2026-01-01T10:00:00+09:00,0,\n',
);

// ── 2026-12-23 (N1 追加拒否) fixtures: two more malformed-CSV shapes that
// the PREVIOUS code (including this file's own round-2 malformed-quoting
// hardening) let through unflagged. Both are built, at test-run time, in
// all THREE storage shapes real Upstash data can take --
// (a) JSON-wrapped plaintext (the legacy, non-gzip fallback path),
// (b) JSON-wrapped gzip+base64 (Render's actual current format), and
// (c) raw/bare gzip+base64 (no JSON-string wrapping) --
// to directly verify, not just infer from shared code, that
// validateLegacyRecordsCsv() rejects them identically regardless of which
// decodeRecordsBlob() branch produced the text. gzip+base64 fixtures are
// computed with Node's own CompressionStream (gzipBase64() below), the
// exact inverse of the decodeBase64Gzip()/DecompressionStream pairing
// functions/_shared/redis.js itself uses -- not precomputed/guessed.

// (1) A bare, unescaped double-quote in the MIDDLE of an unquoted field
// (the "stop_cause" column: `B"X`) -- not at the field's first character,
// so it never opens real quoting; a real CSV writer would never emit this
// unquoted (a value containing `"` is always written fully quoted with the
// inner quote doubled, `"B""X"`). The PREVIOUS code (this session's own
// round-2 fix included) had no check for this shape at all and silently
// kept the stray `"` as a literal character.
const CSV_TEXT_BARE_QUOTE_MID_FIELD =
  'date,name,result,stop_cause,did_dry,collection_time,recorded_at,correction_count,correction_reason\n'
  + '2026-01-01,H_1631_1434,stopped,B"X,no,10:00,2026-01-01T10:00,0,\n';
const JSON_WRAPPED_BARE_QUOTE_MID_FIELD = JSON.stringify(CSV_TEXT_BARE_QUOTE_MID_FIELD);

// (2) A data row with the correct column count and a non-empty "name"
// field, but one that is WHITESPACE-ONLY (`   `) rather than truly empty.
// A real `H_xxxx_xxxx`/`A_.../R_...` spot name is never whitespace, so this
// is exactly as corrupted as JSON_WRAPPED_EMPTY_SPOT_NAME above -- but the
// PREVIOUS check (`=== ''`) did not catch it.
const CSV_TEXT_WHITESPACE_ONLY_SPOT_NAME =
  'date,name,result,stop_cause,did_dry,collection_time,recorded_at,correction_count,correction_reason\n'
  + '2026-01-01,   ,success,,yes,10:00,2026-01-01T10:00,0,\n';
const JSON_WRAPPED_WHITESPACE_ONLY_SPOT_NAME = JSON.stringify(CSV_TEXT_WHITESPACE_ONLY_SPOT_NAME);

// Compresses `text` with gzip (Node's own CompressionStream -- the Web
// Streams API counterpart to functions/_shared/redis.js's own
// DecompressionStream usage) and base64-encodes the result, mirroring
// start.py's _redis_blob_encode() (gzip.compress + base64.b64encode).
async function gzipBase64(text) {
  const bytes = new TextEncoder().encode(text);
  const cs = new CompressionStream('gzip');
  const stream = new Blob([bytes]).stream().pipeThrough(cs);
  const compressed = new Uint8Array(await new Response(stream).arrayBuffer());
  let binary = '';
  for (let i = 0; i < compressed.length; i++) binary += String.fromCharCode(compressed[i]);
  return btoa(binary);
}

function upstashEnv() {
  return { UPSTASH_REDIS_REST_URL: 'https://fake-upstash.example', UPSTASH_REDIS_REST_TOKEN: 'fake-token' };
}

function mockUpstash({ recordsResult, lineResult = null, omitRecordsResultField = false, omitLineResultField = false }) {
  return async (url, init) => {
    const u = String(url);
    if (u.includes('/get/hoshiba_records%3Acsv')) {
      if (omitRecordsResultField) {
        return { ok: true, json: async () => ({}) }; // no "result" key at all
      }
      return { ok: true, json: async () => ({ result: recordsResult }) };
    }
    if (u.includes('/get/line_subscriptions')) {
      if (omitLineResultField) {
        return { ok: true, json: async () => ({}) }; // no "result" key at all
      }
      return { ok: true, json: async () => ({ result: lineResult }) };
    }
    // 2026-12-26 (記録消失対応): delete.js's records check now also
    // consults the fallback-overlay hash (overlayContainsSpot(),
    // functions/_shared/redis.js) via an HGETALL pipeline call. None of
    // this file's scenarios are about that overlay -- always report it
    // empty, so these pre-existing CSV/LINE-focused tests are unaffected.
    if (u.endsWith('/pipeline')) {
      const body = JSON.parse(init.body);
      // The per-spot lock: always free here.
      if (body[0][0] === 'SET' && body[0][1].startsWith('lock:spot:')) return { ok: true, json: async () => ([{ result: 'OK' }]) };
      const markReply = deletedMarkCommand(body[0], new Map(), new Map());
      if (markReply !== undefined) return { ok: true, json: async () => ([{ result: markReply }]) };
      if (body[0][0] === 'EVAL') return { ok: true, json: async () => ([{ result: 1 }]) };
      if (body.length === 1 && body[0][0] === 'HGETALL' && body[0][1] === 'hoshiba_records:d1_fallback_overlay') {
        return { ok: true, json: async () => ([{ result: [] }]) };
      }
      throw new Error(`mockUpstash: unexpected pipeline command ${JSON.stringify(body)}`);
    }
    throw new Error(`mockUpstash: unexpected URL ${u}`);
  };
}

// Runs one full D1-mode delete request against a mocked Upstash and returns
// { response, body }. Used where a single logical test needs to exercise
// more than one Upstash scenario before asserting on all of them together
// (e.g. two distinct malformed-quoting shapes in one regression test, to
// match a completion requirement of "exactly 2 new tests" for a group of
// related sub-cases).
async function runDelete(mockOpts) {
  let result;
  await withMockFetch(mockUpstash(mockOpts), async () => {
    const fakeD1 = makeFakeD1([SPOT]);
    const env = { SPOTS_D1_ENABLED: 'true', SPOTS_D1_WRITES_ENABLED: 'true', SPOTS_DB: fakeD1, ...upstashEnv() };
    const request = new Request('https://example.pages.dev/delete', {
      method: 'POST',
      body: JSON.stringify({ name: 'H_1631_1434' }),
    });
    const response = await deleteOnRequest({ request, env });
    const body = await response.json();
    result = { response, body, fakeD1 };
  });
  return result;
}

async function run() {
  // ── Reproduction test: the bug, against the REAL stored format ──
  await withMockFetch(
    mockUpstash({ recordsResult: REAL_STORED_RECORDS_VALUE }),
    async () => {
      const fakeD1 = makeFakeD1([SPOT]);
      const env = { SPOTS_D1_ENABLED: 'true', SPOTS_D1_WRITES_ENABLED: 'true', SPOTS_DB: fakeD1, ...upstashEnv() };
      const request = new Request('https://example.pages.dev/delete', {
        method: 'POST',
        body: JSON.stringify({ name: 'H_1631_1434' }),
      });
      const response = await deleteOnRequest({ request, env });
      const body = await response.json();
      check(
        'test_1_reproduces_against_real_stored_format: a spot WITH a real dry record must be blocked (403), not deleted',
        () => {
          assert.equal(response.status, 403);
          assert.equal(body.restriction_type, 'blocked');
          assert.deepEqual(body.block_reasons, ['乾燥記録がある']);
          assert.equal(fakeD1._rows.has('H_1631_1434'), true, 'spot must NOT have been deleted');
        },
      );
    },
  );

  // ── Required test ②: Upstash key absent -> cannot be confirmed as "zero
  //    records" by this Worker (no local-disk fallback to corroborate, per
  //    the 2026-12-20 second-pass hardening), so the delete must be
  //    blocked, not allowed. ──
  await withMockFetch(
    mockUpstash({ recordsResult: null }),
    async () => {
      const fakeD1 = makeFakeD1([SPOT]);
      const env = { SPOTS_D1_ENABLED: 'true', SPOTS_D1_WRITES_ENABLED: 'true', SPOTS_DB: fakeD1, ...upstashEnv() };
      const request = new Request('https://example.pages.dev/delete', {
        method: 'POST',
        body: JSON.stringify({ name: 'H_1631_1434' }),
      });
      const response = await deleteOnRequest({ request, env });
      const body = await response.json();
      check('test_2_no_records_key_fails_closed: a missing records key must block the delete (cannot confirm zero records)', () => {
        assert.equal(response.status, 500);
        assert.equal(body.status, 'error');
        assert.equal(fakeD1._rows.has('H_1631_1434'), true, 'spot must NOT have been deleted');
      });
    },
  );

  // ── Required test ③: undecodable blob -> fail-closed, delete blocked ──
  await withMockFetch(
    mockUpstash({ recordsResult: '\u0000not json at all{{{' }),
    async () => {
      const fakeD1 = makeFakeD1([SPOT]);
      const env = { SPOTS_D1_ENABLED: 'true', SPOTS_D1_WRITES_ENABLED: 'true', SPOTS_DB: fakeD1, ...upstashEnv() };
      const request = new Request('https://example.pages.dev/delete', {
        method: 'POST',
        body: JSON.stringify({ name: 'H_1631_1434' }),
      });
      const response = await deleteOnRequest({ request, env });
      const body = await response.json();
      check('test_3_undecodable_blob_fails_closed: a records value that cannot be decoded must block the delete, not allow it', () => {
        assert.equal(response.status, 500);
        assert.equal(body.status, 'error');
        assert.equal(fakeD1._rows.has('H_1631_1434'), true, 'spot must NOT have been deleted');
      });
    },
  );

  // ── Required test ④: Upstash not configured -> fail-closed, delete blocked ──
  {
    const fakeD1 = makeFakeD1([SPOT]);
    const env = { SPOTS_D1_ENABLED: 'true', SPOTS_D1_WRITES_ENABLED: 'true', SPOTS_DB: fakeD1 }; // no UPSTASH_REDIS_REST_URL/TOKEN
    const request = new Request('https://example.pages.dev/delete', {
      method: 'POST',
      body: JSON.stringify({ name: 'H_1631_1434' }),
    });
    const response = await deleteOnRequest({ request, env });
    const body = await response.json();
    check('test_4_upstash_not_configured_fails_closed: cannot confirm "no records" without Upstash, so the delete must be blocked', () => {
      assert.equal(response.status, 500);
      assert.equal(body.status, 'error');
      assert.equal(fakeD1._rows.has('H_1631_1434'), true, 'spot must NOT have been deleted');
    });
  }

  // ── Required test ⑤: raw/bare blob format (no JSON quotes), WITH a
  //    record for our spot -> must still block the delete. Proves
  //    decodeRecordsBlob() actually decodes the non-JSON-wrapped shape
  //    rather than just falling through to "undecodable". ──
  await withMockFetch(
    mockUpstash({ recordsResult: RAW_BLOB_WITH_RECORD }),
    async () => {
      const fakeD1 = makeFakeD1([SPOT]);
      const env = { SPOTS_D1_ENABLED: 'true', SPOTS_D1_WRITES_ENABLED: 'true', SPOTS_DB: fakeD1, ...upstashEnv() };
      const request = new Request('https://example.pages.dev/delete', {
        method: 'POST',
        body: JSON.stringify({ name: 'H_1631_1434' }),
      });
      const response = await deleteOnRequest({ request, env });
      const body = await response.json();
      check('test_5_raw_blob_format_with_record_blocks_delete: a raw (non-JSON-wrapped) blob containing a record must still block the delete', () => {
        assert.equal(response.status, 403);
        assert.equal(body.restriction_type, 'blocked');
        assert.deepEqual(body.block_reasons, ['乾燥記録がある']);
        assert.equal(fakeD1._rows.has('H_1631_1434'), true, 'spot must NOT have been deleted');
      });
    },
  );

  // ── Required test ⑥: raw/bare blob format, decodes successfully, no row
  //    for OUR spot -> confirmed no records, delete proceeds. ──
  await withMockFetch(
    mockUpstash({ recordsResult: RAW_BLOB_WITHOUT_OUR_RECORD }),
    async () => {
      const fakeD1 = makeFakeD1([SPOT]);
      const env = { SPOTS_D1_ENABLED: 'true', SPOTS_D1_WRITES_ENABLED: 'true', SPOTS_DB: fakeD1, ...upstashEnv() };
      const request = new Request('https://example.pages.dev/delete', {
        method: 'POST',
        body: JSON.stringify({ name: 'H_1631_1434' }),
      });
      const response = await deleteOnRequest({ request, env });
      const body = await response.json();
      check('test_6_raw_blob_format_without_record_allows_delete: a raw (non-JSON-wrapped) blob confirming no record for our spot must allow the delete', () => {
        assert.equal(response.status, 207);
        assert.equal(body.status, 'success');
        assert.equal(fakeD1._rows.has('H_1631_1434'), false);
      });
    },
  );

  // ── Astraレビュー・ブロッカー①修正 (2026-12-21): required test (a) --
  //    JSON-wrapped, base64-valid but truncated/corrupt gzip data must
  //    NOT be silently trusted as "legacy plain CSV confirming zero
  //    records" -- it must fail validateLegacyRecordsCsv() and block the
  //    delete (500), not allow it through. This is the exact bug blocker
  //    ① reports: before this fix, decodeRecordsBlob() returned this kind
  //    of binary garbage unchanged, recordsCsvContainsSpot() found no
  //    `H_xxxx_xxxx` row in it (garbage rarely matches), and the delete
  //    was wrongly ALLOWED. ──
  await withMockFetch(
    mockUpstash({ recordsResult: JSON_WRAPPED_BROKEN_GZIP }),
    async () => {
      const fakeD1 = makeFakeD1([SPOT]);
      const env = { SPOTS_D1_ENABLED: 'true', SPOTS_D1_WRITES_ENABLED: 'true', SPOTS_DB: fakeD1, ...upstashEnv() };
      const request = new Request('https://example.pages.dev/delete', {
        method: 'POST',
        body: JSON.stringify({ name: 'H_1631_1434' }),
      });
      const response = await deleteOnRequest({ request, env });
      const body = await response.json();
      check('test_7_json_wrapped_broken_gzip_fails_closed: corrupted/truncated gzip data must block the delete, not be trusted as confirmed zero records', () => {
        assert.equal(response.status, 500);
        assert.equal(body.status, 'error');
        assert.equal(fakeD1._rows.has('H_1631_1434'), true, 'spot must NOT have been deleted');
      });
    },
  );

  // ── Required test (b): JSON-wrapped empty string must fail-closed ──
  await withMockFetch(
    mockUpstash({ recordsResult: JSON_WRAPPED_EMPTY_STRING }),
    async () => {
      const fakeD1 = makeFakeD1([SPOT]);
      const env = { SPOTS_D1_ENABLED: 'true', SPOTS_D1_WRITES_ENABLED: 'true', SPOTS_DB: fakeD1, ...upstashEnv() };
      const request = new Request('https://example.pages.dev/delete', {
        method: 'POST',
        body: JSON.stringify({ name: 'H_1631_1434' }),
      });
      const response = await deleteOnRequest({ request, env });
      const body = await response.json();
      check('test_8_json_wrapped_empty_string_fails_closed: an empty records string must block the delete, not be treated as zero records', () => {
        assert.equal(response.status, 500);
        assert.equal(body.status, 'error');
        assert.equal(fakeD1._rows.has('H_1631_1434'), true, 'spot must NOT have been deleted');
      });
    },
  );

  // ── Required test (c): post-fallback CSV structure invalid (wrong
  //    header entirely) must fail-closed, distinct from test_7's "binary
  //    noise" case -- this exercises validateLegacyRecordsCsv()'s header
  //    comparison against RECORD_COLUMNS directly. ──
  await withMockFetch(
    mockUpstash({ recordsResult: JSON_WRAPPED_BAD_CSV_STRUCTURE }),
    async () => {
      const fakeD1 = makeFakeD1([SPOT]);
      const env = { SPOTS_D1_ENABLED: 'true', SPOTS_D1_WRITES_ENABLED: 'true', SPOTS_DB: fakeD1, ...upstashEnv() };
      const request = new Request('https://example.pages.dev/delete', {
        method: 'POST',
        body: JSON.stringify({ name: 'H_1631_1434' }),
      });
      const response = await deleteOnRequest({ request, env });
      const body = await response.json();
      check('test_9_fallback_csv_wrong_header_fails_closed: legacy-fallback text with a header that does not match RECORD_COLUMNS must block the delete', () => {
        assert.equal(response.status, 500);
        assert.equal(body.status, 'error');
        assert.equal(fakeD1._rows.has('H_1631_1434'), true, 'spot must NOT have been deleted');
      });
    },
  );

  // ── Required test (d): a genuinely valid legacy-format CSV (header
  //    only, zero data rows) must be ACCEPTED as "confirmed zero records"
  //    and the delete must proceed -- per this fix's explicit requirement
  //    ("正常なヘッダーだけのCSVは記録0件として許可"). ──
  await withMockFetch(
    mockUpstash({ recordsResult: JSON_WRAPPED_VALID_HEADER_ONLY_CSV }),
    async () => {
      const fakeD1 = makeFakeD1([SPOT]);
      const env = { SPOTS_D1_ENABLED: 'true', SPOTS_D1_WRITES_ENABLED: 'true', SPOTS_DB: fakeD1, ...upstashEnv() };
      const request = new Request('https://example.pages.dev/delete', {
        method: 'POST',
        body: JSON.stringify({ name: 'H_1631_1434' }),
      });
      const response = await deleteOnRequest({ request, env });
      const body = await response.json();
      check('test_10_valid_header_only_legacy_csv_allows_delete: a header-only legacy CSV (zero data rows) must count as confirmed zero records and allow the delete', () => {
        assert.equal(response.status, 207);
        assert.equal(body.status, 'success');
        assert.equal(fakeD1._rows.has('H_1631_1434'), false);
      });
    },
  );

  // ── Astraレビュー・修正2 (2026-12-21, fail-closed LINE check) ──
  //
  // A genuine Upstash failure while checking line_subscriptions (here: a
  // value that is not valid JSON) must now block the delete (500), not
  // silently skip the check and allow the delete through as the old
  // fail-open behavior did. Uses a records value that by itself would
  // ALLOW the delete (header-only legacy CSV, same as test_10) so that
  // the LINE check is unambiguously what causes the 500 here.
  await withMockFetch(
    mockUpstash({ recordsResult: JSON_WRAPPED_VALID_HEADER_ONLY_CSV, lineResult: '{not valid json' }),
    async () => {
      const fakeD1 = makeFakeD1([SPOT]);
      const env = { SPOTS_D1_ENABLED: 'true', SPOTS_D1_WRITES_ENABLED: 'true', SPOTS_DB: fakeD1, ...upstashEnv() };
      const request = new Request('https://example.pages.dev/delete', {
        method: 'POST',
        body: JSON.stringify({ name: 'H_1631_1434' }),
      });
      const response = await deleteOnRequest({ request, env });
      const body = await response.json();
      check('test_11_line_check_undecodable_value_fails_closed: an undecodable line_subscriptions value must now block the delete (fail-closed), not silently skip the check', () => {
        assert.equal(response.status, 500);
        assert.equal(body.status, 'error');
        assert.equal(fakeD1._rows.has('H_1631_1434'), true, 'spot must NOT have been deleted');
      });
    },
  );

  // ── Sanity check: the LINE check's existing happy-path behavior
  //    (Upstash not configured at all -- distinct from "configured but
  //    broken" above) is UNCHANGED: still treated as "no subscription",
  //    not an error, since isSpotLineSubscribed() only fails closed on a
  //    genuine failure while actually talking to a configured Upstash. ──
  {
    const fakeD1 = makeFakeD1([SPOT]);
    const env = { SPOTS_D1_ENABLED: 'true', SPOTS_D1_WRITES_ENABLED: 'true', SPOTS_DB: fakeD1 }; // no UPSTASH_* vars at all
    const request = new Request('https://example.pages.dev/delete', {
      method: 'POST',
      body: JSON.stringify({ name: 'H_1631_1434' }),
    });
    const response = await deleteOnRequest({ request, env });
    const body = await response.json();
    check('test_12_upstash_not_configured_still_blocks_via_records_check_not_line_check: with Upstash fully unconfigured, the records check (not the LINE check) is what blocks the delete (500)', () => {
      // Matches test_4 above: the RECORDS check (recordsCsvTextOrThrow)
      // already fails closed when Upstash is not configured at all, so
      // this is the same observable outcome as test_4 -- confirming the
      // LINE check's "not configured" short-circuit did not change this.
      assert.equal(response.status, 500);
      assert.equal(body.status, 'error');
      assert.equal(fakeD1._rows.has('H_1631_1434'), true, 'spot must NOT have been deleted');
    });
  }

  // ── 再レビュー修正1 (2026-12-21): required test (展開後列数不正 #1) --
  //    JSON-wrapped, VALID gzip that decompresses successfully to CSV with
  //    a data row of the wrong column count. Before this fix, a
  //    gzip-SUCCESS path returned the decompressed text unconditionally,
  //    with no structural check at all; this proves it is now validated
  //    the same as a gzip-FAILURE fallback would be. ──
  await withMockFetch(
    mockUpstash({ recordsResult: JSON_WRAPPED_VALID_GZIP_BAD_ROW_COUNT }),
    async () => {
      const fakeD1 = makeFakeD1([SPOT]);
      const env = { SPOTS_D1_ENABLED: 'true', SPOTS_D1_WRITES_ENABLED: 'true', SPOTS_DB: fakeD1, ...upstashEnv() };
      const request = new Request('https://example.pages.dev/delete', {
        method: 'POST',
        body: JSON.stringify({ name: 'H_1631_1434' }),
      });
      const response = await deleteOnRequest({ request, env });
      const body = await response.json();
      check('test_13_json_wrapped_gzip_success_bad_row_count_fails_closed: a successfully-decompressed CSV with a wrong-column-count row must block the delete, not be trusted just because gzip decompression itself succeeded', () => {
        assert.equal(response.status, 500);
        assert.equal(body.status, 'error');
        assert.equal(fakeD1._rows.has('H_1631_1434'), true, 'spot must NOT have been deleted');
      });
    },
  );

  // ── Required test (展開後列数不正 #2): RAW (non-JSON-wrapped) blob, VALID
  //    gzip that decompresses successfully but to a WRONG HEADER. Exercises
  //    the other decodeRecordsBlob() branch (raw blob, not JSON-wrapped). ──
  await withMockFetch(
    mockUpstash({ recordsResult: RAW_VALID_GZIP_BAD_HEADER }),
    async () => {
      const fakeD1 = makeFakeD1([SPOT]);
      const env = { SPOTS_D1_ENABLED: 'true', SPOTS_D1_WRITES_ENABLED: 'true', SPOTS_DB: fakeD1, ...upstashEnv() };
      const request = new Request('https://example.pages.dev/delete', {
        method: 'POST',
        body: JSON.stringify({ name: 'H_1631_1434' }),
      });
      const response = await deleteOnRequest({ request, env });
      const body = await response.json();
      check('test_14_raw_blob_gzip_success_bad_header_fails_closed: a successfully-decompressed raw blob with the wrong CSV header must block the delete', () => {
        assert.equal(response.status, 500);
        assert.equal(body.status, 'error');
        assert.equal(fakeD1._rows.has('H_1631_1434'), true, 'spot must NOT have been deleted');
      });
    },
  );

  // ── Required test (展開後空文字列): JSON-wrapped, VALID gzip of an empty
  //    string -- decompresses successfully to "". Must block the delete. ──
  await withMockFetch(
    mockUpstash({ recordsResult: JSON_WRAPPED_VALID_GZIP_EMPTY_RESULT }),
    async () => {
      const fakeD1 = makeFakeD1([SPOT]);
      const env = { SPOTS_D1_ENABLED: 'true', SPOTS_D1_WRITES_ENABLED: 'true', SPOTS_DB: fakeD1, ...upstashEnv() };
      const request = new Request('https://example.pages.dev/delete', {
        method: 'POST',
        body: JSON.stringify({ name: 'H_1631_1434' }),
      });
      const response = await deleteOnRequest({ request, env });
      const body = await response.json();
      check('test_15_json_wrapped_gzip_success_empty_string_fails_closed: a successfully-decompressed empty string must block the delete, not be treated as a degenerate valid CSV', () => {
        assert.equal(response.status, 500);
        assert.equal(body.status, 'error');
        assert.equal(fakeD1._rows.has('H_1631_1434'), true, 'spot must NOT have been deleted');
      });
    },
  );

  // ── 再レビュー修正2 (2026-12-21): required test (spots文字列) --
  //    a subscription entry whose `spots` field is a STRING, not an array,
  //    must now throw and block the delete (500), not be silently coerced
  //    to an empty array as before. Uses a records value that by itself
  //    would ALLOW the delete (header-only legacy CSV) so the LINE check is
  //    unambiguously what causes the 500 here. ──
  await withMockFetch(
    mockUpstash({ recordsResult: JSON_WRAPPED_VALID_HEADER_ONLY_CSV, lineResult: LINE_SPOTS_IS_A_STRING }),
    async () => {
      const fakeD1 = makeFakeD1([SPOT]);
      const env = { SPOTS_D1_ENABLED: 'true', SPOTS_D1_WRITES_ENABLED: 'true', SPOTS_DB: fakeD1, ...upstashEnv() };
      const request = new Request('https://example.pages.dev/delete', {
        method: 'POST',
        body: JSON.stringify({ name: 'H_1631_1434' }),
      });
      const response = await deleteOnRequest({ request, env });
      const body = await response.json();
      check('test_16_line_subscription_spots_field_is_a_string_fails_closed: a subscription entry whose "spots" field is a string, not an array, must block the delete rather than being silently coerced to an empty array', () => {
        assert.equal(response.status, 500);
        assert.equal(body.status, 'error');
        assert.equal(fakeD1._rows.has('H_1631_1434'), true, 'spot must NOT have been deleted');
      });
    },
  );

  // ── Required test (二重JSON): a line_subscriptions value that is itself a
  //    JSON-encoded string of ANOTHER JSON string, so after
  //    isSpotLineSubscribed()'s one JSON.parse() the result is still a
  //    string (not a dict) -- must throw and block the delete. ──
  await withMockFetch(
    mockUpstash({ recordsResult: JSON_WRAPPED_VALID_HEADER_ONLY_CSV, lineResult: LINE_DOUBLE_JSON_ENCODED }),
    async () => {
      const fakeD1 = makeFakeD1([SPOT]);
      const env = { SPOTS_D1_ENABLED: 'true', SPOTS_D1_WRITES_ENABLED: 'true', SPOTS_DB: fakeD1, ...upstashEnv() };
      const request = new Request('https://example.pages.dev/delete', {
        method: 'POST',
        body: JSON.stringify({ name: 'H_1631_1434' }),
      });
      const response = await deleteOnRequest({ request, env });
      const body = await response.json();
      check('test_17_line_subscriptions_double_json_encoded_fails_closed: a double-JSON-encoded line_subscriptions value (still a string after one JSON.parse) must block the delete', () => {
        assert.equal(response.status, 500);
        assert.equal(body.status, 'error');
        assert.equal(fakeD1._rows.has('H_1631_1434'), true, 'spot must NOT have been deleted');
      });
    },
  );

  // ── Required test (result欠落): the Upstash response for
  //    line_subscriptions omits the "result" field ENTIRELY -- distinct
  //    from an explicit `result: null` (Upstash's own legitimate "key does
  //    not exist" representation, exercised by test_12's "not configured"
  //    case and by ordinary no-subscription responses elsewhere). A
  //    genuinely missing "result" field is a malformed response and must
  //    now throw inside upstashGetRaw() itself, blocking the delete (500). ──
  await withMockFetch(
    mockUpstash({ recordsResult: JSON_WRAPPED_VALID_HEADER_ONLY_CSV, omitLineResultField: true }),
    async () => {
      const fakeD1 = makeFakeD1([SPOT]);
      const env = { SPOTS_D1_ENABLED: 'true', SPOTS_D1_WRITES_ENABLED: 'true', SPOTS_DB: fakeD1, ...upstashEnv() };
      const request = new Request('https://example.pages.dev/delete', {
        method: 'POST',
        body: JSON.stringify({ name: 'H_1631_1434' }),
      });
      const response = await deleteOnRequest({ request, env });
      const body = await response.json();
      check('test_18_line_subscriptions_missing_result_field_fails_closed: a malformed Upstash response with no "result" field at all (distinct from an explicit result:null) must block the delete', () => {
        assert.equal(response.status, 500);
        assert.equal(body.status, 'error');
        assert.equal(fakeD1._rows.has('H_1631_1434'), true, 'spot must NOT have been deleted');
      });
    },
  );

  // ── 再々レビュー修正1 (2026-12-21) required test (空欄地点名): a records CSV
  //    row with the correct column count but an EMPTY name field must be
  //    rejected by validateLegacyRecordsCsv(), blocking the delete. ──
  {
    const { response, body, fakeD1 } = await runDelete({ recordsResult: JSON_WRAPPED_EMPTY_SPOT_NAME });
    check('test_19_records_csv_empty_spot_name_fails_closed: a records CSV row with an empty spot-name field must block the delete', () => {
      assert.equal(response.status, 500);
      assert.equal(body.status, 'error');
      assert.equal(fakeD1._rows.has('H_1631_1434'), true, 'spot must NOT have been deleted');
    });
  }

  // ── 再々レビュー修正1 (2026-12-21) required test (引用符不正): two distinct
  //    malformed-quoting shapes -- a closing quote immediately followed by
  //    an invalid character, and an unterminated quoted field -- must both
  //    make parseCsvLine() throw and block the delete. Run as two separate
  //    Upstash-mock round trips, asserted together in one check(), per the
  //    "回帰テスト2件追加" cap for item 1. ──
  {
    const invalidCharResult = await runDelete({ recordsResult: JSON_WRAPPED_INVALID_CHAR_AFTER_CLOSING_QUOTE });
    const unterminatedResult = await runDelete({ recordsResult: JSON_WRAPPED_UNTERMINATED_QUOTE });
    check('test_20_records_csv_malformed_quoting_fails_closed: a closing quote followed by an invalid character, and an unterminated quoted field, must both block the delete', () => {
      assert.equal(invalidCharResult.response.status, 500);
      assert.equal(invalidCharResult.body.status, 'error');
      assert.equal(invalidCharResult.fakeD1._rows.has('H_1631_1434'), true, 'spot must NOT have been deleted (invalid char after closing quote)');

      assert.equal(unterminatedResult.response.status, 500);
      assert.equal(unterminatedResult.body.status, 'error');
      assert.equal(unterminatedResult.fakeD1._rows.has('H_1631_1434'), true, 'spot must NOT have been deleted (unterminated quote)');
    });
  }

  // ── 再々レビュー修正2 (2026-12-21) required test (登録者不正型): a
  //    line_subscriptions registrant value that is not an object at all
  //    (not null/undefined, which stays tolerated as "no entry") must throw
  //    and block the delete. ──
  {
    const { response, body, fakeD1 } = await runDelete({
      recordsResult: JSON_WRAPPED_VALID_HEADER_ONLY_CSV,
      lineResult: LINE_REGISTRANT_VALUE_WRONG_TYPE,
    });
    check('test_21_line_subscriptions_registrant_value_wrong_type_fails_closed: a registrant value that is not an object (and not null/undefined) must block the delete', () => {
      assert.equal(response.status, 500);
      assert.equal(body.status, 'error');
      assert.equal(fakeD1._rows.has('H_1631_1434'), true, 'spot must NOT have been deleted');
    });
  }

  // ── 再々レビュー修正2 (2026-12-21) required test (spots要素非文字列): a
  //    subscription entry's "spots" array containing a non-string element
  //    must throw and block the delete. ──
  {
    const { response, body, fakeD1 } = await runDelete({
      recordsResult: JSON_WRAPPED_VALID_HEADER_ONLY_CSV,
      lineResult: LINE_SPOTS_ARRAY_HAS_NON_STRING_ELEMENT,
    });
    check('test_22_line_subscriptions_spots_element_non_string_fails_closed: a "spots" array containing a non-string element must block the delete', () => {
      assert.equal(response.status, 500);
      assert.equal(body.status, 'error');
      assert.equal(fakeD1._rows.has('H_1631_1434'), true, 'spot must NOT have been deleted');
    });
  }

  // ── 再々レビュー修正2 (2026-12-21) required test (spot_nicknames値非文字列):
  //    a subscription entry's "spot_nicknames" object containing a
  //    non-string value must throw and block the delete. ──
  {
    const { response, body, fakeD1 } = await runDelete({
      recordsResult: JSON_WRAPPED_VALID_HEADER_ONLY_CSV,
      lineResult: LINE_SPOT_NICKNAMES_HAS_NON_STRING_VALUE,
    });
    check('test_23_line_subscriptions_spot_nicknames_value_non_string_fails_closed: a "spot_nicknames" object containing a non-string value must block the delete', () => {
      assert.equal(response.status, 500);
      assert.equal(body.status, 'error');
      assert.equal(fakeD1._rows.has('H_1631_1434'), true, 'spot must NOT have been deleted');
    });
  }

  // ── 2026-12-22 required test (embedded-newline fix): a records CSV
  //    containing a record for an UNRELATED spot whose "collection_time"
  //    field has a properly-quoted embedded newline must NOT block the
  //    delete of a different spot with no records of its own. Before this
  //    fix, parsing that embedded newline would corrupt the whole file's
  //    row-splitting and block every delete request, regardless of which
  //    spot was being deleted. ──
  {
    const { response, body, fakeD1 } = await runDelete({
      recordsResult: JSON_WRAPPED_RECORD_WITH_EMBEDDED_NEWLINE_IN_COLLECTION_TIME,
    });
    check('test_24_records_csv_embedded_newline_in_unrelated_record_allows_delete: a record with an embedded newline in "collection_time" for an unrelated spot must not block deletion of a different spot with no records', () => {
      assert.equal(response.status, 207);
      assert.equal(body.status, 'success');
      assert.equal(fakeD1._rows.has('H_1631_1434'), false, 'spot must have been deleted');
    });
  }

  // ── 2026-12-23 (N1) required test: a bare double-quote in the middle of
  //    an unquoted field (`B"X`) must block the delete, identically across
  //    all three storage shapes (JSON-wrapped plaintext, JSON-wrapped
  //    gzip+base64, raw/bare gzip+base64). ──
  {
    const gzipped = await gzipBase64(CSV_TEXT_BARE_QUOTE_MID_FIELD);
    const plaintextResult = await runDelete({ recordsResult: JSON_WRAPPED_BARE_QUOTE_MID_FIELD });
    const jsonWrappedGzipResult = await runDelete({ recordsResult: JSON.stringify(gzipped) });
    const rawGzipResult = await runDelete({ recordsResult: gzipped });
    check('test_25_records_csv_bare_quote_mid_field_fails_closed_all_formats: a bare double-quote in the middle of an unquoted field must block the delete the same way in plaintext, JSON-wrapped gzip+base64, and raw gzip+base64 form', () => {
      assert.equal(plaintextResult.response.status, 500);
      assert.equal(plaintextResult.body.status, 'error');
      assert.equal(plaintextResult.fakeD1._rows.has('H_1631_1434'), true, 'spot must NOT have been deleted (plaintext)');

      assert.equal(jsonWrappedGzipResult.response.status, 500);
      assert.equal(jsonWrappedGzipResult.body.status, 'error');
      assert.equal(jsonWrappedGzipResult.fakeD1._rows.has('H_1631_1434'), true, 'spot must NOT have been deleted (JSON-wrapped gzip+base64)');

      assert.equal(rawGzipResult.response.status, 500);
      assert.equal(rawGzipResult.body.status, 'error');
      assert.equal(rawGzipResult.fakeD1._rows.has('H_1631_1434'), true, 'spot must NOT have been deleted (raw gzip+base64)');
    });
  }

  // ── 2026-12-23 (N1) required test: a whitespace-only (not merely empty)
  //    spot-name column must block the delete, identically across all
  //    three storage shapes. ──
  {
    const gzipped = await gzipBase64(CSV_TEXT_WHITESPACE_ONLY_SPOT_NAME);
    const plaintextResult = await runDelete({ recordsResult: JSON_WRAPPED_WHITESPACE_ONLY_SPOT_NAME });
    const jsonWrappedGzipResult = await runDelete({ recordsResult: JSON.stringify(gzipped) });
    const rawGzipResult = await runDelete({ recordsResult: gzipped });
    check('test_26_records_csv_whitespace_only_spot_name_fails_closed_all_formats: a whitespace-only spot-name field must block the delete the same way in plaintext, JSON-wrapped gzip+base64, and raw gzip+base64 form', () => {
      assert.equal(plaintextResult.response.status, 500);
      assert.equal(plaintextResult.body.status, 'error');
      assert.equal(plaintextResult.fakeD1._rows.has('H_1631_1434'), true, 'spot must NOT have been deleted (plaintext)');

      assert.equal(jsonWrappedGzipResult.response.status, 500);
      assert.equal(jsonWrappedGzipResult.body.status, 'error');
      assert.equal(jsonWrappedGzipResult.fakeD1._rows.has('H_1631_1434'), true, 'spot must NOT have been deleted (JSON-wrapped gzip+base64)');

      assert.equal(rawGzipResult.response.status, 500);
      assert.equal(rawGzipResult.body.status, 'error');
      assert.equal(rawGzipResult.fakeD1._rows.has('H_1631_1434'), true, 'spot must NOT have been deleted (raw gzip+base64)');
    });
  }

  // ── 2026-12-23 (Item 2) required test: a `null` registrant value is not
  //    a shape line_integration.py's writers ever produce (see
  //    isSpotLineSubscribed()'s docstring for the full chain of evidence)
  //    and must now block the delete, not be tolerated as a benign
  //    "no entry". ──
  {
    const { response, body, fakeD1 } = await runDelete({
      recordsResult: JSON_WRAPPED_VALID_HEADER_ONLY_CSV,
      lineResult: LINE_REGISTRANT_VALUE_NULL,
    });
    check('test_27_line_subscriptions_null_registrant_fails_closed: a null registrant value must block the delete, since no writer ever stores one', () => {
      assert.equal(response.status, 500);
      assert.equal(body.status, 'error');
      assert.equal(fakeD1._rows.has('H_1631_1434'), true, 'spot must NOT have been deleted');
    });
  }

  // ── 2026-12-23 (Item 2) required test: a DISABLED registrant's corrupted
  //    inner data (a non-string "spots" element) must still be rejected,
  //    not silently skipped just because notify_enabled is false. Before
  //    this fix, the type checks ran AFTER the notify_enabled gate, so this
  //    exact shape passed through unflagged and the delete was allowed. ──
  {
    const { response, body, fakeD1 } = await runDelete({
      recordsResult: JSON_WRAPPED_VALID_HEADER_ONLY_CSV,
      lineResult: LINE_DISABLED_REGISTRANT_SPOTS_ELEMENT_NON_STRING,
    });
    check('test_28_line_subscriptions_disabled_registrant_corrupted_spots_fails_closed: a disabled registrant with a non-string "spots" element must still block the delete, not be skipped because notify_enabled is false', () => {
      assert.equal(response.status, 500);
      assert.equal(body.status, 'error');
      assert.equal(fakeD1._rows.has('H_1631_1434'), true, 'spot must NOT have been deleted');
    });
  }

  console.log(`\n${passed} passed, ${failures} failed`);
  if (failures > 0) {
    process.exit(1);
  }
}

run();
