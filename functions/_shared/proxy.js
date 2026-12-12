// Shared helper for Pages Functions that proxy a request to Render.
//
// Filenames/directories under functions/ that start with "_" are excluded
// from Pages' automatic routing (Cloudflare Pages Functions convention), so
// this module is never itself mapped to a URL -- it's imported by the
// route handlers in functions/api/[[path]].js, functions/add.js,
// functions/delete.js, functions/record.js and functions/record/[[path]].js.
//
// Render is still the only place these requests are actually handled in
// Slice 1 (docs/cloudflare_delivery_migration_design.md Slice 1 row): this
// function changes nothing about start.py's behavior, it only forwards the
// request/response unchanged. Because the proxy runs on Cloudflare's edge
// (server-to-server), the browser sees a same-origin call to the Pages
// domain and never talks to Render directly -- no CORS configuration is
// needed on either side for this to work.

export const DEFAULT_RENDER_ORIGIN = 'https://rishiri-kelp-forecast-system.onrender.com';

// Headers that are specific to the edge-to-browser hop and must not be
// forwarded to Render, or that would conflict with the Fetch API setting
// them itself.
const REQUEST_HEADERS_TO_STRIP = new Set([
  'host',
  'cf-connecting-ip',
  'cf-ipcountry',
  'cf-ray',
  'cf-visitor',
  'cf-worker',
  'cdn-loop',
  'x-forwarded-proto',
  'x-forwarded-for',
]);

// Headers that describe the transport between Render and the edge, which
// the edge's own fetch() to the browser will set correctly on its own.
const RESPONSE_HEADERS_TO_STRIP = new Set([
  'content-encoding',
  'content-length',
  'transfer-encoding',
  'connection',
  'keep-alive',
]);

function filterHeaders(headers, toStrip) {
  const out = new Headers();
  for (const [key, value] of headers.entries()) {
    if (!toStrip.has(key.toLowerCase())) {
      out.set(key, value);
    }
  }
  return out;
}

/**
 * Proxies `request` to `${renderOrigin}${renderPath}${search}`, preserving
 * method, headers (minus hop-by-hop ones) and body, and returns Render's
 * response unchanged (minus the same hop-by-hop response headers).
 *
 * @param {Request} request
 * @param {object} env - Pages Functions env, checked for RENDER_ORIGIN.
 * @param {string} renderPath - absolute path on Render, e.g. "/api/forecast".
 * @returns {Promise<Response>}
 */
export async function proxyToRender(request, env, renderPath) {
  const renderOrigin = (env && env.RENDER_ORIGIN) || DEFAULT_RENDER_ORIGIN;
  const incomingUrl = new URL(request.url);
  const targetUrl = renderOrigin.replace(/\/+$/, '') + renderPath + incomingUrl.search;

  const init = {
    method: request.method,
    headers: filterHeaders(request.headers, REQUEST_HEADERS_TO_STRIP),
    redirect: 'follow',
  };

  if (!['GET', 'HEAD'].includes(request.method)) {
    init.body = await request.arrayBuffer();
  }

  let upstream;
  try {
    upstream = await fetch(targetUrl, init);
  } catch (err) {
    return new Response(
      JSON.stringify({ status: 'error', message: 'Render upstream unreachable', detail: String(err) }),
      { status: 502, headers: { 'Content-Type': 'application/json' } },
    );
  }

  const responseHeaders = filterHeaders(upstream.headers, RESPONSE_HEADERS_TO_STRIP);
  return new Response(upstream.body, {
    status: upstream.status,
    statusText: upstream.statusText,
    headers: responseHeaders,
  });
}
