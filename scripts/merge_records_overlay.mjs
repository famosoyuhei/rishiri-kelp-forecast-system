// Merges records held in the D1-fallback overlay into Render's records.
//
//   node scripts/merge_records_overlay.mjs           # dry run, writes nothing
//   node scripts/merge_records_overlay.mjs --apply   # merges
//
// Needs UPSTASH_REDIS_REST_URL and UPSTASH_REDIS_REST_TOKEN in the
// environment; RENDER_ORIGIN is optional. Exit code 0 only if the overlay is
// empty afterwards. When to run it: docs/cloudflare_slice2_d1_spots_setup.md,
// "フォールバック記録の統合".
import { mergeAllOverlayRecords } from '../functions/_shared/records_overlay.js';

const apply = process.argv.includes('--apply');
const { results, remaining } = await mergeAllOverlayRecords(process.env, { apply });
for (const { field, outcome } of results) console.log(`${field}\t${outcome}`);
console.log(`${apply ? 'apply' : 'dry run'}: ${results.length} examined, ${remaining} remaining in the overlay`);
process.exitCode = remaining === 0 ? 0 : 1;
