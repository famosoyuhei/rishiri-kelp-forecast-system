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
// Run: node scripts/test_pages_functions_delete_records_fix.mjs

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

function upstashEnv() {
  return { UPSTASH_REDIS_REST_URL: 'https://fake-upstash.example', UPSTASH_REDIS_REST_TOKEN: 'fake-token' };
}

function mockUpstash({ recordsResult, lineResult = null }) {
  return async (url) => {
    const u = String(url);
    if (u.includes('/get/hoshiba_records%3Acsv')) {
      return { ok: true, json: async () => ({ result: recordsResult }) };
    }
    if (u.includes('/get/line_subscriptions')) {
      return { ok: true, json: async () => ({ result: lineResult }) };
    }
    throw new Error(`mockUpstash: unexpected URL ${u}`);
  };
}

async function run() {
  // ── Reproduction test: the bug, against the REAL stored format ──
  await withMockFetch(
    mockUpstash({ recordsResult: REAL_STORED_RECORDS_VALUE }),
    async () => {
      const fakeD1 = makeFakeD1([SPOT]);
      const env = { SPOTS_D1_ENABLED: 'true', SPOTS_DB: fakeD1, ...upstashEnv() };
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
      const env = { SPOTS_D1_ENABLED: 'true', SPOTS_DB: fakeD1, ...upstashEnv() };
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
      const env = { SPOTS_D1_ENABLED: 'true', SPOTS_DB: fakeD1, ...upstashEnv() };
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
    const env = { SPOTS_D1_ENABLED: 'true', SPOTS_DB: fakeD1 }; // no UPSTASH_REDIS_REST_URL/TOKEN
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
      const env = { SPOTS_D1_ENABLED: 'true', SPOTS_DB: fakeD1, ...upstashEnv() };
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
      const env = { SPOTS_D1_ENABLED: 'true', SPOTS_DB: fakeD1, ...upstashEnv() };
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

  console.log(`\n${passed} passed, ${failures} failed`);
  if (failures > 0) {
    process.exit(1);
  }
}

run();
