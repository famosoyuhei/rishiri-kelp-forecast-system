// Proxies POST /record (drying-record add/update, start.py:4175
// add_record()) to Render unchanged. GET/DELETE on /record/<name>/<date>
// are handled separately by functions/record/[[path]].js.
import { proxyToRender } from './_shared/proxy.js';

export async function onRequest({ request, env }) {
  return proxyToRender(request, env, '/record');
}
