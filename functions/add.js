// Proxies POST /add (new-spot registration, start.py:3094 add_spot()) to
// Render unchanged. See docs/cloudflare_delivery_migration_design.md §1.2
// for why this route is not moved in Slice 1 (it writes hoshiba_spots.csv,
// which only D1 migration in Slice 2 addresses).
import { proxyToRender } from './_shared/proxy.js';

export async function onRequest({ request, env }) {
  return proxyToRender(request, env, '/add');
}
