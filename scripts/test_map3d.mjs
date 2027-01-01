// Opens the real map page in Chromium and switches between the flat and the 3D map.
//
//   node scripts/test_map3d.mjs        (ONLY=words runs the matching cases)
//
// Needs Playwright with Chromium, and internet access for Leaflet and MapLibre.
// The tiles are made here, so the Geospatial Information Authority's server is
// not contacted. /record, /add and /delete are answered here too; nothing is
// sent to the production servers.
import { createRequire } from 'node:module';
import assert from 'node:assert/strict';
import http from 'node:http';
import fs from 'node:fs';
import path from 'node:path';
import zlib from 'node:zlib';
import { fileURLToPath } from 'node:url';

const require = createRequire(import.meta.url);
let chromium;
try {
  ({ chromium } = require('playwright'));
} catch {
  console.log('SKIP: Playwright is not installed');
  process.exit(0);
}

const root = path.join(path.dirname(fileURLToPath(import.meta.url)), '..');
const TYPES = { '.html': 'text/html; charset=utf-8', '.js': 'application/javascript', '.json': 'application/json', '.svg': 'image/svg+xml', '.png': 'image/png' };
const SPOTS = 334;
const TILES = '**://cyberjapandata.gsi.go.jp/**';
const LIBRARY = '**://unpkg.com/maplibre-gl@**';

// ---- made-up tiles ----
function png(pixel) {
  const rows = Buffer.alloc(256 * (256 * 3 + 1));
  for (let y = 0; y < 256; y++) for (let x = 0; x < 256; x++) rows.set(pixel(x, y), y * 769 + 1 + x * 3);
  const chunk = (type, data) => {
    const body = Buffer.concat([Buffer.from(type), data]);
    const out = Buffer.alloc(body.length + 8);
    out.writeUInt32BE(data.length, 0);
    body.copy(out, 4);
    out.writeUInt32BE(zlib.crc32(body), body.length + 4);
    return out;
  };
  const head = Buffer.alloc(13);
  head.writeUInt32BE(256, 0); head.writeUInt32BE(256, 4); head[8] = 8; head[9] = 2;
  return Buffer.concat([Buffer.from([137, 80, 78, 71, 13, 10, 26, 10]), chunk('IHDR', head), chunk('IDAT', zlib.deflateSync(rows)), chunk('IEND', Buffer.alloc(0))]);
}
const GREEN = png(() => [40, 110, 70]);
// A 1,700 m cone at the summit, and "no data" (128,0,0) on the sea around it.
function demTile(z, tx, ty) {
  const n = 2 ** z * 256;
  return png((x, y) => {
    const lon = (tx * 256 + x) / n * 360 - 180;
    const lat = Math.atan(Math.sinh(Math.PI * (1 - 2 * (ty * 256 + y) / n))) * 180 / Math.PI;
    const km = Math.hypot((lon - 141.2419) * 78.6, (lat - 45.1786) * 111.2);
    if (km > 11) return [128, 0, 0];
    const v = Math.round(1700 * (1 - km / 11) * 100);
    return [v >> 16, v >> 8 & 255, v & 255];
  });
}
const demCache = new Map();
function answerTile(route) {
  const [, kind, z, x, y] = new URL(route.request().url()).pathname.match(/xyz\/(\w+)\/(\d+)\/(\d+)\/(\d+)/);
  const headers = { 'access-control-allow-origin': '*' };
  const key = `${z}/${x}/${y}`;
  if (kind === 'dem_png' && !demCache.has(key)) demCache.set(key, demTile(+z, +x, +y));
  return route.fulfill({ headers, contentType: 'image/png', body: kind === 'dem_png' ? demCache.get(key) : GREEN });
}

// ---- one browser page ----
const browser = await chromium.launch({
  args: ['--use-angle=swiftshader', '--enable-unsafe-swiftshader', '--ignore-gpu-blocklist'],
  proxy: process.env.HTTPS_PROXY ? { server: process.env.HTTPS_PROXY, bypass: 'localhost' } : undefined,
});

async function open(t, { worker = false, before } = {}) {
  const env = { posts: [], requests: [], alerts: [], errors: [], script: true };
  const server = http.createServer((req, res) => {
    const { pathname } = new URL(req.url, 'http://x');
    if (req.method === 'POST') {
      let body = '';
      req.on('data', part => { body += part; });
      req.on('end', () => {
        env.posts.push({ pathname, body: JSON.parse(body) });
        res.writeHead(200, { 'content-type': 'application/json' });
        res.end(JSON.stringify({ status: 'success', message: '記録が追加されました', redis_persisted: true, action: 'added' }));
      });
      return;
    }
    if (/^\/record\//.test(pathname)) {
      res.writeHead(200, { 'content-type': 'application/json' });
      return res.end('{"exists":false}');
    }
    const file = path.join(root, pathname === '/' ? 'kelp_drying_map.html' : pathname);
    if (pathname.startsWith('/api/') || !TYPES[path.extname(file)] || !fs.existsSync(file) || (!env.script && pathname.endsWith('map3d.js'))) {
      res.writeHead(404, { 'content-type': 'application/json' });
      return res.end('{}');
    }
    res.writeHead(200, { 'content-type': TYPES[path.extname(file)], 'cache-control': 'no-cache' });
    res.end(fs.readFileSync(file));
  });
  await new Promise(done => server.listen(0, '127.0.0.1', done));
  env.url = `http://localhost:${server.address().port}`;
  const context = await browser.newContext({ viewport: { width: 1000, height: 800 }, serviceWorkers: worker ? 'allow' : 'block' });
  t.cleanup.push(async () => { await context.close(); server.close(); });
  await context.addInitScript(() => localStorage.setItem('hoshibaDisclaimerAccepted', 'true'));
  // The message above the map hides itself after 8 seconds. On a busy machine
  // that can happen before it is read here, so it stays in these tests.
  await context.addInitScript(() => {
    const original = window.setTimeout;
    window.setTimeout = (run, delay, ...rest) => (delay === 8000 ? 0 : original.call(window, run, delay, ...rest));
  });
  await context.route('**://mt1.google.com/**', route => route.abort());
  await context.route(TILES, answerTile);
  const page = env.page = await context.newPage();
  page.on('request', r => env.requests.push(r.url()));
  page.on('pageerror', e => env.errors.push(e.message));
  page.on('dialog', d => { env.alerts.push(d.message()); d.accept().catch(() => {}); });
  if (before) await before(context, page, env);
  await page.goto(env.url);
  await page.waitForFunction(n => typeof allMarkers !== 'undefined' && allMarkers.length === n, SPOTS);
  env.context = context;
  env.is3d = () => page.evaluate(() => document.getElementById('mapArea').classList.contains('is-3d'));
  env.message = () => page.evaluate(() => { const m = document.getElementById('mapModeMessage'); return m.hidden ? '' : m.textContent; });
  env.to3d = async () => {
    await page.click('#mapMode3d');
    await page.waitForSelector('#mapArea.is-3d', { timeout: 45000 });
  };
  env.settled = () => page.evaluate(() => new Promise(done => {
    const map = RishiriMap3D._test.map();
    setTimeout(() => (map.loaded() && !map.isMoving() ? done() : map.once('idle', () => done())), 300);
  }));
  env.drawn = () => page.evaluate(async () => (await RishiriMap3D._test.map().getSource('spots').getData()).features.map(f => f.properties));
  env.fellBack = async pattern => {
    await page.waitForFunction(() => {
      const m = document.getElementById('mapModeMessage');
      return !m.hidden && !m.textContent.includes('読み込んでいます') && !document.querySelector('.is-3d');
    }, null, { timeout: 45000 });
    assert.match(await env.message(), pattern);
    await env.flatWorks();
  };
  // The flat map still shows every spot, a click selects one, and a record can be sent.
  env.flatWorks = async () => {
    assert.equal(await env.is3d(), false);
    assert.equal(await page.evaluate(() => getComputedStyle(document.getElementById('map')).visibility), 'visible');
    assert.equal(await page.locator('#map .leaflet-overlay-pane path').count(), SPOTS);
    const index = await page.evaluate(() => hoshibaSpots.findIndex(s => s.name.startsWith('H_16')));
    await page.evaluate(i => { setTimeout(() => allMarkers[i].marker.fire('click')); }, index);
    await page.waitForSelector('#map .leaflet-popup');
    assert.equal(await page.evaluate(() => selectedSpot.name), await page.evaluate(i => hoshibaSpots[i].name, index));
    const before = env.posts.length;
    await page.click('#map .leaflet-popup button:has-text("記録")');
    await page.waitForFunction(() => document.getElementById('recordFormContainer').style.display === 'block');
    await page.evaluate(() => { recordState.result = '完全乾燥'; return submitRecord(); });
    assert.deepEqual(env.posts.slice(before).map(p => p.pathname), ['/record']);
    assert.deepEqual(env.errors, []);
  };
  return env;
}

const popupFits = async env => {
  await env.page.waitForTimeout(1500); // the map may move more than once
  await env.settled();
  const [popup, area] = await env.page.evaluate(() => ['#map3d .maplibregl-popup', '#map3d'].map(q => document.querySelector(q).getBoundingClientRect().toJSON()));
  assert.ok(popup.left >= area.left && popup.top >= area.top && popup.right <= area.right && popup.bottom <= area.bottom, JSON.stringify([popup, area]));
};

const COLOR = { normal: '#667eea', selected: '#ff6b6b' };
const cases = {
  'nothing of the 3D map is loaded until it is chosen': async t => {
    const env = await open(t);
    await env.page.waitForTimeout(1500);
    assert.equal(await env.is3d(), false);
    assert.deepEqual(env.requests.filter(u => /maplibre|cyberjapandata|map3d/.test(u)), []);
    assert.equal(await env.page.getAttribute('#mapModeFlat', 'aria-pressed'), 'true');
    await env.flatWorks();
  },
  'all spots are drawn in 3D, with the credits, and the flat map is unchanged on return': async t => {
    const env = await open(t);
    const flatView = () => env.page.evaluate(() => JSON.stringify([map.getZoom(), map.getCenter(), map.getSize()]));
    const before = await flatView();
    await env.to3d();
    await env.settled();
    const drawn = await env.drawn();
    assert.equal(drawn.length, SPOTS);
    assert.ok(drawn.every(p => p.fillColor === COLOR.normal && p.radius === 8));
    const view = await env.page.evaluate(() => {
      const map = RishiriMap3D._test.map();
      const canvas = map.getCanvas();
      const inside = allMarkers.filter(({ spot }) => {
        const { x, y } = map.project([spot.lon, spot.lat]);
        return x >= 0 && y >= 0 && x <= canvas.clientWidth && y <= canvas.clientHeight;
      }).length;
      return { inside, exaggeration: map.getTerrain().exaggeration, summit: map.queryTerrainElevation([141.2419, 45.1786]), sea: map.queryTerrainElevation([141.05, 45.1]) };
    });
    assert.equal(view.inside, SPOTS);
    assert.ok(view.exaggeration >= 1 && view.exaggeration <= 1.5);
    const credits = await env.page.textContent('#map3d .maplibregl-ctrl-attrib');
    for (const words of ['地理院タイル', '標高タイルを加工', 'Landsat8', 'GEBCO']) assert.ok(credits.includes(words), words);
    assert.ok(await env.page.locator('#map3d .maplibregl-ctrl-attrib a[href="https://maps.gsi.go.jp/development/ichiran.html"]').count());
    await env.page.click('#mapModeFlat');
    assert.equal(await flatView(), before);
    await env.flatWorks();
  },
  'heights: no data is the sea surface, not a wall': async t => {
    const env = await open(t);
    await env.to3d();
    const heights = await env.page.evaluate(() => {
      const d = new Uint8ClampedArray([128, 0, 0, 255, 0, 0, 0, 255, 2, 160, 68, 255, 255, 255, 156, 255]);
      RishiriMap3D._test.gsiToTerrarium(d);
      return [0, 4, 8, 12].map(i => d[i] * 256 + d[i + 1] + d[i + 2] / 256 - 32768);
    });
    [0, 0, 1721, -1].forEach((want, i) => assert.ok(Math.abs(heights[i] - want) < 0.01, `${heights}`));
  },
  'photos: the black part that was not photographed becomes the sea': async t => {
    const env = await open(t);
    await env.to3d();
    assert.deepEqual(await env.page.evaluate(() => {
      const d = new Uint8ClampedArray([0, 0, 0, 255, 20, 30, 20, 255]);
      RishiriMap3D._test.fillBlack(d);
      return [...d];
    }), [38, 78, 100, 255, 20, 30, 20, 255]);
  },
  'every spot can be picked, and none through the mountain': async t => {
    const env = await open(t);
    await env.to3d();
    await env.page.evaluate(() => RishiriMap3D._test.map().jumpTo({ center: [141.236, 45.178], zoom: 11, pitch: 0, bearing: 0 }));
    await env.settled();
    const fromAbove = await env.page.evaluate(() => {
      const map = RishiriMap3D._test.map();
      return allMarkers.filter(({ spot }) => RishiriMap3D._test.spotAt(map.project([spot.lon, spot.lat]))?.spot !== spot).map(m => m.spot.name);
    });
    assert.deepEqual(fromAbove, []);
    await env.page.evaluate(() => RishiriMap3D._test.map().jumpTo({ center: [141.236, 45.14], zoom: 11.5, pitch: 75, bearing: 0 }));
    await env.settled();
    const fromSouth = await env.page.evaluate(() => {
      const map = RishiriMap3D._test.map();
      const pick = s => RishiriMap3D._test.spotAt(map.project([s.lon, s.lat]))?.spot;
      const north = hoshibaSpots.filter(s => s.lat > 45.235 && Math.abs(s.lon - 141.2419) < 0.02);
      const south = hoshibaSpots.filter(s => s.lat < 45.12 && Math.abs(s.lon - 141.2419) < 0.02);
      return { north: north.length, northPicked: north.filter(s => pick(s) === s).length, south: south.length, southPicked: south.filter(s => pick(s) === s).length };
    });
    assert.ok(fromSouth.north > 0 && fromSouth.south > 0, JSON.stringify(fromSouth));
    assert.equal(fromSouth.northPicked, 0, JSON.stringify(fromSouth));
    assert.equal(fromSouth.southPicked, fromSouth.south, JSON.stringify(fromSouth));
  },
  'a click in 3D does what a click on the flat map does': async t => {
    const env = await open(t);
    await env.to3d();
    await env.page.evaluate(() => document.getElementById('mapArea').scrollIntoView());
    await env.settled();
    const target = await env.page.evaluate(() => {
      const map = RishiriMap3D._test.map();
      const index = hoshibaSpots.findIndex(s => s.name === 'H_1631_1434');
      const { x, y } = map.project([hoshibaSpots[index].lon, hoshibaSpots[index].lat]);
      const box = map.getCanvas().getBoundingClientRect();
      return { x: box.x + x, y: box.y + y, hit: RishiriMap3D._test.spotAt({ x, y }).index };
    });
    await env.page.mouse.click(target.x, target.y);
    await env.page.waitForSelector('#map3d .maplibregl-popup');
    await popupFits(env);
    const name = await env.page.evaluate(i => hoshibaSpots[i].name, target.hit);
    assert.equal(await env.page.evaluate(() => selectedSpot.name), name);
    assert.ok(await env.page.isVisible('#forecastPanel'));
    assert.equal(await env.page.textContent('#selectedSpotName'), name);
    const popup = await env.page.innerHTML('#map3d .maplibregl-popup-content');
    for (const call of ['selectSpot', 'openLineRegistration', 'showRecordForm', 'deleteSpot']) assert.ok(popup.includes(`${call}(${target.hit})`), call);
    await env.settled();
    const red = (await env.drawn()).filter(p => p.fillColor === COLOR.selected);
    assert.deepEqual(red.map(p => p.radius), [12]);
    await env.page.click('#map3d .maplibregl-popup button:has-text("記録")');
    await env.page.waitForFunction(() => document.getElementById('recordFormContainer').style.display === 'block');
    assert.ok((await env.page.textContent('#recordSpotInfo')).includes(name));
    await env.page.evaluate(() => { recordState.result = '完全乾燥'; return submitRecord(); });
    assert.deepEqual(env.posts.map(p => [p.pathname, p.body.name]), [['/record', name]]);
    await env.page.click('#mapModeFlat');
    assert.equal(await env.page.evaluate(() => selectedMarker.options.fillColor), COLOR.selected);
    assert.deepEqual(env.errors, []);
  },
  'on a phone the whole popup is moved into view': async t => {
    const env = await open(t);
    await env.page.setViewportSize({ width: 390, height: 664 });
    await env.to3d();
    await env.page.evaluate(() => {
      document.getElementById('mapArea').scrollIntoView();
      RishiriMap3D._test.map().jumpTo({ center: [141.142, 45.168], zoom: 13.4, pitch: 60, bearing: 70 });
    });
    await env.settled();
    const at = await env.page.evaluate(() => {
      const s = hoshibaSpots.find(s => s.name === 'H_1631_1434');
      const { x, y } = RishiriMap3D._test.map().project([s.lon, s.lat]);
      const box = document.getElementById('map3d').getBoundingClientRect();
      return [box.x + x, box.y + y];
    });
    await env.page.mouse.click(...at);
    await env.page.waitForSelector('#map3d .maplibregl-popup');
    await popupFits(env);
  },
  'filters apply to both maps': async t => {
    const env = await open(t);
    await env.to3d();
    await env.page.evaluate(() => filterToTown('利尻町'));
    await env.settled();
    const want = await env.page.evaluate(() => hoshibaSpots.filter(s => s.town === '利尻町').length);
    assert.ok(want > 0 && want < SPOTS);
    assert.equal((await env.drawn()).length, want);
    await env.page.click('#mapModeFlat');
    await env.to3d();
    await env.settled();
    assert.equal((await env.drawn()).length, want);
    await env.page.evaluate(() => resetFilters());
    await env.settled();
    assert.equal((await env.drawn()).length, SPOTS);
  },
  'features of the flat map bring it back': async t => {
    const env = await open(t);
    await env.to3d();
    await env.page.evaluate(() => switchSidebarTab('contour'));
    assert.equal(await env.is3d(), false);
    assert.match(await env.message(), /島内分布/);
    await env.page.click('#mapMode3d');
    assert.match(await env.message(), /平面地図で使います/);
    await env.page.evaluate(() => switchSidebarTab(document.querySelector('.sidebar-tab-btn').dataset.tab));
    await env.to3d();
    await env.page.evaluate(() => enableAddSpotMode());
    assert.equal(await env.is3d(), false);
    await env.page.evaluate(() => enableAddSpotMode());
    await env.flatWorks();
  },
  'choosing flat while 3D is loading cancels it': async t => {
    const env = await open(t, { before: context => context.route(LIBRARY, async route => { await new Promise(r => setTimeout(r, 1500)); await route.continue(); }) });
    await env.page.click('#mapMode3d');
    await env.page.waitForTimeout(300);
    await env.page.click('#mapModeFlat');
    await env.page.waitForTimeout(5000);
    assert.equal(await env.message(), '');
    await env.flatWorks();
    await env.to3d(); // and it can still be opened
  },
  'offline: 3D is refused, and losing the connection returns to the flat map': async t => {
    const env = await open(t);
    await env.context.setOffline(true);
    await env.page.click('#mapMode3d');
    assert.match(await env.message(), /オフライン/);
    assert.equal(await env.is3d(), false);
    await env.context.setOffline(false);
    await env.to3d();
    await env.context.setOffline(true);
    await env.page.waitForFunction(() => !document.querySelector('.is-3d'));
    assert.match(await env.message(), /オフライン/);
    await env.context.setOffline(false);
    await env.flatWorks();
  },
  'no WebGL': async t => {
    const env = await open(t, { before: (_, page) => page.addInitScript(() => {
      const original = HTMLCanvasElement.prototype.getContext;
      HTMLCanvasElement.prototype.getContext = function (type, ...rest) { return /webgl/.test(type) ? null : original.call(this, type, ...rest); };
    }) });
    await env.page.click('#mapMode3d');
    await env.fellBack(/この端末では/);
  },
  'WebGL is lost while 3D is shown': async t => {
    const env = await open(t);
    await env.to3d();
    await env.page.evaluate(() => RishiriMap3D._test.map().getCanvas().getContext('webgl2').getExtension('WEBGL_lose_context').loseContext());
    await env.fellBack(/描画が止まった/);
  },
  'map3d.js cannot be loaded': async t => {
    const env = await open(t);
    env.script = false;
    await env.page.click('#mapMode3d');
    await env.fellBack(/読み込めない/);
    env.script = true;
    await env.to3d(); // the next try works
  },
  'MapLibre cannot be loaded, or is not the expected file': async t => {
    for (const bad of [r => r.abort(), r => r.fulfill({ status: 200, contentType: 'application/javascript', headers: { 'access-control-allow-origin': '*' }, body: '/* changed */' })]) {
      const env = await open(t, { before: context => context.route(LIBRARY, bad) });
      await env.page.click('#mapMode3d');
      await env.fellBack(/読み込めない/);
      await env.context.unroute(LIBRARY);
      await env.to3d();
    }
  },
  'tiles cannot be loaded': async t => {
    const cors = { 'access-control-allow-origin': '*' };
    const broken = {
      'no connection': r => r.abort(),
      'server error': r => r.fulfill({ status: 503, headers: cors, body: '' }),
      'a web page instead': r => r.fulfill({ status: 200, headers: cors, contentType: 'text/html', body: '<h1>Maintenance</h1>' }),
      'all missing': r => r.fulfill({ status: 404, headers: cors, body: '' }),
      'photo fine, heights broken': r => (r.request().url().includes('dem_png') ? r.abort() : answerTile(r)),
    };
    for (const [name, answer] of Object.entries(broken)) {
      const env = await open(t, { before: context => context.route(TILES, answer) });
      await env.page.click('#mapMode3d');
      await env.fellBack(/画像を取得できない/).catch(e => { throw new Error(`${name}: ${e.message}`); });
    }
  },
  'tiles stop arriving while 3D is shown': async t => {
    const env = await open(t);
    await env.to3d();
    await env.context.route(TILES, r => r.abort());
    await env.page.evaluate(() => RishiriMap3D._test.map().jumpTo({ center: [141.14, 45.18], zoom: 15 }));
    await env.fellBack(/画像を取得できない/);
  },
  'the service worker saves nothing of the 3D map': async t => {
    const env = await open(t, { worker: true });
    await env.page.waitForFunction(() => navigator.serviceWorker.controller, null, { timeout: 30000 });
    await env.page.waitForTimeout(2500); // the page reloads itself once
    const saved = () => env.page.evaluate(async () => {
      const urls = [];
      for (const name of await caches.keys()) for (const r of await (await caches.open(name)).keys()) urls.push(r.url.replace(location.origin, ''));
      return urls.sort();
    });
    const before = await saved();
    await env.to3d();
    await env.settled();
    await env.page.waitForTimeout(1000);
    assert.deepEqual(await saved(), before);
    assert.equal(before.filter(u => /maplibre|cyberjapandata|map3d/.test(u)).length, 0);
    console.log(`  saved files: ${before.length}`);
  },
};

let failed = 0;
const names = Object.keys(cases).filter(n => !process.env.ONLY || n.includes(process.env.ONLY));
const queue = [...names];
async function run(name) {
  const t = { cleanup: [] };
  try {
    await cases[name](t);
    console.log(`PASS: ${name}`);
  } catch (error) {
    failed += 1;
    console.log(`FAIL: ${name}\n  ${error.message.split('\n').slice(0, 12).join('\n  ')}`);
  } finally {
    for (const close of t.cleanup) await close();
  }
}
await Promise.all(Array.from({ length: 3 }, async () => { while (queue.length) await run(queue.shift()); }));
await browser.close();
console.log(`\n${names.length - failed} passed, ${failed} failed`);
process.exit(failed ? 1 : 0);
