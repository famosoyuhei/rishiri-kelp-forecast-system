// Regression test for the 2 record-loss races Astra's 2026-12-23 re-review
// reproduced against upsertRecordAndPersist()'s FIRST implementation
// (2026-12-25, commit 00e6695) -- the one that read the whole
// hoshiba_records:csv blob, modified one row in memory, and wrote the whole
// blob back, racing against the exact same key Render's own
// _records_redis_save() (start.py:3398+) also unconditionally overwrites in
// full on every /record call.
//
// Both races are reproduced here against a FROZEN COPY of that first
// implementation (oldUpsertRecordAndPersist() below, copied verbatim from
// commit 00e6695's functions/_shared/redis.js -- not reachable from any
// production code path, imported by nothing else, kept here only so the
// "before" side of each test is real code demonstrating the real bug, not
// a hand-wavy description of it), then shown fixed against the ACTUAL
// current implementation (upsertRecordAndPersist(), imported for real from
// functions/_shared/redis.js, which now writes to a separate overlay HASH
// key instead -- see that file's 2026-12-26 header comment for the full
// design rationale).
import { deletedMarkCommand } from './fake_deleted_marks.mjs';
import assert from 'node:assert/strict';
import zlib from 'node:zlib';

import { upsertRecordAndPersist, readRecordsFallbackOverlay } from '../functions/_shared/redis.js';

let passed = 0;
let failures = 0;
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

function upstashEnv() {
  return { UPSTASH_REDIS_REST_URL: 'https://fake-upstash.example', UPSTASH_REDIS_REST_TOKEN: 'fake-token' };
}

const RECORDS_HEADER = 'date,name,result,stop_cause,did_dry,collection_time,recorded_at,correction_count,correction_reason';
const RECORDS_CSV_KEY = 'hoshiba_records:csv';
const OVERLAY_KEY = 'hoshiba_records:d1_fallback_overlay';

function rawResultFromCsv(csvText) {
  const blob = zlib.gzipSync(Buffer.from(csvText, 'utf8')).toString('base64');
  return JSON.stringify(blob);
}
function csvFromRawResult(raw) {
  const blob = JSON.parse(raw);
  return zlib.gunzipSync(Buffer.from(blob, 'base64')).toString('utf8');
}

// A combined fetch mock serving BOTH the main hoshiba_records:csv key
// (GET + pipeline SET, what Render's own _records_redis_save() and the
// frozen pre-fix implementation both use) and the overlay HASH key
// (HGETALL/HSET/EXPIRE via pipeline, what the actual current
// upsertRecordAndPersist() uses). One shared `csvStore`/`overlay` per test
// so a simulated Render write and a fallback write are both visible to
// each other exactly as they would be against a real, single Upstash
// instance.
function makeSharedUpstashMock(initialCsv) {
  const csvStore = { value: rawResultFromCsv(initialCsv) };
  const overlay = new Map();
  const marks = new Map();
  const fn = async (url, init) => {
    const u = String(url);
    if (u.includes(`/get/${encodeURIComponent(RECORDS_CSV_KEY)}`)) {
      return { ok: true, json: async () => ({ result: csvStore.value }) };
    }
    if (u.endsWith('/pipeline')) {
      const body = JSON.parse(init.body);
      const results = body.map((cmd) => {
        const [name, key, ...rest] = cmd;
        const markReply = deletedMarkCommand(cmd, marks, overlay);
        if (markReply !== undefined) return { result: markReply };
        if (name === 'SET' && key === RECORDS_CSV_KEY) {
          csvStore.value = rest[0];
          return { result: 'OK' };
        }
        if (name === 'HGETALL' && key === OVERLAY_KEY) {
          const flat = [];
          for (const [field, value] of overlay.entries()) flat.push(field, value);
          return { result: flat };
        }
        if (name === 'HSET' && key === OVERLAY_KEY) {
          overlay.set(rest[0], rest[1]);
          return { result: 1 };
        }
        if (name === 'EXPIRE' && key === OVERLAY_KEY) {
          return { result: 1 };
        }
        throw new Error(`mock: unexpected pipeline command ${JSON.stringify(cmd)}`);
      });
      return { ok: true, json: async () => results };
    }
    throw new Error(`mock: unexpected URL ${u}`);
  };
  return { fn, csvStore, overlay };
}

// ── Frozen copy of upsertRecordAndPersist()'s FIRST implementation
// (2026-12-25, commit 00e6695) -- read-modify-write of the shared CSV blob.
// Copied verbatim (helpers inlined) for reproduction purposes only; see
// this file's header comment. ──
function oldNowJstIso() {
  const jst = new Date(Date.now() + 9 * 60 * 60 * 1000);
  const pad = (n) => String(n).padStart(2, '0');
  return `${jst.getUTCFullYear()}-${pad(jst.getUTCMonth() + 1)}-${pad(jst.getUTCDate())}`
    + `T${pad(jst.getUTCHours())}:${pad(jst.getUTCMinutes())}:${pad(jst.getUTCSeconds())}+09:00`;
}
function oldCsvQuoteIfNeeded(value) {
  const s = value === null || value === undefined ? '' : String(value);
  if (/["\n\r,]/.test(s)) return `"${s.replace(/"/g, '""')}"`;
  return s;
}
function oldSerializeCsvRows(rows) {
  return `${rows.map((fields) => fields.map(oldCsvQuoteIfNeeded).join(',')).join('\n')}\n`;
}
async function oldEncodeGzipBase64(text) {
  const bytes = new TextEncoder().encode(text);
  const cs = new CompressionStream('gzip');
  const stream = new Blob([bytes]).stream().pipeThrough(cs);
  const compressed = new Uint8Array(await new Response(stream).arrayBuffer());
  let binary = '';
  for (let i = 0; i < compressed.length; i++) binary += String.fromCharCode(compressed[i]);
  return btoa(binary);
}
function oldParseCsvRows(csvText) {
  return csvText.trim().split('\n').map((line) => line.split(','));
}
async function oldUpstashGetCsv(env) {
  const url = String(env.UPSTASH_REDIS_REST_URL).replace(/\/+$/, '');
  const resp = await fetch(`${url}/get/${encodeURIComponent(RECORDS_CSV_KEY)}`, {
    headers: { Authorization: `Bearer ${env.UPSTASH_REDIS_REST_TOKEN}` },
  });
  const body = await resp.json();
  return csvFromRawResult(body.result);
}
async function oldUpstashSetCsv(env, blob) {
  const url = String(env.UPSTASH_REDIS_REST_URL).replace(/\/+$/, '');
  await fetch(`${url}/pipeline`, {
    method: 'POST',
    headers: { Authorization: `Bearer ${env.UPSTASH_REDIS_REST_TOKEN}`, 'Content-Type': 'application/json' },
    body: JSON.stringify([['SET', RECORDS_CSV_KEY, JSON.stringify(blob), 'EX', 365 * 24 * 3600]]),
  });
}
async function oldUpsertRecordAndPersist(env, { name, date, result, stop_cause, did_dry, collection_time, correction_reason }) {
  const csvText = await oldUpstashGetCsv(env);
  const rows = oldParseCsvRows(csvText).filter((fields) => !(fields.length === 1 && fields[0] === ''));
  let matchIndex = -1;
  for (let i = 1; i < rows.length; i++) {
    if (rows[i][0] === date && rows[i][1] === name) { matchIndex = i; break; }
  }
  const didDryCell = did_dry === true ? 'True' : did_dry === false ? 'False' : (did_dry ?? '');
  if (matchIndex !== -1) {
    const currentCount = parseInt(rows[matchIndex][7], 10) || 0;
    rows[matchIndex] = [date, name, result, stop_cause ?? '', didDryCell, collection_time ?? '', oldNowJstIso(), String(currentCount + 1), correction_reason ?? ''];
  } else {
    rows.push([date, name, result, stop_cause ?? '', didDryCell, collection_time ?? '', oldNowJstIso(), '0', '']);
  }
  const blob = await oldEncodeGzipBase64(oldSerializeCsvRows(rows));
  await oldUpstashSetCsv(env, blob);
}

// Simulates Render's own _records_redis_save(): a FULL overwrite of
// hoshiba_records:csv built from whatever Render's own (separate,
// ephemeral) local-disk CSV holds -- entirely independent of, and with no
// knowledge of, anything written by the fallback since Render last loaded
// its own copy. `renderOwnRows` is literally Render's local CSV content at
// the moment of this call (header + data rows, as arrays of fields).
async function simulateRenderFullOverwrite(env, renderOwnRows) {
  const blob = await oldEncodeGzipBase64(oldSerializeCsvRows(renderOwnRows));
  await oldUpstashSetCsv(env, blob);
}

async function run() {
  // ── Race 1 (Render's full-overwrite clobber) ──

  await checkAsync(
    'reproduces_against_pre_fix_code_render_overwrite_erases_fallback_record',
    async () => {
      const { fn, csvStore } = makeSharedUpstashMock(`${RECORDS_HEADER}\n${['2026-06-01', 'H_B', '完全乾燥', '', 'True', '', '2026-06-01T00:00:00+09:00', '0', ''].join(',')}\n`);
      await withMockFetch(fn, async () => {
        const env = upstashEnv();
        // Pages writes spot C's record directly (old, pre-fix mechanism).
        await oldUpsertRecordAndPersist(env, { name: 'H_C', date: '2026-06-02', result: '完全乾燥' });
        let csv = csvFromRawResult(csvStore.value);
        assert.match(csv, /H_C/, 'sanity: C must be present right after the fallback write');

        // Render, still holding its OWN stale local CSV (only ever knew
        // about B), handles an unrelated /record for B and does its usual
        // FULL overwrite back to Upstash.
        await simulateRenderFullOverwrite(env, [
          RECORDS_HEADER.split(','),
          ['2026-06-01', 'H_B', '半乾燥', '', 'True', '', '2026-06-01T01:00:00+09:00', '1', ''],
        ]);

        csv = csvFromRawResult(csvStore.value);
        assert.doesNotMatch(csv, /H_C/, 'BUG (pre-fix): C is erased by Render\'s unrelated full-overwrite');
      });
    },
  );

  await checkAsync(
    'fixed_render_overwrite_cannot_touch_the_overlay',
    async () => {
      const { fn, overlay } = makeSharedUpstashMock(`${RECORDS_HEADER}\n${['2026-06-01', 'H_B', '完全乾燥', '', 'True', '', '2026-06-01T00:00:00+09:00', '0', ''].join(',')}\n`);
      await withMockFetch(fn, async () => {
        const env = upstashEnv();
        // Pages writes spot C's record through the ACTUAL current
        // fallback -- the overlay, a key Render never touches.
        await upsertRecordAndPersist(env, { name: 'H_C', date: '2026-06-02', result: '完全乾燥' });
        assert.ok(overlay.has('H_C|2026-06-02'), 'sanity: C must be present in the overlay right after the write');

        // The exact same unrelated Render full-overwrite as above.
        await simulateRenderFullOverwrite(env, [
          RECORDS_HEADER.split(','),
          ['2026-06-01', 'H_B', '半乾燥', '', 'True', '', '2026-06-01T01:00:00+09:00', '1', ''],
        ]);

        const rows = await readRecordsFallbackOverlay(env);
        const c = rows.find((r) => r.name === 'H_C' && r.date === '2026-06-02');
        assert.ok(c, 'FIXED: C must still be present in the overlay -- Render cannot touch a key it never writes to');
      });
    },
  );

  // ── Race 2 (lost update between two concurrent Pages-direct writes) ──

  await checkAsync(
    'reproduces_against_pre_fix_code_concurrent_writes_for_different_spots_lose_one',
    async () => {
      const { fn, csvStore } = makeSharedUpstashMock(`${RECORDS_HEADER}\n`);
      await withMockFetch(fn, async () => {
        const env = upstashEnv();
        // Manually orchestrate the race deterministically: both requests
        // read the SAME starting snapshot before either writes (exactly
        // what two genuinely concurrent requests racing a shared
        // read-modify-write would do), then write back in sequence.
        const base = await oldUpstashGetCsv(env);
        const rowsForC = oldParseCsvRows(base).filter((f) => !(f.length === 1 && f[0] === ''));
        rowsForC.push(['2026-06-03', 'H_C', '完全乾燥', '', 'True', '', oldNowJstIso(), '0', '']);
        const rowsForD = oldParseCsvRows(base).filter((f) => !(f.length === 1 && f[0] === ''));
        rowsForD.push(['2026-06-04', 'H_D', '完全乾燥', '', 'True', '', oldNowJstIso(), '0', '']);

        await oldUpstashSetCsv(env, await oldEncodeGzipBase64(oldSerializeCsvRows(rowsForC)));
        await oldUpstashSetCsv(env, await oldEncodeGzipBase64(oldSerializeCsvRows(rowsForD))); // lands second, overwrites C's write

        const csv = csvFromRawResult(csvStore.value);
        assert.match(csv, /H_D/);
        assert.doesNotMatch(csv, /H_C/, 'BUG (pre-fix): C is lost to D\'s concurrent write, even though both were different spots');
      });
    },
  );

  await checkAsync(
    'fixed_concurrent_overlay_writes_for_different_spots_both_land',
    async () => {
      const { fn, overlay } = makeSharedUpstashMock(`${RECORDS_HEADER}\n`);
      await withMockFetch(fn, async () => {
        const env = upstashEnv();
        // Genuinely concurrent (Promise.all, not sequential) fallback
        // writes for two DIFFERENT spots against the actual current
        // implementation.
        await Promise.all([
          upsertRecordAndPersist(env, { name: 'H_C', date: '2026-06-03', result: '完全乾燥' }),
          upsertRecordAndPersist(env, { name: 'H_D', date: '2026-06-04', result: '完全乾燥' }),
        ]);

        assert.ok(overlay.has('H_C|2026-06-03'), 'FIXED: C must land');
        assert.ok(overlay.has('H_D|2026-06-04'), 'FIXED: D must also land -- neither write can clobber the other\'s field');
      });
    },
  );

  console.log(`\n${passed} passed, ${failures} failed`);
  if (failures > 0) {
    process.exit(1);
  }
}

run();
