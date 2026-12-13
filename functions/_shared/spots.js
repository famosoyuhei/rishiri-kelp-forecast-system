// Pure validation/formatting helpers mirroring start.py's spot-management
// logic, used by the D1-mode branches of functions/add.js, functions/delete.js
// and functions/api/spots.js. Cloudflare Slice 2
// (docs/cloudflare_slice2_d1_spots_setup.md §3/§5).

export const PROTECTED_SPOT_NAMES = ['A_1783_1383', 'A_2417_1867', 'R_1800_2392'];

/**
 * Mirrors start.py's generate_spot_name() (start.py:343-347) exactly:
 * H_{int(lat*10000):04d}_{int(lon*10000):04d}. Python's int() truncates
 * toward zero; for the valid lat/lon ranges here (both positive), that is
 * the same as Math.trunc().
 */
export function generateSpotName(lat, lon) {
  const latPart = Math.trunc(lat * 10000);
  const lonPart = Math.trunc(lon * 10000);
  const pad4 = (n) => String(Math.abs(n)).padStart(4, '0');
  return `H_${pad4(latPart)}_${pad4(lonPart)}`;
}

/**
 * Mirrors start.py's validate_terrain_for_spot() bounds check
 * (start.py:349-354): 45.0 <= lat <= 45.3 and 141.1 <= lon <= 141.4.
 */
export function validateTerrainForSpot(lat, lon) {
  if (typeof lat !== 'number' || typeof lon !== 'number' || Number.isNaN(lat) || Number.isNaN(lon)) {
    return { valid: false, message: '座標が不正です' };
  }
  if (lat < 45.0 || lat > 45.3 || lon < 141.1 || lon > 141.4) {
    return { valid: false, message: '座標が利尻島の範囲外です' };
  }
  return { valid: true, message: '' };
}

/**
 * Mirrors start.py's _sanitize_csv_field() (start.py:3085-3090):
 * str(value or '').replace('\r','').replace('\n',' ').replace('\x00','')[:100]
 */
export function sanitizeCsvField(value) {
  const str = value === null || value === undefined || value === false ? '' : String(value);
  return str.replace(/\r/g, '').replace(/\n/g, ' ').replace(/\x00/g, '').slice(0, 100);
}
