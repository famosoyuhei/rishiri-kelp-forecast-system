// A drying record that could not be saved on the server must stay on the device
// and be sent later: once, in the right order, and without endless retries.
//
//   node scripts/test_offline_record_sync.mjs
//
// Runs the page's own code (kelp_drying_map.html, or MAP_HTML) with a fake
// network, fake storage and fake timers. Nothing leaves this process.
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import vm from 'node:vm';

const html = readFileSync(process.env.MAP_HTML || new URL('../kelp_drying_map.html', import.meta.url), 'utf8');
function slice(from, to) {
  const start = html.search(from);
  const end = html.indexOf(to, start);
  assert.ok(start > 0 && end > start, `${from} not found`);
  return html.slice(start, end);
}
// The queue with its start-up code, and the form's submit handler.
const code = slice(/let pendingSyncData = |const PENDING_KEY = /, '// フィードバック送信機能')
  + slice(/async function submitRecord\(/, 'function closeRecordForm(');

const KEY = 'pendingSyncData';
const MINUTE = 60 * 1000;
const reply = (status, body) => () => new Response(typeof body === 'string' ? body : JSON.stringify(body), { status });
const saved = reply(200, { status: 'success', message: '記録が追加されました', redis_persisted: true });
const notPersisted = reply(503, { status: 'error', message: '確実に保存できませんでした', redis_persisted: false });
const badInput = reply(400, { status: 'error', message: '無効な記録結果です' });
const changedSince = reply(409, { status: 'error', message: '別の操作で先に更新', restriction_type: 'record_conflict' });
const noConnection = () => { throw new TypeError('Failed to fetch'); };
const stored = (action, result) => ({ action, record: { name: 'H_1', date: '2026-08-01', result, recorded_at: 'now' } });
const settle = async () => { for (let i = 0; i < 20; i++) await new Promise(setImmediate); };

// navigator.locks, shared by the tabs that share a storage.
const lockQueues = new WeakMap();
function locksFor(storage) {
  if (!lockQueues.has(storage)) lockQueues.set(storage, new Map());
  const held = lockQueues.get(storage);
  return {
    async request(name, { ifAvailable }, run) {
      if (held.has(name) && ifAvailable) return run(null);
      while (held.has(name)) await held.get(name);
      let release;
      held.set(name, new Promise(done => { release = done; }));
      try { return await run({ name }); } finally { held.delete(name); release(); }
    },
  };
}

// One opened tab. Pass the storage of another one to "reload" it or to open a second tab.
async function open({ storage = new Map(), online = true, server = saved, locks = true } = {}) {
  const page = { storage, server, online, posts: [], alerts: [], confirms: [], answer: true, closed: 0, now: Date.UTC(2026, 7, 1), full: false };
  const timers = new Map();
  const listeners = {};
  const elements = {};
  const element = id => (elements[id] ??= { style: {}, value: '', textContent: '' });
  element('recordDate').value = '2026-08-01';
  let timerId = 0;
  const context = vm.createContext({
    AbortController,
    console: { log() {}, error() {} },
    Date: class extends Date { constructor(...a) { super(...(a.length ? a : [page.now])); } static now() { return page.now; } },
    navigator: { get onLine() { return page.online; }, locks: locks ? locksFor(storage) : undefined },
    localStorage: {
      getItem: key => storage.get(key) ?? null,
      setItem: (key, value) => { if (page.locked || (page.full && String(value).length > (storage.get(key) ?? '').length)) throw new Error('QuotaExceededError'); storage.set(key, String(value)); },
      removeItem: key => storage.delete(key),
    },
    setTimeout: (run, delay = 0) => { timers.set(++timerId, { run, at: page.now + delay }); return timerId; },
    clearTimeout: id => timers.delete(id),
    fetch: async (url, init) => {
      page.posts.push({ url, method: init.method, body: JSON.parse(init.body) });
      assert.ok(page.posts.length < 200, 'endless retry');
      const { signal } = init;
      const answer = Promise.resolve().then(() => page.server(page.posts.at(-1)));
      return signal ? Promise.race([answer, new Promise((_, no) => signal.addEventListener('abort', () => no(signal.reason)))]) : answer;
    },
    window: { addEventListener: (type, run) => { listeners[type] = run; } },
    document: { getElementById: element, addEventListener: (type, run) => { listeners[type] = run; } },
    alert: text => { page.alerts.push(text); assert.ok(page.alerts.length < 50, 'endless alerts'); },
    confirm: text => { page.confirms.push(text); return page.answer; },
    closeRecordForm: () => { page.closed++; },
    initializeDisclaimerDialog() {}, addHoshibaMarkers() {}, scheduleJMAWarningPolling() {},
    hoshibaSpots: [{ name: 'H_1', district: '沓形', buraku: '泉町' }, { name: 'H_2', district: '沓形', buraku: '本町' }],
    currentRecordSpotIndex: 0,
    recordState: {},
  });
  page.status = () => element('statusText').textContent;
  page.tapStatus = () => element('connectionStatus').onclick?.();
  page.queue = () => JSON.parse(storage.get(KEY) ?? '[]');
  page.enter = async (result, { spot = 0, date = '2026-08-01', ...rest } = {}) => {
    context.currentRecordSpotIndex = spot;
    context.recordState = { result, stopCause: null, didDry: null, isCorrection: false, seen: page.seen ?? null, ...rest };
    element('recordDate').value = date;
    const done = context.submitRecord();
    page.now += 1; // the next entry is a later one
    await settle();
    return done;
  };
  page.see = record => { page.seen = record; };
  page.go = async online => { page.online = online; listeners[online ? 'online' : 'offline'](); await settle(); };
  page.wait = async ms => {
    const end = page.now + ms;
    for (;;) {
      const [id, timer] = [...timers].filter(([, t]) => t.at <= end).sort((a, b) => a[1].at - b[1].at)[0] ?? [];
      if (!timer) break;
      page.now = Math.max(page.now, timer.at);
      timers.delete(id);
      timer.run();
      await settle();
    }
    page.now = end;
  };
  vm.runInContext(code, context);
  listeners.DOMContentLoaded();
  await settle();
  return page;
}
const offlinePage = options => open({ online: false, server: noConnection, ...options });
const results = page => page.posts.map(post => post.body.result);

const cases = {
  'a record entered offline is kept, and the message does not claim it was saved': async () => {
    const page = await offlinePage();
    await page.enter('半乾燥', { stopCause: '雨が降った' });
    assert.equal(page.queue().length, 1);
    assert.equal(page.alerts.length, 1);
    assert.match(page.alerts[0], /仮保存しました/);
    assert.match(page.alerts[0], /送信待ち1件/);
    assert.doesNotMatch(page.alerts[0], /✅|保存完了/);
    assert.match(page.status(), /オフライン.*1件/);
    assert.equal(page.closed, 1);
  },
  'it is sent with every field when the connection returns, then forgotten': async () => {
    const page = await offlinePage();
    await page.enter('ほぼ乾燥なし', { stopCause: '雨が降った', didDry: '干した' });
    page.posts.length = 0;
    page.now += 10 * MINUTE;
    page.server = saved;
    await page.go(true);
    assert.equal(page.posts.length, 1);
    const { url, method, body } = page.posts[0];
    assert.deepEqual([url, method], ['/record', 'POST']);
    assert.deepEqual(body, {
      name: 'H_1', date: '2026-08-01', result: 'ほぼ乾燥なし', stop_cause: '雨が降った', did_dry: '干した',
      collection_time: null, correction_reason: null, seen_record: null,
    });
    assert.deepEqual(page.queue(), []);
    assert.equal(page.status(), 'オンライン');
    await page.wait(24 * 60 * MINUTE);
    assert.equal(page.posts.length, 1);
  },
  'it survives a reload and is sent at start-up': async () => {
    const before = await offlinePage();
    await before.enter('完全乾燥');
    const still = await offlinePage({ storage: before.storage });
    assert.equal(still.queue().length, 1);
    assert.equal(still.posts.length, 0, 'nothing is sent without a connection');
    const page = await open({ storage: before.storage });
    assert.deepEqual(results(page), ['完全乾燥']);
    assert.deepEqual(page.queue(), []);
  },
  ...Object.fromEntries([
    ['redis_persisted: false', notPersisted],
    ['HTTP 200 with redis_persisted: false', reply(200, { status: 'success', message: 'x', redis_persisted: false })],
    ['HTTP 200 without success', reply(200, { status: 'error', message: 'x' })],
    ['HTTP 200 with a login page', reply(200, '<html>')],
    ['HTTP 500', reply(500, { status: 'error', message: 'x' })],
    ['HTTP 502 without JSON', reply(502, '<html>')],
  ].flatMap(([name, server]) => [
    [`${name}: a new record is kept on the device`, async () => {
      const page = await open({ server });
      await page.enter('完全乾燥');
      assert.equal(page.queue().length, 1);
      assert.match(page.alerts.join(), /仮保存しました/);
      assert.doesNotMatch(page.alerts.join(), /✅/);
    }],
    [`${name}: a waiting record stays`, async () => {
      const page = await offlinePage();
      await page.enter('完全乾燥');
      page.alerts.length = 0;
      page.server = server;
      await page.go(true);
      assert.equal(page.queue().length, 1);
      assert.match(page.status(), /オンライン.*送信待ち1件/);
      assert.deepEqual(page.alerts, []);
    }],
  ])),
  'no answer within 30 seconds counts as not saved': async () => {
    const page = await open({ server: () => new Promise(() => {}) });
    const done = page.enter('完全乾燥');
    await settle();
    assert.equal(page.queue().length, 0);
    await page.wait(30 * 1000);
    await done;
    assert.equal(page.queue().length, 1);
  },
  'HTTP 4xx: not kept, the error is shown and the form stays': async () => {
    const page = await open({ server: badInput });
    await page.enter('完全乾燥');
    assert.deepEqual(page.queue(), []);
    assert.deepEqual(page.alerts, ['エラー: 無効な記録結果です']);
    assert.equal(page.closed, 0);
  },
  'a record saved at once is reported as saved and not kept': async () => {
    const page = await open();
    await page.enter('完全乾燥');
    assert.deepEqual([page.queue(), page.alerts, page.closed], [[], ['✅ 記録が追加されました'], 1]);
    assert.ok(!('seen_record' in page.posts[0].body), 'only a record from the queue is checked against what was seen');
  },
  'repeated failure is retried with growing pauses, without alerts': async () => {
    const page = await offlinePage();
    await page.enter('完全乾燥');
    Object.assign(page, { server: notPersisted });
    page.posts.length = page.alerts.length = 0;
    await page.go(true);
    assert.equal(page.posts.length, 1);
    await page.wait(59 * 1000);
    assert.equal(page.posts.length, 1);
    await page.wait(60 * MINUTE);
    assert.ok(page.posts.length >= 3 && page.posts.length <= 5, `${page.posts.length} tries in an hour`);
    assert.deepEqual(page.alerts, []);
    page.server = saved;
    await page.wait(30 * MINUTE);
    assert.deepEqual(page.queue(), []);
  },
  'start-up and the online event together send it once': async () => {
    const before = await offlinePage();
    await before.enter('完全乾燥');
    let answer;
    const page = await open({ storage: before.storage, server: () => new Promise(done => { answer = () => done(saved()); }) });
    await page.go(true);
    await page.go(true);
    answer();
    await settle();
    assert.equal(page.posts.length, 1);
    assert.deepEqual(page.queue(), []);
  },
  'a refused waiting record is not sent again, is reported once, and can be removed': async () => {
    const page = await offlinePage();
    await page.enter('完全乾燥');
    await page.enter('半乾燥', { spot: 1 });
    page.posts.length = page.alerts.length = 0;
    page.server = post => (post.body.name === 'H_1' ? changedSince() : saved());
    await page.go(true);
    await page.wait(5 * 60 * MINUTE);
    await page.go(true);
    assert.deepEqual(page.posts.map(post => post.body.name), ['H_1', 'H_2']);
    assert.equal(page.alerts.length, 1);
    assert.match(page.alerts[0], /H_1[^]*別の操作で先に更新/);
    assert.match(page.status(), /要確認1件/);
    page.answer = false;
    await page.tapStatus();
    assert.equal(page.queue().length, 1);
    page.answer = true;
    await page.tapStatus();
    assert.deepEqual(page.queue(), []);
    assert.equal(page.status(), 'オンライン');
  },
  ...Object.fromEntries([
    ['spot_busy', reply(409, { status: 'error', message: 'x', restriction_type: 'spot_busy' })],
    ['HTTP 429', reply(429, { status: 'error', message: 'x' })],
    ['a 403 page that is not from the app', reply(403, '<html>')],
    ['a 403 JSON answer that is not from the app', reply(403, { error: 'gateway' })],
  ].map(([name, server]) => [`${name}: a waiting record is tried again later`, async () => {
    const page = await offlinePage();
    await page.enter('完全乾燥');
    page.server = server;
    await page.go(true);
    assert.equal(page.queue().length, 1);
    page.server = saved;
    await page.wait(MINUTE);
    assert.deepEqual(page.queue(), []);
  }])),
  'a second entry for the same spot and day replaces the first': async () => {
    const page = await offlinePage();
    await page.enter('半乾燥');
    await page.enter('概ね乾燥', { date: '2026-08-02' });
    await page.enter('完全乾燥');
    page.posts.length = 0;
    page.server = saved;
    await page.go(true);
    assert.deepEqual(results(page), ['概ね乾燥', '完全乾燥']);
  },
  'a newer record saved directly drops the older waiting one': async () => {
    const page = await open({ server: notPersisted });
    await page.enter('半乾燥');
    page.server = saved;
    await page.enter('完全乾燥');
    await page.wait(60 * MINUTE);
    assert.deepEqual(results(page), ['半乾燥', '完全乾燥']);
    assert.deepEqual(page.queue(), []);
  },
  'an entry made while its predecessor is being sent is not lost': async () => {
    const page = await offlinePage();
    await page.enter('半乾燥');
    page.posts.length = 0;
    let answer;
    page.server = () => new Promise(done => { answer = () => done(saved()); });
    await page.go(true);
    const sendFirst = answer;
    page.server = noConnection;
    await page.enter('完全乾燥');
    page.server = saved;
    sendFirst();
    await settle();
    assert.equal(results(page).at(-1), '完全乾燥');
    assert.deepEqual(page.queue(), []);
  },
  'a record that cannot even be kept is not reported as kept': async () => {
    const page = await offlinePage();
    page.full = true;
    await page.enter('完全乾燥');
    assert.match(page.alerts.join(), /仮保存もできませんでした/);
    assert.equal(page.closed, 0);
  },
  ...Object.fromEntries(['{broken', '{"a":1}', 'null', '"text"', '[null,1,{"data":null}]'].map(value => [`stored ${value} does not stop the page`, async () => {
    const page = await open({ storage: new Map([[KEY, value]]) });
    assert.equal(page.status(), 'オンライン');
    assert.deepEqual([page.posts.length, page.alerts.length], [0, 0]);
    page.server = noConnection;
    await page.enter('完全乾燥');
    assert.equal(page.queue().at(-1).data.result, '完全乾燥');
    const kept = [...page.storage].filter(([key]) => key.startsWith(`${KEY}_broken`)).map(([, text]) => text);
    assert.deepEqual(kept, value.startsWith('[') ? [] : [value]);
  }])),
  // Two tabs, the same spot and day: A sends first and is answered last.
  ...Object.fromEntries([
    ['success', saved, '完全乾燥'], ['503', notPersisted, null],
  ].map(([name, answerToA, savedByA]) => [`two tabs: a late ${name} for the older entry keeps the newer waiting one`, async () => {
    let answer;
    const a = await open({ server: () => new Promise(done => { answer = () => done(answerToA()); }) });
    const b = await open({ storage: a.storage, server: noConnection });
    await Promise.race([a.enter('完全乾燥'), settle()]);
    b.now = a.now + 1000;
    await b.enter('半乾燥', { stopCause: '雨が降った' });
    answer();
    await settle();
    assert.deepEqual(a.queue().map(item => item.data.result), ['半乾燥']);
    if (!savedByA) assert.match(a.alerts.join(), /あとから入力した記録が送信待ち/);
  }])),
  'a waiting record that was there before a direct send is replaced by it, also in another tab': async () => {
    const a = await offlinePage();
    await a.enter('半乾燥');
    const b = await open({ storage: a.storage, server: notPersisted });
    b.server = saved;
    b.now = a.now + 1000;
    await b.enter('完全乾燥');
    assert.deepEqual(b.queue(), []);
  },
  'a record says which stored record the user had seen': async () => {
    const page = await offlinePage();
    const seen = { name: 'H_1', result: '半乾燥', recorded_at: 'x', correction_count: 2 };
    page.see(seen);
    await page.enter('完全乾燥');
    page.server = saved;
    await page.go(true);
    assert.deepEqual(page.posts.at(-1).body.seen_record, seen);
  },
  // Only a record that this very send wrote counts as seen by the entry made meanwhile.
  // "unchanged" may be somebody else's record with the same content.
  ...Object.fromEntries([
    ['added', true], ['updated', true], ['unchanged', false], [undefined, false],
  ].map(([action, inherited]) => [`an older entry answered with ${action} is ${inherited ? '' : 'not '}taken as seen by the newer one`, async () => {
    const page = await offlinePage();
    await page.enter('半乾燥');
    const answered = stored(action, '半乾燥');
    let answer;
    page.server = () => new Promise(done => { answer = () => done(reply(200, { status: 'success', message: 'x', redis_persisted: true, ...answered })()); });
    await page.go(true);
    page.server = noConnection;
    const first = answer;
    await page.enter('完全乾燥');
    page.server = saved;
    first();
    await settle();
    assert.deepEqual(page.posts.at(-1).body.result, '完全乾燥');
    assert.deepEqual(page.posts.at(-1).body.seen_record, inherited ? answered.record : null);
    assert.deepEqual(page.queue(), []);
  }])),
  'the clock going back does not discard the newer entry': async () => {
    const page = await offlinePage();
    await page.enter('完全乾燥');
    page.now -= MINUTE;
    await page.enter('半乾燥', { stopCause: '雨が降った' });
    assert.deepEqual(page.queue().map(item => item.data.result), ['半乾燥']);
    assert.match(page.alerts.at(-1), /仮保存しました/);
  },
  ...Object.fromEntries([['back', -60 * MINUTE], ['forward', 60 * MINUTE]].map(([way, jump]) => [`two tabs: the clock going ${way} does not change which entry is the newer one`, async () => {
    let answer;
    const a = await open({ server: () => new Promise(done => { answer = () => done(notPersisted()); }) });
    const b = await open({ storage: a.storage, server: noConnection });
    await Promise.race([a.enter('完全乾燥'), settle()]);
    b.now += jump;
    await b.enter('半乾燥');
    answer();
    await settle();
    assert.deepEqual(a.queue().map(item => item.data.result), ['半乾燥']);
  }])),
  'two tabs: the newer entry wins although the older one was queued after it was sent': async () => {
    const answers = [];
    const slow = () => new Promise(done => { answers.push(() => done(notPersisted())); });
    const a = await open({ server: slow });
    const b = await open({ storage: a.storage, server: slow });
    await Promise.race([a.enter('完全乾燥'), settle()]);
    await Promise.race([b.enter('半乾燥'), settle()]);
    for (const answer of answers) { answer(); await settle(); }
    assert.deepEqual(a.queue().map(item => item.data.result), ['半乾燥']);
  },
  // Tab A enters first and is answered last. Each number may or may not have been stored.
  ...Object.fromEntries([[true, true, 0], [false, true, 1], [true, false, 1], [false, false, 1]].map(([first, second, asked]) => [
    `two tabs: the newer entry is not lost unasked (number stored: ${first}, ${second})`, async () => {
      const fail = [];
      const slow = () => new Promise(done => { fail.push(() => done(notPersisted())); });
      const a = await open({ server: slow });
      const b = await open({ storage: a.storage, server: slow });
      a.answer = false; // keep the waiting one
      for (const [tab, result, numbered] of [[a, '完全乾燥', first], [b, '半乾燥', second]]) {
        tab.locked = !numbered;
        await Promise.race([tab.enter(result), settle()]);
        tab.locked = false;
      }
      fail[1]();
      await settle();
      assert.deepEqual(b.queue().map(item => [item.data.result, Number.isFinite(item.order)]), [['半乾燥', second]]);
      fail[0]();
      await settle();
      assert.deepEqual([a.confirms.length, b.confirms.length], [asked, 0]);
      assert.deepEqual(a.queue().map(item => item.data.result), ['半乾燥']);
    }])),
  ...Object.fromEntries([[true, '完全乾燥', 1], [false, '半乾燥', 0]].map(([answer, kept, closed]) => [`when the order is unknown the user decides (${answer})`, async () => {
    let fail;
    const a = await open({ server: () => new Promise(done => { fail = () => done(notPersisted()); }) });
    a.locked = true; // the number cannot be stored
    await Promise.race([a.enter('完全乾燥'), settle()]);
    a.locked = false;
    const b = await open({ storage: a.storage, server: noConnection });
    await b.enter('半乾燥');
    a.answer = answer;
    fail();
    await settle();
    assert.equal(a.confirms.length, 1);
    assert.match(a.confirms[0], /今回の入力: 完全乾燥\n送信待ち: 半乾燥/);
    assert.deepEqual(a.queue().map(item => item.data.result), [kept]);
    assert.equal(a.closed, closed, 'the entry stays on the screen unless it was stored');
  }])),
  ...Object.fromEntries([true, false].map(online => [`a refused record deleted while the storage is full is gone once there is room (${online ? 'online' : 'offline'})`, async () => {
    const page = await offlinePage();
    await page.enter('完全乾燥');
    page.server = changedSince;
    await page.go(true);
    if (!online) await page.go(false);
    page.locked = true;
    await page.tapStatus();
    assert.equal(page.queue().length, 1);
    page.locked = false;
    await page.wait(MINUTE);
    assert.deepEqual(page.queue(), []);
    assert.doesNotMatch(page.status(), /停止中/);
  }])),
  'two tabs send the waiting records only once': async () => {
    const before = await offlinePage();
    await before.enter('完全乾燥');
    let answer;
    const slow = () => new Promise(done => { answer = () => done(saved()); });
    const a = await open({ storage: before.storage, server: slow });
    const b = await open({ storage: before.storage, server: slow });
    await b.go(true);
    answer();
    await settle();
    await b.wait(60 * MINUTE);
    assert.equal(a.posts.length + b.posts.length, 1);
    assert.deepEqual(a.queue(), []);
  },
  'two tabs add records at the same moment without losing one': async () => {
    const a = await offlinePage();
    const b = await offlinePage({ storage: a.storage });
    await Promise.all([a.enter('完全乾燥'), b.enter('半乾燥', { spot: 1 })]);
    assert.equal(a.queue().length, 2);
  },
  'without navigator.locks it still works in one tab': async () => {
    const page = await offlinePage({ locks: false });
    await page.enter('完全乾燥');
    page.server = saved;
    await page.go(true);
    assert.deepEqual(page.queue(), []);
  },
  'a refusal that cannot be stored stops the sending, with one warning': async () => {
    const page = await offlinePage();
    await page.enter('完全乾燥');
    page.posts.length = page.alerts.length = 0;
    page.full = true;
    page.server = changedSince;
    await page.go(true);
    await page.wait(21 * MINUTE);
    await page.go(true);
    assert.equal(page.posts.length, 1);
    assert.equal(page.alerts.length, 1);
    assert.match(page.alerts[0], /自動送信を止めています/);
    assert.match(page.status(), /要確認1件.*送信を停止中/);
    page.full = false;
    await page.wait(MINUTE);
    assert.equal(page.queue()[0].refused, '別の操作で先に更新');
    assert.doesNotMatch(page.status(), /停止中/);
    assert.equal(page.posts.length, 1);
  },
  'a sent record that cannot be removed is not sent again': async () => {
    const page = await offlinePage();
    await page.enter('完全乾燥');
    await page.enter('半乾燥', { spot: 1 });
    page.posts.length = page.alerts.length = 0;
    page.locked = true;
    page.server = saved;
    await page.go(true);
    await page.wait(21 * MINUTE);
    assert.deepEqual(page.posts.map(post => post.body.name), ['H_1'], 'the rest waits too');
    assert.equal(page.alerts.length, 1);
    assert.match(page.status(), /送信待ち1件.*送信を停止中/);
    page.locked = false;
    await page.wait(5 * MINUTE);
    assert.deepEqual(page.posts.map(post => post.body.name), ['H_1', 'H_2']);
    assert.deepEqual(page.queue(), []);
  },
  'losing and regaining the connection does not shorten the pause': async () => {
    const page = await open({ server: notPersisted });
    await page.enter('完全乾燥');
    for (let i = 0; i < 10; i++) {
      await page.go(false);
      await page.wait(1000);
      await page.go(true);
      await page.wait(1000);
    }
    assert.equal(page.posts.length, 1);
    page.server = saved;
    await page.wait(MINUTE);
    assert.equal(page.posts.length, 2);
    assert.deepEqual(page.queue(), []);
  },
  'broken data is set aside every time': async () => {
    const page = await offlinePage({ storage: new Map([[KEY, '{one']]) });
    await page.enter('完全乾燥');
    page.storage.set(KEY, '{two');
    await page.enter('完全乾燥');
    const kept = [...page.storage].filter(([key]) => key.startsWith(`${KEY}_broken`)).map(([, text]) => text);
    assert.deepEqual(kept, ['{one', '{two']);
  },
  'items in another form are neither sent nor deleted': async () => {
    const others = [
      { endpoint: '/delete', method: 'POST', data: { name: 'H_1' }, timestamp: 'x' },
      { endpoint: 'https://example.com/', method: 'DELETE', data: { name: 'H_1', date: '2026-08-01', result: 'x' } },
    ];
    const page = await open({ storage: new Map([[KEY, JSON.stringify(others)]]) });
    assert.equal(page.posts.length, 0);
    page.server = notPersisted;
    await page.enter('完全乾燥');
    page.server = saved;
    await page.wait(MINUTE);
    assert.deepEqual([...new Set(page.posts.map(post => post.url))], ['/record']);
    assert.deepEqual(page.queue(), others);
  },
};

const keepAlive = setInterval(() => {}, 1000); // so that a case that never ends reaches its time limit
process.on('unhandledRejection', () => {}); // the case itself then fails
let failed = 0;
for (const [name, run] of Object.entries(cases)) {
  try {
    await Promise.race([run(), new Promise((_, no) => setTimeout(() => no(new Error('no result within 5 seconds')), 5000).unref())]);
    console.log(`PASS: ${name}`);
  } catch (err) {
    failed += 1;
    console.log(`FAIL: ${name}\n  ${String(err.message).split('\n')[0]}`);
  }
}
clearInterval(keepAlive);
console.log(`\n${Object.keys(cases).length - failed} passed, ${failed} failed`);
process.exit(failed ? 1 : 0);
