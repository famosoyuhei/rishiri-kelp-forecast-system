// GET /api/spots -- Cloudflare Slice 2 (docs/cloudflare_slice2_d1_spots_setup.md §3).
//
// This file is a specific-path Pages Function. Per Cloudflare Pages
// Functions' documented routing convention, a specific-path file like this
// one takes precedence over the catch-all functions/api/[[path]].js for an
// exact "/api/spots" match, so this file intercepts that one path while
// every other /api/* path keeps proxying to Render via [[path]].js
// unchanged. UNVERIFIED IN THIS TASK: this precedence rule itself has not
// been confirmed against a live Cloudflare Pages deploy here (no
// Cloudflare access in this environment) -- it is Cloudflare's documented
// behavior, not something newly invented for this change. Confirm in the
// Pages preview (see the PR body's verification checklist) before relying
// on it.
//
// When SPOTS_D1_ENABLED is not "true", or no SPOTS_DB D1 binding exists,
// this falls through to proxyToRender() exactly as functions/api/[[path]].js
// already does today -- i.e. default (flag OFF) behavior is byte-for-byte
// identical to before this file existed.
import { proxyToRender } from '../_shared/proxy.js';
import { spotsD1Enabled, listSpots } from '../_shared/d1.js';

export async function onRequest({ request, env }) {
  if (request.method !== 'GET' && request.method !== 'HEAD') {
    // start.py's get_spots() (start.py:2347-2370) only handles GET; mirror
    // that by falling through to the Render proxy for anything else so
    // behavior for non-GET methods on this path is unchanged.
    return proxyToRender(request, env, '/api/spots');
  }

  if (!spotsD1Enabled(env)) {
    return proxyToRender(request, env, '/api/spots');
  }

  try {
    const spots = await listSpots(env);
    return new Response(JSON.stringify(spots), {
      status: 200,
      headers: { 'Content-Type': 'application/json' },
    });
  } catch (err) {
    // Mirrors start.py's get_spots() own except-clause shape
    // (returns {error, message, status} with HTTP 503) on failure, rather
    // than silently falling back to Render -- a D1 read failure while the
    // flag is deliberately ON should surface as an error, not mask itself
    // by querying a possibly-stale Render/CSV copy under the hood.
    return new Response(
      JSON.stringify({ error: true, message: 'D1 spots query failed', detail: String(err), status: 503 }),
      { status: 503, headers: { 'Content-Type': 'application/json' } },
    );
  }
}
