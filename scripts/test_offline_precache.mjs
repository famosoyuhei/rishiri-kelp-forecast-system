// Opens the real pages in Chromium and checks what works without a connection.
//
//   node scripts/test_offline_precache.mjs [directory with the pages]
//
// Needs Playwright with Chromium, and internet access for Leaflet and Chart.js.
// The browser's whole traffic goes through a small local proxy. "Offline" means
// that proxy refuses everything, so the service worker is cut off too.
// Nothing is sent to the production servers: /api/* and /record get a 404 here.
import { createRequire } from 'node:module';
import http from 'node:http';
import net from 'node:net';
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const require = createRequire(import.meta.url);
let chromium;
try {
  ({ chromium } = require('playwright'));
} catch {
  console.log('SKIP: Playwright is not installed');
  process.exit(0);
}

const repo = path.join(path.dirname(fileURLToPath(import.meta.url)), '..');
const root = path.resolve(process.argv[2] ?? repo);
const upstream = process.env.HTTPS_PROXY ? new URL(process.env.HTTPS_PROXY) : null;
const MAP = 'kelp_drying_map.html';
const TYPES = {
  '.html': 'text/html; charset=utf-8', '.js': 'application/javascript', '.json': 'application/json',
  '.svg': 'image/svg+xml', '.png': 'image/png',
};
const STATIC = ['/offline.html', '/service-worker.js', '/all_spots_array.js', '/manifest.json', '/app_icon.png',
  '/favicon.svg', '/static/icons/icon.svg', '/static/icons/icon-192x192.png', '/static/icons/badge-72x72.png'];
// What start.py serves, and what Cloudflare Pages does with the same files.
const RENDER = { files: { '/': MAP, '/map': MAP, '/drying-map': MAP, '/mobile': MAP, '/dashboard': 'dashboard.html' }, redirects: {} };
const PAGES = {
  files: { '/kelp_drying_map': MAP, '/offline': 'offline.html' },
  redirects: { '/': '/kelp_drying_map', '/map': '/kelp_drying_map', '/mobile': '/kelp_drying_map', '/offline.html': '/offline' },
};

// One browser with its own site and its own connection.
async function open(t, site = RENDER) {
  const env = { online: true, broken: new Set(), failOnce: new Set(), dir: root, logs: [], sockets: new Set() };
  const server = http.createServer((req, res) => {
    const { pathname } = new URL(req.url, 'http://x');
    if (site.redirects[pathname]) {
      res.writeHead(308, { location: site.redirects[pathname] });
      return res.end();
    }
    if (pathname === '/blank') {
      res.writeHead(200, { 'content-type': 'text/html' });
      return res.end('<title>blank</title>');
    }
    const name = site.files[pathname] ?? (STATIC.includes(pathname) ? pathname.slice(1) : null);
    if (!name || env.broken.has(pathname) || env.failOnce.delete(pathname)) {
      res.writeHead(404, { 'content-type': 'text/html' });
      return res.end('<h1>Not Found</h1>');
    }
    res.writeHead(200, { 'content-type': TYPES[path.extname(name)], 'cache-control': 'no-cache' });
    res.end(fs.readFileSync(path.join(env.dir, name)));
  });
  await new Promise(done => server.listen(0, '127.0.0.1', done));
  env.url = `http://localhost:${server.address().port}`;

  const track = socket => {
    env.sockets.add(socket);
    socket.on('error', () => {});
    socket.on('close', () => env.sockets.delete(socket));
  };
  const proxy = http.createServer((req, res) => {
    if (!env.online || !req.url.startsWith(env.url)) return req.socket.destroy();
    const url = new URL(req.url);
    req.pipe(http.request({ port: url.port, host: '127.0.0.1', method: req.method, path: url.pathname + url.search, headers: req.headers },
      r => { res.writeHead(r.statusCode, r.headers); r.pipe(res); }).on('error', () => req.socket.destroy()));
  });
  proxy.on('connection', track);
  proxy.on('connect', (req, client, head) => {
    const [host, port] = req.url.split(':');
    if (!env.online || env.broken.has(host) || env.failOnce.delete(host)) return client.destroy();
    const far = upstream ? net.connect(upstream.port, upstream.hostname) : net.connect(port, host);
    track(far);
    far.on('connect', () => {
      if (upstream) far.write(`CONNECT ${req.url} HTTP/1.1\r\nHost: ${req.url}\r\n\r\n`);
      else client.write('HTTP/1.1 200 OK\r\n\r\n');
      if (head.length) far.write(head);
      far.pipe(client);
      client.pipe(far);
    });
    far.on('error', () => client.destroy());
  });
  await new Promise(done => proxy.listen(0, '127.0.0.1', done));

  const browser = await chromium.launch({ proxy: { server: `http://127.0.0.1:${proxy.address().port}`, bypass: '<-loopback>' } });
  const context = await browser.newContext({ viewport: { width: 1100, height: 900 } });
  const page = await context.newPage();
  page.on('dialog', d => d.accept().catch(() => {}));
  env.browser = browser;
  env.page = page;
  env.goOffline = async () => {
    // Without this the HTTP cache could stand in for files that were not saved.
    const cdp = await context.newCDPSession(page);
    await cdp.send('Network.clearBrowserCache');
    env.online = false;
    env.sockets.forEach(s => s.destroy());
  };
  env.goOnline = () => { env.online = true; };
  // Registers the worker from a page that does not do so itself, and returns
  // the state its installation ended in.
  env.install = async () => {
    await page.goto(`${env.url}/blank`);
    return page.evaluate(async () => {
      const registration = await navigator.serviceWorker.register('/service-worker.js');
      const worker = registration.installing ?? registration.waiting ?? registration.active;
      while (!['activated', 'redundant'].includes(worker.state)) await new Promise(r => setTimeout(r, 50));
      return worker.state;
    });
  };
  env.saved = () => page.evaluate(async () => {
    const found = [];
    for (const name of await caches.keys()) {
      if (!name.startsWith('rishiri-kelp-static')) continue;
      for (const r of await (await caches.open(name)).keys()) found.push(r.url.replace(location.origin, ''));
    }
    return found;
  });
  // What a person would see at this address.
  env.look = async address => {
    try {
      await page.goto(env.url + address, { timeout: 15000 });
    } catch (e) {
      return `browser error (${e.message.match(/net::\w+/)?.[0]})`;
    }
    await page.waitForTimeout(800);
    return page.evaluate(() => {
      if (document.querySelector('.offline-container')) return 'offline page';
      if (!document.getElementById('map')) return 'other page';
      return document.querySelectorAll('#map .leaflet-marker-pane > *, #map .leaflet-overlay-pane path').length >= 300
        ? 'map with spots' : 'broken map';
    });
  };
  t.cleanup.push(async () => { await browser.close(); env.sockets.forEach(s => s.destroy()); server.close(); proxy.close(); });
  return env;
}

const REQUIRED = 5;
const ALL = 11;
const cases = {
  'install saves every file': async (t, eq) => {
    const env = await open(t);
    eq(await env.install(), 'activated');
    const saved = await env.saved();
    console.log(`  saved ${saved.length}: ${saved.join(' ')}`);
    eq(saved.length, ALL);
  },
  'the map opens offline right after the install, at each of its addresses': async (t, eq) => {
    const env = await open(t);
    await env.install();
    await env.goOffline();
    for (const address of ['/', '/map', '/mobile', '/?spot=H_1631_1434']) eq(`${address}: ${await env.look(address)}`, `${address}: map with spots`);
    if (process.env.SHOT) { await env.look('/'); await env.page.screenshot({ path: process.env.SHOT }); }
    eq(await env.look('/dashboard'), 'offline page');
  },
  'the map opens offline after one ordinary visit': async (t, eq) => {
    const env = await open(t);
    await env.look('/');
    await env.page.waitForFunction(() => navigator.serviceWorker.controller, null, { timeout: 15000 });
    await env.page.waitForTimeout(2500); // the page reloads itself once
    await env.goOffline();
    eq(await env.look('/'), 'map with spots');
    eq(await env.page.evaluate(() => typeof Chart), 'function');
  },
  'one optional file failing does not stop the rest': async (t, eq) => {
    const env = await open(t);
    env.broken.add('/app_icon.png').add('cdn.jsdelivr.net');
    eq(await env.install(), 'activated');
    eq((await env.saved()).length, ALL - 2);
    await env.goOffline();
    eq(await env.look('/'), 'map with spots');
  },
  'a request that fails once is tried again': async (t, eq) => {
    const env = await open(t);
    env.failOnce.add('/all_spots_array.js').add('unpkg.com').add('/favicon.svg');
    eq(await env.install(), 'activated');
    eq((await env.saved()).length, ALL);
  },
  'a required file failing fails the install, and the next visit repairs it': async (t, eq) => {
    for (const broken of ['/all_spots_array.js', 'unpkg.com']) {
      const env = await open(t);
      env.broken.add(broken);
      eq(await env.install(), 'redundant');
      env.broken.clear();
      eq(await env.install(), 'activated');
      eq((await env.saved()).length, ALL);
    }
  },
  'it also works behind the redirects of Cloudflare Pages': async (t, eq) => {
    const env = await open(t, PAGES);
    eq(await env.install(), 'activated');
    eq((await env.saved()).length, ALL);
    await env.goOffline();
    for (const address of ['/', '/kelp_drying_map', '/?spot=H_1631_1434']) eq(`${address}: ${await env.look(address)}`, `${address}: map with spots`);
    eq(await env.look('/dashboard'), 'offline page');
  },
  'the offline page notices that the connection is back': async (t, eq) => {
    const env = await open(t);
    await env.install();
    await env.goOffline();
    eq(await env.look('/dashboard'), 'offline page');
    eq((await env.page.textContent('#connection-status')).includes('オフライン'), true);
    eq((await env.page.textContent('#cached-info')).includes('干場の地図は保存済み'), true);
    env.goOnline();
    await env.page.evaluate(() => checkConnection()); // the page does this by itself every 30 seconds
    await env.page.waitForSelector('#map', { timeout: 8000 });
  },
};

let failed = 0;
const only = process.env.ONLY;
const names = Object.keys(cases).filter(n => !only || n.includes(only));
for (const name of names) {
  const t = { cleanup: [] };
  try {
    await cases[name](t, (got, want) => {
      if (got !== want) throw new Error(`expected ${JSON.stringify(want)}, got ${JSON.stringify(got)}`);
    });
    console.log(`PASS: ${name}`);
  } catch (err) {
    failed += 1;
    console.log(`FAIL: ${name}\n  ${err.message.split('\n')[0]}`);
  } finally {
    for (const close of t.cleanup) await close();
  }
}
console.log(`\n${names.length - failed} passed, ${failed} failed (required files: ${REQUIRED}, all: ${ALL})`);
process.exit(failed ? 1 : 0);
