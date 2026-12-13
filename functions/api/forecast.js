// GET /api/forecast -- Cloudflare Slice 3 (docs/cloudflare_slice3_forecast_setup.md).
//
// This file is a specific-path Pages Function, following the same pattern
// as functions/api/spots.js (Cloudflare Slice 2). Per Cloudflare Pages
// Functions' documented routing convention, a specific-path file like this
// one takes precedence over the catch-all functions/api/[[path]].js for an
// exact "/api/forecast" match, so this file intercepts that one path while
// every other /api/* path keeps proxying to Render via [[path]].js
// unchanged. UNVERIFIED IN THIS TASK unless confirmed in a live Pages
// preview -- see docs/cloudflare_slice3_forecast_setup.md's verification
// section and the PR body's "未確認事項" for the result of that check.
//
// When FORECAST_CUTOVER_ENABLED is not the exact string 'true', or Upstash
// is not configured (UPSTASH_REDIS_REST_URL / UPSTASH_REDIS_REST_TOKEN),
// or the request has no non-empty `name` query parameter, or the method is
// not GET/HEAD, this falls through to proxyToRender() exactly as
// functions/api/[[path]].js already does today -- i.e. default (flag OFF)
// behavior is byte-for-byte identical to before this file existed, same as
// Slice 2's spots.js.
//
// Deliberately different from spots.js's D1-failure handling: spots.js
// returns an explicit 503 when D1 itself fails while its flag is ON,
// because there is no other live source of truth once D1 is the system of
// record. Here, Render's own get_forecast() (start.py:1409 onward) ALWAYS
// has a live computation fallback behind this same cache (that is exactly
// what _read_forecast_cutover_cache() returning None causes it to do --
// see start.py:1436-1444) -- so a cache miss or Upstash problem on the
// Workers side must fall through to that same live path via Render, not
// surface as an error. Returning 503 here instead would make the map less
// reliable than it is today, which this slice must not do.
import { proxyToRender } from '../_shared/proxy.js';
import { readForecastCutoverCache } from '../_shared/redis.js';

function forecastCutoverEnabled(env) {
  // Intentionally a single, exact string check ('true'), NOT start.py's
  // more permissive _forecast_cutover_enabled() set ('1'/'true'/'yes'/'on',
  // start.py:1208) -- Cloudflare Pages environment variables are plain
  // strings with one canonical "on" spelling by convention in this repo's
  // own Slice 2 flags (SPOTS_D1_ENABLED), so this matches that convention
  // rather than Render's older, looser one. Register exactly 'true' as the
  // Pages environment variable value; anything else (unset, 'false', '1',
  // ...) keeps this OFF and the request proxies to Render as before.
  return Boolean(env) && env.FORECAST_CUTOVER_ENABLED === 'true';
}

export async function onRequest({ request, env }) {
  if (request.method !== 'GET' && request.method !== 'HEAD') {
    // start.py's get_forecast() (start.py:1409-1411) only handles GET;
    // mirror that by falling through to the Render proxy for anything else.
    return proxyToRender(request, env, '/api/forecast');
  }

  if (!forecastCutoverEnabled(env)) {
    return proxyToRender(request, env, '/api/forecast');
  }

  const url = new URL(request.url);
  const name = url.searchParams.get('name') || '';
  if (!name) {
    // Several existing frontend call sites omit `name` entirely
    // (kelp_drying_map.html:2416,3762,6362: `/api/forecast?lat=...&lon=...`
    // with no `name` param). start.py's own cache reader already always
    // misses for an empty spot_name_param (start.py:1289-1291,
    // reason='malformed'/'empty_spot_name'), i.e. Render's flag-ON path
    // already falls through to live computation for every nameless
    // request today -- so skip the Redis round-trip entirely here and go
    // straight to the proxy, which reaches that exact same live path.
    console.log('[forecast_cache] fallback reason=empty_spot_name');
    return proxyToRender(request, env, '/api/forecast');
  }

  const result = await readForecastCutoverCache(env, name);
  if (!result.hit) {
    // Never logs a value derived from the Upstash response body or an
    // error message -- only this static reason tag and the spot name
    // (itself not a secret; it is also sent as a URL query parameter by
    // the browser on every request). See
    // functions/_shared/redis.js's readForecastCutoverCache() docstring
    // for what each reason means.
    console.log(`[forecast_cache] fallback reason=${result.reason} spot_name=${name}`);
    return proxyToRender(request, env, '/api/forecast');
  }

  // start.py's get_forecast() returns the cached dict directly
  // (`return _cutover_cached`, start.py:1440), which Flask auto-jsonifies
  // -- mirrored here by serializing the same parsed object as the full
  // response body, unmodified.
  return new Response(JSON.stringify(result.data), {
    status: 200,
    headers: { 'Content-Type': 'application/json' },
  });
}
