// Proxies POST /delete (spot deletion, start.py:3161 delete_spot()) to
// Render unchanged. See docs/cloudflare_delivery_migration_design.md §1.2.
import { proxyToRender } from './_shared/proxy.js';

export async function onRequest({ request, env }) {
  return proxyToRender(request, env, '/delete');
}
