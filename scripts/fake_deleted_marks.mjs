// Test helper: the deleted-spot mark commands of functions/_shared/redis.js,
// for fakes of the Upstash /pipeline endpoint. `marks` and `overlay` are Maps.
// Returns undefined for any other command.
export function deletedMarkCommand([op, ...a], marks, overlay) {
  const KEY = 'spots:d1_deleted';
  if (op === 'HSET' && a[0] === KEY) { marks.set(a[1], a[2]); return 1; }
  if (op === 'HGET' && a[0] === KEY) return marks.get(a[1]) ?? null;
  if (op === 'EVAL' && a[1] === '1' && a[2] === KEY) return marks.get(a[3]) === a[4] && marks.delete(a[3]) ? 1 : 0;
  if (op === 'EVAL' && a[1] === '2' && a[3] === KEY) {
    if (marks.has(a[7])) return 0;
    overlay.set(a[4], a[5]);
    return 1;
  }
  return undefined;
}
