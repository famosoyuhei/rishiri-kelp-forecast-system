// End-to-end local verification of the D1 spots-table rollback procedure
// (docs/cloudflare_slice2_d1_spots_setup.md §6 "切り戻し手順") against a
// REAL local SQLite database, required by the 2026-12-23 task prompt
// ("通し検証": baseline -> add/update/delete -> diff -> restore -> final
// cutover, verified locally, no Cloudflare/Preview access).
//
// This does not mock functions/_shared/d1.js's SQL -- it runs the actual
// d1.js functions (insertSpot, deleteSpotByName, getSpotByName,
// spotsD1Enabled) against a `node:sqlite` DatabaseSync wrapped in a thin
// shim that exposes the same prepare().bind().all()/.first()/.run() shape
// Cloudflare's real D1 binding exposes (verified against d1.js's actual
// call sites below). It also applies the REAL migration SQL file
// (d1/migrations/0001_create_spots_table.sql) and invokes the REAL
// scripts/export_d1_to_csv.py as a subprocess (copied into an isolated
// temp directory first -- see runExportScript() -- so it can NEVER touch
// this repository's real hoshiba_spots.csv).
//
// Scope: this covers the SPOTS TABLE rollback mechanics only (the subject
// of docs/cloudflare_slice2_d1_spots_setup.md §6). It does not exercise
// Upstash Redis (records/LINE checks, covered by
// scripts/test_pages_functions_delete_records_fix.mjs) or any real
// network/Cloudflare/Preview access.
import { DatabaseSync } from 'node:sqlite';
import { strict as assert } from 'node:assert';
import { readFileSync, mkdtempSync, writeFileSync, copyFileSync, mkdirSync, rmSync } from 'node:fs';
import { execFileSync } from 'node:child_process';
import { tmpdir } from 'node:os';
import { join, dirname } from 'node:path';
import { fileURLToPath } from 'node:url';

import { insertSpot, deleteSpotByName, getSpotByName, spotsD1Enabled, listSpots } from '../functions/_shared/d1.js';
import { onRequest as spotsOnRequest } from '../functions/api/spots.js';

const __dirname = dirname(fileURLToPath(import.meta.url));
const REPO_ROOT = join(__dirname, '..');

let passed = 0;
let failures = 0;
function check(name, fn) {
  try {
    fn();
    passed += 1;
    console.log(`PASS: ${name}`);
  } catch (err) {
    failures += 1;
    console.log(`FAIL: ${name}`);
    console.log(`  ${err && err.stack ? err.stack : err}`);
  }
}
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

// Wraps a node:sqlite DatabaseSync so functions/_shared/d1.js's calls
// (`env.SPOTS_DB.prepare(sql).bind(...).all()/.first()/.run()`, and
// `env.SPOTS_DB.prepare(sql).all()` with no bind() for listSpots()) work
// unmodified against it, matching Cloudflare D1's real binding shape:
// .all() -> {results: [...]}, .first() -> row object or null,
// .run() -> {meta: {changes: N}}.
function wrapAsD1Binding(db) {
  return {
    prepare(sql) {
      const stmt = db.prepare(sql);
      let boundArgs = [];
      const api = {
        bind(...args) {
          boundArgs = args;
          return api;
        },
        all() {
          return { results: stmt.all(...boundArgs) };
        },
        first() {
          const row = stmt.get(...boundArgs);
          return row === undefined ? null : row;
        },
        run() {
          const info = stmt.run(...boundArgs);
          return { meta: { changes: info.changes } };
        },
      };
      return api;
    },
  };
}

function snapshotSpots(db) {
  // Same column set/order as d1.js's listSpots() -- created_at/updated_at
  // are deliberately excluded from the diff below (the rollback doc's
  // "name"/"lat"/"lon"/"town"/"district"/"buraku" comparison), matching
  // the real wrangler dump shape scripts/compare_d1_to_csv.py /
  // scripts/export_d1_to_csv.py consume.
  return db.prepare('SELECT name, lat, lon, town, district, buraku FROM spots ORDER BY name').all();
}

function snapshotByName(snapshot) {
  const map = new Map();
  for (const row of snapshot) map.set(row.name, row);
  return map;
}

// Mirrors docs/cloudflare_slice2_d1_spots_setup.md §6's rewritten rollback
// procedure step 3: a set-difference between a baseline snapshot and a
// later snapshot, classifying every name as added/removed/updated.
function diffSnapshots(baseline, current) {
  const baselineByName = snapshotByName(baseline);
  const currentByName = snapshotByName(current);
  const added = [];
  const removed = [];
  const updated = [];
  for (const name of currentByName.keys()) {
    if (!baselineByName.has(name)) added.push(name);
  }
  for (const name of baselineByName.keys()) {
    if (!currentByName.has(name)) removed.push(name);
  }
  for (const [name, baseRow] of baselineByName) {
    const curRow = currentByName.get(name);
    if (!curRow) continue;
    const changed = ['lat', 'lon', 'town', 'district', 'buraku'].some((col) => baseRow[col] !== curRow[col]);
    if (changed) updated.push(name);
  }
  added.sort();
  removed.sort();
  updated.sort();
  return { added, removed, updated };
}

function sleep(ms) {
  return new Promise((resolve) => { setTimeout(resolve, ms); });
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

// P0-2 (2026-12-25, Astra必須残条件対応): the write-pause/rollback race --
// confirming 503 for NEW requests (functions/add.js/delete.js's
// spotsD1WritesEnabled() gate) does nothing to a request that was already
// in flight when the pause took effect; it keeps running on whatever
// env/code it was dispatched with and can still land its D1 write AFTER a
// human has already taken what they believe is the final rollback
// baseline, silently corrupting it.
//
// A same-request re-check of spotsD1WritesEnabled(env) right before the
// write (the "code-level mitigation" docs/cloudflare_slice2_d1_spots_setup.md
// §6 asks to consider) was investigated and is NOT a real mitigation here,
// confirmed against spotsD1WritesEnabled()'s actual implementation
// (functions/_shared/d1.js:47-49): it only reads `env.SPOTS_D1_WRITES_ENABLED`,
// a plain string binding Cloudflare Pages Functions bind once per deployment
// -- it cannot change within one already-dispatched invocation, so a second
// read inside the SAME request is provably always identical to the first.
// Implementing it would be a no-op dressed up as a safeguard, which is worse
// than not implementing it -- so this fix does NOT add one to add.js/delete.js
// (see the comment added at their existing write-pause checks for a pointer
// to this explanation).
//
// The real, effective mitigation has to be procedural, run from OUTSIDE the
// request path, by whoever performs the rollback: don't trust a single
// snapshot taken right after a 503 is confirmed -- an in-flight request can
// still land after it. Take a snapshot, wait at least as long as the
// slowest realistic in-flight request could still take to land (this repo's
// D1-mode handlers' slowest step is a single Upstash round trip -- a few
// hundred ms at worst; a multi-second margin is generous), take a second
// snapshot, and only trust the data once two CONSECUTIVE snapshots agree.
// A mismatch means something landed during the wait -- discard both and
// retake, not "one of them must be wrong".
//
// confirmConvergedSnapshot() below is that procedure, written against the
// same listSpots(env) this repo's real functions/_shared/d1.js exports (not
// a test-only reimplementation), so it is usable as-is against a real
// Cloudflare D1 binding, not only this test's SQLite shim.
// The real procedure first waits out D1_WRITE_DEADLINE_MS plus D1's own query
// limit (setup doc §6, step 2b); agreement alone cannot reveal a request that
// is still waiting on Upstash.
async function confirmConvergedSnapshot(env, { maxAttempts = 5, delayMs = 10 } = {}) {
  let previous = await listSpots(env);
  for (let attempt = 1; attempt < maxAttempts; attempt += 1) {
    await sleep(delayMs);
    // eslint-disable-next-line no-await-in-loop
    const current = await listSpots(env);
    if (JSON.stringify(previous) === JSON.stringify(current)) {
      return { converged: true, snapshot: current, attempts: attempt };
    }
    previous = current;
  }
  return { converged: false, snapshot: previous, attempts: maxAttempts };
}

// Runs the REAL scripts/export_d1_to_csv.py, but inside an isolated temp
// directory so it can never write to this repository's real
// hoshiba_spots.csv -- the script resolves its CSV_PATH as
// `Path(__file__).resolve().parents[1] / "hoshiba_spots.csv"`, so copying
// it to `<tmp>/scripts/export_d1_to_csv.py` and seeding `<tmp>/
// hoshiba_spots.csv` makes it operate entirely inside `<tmp>`.
function runExportScript(d1Dump, existingCsvRows) {
  const tmpRoot = mkdtempSync(join(tmpdir(), 'd1-rollback-e2e-'));
  try {
    mkdirSync(join(tmpRoot, 'scripts'));
    copyFileSync(
      join(REPO_ROOT, 'scripts', 'export_d1_to_csv.py'),
      join(tmpRoot, 'scripts', 'export_d1_to_csv.py'),
    );
    const csvLines = ['name,lat,lon,town,district,buraku'];
    for (const row of existingCsvRows) {
      csvLines.push([row.name, row.lat, row.lon, row.town, row.district, row.buraku].join(','));
    }
    writeFileSync(join(tmpRoot, 'hoshiba_spots.csv'), `${csvLines.join('\n')}\n`, 'utf8');

    const dumpPath = join(tmpRoot, 'd1_dump.json');
    writeFileSync(dumpPath, JSON.stringify([{ results: d1Dump }]), 'utf8');

    execFileSync('python3', [join(tmpRoot, 'scripts', 'export_d1_to_csv.py'), dumpPath, '--force'], {
      cwd: tmpRoot,
      encoding: 'utf8',
    });

    const written = readFileSync(join(tmpRoot, 'hoshiba_spots.csv'), 'utf8');
    return written;
  } finally {
    rmSync(tmpRoot, { recursive: true, force: true });
  }
}

// P0-3 (2026-12-25): runExportScript() above always passes --force, so it
// never actually exercises export_d1_to_csv.py's own row-count safety
// check (scripts/export_d1_to_csv.py:109-115) -- it only ever runs the
// bypass. This variant runs the REAL script with whatever extraArgs the
// caller gives (normally none, for the ordinary non-bypassed path) and
// reports what actually happened, instead of asserting success
// unconditionally: exitCode, stderr, and the CSV's content AFTER the
// attempt (so a test can confirm the file was left untouched when the
// safety check correctly refuses to write).
function runExportScriptRaw(d1Dump, existingCsvRows, extraArgs = []) {
  const tmpRoot = mkdtempSync(join(tmpdir(), 'd1-rollback-e2e-raw-'));
  try {
    mkdirSync(join(tmpRoot, 'scripts'));
    copyFileSync(
      join(REPO_ROOT, 'scripts', 'export_d1_to_csv.py'),
      join(tmpRoot, 'scripts', 'export_d1_to_csv.py'),
    );
    const csvLines = ['name,lat,lon,town,district,buraku'];
    for (const row of existingCsvRows) {
      csvLines.push([row.name, row.lat, row.lon, row.town, row.district, row.buraku].join(','));
    }
    const csvBefore = `${csvLines.join('\n')}\n`;
    writeFileSync(join(tmpRoot, 'hoshiba_spots.csv'), csvBefore, 'utf8');

    const dumpPath = join(tmpRoot, 'd1_dump.json');
    writeFileSync(dumpPath, JSON.stringify([{ results: d1Dump }]), 'utf8');

    let exitCode = 0;
    let stderr = '';
    try {
      execFileSync('python3', [join(tmpRoot, 'scripts', 'export_d1_to_csv.py'), dumpPath, ...extraArgs], {
        cwd: tmpRoot,
        encoding: 'utf8',
        stdio: ['ignore', 'pipe', 'pipe'],
      });
    } catch (err) {
      exitCode = typeof err.status === 'number' ? err.status : 1;
      stderr = String(err.stderr || '');
    }

    const csvAfter = readFileSync(join(tmpRoot, 'hoshiba_spots.csv'), 'utf8');
    return { exitCode, stderr, csvBefore, csvAfter };
  } finally {
    rmSync(tmpRoot, { recursive: true, force: true });
  }
}

async function run() {
  const db = new DatabaseSync(':memory:');
  const migrationSql = readFileSync(join(REPO_ROOT, 'd1', 'migrations', '0001_create_spots_table.sql'), 'utf8');
  db.exec(migrationSql);
  const env = { SPOTS_DB: wrapAsD1Binding(db) };

  // ── Step 1: baseline (pre-write) fixture + snapshot ──
  const insertBaselineRow = db.prepare(
    `INSERT INTO spots (name, lat, lon, town, district, buraku, created_at, updated_at)
     VALUES (?, ?, ?, ?, ?, ?, '2026-01-01T00:00:00.000Z', '2026-01-01T00:00:00.000Z')`,
  );
  const BASELINE_ROWS = [
    { name: 'H_0001_0001', lat: 45.1001, lon: 141.1001, town: '利尻町', district: '沓形', buraku: '泉町' },
    { name: 'H_0002_0002', lat: 45.1002, lon: 141.1002, town: '利尻町', district: '沓形', buraku: '泉町' },
    { name: 'H_0003_0003', lat: 45.1003, lon: 141.1003, town: '利尻富士町', district: '鴛泊', buraku: '本泊' },
    { name: 'H_0004_0004', lat: 45.1004, lon: 141.1004, town: '利尻富士町', district: '鴛泊', buraku: '本泊' },
  ];
  for (const row of BASELINE_ROWS) {
    insertBaselineRow.run(row.name, row.lat, row.lon, row.town, row.district, row.buraku);
  }
  const baselineSnapshot = snapshotSpots(db);

  check('e2e_01_baseline_snapshot_has_4_rows', () => {
    assert.equal(baselineSnapshot.length, 4);
    assert.deepEqual(baselineSnapshot.map((r) => r.name), BASELINE_ROWS.map((r) => r.name));
  });

  // ── Step 2: write-pause confirmed (simulated) -- real d1.js/add.js's
  // write-pause check (spotsD1WritesEnabled) is exercised separately by
  // scripts/test_pages_functions_spots.mjs; here we only confirm the
  // READS flag helper from d1.js behaves as the final-cutover step
  // (below) will rely on. ──
  check('e2e_02_spotsD1Enabled_true_during_write_window', () => {
    assert.equal(spotsD1Enabled({ SPOTS_D1_ENABLED: 'true', SPOTS_DB: env.SPOTS_DB }), true);
  });

  // ── Step 3: add/update/delete operations during the write window,
  // through the REAL functions/_shared/d1.js functions (insertSpot,
  // deleteSpotByName) -- NOT a reimplementation. ──

  // Legitimate add: a genuinely new spot (should be KEPT).
  await insertSpot(env, {
    name: 'H_0005_0005', lat: 45.1005, lon: 141.1005, town: '利尻富士町', district: '鴛泊', buraku: '栄町',
  });
  // Accidental add: e.g. a duplicate test submission (should be RESTORED
  // away, i.e. removed, since it never should have existed).
  await insertSpot(env, {
    name: 'H_0006_0006', lat: 45.1006, lon: 141.1006, town: '利尻富士町', district: '鴛泊', buraku: '栄町',
  });

  // Legitimate delete: a real decision to remove a spot (should STAY deleted).
  const deleted1 = await deleteSpotByName(env, 'H_0001_0001');
  // Accidental delete: THIS is the incident that triggers a rollback
  // (should be RESTORED from the baseline snapshot).
  const deleted2 = await deleteSpotByName(env, 'H_0002_0002');

  check('e2e_03_deletes_succeeded_via_real_d1js_deleteSpotByName', () => {
    assert.equal(deleted1, true);
    assert.equal(deleted2, true);
  });

  // "Updated" rows: functions/add.js and functions/delete.js have no
  // update path (confirmed: add.js rejects a duplicate name outright,
  // start.py:3131's own behavior -- there is no application-level route
  // that updates an existing spot's lat/lon/town/district/buraku). An
  // "updated" row can only occur via a direct `wrangler d1 execute`
  // UPDATE run outside the app -- which is exactly why the rollback
  // doc's diff still needs to detect it. Simulated here the same way a
  // real such manual operation would act: a direct SQL UPDATE.
  db.prepare('UPDATE spots SET district = ? WHERE name = ?').run('鬼脇', 'H_0003_0003'); // legitimate update (keep)
  db.prepare('UPDATE spots SET lat = ? WHERE name = ?').run(99.9999, 'H_0004_0004'); // accidental/bad update (must restore)

  const currentSnapshot = snapshotSpots(db);

  // ── Step 4: diff extraction (mirrors the rollback doc's step 3) ──
  const diff = diffSnapshots(baselineSnapshot, currentSnapshot);

  check('e2e_04_diff_detects_added_rows', () => {
    assert.deepEqual(diff.added, ['H_0005_0005', 'H_0006_0006']);
  });
  check('e2e_05_diff_detects_removed_rows_physical_delete', () => {
    // This is exactly the case PR #41's rollback-doc rewrite exists for:
    // a plain updated_at-range query cannot find these at all, because
    // deleteSpotByName() issues a real `DELETE FROM spots` -- the rows
    // are gone, not just stale. The set-difference approach used here
    // (baseline vs. current) is what makes them detectable at all.
    assert.deepEqual(diff.removed, ['H_0001_0001', 'H_0002_0002']);
  });
  check('e2e_06_diff_detects_updated_rows', () => {
    assert.deepEqual(diff.updated, ['H_0003_0003', 'H_0004_0004']);
  });

  // ── Step 5: classify each diffed item as "keep" (legitimate) or
  // "restore" (accidental) -- in real operation this is Yuhei's manual
  // decision (docs/cloudflare_slice2_d1_spots_setup.md §6's rewritten
  // procedure, step 4). Hardcoded here as the test's known-correct
  // classification of the fixture data constructed above. ──
  const classification = {
    keepAdded: ['H_0005_0005'],
    restoreAdded: ['H_0006_0006'], // must be deleted back out of D1
    keepRemoved: ['H_0001_0001'], // stays deleted
    restoreRemoved: ['H_0002_0002'], // must be re-inserted from baseline
    keepUpdated: ['H_0003_0003'],
    restoreUpdated: ['H_0004_0004'], // must be reset to baseline values
  };

  // ── Step 6: apply restores DIRECTLY TO D1 (the critical fix over the
  // pre-2026-12-23 procedure, which just always exported whatever D1
  // currently held -- restores must land in D1 BEFORE the CSV export,
  // so the exported CSV reflects the corrected state, not the raw one). ──
  for (const name of classification.restoreAdded) {
    await deleteSpotByName(env, name);
  }
  const baselineByName = snapshotByName(baselineSnapshot);
  for (const name of classification.restoreRemoved) {
    const baseRow = baselineByName.get(name);
    await insertSpot(env, {
      name: baseRow.name, lat: baseRow.lat, lon: baseRow.lon,
      town: baseRow.town, district: baseRow.district, buraku: baseRow.buraku,
    });
  }
  for (const name of classification.restoreUpdated) {
    const baseRow = baselineByName.get(name);
    db.prepare('UPDATE spots SET lat = ?, lon = ?, town = ?, district = ?, buraku = ? WHERE name = ?')
      .run(baseRow.lat, baseRow.lon, baseRow.town, baseRow.district, baseRow.buraku, name);
  }

  const correctedSnapshot = snapshotSpots(db);
  const correctedByName = snapshotByName(correctedSnapshot);

  check('e2e_07_corrected_state_keeps_legitimate_add', () => {
    assert.ok(correctedByName.has('H_0005_0005'));
  });
  check('e2e_08_corrected_state_removes_accidental_add', () => {
    assert.ok(!correctedByName.has('H_0006_0006'));
  });
  check('e2e_09_corrected_state_keeps_legitimate_delete_gone', () => {
    assert.ok(!correctedByName.has('H_0001_0001'));
  });
  check('e2e_10_corrected_state_restores_accidental_delete', () => {
    const row = correctedByName.get('H_0002_0002');
    assert.ok(row, 'H_0002_0002 must have been restored');
    assert.equal(row.lat, 45.1002);
    assert.equal(row.town, '利尻町');
  });
  check('e2e_11_corrected_state_keeps_legitimate_update', () => {
    assert.equal(correctedByName.get('H_0003_0003').district, '鬼脇');
  });
  check('e2e_12_corrected_state_reverts_accidental_update', () => {
    assert.equal(correctedByName.get('H_0004_0004').lat, 45.1004);
  });
  check('e2e_13_corrected_state_row_count', () => {
    // baseline 4 - keepRemoved(1) + keepAdded(1) = 4; restoreRemoved puts
    // H_0002_0002 back, restoreAdded takes H_0006_0006 back out.
    assert.equal(correctedSnapshot.length, 4);
  });

  // ── Step 7: export to CSV via the REAL scripts/export_d1_to_csv.py
  // (run inside an isolated temp copy -- see runExportScript() --
  // guaranteeing this never touches the real repo's hoshiba_spots.csv). ──
  const exportedCsv = runExportScript(correctedSnapshot, BASELINE_ROWS);

  check('e2e_14_export_script_produces_corrected_csv_not_raw_d1', () => {
    // csv.DictWriter (Python) writes \r\n line terminators by default --
    // normalize before comparing line-by-line.
    const lines = exportedCsv.replace(/\r\n/g, '\n').trim().split('\n');
    assert.equal(lines[0], 'name,lat,lon,town,district,buraku');
    const names = lines.slice(1).map((l) => l.split(',')[0]).sort();
    // Must match correctedSnapshot (post-restore), NOT whatever D1 held
    // right after the raw add/update/delete operations (which still had
    // H_0006_0006 and was missing H_0002_0002/had the bad H_0004_0004 lat).
    assert.deepEqual(names, ['H_0003_0003', 'H_0004_0004', 'H_0005_0005', 'H_0002_0002'].sort());
    assert.ok(!exportedCsv.includes('H_0006_0006'), 'accidental add must not appear in the exported CSV');
    assert.ok(exportedCsv.includes('H_0002_0002'), 'restored accidental delete must appear in the exported CSV');
    assert.ok(!exportedCsv.includes('99.9999'), 'reverted accidental update must not leak the bad value into the exported CSV');
  });

  // ── Step 8: final cutover -- once the CSV is confirmed synced, D1
  // reads are turned off and the app falls back to Render again. This is
  // a pure env-var flip with no D1/SQLite state of its own to verify, so
  // the only thing to check locally is that the REAL d1.js flag helper
  // actually flips as expected (the same function functions/api/spots.js,
  // functions/add.js and functions/delete.js all gate on). ──
  check('e2e_15_final_cutover_spotsD1Enabled_false_reverts_to_render_path', () => {
    assert.equal(spotsD1Enabled({ SPOTS_D1_ENABLED: undefined, SPOTS_DB: env.SPOTS_DB }), false);
    assert.equal(spotsD1Enabled({ SPOTS_D1_ENABLED: 'true', SPOTS_DB: undefined }), false);
  });

  // ── P0-3 (final-cutover parity): e2e_15 above only checks the flag
  // helper in isolation. The actual requirement is that GET /api/spots
  // itself, once D1 reads are turned off, really does return RENDER's
  // data -- not merely that spotsD1Enabled() returns false in the
  // abstract. Runs the REAL functions/api/spots.js onRequest(). ──
  await checkAsync('e2e_16_final_cutover_api_spots_actually_returns_render_data', async () => {
    const renderSpots = [{ name: 'H_9999_9999', lat: 45.1999, lon: 141.1999, town: '利尻町', district: '沓形', buraku: '泉町' }];
    let renderWasCalled = false;
    await withMockFetch(async (url) => {
      renderWasCalled = true;
      assert.ok(String(url).includes('/api/spots'));
      return new Response(JSON.stringify(renderSpots), { status: 200, headers: { 'Content-Type': 'application/json' } });
    }, async () => {
      const cutoverEnv = { SPOTS_D1_ENABLED: undefined, SPOTS_DB: env.SPOTS_DB };
      const request = new Request('https://example.pages.dev/api/spots', { method: 'GET' });
      const response = await spotsOnRequest({ request, env: cutoverEnv });
      const body = await response.json();
      assert.equal(renderWasCalled, true, 'with D1 reads off, /api/spots must actually proxy to Render, not just report the flag as false');
      assert.deepEqual(body, renderSpots, '/api/spots must return RENDER\'s data post-cutover, not whatever D1 still holds');
    });
  });

  // ── P0-3 (export-script safety-check parity): e2e_14 above only ever
  // exercises the --force bypass. These two checks run the REAL,
  // non-bypassed path -- confirming the safety check both fires
  // correctly (and leaves the CSV untouched) on a bad/partial-looking
  // dump, and gets out of the way for an ordinary small change. ──
  check('e2e_20_export_script_without_force_refuses_a_more_than_half_row_drop', () => {
    const existingCsvRows = [
      { name: 'H_A', lat: 45.1, lon: 141.1, town: 't', district: 'd', buraku: 'b' },
      { name: 'H_B', lat: 45.1, lon: 141.1, town: 't', district: 'd', buraku: 'b' },
      { name: 'H_C', lat: 45.1, lon: 141.1, town: 't', district: 'd', buraku: 'b' },
      { name: 'H_D', lat: 45.1, lon: 141.1, town: 't', district: 'd', buraku: 'b' },
    ];
    // Only 1 of 4 rows in the "dump" -- a 75% drop, well past the
    // more-than-half threshold the script refuses without --force.
    const badDump = [{ name: 'H_A', lat: 45.1, lon: 141.1, town: 't', district: 'd', buraku: 'b' }];
    const { exitCode, stderr, csvBefore, csvAfter } = runExportScriptRaw(badDump, existingCsvRows);
    assert.notEqual(exitCode, 0, 'the safety check must make the script exit non-zero, not silently proceed');
    assert.match(stderr, /less than half/);
    assert.equal(csvAfter, csvBefore, 'hoshiba_spots.csv must be left completely untouched when the safety check refuses');
  });

  check('e2e_21_export_script_without_force_succeeds_on_an_ordinary_small_change', () => {
    const existingCsvRows = [
      { name: 'H_A', lat: 45.1, lon: 141.1, town: 't', district: 'd', buraku: 'b' },
      { name: 'H_B', lat: 45.1, lon: 141.1, town: 't', district: 'd', buraku: 'b' },
      { name: 'H_C', lat: 45.1, lon: 141.1, town: 't', district: 'd', buraku: 'b' },
      { name: 'H_D', lat: 45.1, lon: 141.1, town: 't', district: 'd', buraku: 'b' },
    ];
    // 3 of 4 rows remain (one legitimate single-spot delete) -- well under
    // the more-than-half threshold, so the ordinary (non-bypassed) path
    // must succeed on its own, with no --force needed.
    const normalDump = existingCsvRows.slice(0, 3);
    const { exitCode, csvAfter } = runExportScriptRaw(normalDump, existingCsvRows);
    assert.equal(exitCode, 0, 'an ordinary small change must not need --force at all');
    const names = csvAfter.trim().split('\n').slice(1).map((l) => l.split(',')[0]).sort();
    assert.deepEqual(names, ['H_A', 'H_B', 'H_C']);
  });

  // ── P0-2 (write-pause/rollback race): reproduce the race AGAINST A NAIVE
  // single-snapshot procedure first, then show confirmConvergedSnapshot()
  // (defined above) detects and waits it out instead of producing a
  // corrupted baseline. Uses a FRESH pair of rows so this does not disturb
  // the already-asserted-on state from steps 1-8 above. ──
  await insertSpot(env, {
    name: 'H_RACE_0001', lat: 45.1101, lon: 141.1101, town: '利尻町', district: '沓形', buraku: '泉町',
  });

  await checkAsync('e2e_17_naive_single_snapshot_is_corrupted_by_an_in_flight_delete', async () => {
    // Simulates a DELETE request dispatched BEFORE the write-pause took
    // effect, still running (e.g. an Upstash round trip in flight) when a
    // human confirms a subsequent request now gets 503 -- and only THEN
    // finishes and lands in D1.
    const inFlightDelete = sleep(30).then(() => deleteSpotByName(env, 'H_RACE_0001'));

    // The human, right after confirming 503, takes what they believe is
    // the final rollback baseline.
    const naiveBaseline = await listSpots(env);
    assert.ok(
      naiveBaseline.some((r) => r.name === 'H_RACE_0001'),
      'the naive baseline is taken BEFORE the in-flight delete lands, so it still shows the row',
    );

    await inFlightDelete; // the in-flight request finishes landing its write...

    const actualCurrent = await listSpots(env);
    assert.ok(
      !actualCurrent.some((r) => r.name === 'H_RACE_0001'),
      'the row really is gone once the in-flight delete lands',
    );
    // ...which is exactly the corruption: the trusted baseline and the
    // real D1 state now disagree, and nothing in the naive procedure ever
    // noticed.
    assert.notDeepEqual(naiveBaseline.map((r) => r.name).sort(), actualCurrent.map((r) => r.name).sort());
  });

  await insertSpot(env, {
    name: 'H_RACE_0002', lat: 45.1102, lon: 141.1102, town: '利尻町', district: '沓形', buraku: '泉町',
  });

  await checkAsync('e2e_18_confirmConvergedSnapshot_waits_out_the_in_flight_delete_instead_of_trusting_a_stale_baseline', async () => {
    // Deterministic version of the e2e_17 race (no wall-clock coincidence
    // to rely on): the row is deleted exactly between
    // confirmConvergedSnapshot()'s FIRST snapshot (its "previous" baseline,
    // call #0) and its SECOND (call #1, the first loop comparison) --
    // i.e. precisely the in-flight write landing inside the convergence
    // window, which must force at least one retry before the function
    // trusts its result.
    const SELECT_SQL = /SELECT .* FROM spots ORDER BY name/;
    let callCount = 0;
    const racingDb = {
      prepare(sql) {
        const real = env.SPOTS_DB.prepare(sql);
        if (!SELECT_SQL.test(sql)) return real;
        return {
          async all() {
            if (callCount === 1) {
              // Simulates the in-flight DELETE landing right as this
              // second snapshot is being taken.
              await deleteSpotByName(env, 'H_RACE_0002');
            }
            callCount += 1;
            return real.all();
          },
        };
      },
    };

    const result = await confirmConvergedSnapshot({ SPOTS_DB: racingDb }, { maxAttempts: 10, delayMs: 1 });

    assert.ok(callCount >= 3, 'must have taken at least 2 loop comparisons (3 total reads) to converge, not accepted the first pair blindly');
    assert.equal(result.converged, true, 'once the write has actually landed and stopped changing, this must converge');
    assert.ok(
      !result.snapshot.some((r) => r.name === 'H_RACE_0002'),
      'the CONVERGED snapshot must reflect the in-flight delete having landed, unlike the naive one-shot baseline in e2e_17',
    );
  });

  await checkAsync('e2e_19_confirmConvergedSnapshot_reports_non_convergence_rather_than_a_guess', async () => {
    // An in-flight write that keeps landing throughout the whole retry
    // budget (simulated with a short recurring mutation) must never be
    // reported as "converged" -- the caller needs to know to abort/widen
    // the window, not silently proceed on an unstable read.
    let stillChurning = true;
    const churn = (async () => {
      while (stillChurning) {
        // eslint-disable-next-line no-await-in-loop
        await sleep(5);
        // eslint-disable-next-line no-await-in-loop
        await insertSpot(env, {
          name: `H_CHURN_${Math.random().toString(36).slice(2, 10)}`,
          lat: 45.12, lon: 141.12, town: '利尻町', district: '沓形', buraku: '泉町',
        }).catch(() => {});
      }
    })();
    try {
      const result = await confirmConvergedSnapshot(env, { maxAttempts: 4, delayMs: 10 });
      assert.equal(result.converged, false, 'continuous unsettled writes must be reported as non-convergence, not guessed at');
    } finally {
      stillChurning = false;
      await churn;
    }
  });

  console.log(`\n${passed} passed, ${failures} failed`);
  if (failures > 0) {
    process.exit(1);
  }
}

run();
