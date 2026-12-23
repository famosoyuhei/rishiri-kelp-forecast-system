// checkExistingRecord() in kelp_drying_map.html must not present a failed
// lookup as "no record", nor show an answer for a date no longer selected.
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
  });
  vm.runInContext(html.slice(start, end), context);
  await context.checkExistingRecord('H_1', '2026-08-01');
  const notice = elements.existingRecordNotice;
  return { notice: notice.style.display === 'none' ? '' : notice.innerHTML, canEnter: elements.recordStep1.style.display === 'block' };
}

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
