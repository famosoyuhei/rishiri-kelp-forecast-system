// Regression test for 記録消失対応・項目3: when SPOTS_D1_ENABLED="true" but
// the SPOTS_DB D1 binding itself is missing (a misconfigured deployment --
// e.g. the env var was set in the Cloudflare dashboard but the D1 binding
// was never attached), every route gated by spotsD1Enabled(env) used to
// silently collapse that into the SAME `false` an intentional rollback
// produces, and fall back to proxying Render's (possibly stale) CSV-based
// answer with no visible error -- see functions/_shared/d1.js's
// spotsD1Misconfigured() docstring. For functions/record.js specifically,
// that silent fallback would defeat the whole P0-1 fix with nobody the
// wiser. This confirms all D1-gated routes now stop with an explicit
// error instead, and that a genuinely-OFF flag (the ordinary rollback
// case) is unaffected.
import assert from 'node:assert/strict';

import { onRequest as addOnRequest } from '../functions/add.js';
import { onRequest as deleteOnRequest } from '../functions/delete.js';
import { onRequest as recordOnRequest } from '../functions/record.js';
import { onRequest as recordPathOnRequest } from '../functions/record/[[path]].js';
import { onRequest as recentOnRequest } from '../functions/api/records/recent.js';
import { onRequest as spotsOnRequest } from '../functions/api/spots.js';
import { onRequest as arrayJsOnRequest } from '../functions/all_spots_array.js.js';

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

const neverCallFetch = async (url) => {
  throw new Error(`mock: fetch must never be called in this scenario (was called for ${url})`);
};

async function run() {
  const cases = [
    {
      name: 'add',
      call: (env) => addOnRequest({
        request: new Request('https://example.pages.dev/add', { method: 'POST', body: JSON.stringify({ lat: 45.2, lon: 141.2 }) }),
        env,
      }),
    },
    {
      name: 'delete',
      call: (env) => deleteOnRequest({
        request: new Request('https://example.pages.dev/delete', { method: 'POST', body: JSON.stringify({ name: 'H_0001_0001' }) }),
        env,
      }),
    },
    {
      name: 'record',
      call: (env) => recordOnRequest({
        request: new Request('https://example.pages.dev/record', { method: 'POST', body: JSON.stringify({ name: 'H_0001_0001', date: '2026-06-01', result: '完全乾燥' }) }),
        env,
      }),
    },
    ...['GET', 'DELETE'].map((method) => ({
      name: `record_path_${method}`,
      call: (env) => recordPathOnRequest({
        request: new Request('https://example.pages.dev/record/H_0001_0001/2026-06-01', { method }),
        env,
        params: { path: ['H_0001_0001', '2026-06-01'] },
      }),
    })),
    {
      name: 'records_recent',
      call: (env) => recentOnRequest({
        request: new Request('https://example.pages.dev/api/records/recent', { method: 'GET' }),
        env,
      }),
    },
    {
      name: 'spots',
      call: (env) => spotsOnRequest({
        request: new Request('https://example.pages.dev/api/spots', { method: 'GET' }),
        env,
      }),
    },
    {
      name: 'all_spots_array',
      call: (env) => arrayJsOnRequest({
        request: new Request('https://example.pages.dev/all_spots_array.js', { method: 'GET' }),
        env: { ...env, ASSETS: { fetch: (request) => fetch(request.url) } },
      }),
    },
  ];

  for (const { name, call } of cases) {
    await checkAsync(
      `${name}_js_stops_with_explicit_error_when_d1_binding_missing`,
      async () => {
        await withMockFetch(neverCallFetch, async () => {
          // SPOTS_D1_ENABLED="true" but SPOTS_DB is absent -- the exact
          // misconfiguration this fix targets.
          const env = { SPOTS_D1_ENABLED: 'true' };
          const response = await call(env);
          const body = await response.text();
          assert.equal(response.status, 500, `${name}.js must return 500, got ${response.status} / ${JSON.stringify(body)}`);
          assert.match(
            JSON.stringify(body),
            /SPOTS_DB|D1バインディング/,
            `${name}.js's error body must explain the missing binding, got ${JSON.stringify(body)}`,
          );
        });
      },
    );

    await checkAsync(
      `${name}_js_ordinary_rollback_unaffected_falls_through_to_render`,
      async () => {
        let renderCalled = false;
        const mock = async (url) => {
          renderCalled = true;
          return new Response(JSON.stringify({ status: 'ok' }), { status: 200, headers: { 'Content-Type': 'application/json' } });
        };
        await withMockFetch(mock, async () => {
          // The ordinary rollback case: SPOTS_D1_ENABLED unset entirely
          // (not "true" at all) -- spotsD1Misconfigured() must stay false,
          // and the usual Render fallback must still run unchanged.
          const env = {};
          await call(env);
          assert.equal(renderCalled, true, `${name}.js must still fall through to Render when D1 is simply OFF (not misconfigured)`);
        });
      },
    );
  }

  console.log(`\n${passed} passed, ${failures} failed`);
  if (failures > 0) {
    process.exit(1);
  }
}

run();
