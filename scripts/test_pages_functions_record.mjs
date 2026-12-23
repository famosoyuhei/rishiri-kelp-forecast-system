// Regression test for P0-1 (2026-12-25, Astra必須残条件対応): POST /record's
// spot-existence validation must be decided by D1 (the authoritative store
// once SPOTS_D1_ENABLED=true), not by Render's own hoshiba_spots.csv-based
// check (start.py:4265-4274), which only sees whatever the last manual CSV
// export contained.
//
// Two divergences this closes, both verified against the PRE-FIX code
// first (test_1 and test_4 below are run once against functions/record.js
// as it stood before this fix -- see the repro note at the end of this
// file) to confirm they actually reproduce, not merely that the fixed code
// passes:
//
//   1. A spot deleted from D1 but still present in Render's stale CSV used
//      to be silently ACCEPTED by proxying straight through (test_1).
//   2. A spot added to D1 but not yet CSV-exported used to be wrongly
//      REJECTED (400) by Render's stale CSV check, even though it
//      legitimately exists in the authoritative store (test_4 -- and,
//      critically, the record must actually end up persisted, not merely
//      "not rejected": test_4 decodes the real gzip+base64 blob the fix
//      sends to Upstash and confirms the new row is really there).
import assert from 'node:assert/strict';
import zlib from 'node:zlib';

import { onRequest as recordOnRequest } from '../functions/record.js';

let passed = 0;
let failures = 0;
function check(name, fn) {
  try {
    fn();
    passed += 1;
    console.log(`PASS: ${name}`);
  } catch (err) {
    failures += 1;
    console.log(`FAIL: ${name}`);
    console.log(`  ${err && err.stack ? err.stack : err}`);
  }
}
async function checkAsync(name, fn) {
  try {
    await fn();
    passed += 1;
    console.log(`PASS: ${name}`);
  } catch (err) {
    failures += 1;
    console.log(`FAIL: ${name}`);
    console.log(`  ${err && err.stack ? err.stack : err}`);
  }
}

async function withMockFetch(mock, fn) {
  const original = globalThis.fetch;
  globalThis.fetch = mock;
  try {
    return await fn();
  } finally {
    globalThis.fetch = original;
  }
}

function makeFakeD1(existingSpotNames, { throwOnLookup = false } = {}) {
  const names = new Set(existingSpotNames);
  return {
    prepare(sql) {
      let boundName;
      const stmt = {
        bind(...args) {
          [boundName] = args;
          return stmt;
        },
        async first() {
          if (!/SELECT .* FROM spots WHERE name = \?/.test(sql)) {
            throw new Error(`fake D1: unhandled .first() SQL: ${sql}`);
          }
          if (throwOnLookup) {
            throw new Error('fake D1: simulated infrastructure failure');
          }
          return names.has(boundName) ? { name: boundName } : null;
        },
      };
      return stmt;
    },
  };
}

// The "raw GET result" shape Upstash's REST API returns for
// hoshiba_records:csv -- JSON.stringify(base64(gzip(csvText))), matching
// start.py's _redis_blob_encode() + _obs_redis_set()'s json.dumps() wrapping
// exactly (see functions/_shared/redis.js's decodeRecordsBlob() docstring).
function rawResultFromCsv(csvText) {
  const blob = zlib.gzipSync(Buffer.from(csvText, 'utf8')).toString('base64');
  return JSON.stringify(blob);
}

// The inverse, for asserting on what the fix actually persisted.
function csvFromRawResult(raw) {
  const blob = JSON.parse(raw);
  return zlib.gunzipSync(Buffer.from(blob, 'base64')).toString('utf8');
}

const RECORDS_HEADER = 'date,name,result,stop_cause,did_dry,collection_time,recorded_at,correction_count,correction_reason';

function upstashEnv() {
  return { UPSTASH_REDIS_REST_URL: 'https://fake-upstash.example', UPSTASH_REDIS_REST_TOKEN: 'fake-token' };
}

// Builds a combined fetch mock for Upstash (both the GET this fix reads
// the current records CSV with, and the pipeline POST it SETs an updated
// one through) and Render (whatever this scenario configures it to
// return for POST /record). `store.get()`/`store.set()` let a test inspect
// or seed the Upstash-held value directly.
function makeMockFetch({ initialRecordsCsv, renderHandler }) {
  let raw = rawResultFromCsv(initialRecordsCsv);
  const store = { get: () => raw, set: (v) => { raw = v; } };
  const pipelineCalls = [];
  const fn = async (url, init) => {
    const u = String(url);
    if (u.includes('/get/hoshiba_records%3Acsv')) {
      return { ok: true, json: async () => ({ result: store.get() }) };
    }
    if (u.endsWith('/pipeline')) {
      const body = JSON.parse(init.body);
      pipelineCalls.push(body);
      const [cmd, key, value] = body[0];
      if (cmd === 'SET' && key === 'hoshiba_records:csv') {
        store.set(value);
        return { ok: true, json: async () => ([{ result: 'OK' }]) };
      }
      throw new Error(`mock: unexpected pipeline command ${JSON.stringify(body)}`);
    }
    if (u.includes('rishiri-kelp-forecast-system.onrender.com/record')) {
      return renderHandler(url, init);
    }
    throw new Error(`mock: unexpected URL ${u}`);
  };
  return { fn, store, pipelineCalls };
}

function renderStaleCsvRejection(name) {
  return async () => new Response(
    JSON.stringify({ status: 'error', message: `干場 '${name}' は存在しません。先に干場を登録してください。` }),
    { status: 400, headers: { 'Content-Type': 'application/json' } },
  );
}

function renderSuccess(name, date, result) {
  return async () => new Response(
    JSON.stringify({ status: 'success', message: `記録が追加されました: ${name} (${date}) - ${result}`, redis_persisted: true }),
    { status: 200, headers: { 'Content-Type': 'application/json' } },
  );
}

async function run() {
  // ── test_1: a spot DELETED from D1 (not in the fake D1's name set) but
  // whose row Render's own (stale) CSV would still accept must be REJECTED
  // locally, before Render is even called. ──
  await checkAsync(
    'test_1_d1_deleted_spot_rejected_before_reaching_render',
    async () => {
      let renderCalled = false;
      const { fn } = makeMockFetch({
        initialRecordsCsv: `${RECORDS_HEADER}\n`,
        renderHandler: async () => { renderCalled = true; return renderSuccess('H_0001_0001', '2026-06-01', '完全乾燥')(); },
      });
      await withMockFetch(fn, async () => {
        const fakeD1 = makeFakeD1([]); // H_0001_0001 does NOT exist in D1
        const env = { SPOTS_D1_ENABLED: 'true', SPOTS_DB: fakeD1, ...upstashEnv() };
        const request = new Request('https://example.pages.dev/record', {
          method: 'POST',
          body: JSON.stringify({ name: 'H_0001_0001', date: '2026-06-01', result: '完全乾燥' }),
        });
        const response = await recordOnRequest({ request, env });
        const body = await response.json();
        assert.equal(response.status, 400);
        assert.equal(body.status, 'error');
        assert.match(body.message, /存在しません/);
        assert.equal(renderCalled, false, 'Render must never be called for a D1-confirmed-deleted spot');
      });
    },
  );

  // ── test_2: D1 reads OFF -- unchanged Slice 1 behavior, Render's response
  // (whatever it is) is returned as-is, with no D1 lookup attempted at all. ──
  await checkAsync(
    'test_2_d1_disabled_proxies_unchanged_no_d1_lookup',
    async () => {
      const { fn } = makeMockFetch({
        initialRecordsCsv: `${RECORDS_HEADER}\n`,
        renderHandler: renderSuccess('H_9999_9999', '2026-06-01', '完全乾燥'),
      });
      await withMockFetch(fn, async () => {
        const fakeD1 = makeFakeD1([], { throwOnLookup: true }); // would throw if ever queried
        const env = { SPOTS_D1_ENABLED: undefined, SPOTS_DB: fakeD1, ...upstashEnv() };
        const request = new Request('https://example.pages.dev/record', {
          method: 'POST',
          body: JSON.stringify({ name: 'H_9999_9999', date: '2026-06-01', result: '完全乾燥' }),
        });
        const response = await recordOnRequest({ request, env });
        const body = await response.json();
        assert.equal(response.status, 200);
        assert.equal(body.status, 'success');
      });
    },
  );

  // ── test_3: D1 lookup itself fails (genuine infrastructure error) --
  // fail-closed: 500, and Render must never be called. ──
  await checkAsync(
    'test_3_d1_lookup_failure_fails_closed_500_no_render_call',
    async () => {
      let renderCalled = false;
      const { fn } = makeMockFetch({
        initialRecordsCsv: `${RECORDS_HEADER}\n`,
        renderHandler: async () => { renderCalled = true; return renderSuccess('H_0002_0002', '2026-06-01', '完全乾燥')(); },
      });
      await withMockFetch(fn, async () => {
        const fakeD1 = makeFakeD1([], { throwOnLookup: true });
        const env = { SPOTS_D1_ENABLED: 'true', SPOTS_DB: fakeD1, ...upstashEnv() };
        const request = new Request('https://example.pages.dev/record', {
          method: 'POST',
          body: JSON.stringify({ name: 'H_0002_0002', date: '2026-06-01', result: '完全乾燥' }),
        });
        const response = await recordOnRequest({ request, env });
        const body = await response.json();
        assert.equal(response.status, 500);
        assert.equal(body.status, 'error');
        assert.equal(renderCalled, false);
      });
    },
  );

  // ── test_4: the core P0-1 fix -- a spot that exists in D1 but not yet in
  // Render's CSV (Render rejects with the stale-CSV message) must PASS
  // THROUGH to an actual successful write: the record must really end up
  // persisted in Upstash, decodable back into the right CSV row. ──
  await checkAsync(
    'test_4_d1_only_new_spot_passes_through_and_record_is_actually_persisted',
    async () => {
      const { fn, store } = makeMockFetch({
        initialRecordsCsv: `${RECORDS_HEADER}\n`,
        renderHandler: renderStaleCsvRejection('H_0003_0003'),
      });
      await withMockFetch(fn, async () => {
        const fakeD1 = makeFakeD1(['H_0003_0003']); // exists in D1
        const env = { SPOTS_D1_ENABLED: 'true', SPOTS_DB: fakeD1, ...upstashEnv() };
        const request = new Request('https://example.pages.dev/record', {
          method: 'POST',
          body: JSON.stringify({
            name: 'H_0003_0003', date: '2026-06-01', result: '完全乾燥',
            stop_cause: null, did_dry: true, collection_time: '16:00',
          }),
        });
        const response = await recordOnRequest({ request, env });
        const body = await response.json();
        assert.equal(response.status, 200, `expected success, got ${JSON.stringify(body)}`);
        assert.equal(body.status, 'success');
        assert.equal(body.redis_persisted, true);

        const persistedCsv = csvFromRawResult(store.get());
        const lines = persistedCsv.trim().split('\n');
        assert.equal(lines[0], RECORDS_HEADER);
        assert.equal(lines.length, 2, 'exactly one data row must have been written');
        const fields = lines[1].split(',');
        assert.equal(fields[0], '2026-06-01');
        assert.equal(fields[1], 'H_0003_0003');
        assert.equal(fields[2], '完全乾燥');
        assert.equal(fields[4], 'True', 'did_dry boolean true must serialize as pandas-style "True"');
        assert.equal(fields[5], '16:00');
        assert.equal(fields[7], '0', 'a brand-new record starts at correction_count 0');
      });
    },
  );

  // ── test_5: same scenario as test_4, but a SECOND request for the same
  // (name, date) -- an UPDATE, not a fresh append -- exercises the
  // existing-row branch: correction_count increments and the row count
  // does not grow. ──
  await checkAsync(
    'test_5_second_fallback_write_for_same_name_date_updates_not_appends',
    async () => {
      const { fn, store } = makeMockFetch({
        initialRecordsCsv: `${RECORDS_HEADER}\n`,
        renderHandler: renderStaleCsvRejection('H_0004_0004'),
      });
      await withMockFetch(fn, async () => {
        const fakeD1 = makeFakeD1(['H_0004_0004']);
        const env = { SPOTS_D1_ENABLED: 'true', SPOTS_DB: fakeD1, ...upstashEnv() };
        const firstRequest = new Request('https://example.pages.dev/record', {
          method: 'POST',
          body: JSON.stringify({ name: 'H_0004_0004', date: '2026-06-01', result: '完全乾燥' }),
        });
        await recordOnRequest({ request: firstRequest, env });

        const secondRequest = new Request('https://example.pages.dev/record', {
          method: 'POST',
          body: JSON.stringify({
            name: 'H_0004_0004', date: '2026-06-01', result: '半乾燥',
            correction_reason: '判断が変わった（再評価）',
          }),
        });
        const response = await recordOnRequest({ request: secondRequest, env });
        const body = await response.json();
        assert.equal(response.status, 200);
        assert.match(body.message, /更新されました/);

        const persistedCsv = csvFromRawResult(store.get());
        const lines = persistedCsv.trim().split('\n');
        assert.equal(lines.length, 2, 'the second write must UPDATE the existing row, not append a second one');
        const fields = lines[1].split(',');
        assert.equal(fields[2], '半乾燥');
        assert.equal(fields[7], '1', 'correction_count must increment on update');
        assert.equal(fields[8], '判断が変わった（再評価）');
      });
    },
  );

  // ── test_6: start.py:4304-4314's own quirk -- correction_reason is
  // ALWAYS empty for a brand-new record, even if the request supplied one
  // -- is ported as-is (not "fixed") by upsertRecordAndPersist(). ──
  await checkAsync(
    'test_6_new_record_correction_reason_ignored_matching_renders_own_quirk',
    async () => {
      const { fn, store } = makeMockFetch({
        initialRecordsCsv: `${RECORDS_HEADER}\n`,
        renderHandler: renderStaleCsvRejection('H_0005_0005'),
      });
      await withMockFetch(fn, async () => {
        const fakeD1 = makeFakeD1(['H_0005_0005']);
        const env = { SPOTS_D1_ENABLED: 'true', SPOTS_DB: fakeD1, ...upstashEnv() };
        const request = new Request('https://example.pages.dev/record', {
          method: 'POST',
          body: JSON.stringify({
            name: 'H_0005_0005', date: '2026-06-01', result: '完全乾燥',
            correction_reason: 'その他', // must be IGNORED for a new record
          }),
        });
        await recordOnRequest({ request, env });
        const persistedCsv = csvFromRawResult(store.get());
        const fields = persistedCsv.trim().split('\n')[1].split(',');
        assert.equal(fields[8], '', 'correction_reason must be empty on a brand-new record, matching start.py:4313');
      });
    },
  );

  // ── test_7: the fallback still enforces VALID_RESULTS -- Render never
  // reached its own check for this request (it runs after the existence
  // check that rejected it), so this must not accept data Render itself
  // would refuse. ──
  await checkAsync(
    'test_7_fallback_rejects_invalid_result_render_never_checked_it',
    async () => {
      let setCalled = false;
      const { fn } = makeMockFetch({
        initialRecordsCsv: `${RECORDS_HEADER}\n`,
        renderHandler: renderStaleCsvRejection('H_0006_0006'),
      });
      const wrappedFn = async (url, init) => {
        if (String(url).endsWith('/pipeline')) setCalled = true;
        return fn(url, init);
      };
      await withMockFetch(wrappedFn, async () => {
        const fakeD1 = makeFakeD1(['H_0006_0006']);
        const env = { SPOTS_D1_ENABLED: 'true', SPOTS_DB: fakeD1, ...upstashEnv() };
        const request = new Request('https://example.pages.dev/record', {
          method: 'POST',
          body: JSON.stringify({ name: 'H_0006_0006', date: '2026-06-01', result: '天気が良かった' }), // not in VALID_RESULTS
        });
        const response = await recordOnRequest({ request, env });
        const body = await response.json();
        assert.equal(response.status, 400);
        assert.match(body.message, /無効な記録結果です/);
        assert.equal(setCalled, false, 'an invalid result must never reach the Upstash write');
      });
    },
  );

  // ── test_8: Render's 400 for a DIFFERENT reason (not the stale-CSV
  // message) must be passed through unchanged, not misinterpreted as the
  // fallback-trigger case. ──
  await checkAsync(
    'test_8_a_different_400_from_render_is_passed_through_unchanged',
    async () => {
      const { fn } = makeMockFetch({
        initialRecordsCsv: `${RECORDS_HEADER}\n`,
        renderHandler: async () => new Response(
          JSON.stringify({ status: 'error', message: '無効な記録結果です。有効値: [...]' }),
          { status: 400, headers: { 'Content-Type': 'application/json' } },
        ),
      });
      await withMockFetch(fn, async () => {
        const fakeD1 = makeFakeD1(['H_0007_0007']); // exists in D1 -- so Render IS called
        const env = { SPOTS_D1_ENABLED: 'true', SPOTS_DB: fakeD1, ...upstashEnv() };
        const request = new Request('https://example.pages.dev/record', {
          method: 'POST',
          body: JSON.stringify({ name: 'H_0007_0007', date: '2026-06-01', result: 'bogus' }),
        });
        const response = await recordOnRequest({ request, env });
        const body = await response.json();
        assert.equal(response.status, 400);
        assert.equal(body.message, '無効な記録結果です。有効値: [...]');
      });
    },
  );

  console.log(`\n${passed} passed, ${failures} failed`);
  if (failures > 0) {
    process.exit(1);
  }
}

run();
