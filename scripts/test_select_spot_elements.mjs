// Selecting a spot must not touch an element that the page no longer has.
// selectSpot() once ended in "Cannot read properties of null (reading 'style')"
// because #contourMapSection had been removed from the HTML. Everything after
// it was skipped, and so was the rest of openLineRegistration(), its caller.
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';

const html = readFileSync(process.env.MAP_HTML || new URL('../kelp_drying_map.html', import.meta.url), 'utf8');
const ids = new Set([...html.matchAll(/\sid="([\w-]+)"/g)].map((m) => m[1]));

const parts = {
  'selectSpot()': ['async function selectSpot(index) {', '\n        }\n'],
  'the code that wraps selectSpot()': ['selectSpot = function(spotId) {', '\n        };\n'],
  'openLineRegistration()': ['function openLineRegistration(index) {', '\n        }\n'],
};

let failed = 0;
for (const [name, [from, to]] of Object.entries(parts)) {
  try {
    const start = html.indexOf(from);
    const end = html.indexOf(to, start);
    assert.ok(start > 0 && end > start, 'not found in kelp_drying_map.html');
    const used = [...html.slice(start, end).matchAll(/getElementById\('([\w-]+)'\)/g)].map((m) => m[1]);
    assert.ok(used.length > 0, 'no getElementById() call found');
    assert.deepEqual(used.filter((id) => !ids.has(id)), [], 'these elements are not in the HTML');
    console.log(`PASS: ${name} uses only elements in the HTML`);
  } catch (err) {
    failed += 1;
    console.log(`FAIL: ${name}\n  ${err.message}`);
  }
}
process.exit(failed ? 1 : 0);
