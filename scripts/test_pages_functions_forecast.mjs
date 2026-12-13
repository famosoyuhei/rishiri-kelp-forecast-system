// Local, Cloudflare-free smoke test for functions/api/forecast.js, added in
// Cloudflare Slice 3 (docs/cloudflare_slice3_forecast_setup.md).
//
// Like scripts/test_pages_functions_spots.mjs, this cannot exercise real
// Cloudflare Pages infrastructure -- it imports the real
// functions/api/forecast.js and functions/_shared/redis.js modules and
// runs them against a mocked global fetch() (for both Upstash and the
// Render proxy target), using only Node's built-ins. See
// docs/cloudflare_slice3_forecast_setup.md's "未検証事項" for what this
// cannot verify (real Cloudflare Pages Functions route precedence for
// /api/forecast against the [[path]].js catch-all, and a live
// FORECAST_CUTOVER_ENABLED=true read against a real production fc2:* key).
//
// Run: node scripts/test_pages_functions_forecast.mjs

import assert from 'node:assert/strict';

import { onRequest as forecastOnRequest } from '../functions/api/forecast.js';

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

/**
 * Installs a mocked global fetch() for the duration of `fn`, dispatching by
 * URL: `upstashHandler(url)` for any URL containing "fake-upstash.example"
 * (the test Upstash REST origin used below), `renderHandler(url)` for any
 * other URL (the Render proxy target, proxyToRender()'s DEFAULT_RENDER_ORIGIN).
 * Records every call in `calls` so a test can assert on what was (or was
 * not) fetched.
 */
async function withMockFetch({ upstash, render }, fn) {
  const original = globalThis.fetch;
  const calls = [];
  globalThis.fetch = async (url, init) => {
    calls.push({ url: String(url), init });
    if (String(url).includes('fake-upstash.example')) {
      if (!upstash) throw new Error(`unexpected Upstash fetch in this test: ${url}`);
      return upstash(String(url), init);
    }
    if (!render) throw new Error(`unexpected Render fetch in this test: ${url}`);
    return render(String(url), init);
  };
  try {
    await fn(calls);
  } finally {
    globalThis.fetch = original;
  }
}

const UPSTASH_ENV = {
  UPSTASH_REDIS_REST_URL: 'https://fake-upstash.example',
  UPSTASH_REDIS_REST_TOKEN: 'fake-token',
};

function cutoverEnv(extra = {}) {
  return { FORECAST_CUTOVER_ENABLED: 'true', ...UPSTASH_ENV, ...extra };
}

async function run() {
  // --- flag OFF: must always proxy to Render, regardless of Upstash state ---
  await withMockFetch(
    { render: async () => new Response(JSON.stringify({ status: 'success', forecast_data: [] }), { status: 200 }) },
    async (calls) => {
      const request = new Request('https://example.pages.dev/api/forecast?lat=45.17&lon=141.2&name=H_1631_1434');
      const response = await forecastOnRequest({ request, env: {} }); // no FORECAST_CUTOVER_ENABLED at all
      check('flag off (unset) falls back to Render proxy, never touches Upstash', () => {
        assert.equal(calls.length, 1);
        assert.match(calls[0].url, /^https:\/\/rishiri-kelp-forecast-system\.onrender\.com\/api\/forecast\?/);
        assert.equal(response.status, 200);
      });
    },
  );

  await withMockFetch(
    { render: async () => new Response(JSON.stringify({ status: 'success' }), { status: 200 }) },
    async (calls) => {
      const request = new Request('https://example.pages.dev/api/forecast?lat=45.17&lon=141.2&name=H_1631_1434');
      const response = await forecastOnRequest({ request, env: { FORECAST_CUTOVER_ENABLED: 'false', ...UPSTASH_ENV } });
      check("flag explicitly 'false' falls back to Render proxy", () => {
        assert.equal(calls.length, 1);
        assert.match(calls[0].url, /onrender\.com\/api\/forecast/);
        assert.equal(response.status, 200);
      });
    },
  );

  // --- non-GET/HEAD: must always proxy, even with the flag on ---
  await withMockFetch(
    { render: async () => new Response(JSON.stringify({ status: 'success' }), { status: 200 }) },
    async (calls) => {
      const request = new Request('https://example.pages.dev/api/forecast?name=H_1631_1434', { method: 'POST' });
      await forecastOnRequest({ request, env: cutoverEnv() });
      check('non-GET method falls back to Render proxy even when flag is on', () => {
        assert.equal(calls.length, 1);
        assert.match(calls[0].url, /onrender\.com\/api\/forecast/);
      });
    },
  );

  // --- empty/missing `name`: must skip the Upstash lookup entirely and proxy ---
  await withMockFetch(
    { render: async () => new Response(JSON.stringify({ status: 'success' }), { status: 200 }) },
    async (calls) => {
      // kelp_drying_map.html:2416 calls /api/forecast with no `name` param at all.
      const request = new Request('https://example.pages.dev/api/forecast?lat=45.1783&lon=141.1383');
      await forecastOnRequest({ request, env: cutoverEnv() });
      check('missing `name` query param falls back to Render proxy without calling Upstash', () => {
        assert.equal(calls.length, 1);
        assert.match(calls[0].url, /onrender\.com\/api\/forecast/);
      });
    },
  );

  await withMockFetch(
    { render: async () => new Response(JSON.stringify({ status: 'success' }), { status: 200 }) },
    async (calls) => {
      const request = new Request('https://example.pages.dev/api/forecast?lat=45.17&lon=141.2&name=');
      await forecastOnRequest({ request, env: cutoverEnv() });
      check('empty `name=` query param falls back to Render proxy without calling Upstash', () => {
        assert.equal(calls.length, 1);
        assert.match(calls[0].url, /onrender\.com\/api\/forecast/);
      });
    },
  );

  // --- flag ON, cache HIT: return the cached JSON verbatim, no Render call ---
  const cachedForecast = {
    status: 'success',
    generated_at: '2026-12-13T10:00:00+09:00',
    forecast_data: [{ day: 0, suitability: 'excellent' }],
    elevation: 14,
  };
  await withMockFetch(
    {
      upstash: async (url) => {
        assert.match(url, /\/get\/fc2%3Aforecast%3AH_1631_1434$/);
        return new Response(JSON.stringify({ result: JSON.stringify(cachedForecast) }), { status: 200 });
      },
      render: async () => {
        throw new Error('must not call Render when the cache hits');
      },
    },
    async (calls) => {
      const request = new Request('https://example.pages.dev/api/forecast?lat=45.1631&lon=141.1434&name=H_1631_1434');
      const response = await forecastOnRequest({ request, env: cutoverEnv() });
      const body = await response.json();
      check('flag on + cache hit returns the cached JSON verbatim with no Render call', () => {
        assert.equal(calls.length, 1);
        assert.equal(response.status, 200);
        assert.equal(response.headers.get('content-type'), 'application/json');
        assert.deepEqual(body, cachedForecast);
      });
    },
  );

  // --- flag ON, cache MISS (no key / result: null): fall back to Render ---
  await withMockFetch(
    {
      upstash: async () => new Response(JSON.stringify({ result: null }), { status: 200 }),
      render: async () => new Response(JSON.stringify({ status: 'success', forecast_data: [] }), { status: 200 }),
    },
    async (calls) => {
      const request = new Request('https://example.pages.dev/api/forecast?lat=45.17&lon=141.2&name=H_NEW_SPOT');
      const response = await forecastOnRequest({ request, env: cutoverEnv() });
      check('flag on + cache miss falls back to Render proxy', () => {
        assert.equal(calls.length, 2);
        assert.match(calls[0].url, /fake-upstash\.example/);
        assert.match(calls[1].url, /onrender\.com\/api\/forecast/);
        assert.equal(response.status, 200);
      });
    },
  );

  // --- flag ON, malformed cache entry (not a success status): fall back to Render ---
  await withMockFetch(
    {
      upstash: async () => new Response(JSON.stringify({ result: JSON.stringify({ status: 'error' }) }), { status: 200 }),
      render: async () => new Response(JSON.stringify({ status: 'success' }), { status: 200 }),
    },
    async (calls) => {
      const request = new Request('https://example.pages.dev/api/forecast?lat=45.17&lon=141.2&name=H_BAD_STATUS');
      await forecastOnRequest({ request, env: cutoverEnv() });
      check("flag on + cached entry with status != 'success' falls back to Render proxy", () => {
        assert.equal(calls.length, 2);
      });
    },
  );

  // --- flag ON, Upstash HTTP error: fall back to Render ---
  await withMockFetch(
    {
      upstash: async () => new Response('internal error', { status: 500 }),
      render: async () => new Response(JSON.stringify({ status: 'success' }), { status: 200 }),
    },
    async (calls) => {
      const request = new Request('https://example.pages.dev/api/forecast?lat=45.17&lon=141.2&name=H_UPSTASH_DOWN');
      const response = await forecastOnRequest({ request, env: cutoverEnv() });
      check('flag on + Upstash HTTP error falls back to Render proxy', () => {
        assert.equal(calls.length, 2);
        assert.equal(response.status, 200);
      });
    },
  );

  // --- flag ON, Upstash configured var missing (token unset): fall back to Render, no Upstash call ---
  await withMockFetch(
    { render: async () => new Response(JSON.stringify({ status: 'success' }), { status: 200 }) },
    async (calls) => {
      const request = new Request('https://example.pages.dev/api/forecast?lat=45.17&lon=141.2&name=H_NO_TOKEN');
      const response = await forecastOnRequest({
        request,
        env: { FORECAST_CUTOVER_ENABLED: 'true', UPSTASH_REDIS_REST_URL: 'https://fake-upstash.example' }, // no token
      });
      check('flag on + Upstash not fully configured falls back to Render proxy without an Upstash call', () => {
        assert.equal(calls.length, 1);
        assert.match(calls[0].url, /onrender\.com\/api\/forecast/);
        assert.equal(response.status, 200);
      });
    },
  );

  // --- flag ON, cache hit for one spot must not leak into a request for a different spot ---
  await withMockFetch(
    {
      upstash: async (url) => {
        if (url.includes('H_SPOT_A')) {
          return new Response(JSON.stringify({ result: JSON.stringify({ status: 'success', forecast_data: ['A'] }) }), { status: 200 });
        }
        return new Response(JSON.stringify({ result: null }), { status: 200 });
      },
      render: async () => new Response(JSON.stringify({ status: 'success', forecast_data: ['live'] }), { status: 200 }),
    },
    async () => {
      const reqA = new Request('https://example.pages.dev/api/forecast?lat=45.1&lon=141.1&name=H_SPOT_A');
      const resA = await forecastOnRequest({ request: reqA, env: cutoverEnv() });
      const bodyA = await resA.json();
      const reqB = new Request('https://example.pages.dev/api/forecast?lat=45.2&lon=141.2&name=H_SPOT_B');
      const resB = await forecastOnRequest({ request: reqB, env: cutoverEnv() });
      const bodyB = await resB.json();
      check('cache key is per-spot: H_SPOT_A hit does not affect H_SPOT_B (which misses and proxies)', () => {
        assert.deepEqual(bodyA.forecast_data, ['A']);
        assert.deepEqual(bodyB.forecast_data, ['live']);
      });
    },
  );

  console.log(`\n${passed} passed, ${failures} failed`);
  if (failures > 0) {
    process.exit(1);
  }
}

run();
