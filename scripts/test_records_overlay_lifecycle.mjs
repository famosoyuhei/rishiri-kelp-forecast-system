// Lifecycle of records held in the D1-fallback overlay: visible, correctable,
// deletable and mergeable (PR #43 read-only review, blocker 1), a bounded
// gate -> D1-write interval for /add and /delete (blocker 2), and mutual
// exclusion of operations on the same spot.
//
// Everything runs through the real route handlers against one stateful fake
// of Upstash + Render. The fake's EVAL reproduces the semantics of the two Lua
// scripts in functions/_shared/redis.js (archive entry, release lock).
import { deletedMarkCommand } from './fake_deleted_marks.mjs';
import assert from 'node:assert/strict';
import zlib from 'node:zlib';
import { onRequest as recordPost } from '../functions/record.js';
import { onRequest as recordPath } from '../functions/record/[[path]].js';
import { onRequest as deleteSpot } from '../functions/delete.js';
import { onRequest as addSpot } from '../functions/add.js';

// Optional so that this file still runs (and FAILS case by case) on the
// pre-fix tree.
const optional = async (p) => { try { return await import(p); } catch (_err) { return {}; } };
const { onRequest: recentRoute } = await optional('../functions/api/records/recent.js');
const { mergeAllOverlayRecords } = await optional('../functions/_shared/records_overlay.js');

const OVERLAY = 'hoshiba_records:d1_fallback_overlay';
const ARCHIVE = 'hoshiba_records:d1_fallback_overlay:archive';
const HEADER = 'date,name,result,stop_cause,did_dry,collection_time,recorded_at,correction_count,correction_reason';
const DAY = '2026-07-01';
const nowJst = () => `${new Date(Date.now() + 9 * 36e5).toISOString().slice(0, 19)}+09:00`;

function world({ d1 = [], csv = [] } = {}) {
  const w = {
    d1: new Set(d1), csv: new Set(csv), render: new Map(), hashes: { [OVERLAY]: new Map(), [ARCHIVE]: new Map() },
    marks: new Map(), locks: new Map(), persisted: true, hashDown: false, hangKey: null, beforeInsert: null,
  };
  const reply = (body, status = 200) => new Response(typeof body === 'string' ? body : JSON.stringify(body), { status });
  const redis = ([op, ...a]) => {
    const markReply = deletedMarkCommand([op, ...a], w.marks, w.hashes[OVERLAY]);
    if (markReply !== undefined) return markReply;
    if (op === 'SET' && a.includes('NX')) {
      if (w.locks.has(a[0])) return null;
      w.locks.set(a[0], a[1]);
      return 'OK';
    }
    if (op === 'EVAL' && a[1] === '1') {
      return w.locks.get(a[2]) === a[3] && w.locks.delete(a[2]) ? 1 : 0;
    }
    if (op === 'EVAL') {
      const [, , from, to, field, expected] = a;
      if (w.hashes[from].get(field) !== expected) return 0;
      w.hashes[to].set(field, expected);
      w.hashes[from].delete(field);
      return 1;
    }
    const h = w.hashes[a[0]];
    if (op === 'HGETALL') return [...h].flat();
    if (op === 'HGET') return h.get(a[1]) ?? null;
    if (op === 'HSET') { h.set(a[1], a[2]); return 1; }
    if (op === 'EXPIRE') return 1;
    throw new Error(`unexpected redis command ${op}`);
  };
  w.fetch = async (url, init = {}) => {
    const u = new URL(String(url));
    if (u.host === 'upstash.test') {
      if (w.hangKey && decodeURIComponent(u.pathname).includes(w.hangKey)) {
        return new Promise((_res, rej) => init.signal?.addEventListener('abort', () => rej(new Error('aborted'))));
      }
      if (w.onUpstash) await w.onUpstash(u, init);
      if (u.pathname.startsWith('/get/')) {
        if (u.pathname.includes('line_subscriptions')) return reply({ result: null });
        const rows = w.csvKeyFollowsRender ? [...w.render.values()].map((r) => `${r.date},${r.name},${r.result},,,,,0,\n`) : [];
        const blob = zlib.gzipSync(`${HEADER}\n${rows.join('')}`).toString('base64');
        return reply({ result: JSON.stringify(blob) });
      }
      if (w.hashDown) return reply({ error: 'down' }, 500);
      return reply(JSON.parse(init.body).map((c) => ({ result: redis(c) })));
    }
    const method = init.method || 'GET';
    if (u.pathname === '/api/records/recent') {
      if (new Headers(init.headers).get('X-Admin-Secret') !== 's') return reply({ status: 'unauthorized' }, 401);
      // Render really emits bare NaN here (pandas float columns).
      const rows = [...w.render.values()].map((r) => JSON.stringify(r).replaceAll('null', 'NaN'));
      return reply(`{"count":${rows.length},"records":[${rows}],"status":"ok"}`);
    }
    if (u.pathname === '/record') {
      const b = JSON.parse(typeof init.body === 'string' ? init.body : new TextDecoder().decode(init.body));
      if (w.onRenderRecord) await w.onRenderRecord();
      if (w.conflict) return reply({ status: 'error', restriction_type: 'record_conflict' }, 409);
      if (!w.csv.has(b.name) || w.marks.has(b.name)) return reply({ status: 'error', message: `干場 '${b.name}' は存在しません。先に干場を登録してください。` }, 400);
      const key = `${b.name}|${b.date}`;
      const old = w.render.get(key);
      w.render.set(key, {
        date: b.date, name: b.name, result: b.result, stop_cause: b.stop_cause ?? null, did_dry: b.did_dry ?? null,
        collection_time: b.collection_time ?? null, recorded_at: nowJst(),
        correction_count: old ? old.correction_count + 1 : 0, correction_reason: old ? b.correction_reason ?? null : null,
      });
      if (!w.persisted) return reply({ status: 'error', message: '記録を確実に保存できませんでした。', redis_persisted: false }, 503);
      return reply({ status: 'success', message: `記録が${old ? '更新' : '追加'}されました`, redis_persisted: true });
    }
    const [, , name, date] = u.pathname.split('/');
    const row = w.render.get(`${name}|${date}`);
    if (method === 'DELETE') {
      if (new Headers(init.headers).get('X-Admin-Secret') !== 's') return reply({ status: 'unauthorized' }, 401);
      if (!row) return reply({ status: 'error', message: '指定の記録が見つかりません' }, 404);
      w.render.delete(`${name}|${date}`);
      return reply({ status: 'success', removed: row, redis_persisted: true });
    }
    return reply(row ? { exists: true, record: row } : { exists: false });
  };
  w.env = {
    SPOTS_D1_ENABLED: 'true', SPOTS_D1_WRITES_ENABLED: 'true', RENDER_ORIGIN: 'http://render.test',
    UPSTASH_REDIS_REST_URL: 'http://upstash.test', UPSTASH_REDIS_REST_TOKEN: 't',
    SPOTS_DB: {
      prepare(sql) {
        let args = [];
        return {
          bind(...x) { args = x; return this; },
          async first() { if (w.onLookup) w.onLookup(); return w.d1.has(args[0]) ? { name: args[0] } : null; },
          async run() {
            if (sql.startsWith('DELETE')) return { meta: { changes: w.d1.delete(args[0]) ? 1 : 0 } };
            w.d1.add(args[0]);
            return { meta: { changes: 1 } };
          },
        };
      },
    },
  };
  return w;
}

const post = (w, route, path, body) => route({
  request: new Request(`http://pages.test${path}`, { method: 'POST', body: JSON.stringify(body) }), env: w.env,
});
const byPath = (w, method, name, headers = {}) => recordPath({
  request: new Request(`http://pages.test/record/${name}/${DAY}`, { method, headers }), env: w.env, params: { path: [name, DAY] },
});
const record = (w, name, result, extra = {}) => post(w, recordPost, '/record', { name, date: DAY, result, ...extra });
const field = (name) => `${name}|${DAY}`;

let passed = 0;
let failed = 0;
async function check(name, fn) {
  const realFetch = globalThis.fetch;
  const realNow = Date.now;
  try {
    await fn((w) => { globalThis.fetch = w.fetch; return w; });
    passed += 1;
    console.log(`PASS: ${name}`);
  } catch (err) {
    failed += 1;
    console.log(`FAIL: ${name}\n  ${err.message.split('\n')[0]}`);
  } finally {
    globalThis.fetch = realFetch;
    Date.now = realNow;
  }
}

// ── Blocker 1 ──
await check('get_returns_overlay_record', async (use) => {
  const w = use(world({ d1: ['H_C'] }));
  assert.equal((await record(w, 'H_C', '完全乾燥')).status, 200);
  const body = await (await byPath(w, 'GET', 'H_C')).json();
  assert.equal(body.exists, true);
  assert.equal(body.record.result, '完全乾燥');
});

await check('get_reports_an_error_instead_of_exists_false_when_overlay_is_unreadable', async (use) => {
  const w = use(world({ d1: ['H_C'] }));
  w.hashDown = true;
  assert.equal((await byPath(w, 'GET', 'H_C')).status, 503);
});

await check('get_still_serves_render_record_when_overlay_is_unreadable', async (use) => {
  const w = use(world({ d1: ['H_B'], csv: ['H_B'] }));
  await record(w, 'H_B', '半乾燥');
  w.hashDown = true;
  const r = await byPath(w, 'GET', 'H_B');
  assert.equal(r.status, 200);
  assert.equal((await r.json()).record.result, '半乾燥');
});

await check('get_with_d1_off_is_a_plain_render_proxy', async (use) => {
  const w = use(world({ d1: ['H_C'] }));
  await record(w, 'H_C', '完全乾燥');
  w.env.SPOTS_D1_ENABLED = undefined;
  assert.deepEqual(await (await byPath(w, 'GET', 'H_C')).json(), { exists: false });
});

await check('admin_delete_removes_overlay_record_and_unblocks_spot_delete', async (use) => {
  const w = use(world({ d1: ['H_C'] }));
  await record(w, 'H_C', '完全乾燥');
  assert.equal((await post(w, deleteSpot, '/delete', { name: 'H_C' })).status, 403);
  assert.equal((await byPath(w, 'DELETE', 'H_C', { 'X-Admin-Secret': 's' })).status, 200);
  assert.ok(w.hashes[ARCHIVE].has(field('H_C')), 'the removed record is archived, not destroyed');
  assert.equal((await post(w, deleteSpot, '/delete', { name: 'H_C' })).status, 207);
});

await check('unauthorized_delete_leaves_overlay_untouched', async (use) => {
  const w = use(world({ d1: ['H_C'] }));
  await record(w, 'H_C', '完全乾燥');
  assert.equal((await byPath(w, 'DELETE', 'H_C')).status, 401);
  assert.ok(w.hashes[OVERLAY].has(field('H_C')));
});

await check('recent_list_includes_overlay_records_and_keeps_auth', async (use) => {
  assert.ok(recentRoute, 'functions/api/records/recent.js does not exist');
  const w = use(world({ d1: ['H_C', 'H_B'], csv: ['H_B'] }));
  await record(w, 'H_C', '完全乾燥');
  await record(w, 'H_B', '半乾燥');
  const get = (headers) => recentRoute({ request: new Request('http://pages.test/api/records/recent', { headers }), env: w.env });
  assert.equal((await get({})).status, 401);
  const body = await (await get({ 'X-Admin-Secret': 's' })).json();
  assert.deepEqual(body.records.map((r) => r.name).sort(), ['H_B', 'H_C']);
  assert.equal(body.count, 2);
});

await check('missing_upstash_settings_are_an_error_not_an_absent_record', async (use) => {
  const w = use(world({ d1: ['H_C', 'H_B'], csv: ['H_B'] }));
  await record(w, 'H_C', '完全乾燥'); // overlay only
  await record(w, 'H_B', '半乾燥'); // Render only
  delete w.env.UPSTASH_REDIS_REST_URL;
  const missing = await byPath(w, 'GET', 'H_C');
  assert.deepEqual([missing.status, (await missing.json()).exists], [503, undefined]);
  assert.equal((await (await byPath(w, 'GET', 'H_B')).json()).exists, true, "Render's own record is still shown");
  const recent = (headers) => recentRoute({ request: new Request('http://pages.test/api/records/recent', { headers }), env: w.env });
  assert.equal((await recent({ 'X-Admin-Secret': 's' })).status, 500);
  assert.equal((await recent({})).status, 401);
  assert.equal((await byPath(w, 'DELETE', 'H_B', { 'X-Admin-Secret': 's' })).status, 500);
  assert.ok(w.render.has(field('H_B')), 'nothing may be deleted by half');
  w.env.SPOTS_D1_ENABLED = 'false';
  assert.equal((await byPath(w, 'GET', 'H_C')).status, 200, 'D1 off: plain proxy as before');
});

await check('correction_after_csv_export_updates_one_single_record', async (use) => {
  const w = use(world({ d1: ['H_C'] }));
  await record(w, 'H_C', '完全乾燥');
  w.csv.add('H_C'); // manual CSV export + deploy
  const body = await (await record(w, 'H_C', 'ほぼ乾燥なし', { correction_reason: 'その他' })).json();
  assert.match(body.message, /更新/);
  assert.equal(w.render.get(field('H_C')).result, 'ほぼ乾燥なし');
  assert.equal(w.render.get(field('H_C')).correction_count, 1);
  assert.equal(w.hashes[OVERLAY].size, 0, 'no contradictory copy may remain in the overlay');
});

await check('merge_moves_exported_records_and_keeps_pending_ones', async (use) => {
  assert.ok(mergeAllOverlayRecords, 'no merge path exists');
  const w = use(world({ d1: ['H_C', 'H_D'] }));
  await record(w, 'H_C', '完全乾燥');
  await record(w, 'H_D', '半乾燥');
  w.csv.add('H_C');
  const dry = await mergeAllOverlayRecords(w.env, { apply: false });
  assert.equal(dry.remaining, 2);
  assert.equal(w.render.size, 0, 'dry run must not write');
  const out = await mergeAllOverlayRecords(w.env, { apply: true });
  assert.equal(out.remaining, 1);
  assert.equal(w.render.get(field('H_C')).result, '完全乾燥');
  assert.deepEqual([...w.hashes[OVERLAY].keys()], [field('H_D')]);
});

await check('merge_keeps_overlay_copy_when_render_did_not_persist', async (use) => {
  assert.ok(mergeAllOverlayRecords, 'no merge path exists');
  const w = use(world({ d1: ['H_C'] }));
  await record(w, 'H_C', '完全乾燥');
  w.csv.add('H_C');
  w.persisted = false;
  assert.equal((await mergeAllOverlayRecords(w.env, { apply: true })).remaining, 1);
  assert.ok(w.hashes[OVERLAY].has(field('H_C')));
});

await check('merge_keeps_overlay_copy_when_render_reports_a_conflict', async (use) => {
  const w = use(world({ d1: ['H_C'] }));
  await record(w, 'H_C', '完全乾燥');
  w.csv.add('H_C');
  w.conflict = true;
  const { results, remaining } = await mergeAllOverlayRecords(w.env, { apply: true });
  assert.deepEqual([results[0].outcome, remaining], ['render_conflict', 1]);
  w.conflict = false; // the other change is there now, and newer than our copy
  w.render.set(field('H_C'), { date: DAY, name: 'H_C', result: '半乾燥', recorded_at: '2099-01-01T00:00:00+09:00', correction_count: 0 });
  assert.equal((await mergeAllOverlayRecords(w.env, { apply: true })).results[0].outcome, 'superseded');
  assert.equal(w.render.get(field('H_C')).result, '半乾燥');
});

await check('merge_never_overwrites_a_newer_render_record', async (use) => {
  assert.ok(mergeAllOverlayRecords, 'no merge path exists');
  const w = use(world({ d1: ['H_C'], csv: ['H_C'] }));
  const row = { date: DAY, name: 'H_C', result: '完全乾燥', recorded_at: '2026-07-01T10:00:00+09:00', correction_count: 0 };
  w.hashes[OVERLAY].set(field('H_C'), JSON.stringify(row));
  w.render.set(field('H_C'), { ...row, result: '半乾燥', recorded_at: '2026-07-01T11:00:00+09:00' });
  assert.equal((await mergeAllOverlayRecords(w.env, { apply: true })).remaining, 0);
  assert.equal(w.render.get(field('H_C')).result, '半乾燥');
  assert.ok(w.hashes[ARCHIVE].has(field('H_C')));
});

await check('corrupt_overlay_value_still_blocks_spot_delete', async (use) => {
  const w = use(world({ d1: ['H_C'] }));
  w.hashes[OVERLAY].set(field('H_C'), '{broken');
  assert.equal((await post(w, deleteSpot, '/delete', { name: 'H_C' })).status, 403);
});

// ── Blocker 2 ──
await check('delete_does_not_hang_on_a_stalled_upstash_read', async (use) => {
  const w = use(world({ d1: ['H_C'] }));
  w.hangKey = 'line_subscriptions';
  const r = await Promise.race([
    post(w, deleteSpot, '/delete', { name: 'H_C' }),
    new Promise((res) => { setTimeout(() => res(null), 7000); }),
  ]);
  assert.ok(r, '/delete was still in flight after 7s');
  assert.equal(r.status, 500);
  assert.ok(w.d1.has('H_C'));
});

for (const [label, route, body, spots] of [
  ['delete', deleteSpot, { name: 'H_C' }, ['H_C']],
  ['add', addSpot, { lat: 45.12, lon: 141.25 }, []],
]) {
  // eslint-disable-next-line no-await-in-loop
  await check(`${label}_refuses_to_write_after_the_deadline`, async (use) => {
    const w = use(world({ d1: spots }));
    const before = [...w.d1];
    const realNow = Date.now;
    // The D1 lookup "takes" 60 s: the clock jumps while it is in flight.
    w.onLookup = () => { Date.now = () => realNow() + 60_000; };
    const r = await post(w, route, `/${label}`, body);
    assert.deepEqual([...w.d1], before, 'the late write must not land');
    assert.equal(r.status, 503);
    assert.equal((await r.json()).restriction_type, 'd1_write_deadline_exceeded');
  });
}

// ── Same-spot mutual exclusion ──
await check('record_during_delete_cannot_leave_an_orphan_record', async (use) => {
  const w = use(world({ d1: ['H_C'] }));
  let recording;
  // /delete has already seen "no records" when the record request arrives.
  w.onUpstash = async (u) => {
    if (!u.pathname.includes('line_subscriptions') || recording) return;
    recording = record(w, 'H_C', '完全乾燥');
    await new Promise((res) => { setTimeout(res, 300); });
  };
  const deleted = await post(w, deleteSpot, '/delete', { name: 'H_C' });
  const recorded = await recording;
  assert.equal(deleted.status, 207);
  assert.equal(recorded.status, 400, 'the record must be refused, not acknowledged');
  assert.equal(w.hashes[OVERLAY].size, 0);
});

await check('delete_during_record_is_refused', async (use) => {
  const w = use(world({ d1: ['H_B'], csv: ['H_B'] }));
  const inner = w.fetch;
  let deleting;
  // The record is on its way to Render when /delete starts its checks.
  globalThis.fetch = async (url, init) => {
    if (String(url) === 'http://render.test/record') {
      deleting = post(w, deleteSpot, '/delete', { name: 'H_B' });
      await Promise.race([deleting, new Promise((res) => { setTimeout(res, 300); })]);
    }
    return inner(url, init);
  };
  // Render's save is reflected in the CSV key that /delete reads.
  w.csvKeyFollowsRender = true;
  assert.equal((await record(w, 'H_B', '完全乾燥')).status, 200);
  assert.equal((await deleting).status, 403);
  assert.ok(w.d1.has('H_B'));
});

await check('concurrent_corrections_count_every_correction', async (use) => {
  const w = use(world({ d1: ['H_C'] }));
  w.onUpstash = () => new Promise((res) => { setTimeout(res, 5); });
  const all = await Promise.all(Array.from({ length: 8 }, () => record(w, 'H_C', '完全乾燥')));
  assert.ok(all.every((r) => r.status === 200));
  assert.equal(JSON.parse(w.hashes[OVERLAY].get(field('H_C'))).correction_count, 7);
});

await check('lock_is_released_after_every_outcome', async (use) => {
  const w = use(world({ d1: ['H_C'] }));
  await record(w, 'H_C', '完全乾燥');
  await record(w, 'H_NONE', '完全乾燥');
  await record(w, 'H_C', '無効な値');
  await post(w, deleteSpot, '/delete', { name: 'H_C' }); // 403
  assert.equal(w.locks.size, 0);
});

await check('held_lock_yields_409_and_changes_nothing', async (use) => {
  const w = use(world({ d1: ['H_C'] }));
  w.locks.set('lock:spot:H_C', 'someone-else');
  const [r, d] = await Promise.all([record(w, 'H_C', '完全乾燥'), post(w, deleteSpot, '/delete', { name: 'H_C' })]);
  assert.deepEqual([r.status, d.status], [409, 409]);
  assert.equal(w.hashes[OVERLAY].size, 0);
  assert.ok(w.d1.has('H_C'));
  assert.equal(w.locks.get('lock:spot:H_C'), 'someone-else');
});

await check('upstash_outage_does_not_stop_normal_recording', async (use) => {
  const w = use(world({ d1: ['H_B'], csv: ['H_B'] }));
  w.hashDown = true;
  assert.equal((await record(w, 'H_B', '半乾燥')).status, 200);
  assert.equal((await post(w, deleteSpot, '/delete', { name: 'H_B' })).status, 500, 'but deleting stays blocked');
});

// ── Deleted-spot marks: no orphan record even when the lock does not help ──
const spotAndRecord = (w, name) => [
  w.d1.has(name), w.render.has(field(name)) || w.hashes[OVERLAY].has(field(name)),
];
const lockSet = (init) => typeof init.body === 'string' && init.body.includes('"SET","lock:spot:');

for (const csv of [[], ['H_C']]) {
  await check(`one_failed_lock_request_cannot_leave_an_orphan_record (${csv.length ? 'Render' : 'overlay'})`, async (use) => {
    const w = use(world({ d1: ['H_C'], csv }));
    w.csvKeyFollowsRender = true;
    let deletion;
    w.onUpstash = async (_u, init) => {
      if (!deletion && lockSet(init)) {
        deletion = post(w, deleteSpot, '/delete', { name: 'H_C' });
        throw new Error('transient');
      }
      if (deletion) await new Promise((res) => { setTimeout(res, 3); });
    };
    // Slow enough for /delete to have looked for records and found none.
    w.onRenderRecord = () => new Promise((res) => { setTimeout(res, 15); });
    await record(w, 'H_C', '完全乾燥');
    await deletion;
    const [spot, rec] = spotAndRecord(w, 'H_C');
    assert.ok(spot || !rec, 'a record was left without its spot');
  });
}

await check('render_save_arriving_after_the_delete_is_refused', async (use) => {
  const w = use(world({ d1: ['H_C'], csv: ['H_C'] }));
  assert.equal((await post(w, deleteSpot, '/delete', { name: 'H_C' })).status, 207);
  const late = await w.fetch('http://render.test/record', { method: 'POST', body: JSON.stringify({ name: 'H_C', date: DAY, result: '完全乾燥' }) });
  assert.equal(late.status, 400);
  assert.deepEqual(spotAndRecord(w, 'H_C'), [false, false]);
});

await check('record_saved_between_check_and_mark_blocks_the_delete_and_leaves_no_mark', async (use) => {
  const w = use(world({ d1: ['H_C'], csv: ['H_C'] }));
  w.csvKeyFollowsRender = true;
  w.onUpstash = async (_u, init) => {
    if (typeof init.body === 'string' && init.body.includes('"HSET","spots:d1_deleted"')) {
      w.render.set(field('H_C'), { name: 'H_C', date: DAY, result: '完全乾燥' });
    }
  };
  assert.equal((await post(w, deleteSpot, '/delete', { name: 'H_C' })).status, 403);
  assert.deepEqual([...spotAndRecord(w, 'H_C'), w.marks.size], [true, true, 0]);
});

await check('spot_added_again_accepts_records', async (use) => {
  const w = use(world());
  const add = async () => (await (await post(w, addSpot, '/add', { lat: 45.2, lon: 141.2 })).json()).spot?.name;
  const name = await add();
  assert.equal((await post(w, deleteSpot, '/delete', { name })).status, 207);
  assert.equal(w.marks.size, 1);
  assert.equal(await add(), name);
  assert.equal(w.marks.size, 0);
  assert.equal((await record(w, name, '完全乾燥')).status, 200);
});

await check('stale_mark_is_removed_only_once_no_delete_can_be_pending', async (use) => {
  const w = use(world({ d1: ['H_C'], csv: ['H_C'] }));
  w.marks.set('H_C', `${Date.now()}:x`);
  assert.equal((await record(w, 'H_C', '完全乾燥')).status, 409);
  w.marks.set('H_C', `${Date.now() - 121_000}:x`);
  assert.equal((await record(w, 'H_C', '完全乾燥')).status, 200);
  assert.deepEqual([w.marks.size, w.render.size, w.hashes[OVERLAY].size], [0, 1, 0]);
});

await check('delete_with_unknown_d1_outcome_keeps_the_mark', async (use) => {
  const w = use(world({ d1: ['H_C'], csv: ['H_C'] }));
  const { prepare } = w.env.SPOTS_DB;
  w.env.SPOTS_DB.prepare = (sql) => {
    const s = prepare(sql);
    if (sql.startsWith('DELETE')) s.run = async () => { throw new Error('connection lost'); };
    return s;
  };
  assert.equal((await post(w, deleteSpot, '/delete', { name: 'H_C' })).status, 500);
  assert.equal(w.marks.size, 1);
});

console.log(`\n${passed} passed, ${failed} failed`);
process.exit(failed ? 1 : 0);
