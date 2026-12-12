// Proxies every /api/* request to Render, unchanged. Render remains the
// only place that actually handles these in Slice 1 -- see
// docs/cloudflare_delivery_migration_design.md (Slice 1 row) and
// docs/cloudflare_slice1_pages_setup.md.
//
// [[path]] is Cloudflare Pages Functions' catch-all segment syntax: this
// one file handles /api/<anything>, including nested paths such as
// /api/validation/accuracy/sheets/summary.
import { proxyToRender } from '../_shared/proxy.js';

export async function onRequest({ request, env, params }) {
  const segments = Array.isArray(params.path) ? params.path : (params.path ? [params.path] : []);
  const renderPath = '/api/' + segments.join('/');
  return proxyToRender(request, env, renderPath);
}
