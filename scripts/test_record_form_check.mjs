// checkExistingRecord() in kelp_drying_map.html must not present a failed
// lookup as "no record", nor show an answer for a date no longer selected.
// submitRecord() must not report plain success for a record that was not
// persisted (redis_persisted: false): it disappears on Render's next deploy.
// What happens to such a record is tested in test_offline_record_sync.mjs.
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import vm from 'node:vm';

const html = readFileSync(process.env.MAP_HTML || new URL('../kelp_drying_map.html', import.meta.url), 'utf8');
const start = html.indexOf('async function checkExistingRecord(');
const end = html.indexOf('function _startCorrection(', start);
assert.ok(start > 0 && end > start, 'checkExistingRecord() not found');

const WARNING = /確認できませんでした/;
const reply = (status, body) => async () => new Response(body, { status });

async function lookup(fetch, { changeDateTo } = {}) {
  const elements = {
    existingRecordNotice: { style: { display: 'none' }, innerHTML: '' },
    recordStep1: { style: { display: 'block' } },
    recordDate: { value: '2026-08-01' },
  };
  const context = vm.createContext({
    fetch: async (url) => {
      if (changeDateTo) elements.recordDate.value = changeDateTo;
      return fetch(url);
    },
    document: { getElementById: (id) => elements[id] },
    console: { error() {} },
    hoshibaSpots: [{ name: 'H_1' }],
    currentRecordSpotIndex: 0,
    recordState: {},
  });
  vm.runInContext(html.slice(start, end), context);
  await context.checkExistingRecord('H_1', '2026-08-01');
  const notice = elements.existingRecordNotice;
  return { notice: notice.style.display === 'none' ? '' : notice.innerHTML, canEnter: elements.recordStep1.style.display === 'block' };
}

// The form is opened, closed and opened again; the first answer comes last.
async function reopened() {
  const elements = { existingRecordNotice: { style: {} }, recordStep1: { style: {} }, recordDate: { value: '2026-08-01' } };
  const answers = [];
  const context = vm.createContext({
    fetch: () => new Promise((done) => { answers.push((record) => done(new Response(JSON.stringify({ exists: true, record })))); }),
    document: { getElementById: (id) => elements[id] },
    console: { error() {} },
    hoshibaSpots: [{ name: 'H_1' }],
    currentRecordSpotIndex: 0,
    recordState: {},
  });
  vm.runInContext(html.slice(start, end), context);
  const first = context.checkExistingRecord('H_1', '2026-08-01');
  context.recordState = {};
  const second = context.checkExistingRecord('H_1', '2026-08-01');
  answers[1]({ result: '完全乾燥' });
  await second;
  answers[0]({ result: '半乾燥' });
  await first;
  return { seen: context.recordState.seen.result, notice: elements.existingRecordNotice.innerHTML };
}

async function submit(fetch) {
  const from = html.indexOf('async function submitRecord(');
  const to = html.indexOf('function closeRecordForm(', from);
  assert.ok(from > 0 && to > from, 'submitRecord() not found');
  const sync = html.slice(html.indexOf('const PENDING_KEY = '), html.indexOf('// オンライン/オフラインイベント監視'));
  const stored = {};
  const seen = { alerts: [], closed: false, waiting: () => JSON.parse(stored.pendingSyncData ?? '[]').length };
  const context = vm.createContext({
    fetch,
    AbortController,
    setTimeout: () => 0,
    clearTimeout() {},
    console: { error() {} },
    navigator: { onLine: true },
    localStorage: { getItem: (key) => stored[key] ?? null, setItem: (key, value) => { stored[key] = value; } },
    document: { getElementById: () => ({ value: '2026-08-01', style: {} }) },
    alert: (text) => seen.alerts.push(text),
    closeRecordForm: () => { seen.closed = true; },
    hoshibaSpots: [{ name: 'H_1' }],
    currentRecordSpotIndex: 0,
    recordState: { result: '完全乾燥', stopCause: null, didDry: null, isCorrection: false },
  });
  vm.runInContext(sync + html.slice(from, to), context);
  await context.submitRecord();
  return seen;
}
const saved = (extra) => reply(200, JSON.stringify({ status: 'success', message: '記録が追加されました', ...extra }));

const failures = {
  'HTTP 500': reply(500, '{"status":"error","message":"x"}'),
  'HTTP 503': reply(503, '{"status":"error","message":"x"}'),
  'HTML error page': reply(502, '<html>'),
  'no connection': async () => { throw new TypeError('Failed to fetch'); },
};
const found = reply(200, '{"exists":true,"record":{"result":"完全乾燥"}}');
const cases = [
  ...Object.entries(failures).map(([name, fetch]) => [`${name} warns and keeps entry possible`, async () => {
    const { notice, canEnter } = await lookup(fetch);
    assert.match(notice, WARNING);
    assert.equal(canEnter, true);
  }]),
  ['no record shows no notice', async () => {
    assert.deepEqual(await lookup(reply(200, '{"exists":false}')), { notice: '', canEnter: true });
  }],
  ['an existing record is shown', async () => {
    const { notice, canEnter } = await lookup(found);
    assert.match(notice, /完全乾燥/);
    assert.doesNotMatch(notice, WARNING);
    assert.equal(canEnter, false);
  }],
  ...[['record', found], ['error', failures['HTTP 500']]].map(([name, fetch]) => [`late ${name} for another date is ignored`, async () => {
    assert.deepEqual(await lookup(fetch, { changeDateTo: '2026-08-02' }), { notice: '', canEnter: true });
  }]),
  ['a late answer from before the form was reopened is ignored', async () => {
    const { seen, notice } = await reopened();
    assert.equal(seen, '完全乾燥');
    assert.match(notice, /完全乾燥/);
  }],
  ['a record that was not persisted is not reported as plain success', async () => {
    const { alerts, waiting } = await submit(reply(503, '{"status":"error","message":"x","redis_persisted":false}'));
    assert.equal(alerts.length, 1);
    assert.match(alerts[0], /サーバーへの保存は、まだ確認できていません/);
    assert.doesNotMatch(alerts[0], /✅/);
    assert.equal(waiting(), 1, 'the record must be kept for another try');
  }],
  ...[{ redis_persisted: true }, {}].map((extra) => [`success is reported for ${JSON.stringify(extra)}`, async () => {
    const { alerts, closed, waiting } = await submit(saved(extra));
    assert.deepEqual([alerts, closed, waiting()], [['✅ 記録が追加されました'], true, 0]);
  }]),
];

let failed = 0;
for (const [name, run] of cases) {
  try {
    await run();
    console.log(`PASS: ${name}`);
  } catch (err) {
    failed += 1;
    console.log(`FAIL: ${name}\n  ${err.message.split('\n')[0]}`);
  }
}
console.log(`\n${cases.length - failed} passed, ${failed} failed`);
process.exit(failed ? 1 : 0);
