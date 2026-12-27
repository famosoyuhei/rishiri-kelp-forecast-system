"""
LINE Messaging API integration for Rishiri Kelp Forecast System.

Environment variables required:
    LINE_CHANNEL_ACCESS_TOKEN  - LINE Messaging API channel access token
    LINE_CHANNEL_SECRET        - LINE Messaging API channel secret
    LINE_ENABLED               - 'true' to activate (default: false)
    LINE_ADMIN_NOTIFY_SECRET   - Secret for /api/line/notify endpoint
    LINE_ADD_FRIEND_URL        - (optional) LINE友だち追加URL (e.g. https://lin.ee/xxx)
                                 Exposed via /api/line/status for the web UI banner.

NOTE on forecast accuracy:
    By default this module keeps the temporary simplified forecast path used for
    operational resilience.  When LINE_WEB_FORECAST_ENABLED=true, notification
    forecasts are first generated through the same corrected /api/forecast
    domain path used by the web app, then converted to LINE text.  If that path
    fails, LINE falls back to the simplified prefetch/direct path.

Subscription data is persisted in line_subscriptions.json (not mixed with
existing 4-file CSV sync system).
"""
import os
import json
import hmac
import hashlib
import base64
import contextlib
import logging
import re
import csv
import time
import threading
from datetime import datetime, timezone, timedelta

import requests as _requests

from open_meteo_guard import (
    OpenMeteoCircuitOpenError,
    OpenMeteoRateLimitError,
    get_circuit,
    guarded_get,
    is_circuit_open,
    om_apikey_suffix,
    om_host,
)
from open_meteo_prefetch import (
    LINE_DAILY_VARS,
    LINE_FORECAST_DAYS,
    LINE_HOURLY_VARS,
    LINE_TIMEZONE,
    bool_env as _prefetch_bool_env,
    line_forecast_request,
    load_prefetch,
    registered_spot_ids,
)
from line_web_forecast_compare import (
    log_shadow_comparison,
    shadow_compare_enabled,
    web_day_from_forecast_history,
)

logger = logging.getLogger(__name__)

_TRUE_VALUES = {'1', 'true', 'yes', 'on'}

# ---------------------------------------------------------------------------
# Configuration helpers — read from environment at call time so that
# os.environ changes (tests, hot-reload) take effect without reimport.
# ---------------------------------------------------------------------------

def _cfg() -> dict:
    """Return current LINE config from environment variables."""
    return {
        'token':          os.environ.get('LINE_CHANNEL_ACCESS_TOKEN', ''),
        'secret':         os.environ.get('LINE_CHANNEL_SECRET', ''),
        'enabled':        os.environ.get('LINE_ENABLED', 'false').lower() == 'true',
        'admin_secret':   os.environ.get('LINE_ADMIN_NOTIFY_SECRET', ''),
        'add_friend_url': os.environ.get('LINE_ADD_FRIEND_URL', ''),
    }


# Module-level aliases kept for backwards compatibility with test monkeypatching.
# Prefer calling _cfg() inside functions.
LINE_CHANNEL_ACCESS_TOKEN = ''
LINE_CHANNEL_SECRET = ''
LINE_ENABLED = False
LINE_ADMIN_NOTIFY_SECRET = ''

JST = timezone(timedelta(hours=9))
LINE_MESSAGING_API = 'https://api.line.me/v2/bot/message'
SUBSCRIPTIONS_FILE = os.path.join(
    os.path.dirname(os.path.abspath(__file__)), 'line_subscriptions.json'
)
_UPSTASH_REDIS_KEY = 'line_subscriptions'
SPOTS_CSV = os.path.join(
    os.path.dirname(os.path.abspath(__file__)), 'hoshiba_spots.csv'
)
RECORDS_CSV = os.path.join(
    os.path.dirname(os.path.abspath(__file__)), 'hoshiba_records.csv'
)

_LINE_RECORD_COLUMNS = [
    'date', 'name', 'result', 'stop_cause', 'did_dry',
    'collection_time', 'recorded_at', 'correction_count', 'correction_reason',
]
_VALID_RESULTS = ['完全乾燥', '概ね乾燥', '半乾燥', 'ほぼ乾燥なし']
_VALID_STOP_CAUSES = [
    '雨が降った',
    '霧が出た・昆布が湿り戻った',
    '飛散リスク・強風',
    '曇り続きで乾かなかった',
    '天候以外',
]
_PENDING_EXPIRY_MINUTES = 30

# ---------------------------------------------------------------------------
# Signature verification
# ---------------------------------------------------------------------------

def _mask_id(source_id: str) -> str:
    """Return a privacy-safe representation of a LINE source id for logging."""
    if len(source_id) <= 6:
        return '***'
    return source_id[:6] + '***'


def verify_line_signature(body_bytes: bytes, x_line_signature: str) -> bool:
    """Verify LINE webhook signature using HMAC-SHA256."""
    secret = _cfg()['secret']
    if not secret:
        # M-8: 本番環境では LINE_CHANNEL_SECRET 未設定を ERROR レベルで記録
        # （開発環境では CRITICAL にはしないが、明確な警告を出す）
        logger.error(
            'LINE_CHANNEL_SECRET is not set — webhook signature verification SKIPPED. '
            'Set the environment variable on Render before going live.'
        )
        return False
    digest = hmac.new(
        secret.encode('utf-8'),
        body_bytes,
        hashlib.sha256,
    ).digest()
    expected = base64.b64encode(digest).decode('utf-8')
    return hmac.compare_digest(expected, x_line_signature)

# ---------------------------------------------------------------------------
# Subscription management
# ---------------------------------------------------------------------------

def _sub_key(source_type: str, source_id: str) -> str:
    return f'{source_type}:{source_id}'


def _upstash_url() -> str:
    url = os.environ.get('UPSTASH_REDIS_REST_URL', '').strip().rstrip('/')
    if url and not url.startswith('http'):
        url = 'https://' + url
    return url


def _upstash_token() -> str:
    return os.environ.get('UPSTASH_REDIS_REST_TOKEN', '')


def _upstash_available() -> bool:
    return bool(_upstash_url() and _upstash_token())


def _upstash_get(key: str):
    """GET a value from Upstash Redis. Returns parsed JSON or None."""
    try:
        resp = _requests.get(
            f'{_upstash_url()}/get/{key}',
            headers={'Authorization': f'Bearer {_upstash_token()}'},
            timeout=8,
        )
        logger.info('Upstash GET %s → HTTP %s', key, resp.status_code)
        if resp.status_code != 200:
            logger.error('Upstash GET non-200: %s %s', resp.status_code, resp.text[:200])
            return None
        data = resp.json()
        raw = data.get('result')
        if raw is None:
            logger.info('Upstash GET %s → key not found (null)', key)
            return None
        if isinstance(raw, (dict, list)):
            # Upstash returned already-parsed JSON — return directly
            logger.info('Upstash GET %s → dict/list result, %d top-level keys', key, len(raw))
            return raw
        parsed = json.loads(raw)
        logger.info('Upstash GET %s → string result, %d top-level keys', key, len(parsed) if isinstance(parsed, dict) else -1)
        return parsed
    except Exception as e:
        logger.error('Upstash GET failed: %s', e)
        return None


def _upstash_get_or_raise(key: str):
    """_upstash_get() と違い、読めなければ例外を投げる。None は「キーなし」だけを表す。"""
    resp = _requests.get(
        f'{_upstash_url()}/get/{key}',
        headers={'Authorization': f'Bearer {_upstash_token()}'},
        timeout=8,
    )
    if resp.status_code != 200:
        raise RuntimeError(f'HTTP {resp.status_code}')
    return resp.json()['result']  # キーなしは result: null。result自体がなければ異常応答


def _upstash_set(key: str, value, ttl: 'int | None' = None) -> bool:
    """SET a value in Upstash Redis via the pipeline endpoint.

    Using /pipeline with [["SET", key, json_string]] avoids any
    ambiguity about how Upstash interprets the request body encoding.
    The value is explicitly a JSON-encoded string passed as a Redis arg.

    ttl: optional expiry in seconds (appended as ["EX", ttl] Redis args).
    Omitted by default to preserve existing callers' behavior exactly.
    """
    command = ['SET', key, json.dumps(value, ensure_ascii=False)]
    if ttl is not None:
        command += ['EX', str(ttl)]
    try:
        resp = _requests.post(
            f'{_upstash_url()}/pipeline',
            headers={
                'Authorization': f'Bearer {_upstash_token()}',
                'Content-Type': 'application/json',
            },
            json=[command],
            timeout=8,
        )
        logger.info('Upstash SET(pipeline) %s → HTTP %s body=%s', key, resp.status_code, resp.text[:120])
        result = resp.json()
        ok = isinstance(result, list) and len(result) > 0 and result[0].get('result') == 'OK'
        if not ok:
            logger.error('Upstash SET returned non-OK: %s', result)
        return ok
    except Exception as e:
        logger.error('Upstash SET failed: %s', e)
        return False


def load_subscriptions() -> dict:
    if _upstash_available():
        logger.info('load_subscriptions: Upstash available, fetching key=%s', _UPSTASH_REDIS_KEY)
        data = _upstash_get(_UPSTASH_REDIS_KEY)
        if data is not None:
            logger.info('load_subscriptions: loaded %d entries from Upstash', len(data))
            return data
        logger.warning('load_subscriptions: Upstash returned None, falling back to local file')
    else:
        logger.warning('load_subscriptions: Upstash NOT available (env vars missing?), using local file')
    return _load_local_subscriptions()


class SubscriptionsUnavailable(RuntimeError):
    """登録データ（全員分）を確認できない。「登録者なし」とは区別すること。"""


# 登録データの「読み込み→変更→全体の書き戻し」を1つずつ実行する
_subscriptions_lock = threading.RLock()


def load_subscriptions_strict() -> dict:
    """登録データを確認できなければ SubscriptionsUnavailable を投げる版の load_subscriptions()。

    load_subscriptions() は通信失敗でもローカルファイルや空の辞書を返すため、
    「登録者がいない」ことを確認する用途（干場の削除可否など）や、変更して
    書き戻す用途には使えない（書き戻すと全員の登録が消える。2026-12-23修正）。
    """
    if not _upstash_available():
        return _load_local_subscriptions()
    last_error = None
    for attempt in range(2):
        if attempt:
            time.sleep(0.5)
        try:
            raw = _upstash_get_or_raise(_UPSTASH_REDIS_KEY)
            break
        except Exception as e:
            last_error = e
    else:
        logger.error('load_subscriptions_strict: cannot read Upstash: %s', last_error)
        raise SubscriptionsUnavailable(f'cannot read {_UPSTASH_REDIS_KEY}: {last_error}')
    if raw is None:
        return _load_local_subscriptions()
    try:
        subs = json.loads(raw) if isinstance(raw, str) else raw
    except ValueError as e:
        raise SubscriptionsUnavailable(f'{_UPSTASH_REDIS_KEY} is not valid JSON: {e}') from e
    if not isinstance(subs, dict):
        raise SubscriptionsUnavailable(f'{_UPSTASH_REDIS_KEY} is not an object: {type(subs).__name__}')
    return subs


def _load_local_subscriptions() -> dict:
    if not os.path.exists(SUBSCRIPTIONS_FILE):
        return {}
    try:
        with open(SUBSCRIPTIONS_FILE, 'r', encoding='utf-8') as f:
            return json.load(f)
    except Exception as e:
        logger.error('Failed to load subscriptions: %s', e)
        return {}


class SubscriptionsNotSaved(SubscriptionsUnavailable):
    """登録データの保存を確認できない（通信の都合で実際は保存済みのこともある）。"""


def save_subscriptions(subs: dict) -> None:
    """全員分を保存する。保存を確認できなければ SubscriptionsNotSaved を投げる。

    Upstash設定済みで保存に失敗したとき、ローカルファイルには書かない
    （次の読み込みはUpstashが優先され、利用者に成功と伝えても反映されないため）。
    """
    if _upstash_available():
        for attempt in range(2):
            if attempt:
                time.sleep(0.5)
            if _upstash_set(_UPSTASH_REDIS_KEY, subs):
                logger.info('save_subscriptions: saved %d entries to Upstash', len(subs))
                return
        raise SubscriptionsNotSaved(f'cannot write {_UPSTASH_REDIS_KEY} to Upstash')
    logger.warning('save_subscriptions: Upstash NOT available, saving to local file (will be lost on redeploy!)')
    try:
        with open(SUBSCRIPTIONS_FILE, 'w', encoding='utf-8') as f:
            json.dump(subs, f, ensure_ascii=False, indent=2)
    except Exception as e:
        raise SubscriptionsNotSaved(f'cannot write {SUBSCRIPTIONS_FILE}: {e}') from e


def get_subscription(source_type: str, source_id: str) -> dict | None:
    """登録1件を返す。未登録なら None、確認できなければ SubscriptionsUnavailable。

    呼び出し元は結果を元に一覧を作り直して upsert するため、読み取り失敗を
    「未登録」として返すと、その人の既存の干場や呼び名が消える。
    """
    return load_subscriptions_strict().get(_sub_key(source_type, source_id))


def upsert_subscription(source_type: str, source_id: str, updates: dict) -> dict:
    """Create or update a subscription entry. Returns the updated entry.

    全員分を書き戻すため、読み込めないときは何も保存せず
    SubscriptionsUnavailable を投げる。
    """
    with _subscriptions_lock:
        subs = load_subscriptions_strict()
        key = _sub_key(source_type, source_id)
        now = datetime.now(JST).isoformat()
        if key not in subs:
            subs[key] = {
                'source_id': source_id,
                'source_type': source_type,
                'spots': [],
                'areas': [],
                'notify_enabled': True,
                'created_at': now,
                'updated_at': now,
            }
        subs[key].update(updates)
        subs[key]['updated_at'] = now
        save_subscriptions(subs)
        return subs[key]

# ---------------------------------------------------------------------------
# Spots data helpers
# ---------------------------------------------------------------------------

def load_spots_data() -> list:
    """Load spots from hoshiba_spots.csv."""
    spots = []
    if not os.path.exists(SPOTS_CSV):
        return spots
    try:
        with open(SPOTS_CSV, 'r', encoding='utf-8') as f:
            reader = csv.DictReader(f)
            for row in reader:
                spots.append({
                    'name': row['name'],
                    'lat': float(row['lat']),
                    'lon': float(row['lon']),
                    'town': row.get('town', ''),
                    'district': row.get('district', ''),
                    'buraku': row.get('buraku', ''),
                })
    except Exception as e:
        logger.error('Failed to load spots CSV: %s', e)
    return spots


def find_spot_by_id(spot_id: str) -> dict | None:
    """Find a spot by its name (H_XXXX_XXXX, A_XXXX_XXXX, R_XXXX_XXXX)."""
    for spot in load_spots_data():
        if spot['name'] == spot_id:
            return spot
    return None


def find_spots_by_area(area: str) -> list:
    """Find spots whose town, district, or buraku matches the given area name."""
    area = area.strip()
    results = []
    for spot in load_spots_data():
        if area in (spot['town'], spot['district'], spot['buraku']):
            results.append(spot)
    return results


# ---------------------------------------------------------------------------
# Forecast (lightweight, calls Open-Meteo directly)
# ---------------------------------------------------------------------------

_OPEN_METEO_DAILY = LINE_DAILY_VARS
_OPEN_METEO_HOURLY = LINE_HOURLY_VARS

_COMPASS_16_EN = [
    'N', 'NNE', 'NE', 'ENE',
    'E', 'ESE', 'SE', 'SSE',
    'S', 'SSW', 'SW', 'WSW',
    'W', 'WNW', 'NW', 'NNW',
]


def _compass_16_en(degrees) -> str | None:
    """Convert a meteorological wind direction in degrees to a 16-point label."""
    if degrees is None:
        return None
    try:
        deg = float(degrees) % 360
    except (TypeError, ValueError):
        return None
    return _COMPASS_16_EN[int((deg + 11.25) // 22.5) % 16]


def _wind_direction_period(directions: list) -> str | None:
    """Return first-to-last selected wind direction, e.g. WSW→NNW."""
    valid = [_compass_16_en(d) for d in directions if d is not None]
    valid = [d for d in valid if d]
    if not valid:
        return None
    if valid[0] == valid[-1]:
        return valid[0]
    return f'{valid[0]}→{valid[-1]}'


def _simple_score(precip: float, min_humidity: float, avg_wind_ms: float) -> tuple:
    """
    Simplified drying score using validated thresholds from H_1631_1434 field data.
    Returns (score: int, suitability: str).
    """
    if precip > 0:
        return 10, 'poor'

    score = 50  # base

    # Humidity contribution (validated threshold: <=94%)
    if min_humidity <= 80:
        score += 30
    elif min_humidity <= 87:
        score += 20
    elif min_humidity <= 94:
        score += 10
    else:
        score -= 15

    # Wind contribution (validated threshold: >=2.0 m/s)
    if avg_wind_ms >= 3.0:
        score += 20
    elif avg_wind_ms >= 2.0:
        score += 12
    elif avg_wind_ms >= 1.0:
        score += 2
    else:
        score -= 10

    score = max(0, min(100, score))
    if score >= 80:
        return score, 'excellent'
    elif score >= 60:
        return score, 'good'
    elif score >= 40:
        return score, 'fair'
    return score, 'poor'


def _bool_env(name: str, default: bool = False) -> bool:
    value = os.environ.get(name)
    if value is None:
        return default
    return value.strip().lower() in _TRUE_VALUES


def _line_web_forecast_enabled(source: str, spot_id: str = '') -> bool:
    """
    Gate for the corrected (foehn/terrain) web forecast path on LINE.

    2026-09-01: unconditional full rollout for every spot whenever
    LINE_WEB_FORECAST_ENABLED=true. LINE_WEB_FORECAST_CANARY_SPOT_IDS/
    registered_spot_ids() used to also narrow this to a subset of spots --
    that scoping existed purely to limit blast radius while Open-Meteo's
    free tier was 429-rate-limited (the enhanced path makes more Open-Meteo
    calls per spot than the simple one). Now that Open-Meteo is on a paid
    plan with rate limits removed across all timeframes, there is no longer
    a reason any fisherman's spot should get the uncorrected simple
    forecast via LINE while the web app gives everyone the full terrain/
    foehn-corrected one -- that gap is exactly what this function existed
    to close, and canary scoping was blocking it for anyone not already
    registered or explicitly allowlisted.
    LINE_WEB_FORECAST_CANARY_SPOT_IDS itself is untouched and still used
    elsewhere (start.py's _enhanced_prefetch_enabled(), the GitHub Actions
    prefetch job) to decide which spots get pre-cached resilience data --
    that is a separate, still-reasonable scoping concern, not a correctness
    gate like this one.
    """
    return source == 'line' and _bool_env('LINE_WEB_FORECAST_ENABLED', default=False)


def _safe_num(value, default=None):
    try:
        if value is None:
            return default
        return float(value)
    except (TypeError, ValueError):
        return default


def _web_forecast_day_to_line_day(day: dict) -> dict:
    """Convert one web /api/forecast day into the existing LINE day schema."""
    summary = day.get('daily_summary') if isinstance(day.get('daily_summary'), dict) else {}
    hourly = day.get('hourly_details') if isinstance(day.get('hourly_details'), list) else []
    humidity_values = [
        _safe_num(h.get('humidity'))
        for h in hourly
        if isinstance(h, dict) and _safe_num(h.get('humidity')) is not None
    ]
    wind_values = [
        _safe_num(h.get('wind_speed'))
        for h in hourly
        if isinstance(h, dict) and _safe_num(h.get('wind_speed')) is not None
    ]
    wind_direction_samples = []
    for sample_time in ('06:00', '13:00'):
        sample = next((h for h in hourly if isinstance(h, dict) and h.get('time') == sample_time), None)
        direction = _safe_num(sample.get('wind_direction')) if sample else None
        if direction is not None:
            wind_direction_samples.append(direction)

    score = summary.get('drying_score')
    pop = summary.get('precipitation_probability')
    line_day = {
        'date': day.get('date'),
        'day_number': day.get('day_number'),
        'precipitation': round(_safe_num(summary.get('precipitation'), 0.0), 1),
        'precipitation_0416': round(_safe_num(summary.get('precipitation'), 0.0), 2),
        'max_temp': summary.get('temperature_max'),
        'min_humidity': round(min(humidity_values), 1) if humidity_values else summary.get('humidity'),
        'avg_wind': round(sum(wind_values) / len(wind_values), 1) if wind_values else round(_safe_num(summary.get('wind_speed'), 0.0), 1),
        'wind_direction_period': _wind_direction_period(wind_direction_samples),
        'pop': int(pop) if isinstance(pop, (int, float)) else pop,
        'score': int(round(score)) if isinstance(score, (int, float)) else score,
        'suitability': summary.get('suitability'),
        'forecast_source': 'web_enhanced',
        'foehn_adjustment': (summary.get('local_risk_adjustments') or {}).get('foehn_adjustment'),
        'foehn_bonus': summary.get('foehn_bonus'),
    }
    if line_day['date'] is None or line_day['day_number'] is None:
        raise ValueError('web forecast day missing date/day_number')
    if line_day['score'] is None or line_day['suitability'] is None:
        raise ValueError('web forecast day missing score/suitability')
    return line_day


def _get_enhanced_forecast_for_spot(lat: float, lon: float, spot_id: str = '') -> list:
    """Fetch corrected web forecast days in-process and convert to LINE schema."""
    from start import get_enhanced_forecasts_for_line

    web_days = get_enhanced_forecasts_for_line(lat, lon, spot_name=spot_id)
    return [_web_forecast_day_to_line_day(day) for day in web_days]


def _parse_simple_forecast_days(data: dict, lat: float, lon: float, prefetch_meta: dict | None = None) -> list:
    """
    Parse one Open-Meteo raw response (single-location `daily`/`hourly` dict)
    into the simplified 7-day drying forecast schema. Shared by
    _get_simple_forecast_for_spot() (single-spot fetch) and
    get_simple_forecasts_batch() (2026-08-04: multi-location batch fetch), so
    both produce identical output for identical raw data.
    Returns list of daily dicts with keys:
        date, day_number, precipitation, min_humidity, avg_wind,
        wind_direction_period, pop, score, suitability
    """
    daily = data.get('daily', {})
    hourly = data.get('hourly', {})
    hourly_rh = hourly.get('relative_humidity_2m', [])
    hourly_ws = hourly.get('wind_speed_10m', [])  # km/h
    hourly_wd = hourly.get('wind_direction_10m', [])
    hourly_pr = hourly.get('precipitation', [])   # mm/h（04:00-16:00 積算に使用）

    days = []
    for i in range(min(7, len(daily.get('time', [])))):
        try:
            precip = daily['precipitation_sum'][i] or 0.0
            wind_kmh = daily['wind_speed_10m_max'][i] or 0.0
            avg_wind_ms = wind_kmh / 3.6
            pop = (daily.get('precipitation_probability_max') or [None] * 7)[i]
            max_temp = (daily.get('temperature_2m_max') or [None] * 7)[i]

            # 干場稼働時間帯 04:00-16:00 JST（13時間）
            start_h = i * 24 + 4
            end_h = start_h + 13
            work_rh = [
                hourly_rh[h]
                for h in range(start_h, min(end_h, len(hourly_rh)))
                if hourly_rh[h] is not None
            ]
            # Avg wind during working hours
            work_ws = [
                hourly_ws[h] / 3.6
                for h in range(start_h, min(end_h, len(hourly_ws)))
                if hourly_ws[h] is not None
            ]
            wind_direction_samples = []
            for sample_h in (i * 24 + 6, i * 24 + 13):
                if sample_h < len(hourly_wd) and hourly_wd[sample_h] is not None:
                    wind_direction_samples.append(hourly_wd[sample_h])
            # 04:00-16:00 積算降水量（_save_forecast_history の precipitation_0416 と同窓）
            work_pr = [
                hourly_pr[h]
                for h in range(start_h, min(end_h, len(hourly_pr)))
                if hourly_pr[h] is not None
            ]
            min_humidity = min(work_rh) if work_rh else (daily['relative_humidity_2m_mean'][i] or 100.0)
            avg_wind = sum(work_ws) / len(work_ws) if work_ws else avg_wind_ms
            precip_0416 = round(sum(work_pr), 2) if work_pr else precip

            score, suitability = _simple_score(precip, min_humidity, avg_wind)

            days.append({
                'date': daily['time'][i],
                'day_number': i,
                'precipitation': round(precip, 1),
                'precipitation_0416': precip_0416,
                'max_temp': max_temp,
                'min_humidity': round(min_humidity, 1),
                'avg_wind': round(avg_wind, 1),
                'wind_direction_period': _wind_direction_period(wind_direction_samples),
                'pop': pop,
                'score': score,
                'suitability': suitability,
                'prefetch': prefetch_meta,
            })
        except Exception as _day_err:
            logger.warning(
                'get_forecast_for_spot: skipping day %d for (%.4f, %.4f): %s',
                i, lat, lon, _day_err,
            )
            # Continue to next day rather than aborting entire forecast
    return days


def _get_simple_forecast_for_spot(lat: float, lon: float, timeout: int = 20, source: str = 'line') -> list:
    """
    Fetch simplified 7-day drying forecast from Open-Meteo for a single spot.
    Returns list of daily dicts — see _parse_simple_forecast_days() for the schema.
    """
    req = line_forecast_request(lat, lon)
    prefetch_meta = None
    if _prefetch_bool_env('OPEN_METEO_PREFETCH_ENABLED', default=False):
        data, prefetch_meta = load_prefetch(req)
        if data is not None:
            logger.info(
                '[open_meteo_prefetch] event=hit source=%s age_minutes=%s stale=%s',
                source, prefetch_meta.get('age_minutes'), prefetch_meta.get('stale'),
            )
        else:
            prefetch_only = _prefetch_bool_env('OPEN_METEO_PREFETCH_ONLY', default=False)
            # PREFETCH_ONLY exists to avoid a live Open-Meteo call *while Render's
            # circuit is actually open* (429 in progress). A prefetch miss can
            # also happen for unrelated reasons — e.g. the 2026-07-27 incident
            # where GitHub Actions' scheduled prefetch run simply never fired —
            # in which case Open-Meteo isn't actually blocking us and refusing
            # to fetch live just turns a one-off scheduling miss into a
            # guaranteed empty notification. Only skip the live fallback when
            # the circuit is genuinely open; otherwise fall through below.
            skip_direct_fetch = prefetch_only and is_circuit_open()
            logger.info(
                '[open_meteo_prefetch] event=miss source=%s reason=%s direct_fetch_skipped=%s',
                source, prefetch_meta.get('reason'), skip_direct_fetch,
            )
            if skip_direct_fetch:
                return []
    else:
        data = None

    if data is None:
        try:
            resp = guarded_get(req.url(), source=source, logger=logger, requests_module=_requests, timeout=timeout)
            resp.raise_for_status()
            data = resp.json()
        except OpenMeteoRateLimitError:
            raise
        except OpenMeteoCircuitOpenError:
            raise
        except Exception as e:
            logger.error('Open-Meteo request failed for (%.4f, %.4f): %s', lat, lon, e)
            return []

    return _parse_simple_forecast_days(data, lat, lon, prefetch_meta)


# 334地点/日のバッチ用チャンクサイズ。1リクエストのURL長を安全な範囲に保ちつつ
# （334地点分のlat/lonを1本にまとめるとURLが長大になりリスクがあるため）、
# 実際のOpen-Meteo呼び出し回数を大幅削減する（デフォルト334→7）。
# 2026-08-04: _fetch_open_meteo_multi()と同じ手法を _save_daily_forecast_snapshot()
# （毎日16:20 JST・334地点の履歴保存バッチ）にも適用。
SIMPLE_FORECAST_BATCH_CHUNK_SIZE = 50


def _fetch_simple_forecast_chunk(lat_lon_pairs: list, timeout: int, source: str) -> list:
    """Fetch+parse one chunk (<=SIMPLE_FORECAST_BATCH_CHUNK_SIZE points) in a single request."""
    n = len(lat_lon_pairs)
    lat_str = ','.join(f'{lat:.5f}' for lat, _lon in lat_lon_pairs)
    lon_str = ','.join(f'{lon:.5f}' for _lat, lon in lat_lon_pairs)
    tz = LINE_TIMEZONE.replace('/', '%2F')
    url = (
        f"{om_host('api')}/v1/forecast"
        f'?latitude={lat_str}&longitude={lon_str}'
        f'&daily={LINE_DAILY_VARS}&hourly={LINE_HOURLY_VARS}'
        f'&timezone={tz}&forecast_days={LINE_FORECAST_DAYS}{om_apikey_suffix()}'
    )
    try:
        resp = guarded_get(url, source=source, logger=logger, requests_module=_requests, timeout=timeout)
        resp.raise_for_status()
        data = resp.json()
    except OpenMeteoRateLimitError:
        raise
    except OpenMeteoCircuitOpenError:
        raise
    except Exception as e:
        logger.error('get_simple_forecasts_batch: chunk request failed (%d points): %s', n, e)
        return [[] for _ in range(n)]

    if isinstance(data, dict):
        data = [data]
    if not isinstance(data, list):
        logger.error('get_simple_forecasts_batch: unexpected response shape: %s', type(data).__name__)
        return [[] for _ in range(n)]

    out = []
    for i, (lat, lon) in enumerate(lat_lon_pairs):
        point_data = data[i] if i < len(data) else {}
        try:
            out.append(_parse_simple_forecast_days(point_data, lat, lon))
        except Exception as e:
            logger.warning('get_simple_forecasts_batch: parse failed for (%.4f, %.4f): %s', lat, lon, e)
            out.append([])
    return out


def get_simple_forecasts_batch(lat_lon_pairs: list, timeout: int = 30, source: str = 'history',
                                chunk_size: int = SIMPLE_FORECAST_BATCH_CHUNK_SIZE) -> dict:
    """
    Fetch simplified 7-day forecasts for many spots, chunk_size points at a
    time, each chunk as ONE Open-Meteo multi-location request (comma-separated
    lat/lon — same technique as start.py's _fetch_open_meteo_multi()) instead
    of one request per spot. Cuts actual Open-Meteo request volume for N spots
    from N to ceil(N/chunk_size) (334 -> 7 at the default chunk size).

    Returns {'results': list[list[dict]], 'processed': int, 'rate_limited': bool}.
    `results` has one entry per input pair, in the same order as
    lat_lon_pairs. If a chunk hits a rate limit / open circuit, processing
    stops there (matching the old per-spot loop's "abort remaining spots"
    behavior, just at chunk granularity); entries for spots not yet reached
    are `[]` (same convention as a single failed _get_simple_forecast_for_spot
    call), and `rate_limited` is True so the caller can report an accurate
    aborted-spot count.
    """
    n = len(lat_lon_pairs)
    results = [[] for _ in range(n)]
    processed = 0
    rate_limited = False
    chunk_starts = list(range(0, n, chunk_size))
    for pos, chunk_start in enumerate(chunk_starts):
        chunk = lat_lon_pairs[chunk_start:chunk_start + chunk_size]
        try:
            chunk_results = _fetch_simple_forecast_chunk(chunk, timeout=timeout, source=source)
        except (OpenMeteoRateLimitError, OpenMeteoCircuitOpenError):
            rate_limited = True
            break
        for offset, days in enumerate(chunk_results):
            results[chunk_start + offset] = days
        processed += len(chunk)
        if pos < len(chunk_starts) - 1:
            time.sleep(0.5)  # チャンク間ペーシング（_fetch_open_meteo_multi の教訓と同じ考え方）
    return {'results': results, 'processed': processed, 'rate_limited': rate_limited}


def get_forecast_for_spot(lat: float, lon: float, timeout: int = 20, source: str = 'line',
                          spot_id: str = '') -> list:
    """Fetch LINE forecast days, preferring corrected web logic when enabled."""
    if _line_web_forecast_enabled(source, spot_id=spot_id):
        try:
            days = _get_enhanced_forecast_for_spot(lat, lon, spot_id=spot_id)
            if days:
                logger.info('[line_web_forecast] event=success source=%s days=%d', source, len(days))
                return days
        except (OpenMeteoRateLimitError, OpenMeteoCircuitOpenError):
            raise
        except Exception as exc:
            if not _bool_env('LINE_WEB_FORECAST_FALLBACK_SIMPLE', default=True):
                raise
            logger.warning(
                '[line_web_forecast] event=fallback_to_simple source=%s type=%s',
                source, type(exc).__name__,
            )
    return _get_simple_forecast_for_spot(lat, lon, timeout=timeout, source=source)

# ---------------------------------------------------------------------------
# Message formatting helpers
# ---------------------------------------------------------------------------

_SUITABILITY_LABEL = {
    'excellent': '☀️ 干せます！',
    'good':      '🌤 干せそう',
    'fair':      '⛅ 微妙',
    'poor':      '🌧 干せません',
}

# 週間サマリー用短縮ラベル（1行に収める）
_SUITABILITY_SHORT = {
    'excellent': '☀️干せます',
    'good':      '🌤干せそう',
    'fair':      '⛅微妙',
    'poor':      '🌧不可',
}

_WEEKDAY_JA = ['月', '火', '水', '木', '金', '土', '日']

_DAY_NAMES = {0: '今日', 1: '明日', 2: '明後日'}


def _date_label(date_str: str, day_number: int) -> str:
    """Return e.g. '今日(5/18月)' or '5/22金'."""
    try:
        dt = datetime.strptime(date_str, '%Y-%m-%d')
        wd = _WEEKDAY_JA[dt.weekday()]
        md = f'{dt.month}/{dt.day}{wd}'
        prefix = _DAY_NAMES.get(day_number, '')
        return f'{prefix}({md})' if prefix else md
    except Exception:
        return date_str


_LINE_DISCLAIMER = '※現在は臨時のLINE簡易予報です。フェーン・地形補正を含むWeb予報と異なる場合があります。'
_LINE_ENHANCED_DISCLAIMER = '※フェーン・地形補正を含むWeb予報と同じ判定を使用しています。'


def _line_disclaimer_for_forecast(fc: dict) -> str:
    if fc.get('forecast_source') == 'web_enhanced':
        return _LINE_ENHANCED_DISCLAIMER
    return _LINE_DISCLAIMER

_NOTIFY_FOOTER = (
    '\n─────────────\n'
    '📅 沖止めは「沖止め」と返信\n'
    '⚙️「設定確認」で漁期・沖止め確認'
)

# ---------------------------------------------------------------------------
# Date parsing helpers
# ---------------------------------------------------------------------------

def _parse_date_arg(arg: str) -> 'str | None':
    """Parse '6/25', '06/25', '2026/6/25' → 'YYYY-MM-DD'. None on failure."""
    arg = arg.strip().replace('－', '/').replace('−', '/').replace('-', '/')
    now_jst = datetime.now(JST)
    year = now_jst.year
    try:
        parts = [p for p in arg.split('/') if p]
        if len(parts) == 2:
            m, d = int(parts[0]), int(parts[1])
        elif len(parts) == 3:
            year, m, d = int(parts[0]), int(parts[1]), int(parts[2])
        else:
            return None
        return datetime(year, m, d).strftime('%Y-%m-%d')
    except (ValueError, IndexError):
        return None


# ---------------------------------------------------------------------------
# Record helpers
# ---------------------------------------------------------------------------

def _parse_date_for_record(arg: str) -> 'str | None | str':
    """Parse a date for drying records. Returns YYYY-MM-DD, 'future', or None."""
    now_jst = datetime.now(JST)
    today = now_jst.date()
    arg = arg.strip()
    if arg in ('今日', '本日'):
        return today.strftime('%Y-%m-%d')
    if arg in ('昨日', 'きのう'):
        return (today - timedelta(days=1)).strftime('%Y-%m-%d')
    if arg in ('一昨日', 'おととい', '一昨日', 'おとつい'):
        return (today - timedelta(days=2)).strftime('%Y-%m-%d')
    date_str = _parse_date_arg(arg)
    if date_str is None:
        return None
    parsed = datetime.strptime(date_str, '%Y-%m-%d').date()
    if parsed > today:
        return 'future'
    return date_str


def _records_redis_restore() -> bool:
    """記録CSVをRedisから復元する。Web側と同じ start._records_redis_restore() を使う。

    以前はここに独自の復元処理があり、2026-09-10にstart.py側だけが圧縮保存へ
    変わった結果、圧縮された文字列をそのままCSVへ書き込み、起動後最初のLINE記録で
    既存の全記録を消していた（2026-12-23修正）。形式と「復元済み」の状態を
    2か所に持たないこと。start.pyは重量級のため、importは関数内で行う。
    """
    try:
        import start
    except ImportError:
        return False
    return start._records_redis_restore(RECORDS_CSV)


def _records_redis_sync() -> None:
    """ローカルの記録CSVをRedisの最新の内容に合わせる（起動後の初回は復元）。"""
    if _records_redis_restore():
        return
    try:
        import start
    except ImportError:
        return
    start._records_redis_refresh(RECORDS_CSV)


def _records_write_blocked() -> bool:
    """Redisの記録を確認できておらず、書き込むと全記録を失うおそれがあるか。"""
    try:
        import start
    except ImportError:
        return False
    return start._records_restore_blocked


def _records_lock():
    try:
        import start
    except ImportError:
        return contextlib.nullcontext()
    return start._records_lock


def _records_redis_save_from_file() -> bool:
    """現在の hoshiba_records.csv 全体を Redis に保存する（保存処理は start.py と共通）。

    2026-08-06: 戻り値を呼び出し元に伝播させ、失敗時はLINEのメッセージ上で
    ユーザーに警告する。確認せず「保存できた」と誤認して記録を失う事故があった。
    """
    try:
        import start
    except ImportError:
        return False
    try:
        with open(RECORDS_CSV, 'r', encoding='utf-8-sig', newline='') as f:
            csv_str = f.read()
    except Exception as e:
        logger.error('records save error (read local file): %s', e)
        return False
    return start._records_redis_save_csv(csv_str, RECORDS_CSV)


def _spot_refused_by_last_save(spot_id: str) -> bool:
    try:
        import start
    except ImportError:
        return False
    return spot_id in start._records_refused_spots


def _raise_if_superseded(spot_id: str, date_str: str) -> None:
    import start
    if (date_str, spot_id) in start._records_superseded:
        raise RecordSupersededError(f'{spot_id} {date_str}')


def _reflect_saved_records(spot_id: str, date_str: str) -> None:
    """保存できた記録を精度検証データへ反映する（Webの /record と同じ処理）。

    これがないと、前日より前の日付をLINEで記録したとき精度検証に入らない（毎日3:00の
    照合は前日分しか見ない）。失敗しても記録は保存済みなので、例外は投げない。
    """
    try:
        import start
        start._reflect_saved_records(start.pd.read_csv(RECORDS_CSV), (date_str, spot_id))
    except Exception as e:
        logger.error('record saved but not reflected in the accuracy data: %s', e)


class RecordSupersededError(Exception):
    """同じ干場・同じ日の記録が、別の操作で先に更新または削除されていた。"""


class SpotDeletedError(Exception):
    """記録しようとした干場が、すでに削除されている。"""


def read_existing_record(spot_id: str, date_str: str) -> 'dict | None':
    """Return existing record row for spot+date, or None if not found."""
    _records_redis_sync()
    if not os.path.exists(RECORDS_CSV):
        return None
    try:
        with open(RECORDS_CSV, 'r', encoding='utf-8-sig', newline='') as f:
            for row in csv.DictReader(f):
                if row.get('date') == date_str and row.get('name') == spot_id:
                    return dict(row)
    except Exception as e:
        logger.error('Failed to read records CSV: %s', e)
    return None


def write_line_record(spot_id: str, date_str: str, result: str,
                      stop_cause: str = '') -> bool:
    """Append or overwrite a record in hoshiba_records.csv.

    Returns True if the local file write succeeded (existing contract, kept
    for backward compatibility). Callers that need to know whether the
    write actually survives a redeploy (Redis persistence) should use
    write_line_record_detailed() instead.
    """
    local_ok, _redis_persisted = write_line_record_detailed(spot_id, date_str, result, stop_cause)
    return local_ok


def write_line_record_detailed(spot_id: str, date_str: str, result: str,
                               stop_cause: str = '') -> tuple[bool, bool]:
    """Same as write_line_record(), but returns (local_ok, redis_persisted).

    2026-08-06追加: 以前は write_line_record() がローカル書き込み成功だけを
    見て True を返し、呼び出し元はRedis保存が実際に成功したかを知る術が
    なかった。この関数は両方の成否を返すので、呼び出し元（確認フロー）が
    Redis保存失敗時にユーザーへ警告できるようにする。

    保存済みの記録をRedisで確認できないときは、何も書かずに (False, False) を返す。
    干場がすでに削除されていれば、記録を残さず SpotDeletedError を投げる。
    同じ記録が別の操作で先に更新・削除されていれば RecordSupersededError を投げる。
    """
    with _records_lock():
        return _write_line_record_locked(spot_id, date_str, result, stop_cause)


def _write_line_record_locked(spot_id: str, date_str: str, result: str,
                              stop_cause: str) -> tuple[bool, bool]:
    _records_redis_sync()
    if _records_write_blocked():
        return False, False
    now_jst = datetime.now(JST).strftime('%Y-%m-%dT%H:%M:%S+09:00')
    did_dry = '1' if result in ('完全乾燥', '概ね乾燥') else '0'
    new_row = {
        'date': date_str,
        'name': spot_id,
        'result': result,
        'stop_cause': stop_cause,
        'did_dry': did_dry,
        'collection_time': '',
        'recorded_at': now_jst,
        'correction_count': '0',
        'correction_reason': '',
    }
    try:
        existing = []
        if os.path.exists(RECORDS_CSV):
            with open(RECORDS_CSV, 'r', encoding='utf-8-sig', newline='') as f:
                reader = csv.DictReader(f)
                for row in reader:
                    if row.get('date') == date_str and row.get('name') == spot_id:
                        continue  # overwrite existing same-day record
                    existing.append({c: row.get(c, '') for c in _LINE_RECORD_COLUMNS})
        existing.append(new_row)
        with open(RECORDS_CSV, 'w', encoding='utf-8', newline='') as f:
            writer = csv.DictWriter(f, fieldnames=_LINE_RECORD_COLUMNS)
            writer.writeheader()
            writer.writerows(existing)
        redis_persisted = _records_redis_save_from_file()  # 主: デプロイをまたいで永続化
        if _spot_refused_by_last_save(spot_id):
            raise SpotDeletedError(spot_id)
        if not redis_persisted:
            logger.error(
                'Redis persistence failed for %s %s — local-only, at risk on next deploy',
                spot_id, date_str,
            )
        else:
            _reflect_saved_records(spot_id, date_str)
            _raise_if_superseded(spot_id, date_str)
        return True, redis_persisted
    except (SpotDeletedError, RecordSupersededError):
        raise
    except Exception as e:
        logger.error('Failed to write line record: %s', e)
        return False, False


# ---------------------------------------------------------------------------
# Pending action state machine (persisted in line_subscriptions.json)
# ---------------------------------------------------------------------------

def get_pending_action(source_type: str, source_id: str) -> 'dict | None':
    """Return non-expired pending_action for the subscriber, or None."""
    sub = get_subscription(source_type, source_id)
    if not sub:
        return None
    pa = sub.get('pending_action')
    if not pa:
        return None
    started = pa.get('started_at', '')
    try:
        dt = datetime.fromisoformat(started)
        if (datetime.now(JST) - dt).total_seconds() > _PENDING_EXPIRY_MINUTES * 60:
            clear_pending_action(source_type, source_id)
            return None
    except Exception:
        return None
    return pa


def set_pending_action(source_type: str, source_id: str, pa: dict) -> None:
    pa['started_at'] = pa.get('started_at', datetime.now(JST).isoformat())
    upsert_subscription(source_type, source_id, {'pending_action': pa})


def clear_pending_action(source_type: str, source_id: str) -> None:
    upsert_subscription(source_type, source_id, {'pending_action': None})


# ---------------------------------------------------------------------------
# Spot nickname management
# ---------------------------------------------------------------------------

def get_spot_nicknames(source_type: str, source_id: str) -> dict:
    """Return {nickname: spot_id} for subscriber."""
    sub = get_subscription(source_type, source_id)
    return sub.get('spot_nicknames', {}) if sub else {}


def resolve_spot_nickname(source_type: str, source_id: str, text: str) -> 'dict | None':
    """Resolve user text to a spot dict via nickname or spot_id. Returns None if not found."""
    # Direct spot ID
    if _SPOT_ID_RE.match(text):
        return find_spot_by_id(text)
    # Nickname lookup
    nicknames = get_spot_nicknames(source_type, source_id)
    spot_id = nicknames.get(text)
    if spot_id:
        return find_spot_by_id(spot_id)
    return None


# ---------------------------------------------------------------------------
# Record flow handlers
# ---------------------------------------------------------------------------

_RESULT_CHOICES = (
    '1. 完全乾燥\n2. 概ね乾燥\n3. 半乾燥\n4. ほぼ乾燥なし'
)
_STOP_CAUSE_CHOICES = (
    '1. 雨が降った\n2. 霧・湿り戻り\n3. 飛散リスク・強風\n4. 曇り続き\n5. 天候以外'
)
_RESULT_MAP = {'1': '完全乾燥', '2': '概ね乾燥', '3': '半乾燥', '4': 'ほぼ乾燥なし'}
_STOP_CAUSE_MAP = {
    '1': '雨が降った',
    '2': '霧が出た・昆布が湿り戻った',
    '3': '飛散リスク・強風',
    '4': '曇り続きで乾かなかった',
    '5': '天候以外',
}


def _needs_stop_cause(result: str) -> bool:
    return result in ('半乾燥', 'ほぼ乾燥なし')


def handle_record_start(source_type: str, source_id: str) -> str:
    """Initiate record flow: ask which spot.

    If the state cannot be saved, SubscriptionsUnavailable propagates and
    process_event() asks the user to resend: prompting anyway would leave
    them answering a question the bot no longer remembers.  Any other error
    still returns the prompt so there is never a silent no-reply.
    """
    nicknames = get_spot_nicknames(source_type, source_id)
    sub = get_subscription(source_type, source_id)
    registered_spots = sub.get('spots', []) if sub else []

    lines = ['📝 乾燥記録を入力します。\nどの干場の記録ですか？']
    if nicknames:
        lines.append('\n登録済み干場:')
        for nick, sid in list(nicknames.items())[:8]:
            lines.append(f'  {nick}（{sid}）')
        lines.append('\n他の干場を追加したい場合は「干場登録」をタップ')
    elif registered_spots:
        lines.append('\n通知登録済み干場:')
        for sid in registered_spots[:5]:
            lines.append(f'  {sid}')
        lines.append('\n他の干場を追加したい場合は「干場登録」をタップ')
    else:
        # L1ルール: ユーザーにH_XXXX_XXXX形式を入力させてはいけない。
        # 干場未登録の場合はWebアプリへ誘導し、LINE登録後に呼び名で操作できることを案内する。
        lines.append('\nまずWebアプリの地図から干場を選び「LINEで通知登録」してください。')
        lines.append('登録後、呼び名（例: 浜の前）で記録できます。')
        lines.append(f'{_APP_URL}')
    lines.append('\n「キャンセル」で中止')

    try:
        set_pending_action(source_type, source_id, {
            'type': 'record', 'step': 'ask_spot',
            'nickname': None, 'spot_id': None, 'date': None,
            'result': None, 'stop_cause': None,
        })
    except SubscriptionsUnavailable:
        raise
    except Exception:
        logger.exception(
            'handle_record_start: set_pending_action failed for %s:%s '
            '— reply sent but flow state not saved',
            source_type, source_id,
        )

    return '\n'.join(lines)


def handle_record_flow(source_type: str, source_id: str, text: str) -> str:
    """Dispatch incoming text through the record state machine."""
    pa = get_pending_action(source_type, source_id)
    if not pa:
        return handle_unknown()

    if text in ('キャンセル', 'cancel', 'Cancel', 'やめる', '中止'):
        clear_pending_action(source_type, source_id)
        return '記録をキャンセルしました。'

    step = pa.get('step')

    # --- ask_spot ---
    if step == 'ask_spot':
        spot = resolve_spot_nickname(source_type, source_id, text)
        if not spot:
            return (
                f'「{text}」が見つかりませんでした。\n'
                '干場IDまたは登録済みのニックネームを入力してください。\n'
                '「キャンセル」で中止'
            )
        pa.update({'step': 'ask_date', 'nickname': text, 'spot_id': spot['name']})
        set_pending_action(source_type, source_id, pa)
        return (
            f'✓ 干場: {text}（{spot["name"]}）\n\n'
            '📅 何日の記録ですか？\n'
            '例: 今日、昨日、5/18\n（未来の日付は登録できません）\n'
            '「キャンセル」で中止'
        )

    # --- ask_date ---
    if step == 'ask_date':
        date_str = _parse_date_for_record(text)
        if date_str == 'future':
            return '未来の日付は記録できません。\n今日以前の日付を入力してください。\n「キャンセル」で中止'
        if date_str is None:
            return '日付が認識できませんでした。\n例: 今日、昨日、5/18\n「キャンセル」で中止'
        pa.update({'step': 'ask_result', 'date': date_str})
        set_pending_action(source_type, source_id, pa)
        dt = datetime.strptime(date_str, '%Y-%m-%d')
        return (
            f'✓ 日付: {dt.month}/{dt.day}（{_WEEKDAY_JA[dt.weekday()]}）\n\n'
            '🌿 乾燥結果を選んでください:\n'
            f'{_RESULT_CHOICES}\n\n'
            '番号または名前で入力 / 「キャンセル」で中止'
        )

    # --- ask_result ---
    if step == 'ask_result':
        result = _RESULT_MAP.get(text) or (text if text in _VALID_RESULTS else None)
        if result is None:
            return (
                '番号（1〜4）または名前で入力してください:\n'
                f'{_RESULT_CHOICES}\n「キャンセル」で中止'
            )
        pa.update({'result': result})
        if _needs_stop_cause(result):
            pa['step'] = 'ask_stop_cause'
            set_pending_action(source_type, source_id, pa)
            return (
                f'✓ 結果: {result}\n\n'
                '主な原因を選んでください:\n'
                f'{_STOP_CAUSE_CHOICES}\n\n'
                '番号または名前で入力 / 「キャンセル」で中止'
            )
        pa['step'] = 'confirm'
        set_pending_action(source_type, source_id, pa)
        return _format_confirm(pa)

    # --- ask_stop_cause ---
    if step == 'ask_stop_cause':
        cause = _STOP_CAUSE_MAP.get(text) or (text if text in _VALID_STOP_CAUSES else None)
        if cause is None:
            return (
                '番号（1〜5）または名前で入力してください:\n'
                f'{_STOP_CAUSE_CHOICES}\n「キャンセル」で中止'
            )
        pa.update({'stop_cause': cause, 'step': 'confirm'})
        set_pending_action(source_type, source_id, pa)
        return _format_confirm(pa)

    # --- confirm ---
    if step == 'confirm':
        if text in ('確定', 'OK', 'ok', 'はい', '保存'):
            spot_id = pa['spot_id']
            date_str = pa['date']
            result = pa['result']
            stop_cause = pa.get('stop_cause') or ''
            clear_pending_action(source_type, source_id)
            try:
                local_ok, redis_persisted = write_line_record_detailed(spot_id, date_str, result, stop_cause)
            except SpotDeletedError:
                return f'⚠️ 干場「{pa["nickname"]}」は削除されているため、記録できませんでした。'
            except RecordSupersededError:
                return (
                    '⚠️ 同じ干場・同じ日の記録が、別の操作で先に更新または削除されました。\n'
                    '今回の内容は保存していません。訂正が必要なら、もう一度「記録」と送ってください。'
                )
            if local_ok and redis_persisted:
                dt = datetime.strptime(date_str, '%Y-%m-%d')
                msg = (
                    f'✅ 記録しました。\n'
                    f'干場: {pa["nickname"]}\n'
                    f'日付: {dt.month}/{dt.day}\n'
                    f'結果: {result}'
                )
                return msg
            # 保存を確認できないうちは「記録しました」と言わない。入力を残し、「確定」と
            # 送り直すだけでやり直せるようにする。
            pa.pop('started_at', None)
            try:
                set_pending_action(source_type, source_id, pa)
            except Exception as e:  # 入力も保存できないほどRedisに接続できない
                logger.error('could not keep the record input for a retry: %s', e)
                return '⚠️ 記録を保存できませんでした。\n少し時間をおいてから、もう一度「記録」と送ってください。'
            return (
                '⚠️ 記録をまだ保存できていません。\n'
                '少し時間をおいてから、もう一度「確定」と送ってください。\n'
                '「キャンセル」で中止できます。'
            )
        if text in ('いいえ', 'キャンセル', 'やり直し', 'no'):
            clear_pending_action(source_type, source_id)
            return '記録をキャンセルしました。'
        return '「確定」で保存、「キャンセル」でやり直しを選んでください。'

    clear_pending_action(source_type, source_id)
    return handle_unknown()


def _format_confirm(pa: dict) -> str:
    dt = datetime.strptime(pa['date'], '%Y-%m-%d')
    lines = ['📋 以下の内容で記録しますか？']

    # Warn if a record already exists for this spot+date
    existing = read_existing_record(pa['spot_id'], pa['date'])
    if existing:
        lines.append(
            f'⚠️ この干場・日付には既に記録があります:\n'
            f'  結果: {existing.get("result", "不明")}'
            + (f'  原因: {existing["stop_cause"]}' if existing.get('stop_cause') else '')
            + '\n上書きされます。'
        )

    lines += [
        f'干場: {pa["nickname"]}（{pa["spot_id"]}）',
        f'日付: {dt.month}/{dt.day}（{_WEEKDAY_JA[dt.weekday()]}）',
        f'結果: {pa["result"]}',
    ]
    if pa.get('stop_cause'):
        lines.append(f'原因: {pa["stop_cause"]}')
    lines.append('\n「確定」で保存 / 「キャンセル」でやり直し')
    return '\n'.join(lines)


_REGISTER_QR = [
    {'label': '今日の予報', 'text': '今日'},
    {'label': '干場一覧',   'text': '干場一覧'},
]

_APP_URL = 'https://rishiri-kelp-forecast-system.onrender.com/'

# Quick Reply for registration guidance — URI button opens the web app directly
_REGISTER_GUIDANCE_QR = [
    {'label': 'Webアプリを開く', 'uri': _APP_URL},
]


def handle_register_guidance() -> dict:
    """Response for 「干場登録」 tapped alone (from rich menu)."""
    return {
        'text': (
            '🗺 干場の登録・呼び名設定\n\n'
            '① Webアプリで地図から干場をタップ\n'
            '② 呼び名を入力（例: 浜の前）\n'
            '③「LINEで通知登録」をタップ\n\n'
            '登録後は「今日」で予報が届きます。'
        ),
        'quick_reply': _REGISTER_GUIDANCE_QR,
    }


def handle_register_spot_nickname(source_type: str, source_id: str,
                                  nickname: str, spot_id: str):
    """Register a nickname → spot_id mapping AND add to notification list.

    Returns dict {text, quick_reply} on success, or str on error.
    """
    if not nickname or not spot_id:
        return '入力形式: 「干場登録 ニックネーム H_XXXX_XXXX」\n例: 干場登録 浜の前 H_1631_1434'
    if not _SPOT_ID_RE.match(spot_id):
        return f'干場IDの形式が正しくありません（例: H_1631_1434）\n入力: {spot_id}'
    spot = find_spot_by_id(spot_id)
    if not spot:
        return f'{spot_id} が見つかりません。IDを確認してください。'
    sub = get_subscription(source_type, source_id)
    nicknames = dict(sub.get('spot_nicknames', {})) if sub else {}
    existing_spots = sub.get('spots', []) if sub else []

    # Update nickname: remove old mapping for this spot_id, then save new one
    old_nick = next((k for k, v in nicknames.items() if v == spot_id and k != nickname), None)
    if old_nick:
        del nicknames[old_nick]
    nicknames[nickname] = spot_id
    updates = {'spot_nicknames': nicknames}

    # Also add to notification list if not already subscribed
    newly_added = spot_id not in existing_spots
    if newly_added:
        updates.update({'spots': existing_spots + [spot_id], 'notify_enabled': True})
    upsert_subscription(source_type, source_id, updates)  # 1回で保存し、片方だけ残さない

    _undo_hint = f'\n\n解除するときは「登録解除 {nickname}」と送ってください。'

    if newly_added and old_nick:
        msg = (
            f'✓ 呼び名を「{old_nick}」→「{nickname}」に変更し、\n'
            '通知リストに追加しました！\n'
            f'毎日16:00と01:30に乾燥予報をお届けします。{_undo_hint}'
        )
    elif newly_added:
        msg = (
            f'✓ 「{nickname}」を通知リストに追加しました！\n'
            f'毎日16:00と01:30に乾燥予報をお届けします。{_undo_hint}'
        )
    elif old_nick:
        msg = f'✓ 呼び名を「{old_nick}」→「{nickname}」に変更しました。'
    else:
        msg = f'✓ 「{nickname}」の呼び名を登録しました。（通知登録済み）'

    return {'text': msg, 'quick_reply': _REGISTER_QR}


def handle_list_spots(source_type: str, source_id: str) -> str:
    """Show all registered spots with display names. H_XXXX_XXXX is not shown."""
    sub = get_subscription(source_type, source_id)
    nicknames = sub.get('spot_nicknames', {}) if sub else {}  # {nickname: spot_id}
    registered = sub.get('spots', []) if sub else []

    if not nicknames and not registered:
        return (
            '干場が登録されていません。\n'
            'Webアプリの「LINEで通知登録」ボタンから登録できます。\n'
            'https://rishiri-kelp-forecast-system.onrender.com/'
        )

    id_to_nick = {v: k for k, v in nicknames.items()}  # {spot_id: nickname}
    lines = ['【登録済み干場】']
    seen = set()
    for sid in registered:
        nick = id_to_nick.get(sid)
        spot = find_spot_by_id(sid)
        if not spot:
            # Spot no longer exists in CSV (deleted or renamed)
            label = nick or sid
            lines.append(f'・{label} ⚠️ 干場が見つかりません')
        elif nick:
            lines.append(f'・{nick}')
        else:
            auto = _auto_display_name(spot)
            lines.append(f'・{auto}（呼び名未設定）')
        seen.add(sid)
    # Nicknames for spots not in registered list (edge case)
    for nick, sid in nicknames.items():
        if sid not in seen:
            lines.append(f'・{nick}')
    lines.append('\n「記録」で乾燥記録を入力できます。')
    lines.append('個別解除: 「登録解除 呼び名」')
    return '\n'.join(lines)


def _handle_forecast_diag(source_type: str, source_id: str) -> str:
    """Diagnostic: test get_forecast_for_spot() for each registered spot.
    Shows number of days returned and whether day[0] and day[1] are present.
    Invoke by sending '予報診断' in LINE chat.
    """
    spots = _get_sub_spots(source_type, source_id)
    if not spots:
        return '干場が登録されていません。'
    lines = ['【予報取得診断】']
    for spot in spots:
        display = _get_spot_label(source_type, source_id, spot['name'])
        try:
            fcs = get_forecast_for_spot(spot['lat'], spot['lon'])
            n = len(fcs)
            day0_ok = n > 0
            day1_ok = n > 1
            dates = [fc.get('date', '?') for fc in fcs[:3]]
            status = '✅' if day1_ok else ('⚠️day[1]なし' if day0_ok else '❌データなし')
            lines.append(
                f'{status} {display}\n'
                f'  取得日数={n} 日付={", ".join(dates)}'
            )
        except Exception as e:
            lines.append(f'❌ {display}: 例外 {e}')
    lines.append('\n取得日数が1以下の干場は16時通知に含まれません。')
    return '\n'.join(lines)


def handle_remove_spot(source_type: str, source_id: str, label: str) -> str:
    """Remove a single registered spot by its nickname or spot_id.

    If *label* is empty, show the list of registered spots with usage hint.
    """
    sub = get_subscription(source_type, source_id)

    if not label:
        choices = _collect_user_spots(source_type, source_id)
        if not choices:
            return '登録されている干場はありません。'
        lines = ['削除したい干場の呼び名を送ってください。\n']
        for c in choices:
            lines.append(f'  ・{c["label"]}')
        lines.append('\n例：「登録解除 浜の前」')
        return '\n'.join(lines)

    # ── 呼び名 or spot_id で検索 ──────────────────────────────────────
    nicknames = dict(sub.get('spot_nicknames', {})) if sub else {}
    spots = list(sub.get('spots', [])) if sub else []

    # 1) 呼び名で検索
    spot_id = nicknames.get(label)
    if spot_id:
        del nicknames[label]
        if spot_id in spots:
            spots.remove(spot_id)
        upsert_subscription(source_type, source_id, {
            'spot_nicknames': nicknames,
            'spots': spots,
        })
        return (
            f'✓ 「{label}」を登録から外しました。\n'
            '「干場一覧」で残りの干場を確認できます。'
        )

    # 2) spot_id で直接検索（呼び名なしで登録した干場）
    if label in spots:
        spots.remove(label)
        nicknames = {k: v for k, v in nicknames.items() if v != label}
        upsert_subscription(source_type, source_id, {
            'spot_nicknames': nicknames,
            'spots': spots,
        })
        return (
            f'✓ {label} を登録から外しました。\n'
            '「干場一覧」で残りの干場を確認できます。'
        )

    # 見つからない場合
    choices = _collect_user_spots(source_type, source_id)
    if not choices:
        return '登録されている干場はありません。'
    labels = [c['label'] for c in choices]
    return (
        f'「{label}」が見つかりません。\n'
        f'登録中: {", ".join(labels)}\n'
        '呼び名を正確に入力してください。'
    )


def format_single_day(spot_name: str, fc: dict) -> str:
    """Format one day's forecast as a short LINE text."""
    label = _SUITABILITY_LABEL.get(fc['suitability'], fc['suitability'])
    date_lbl = _date_label(fc['date'], fc['day_number'])
    pop_note = f'（確率{fc["pop"]}%）' if fc.get('pop') is not None else ''
    if fc['precipitation'] > 0:
        rain_line = f'🌧 雨: {fc["precipitation"]}mm{pop_note}'
    else:
        rain_line = f'☔ 雨なし{pop_note}'
    wind_direction = fc.get('wind_direction_period')
    wind_direction_note = f'（{wind_direction}）' if wind_direction else ''
    prefetch = fc.get('prefetch') if isinstance(fc.get('prefetch'), dict) else {}
    stale_note = []
    if prefetch.get('stale'):
        stale_note = [
            '',
            '現在、予報データ更新が一時停止しているため、直近に取得した予報を使用しています。',
        ]
    lines = [
        f'【{spot_name} {date_lbl}】',
        f'{label}（{fc["score"]}点）',
        '',
        rain_line,
        f'💨 風: 平均{fc["avg_wind"]}m/s{wind_direction_note}',
        f'💦 湿度: {fc["min_humidity"]}%（最低）',
        *stale_note,
        '',
        _line_disclaimer_for_forecast(fc),
    ]
    return '\n'.join(lines)


# ---------------------------------------------------------------------------
# 01:30（当日/morning）通知の差分表示
# 16:00通知時点の予報スナップショットと比較し、大きく変わった項目だけ強調する。
# 変化が小さければ「16時予報から大きな変化なし」の1行のみ追加し、
# 同じ内容の再送にしない。
# ---------------------------------------------------------------------------

_EVENING_SNAP_TTL = 24 * 3600  # 翌01:30通知の比較用のみに使うため24hで十分

# 「大きく変わった」と判定する閾値。値そのものに強い根拠はなく、通知が
# 過敏に反応しない範囲で目視の変化に近いものを選んだ初期値（要調整）。
_DIFF_HUMIDITY_THRESHOLD = 10.0   # 最低湿度の変化ポイント
_DIFF_WIND_THRESHOLD = 2.0        # 平均風速の変化 m/s
_DIFF_PRECIP_THRESHOLD = 1.0      # 降水量の変化 mm（0mm⇔非0mmの反転は閾値に関わらず常に強調）


def _save_evening_snapshot(spot_id: str, target_date_str: str, fc: dict) -> None:
    """16:00通知時点の予報を保存する（01:30通知での比較用）。Upstash未設定時は何もしない。"""
    if not _upstash_available():
        return
    key = f'line_evening_snap:{spot_id}:{target_date_str}'
    snapshot = {
        'suitability':          fc.get('suitability'),
        'precipitation':        fc.get('precipitation'),
        'min_humidity':         fc.get('min_humidity'),
        'avg_wind':             fc.get('avg_wind'),
        'wind_direction_period': fc.get('wind_direction_period'),
    }
    _upstash_set(key, snapshot, ttl=_EVENING_SNAP_TTL)


def _load_evening_snapshot(spot_id: str, target_date_str: str) -> 'dict | None':
    """保存済みの16:00予報スナップショットを取得する。無ければNone。"""
    if not _upstash_available():
        return None
    key = f'line_evening_snap:{spot_id}:{target_date_str}'
    return _upstash_get(key)


def _load_web_history_days_for_shadow(spot_id: str, target_date_str: str) -> list:
    """Load existing web-forecast history for shadow comparison.

    This never fetches weather data.  It reads only the Redis history key and
    accepts records explicitly marked as logic_source=web_forecast.  It avoids
    _upstash_get() so the Redis key, which includes a spot identifier, is not
    emitted in logs.
    """
    if not shadow_compare_enabled() or not _upstash_available():
        return []
    target_yyyymmdd = target_date_str.replace('-', '')
    key = f'forecast:hist:{spot_id}:{target_yyyymmdd}'
    try:
        resp = _requests.get(
            f'{_upstash_url()}/get/{key}',
            headers={'Authorization': f'Bearer {_upstash_token()}'},
            timeout=5,
        )
        if resp.status_code != 200:
            logger.info('[line_web_shadow] event=history_read status=non_200')
            return []
        raw = resp.json().get('result')
        if raw is None:
            return []
        records = raw if isinstance(raw, list) else json.loads(raw)
        if not isinstance(records, list):
            return []
        web_days = []
        for record in records:
            web_day = web_day_from_forecast_history(record)
            if web_day is not None:
                web_days.append(web_day)
        return web_days
    except Exception as exc:
        logger.info('[line_web_shadow] event=history_read status=error type=%s', type(exc).__name__)
        return []


def _diff_from_snapshot(fc: dict, snap: dict) -> list:
    """16時予報(snap)と現在(01:30時点, fc)を比較し、大きく変わった項目の説明行を返す。"""
    changes = []

    old_suit, new_suit = snap.get('suitability'), fc.get('suitability')
    if old_suit != new_suit:
        old_label = _SUITABILITY_LABEL.get(old_suit, old_suit or '不明')
        new_label = _SUITABILITY_LABEL.get(new_suit, new_suit or '不明')
        changes.append(f'乾燥判定: {old_label} → {new_label}')

    old_p, new_p = snap.get('precipitation'), fc.get('precipitation')
    if old_p is not None and new_p is not None:
        if (old_p == 0) != (new_p == 0) or abs(new_p - old_p) >= _DIFF_PRECIP_THRESHOLD:
            changes.append(f'降水: {old_p}mm → {new_p}mm')

    old_h, new_h = snap.get('min_humidity'), fc.get('min_humidity')
    if old_h is not None and new_h is not None and abs(new_h - old_h) >= _DIFF_HUMIDITY_THRESHOLD:
        changes.append(f'湿度: {old_h}% → {new_h}%')

    old_w, new_w = snap.get('avg_wind'), fc.get('avg_wind')
    if old_w is not None and new_w is not None and abs(new_w - old_w) >= _DIFF_WIND_THRESHOLD:
        changes.append(f'風速: 平均{old_w}m/s → 平均{new_w}m/s')

    old_wd, new_wd = snap.get('wind_direction_period'), fc.get('wind_direction_period')
    if old_wd and new_wd and old_wd != new_wd:
        # 風向は "E→NE" のようにそれ自体が矢印を含むレンジ表記のため、
        # 他項目と同じ "old → new" 形式にすると "E→NE → E→ENE" のように
        # 矢印が連続して読みにくくなる。風向だけは専用の日本語文にする。
        changes.append(f'風向: 16時は{old_wd}、最新は{new_wd}')

    return changes


def format_single_day_with_diff(spot_name: str, fc: dict, snapshot: 'dict | None' = None) -> str:
    """
    01:30（当日/morning）通知専用。format_single_day() の内容に、16:00予報との
    比較結果を追加する。format_single_day() 自体は変更しない（今日/明日コマンド
    や16:00通知など他の呼び出し元への影響を避けるため）。

    snapshot が無い場合（新規登録直後で16時スナップショットが存在しない等）は
    format_single_day() と同じ内容をそのまま返す。
    """
    base = format_single_day(spot_name, fc)
    if not snapshot:
        return base
    changes = _diff_from_snapshot(fc, snapshot)
    if changes:
        note = '⚠️ 16時予報から変化:\n' + '\n'.join(f'・{c}' for c in changes)
    else:
        note = '16時予報から大きな変化なし'
    disclaimer = _line_disclaimer_for_forecast(fc)
    return base.replace(disclaimer, f'{note}\n\n{disclaimer}')


def format_weekly_summary(spot_name: str, forecasts: list) -> str:
    """Format 7-day summary for LINE."""
    lines = [f'【{spot_name} 今週の予報】']
    for fc in forecasts:
        label = _SUITABILITY_SHORT.get(fc['suitability'], fc['suitability'])
        date_lbl = _date_label(fc['date'], fc['day_number'])
        rain = f' 雨{fc["precipitation"]}mm' if fc['precipitation'] > 0 else ''
        lines.append(f'{date_lbl} {label} {fc["score"]}点{rain}')
    good_days = [fc for fc in forecasts if fc['suitability'] in ('excellent', 'good')]
    lines.append(f'\n✅ 干せそうな日: {len(good_days)}/{len(forecasts)}日')
    lines.append(_line_disclaimer_for_forecast(forecasts[0]) if forecasts else _LINE_DISCLAIMER)
    return '\n'.join(lines)


def format_area_summary(area: str, day_number: int, spots_forecasts: list) -> str:
    """Format area-level summary for LINE."""
    day_name = _DAY_NAMES.get(day_number, f'{day_number}日後')
    lines = [f"【{area} {day_name}の予報】"]
    good = [sf for sf in spots_forecasts if sf['fc']['suitability'] in ('excellent', 'good')]
    lines.append(f"干せそう: {len(good)}/{len(spots_forecasts)}地点")
    if good:
        best = max(good, key=lambda sf: sf['fc']['score'])
        lines.append(f"最良: {best['spot']['name']} スコア{best['fc']['score']}")
    elif spots_forecasts:
        worst = max(spots_forecasts, key=lambda sf: sf['fc']['score'])
        lines.append(f"最良でも: {worst['spot']['name']} スコア{worst['fc']['score']}")
    lines.append(_line_disclaimer_for_forecast(spots_forecasts[0]['fc']) if spots_forecasts else _LINE_DISCLAIMER)
    return '\n'.join(lines)

# ---------------------------------------------------------------------------
# LINE Messaging API calls
# ---------------------------------------------------------------------------

def _line_headers() -> dict:
    return {
        'Content-Type': 'application/json',
        'Authorization': f'Bearer {_cfg()["token"]}',
    }


def reply_text(reply_token: str, text: str) -> bool:
    """Send reply message to LINE. Returns True on success."""
    if not _cfg()['token']:
        logger.warning('LINE_CHANNEL_ACCESS_TOKEN not set; reply skipped')
        return False
    payload = {
        'replyToken': reply_token,
        'messages': [{'type': 'text', 'text': text[:5000]}],
    }
    try:
        resp = _requests.post(
            f'{LINE_MESSAGING_API}/reply',
            headers=_line_headers(),
            json=payload,
            timeout=10,
        )
        if resp.status_code != 200:
            logger.error('LINE reply failed %s: %s', resp.status_code, resp.text)
            return False
        return True
    except Exception as e:
        logger.error('LINE reply exception: %s', e)
        return False


def push_text(to: str, text: str) -> bool:
    """Push message to a user/group/room. Returns True on success."""
    if not _cfg()['token']:
        logger.warning('LINE_CHANNEL_ACCESS_TOKEN not set; push skipped')
        return False
    payload = {
        'to': to,
        'messages': [{'type': 'text', 'text': text[:5000]}],
    }
    masked = _mask_id(to)
    try:
        resp = _requests.post(
            f'{LINE_MESSAGING_API}/push',
            headers=_line_headers(),
            json=payload,
            timeout=10,
        )
        if resp.status_code != 200:
            logger.error('LINE push failed to %s: %s', masked, resp.status_code)
            return False
        return True
    except Exception as e:
        logger.error('LINE push exception to %s: %s', masked, e)
        return False


def reply_with_quick_reply(reply_token: str, text: str, items: list) -> bool:
    """Send reply with Quick Reply buttons.

    items: list of dicts, each either:
      {'label': str, 'text': str}  — message action (sends text on tap)
      {'label': str, 'uri': str}   — URI action (opens URL on tap)
    """
    if not _cfg()['token']:
        logger.warning('LINE_CHANNEL_ACCESS_TOKEN not set; quick reply skipped')
        return False

    def _to_qr_item(item: dict) -> dict:
        label = item['label'][:20]
        if 'uri' in item:
            return {'type': 'action', 'action': {'type': 'uri', 'label': label, 'uri': item['uri']}}
        return {'type': 'action', 'action': {'type': 'message', 'label': label, 'text': item['text']}}

    quick_reply_items = [_to_qr_item(i) for i in items[:13]]  # LINE max 13 Quick Reply items
    payload = {
        'replyToken': reply_token,
        'messages': [{
            'type': 'text',
            'text': text[:5000],
            'quickReply': {'items': quick_reply_items},
        }],
    }
    try:
        resp = _requests.post(
            f'{LINE_MESSAGING_API}/reply',
            headers=_line_headers(),
            json=payload,
            timeout=10,
        )
        if resp.status_code != 200:
            logger.error('LINE quick reply failed %s: %s', resp.status_code, resp.text)
            return False
        return True
    except Exception as e:
        logger.error('LINE quick reply exception: %s', e)
        return False

# ---------------------------------------------------------------------------
# Command parser (public for unit testing)
# ---------------------------------------------------------------------------

_SPOT_ID_RE = re.compile(r'^[HAR]_\d{4}_\d{4}$')
_DAY_KEYWORDS = {
    '今日': 0, '本日': 0,
    '明日': 1, 'あした': 1,
    '明後日': 2, 'あさって': 2,
    '今週': None, 'weekly': None,
}


def parse_command(text: str) -> dict:
    """
    Parse a LINE text message into a command dict.
    Returns one of:
        {'cmd': 'help'}
        {'cmd': 'today'}
        {'cmd': 'tomorrow'}
        {'cmd': 'weekly'}
        {'cmd': 'spot', 'spot_id': '...'}
        {'cmd': 'area', 'area': '...', 'day': int|None}
        {'cmd': 'subscribe', 'target': '...'}
        {'cmd': 'unsubscribe'}
        {'cmd': 'unknown'}
    """
    text = text.strip()

    # Forecast diagnostic (temporary debug command)
    if text in ('予報診断', '診断'):
        return {'cmd': 'forecast_diag'}

    # Help
    if text in ('ヘルプ', 'help', 'HELP', '?', '？', 'コマンド'):
        return {'cmd': 'help'}

    # Unsubscribe
    if text in ('通知解除', '通知OFF', '通知off', '解除'):
        return {'cmd': 'unsubscribe'}

    # Subscribe: "通知登録 <target> [nickname]"
    if text.startswith('通知登録') or text.startswith('通知 登録'):
        parts = text.split(None, 2)
        target = parts[1].strip() if len(parts) > 1 else ''
        nickname = parts[2].strip() if len(parts) > 2 else ''
        return {'cmd': 'subscribe', 'target': target, 'nickname': nickname}

    # Record flow trigger
    if text in ('記録', '乾燥記録', '記録する', '干し記録'):
        return {'cmd': 'record_start'}

    # Spot nickname registration: "干場登録 ニックネーム H_XXXX_XXXX"
    # "干場登録" alone (no args, e.g. from rich menu button) → show guidance
    if text in ('干場登録', '干場 登録', '干場　登録'):
        return {'cmd': 'register_guidance'}
    if text.startswith('干場登録') or text.startswith('干場 登録'):
        parts = text.split(None, 2)
        nickname = parts[1].strip() if len(parts) > 1 else ''
        spot_id = parts[2].strip() if len(parts) > 2 else ''
        return {'cmd': 'register_spot', 'nickname': nickname, 'spot_id': spot_id}

    # List registered spots
    if text in ('干場一覧', '登録干場', '干場リスト'):
        return {'cmd': 'list_spots'}

    # Remove a single spot from notification list: "登録解除" or "登録解除 呼び名"
    # NOTE: 「干場削除」はWebアプリで干場そのものを消す操作のため、ここでは使わない
    if text in ('登録解除', '登録 解除'):
        return {'cmd': 'remove_spot', 'label': ''}
    if text.startswith('登録解除 ') or text.startswith('登録解除　'):
        return {'cmd': 'remove_spot', 'label': text[4:].strip()}

    # 沖止め解除 — must come before '沖止め' prefix check and area fallback
    if text in ('沖止め解除', '沖止めを解除'):
        return {'cmd': 'cancel_nogo'}

    # 沖止め設定: "沖止め" (→翌日) or "沖止め 6/25"
    if text == '沖止め':
        return {'cmd': 'set_nogo', 'date': None}
    if text.startswith('沖止め ') or text.startswith('沖止め　'):
        return {'cmd': 'set_nogo', 'date': text[3:].strip()}

    # 漁期設定
    if text.startswith('漁期開始'):
        return {'cmd': 'set_season_start', 'date': text[4:].strip()}
    if text.startswith('漁期終了'):
        return {'cmd': 'set_season_end', 'date': text[4:].strip()}

    # 設定確認
    if text in ('設定確認', '設定', '漁期確認'):
        return {'cmd': 'show_settings'}

    # Pure day keywords
    if text in _DAY_KEYWORDS:
        day = _DAY_KEYWORDS[text]
        if day is None:
            return {'cmd': 'weekly'}
        return {'cmd': 'today' if day == 0 else 'tomorrow' if day == 1 else 'day', 'day': day}

    # Spot ID (H_XXXX_XXXX / A_XXXX_XXXX / R_XXXX_XXXX)
    if _SPOT_ID_RE.match(text):
        return {'cmd': 'spot', 'spot_id': text}

    # "明日 村谷さんの干場" / "今日 Calmの干場" → registered spot by nickname + day
    # Must come before the area+day check so day-first patterns are caught first.
    parts = text.split()
    if len(parts) == 2 and parts[0] in _DAY_KEYWORDS and _DAY_KEYWORDS[parts[0]] is not None:
        return {'cmd': 'day_spot', 'day': _DAY_KEYWORDS[parts[0]], 'label': parts[1]}

    # Area + optional day: "沓形 明日", "仙法志", "沓形 今日"
    # NOTE: "今週"/"weekly" map to day=None in _DAY_KEYWORDS (meaning "weekly",
    # not "unspecified"). That must route to a real weekly area summary —
    # collapsing it to day 0 here silently turned "鬼脇 今週" into "鬼脇 今日".
    if len(parts) == 2 and parts[1] in _DAY_KEYWORDS:
        day = _DAY_KEYWORDS[parts[1]]
        if day is None:
            return {'cmd': 'area_weekly', 'area': parts[0]}
        return {'cmd': 'area', 'area': parts[0], 'day': day}
    if len(parts) == 1:
        # Could be area name (non-keyword, non-spot-id)
        return {'cmd': 'area', 'area': text, 'day': None}

    return {'cmd': 'unknown'}

# ---------------------------------------------------------------------------
# Command handlers
# ---------------------------------------------------------------------------


def handle_day_spot(source_type: str, source_id: str, day: int, label: str) -> str:
    """Handle '明日 村谷さんの干場' / '今日 Calmの干場' style commands.

    Looks up the registered spot by nickname, then returns a single-day
    forecast for that spot. Falls back to area query if no nickname match.
    """
    sub = get_subscription(source_type, source_id)
    nicknames = sub.get('spot_nicknames', {}) if sub else {}  # {nickname: spot_id}
    spot_id = nicknames.get(label)
    if spot_id:
        spot = find_spot_by_id(spot_id)
        if spot:
            fcs = get_forecast_for_spot(spot['lat'], spot['lon'])
            if fcs and len(fcs) > day:
                return format_single_day(label, fcs[day])
            day_word = _DAY_NAMES.get(day, f'{day}日後')
            return f'【{label}】\n{day_word}の予報を取得できませんでした。\n少し待ってから再度お試しください。'
    # No nickname match — try as area name
    return handle_area_query(label, day)


_WELCOME_TEXT = """\
利尻島昆布干場予報へようこそ🌿

干場ごとの乾燥適性を毎日お届けします。

━━ 通知タイミング ━━
🌇 毎日16:00 → 翌日の予報
🌙 毎日01:30 → 当日の最新予報

━━ 使い方 ━━
① 下のリンクから地図を開く
② 干場のマーカーをタップ
③「LINE通知登録」→ 呼び名を入力
④ LINEに送信 → 登録完了！

🗺️ https://rishiri-kelp-forecast-system.onrender.com

━━ 漁期・沖止めの設定 ━━
「漁期開始 6/15」→ 通知の開始日を設定
「漁期終了 9/5」 → 通知の終了日を設定
「沖止め 6/25」  → その日の通知をスキップ
※ 設定しない場合、6/1〜9/30の間は毎日通知が届きます

━━ コマンド一覧 ━━
「今日」「明日」「今週」→ 乾燥予報
「沓形」「鴛泊」など → 地区の予報
「干場一覧」→ 登録中の干場
「登録解除 呼び名」→ 個別解除
「通知解除」→ 全解除
「記録」→ 乾燥記録の入力
「設定確認」→ 現在の設定
「ヘルプ」→ コマンド一覧を再表示"""

_HELP_TEXT = """\
【コマンド早見表】
「今日」「明日」「今週」→ 干場の乾燥予報
「沓形」「鴛泊」など部落名 → その地区の予報
Webアプリ「LINEで通知登録」→ 毎日通知をON
「干場一覧」→ 登録中の干場を確認
「登録解除 呼び名」→ 干場を個別に解除
「通知解除」→ 全通知をOFF
「記録」→ 乾燥記録を入力
「沖止め」「沖止め 6/25」→ 沖止め日を登録（祭りなど事前禁漁日）
「漁期開始 6/15」「漁期終了 9/5」→ 通知期間の設定（デフォルト 6/1〜9/30）
「設定確認」→ 現在の設定一覧
「ヘルプ」→ このメッセージ"""


def handle_help() -> str:
    return _HELP_TEXT


def _get_sub_spots(source_type: str, source_id: str) -> list:
    """Return list of spot dicts registered for this source."""
    sub = get_subscription(source_type, source_id)
    if not sub or not sub.get('spots'):
        return []
    spots = []
    for sid in sub['spots']:
        s = find_spot_by_id(sid)
        if s:
            spots.append(s)
    return spots


def _no_registration_hint() -> str:
    return (
        '干場が登録されていません。\n\n'
        '【登録方法】\n'
        '① Webアプリで地図から干場を選択\n'
        '② 「LINEで通知登録」ボタンをタップ\n'
        'https://rishiri-kelp-forecast-system.onrender.com/'
    )


def _auto_display_name(spot: dict) -> str:
    """Generate human-readable display name from buraku→district→town, then spot_id."""
    for field in ('buraku', 'district', 'town'):
        val = (spot.get(field) or '').strip()
        if val and val != '―':
            return f'{val}の干場'
    return spot['name']


def _get_spot_label(source_type: str, source_id: str, spot_id: str) -> str:
    """Return user's nickname for a spot, or auto display name, or spot_id as last resort."""
    try:
        nicknames = get_spot_nicknames(source_type, source_id)  # {nickname: spot_id}
    except SubscriptionsUnavailable:
        nicknames = {}  # 表示名だけの問題なので、通知の一斉配信を止めない
    for nick, sid in nicknames.items():
        if sid == spot_id:
            return nick
    spot = find_spot_by_id(spot_id)
    return _auto_display_name(spot) if spot else spot_id


def _collect_user_spots(source_type: str, source_id: str) -> list:
    """Return [{label, spot_id}] combining nicknames (preferred) and subscribed spots."""
    sub = get_subscription(source_type, source_id)
    if not sub:
        return []
    nicknames = sub.get('spot_nicknames', {})  # {nickname: spot_id}
    registered = sub.get('spots', [])
    result = []
    seen = set()
    for nick, sid in list(nicknames.items())[:10]:
        if sid not in seen:
            result.append({'label': nick, 'spot_id': sid})
            seen.add(sid)
    for sid in registered:
        if sid not in seen and len(result) < 10:
            spot = find_spot_by_id(sid)
            display = _auto_display_name(spot) if spot else sid
            result.append({'label': display, 'spot_id': sid})
            seen.add(sid)
    return result


def _execute_intent(source_type: str, source_id: str,
                    spot_id: str, label: str, intent: str) -> str:
    """Execute a forecast or record action for a specific spot."""
    if intent == 'record':
        pa = {
            'type': 'record', 'step': 'ask_date',
            'nickname': label, 'spot_id': spot_id,
            'date': None, 'result': None, 'stop_cause': None,
        }
        try:
            set_pending_action(source_type, source_id, pa)
        except SubscriptionsUnavailable:
            raise
        except Exception:
            logger.exception('_execute_intent: set_pending_action failed for record')
        return (
            f'✓ 干場: {label}（{spot_id}）\n\n'
            '📅 何日の記録ですか？\n'
            '例: 今日、昨日、5/18\n（未来の日付は登録できません）\n'
            '「キャンセル」で中止'
        )
    spot = find_spot_by_id(spot_id)
    if not spot:
        return f'{label}: 見つかりませんでした。'
    forecasts = get_forecast_for_spot(spot['lat'], spot['lon'])
    if intent == 'today':
        return format_single_day(label, forecasts[0]) if forecasts else f'{label}: 予報取得失敗'
    if intent == 'tomorrow':
        return format_single_day(label, forecasts[1]) if len(forecasts) > 1 else f'{label}: 予報取得失敗'
    if intent == 'weekly':
        return format_weekly_summary(label, forecasts) if forecasts else f'{label}: 予報取得失敗'
    return handle_unknown()


def handle_select_spot(source_type: str, source_id: str, intent: str):
    """Route based on registered spot count.

    Returns str for 0/1 spots, dict {text, quick_reply} for 2+ spots.
    """
    choices = _collect_user_spots(source_type, source_id)
    if not choices:
        return _no_registration_hint()
    if len(choices) == 1:
        return _execute_intent(source_type, source_id,
                               choices[0]['spot_id'], choices[0]['label'], intent)

    intent_label = {
        'today': '今日の予報',
        'tomorrow': '明日の予報',
        'weekly': '今週の予報',
        'record': '乾燥記録',
    }.get(intent, intent)

    lines = [f'📍 {intent_label}の干場を選んでください：']
    for i, c in enumerate(choices, 1):
        lines.append(f'{i}. {c["label"]}')
    lines.append('\n番号またはボタンで選択 / 「キャンセル」で中止')

    quick_items = [{'label': c['label'][:20], 'text': c['label']} for c in choices]
    quick_items.append({'label': '新たな干場を登録', 'text': '新たな干場を登録'})

    try:
        set_pending_action(source_type, source_id, {
            'type': 'select_spot',
            'intent': intent,
            'choices': choices,
        })
    except SubscriptionsUnavailable:
        raise
    except Exception:
        logger.exception('handle_select_spot: set_pending_action failed')

    return {'text': '\n'.join(lines), 'quick_reply': quick_items}


def handle_select_spot_flow(source_type: str, source_id: str, text: str):
    """Handle user reply during spot selection (select_spot pending action)."""
    pa = get_pending_action(source_type, source_id)
    if not pa or pa.get('type') != 'select_spot':
        return handle_unknown()

    if text in ('キャンセル', 'cancel', 'Cancel', 'やめる', '中止'):
        clear_pending_action(source_type, source_id)
        return '操作をキャンセルしました。'

    if text == '新たな干場を登録':
        clear_pending_action(source_type, source_id)
        return (
            '干場を登録するには:\n\n'
            '① Webアプリで地図から干場を選択\n'
            '② 「LINEで通知登録」ボタンをタップ\n'
            '呼び名も自動で登録されます。\n\n'
            'https://rishiri-kelp-forecast-system.onrender.com/'
        )

    choices = pa.get('choices', [])
    intent = pa.get('intent', 'today')

    if text.isdigit():
        idx = int(text) - 1
        if 0 <= idx < len(choices):
            c = choices[idx]
            if intent != 'record':  # 記録は次の質問の状態で上書きする（失敗時も選び直せる）
                clear_pending_action(source_type, source_id)
            return _execute_intent(source_type, source_id, c['spot_id'], c['label'], intent)
        return f'1〜{len(choices)}の番号で入力してください。\n「キャンセル」で中止'

    for c in choices:
        if text in (c['label'], c['spot_id']):
            if intent != 'record':  # 記録は次の質問の状態で上書きする（失敗時も選び直せる）
                clear_pending_action(source_type, source_id)
            return _execute_intent(source_type, source_id, c['spot_id'], c['label'], intent)

    return (
        f'「{text}」が見つかりませんでした。\n'
        f'番号（1〜{len(choices)}）またはボタンで選択してください。\n'
        '「キャンセル」で中止'
    )


_ADD_SPOT_HINT = '📍 他の干場も追加したい場合はリッチメニュー「干場登録」からどうぞ。'


def handle_today(source_type: str, source_id: str) -> str:
    spots = _get_sub_spots(source_type, source_id)
    if not spots:
        return _no_registration_hint()
    msgs = []
    for spot in spots[:3]:  # limit to 3 spots per message
        display = _get_spot_label(source_type, source_id, spot['name'])
        forecasts = get_forecast_for_spot(spot['lat'], spot['lon'])
        if forecasts:
            msgs.append(format_single_day(display, forecasts[0]))
        else:
            msgs.append(f'{display}: 予報取得失敗')
    msgs.append(_ADD_SPOT_HINT)
    return '\n\n'.join(msgs)


def handle_tomorrow(source_type: str, source_id: str) -> str:
    spots = _get_sub_spots(source_type, source_id)
    if not spots:
        return _no_registration_hint()
    msgs = []
    for spot in spots[:3]:
        display = _get_spot_label(source_type, source_id, spot['name'])
        forecasts = get_forecast_for_spot(spot['lat'], spot['lon'])
        if len(forecasts) > 1:
            msgs.append(format_single_day(display, forecasts[1]))
        else:
            msgs.append(f'{display}: 予報取得失敗')
    msgs.append(_ADD_SPOT_HINT)
    return '\n\n'.join(msgs)


def handle_weekly(source_type: str, source_id: str) -> str:
    spots = _get_sub_spots(source_type, source_id)
    if not spots:
        return _no_registration_hint()
    msgs = []
    for spot in spots[:2]:  # weekly is longer, limit to 2
        display = _get_spot_label(source_type, source_id, spot['name'])
        forecasts = get_forecast_for_spot(spot['lat'], spot['lon'])
        if forecasts:
            msgs.append(format_weekly_summary(display, forecasts))
        else:
            msgs.append(f'{display}: 予報取得失敗')
    msgs.append(_ADD_SPOT_HINT)
    return '\n\n'.join(msgs)


def handle_spot_query(spot_id: str) -> str:
    spot = find_spot_by_id(spot_id)
    if not spot:
        return f'干場 {spot_id} が見つかりません。IDを確認してください。'
    forecasts = get_forecast_for_spot(spot['lat'], spot['lon'])
    display = _auto_display_name(spot)
    if not forecasts:
        return f'{display}: 予報データを取得できませんでした。'
    return format_weekly_summary(display, forecasts)


def handle_area_query(area: str, day: int | None) -> str:
    spots = find_spots_by_area(area)
    if not spots:
        return (
            f'「{area}」に一致する地区・部落が見つかりません。\n'
            '町名・地区名・部落名で入力してください。\n例: 沓形、仙法志、鴛泊'
        )
    # Fetch forecast for up to 10 spots (avoid too many API calls)
    sample = spots[:10]
    target_day = day if day is not None else 0
    spots_forecasts = []
    for spot in sample:
        fcs = get_forecast_for_spot(spot['lat'], spot['lon'])
        if len(fcs) > target_day:
            spots_forecasts.append({'spot': spot, 'fc': fcs[target_day]})

    if not spots_forecasts:
        return f'{area}: 予報データを取得できませんでした。'

    if day is None:
        # Area summary (no specific day given): show today's overview
        all_good = sum(
            1 for sf in spots_forecasts
            if sf['fc']['suitability'] in ('excellent', 'good')
        )
        lines = [
            f"【{area} 今日の概況】",
            f"干せそう: {all_good}/{len(spots_forecasts)}地点",
        ]
        best_sf = max(spots_forecasts, key=lambda sf: sf['fc']['score'])
        lines.append(f"最良: {best_sf['spot']['name']} スコア{best_sf['fc']['score']}")
        lines.append('\n「今週」で週間予報も確認できます')
        lines.append(_line_disclaimer_for_forecast(best_sf['fc']))
        return '\n'.join(lines)

    return format_area_summary(area, target_day, spots_forecasts)


def format_area_weekly_summary(area: str, days_data: list) -> str:
    """Format a 7-day area-level overview for LINE.

    days_data: list of dicts, one per forecast day, each with keys
        date, day_number, good_count, total
    """
    lines = [f'【{area} 今週の予報】']
    for d in days_data:
        date_lbl = _date_label(d['date'], d['day_number'])
        lines.append(f"{date_lbl} 干せそう: {d['good_count']}/{d['total']}地点")
    if days_data and days_data[0].get('forecast_source') == 'web_enhanced':
        lines.append(_LINE_ENHANCED_DISCLAIMER)
    else:
        lines.append(_LINE_DISCLAIMER)
    return '\n'.join(lines)


def handle_area_weekly(area: str) -> str:
    """Handle '鬼脇 今週' style commands: 7-day area-level overview."""
    spots = find_spots_by_area(area)
    if not spots:
        return (
            f'「{area}」に一致する地区・部落が見つかりません。\n'
            '町名・地区名・部落名で入力してください。\n例: 沓形、仙法志、鴛泊'
        )
    # Fetch forecast for up to 10 spots (avoid too many API calls)
    sample = spots[:10]
    all_forecasts = [fcs for fcs in (get_forecast_for_spot(s['lat'], s['lon']) for s in sample) if fcs]

    if not all_forecasts:
        return f'{area}: 予報データを取得できませんでした。'

    num_days = min(len(fcs) for fcs in all_forecasts)
    days_data = []
    for i in range(num_days):
        day_fcs = [fcs[i] for fcs in all_forecasts]
        good_count = sum(1 for fc in day_fcs if fc['suitability'] in ('excellent', 'good'))
        days_data.append({
            'date': day_fcs[0]['date'],
            'day_number': i,
            'good_count': good_count,
            'total': len(day_fcs),
            'forecast_source': day_fcs[0].get('forecast_source'),
        })
    return format_area_weekly_summary(area, days_data)


def handle_subscribe(source_type: str, source_id: str, target: str,
                     nickname: str = '') -> str:
    if not target:
        return (
            '部落名で登録: 「通知登録 沓形」\n'
            'またはWebアプリから「LINEで通知登録」\n'
            'https://rishiri-kelp-forecast-system.onrender.com/'
        )

    # Spot ID registration
    if _SPOT_ID_RE.match(target):
        spot = find_spot_by_id(target)
        if not spot:
            return f'{target} は見つかりません。干場IDを確認してください。'
        sub = get_subscription(source_type, source_id)
        existing = sub['spots'] if sub else []
        if target in existing:
            display = _get_spot_label(source_type, source_id, target)
            return f'「{display}」はすでに登録済みです。'
        updates = {'spots': existing + [target], 'notify_enabled': True}
        # Always save/overwrite nickname when provided (Web app is source of truth)
        if nickname:
            existing_nicks = (sub.get('spot_nicknames') or {}) if sub else {}
            # Remove any old entry mapping a different key to this spot_id first
            cleaned = {k: v for k, v in existing_nicks.items() if v != target}
            updates['spot_nicknames'] = {**cleaned, nickname: target}
        upsert_subscription(source_type, source_id, updates)  # 1回で保存し、片方だけ残さない
        display = nickname or _auto_display_name(spot)
        undo = f'\n\n解除するときは「登録解除 {display}」と送ってください。' if display else ''
        return {
            'text': (
                f'✓ 「{display}」を通知リストに追加しました！\n'
                f'毎日16:00と01:30に乾燥予報をお届けします。{undo}'
            ),
            'quick_reply': _REGISTER_QR,
        }

    # Area registration
    spots = find_spots_by_area(target)
    if not spots:
        return (
            f'「{target}」に一致する部落が見つかりません。\n'
            '正確な部落名で試してください（例: 通知登録 沓形）。\n'
            'またはWebアプリから「LINEで通知登録」。\n'
            'https://rishiri-kelp-forecast-system.onrender.com/'
        )
    spot_ids = [s['name'] for s in spots]
    sub = get_subscription(source_type, source_id)
    existing = sub['spots'] if sub else []
    new_ids = [sid for sid in spot_ids if sid not in existing]
    upsert_subscription(source_type, source_id, {
        'spots': existing + new_ids,
        'areas': ([target] + (sub['areas'] if sub else [])),
        'notify_enabled': True,
    })
    return {
        'text': (
            f'✓ {target}の{len(new_ids)}地点を通知リストに追加しました！\n'
            '毎日16:00と01:30に乾燥予報をお届けします。'
        ),
        'quick_reply': _REGISTER_QR,
    }


def handle_unsubscribe(source_type: str, source_id: str) -> str:
    sub = get_subscription(source_type, source_id)
    if not sub or not sub.get('notify_enabled'):
        return '通知はすでにOFFです。'
    upsert_subscription(source_type, source_id, {'notify_enabled': False})
    return (
        '通知をOFFにしました。\n'
        '再登録はWebアプリの「LINEで通知登録」ボタンからどうぞ。\n'
        'https://rishiri-kelp-forecast-system.onrender.com/'
    )


def _register_nogo_date(source_type: str, source_id: str, target: str) -> str:
    """Register *target* (YYYY-MM-DD) as a no-go date and return a confirmation message."""
    sub = get_subscription(source_type, source_id)
    today_str = datetime.now(JST).strftime('%Y-%m-%d')
    nogo = [d for d in (sub.get('nogo_dates', []) if sub else []) if d >= today_str]
    if target not in nogo:
        nogo.append(target)
    # 日付の確認待ちも同時に終える（別々に保存すると、失敗後の再送が効かない）
    upsert_subscription(source_type, source_id, {'nogo_dates': sorted(nogo), 'pending_action': None})
    dt = datetime.strptime(target, '%Y-%m-%d')
    prev = dt - timedelta(days=1)
    return (
        f'✓ {dt.month}/{dt.day}（{_WEEKDAY_JA[dt.weekday()]}）を沖止め日に設定しました。\n\n'
        f'以下の通知をスキップします：\n'
        f'・{prev.month}/{prev.day} 16:00 翌日予報\n'
        f'・{dt.month}/{dt.day} 01:30 当日予報\n\n'
        '「設定確認」で一覧を確認できます。'
    )


def handle_set_nogo(source_type: str, source_id: str, date_arg: 'str | None') -> str:
    if date_arg is None:
        # No date given — ask the user which date to register
        try:
            set_pending_action(source_type, source_id, {'type': 'nogo_date'})
        except SubscriptionsUnavailable:
            raise
        except Exception:
            logger.exception('handle_set_nogo: set_pending_action failed for %s:%s',
                             source_type, source_id)
        return (
            '何日を沖止めにしますか？\n\n'
            '例: 「6/25」「6月25日」「2026/6/25」\n\n'
            '※沖止め日は通知がスキップされます。\n'
            '「キャンセル」で中止。'
        )
    target = _parse_date_arg(date_arg)
    if target is None:
        return '日付の形式が正しくありません。\n例: 「沖止め 6/25」「沖止め 2026/6/25」'
    return _register_nogo_date(source_type, source_id, target)


def handle_nogo_date_flow(source_type: str, source_id: str, text: str) -> str:
    """Process a date reply during the nogo_date pending flow."""
    if text in ('キャンセル', 'cancel', 'Cancel', 'やめる', '中止'):
        clear_pending_action(source_type, source_id)
        return '沖止め登録をキャンセルしました。'
    # Accept both "6/25" and "6月25日" formats
    normalized = text.strip().replace('月', '/').replace('日', '')
    target = _parse_date_arg(normalized)
    if target is None:
        return (
            '日付が認識できませんでした。\n'
            '例: 「6/25」「6月25日」「2026/6/25」\n'
            '「キャンセル」で中止。'
        )
    return _register_nogo_date(source_type, source_id, target)


def handle_cancel_nogo(source_type: str, source_id: str) -> str:
    sub = get_subscription(source_type, source_id)
    today_str = datetime.now(JST).strftime('%Y-%m-%d')
    nogo = sorted(d for d in (sub.get('nogo_dates', []) if sub else []) if d >= today_str)
    if not nogo:
        return '有効な沖止め日はありません。'
    nearest = nogo[0]
    nogo.remove(nearest)
    upsert_subscription(source_type, source_id, {'nogo_dates': nogo})
    dt = datetime.strptime(nearest, '%Y-%m-%d')
    return f'✓ {dt.month}/{dt.day}（{_WEEKDAY_JA[dt.weekday()]}）の沖止めを解除しました。'


def _validate_season_date(date_arg: str, label: str) -> 'tuple[datetime | None, str]':
    """
    Parse and validate a season date argument.

    Returns (dt, '') on success, or (None, error_message) on failure.
    Accepts "6/15", "6月15日", "2026/6/15".
    Rejects: unparseable input, months outside 6–9, dates in the past.
    """
    normalized = date_arg.strip().replace('月', '/').replace('日', '')
    date_str = _parse_date_arg(normalized)
    if date_str is None:
        return None, f'日付の形式が正しくありません。\n例: 「{label} 6/15」'
    dt = datetime.strptime(date_str, '%Y-%m-%d')
    if dt.month < 6 or dt.month > 9:
        return None, '漁期は6〜9月の範囲で設定してください。'
    today = datetime.now(JST).date()
    if dt.date() < today:
        return None, f'すでに過去の日付（{dt.month}/{dt.day}）は設定できません。\n今日以降の日付を入力してください。'
    return dt, ''


def handle_set_season_start(source_type: str, source_id: str, date_arg: str) -> str:
    if not date_arg:
        return '開始日を入力してください。\n例: 「漁期開始 6/15」「漁期開始 6月15日」'
    dt, err = _validate_season_date(date_arg, '漁期開始')
    if err:
        return err
    upsert_subscription(source_type, source_id, {'season_start': f'{dt.month:02d}-{dt.day:02d}'})
    prev = dt - timedelta(days=1)
    return (
        f'✓ 漁期開始日を {dt.month}/{dt.day} に設定しました。\n\n'
        f'前日（{prev.month}/{prev.day}）16:00 の翌日予報から\n'
        f'通知が始まります。\n'
        f'（{prev.month}/{prev.day} 以前の通知はスキップ）\n\n'
        '「設定確認」で確認できます。'
    )


def handle_set_season_end(source_type: str, source_id: str, date_arg: str) -> str:
    if not date_arg:
        return '終了日を入力してください。\n例: 「漁期終了 9/5」「漁期終了 9月5日」'
    dt, err = _validate_season_date(date_arg, '漁期終了')
    if err:
        return err
    upsert_subscription(source_type, source_id, {'season_end': f'{dt.month:02d}-{dt.day:02d}'})
    return (
        f'✓ 漁期終了日を {dt.month}/{dt.day} に設定しました。\n\n'
        f'当日（{dt.month}/{dt.day}）01:30 の早朝予報が\n'
        f'最後の通知になります。\n'
        f'（{dt.month}/{dt.day} 翌日以降の通知はスキップ）\n\n'
        '「設定確認」で確認できます。'
    )


def handle_show_settings(source_type: str, source_id: str) -> str:
    sub = get_subscription(source_type, source_id)
    if not sub:
        return (
            '【現在の設定】\n'
            '通知: 未登録\n'
            '登録干場: なし\n'
            '─────────────\n'
            '干場を登録するには:\n'
            '① Webアプリで地図から干場を選択\n'
            '② 「LINEで通知登録」ボタンをタップ\n'
            'https://rishiri-kelp-forecast-system.onrender.com/'
        )
    lines = ['【現在の設定】']
    lines.append('通知: ' + ('✅ ON' if sub.get('notify_enabled') else '❌ OFF'))
    spots = sub.get('spots', [])
    if spots:
        nicknames = sub.get('spot_nicknames', {})
        spot_labels = [nicknames.get(s, s) for s in spots[:5]]
        spot_display = ', '.join(spot_labels)
    else:
        spot_display = 'なし（Webアプリから登録できます）'
    lines.append('登録干場: ' + spot_display)
    s = sub.get('season_start', '').replace('-', '/')
    e = sub.get('season_end', '').replace('-', '/')
    lines.append(f'漁期: {s or "6/1"}〜{e or "9/30"}')
    today_str = datetime.now(JST).strftime('%Y-%m-%d')
    nogo = sorted(d for d in sub.get('nogo_dates', []) if d >= today_str)
    if nogo:
        nogo_labels = [
            f'{datetime.strptime(d, "%Y-%m-%d").month}/{datetime.strptime(d, "%Y-%m-%d").day}'
            for d in nogo[:5]
        ]
        lines.append('沖止め: ' + ', '.join(nogo_labels))
    else:
        lines.append('沖止め: なし')
    lines.append('─────────────')
    lines.append('変更: 「沖止め 6/25」「漁期開始 6/15」等')
    return '\n'.join(lines)


def handle_unknown() -> str:
    return (
        '入力内容が認識できませんでした。\n'
        '「ヘルプ」でコマンド一覧を確認できます。'
    )

# ---------------------------------------------------------------------------
# Notification broadcast
# ---------------------------------------------------------------------------


def _select_forecast_day(fcs: list, day_number: int, target_date_str: str) -> 'dict | None':
    """
    通知対象日(target_date_str)に一致する予報を fcs から選ぶ。

    以前は fcs[day_number] を無条件に信頼していたが、prefetchデータが
    古い場合（例: 前日夕方に取得した予報が翌日未明まで有効期限内として
    再利用される等）、fcs内の各要素は「配列上の位置」と「実際の対象日」が
    ズレることがある。例えば前日15:30時点の取得データをそのまま
    fcs[0]=「今日」として扱うと、実際にはそれが前日の日付のまま
    「今日(前日の日付)」のように誤表示されてしまう。

    date一致で選び直すことで、このズレを検知・自己修復する
    （例: 1日分ズレていても、対象日のデータがfcs内のどこかにあれば
    それを使う）。一致する日が全く無い場合は None を返し、呼び出し側は
    誤った日付で送るより「取得できませんでした」を優先する。

    見つかった場合は day_number を通知の意図した値（morning=0/evening=1）
    に上書きする。_date_label() の「今日/明日」表記は date ではなく
    day_number だけを見るため、fcs内に元々埋め込まれていた（ズレた
    位置に基づく）day_numberをそのまま使うと表記が対象日と食い違うため。
    """
    for day in fcs:
        if day.get('date') == target_date_str:
            fixed = dict(day)
            fixed['day_number'] = day_number
            return fixed
    return None


def _try_notify_run_lock(kind: str, target_date_str: str) -> bool:
    """
    kind + target_date 単位の実行ロック。notify_all() が予報を1件でも取得する
    前に必ず呼ぶこと。

    start.py の _scheduled_line_notify()（Render内スレッド、in-process
    スケジューラ）と、GitHub Actionsの予備通知（/api/line/notify 経由の
    handle_notify()）の両方が notify_all() を呼び得るため、どちらが先に
    走っても「その日のkindはもう実行済み」を検知し、2回目以降は
    Open-Meteoへの問い合わせを一切行わずに即終了する
    （429対策: 重複通知チェックを予報取得より前に置く）。

    Upstash未設定時は常にTrueを返す（ロックはできないが通知自体は続行する。
    最終防御として各購読者単位のdedup_keyチェックが下流に残っている）。
    """
    if not _upstash_available():
        return True
    lock_key = f'line_notify_run:{kind}:{target_date_str}'
    try:
        resp = _requests.post(
            f'{_upstash_url()}/pipeline',
            headers={'Authorization': f'Bearer {_upstash_token()}',
                     'Content-Type': 'application/json'},
            json=[['SET', lock_key, '1', 'NX', 'EX', '86400']],
            timeout=3,
        )
        results = resp.json()
        if isinstance(results, list) and results:
            return results[0].get('result') == 'OK'
        return True
    except Exception as e:
        logger.warning('notify_all: run-lock check failed (%s), continuing without lock', e)
        return True


# 429やOpen-Meteoの一時的な障害で通知全体を諦めないための短い間隔リトライ。
# 「定刻ぴったり」より「数分遅れても確実に届く」を優先する（LINE通知の安定性）。
_FORECAST_FETCH_MAX_ATTEMPTS = 3
_FORECAST_FETCH_RETRY_DELAYS = (2, 5)  # 各リトライ前の待機秒数（合計7秒+リクエスト時間）


def _fetch_forecast_with_retry(lat: float, lon: float, spot_id: str) -> dict:
    """
    get_forecast_for_spot() を短い間隔でリトライする。1回失敗しただけで
    その干場の通知を諦めないための共通ヘルパー（notify_all() 専用）。

    ただしOpen-Meteoの429は別扱い。最初の429で同一実行内の再試行を止め、
    呼び出し側が残り地点取得も中止できるよう status=rate_limited を返す。
    """
    fcs = []
    for attempt in range(_FORECAST_FETCH_MAX_ATTEMPTS):
        try:
            try:
                fcs = get_forecast_for_spot(lat, lon, spot_id=spot_id)
            except TypeError as te:
                if 'spot_id' not in str(te):
                    raise
                fcs = get_forecast_for_spot(lat, lon)
        except (OpenMeteoRateLimitError, OpenMeteoCircuitOpenError) as _rl_err:
            retry_after_at = getattr(_rl_err, 'retry_after_at', None)
            logger.error(
                'notify_all: Open-Meteo rate limit/circuit for %s (attempt %d/%d); no retry in this run',
                spot_id, attempt + 1, _FORECAST_FETCH_MAX_ATTEMPTS,
            )
            return {'status': 'rate_limited', 'data': [], 'retry_after_at': retry_after_at}
        except Exception as _fc_err:
            logger.error(
                'notify_all: get_forecast_for_spot raised for %s (attempt %d/%d): %s',
                spot_id, attempt + 1, _FORECAST_FETCH_MAX_ATTEMPTS, _fc_err,
            )
            fcs = []
        if fcs and len(fcs) >= 2:  # 当日(day0)・翌日(day1)の両方が揃っていること
            return {'status': 'ok', 'data': fcs}
        # PREFETCH_ONLY下でサーキットが開いている間は get_forecast_for_spot() が
        # 例外を投げず静かに [] を返す（circuit-aware fallback、2026-08-02実装）。
        # そのため上の except (OpenMeteoRateLimitError, OpenMeteoCircuitOpenError)
        # では検知できない。ここで明示的にサーキット状態を見て、開いているなら
        # 同じ結果が確実に続くリトライ（2秒+5秒×残り干場数）を無駄にしない。
        # 2026-08-03: 429が1週間以上続く状況で、この無駄なリトライの積み重ねが
        # notify_all() 全体の所要時間を押し上げ、cron-job.org / Renderのタイム
        # アウトで通知そのものが打ち切られる原因になっていた。
        circuit = get_circuit()
        if circuit:
            logger.warning(
                'notify_all: circuit already open for %s (retry_after_at=%s); skipping remaining retries',
                spot_id, circuit.get('retry_after_at'),
            )
            return {'status': 'rate_limited', 'data': [], 'retry_after_at': circuit.get('retry_after_at')}
        if attempt < len(_FORECAST_FETCH_RETRY_DELAYS):
            logger.warning(
                'notify_all: forecast short/empty for %s (attempt %d/%d), retrying in %ds…',
                spot_id, attempt + 1, _FORECAST_FETCH_MAX_ATTEMPTS,
                _FORECAST_FETCH_RETRY_DELAYS[attempt],
            )
            time.sleep(_FORECAST_FETCH_RETRY_DELAYS[attempt])
    logger.error(
        'notify_all: all %d attempts failed for %s',
        _FORECAST_FETCH_MAX_ATTEMPTS, spot_id,
    )
    return {'status': 'empty', 'data': fcs or []}


def notify_all(kind: str, notice: str = '') -> dict:
    """
    Push forecast notifications to all enabled subscribers.

    Args:
        kind: 'evening' (翌日予報・毎日16:00) or 'morning' (当日予報・毎日01:30)
              ※ 緊急アラート（スコア急変）は未実装。将来 'urgent' を追加予定。

    Returns:
        dict with sent_count, failed_count, skipped_count
    """
    if kind not in ('evening', 'morning'):
        return {'error': 'kind must be evening or morning'}

    # Season check: only notify during kelp drying season (June–September JST)
    JST = timezone(timedelta(hours=9))
    now_jst = datetime.now(JST)
    if not (6 <= now_jst.month <= 9):
        logger.info('notify_all skipped: out of kelp season (month=%d JST)', now_jst.month)
        return {'sent': 0, 'failed': 0, 'skipped': 0, 'kind': kind, 'reason': 'out_of_season'}

    day_number = 1 if kind == 'evening' else 0
    day_name = '翌日' if kind == 'evening' else '当日'
    kind_label = '夕方（16:00）' if kind == 'evening' else '早朝（01:30）'

    # Target date for this notification (the date whose forecast we send)
    target_date = now_jst.date() + timedelta(days=day_number)
    target_date_str = target_date.strftime('%Y-%m-%d')
    target_mm_dd = f'{target_date.month:02d}-{target_date.day:02d}'

    # 重複通知チェックは予報取得(Open-Meteo)より前に置く（429対策）。
    # Render内スレッドとGitHub Actions予備通知のどちらが先でも、2回目以降は
    # ここで即終了し、以降の干場予報取得を一切行わない。
    if not _try_notify_run_lock(kind, target_date_str):
        logger.info(
            'notify_all: kind=%s date=%s already ran (run-lock) — skipping, no forecast fetch',
            kind, target_date_str,
        )
        return {'sent': 0, 'failed': 0, 'skipped': 0, 'kind': kind, 'reason': 'already_ran'}

    subs = load_subscriptions()
    sent, failed, skipped = 0, 0, 0
    forecast_cache = {}
    shadow_compared_spots = set()
    open_meteo_blocked = False
    processed_spots = 0
    aborted_spots = 0

    for key, sub in subs.items():
        if not sub.get('notify_enabled', False):
            skipped += 1
            continue
        spot_ids = sub.get('spots', [])
        if not spot_ids:
            skipped += 1
            continue

        # Per-subscriber personal season check (MM-DD comparison)
        season_start = sub.get('season_start', '')  # e.g. "06-15"
        season_end = sub.get('season_end', '')       # e.g. "09-05"
        if season_start and target_mm_dd < season_start:
            logger.info(
                'Notify skipped for %s: before personal season start %s',
                _mask_id(sub['source_id']), season_start,
            )
            skipped += 1
            continue
        if season_end and target_mm_dd > season_end:
            logger.info(
                'Notify skipped for %s: after personal season end %s',
                _mask_id(sub['source_id']), season_end,
            )
            skipped += 1
            continue

        # Per-subscriber nogo date check
        if target_date_str in sub.get('nogo_dates', []):
            logger.info(
                'Notify skipped for %s: nogo date %s',
                _mask_id(sub['source_id']), target_date_str,
            )
            skipped += 1
            continue

        source_id = sub['source_id']
        source_type_sub = sub.get('source_type', 'user')
        msgs = []
        for sid in spot_ids[:5]:  # max 5 spots per push（LINE 5000文字制限内）
            if open_meteo_blocked:
                aborted_spots += 1
                logger.info(
                    '[open_meteo] {"source":"line","event":"circuit_open","processed_count":%d,"remaining_count":%d}',
                    processed_spots, aborted_spots,
                )
                continue
            spot = find_spot_by_id(sid)
            if not spot:
                logger.warning('notify_all: spot %s not found in CSV — registration may be stale', sid)
                continue
            display = _get_spot_label(source_type_sub, source_id, sid)
            # Cache per notification run so a popular spot registered by
            # multiple subscribers does not fan out into duplicate API calls.
            if sid in forecast_cache:
                fcs = forecast_cache[sid]
            else:
                # 429/一時エラーではすぐ諦めない。数分遅れても確実に届けることを
                # 優先し、短い間隔で複数回リトライする（_fetch_forecast_with_retry）。
                fetch_result = _fetch_forecast_with_retry(spot['lat'], spot['lon'], sid)
                if fetch_result.get('status') == 'rate_limited':
                    open_meteo_blocked = True
                    forecast_cache[sid] = []
                    logger.info(
                        '[open_meteo] {"source":"line","event":"circuit_open","processed_count":%d,"remaining_count":%d}',
                        processed_spots, aborted_spots,
                    )
                    continue
                fcs = fetch_result.get('data') or []
                forecast_cache[sid] = fcs
                processed_spots += 1

            # target_date_str に一致する日を選ぶ（fcs[day_number]の無条件信頼はしない。
            # prefetchデータが古い場合の日付ズレ自己修復・誤表示防止のため）。
            fc = _select_forecast_day(fcs, day_number, target_date_str) if fcs else None
            if fc:
                try:
                    if sid not in shadow_compared_spots:
                        shadow_compared_spots.add(sid)
                        try:
                            web_days = _load_web_history_days_for_shadow(sid, target_date_str)
                            if web_days:
                                log_shadow_comparison(
                                    logger,
                                    fcs,
                                    web_days,
                                    source='line_notify',
                                    enabled=True,
                                )
                        except Exception as _shadow_err:
                            logger.info(
                                '[line_web_shadow] event=compare status=error type=%s',
                                type(_shadow_err).__name__,
                            )
                    if kind == 'evening':
                        # 01:30通知での比較用に、16:00時点の予報を保存しておく。
                        _save_evening_snapshot(sid, target_date_str, fc)
                        msgs.append(format_single_day(display, fc))
                    else:
                        # 16:00予報と比較し、変化があれば強調する（同じ内容の再送にしない）。
                        snapshot = _load_evening_snapshot(sid, target_date_str)
                        msgs.append(format_single_day_with_diff(display, fc, snapshot))
                except Exception as _fmt_err:
                    logger.error('notify_all: format_single_day failed for %s: %s', sid, _fmt_err)
            else:
                # 全リトライが失敗、または対象日(target_date_str)に一致する予報が
                # fcs内に見つからなかった（日付ズレの疑い）— この干場だけ
                # 静かにスキップする。誤った日付で送るより省略の方がまし。
                # ユーザーはいつでも「明日 村谷さんの干場」等でオンデマンド取得できる。
                logger.error(
                    'notify_all: no forecast day matched target_date=%s for %s — skipping silently',
                    target_date_str, sid,
                )

        header = f'【{day_name}の乾燥予報】{kind_label}\n\n'
        notice_text = f'{notice.strip()}\n\n' if notice and notice.strip() else ''
        if msgs:
            full_msg = header + notice_text + '\n\n'.join(msgs) + _NOTIFY_FOOTER
        else:
            # 登録干場はあるが全てのデータ取得に失敗した場合。
            # notice(運営からの手動連絡)の有無に関わらず、事情説明の簡易通知を送る
            # （数分遅れの再試行後もダメだった場合だけここに到達する。無言スキップにしない）。
            full_msg = (
                header
                + notice_text
                + '現在、予報データ元へのアクセス制限により、個別干場の予報本文を取得できませんでした。'
                  '時間を置いてアプリまたはLINEメニューから最新予報をご確認ください。'
                + _NOTIFY_FOOTER
            )

        # Per-user dedup: even if notify_all() is called twice (e.g. two
        # containers overlap during deploy), each user gets at most 1 message
        # per kind per day.  Redis NX SET is atomic; second caller gets null.
        dedup_key = f'notify_sent:{kind}:{target_date_str}:{source_id}'
        if _upstash_available():
            try:
                resp = _requests.post(
                    f'{_upstash_url()}/pipeline',
                    headers={'Authorization': f'Bearer {_upstash_token()}',
                             'Content-Type': 'application/json'},
                    json=[['SET', dedup_key, '1', 'NX', 'EX', '86400']],
                    timeout=3,
                )
                results = resp.json()
                if isinstance(results, list) and results:
                    if results[0].get('result') != 'OK':
                        logger.info('notify_all: dedup skip %s kind=%s date=%s',
                                    _mask_id(source_id), kind, target_date_str)
                        skipped += 1
                        continue
            except Exception as _e:
                logger.warning('notify_all: dedup check failed (%s), sending anyway', _e)

        if push_text(source_id, full_msg):
            sent += 1
            logger.info('Notified %s (%s spots)', _mask_id(source_id), len(msgs))
        else:
            failed += 1

    logger.info(
        'notify_all kind=%s sent=%d failed=%d skipped=%d',
        kind, sent, failed, skipped,
    )
    return {'sent': sent, 'failed': failed, 'skipped': skipped, 'kind': kind}

# ---------------------------------------------------------------------------
# Forecast Quick Reply — buttons shown after every forecast response
# ---------------------------------------------------------------------------

_FORECAST_QR: dict = {
    'today': [
        {'label': '明日の予報', 'text': '明日'},
        {'label': '今週の予報', 'text': '今週'},
        {'label': '干し記録',   'text': '記録'},
    ],
    'tomorrow': [
        {'label': '今日の予報', 'text': '今日'},
        {'label': '今週の予報', 'text': '今週'},
        {'label': '干し記録',   'text': '記録'},
    ],
    'weekly': [
        {'label': '今日の予報', 'text': '今日'},
        {'label': '干し記録',   'text': '記録'},
    ],
    'day': [
        {'label': '今日の予報', 'text': '今日'},
        {'label': '今週の予報', 'text': '今週'},
        {'label': '干し記録',   'text': '記録'},
    ],
    'area': [
        {'label': '今日の予報', 'text': '今日'},
        {'label': '今週の予報', 'text': '今週'},
        {'label': '干し記録',   'text': '記録'},
    ],
    'spot': [
        {'label': '今日の予報', 'text': '今日'},
        {'label': '干し記録',   'text': '記録'},
    ],
}

# Messages containing these strings are hint/error texts — QR should not be attached.
# NOTE: '登録されていません' covers _no_registration_hint(); '取得失敗' covers fetch errors.
# Do NOT include 'Webアプリ' here — the disclaimer _LINE_DISCLAIMER also contains it.
_FORECAST_QR_SKIP_KW = ('登録されていません', '見つかりません', '取得失敗', 'LINEで通知登録')

# Help Quick Reply — shown after ヘルプ to let users jump to common actions
_HELP_QR = [
    {'label': '今日の予報', 'text': '今日'},
    {'label': '記録する',   'text': '記録'},
]


def _add_forecast_qr(response, cmd: str):
    """
    Wrap a plain-text forecast response with Quick Reply buttons for easier navigation.
    Returns dict {text, quick_reply} or the original response if QR is not applicable
    (e.g. for error/hint strings, dict responses already carrying QR, or unknown cmd).
    """
    if not isinstance(response, str) or not response:
        return response
    if any(kw in response for kw in _FORECAST_QR_SKIP_KW):
        return response
    items = _FORECAST_QR.get(cmd)
    if not items:
        return response
    return {'text': response, 'quick_reply': items}


# ---------------------------------------------------------------------------
# Webhook event processor
# ---------------------------------------------------------------------------

def _get_source(event: dict) -> tuple:
    """Return (source_type, source_id) from a LINE event."""
    src = event.get('source', {})
    src_type = src.get('type', 'user')
    if src_type == 'user':
        return 'user', src.get('userId', '')
    elif src_type == 'group':
        return 'group', src.get('groupId', '')
    elif src_type == 'room':
        return 'room', src.get('roomId', '')
    return 'user', src.get('userId', '')


_SUBS_UNAVAILABLE_TEXT = (
    '⚠️ 登録データを読み込めませんでした。登録内容は変わっていません。\n'
    '少し時間をおいてから、もう一度送ってください。'
)

_SUBS_NOT_SAVED_TEXT = (
    '⚠️ 保存を確認できませんでした。今の操作は反映されていない可能性があります。\n'
    '少し時間をおいてから、もう一度送ってください。'
)


def process_event(event: dict) -> None:
    """Dispatch a single LINE webhook event.

    登録データの読み込みや保存を確認できないときは、再送をお願いする。
    """
    try:
        _dispatch_event(event)
    except SubscriptionsUnavailable as e:
        logger.error('process_event: subscriptions unavailable: %s', e)
        reply_token = event.get('replyToken')
        if not reply_token:
            return
        if event.get('type') in ('follow', 'join'):
            # 登録行は次に何か操作したときに作られるので、案内だけ先に送る
            reply_with_quick_reply(reply_token, _WELCOME_TEXT, _HELP_QR)
        else:
            not_saved = isinstance(e, SubscriptionsNotSaved)
            reply_text(reply_token, _SUBS_NOT_SAVED_TEXT if not_saved else _SUBS_UNAVAILABLE_TEXT)


def _dispatch_event(event: dict) -> None:
    event_type = event.get('type')
    reply_token = event.get('replyToken')
    source_type, source_id = _get_source(event)

    if not source_id:
        logger.warning('Event with empty source_id, skipping')
        return

    if event_type == 'follow':
        # User added the official account → 歓迎メッセージ（使い方込み）
        upsert_subscription(source_type, source_id, {'notify_enabled': True})
        if reply_token:
            reply_with_quick_reply(reply_token, _WELCOME_TEXT, _HELP_QR)
        return

    if event_type == 'join':
        # Bot joined a group/room → 歓迎メッセージ（使い方込み）
        upsert_subscription(source_type, source_id, {'notify_enabled': True})
        if reply_token:
            reply_with_quick_reply(reply_token, _WELCOME_TEXT, _HELP_QR)
        return

    if event_type == 'leave':
        upsert_subscription(source_type, source_id, {'notify_enabled': False})
        return

    if event_type != 'message':
        return

    msg = event.get('message', {})
    if msg.get('type') != 'text':
        # Non-text messages (stickers, images, etc.) → help hint
        if reply_token:
            reply_text(reply_token, '「ヘルプ」でコマンド一覧を確認できます。')
        return

    text = msg.get('text', '').strip()
    if not text:
        return

    # If there is an active pending action, route all text through the flow.
    # Exception: 'ヘルプ' still shows help (with cancel hint appended).
    pa = get_pending_action(source_type, source_id)
    if pa:
        if text in ('ヘルプ', 'help', 'HELP', '?', '？', 'コマンド'):
            response = handle_help() + '\n\n「キャンセル」で現在の操作を中止できます。'
        elif pa.get('type') == 'select_spot':
            response = handle_select_spot_flow(source_type, source_id, text)
        elif pa.get('type') == 'nogo_date':
            response = handle_nogo_date_flow(source_type, source_id, text)
        else:
            response = handle_record_flow(source_type, source_id, text)
        if reply_token and response:
            if isinstance(response, dict):
                reply_with_quick_reply(reply_token, response['text'], response['quick_reply'])
            else:
                reply_text(reply_token, response)
        return

    cmd = parse_command(text)

    if cmd['cmd'] == 'help':
        response = {'text': handle_help(), 'quick_reply': _HELP_QR}
    elif cmd['cmd'] == 'today':
        response = handle_select_spot(source_type, source_id, 'today')
    elif cmd['cmd'] == 'tomorrow':
        response = handle_select_spot(source_type, source_id, 'tomorrow')
    elif cmd['cmd'] in ('weekly', 'day') and cmd.get('day') is None:
        response = handle_select_spot(source_type, source_id, 'weekly')
    elif cmd['cmd'] == 'day':
        # "明後日" etc. — treat as area-less day query
        spots = _get_sub_spots(source_type, source_id)
        if not spots:
            response = _no_registration_hint()
        else:
            msgs = []
            for spot in spots[:3]:
                display = _get_spot_label(source_type, source_id, spot['name'])
                fcs = get_forecast_for_spot(spot['lat'], spot['lon'])
                d = cmd.get('day', 0)
                if len(fcs) > d:
                    msgs.append(format_single_day(display, fcs[d]))
            response = '\n\n'.join(msgs) if msgs else '予報取得失敗'
    elif cmd['cmd'] == 'forecast_diag':
        response = _handle_forecast_diag(source_type, source_id)
    elif cmd['cmd'] == 'day_spot':
        response = handle_day_spot(source_type, source_id, cmd['day'], cmd['label'])
    elif cmd['cmd'] == 'spot':
        response = handle_spot_query(cmd['spot_id'])
    elif cmd['cmd'] == 'area':
        response = handle_area_query(cmd['area'], cmd.get('day'))
    elif cmd['cmd'] == 'area_weekly':
        response = handle_area_weekly(cmd['area'])
    elif cmd['cmd'] == 'subscribe':
        response = handle_subscribe(source_type, source_id, cmd['target'],
                                    cmd.get('nickname', ''))
    elif cmd['cmd'] == 'unsubscribe':
        response = handle_unsubscribe(source_type, source_id)
    elif cmd['cmd'] == 'record_start':
        response = handle_select_spot(source_type, source_id, 'record')
    elif cmd['cmd'] == 'register_guidance':
        response = handle_register_guidance()
    elif cmd['cmd'] == 'register_spot':
        response = handle_register_spot_nickname(
            source_type, source_id, cmd.get('nickname', ''), cmd.get('spot_id', ''))
    elif cmd['cmd'] == 'list_spots':
        response = handle_list_spots(source_type, source_id)
    elif cmd['cmd'] == 'remove_spot':
        response = handle_remove_spot(source_type, source_id, cmd.get('label', ''))
    elif cmd['cmd'] == 'set_nogo':
        response = handle_set_nogo(source_type, source_id, cmd.get('date'))
    elif cmd['cmd'] == 'cancel_nogo':
        response = handle_cancel_nogo(source_type, source_id)
    elif cmd['cmd'] == 'set_season_start':
        response = handle_set_season_start(source_type, source_id, cmd.get('date', ''))
    elif cmd['cmd'] == 'set_season_end':
        response = handle_set_season_end(source_type, source_id, cmd.get('date', ''))
    elif cmd['cmd'] == 'show_settings':
        response = handle_show_settings(source_type, source_id)
    else:
        response = handle_unknown()

    # Attach Quick Reply navigation buttons to successful forecast responses
    if cmd['cmd'] in _FORECAST_QR:
        response = _add_forecast_qr(response, cmd['cmd'])

    if reply_token and response:
        if isinstance(response, dict):
            reply_with_quick_reply(reply_token, response['text'], response['quick_reply'])
        else:
            reply_text(reply_token, response)

# ---------------------------------------------------------------------------
# Flask endpoint helpers (called from start.py routes)
# ---------------------------------------------------------------------------

def handle_webhook():
    """Process LINE Webhook POST. Returns Flask response tuple."""
    from flask import request, jsonify  # noqa: PLC0415 — lazy import

    if not _cfg()['enabled']:
        return jsonify({'status': 'LINE integration disabled'}), 503

    body_bytes = request.get_data()
    signature = request.headers.get('X-Line-Signature', '')

    if not verify_line_signature(body_bytes, signature):
        logger.warning('Invalid LINE signature from %s', request.remote_addr)
        return jsonify({'status': 'invalid signature'}), 403

    try:
        payload = json.loads(body_bytes)
    except json.JSONDecodeError:
        return jsonify({'status': 'bad json'}), 400

    events = payload.get('events', [])
    for event in events:
        try:
            process_event(event)
        except Exception as e:
            logger.error('Error processing LINE event: %s', e, exc_info=True)

    return jsonify({'status': 'ok'}), 200


def get_status():
    """Return LINE integration status (no secrets exposed)."""
    from flask import jsonify  # noqa: PLC0415

    cfg = _cfg()
    subs = load_subscriptions()
    enabled_count = sum(1 for s in subs.values() if s.get('notify_enabled'))

    return jsonify({
        'line_enabled': cfg['enabled'],
        'channel_secret_set': bool(cfg['secret']),
        'access_token_set': bool(cfg['token']),
        'admin_secret_set': bool(cfg['admin_secret']),
        # LINE_ADD_FRIEND_URL is not a secret — expose it for the web banner
        'line_add_friend_url': cfg['add_friend_url'],
        'total_subscriptions': len(subs),
        'active_subscriptions': enabled_count,
        'upstash_available': _upstash_available(),
        'status': 'ok' if cfg['enabled'] else 'disabled',
    })


def get_debug():
    """Diagnostic endpoint — tests Upstash read/write and returns details.
    Protected by LINE_ADMIN_NOTIFY_SECRET via caller."""
    from flask import request, jsonify  # noqa: PLC0415

    # Auth guard
    secret = _cfg().get('admin_secret', '')
    provided = request.headers.get('X-Notify-Secret') or (request.json or {}).get('secret', '')
    if secret and provided != secret:
        return jsonify({'error': 'unauthorized'}), 403

    url = _upstash_url()
    try:
        from urllib.parse import urlparse  # noqa: PLC0415
        parsed = urlparse(url)
        domain = parsed.netloc or url[:50]
        scheme = parsed.scheme or '(missing — will be auto-fixed to https)'
    except Exception:
        domain = url[:50]
        scheme = '(unknown)'
    result = {
        'upstash_url_set': bool(url),
        'upstash_url_domain': domain,
        'upstash_url_scheme': scheme,
        'upstash_token_set': bool(_upstash_token()),
        'upstash_available': _upstash_available(),
    }

    if not _upstash_available():
        result['verdict'] = 'FAIL: Upstash env vars not set — data saving to local file (lost on redeploy)'
        return jsonify(result)

    # Test write via pipeline (same path as _upstash_set)
    test_key = 'line_debug_test'
    test_val = {'test': True, 'ts': str(__import__('datetime').datetime.utcnow())}
    try:
        resp = _requests.post(
            f'{url}/pipeline',
            headers={
                'Authorization': f'Bearer {_upstash_token()}',
                'Content-Type': 'application/json',
            },
            json=[['SET', test_key, json.dumps(test_val, ensure_ascii=False)]],
            timeout=8,
        )
        result['test_http_status'] = resp.status_code
        result['test_http_body'] = resp.text[:200]
        rjson = resp.json()
        write_ok = (isinstance(rjson, list) and len(rjson) > 0
                    and rjson[0].get('result') == 'OK')
    except Exception as e:
        result['test_http_error'] = str(e)
        write_ok = False
    result['test_write_ok'] = write_ok

    # Test read-back
    if write_ok:
        read_back = _upstash_get(test_key)
        result['test_read_ok'] = read_back == test_val
    else:
        result['test_read_ok'] = False

    # Read actual subscriptions key
    raw_subs = _upstash_get(_UPSTASH_REDIS_KEY)
    result['subscriptions_key_found'] = raw_subs is not None
    result['subscriptions_count'] = len(raw_subs) if isinstance(raw_subs, dict) else 0

    if write_ok and result.get('test_read_ok'):
        result['verdict'] = 'OK: Upstash read/write working'
    elif write_ok:
        result['verdict'] = 'WARN: write OK but read-back failed — possible encoding mismatch'
    else:
        result['verdict'] = 'FAIL: Upstash write failed — see test_http_status and test_http_body'

    return jsonify(result)


def handle_notify():
    """Handle /api/line/notify POST from Render Cron or admin.

    2026-08-12修正: notify_all() は登録済みの全干場（Web版と同じフル補正
    予報＝get_forecast()、Open-Meteoへの複数回呼び出しを含む）を直列に取得
    するため、40〜90秒以上かかることがある。以前はこの関数がその完了を
    そのまま待ってHTTPレスポンスを返していたため、その間 --workers 1 の
    本番プロセスがRenderのヘルスチェック（5秒タイムアウト）に応答できず、
    「サーバー障害検知」メールと強制再起動が繰り返し発生していた（GitHub
    Actions予備通知/cron-job.orgからの呼び出しで実測、2026-08-07/10/11の
    ログで確認）。認証・バリデーションはここで同期的に行い、実際の送信
    （notify_all()）はバックグラウンドスレッドに切り離してHTTPレスポンスは
    即座に返す。送信結果はログ（app.logger経由）でのみ確認できる。
    """
    from flask import request, jsonify  # noqa: PLC0415

    cfg = _cfg()
    if not cfg['enabled']:
        return jsonify({'status': 'LINE integration disabled'}), 503

    # Authenticate: secret in JSON body or X-Notify-Secret header
    data = request.get_json(silent=True) or {}
    secret = data.get('secret') or request.headers.get('X-Notify-Secret', '')

    if not cfg['admin_secret']:
        return jsonify({'status': 'LINE_ADMIN_NOTIFY_SECRET not configured'}), 503

    if not hmac.compare_digest(secret, cfg['admin_secret']):
        return jsonify({'status': 'unauthorized'}), 403

    kind = data.get('kind', '')
    if kind not in ('evening', 'morning'):
        return jsonify({'status': 'kind must be evening or morning'}), 400

    notice = str(data.get('notice', '') or '')[:500]

    def _run():
        try:
            result = notify_all(kind, notice=notice)
            logger.info('[line_notify_http] kind=%s result=%s', kind, result)
        except Exception as exc:
            logger.error('[line_notify_http] kind=%s failed: %s', kind, exc)

    threading.Thread(target=_run, daemon=True).start()
    return jsonify({'status': 'accepted', 'kind': kind})


# ---------------------------------------------------------------------------
# Rich Menu API
# ---------------------------------------------------------------------------

_RICH_MENU_W = 2500
_RICH_MENU_H = 1686   # 2 rows × 3 cols
_RICH_MENU_NAME = '利尻昆布予報メニュー'
_RICH_MENU_CHAT_BAR = '予報メニュー'

# LINE Messaging API data endpoint (image upload uses api-data.line.me)
_LINE_DATA_API = 'https://api-data.line.me/v2/bot'


def _build_rich_menu_payload() -> dict:
    """
    Build the rich menu JSON payload (2 rows × 3 cols = 6 buttons).

    Button layout:
      Row 1: ☀️ 今日の予報 | 📅 明日の予報 | 📊 今週の予報
      Row 2: 📝 干し記録   | 📍 干場登録   | 🌐 アプリを開く (URI)
    """
    W, H = _RICH_MENU_W, _RICH_MENU_H
    BW, BH = W // 3, H // 2

    def _bounds(col: int, row: int) -> dict:
        return {'x': col * BW, 'y': row * BH, 'width': BW, 'height': BH}

    def _btn(col: int, row: int, label: str, text: str) -> dict:
        return {
            'bounds': _bounds(col, row),
            'action': {
                'type': 'message',
                'label': label[:20],   # LINE max 20 chars
                'text': text,
            },
        }

    def _btn_uri(col: int, row: int, label: str, uri: str) -> dict:
        return {
            'bounds': _bounds(col, row),
            'action': {
                'type': 'uri',
                'label': label[:20],
                'uri': uri,
            },
        }

    return {
        'size': {'width': W, 'height': H},
        'selected': True,
        'name': _RICH_MENU_NAME,
        'chatBarText': _RICH_MENU_CHAT_BAR,
        'areas': [
            # Row 1
            _btn(0, 0, '今日の予報', '今日'),
            _btn(1, 0, '明日の予報', '明日'),
            _btn(2, 0, '今週の予報', '今週'),
            # Row 2
            _btn(0, 1, '干し記録',   '記録'),
            _btn(1, 1, '干場登録',   '干場登録'),
            _btn_uri(2, 1, 'アプリを開く',
                     'https://rishiri-kelp-forecast-system.onrender.com/'),
        ],
    }


def generate_rich_menu_image(path: str) -> bool:
    """
    Generate a 2500×1686 rich menu PNG with 6 colored button areas.

    Renders Japanese labels only (no emoji) for maximum compatibility.
    Font search order:
      1. Windows Japanese fonts (local dev)
      2. Linux Noto Sans CJK (Render/Debian — installed via apt-get)
      3. Pillow built-in bitmap fallback (ASCII short labels)

    Returns True on success.
    """
    try:
        from PIL import Image, ImageDraw, ImageFont
    except ImportError:
        logger.error('Pillow not installed; cannot generate rich menu image')
        return False

    W, H = _RICH_MENU_W, _RICH_MENU_H
    BW, BH = W // 3, H // 2
    BORDER = 8

    # Button definitions: (col, row, bg_color, line1, line2)
    # Two-line layout: short top line (大) + detail bottom line (小)
    # 絵文字は除外 — Pillow on Linux ではカラー絵文字フォントが不安定
    BTNS = [
        (0, 0, '#1d4ed8', '今日',     '予報'),
        (1, 0, '#0369a1', '明日',     '予報'),
        (2, 0, '#0e7490', '今週',     '予報'),
        (0, 1, '#15803d', '干し',     '記録'),
        (1, 1, '#7c3aed', '干場',     '登録'),
        (2, 1, '#0d9488', 'アプリ',   'を開く'),
    ]

    # Font search paths — Japanese first, ASCII fallback last
    # static/fonts/NotoSansJP.ttf はリポジトリに同梱済み（最優先）
    _HERE = os.path.dirname(os.path.abspath(__file__))
    _FONT_PATHS = [
        os.path.join(_HERE, 'static', 'fonts', 'NotoSansJP.ttf'),  # bundled ★
        'C:/Windows/Fonts/meiryo.ttc',
        'C:/Windows/Fonts/msgothic.ttc',
        'C:/Windows/Fonts/YuGothB.ttc',
        '/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc',
        '/usr/share/fonts/truetype/noto/NotoSansCJK-Bold.ttc',
        '/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc',
        '/usr/share/fonts/truetype/noto/NotoSansCJK-Regular.ttc',
        '/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf',
    ]

    def _try_font(size: int):
        for fp in _FONT_PATHS:
            try:
                f = ImageFont.truetype(fp, size)
                logger.debug('Rich menu font loaded: %s @ %d', fp, size)
                # バリアブルフォント: Black(900)を指定して極太に
                for axes_val in ([900.0], [700.0]):
                    try:
                        f.set_variation_by_axes(axes_val)
                        break
                    except Exception:
                        pass
                return f
            except Exception:
                continue
        try:
            return ImageFont.load_default(size=size)
        except Exception:
            return ImageFont.load_default()

    font_large = _try_font(220)   # top line — 太字・大きめ
    font_small = _try_font(140)   # bottom line

    img = Image.new('RGB', (W, H), '#0f172a')
    draw = ImageDraw.Draw(img)

    def _draw_centered(text: str, font, cx: int, cy: int) -> None:
        """Draw *text* centered at (cx, cy) with dark stroke for depth."""
        try:
            bbox = draw.textbbox((0, 0), text, font=font)
            tw, th = bbox[2] - bbox[0], bbox[3] - bbox[1]
            x = cx - tw // 2 - bbox[0]
            y = cy - th // 2 - bbox[1]
            # ストローク（影）で白文字の縁取り → 視認性UP
            draw.text((x, y), text, fill='#ffffff', font=font,
                      stroke_width=8, stroke_fill='#0a0a1a')
        except Exception as exc:
            logger.debug('_draw_centered failed for %r: %s', text, exc)

    for col, row, color, line1, line2 in BTNS:
        x1 = col * BW + BORDER
        y1 = row * BH + BORDER
        x2 = (col + 1) * BW - BORDER
        y2 = (row + 1) * BH - BORDER
        cx = (x1 + x2) // 2
        cy = (y1 + y2) // 2

        # Button background
        try:
            draw.rounded_rectangle([x1, y1, x2, y2], radius=40,
                                   fill=color, outline='#e2e8f0', width=6)
        except AttributeError:
            draw.rectangle([x1, y1, x2, y2], fill=color, outline='#e2e8f0', width=6)

        # Two-line text: line1 upper (大), line2 lower (小)
        _draw_centered(line1, font_large, cx, cy - 85)
        _draw_centered(line2, font_small,  cx, cy + 125)

    import os as _os
    _os.makedirs(_os.path.dirname(path), exist_ok=True)
    try:
        img.save(path, 'PNG', optimize=True)
        logger.info('generate_rich_menu_image saved to %s', path)
        return True
    except Exception as e:
        logger.error('generate_rich_menu_image save failed: %s', e)
        return False


def create_rich_menu() -> dict:
    """
    Create (or replace) the LINE rich menu and set it as default for all users.

    Steps:
      1. POST /v2/bot/richmenu         — create menu structure
      2. POST rich menu image           — upload 2500×1686 PNG
      3. POST /v2/bot/user/all/richmenu — set as default

    Returns dict with 'richMenuId' and 'status', or 'error' on failure.
    """
    cfg = _cfg()
    if not cfg['token']:
        return {'error': 'LINE_CHANNEL_ACCESS_TOKEN not set'}

    # ── Step 1: create rich menu structure ──────────────────────────────────
    payload = _build_rich_menu_payload()
    try:
        resp = _requests.post(
            'https://api.line.me/v2/bot/richmenu',
            headers=_line_headers(),
            json=payload,
            timeout=15,
        )
        if resp.status_code != 200:
            return {'error': f'create rich menu failed {resp.status_code}: {resp.text[:200]}'}
        rich_menu_id = resp.json().get('richMenuId', '')
        if not rich_menu_id:
            return {'error': 'LINE API did not return richMenuId'}
    except Exception as e:
        return {'error': f'create rich menu exception: {e}'}

    logger.info('Rich menu created: %s', rich_menu_id)

    # ── Step 2: generate + upload image ─────────────────────────────────────
    import os as _os
    image_path = _os.path.join(
        _os.path.dirname(_os.path.abspath(__file__)),
        'static', 'icons', 'rich_menu.png',
    )
    image_uploaded = False

    if generate_rich_menu_image(image_path):
        try:
            with open(image_path, 'rb') as f:
                img_data = f.read()
            img_resp = _requests.post(
                f'{_LINE_DATA_API}/richmenu/{rich_menu_id}/content',
                headers={
                    'Authorization': f'Bearer {cfg["token"]}',
                    'Content-Type': 'image/png',
                },
                data=img_data,
                timeout=30,
            )
            if img_resp.status_code == 200:
                image_uploaded = True
                logger.info('Rich menu image uploaded (%d bytes)', len(img_data))
            else:
                logger.warning('Rich menu image upload failed %s: %s',
                               img_resp.status_code, img_resp.text[:200])
        except Exception as e:
            logger.error('Rich menu image upload exception: %s', e)
    else:
        logger.warning('Rich menu image generation failed; menu created without image')

    # ── Step 3: set as default for all users ────────────────────────────────
    try:
        default_resp = _requests.post(
            f'https://api.line.me/v2/bot/user/all/richmenu/{rich_menu_id}',
            headers=_line_headers(),
            timeout=15,
        )
        if default_resp.status_code not in (200, 204):
            logger.warning('Set default rich menu failed %s: %s',
                           default_resp.status_code, default_resp.text[:100])
    except Exception as e:
        logger.error('Set default rich menu exception: %s', e)

    return {
        'richMenuId': rich_menu_id,
        'image_uploaded': image_uploaded,
        'status': 'created',
    }


def handle_setup_rich_menu():
    """
    Handle POST /api/line/setup-richmenu.

    Requires LINE_ADMIN_NOTIFY_SECRET in the request body or
    X-Notify-Secret header. Creates the rich menu and uploads
    the auto-generated image to LINE.
    """
    from flask import request, jsonify  # noqa: PLC0415

    cfg = _cfg()
    if not cfg['enabled']:
        return jsonify({'status': 'LINE integration disabled'}), 503

    data = request.get_json(silent=True) or {}
    secret = data.get('secret') or request.headers.get('X-Notify-Secret', '')

    if not cfg['admin_secret']:
        return jsonify({'status': 'LINE_ADMIN_NOTIFY_SECRET not configured'}), 503

    if not hmac.compare_digest(secret, cfg['admin_secret']):
        return jsonify({'status': 'unauthorized'}), 403

    result = create_rich_menu()
    if 'error' in result:
        return jsonify({'status': 'error', **result}), 500
    return jsonify({'status': 'ok', **result})
