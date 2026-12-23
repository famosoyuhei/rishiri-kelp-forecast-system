// Local, Cloudflare-free smoke test for the D1-mode spot endpoints added in
// Cloudflare Slice 2 (docs/cloudflare_slice2_d1_spots_setup.md).
//
// Like scripts/test_pages_functions_proxy.mjs, this cannot exercise real
// Cloudflare Pages/D1 infrastructure -- it imports the real
// functions/add.js, functions/delete.js, functions/api/spots.js,
// functions/all_spots_array.js.js, functions/_shared/{d1,spots,redis}.js
// modules and runs them against an in-memory fake D1 binding and a mocked
// fetch() (for Upstash), using only Node's built-ins. See
// docs/cloudflare_slice2_d1_spots_setup.md §3's "未検証事項" for what this
// cannot verify (real Cloudflare Pages routing precedence, _routes.json,
// ASSETS.fetch, and wrangler's actual --json output shape).
//
// Run: node scripts/test_pages_functions_spots.mjs

import { deletedMarkCommand } from './fake_deleted_marks.mjs';
import assert from 'node:assert/strict';

import { onRequest as addOnRequest } from '../functions/add.js';
import { onRequest as deleteOnRequest } from '../functions/delete.js';
import { onRequest as spotsOnRequest } from '../functions/api/spots.js';
import { onRequest as arrayJsOnRequest } from '../functions/all_spots_array.js.js';
import { generateSpotName, validateTerrainForSpot, sanitizeCsvField } from '../functions/_shared/spots.js';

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

/** Minimal in-memory fake of the Cloudflare D1 binding surface d1.js uses. */
function makeFakeD1(initialRows) {
  const rows = new Map(initialRows.map((r) => [r.name, { ...r }]));

  function statement(sql) {
    let boundArgs = [];
    const stmt = {
      bind(...args) {
        boundArgs = args;
        return stmt;
      },
      async all() {
        if (/SELECT .* FROM spots ORDER BY name/.test(sql)) {
          const results = [...rows.values()].sort((a, b) => (a.name < b.name ? -1 : 1));
          return { results };
        }
        throw new Error(`fake D1: unhandled .all() SQL: ${sql}`);
      },
      async first() {
        if (/SELECT .* FROM spots WHERE name = \?/.test(sql)) {
          const [name] = boundArgs;
          return rows.has(name) ? { ...rows.get(name) } : null;
        }
        throw new Error(`fake D1: unhandled .first() SQL: ${sql}`);
      },
      async run() {
        if (/INSERT INTO spots/.test(sql)) {
          const [name, lat, lon, town, district, buraku] = boundArgs;
          if (rows.has(name)) throw new Error(`fake D1: duplicate name ${name}`);
          rows.set(name, { name, lat, lon, town, district, buraku });
          return { meta: { changes: 1 } };
        }
        if (/DELETE FROM spots WHERE name = \?/.test(sql)) {
          const [name] = boundArgs;
          const existed = rows.delete(name);
          return { meta: { changes: existed ? 1 : 0 } };
        }
        throw new Error(`fake D1: unhandled .run() SQL: ${sql}`);
      },
    };
    return stmt;
  }

  return { prepare: statement, _rows: rows };
}

async function run() {
  // --- generateSpotName/validateTerrainForSpot/sanitizeCsvField unit checks ---
  check('generateSpotName matches verified Python output for a real CSV coordinate', () => {
    // Cross-checked against Python's generate_spot_name() (start.py:343-347)
    // directly in this task's session on 2005 random+boundary cases; this
    // one fixed case is a regression pin, not the full verification.
    assert.equal(generateSpotName(45.1021947, 141.247311), 'H_451021_1412473');
  });
  check('validateTerrainForSpot accepts in-range and rejects out-of-range coordinates', () => {
    assert.equal(validateTerrainForSpot(45.18, 141.2).valid, true);
    assert.equal(validateTerrainForSpot(44.9, 141.2).valid, false);
    assert.equal(validateTerrainForSpot(45.18, 141.5).valid, false);
  });
  check('sanitizeCsvField strips CR/LF/NUL and truncates to 100 chars', () => {
    // Matches start.py's literal replace order (start.py:3085-3090): \r removed
    // first, then \n -> ' ', then \x00 removed -- so '\r\n' collapses to a lone
    // ' ' (the \r before it is gone before the \n->' ' substitution runs), and
    // '\x00' right after 'b' is deleted with no replacement, giving 'a bc' (not
    // 'a b c'). Confirmed against the Python code directly, not assumed.
    assert.equal(sanitizeCsvField('a\r\nb\x00c'), 'a bc');
    assert.equal(sanitizeCsvField('x'.repeat(150)).length, 100);
    assert.equal(sanitizeCsvField(undefined), '');
  });

  // --- flag-OFF fallback: every D1-aware endpoint must proxy to Render unchanged ---
  await withMockFetch(
    async () => new Response('[]', { status: 200 }),
    async (calls) => {
      const request = new Request('https://example.pages.dev/api/spots');
      await spotsOnRequest({ request, env: {} }); // no SPOTS_D1_ENABLED, no SPOTS_DB
      check('api/spots.js falls back to Render proxy when flag is off', () => {
        assert.equal(calls[0].url, 'https://rishiri-kelp-forecast-system.onrender.com/api/spots');
      });
    },
  );

  await withMockFetch(
    async () => new Response(JSON.stringify({ status: 'success' }), { status: 200 }),
    async (calls) => {
      const request = new Request('https://example.pages.dev/add', {
        method: 'POST',
        body: JSON.stringify({ lat: 45.2, lon: 141.2 }),
      });
      await addOnRequest({ request, env: {} });
      check('add.js falls back to Render proxy when flag is off', () => {
        assert.equal(calls[0].url, 'https://rishiri-kelp-forecast-system.onrender.com/add');
      });
    },
  );

  await withMockFetch(
    async () => new Response(JSON.stringify({ status: 'success' }), { status: 200 }),
    async (calls) => {
      const request = new Request('https://example.pages.dev/delete', {
        method: 'POST',
        body: JSON.stringify({ name: 'H_1234_5678' }),
      });
      await deleteOnRequest({ request, env: {} });
      check('delete.js falls back to Render proxy when flag is off', () => {
        assert.equal(calls[0].url, 'https://rishiri-kelp-forecast-system.onrender.com/delete');
      });
    },
  );

  {
    let assetsFetchCalled = false;
    const request = new Request('https://example.pages.dev/all_spots_array.js');
    const env = { ASSETS: { fetch: async () => { assetsFetchCalled = true; return new Response('const hoshibaSpots = [];'); } } };
    await arrayJsOnRequest({ request, env });
    check('all_spots_array.js.js falls back to ASSETS.fetch (static file) when flag is off', () => {
      assert.equal(assetsFetchCalled, true);
    });
  }

  // --- 2026-12-21 (ブロッカー②の第一歩修正3): 読み取りフラグ(SPOTS_D1_ENABLED)
  // はON、書き込みフラグ(SPOTS_D1_WRITES_ENABLED)が未設定のときは、add/delete は
  // Renderへプロキシせず503を直接返すこと（通常のSlice 1フォールバックと区別する） ---
  await withMockFetch(
    async () => new Response(JSON.stringify({ status: 'success' }), { status: 200 }),
    async (calls) => {
      const fakeD1 = makeFakeD1([{ name: 'H_1631_1434', lat: 45.1631035, lon: 141.1434784, town: '利尻町', district: '仙法志', buraku: '御崎' }]);
      const env = { SPOTS_D1_ENABLED: 'true', SPOTS_DB: fakeD1 }; // SPOTS_D1_WRITES_ENABLED not set
      const request = new Request('https://example.pages.dev/add', {
        method: 'POST',
        body: JSON.stringify({ lat: 45.3, lon: 141.3 }),
      });
      const response = await addOnRequest({ request, env });
      const body = await response.json();
      check('add.js returns 503 (not a Render proxy) when SPOTS_D1_ENABLED is on but SPOTS_D1_WRITES_ENABLED is unset (write-pause default)', () => {
        assert.equal(response.status, 503);
        assert.equal(body.restriction_type, 'd1_writes_paused');
        assert.equal(calls.length, 0); // no outbound fetch to Render at all
        assert.equal(fakeD1._rows.size, 1); // D1 untouched
      });
    },
  );

  await withMockFetch(
    async () => new Response(JSON.stringify({ status: 'success' }), { status: 200 }),
    async (calls) => {
      const fakeD1 = makeFakeD1([{ name: 'H_1631_1434', lat: 45.1631035, lon: 141.1434784, town: '利尻町', district: '仙法志', buraku: '御崎' }]);
      const env = { SPOTS_D1_ENABLED: 'true', SPOTS_DB: fakeD1 }; // SPOTS_D1_WRITES_ENABLED not set
      const request = new Request('https://example.pages.dev/delete', {
        method: 'POST',
        body: JSON.stringify({ name: 'H_1631_1434' }),
      });
      const response = await deleteOnRequest({ request, env });
      const body = await response.json();
      check('delete.js returns 503 (not a Render proxy) when SPOTS_D1_ENABLED is on but SPOTS_D1_WRITES_ENABLED is unset (write-pause default)', () => {
        assert.equal(response.status, 503);
        assert.equal(body.restriction_type, 'd1_writes_paused');
        assert.equal(calls.length, 0); // no outbound fetch to Render at all
        assert.equal(fakeD1._rows.has('H_1631_1434'), true); // D1 untouched
      });
    },
  );

  // --- Complementary: when SPOTS_D1_ENABLED itself is off (reads off entirely),
  // add/delete must still silently proxy to Render as before (Slice 1 fallback),
  // not return 503 ---
  await withMockFetch(
    async () => new Response(JSON.stringify({ status: 'success' }), { status: 200 }),
    async (calls) => {
      const env = {}; // SPOTS_D1_ENABLED not set at all, no SPOTS_DB binding
      const request = new Request('https://example.pages.dev/add', {
        method: 'POST',
        body: JSON.stringify({ lat: 45.3, lon: 141.3 }),
      });
      const response = await addOnRequest({ request, env });
      check('add.js still proxies to Render (200, not 503) when SPOTS_D1_ENABLED is off entirely', () => {
        assert.equal(calls[0].url, 'https://rishiri-kelp-forecast-system.onrender.com/add');
        assert.equal(response.status, 200);
      });
    },
  );

  await withMockFetch(
    async () => new Response(JSON.stringify({ status: 'success' }), { status: 200 }),
    async (calls) => {
      const env = {}; // SPOTS_D1_ENABLED not set at all, no SPOTS_DB binding
      const request = new Request('https://example.pages.dev/delete', {
        method: 'POST',
        body: JSON.stringify({ name: 'H_1631_1434' }),
      });
      const response = await deleteOnRequest({ request, env });
      check('delete.js still proxies to Render (200, not 503) when SPOTS_D1_ENABLED is off entirely', () => {
        assert.equal(calls[0].url, 'https://rishiri-kelp-forecast-system.onrender.com/delete');
        assert.equal(response.status, 200);
      });
    },
  );

  // --- flag-ON: D1-mode behavior against the fake D1 binding ---
  const initialSpots = [
    { name: 'H_1631_1434', lat: 45.1631035, lon: 141.1434784, town: '利尻町', district: '仙法志', buraku: '御崎' },
    { name: 'A_1783_1383', lat: 45.1783, lon: 141.1383, town: '利尻町', district: '沓形', buraku: '泉町' },
  ];

  {
    const env = { SPOTS_D1_ENABLED: 'true', SPOTS_DB: makeFakeD1(initialSpots) };
    const request = new Request('https://example.pages.dev/api/spots');
    const response = await spotsOnRequest({ request, env });
    const body = await response.json();
    check('api/spots.js GET with flag on reads from D1, sorted by name', () => {
      assert.equal(response.status, 200);
      assert.deepEqual(body.map((s) => s.name), ['A_1783_1383', 'H_1631_1434']);
    });
  }

  {
    const env = { SPOTS_D1_ENABLED: 'true', SPOTS_DB: makeFakeD1(initialSpots) };
    const request = new Request('https://example.pages.dev/all_spots_array.js');
    const response = await arrayJsOnRequest({ request, env });
    const text = await response.text();
    check('all_spots_array.js.js with flag on dynamically builds hoshibaSpots from D1', () => {
      assert.match(text, /const hoshibaSpots = \[/);
      assert.match(text, /"name":"H_1631_1434"/);
      assert.equal(response.headers.get('content-type'), 'application/javascript; charset=utf-8');
    });
  }

  {
    const fakeD1 = makeFakeD1(initialSpots);
    const env = { SPOTS_D1_ENABLED: 'true', SPOTS_D1_WRITES_ENABLED: 'true', SPOTS_DB: fakeD1 };
    const request = new Request('https://example.pages.dev/add', {
      method: 'POST',
      body: JSON.stringify({ lat: 45.2, lon: 141.2, town: 't', district: 'd', buraku: 'b' }),
    });
    const response = await addOnRequest({ request, env });
    const body = await response.json();
    check('add.js with flag on inserts a new spot into D1 and returns 207 (no KML/JS sync)', () => {
      assert.equal(response.status, 207);
      assert.equal(body.status, 'success');
      assert.equal(body.sync_status.kml, false);
      assert.equal(fakeD1._rows.has(body.spot.name), true);
    });
  }

  {
    // generateSpotName() is a deterministic function of lat/lon alone (see
    // functions/_shared/spots.js's own comments on the 6-digit-vs-4-digit
    // naming discrepancy) -- so to exercise the duplicate-name path
    // faithfully, submit the exact same lat/lon twice in a row, rather than
    // pre-seeding a row under the OLD 4-digit-style name and expecting it to
    // collide with a freshly generated 6-digit name for the "same" spot
    // (it won't: that mismatch IS the discrepancy this slice documents).
    const fakeD1 = makeFakeD1(initialSpots);
    const env = { SPOTS_D1_ENABLED: 'true', SPOTS_D1_WRITES_ENABLED: 'true', SPOTS_DB: fakeD1 };
    const addBody = JSON.stringify({ lat: 45.21, lon: 141.21 });
    const firstResponse = await addOnRequest({
      request: new Request('https://example.pages.dev/add', { method: 'POST', body: addBody }),
      env,
    });
    check('add.js first insert for a fresh coordinate succeeds', () => {
      assert.equal(firstResponse.status, 207);
    });
    const secondResponse = await addOnRequest({
      request: new Request('https://example.pages.dev/add', { method: 'POST', body: addBody }),
      env,
    });
    const secondBody = await secondResponse.json();
    check('add.js with flag on returns HTTP 200 (not 400/409) for a duplicate name, matching start.py:3131', () => {
      assert.equal(secondResponse.status, 200);
      assert.equal(secondBody.status, 'error');
      assert.equal(secondBody.message, '同じ座標の干場が既に存在します');
    });
  }

  await withMockFetch(
    async (url, init) => {
      if (String(url).includes('/get/hoshiba_records%3Acsv')) {
        // 2026-12-20 second-pass fix: a missing records key no longer
        // counts as confirmed "zero records" (this Worker has no local-disk
        // fallback to corroborate an absent key, unlike start.py's
        // _load_records()) -- recordsCsvTextOrThrow() now THROWS on a null
        // GET result instead of returning null. So this "unblocked delete"
        // fixture must supply an actually-decodable, header-only CSV blob
        // (JSON-string-wrapped, matching real Upstash storage) rather than
        // relying on a missing key, to exercise the genuine "confirmed no
        // records" path. gzip+base64 of just the CSV header row, then
        // json.dumps()'d, computed via Python in this task's session.
        return {
          ok: true,
          json: async () => ({
            result: '"H4sIADM9KGsC/1XKMQ6AQAgF0d6zcCdC4BebrGCALfb2GmNjO29MGuRyghK1ZlN1XKyyCmTD2HKTxpzQHuHc4z010mAs/VjmZxrLfyEhFX7c67TDwmMAAAA="',
          }),
        };
      }
      // 2026-12-26 (記録消失対応): delete.js's records check now also
      // consults the fallback-overlay hash (overlayContainsSpot()) via an
      // HGETALL pipeline call -- report it empty, this scenario is not
      // about the overlay.
      if (String(url).endsWith('/pipeline')) {
        const body = JSON.parse(init.body);
        // The per-spot lock: always free here.
        if (body[0][0] === 'SET' && body[0][1].startsWith('lock:spot:')) return { ok: true, json: async () => ([{ result: 'OK' }]) };
        const markReply = deletedMarkCommand(body[0], new Map(), new Map());
        if (markReply !== undefined) return { ok: true, json: async () => ([{ result: markReply }]) };
        if (body[0][0] === 'EVAL') return { ok: true, json: async () => ([{ result: 1 }]) };
        if (body.length === 1 && body[0][0] === 'HGETALL' && body[0][1] === 'hoshiba_records:d1_fallback_overlay') {
          return { ok: true, json: async () => ([{ result: [] }]) };
        }
        throw new Error(`mock: unexpected pipeline command ${JSON.stringify(body)}`);
      }
      return { ok: true, json: async () => ({ result: null }) }; // no line_subscriptions
    },
    async () => {
      const fakeD1 = makeFakeD1(initialSpots);
      const env = {
        SPOTS_D1_ENABLED: 'true',
        SPOTS_D1_WRITES_ENABLED: 'true',
        SPOTS_DB: fakeD1,
        UPSTASH_REDIS_REST_URL: 'https://fake-upstash.example',
        UPSTASH_REDIS_REST_TOKEN: 'fake-token',
      };
      const request = new Request('https://example.pages.dev/delete', {
        method: 'POST',
        body: JSON.stringify({ name: 'H_1631_1434' }),
      });
      const response = await deleteOnRequest({ request, env });
      const body = await response.json();
      check('delete.js with flag on deletes an unblocked spot from D1', () => {
        assert.equal(response.status, 207);
        assert.equal(body.status, 'success');
        assert.equal(fakeD1._rows.has('H_1631_1434'), false);
      });
    },
  );

  {
    const fakeD1 = makeFakeD1(initialSpots);
    const env = { SPOTS_D1_ENABLED: 'true', SPOTS_D1_WRITES_ENABLED: 'true', SPOTS_DB: fakeD1 };
    const request = new Request('https://example.pages.dev/delete', {
      method: 'POST',
      body: JSON.stringify({ name: 'A_1783_1383' }),
    });
    const response = await deleteOnRequest({ request, env });
    const body = await response.json();
    check('delete.js blocks protected special points with 403, matching start.py:3178-3189', () => {
      assert.equal(response.status, 403);
      assert.equal(body.restriction_type, 'protected_reference_point');
      assert.equal(fakeD1._rows.has('A_1783_1383'), true);
    });
  }

  await withMockFetch(
    async (url, init) => {
      if (String(url).endsWith('/pipeline')) {
        // The per-spot lock: always free here.
        const [[op]] = JSON.parse(init.body);
        return { ok: true, json: async () => ([{ result: op === 'SET' ? 'OK' : op === 'HGETALL' ? [] : 1 }]) };
      }
      if (String(url).includes('/get/hoshiba_records%3Acsv')) {
        // 2026-12-20 fix: this used to be the BARE gzip+base64 blob (no
        // surrounding JSON-string quoting), which is NOT what start.py's
        // _obs_redis_set() actually stores at this key (it always
        // json.dumps()'s its `data` argument before SET, even when `data`
        // is already a string) -- see functions/_shared/redis.js's
        // decodeRecordsBlob() docstring for the full explanation. With the
        // old bare fixture, this test kept passing even while the real
        // records check was silently broken against production's actual
        // storage format (the bug fixed 2026-12-20, confirmed via
        // scripts/test_pages_functions_delete_records_fix.mjs's
        // test_1_reproduces_against_real_stored_format). Now JSON-string-
        // wrapped (quotes included), matching real Upstash storage exactly
        // -- gzip+base64 of "date,name,result,stop_cause,did_dry,collection_time,recorded_at,correction_count,correction_reason\n2026-06-01,H_1631_1434,完全乾燥,,true,16:00,,0,\n",
        // then JSON.stringify()'d, computed via Python's own
        // _redis_blob_encode() + json.dumps() in this task's session.
        return {
          ok: true,
          json: async () => ({
            result:
              '"H4sIABqRHmsC/1WKMQoCMRBF+z3LF5LdJYUn8BYhJFMEYkYmk8IDiI3XEKzsbTyNi9dwERvhVe+9FJRQw54g1HpRNOWDj6E3QsrJJzkicikUNXP1mr9nZEmUfNC1ifxa5F7/hFBoXIfRjG5jVix23rrJejtPM5b7ZTndXo/n+3wFVDrBuq0xgMHwAUX5DpuXAAAA"',
          }),
        };
      }
      return { ok: true, json: async () => ({ result: null }) };
    },
    async () => {
      const fakeD1 = makeFakeD1(initialSpots);
      const env = {
        SPOTS_D1_ENABLED: 'true',
        SPOTS_D1_WRITES_ENABLED: 'true',
        SPOTS_DB: fakeD1,
        UPSTASH_REDIS_REST_URL: 'https://fake-upstash.example',
        UPSTASH_REDIS_REST_TOKEN: 'fake-token',
      };
      const request = new Request('https://example.pages.dev/delete', {
        method: 'POST',
        body: JSON.stringify({ name: 'H_1631_1434' }),
      });
      const response = await deleteOnRequest({ request, env });
      const body = await response.json();
      check('delete.js blocks a spot with an existing dry record (Redis "name" column, index 1)', () => {
        assert.equal(response.status, 403);
        assert.equal(body.restriction_type, 'blocked');
        assert.deepEqual(body.block_reasons, ['乾燥記録がある']);
        assert.equal(fakeD1._rows.has('H_1631_1434'), true);
      });
    },
  );

  // ── 2026-12-23 (推奨修正5) required test: a truthy but NON-STRING
  //    `name` (a number here; `!name` alone does not reject it, since a
  //    non-zero number is truthy) must be rejected with 400, not reach
  //    PROTECTED_SPOT_NAMES.includes()/getSpotByName()/recordsCsvContainsSpot(),
  //    none of which are meaningful against a non-string value. ──
  {
    const fakeD1 = makeFakeD1(initialSpots);
    const env = { SPOTS_D1_ENABLED: 'true', SPOTS_D1_WRITES_ENABLED: 'true', SPOTS_DB: fakeD1 };
    const request = new Request('https://example.pages.dev/delete', {
      method: 'POST',
      body: JSON.stringify({ name: 1631 }),
    });
    const response = await deleteOnRequest({ request, env });
    const body = await response.json();
    check('delete.js rejects a non-string "name" (a number) with 400 rather than reaching the spot/records/LINE checks', () => {
      assert.equal(response.status, 400);
      assert.equal(body.status, 'error');
      assert.equal(fakeD1._rows.size, initialSpots.length, 'no spot must have been touched');
    });
  }

  console.log(`\n${passed} passed, ${failures} failed`);
  if (failures > 0) {
    process.exit(1);
  }
}

run();
