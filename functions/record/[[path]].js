// Proxies GET and DELETE /record/<name>/<date> (start.py:4280 get_record(),
// start.py:4331 delete_record()) to Render unchanged.
import { proxyToRender } from '../_shared/proxy.js';

export async function onRequest({ request, env, params }) {
  const segments = Array.isArray(params.path) ? params.path : (params.path ? [params.path] : []);
  const renderPath = '/record/' + segments.join('/');
  return proxyToRender(request, env, renderPath);
}
