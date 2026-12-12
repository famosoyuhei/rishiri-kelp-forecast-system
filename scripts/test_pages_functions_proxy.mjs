// Local, Cloudflare-free smoke test for the Pages Functions proxy logic in
// functions/_shared/proxy.js and the route handlers that use it.
//
// This cannot exercise the real Cloudflare Pages routing (catch-all segment
// matching for [[path]].js, _redirects, the actual edge runtime) -- only
// Cloudflare's own infrastructure can do that, and this task does not
// create or deploy to any Cloudflare resource. What this script DOES verify,
// using only Node's built-in fetch/Request/Response (Node 18+, no Cloudflare
// APIs used): that each handler builds the correct Render target URL, method
// and body, and that proxyToRender()'s header filtering and error handling
// behave as the handler code assumes. See docs/cloudflare_slice1_pages_setup.md
// "検証チェックリスト" for what still needs a real Pages preview deploy.
//
// Run: node scripts/test_pages_functions_proxy.mjs

import assert from 'node:assert/strict';

import { onRequest as addOnRequest } from '../functions/add.js';
import { onRequest as deleteOnRequest } from '../functions/delete.js';
import { onRequest as recordOnRequest } from '../functions/record.js';
import { onRequest as apiOnRequest } from '../functions/api/[[path]].js';
import { onRequest as recordPathOnRequest } from '../functions/record/[[path]].js';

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
  const calls = [];
  globalThis.fetch = async (url, init) => {
    calls.push({ url, init });
    return mock(url, init);
  };
  try {
    await fn(calls);
  } finally {
    globalThis.fetch = original;
  }
}

async function run() {
  await withMockFetch(
    async () => new Response('[]', { status: 200, headers: { 'Content-Type': 'application/json' } }),
    async (calls) => {
      const request = new Request('https://example.pages.dev/api/spots');
      const response = await apiOnRequest({ request, env: {}, params: { path: ['spots'] } });
      check('api/[[path]] GET /api/spots -> correct Render URL + default origin', () => {
        assert.equal(calls.length, 1);
        assert.equal(calls[0].url, 'https://rishiri-kelp-forecast-system.onrender.com/api/spots');
        assert.equal(calls[0].init.method, 'GET');
      });
      check('api/[[path]] forwards upstream status', () => {
        assert.equal(response.status, 200);
      });
    },
  );

  await withMockFetch(
    async () => new Response('[]', { status: 200 }),
    async (calls) => {
      const request = new Request('https://example.pages.dev/api/analysis/field?type=score&day=0');
      await apiOnRequest({
        request,
        env: { RENDER_ORIGIN: 'https://custom-render-host.example' },
        params: { path: ['analysis', 'field'] },
      });
      check('api/[[path]] preserves query string and nested path, honors env.RENDER_ORIGIN override', () => {
        assert.equal(
          calls[0].url,
          'https://custom-render-host.example/api/analysis/field?type=score&day=0',
        );
      });
    },
  );

  await withMockFetch(
    async () => new Response(JSON.stringify({ status: 'success' }), { status: 200 }),
    async (calls) => {
      const body = JSON.stringify({ lat: 45.2, lon: 141.2, town: 't', district: 'd', buraku: 'b' });
      const request = new Request('https://example.pages.dev/add', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body,
      });
      await addOnRequest({ request, env: {} });
      check('add.js POST /add -> forwards method, path and body', async () => {
        assert.equal(calls[0].url, 'https://rishiri-kelp-forecast-system.onrender.com/add');
        assert.equal(calls[0].init.method, 'POST');
        const sentBody = Buffer.from(calls[0].init.body).toString('utf-8');
        assert.equal(sentBody, body);
      });
    },
  );

  await withMockFetch(
    async () => new Response(JSON.stringify({ status: 'success' }), { status: 200 }),
    async (calls) => {
      const request = new Request('https://example.pages.dev/delete', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ name: 'H_1234_5678' }),
      });
      await deleteOnRequest({ request, env: {} });
      check('delete.js POST /delete -> correct target path', () => {
        assert.equal(calls[0].url, 'https://rishiri-kelp-forecast-system.onrender.com/delete');
      });
    },
  );

  await withMockFetch(
    async () => new Response(JSON.stringify({ status: 'success' }), { status: 200 }),
    async (calls) => {
      const request = new Request('https://example.pages.dev/record', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ name: 'H_1234_5678', date: '2026-12-12', result: 'dried' }),
      });
      await recordOnRequest({ request, env: {} });
      check('record.js POST /record -> correct target path', () => {
        assert.equal(calls[0].url, 'https://rishiri-kelp-forecast-system.onrender.com/record');
      });
    },
  );

  await withMockFetch(
    async () => new Response(JSON.stringify({ exists: false }), { status: 200 }),
    async (calls) => {
      const request = new Request('https://example.pages.dev/record/H_1234_5678/2026-12-12', { method: 'GET' });
      await recordPathOnRequest({
        request,
        env: {},
        params: { path: ['H_1234_5678', '2026-12-12'] },
      });
      check('record/[[path]] GET /record/<name>/<date> -> correct nested target path', () => {
        assert.equal(
          calls[0].url,
          'https://rishiri-kelp-forecast-system.onrender.com/record/H_1234_5678/2026-12-12',
        );
        assert.equal(calls[0].init.method, 'GET');
      });
    },
  );

  await withMockFetch(
    async () =>
      new Response('{}', {
        status: 200,
        headers: {
          'Content-Type': 'application/json',
          'Content-Encoding': 'gzip',
          'Transfer-Encoding': 'chunked',
        },
      }),
    async () => {
      const request = new Request('https://example.pages.dev/api/spots', {
        headers: { Host: 'example.pages.dev', 'CF-Connecting-IP': '1.2.3.4', 'X-Forwarded-For': '1.2.3.4' },
      });
      const response = await apiOnRequest({ request, env: {}, params: { path: ['spots'] } });
      check('hop-by-hop response headers are stripped before returning to the browser', () => {
        assert.equal(response.headers.get('content-encoding'), null);
        assert.equal(response.headers.get('transfer-encoding'), null);
        assert.equal(response.headers.get('content-type'), 'application/json');
      });
    },
  );

  await withMockFetch(
    async () => {
      throw new TypeError('network down');
    },
    async () => {
      const request = new Request('https://example.pages.dev/api/spots');
      const response = await apiOnRequest({ request, env: {}, params: { path: ['spots'] } });
      check('upstream fetch failure is caught and returns 502, not an unhandled rejection', () => {
        assert.equal(response.status, 502);
      });
    },
  );

  console.log(`\n${passed} passed, ${failures} failed`);
  if (failures > 0) {
    process.exit(1);
  }
}

run();
