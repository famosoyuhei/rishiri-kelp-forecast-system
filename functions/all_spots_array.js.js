// GET /all_spots_array.js -- Cloudflare Slice 2 (docs/cloudflare_slice2_d1_spots_setup.md §3).
//
// Filename convention: Cloudflare Pages Functions maps functions/<path>.js
// to the URL path "/<path>" exactly (not "/<path>.js"), so a function file
// for the URL "/all_spots_array.js" must itself be named
// "all_spots_array.js.js" -- this is Cloudflare's documented convention for
// a Function matching a path that itself ends in ".js", not a typo.
//
// This is the MORE operationally important of this slice's two read
// endpoints: kelp_drying_map.html:29 loads this file via a <script> tag as
// its PRIMARY spot-data source (the global `hoshibaSpots` array used
// everywhere in the map/chatbot UI); GET /api/spots (functions/api/spots.js)
// is only a fallback the frontend calls when that global is undefined
// (kelp_drying_map.html:3897-3902).
//
// UNVERIFIED IN THIS TASK (no live Cloudflare access): Cloudflare Pages
// normally serves a static asset directly, bypassing Functions, when one
// exists at the exact request path -- and public/all_spots_array.js IS a
// real static file (scripts/build_pages_public.sh copies the repo-root
// all_spots_array.js there on every build). cloudflare/_routes.json
// (copied to public/_routes.json by that same build script) is this
// change's attempt to force this specific path through this Function
// instead of the static file, using Pages' documented _routes.json
// "include" mechanism. This Function/static-file interaction has NOT been
// confirmed against a live deploy here. If the Pages preview shows the
// static file winning instead of this Function (i.e. the spot list never
// updates after a D1 /add or /delete while the flag is on), that is the
// routing assumption failing and needs a follow-up fix -- see the PR
// body's verification checklist.
//
// Flag ON without a D1 binding: explicit 500, like the other D1 routes, so a
// misconfiguration is not hidden behind the static file.
//
// Flag OFF: falls through to the static asset via the
// ASSETS binding (Cloudflare Pages Functions' documented way to reach the
// normal static-asset response from within a Function -- also unverified
// live here), so default behavior is unchanged from Slice 1.
import { spotsD1Enabled, spotsD1Misconfigured, listSpots, renderSpotsArrayJs } from './_shared/d1.js';

export async function onRequest({ request, env }) {
  if (request.method !== 'GET' && request.method !== 'HEAD') {
    return env.ASSETS.fetch(request);
  }

  if (spotsD1Misconfigured(env)) {
    return new Response(
      '// SPOTS_D1_ENABLEDがtrueですが、D1バインディング(SPOTS_DB)が見つかりません。設定を確認してください。\n',
      { status: 500, headers: { 'Content-Type': 'application/javascript; charset=utf-8', 'Cache-Control': 'no-store' } },
    );
  }

  if (!spotsD1Enabled(env)) {
    return env.ASSETS.fetch(request);
  }

  try {
    const spots = await listSpots(env);
    const body = renderSpotsArrayJs(spots);
    return new Response(body, {
      status: 200,
      headers: { 'Content-Type': 'application/javascript; charset=utf-8' },
    });
  } catch (err) {
    // D1 read failed while the flag is ON: fall back to the static
    // (possibly stale, but known-good) committed file rather than serving
    // a broken page to every visitor -- unlike /api/spots above, this file
    // is loaded unconditionally by every page view, so failing open here
    // is the safer choice for this one endpoint specifically.
    return env.ASSETS.fetch(request);
  }
}
