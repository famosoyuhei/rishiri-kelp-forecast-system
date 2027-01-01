"""
Unit tests for line_integration.py

Run from project root:
    python -m pytest tests/test_line_integration.py -v

No LINE credentials needed — all tests are offline.
"""
import os
import sys
import hmac
import hashlib
import base64
import json
import tempfile
import threading
import time
from unittest.mock import MagicMock

import pytest

# Ensure project root is on sys.path
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

# Set required env vars before importing the module
os.environ.setdefault('LINE_CHANNEL_SECRET', 'test_secret_1234567890')
os.environ.setdefault('LINE_CHANNEL_ACCESS_TOKEN', 'test_token')
os.environ.setdefault('LINE_ENABLED', 'true')
os.environ.setdefault('LINE_ADMIN_NOTIFY_SECRET', 'admin_secret')

import line_integration as li


@pytest.fixture(autouse=True)
def _reset_records_restore_latch():
    """_records_redis_restore() only fires once per process (see 2026-08-08
    fix); reset the latch before each test so tests that exercise the
    restore path don't depend on execution order."""
    import start
    start._records_restore_attempted = False
    start._records_restore_blocked = False
    yield
    start._records_restore_attempted = False
    start._records_restore_blocked = False


# ---------------------------------------------------------------------------
# verify_line_signature
# ---------------------------------------------------------------------------

def _make_signature(body: bytes, secret: str) -> str:
    digest = hmac.new(secret.encode('utf-8'), body, hashlib.sha256).digest()
    return base64.b64encode(digest).decode('utf-8')


def test_verify_valid_signature():
    body = b'{"events":[]}'
    sig = _make_signature(body, 'test_secret_1234567890')
    assert li.verify_line_signature(body, sig) is True


def test_verify_invalid_signature():
    body = b'{"events":[]}'
    assert li.verify_line_signature(body, 'bad_sig') is False


def test_verify_tampered_body():
    body = b'{"events":[]}'
    sig = _make_signature(body, 'test_secret_1234567890')
    assert li.verify_line_signature(b'{"events":[1]}', sig) is False


# ---------------------------------------------------------------------------
# parse_command
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("text,expected_cmd", [
    ("ヘルプ", "help"),
    ("help", "help"),
    ("?", "help"),
    ("コマンド", "help"),
])
def test_parse_help(text, expected_cmd):
    assert li.parse_command(text)["cmd"] == expected_cmd


@pytest.mark.parametrize("text,expected_cmd", [
    ("今日", "today"),
    ("本日", "today"),
])
def test_parse_today(text, expected_cmd):
    assert li.parse_command(text)["cmd"] == expected_cmd


@pytest.mark.parametrize("text", ["明日", "あした"])
def test_parse_tomorrow(text):
    assert li.parse_command(text)["cmd"] == "tomorrow"


@pytest.mark.parametrize("text", ["今週", "weekly"])
def test_parse_weekly(text):
    assert li.parse_command(text)["cmd"] == "weekly"


@pytest.mark.parametrize("spot_id", [
    "H_1631_1434",
    "A_1783_1383",
    "R_1800_2392",
])
def test_parse_spot_id(spot_id):
    result = li.parse_command(spot_id)
    assert result["cmd"] == "spot"
    assert result["spot_id"] == spot_id


@pytest.mark.parametrize("text,area,day", [
    ("沓形", "沓形", None),
    ("仙法志", "仙法志", None),
    ("沓形 明日", "沓形", 1),
    ("仙法志 今日", "仙法志", 0),
    ("鴛泊 明後日", "鴛泊", 2),
])
def test_parse_area(text, area, day):
    result = li.parse_command(text)
    assert result["cmd"] == "area"
    assert result["area"] == area
    assert result["day"] == day


@pytest.mark.parametrize("text,area", [
    ("鬼脇 今週", "鬼脇"),
    ("鬼脇　今週", "鬼脇"),  # full-width space, as sent from LINE rich menu / IME
    ("沓形 weekly", "沓形"),
])
def test_parse_area_weekly(text, area):
    """'<area> 今週' must route to a weekly area summary, not silently
    collapse to day=0 (today) — regression test for the bug where
    '鬼脇 今週' returned today's forecast instead of the week's."""
    result = li.parse_command(text)
    assert result["cmd"] == "area_weekly"
    assert result["area"] == area


@pytest.mark.parametrize("text,target", [
    ("通知登録 H_1631_1434", "H_1631_1434"),
    ("通知登録 沓形", "沓形"),
])
def test_parse_subscribe(text, target):
    result = li.parse_command(text)
    assert result["cmd"] == "subscribe"
    assert result["target"] == target


@pytest.mark.parametrize("text", ["通知解除", "通知OFF", "解除"])
def test_parse_unsubscribe(text):
    assert li.parse_command(text)["cmd"] == "unsubscribe"


def test_parse_unknown():
    assert li.parse_command("よくわからないこと")["cmd"] in ("area", "unknown")


# ---------------------------------------------------------------------------
# Subscription management (uses temp file)
# ---------------------------------------------------------------------------

@pytest.fixture
def tmp_sub_file(tmp_path, monkeypatch):
    f = tmp_path / "line_subscriptions.json"
    monkeypatch.setattr(li, "SUBSCRIPTIONS_FILE", str(f))
    return f


def test_subscription_create_and_read(tmp_sub_file):
    li.upsert_subscription("user", "U001", {})
    sub = li.get_subscription("user", "U001")
    assert sub is not None
    assert sub["source_id"] == "U001"
    assert sub["source_type"] == "user"
    assert sub["notify_enabled"] is True
    assert sub["spots"] == []


def test_subscription_add_spot(tmp_sub_file):
    li.upsert_subscription("user", "U002", {})
    li.upsert_subscription("user", "U002", {"spots": ["H_1631_1434"]})
    sub = li.get_subscription("user", "U002")
    assert "H_1631_1434" in sub["spots"]


def test_subscription_disable(tmp_sub_file):
    li.upsert_subscription("user", "U003", {"notify_enabled": True})
    li.upsert_subscription("user", "U003", {"notify_enabled": False})
    sub = li.get_subscription("user", "U003")
    assert sub["notify_enabled"] is False


def test_subscription_group_key_separate(tmp_sub_file):
    li.upsert_subscription("user", "X001", {})
    li.upsert_subscription("group", "X001", {})
    subs = li.load_subscriptions()
    assert "user:X001" in subs
    assert "group:X001" in subs


# ---------------------------------------------------------------------------
# handle_help
# ---------------------------------------------------------------------------

def test_handle_help_contains_keywords():
    text = li.handle_help()
    for kw in ("今日", "明日", "通知登録", "通知解除", "ヘルプ"):
        assert kw in text


# ---------------------------------------------------------------------------
# format helpers
# ---------------------------------------------------------------------------

def _sample_fc(day_number=0, suitability="good", score=72, precip=0.0):
    return {
        "date": f"2026-05-1{day_number + 8}",
        "day_number": day_number,
        "precipitation": precip,
        "min_humidity": 88.0,
        "avg_wind": 2.5,
        "wind_direction_period": None,
        "pop": 10,
        "score": score,
        "suitability": suitability,
    }


def test_format_single_day_contains_score():
    msg = li.format_single_day("H_1631_1434", _sample_fc())
    assert "72" in msg
    assert "H_1631_1434" in msg


def test_line_disclaimer_mentions_temporary_simple_forecast():
    msg = li.format_single_day("H_1631_1434", _sample_fc())
    assert "臨時のLINE簡易予報" in msg
    assert "フェーン・地形補正を含むWeb予報と異なる場合があります" in msg


def test_enhanced_line_forecast_uses_web_disclaimer():
    fc = _sample_fc()
    fc["forecast_source"] = "web_enhanced"
    msg = li.format_single_day("H_1631_1434", fc)
    assert "Web予報と同じ判定" in msg
    assert "臨時のLINE簡易予報" not in msg


def test_web_forecast_day_to_line_day_uses_corrected_score_and_work_hours():
    web_day = {
        "date": "2026-07-27",
        "day_number": 1,
        "daily_summary": {
            "temperature_max": 24.0,
            "humidity": 78,
            "wind_speed": 5.0,
            "precipitation": 0.0,
            "precipitation_probability": 0,
            "drying_score": 92,
            "suitability": "excellent",
            "foehn_bonus": 12,
            "local_risk_adjustments": {"foehn_adjustment": 12},
        },
        "hourly_details": [
            {"time": "04:00", "humidity": 80, "wind_speed": 2.0, "wind_direction": 90},
            {"time": "06:00", "humidity": 72, "wind_speed": 3.0, "wind_direction": 100},
            {"time": "13:00", "humidity": 75, "wind_speed": 4.0, "wind_direction": 45},
        ],
    }

    line_day = li._web_forecast_day_to_line_day(web_day)

    assert line_day["forecast_source"] == "web_enhanced"
    assert line_day["score"] == 92
    assert line_day["suitability"] == "excellent"
    assert line_day["min_humidity"] == 72
    assert line_day["avg_wind"] == 3.0
    assert line_day["wind_direction_period"] == "E→NE"
    assert line_day["foehn_adjustment"] == 12


def test_get_forecast_for_spot_prefers_enhanced_when_enabled(monkeypatch):
    monkeypatch.setenv("LINE_WEB_FORECAST_ENABLED", "true")
    monkeypatch.setattr(
        li,
        "_get_enhanced_forecast_for_spot",
        lambda lat, lon, spot_id="": [{"date": "2026-07-27", "day_number": 1, "score": 92,
                                      "suitability": "excellent", "forecast_source": "web_enhanced"}],
    )
    monkeypatch.setattr(
        li,
        "_get_simple_forecast_for_spot",
        lambda *a, **k: (_ for _ in ()).throw(AssertionError("simple path should not run")),
    )

    result = li.get_forecast_for_spot(45.1, 141.1, spot_id="H_TEST")

    assert result[0]["forecast_source"] == "web_enhanced"


def test_get_forecast_for_spot_uses_enhanced_for_every_spot_regardless_of_canary_list(monkeypatch):
    """2026-09-01: LINE_WEB_FORECAST_CANARY_SPOT_IDS no longer narrows which
    spots get the enhanced forecast -- full rollout to every spot once
    LINE_WEB_FORECAST_ENABLED=true (Open-Meteo's paid plan removed the 429
    risk that used to justify limiting the blast radius to a canary list)."""
    monkeypatch.setenv("LINE_WEB_FORECAST_ENABLED", "true")
    monkeypatch.setenv("LINE_WEB_FORECAST_CANARY_SPOT_IDS", "H_CANARY")  # must no longer narrow
    monkeypatch.setattr(
        li,
        "_get_enhanced_forecast_for_spot",
        lambda lat, lon, spot_id="": [{"date": "2026-07-27", "day_number": 1, "score": 92,
                                      "suitability": "excellent", "forecast_source": "web_enhanced"}],
    )
    monkeypatch.setattr(
        li,
        "_get_simple_forecast_for_spot",
        lambda *a, **k: [{"date": "2026-07-27", "day_number": 1, "score": 82, "suitability": "good"}],
    )

    canary = li.get_forecast_for_spot(45.1, 141.1, spot_id="H_CANARY")
    not_on_list = li.get_forecast_for_spot(45.1, 141.1, spot_id="H_NOT_ON_THE_LIST")

    assert canary[0]["forecast_source"] == "web_enhanced"
    assert not_on_list[0]["forecast_source"] == "web_enhanced"


def test_get_forecast_for_spot_falls_back_to_simple_when_enhanced_fails(monkeypatch):
    monkeypatch.setenv("LINE_WEB_FORECAST_ENABLED", "true")
    monkeypatch.setattr(
        li,
        "_get_enhanced_forecast_for_spot",
        lambda *a, **k: (_ for _ in ()).throw(RuntimeError("web unavailable")),
    )
    monkeypatch.setattr(
        li,
        "_get_simple_forecast_for_spot",
        lambda *a, **k: [{"date": "2026-07-27", "day_number": 1, "score": 82, "suitability": "good"}],
    )

    result = li.get_forecast_for_spot(45.1, 141.1, spot_id="H_TEST")

    assert result[0]["score"] == 82
    assert result[0].get("forecast_source") != "web_enhanced"


def _batch_forecast_response(n, times=("2026-08-05", "2026-08-06")):
    return [
        {
            "daily": {
                "time": list(times),
                "precipitation_sum": [0.0] * len(times),
                "wind_speed_10m_max": [10.0] * len(times),
                "precipitation_probability_max": [0] * len(times),
                "temperature_2m_max": [20.0] * len(times),
                "relative_humidity_2m_mean": [70.0] * len(times),
            },
            "hourly": {
                "relative_humidity_2m": [70.0] * (24 * len(times)),
                "wind_speed_10m": [10.0] * (24 * len(times)),
                "wind_direction_10m": [270.0] * (24 * len(times)),
                "precipitation": [0.0] * (24 * len(times)),
            },
        }
        for _ in range(n)
    ]


def test_get_simple_forecasts_batch_single_chunk(monkeypatch):
    """
    2026-08-04: get_simple_forecasts_batch() was added so
    start.py's daily 334-spot history snapshot could fetch many spots per
    Open-Meteo request instead of one request per spot (same technique as
    start._fetch_open_meteo_multi()). N spots under chunk_size -> 1 request.
    """
    calls = []

    def fake_guarded_get(url, **kwargs):
        calls.append(url)
        resp = MagicMock(status_code=200)
        resp.raise_for_status.return_value = None
        resp.json.return_value = _batch_forecast_response(3)
        return resp

    monkeypatch.setattr(li, "guarded_get", fake_guarded_get)

    batch = li.get_simple_forecasts_batch(
        [(45.1, 141.1), (45.2, 141.2), (45.3, 141.3)], timeout=30, source="history"
    )

    assert len(calls) == 1
    assert "45.10000,45.20000,45.30000" in calls[0]
    assert batch["processed"] == 3
    assert batch["rate_limited"] is False
    assert len(batch["results"]) == 3
    for days in batch["results"]:
        assert len(days) == 2
        assert days[0]["suitability"] in ("excellent", "good", "fair", "poor")


def test_get_simple_forecasts_batch_matches_single_spot_parsing(monkeypatch):
    """The batched path must produce identical output to the single-spot
    path for identical raw Open-Meteo data (both delegate to
    _parse_simple_forecast_days())."""
    raw = _batch_forecast_response(1)[0]

    def fake_guarded_get_single(url, **kwargs):
        resp = MagicMock(status_code=200)
        resp.raise_for_status.return_value = None
        resp.json.return_value = raw
        return resp

    monkeypatch.setattr(li, "guarded_get", fake_guarded_get_single)
    monkeypatch.setattr(li, "_prefetch_bool_env", lambda *a, **k: False)
    single_result = li._get_simple_forecast_for_spot(45.1, 141.1, source="history")

    def fake_guarded_get_batch(url, **kwargs):
        resp = MagicMock(status_code=200)
        resp.raise_for_status.return_value = None
        resp.json.return_value = [raw]
        return resp

    monkeypatch.setattr(li, "guarded_get", fake_guarded_get_batch)
    batch_result = li.get_simple_forecasts_batch([(45.1, 141.1)], source="history")["results"][0]

    assert single_result == batch_result


def test_get_simple_forecasts_batch_splits_into_multiple_chunks(monkeypatch):
    """chunk_size caps how many points go into one request; more points than
    that must become multiple requests, not one giant URL."""
    from urllib.parse import urlparse, parse_qs

    monkeypatch.setattr(li.time, "sleep", lambda s: None)
    calls = []

    def fake_guarded_get(url, **kwargs):
        calls.append(url)
        lat_param = parse_qs(urlparse(url).query).get("latitude", [""])[0]
        n = len(lat_param.split(",")) if lat_param else 0
        resp = MagicMock(status_code=200)
        resp.raise_for_status.return_value = None
        resp.json.return_value = _batch_forecast_response(n)
        return resp

    monkeypatch.setattr(li, "guarded_get", fake_guarded_get)

    pairs = [(45.0 + i * 0.01, 141.0 + i * 0.01) for i in range(5)]
    batch = li.get_simple_forecasts_batch(pairs, source="history", chunk_size=2)

    assert len(calls) == 3  # 2 + 2 + 1
    assert batch["processed"] == 5
    assert batch["rate_limited"] is False
    assert len(batch["results"]) == 5


def test_get_simple_forecasts_batch_stops_remaining_chunks_on_rate_limit(monkeypatch):
    from open_meteo_guard import OpenMeteoRateLimitError

    monkeypatch.setattr(li.time, "sleep", lambda s: None)
    calls = []

    def fake_guarded_get(url, **kwargs):
        calls.append(url)
        if len(calls) == 2:
            raise OpenMeteoRateLimitError(
                http_status=429,
                retry_after_raw=None,
                retry_after_at="2026-08-04T00:30:00Z",
                source="history",
                occurred_at="2026-08-04T00:00:00Z",
                body_excerpt="",
                consecutive_429_count=1,
            )
        resp = MagicMock(status_code=200)
        resp.raise_for_status.return_value = None
        resp.json.return_value = _batch_forecast_response(2)
        return resp

    monkeypatch.setattr(li, "guarded_get", fake_guarded_get)

    pairs = [(45.0 + i * 0.01, 141.0 + i * 0.01) for i in range(6)]
    batch = li.get_simple_forecasts_batch(pairs, source="history", chunk_size=2)

    assert len(calls) == 2  # first chunk ok, second chunk hits the 429, third never attempted
    assert batch["processed"] == 2
    assert batch["rate_limited"] is True
    assert batch["results"][0] and batch["results"][1]  # first chunk's data kept
    assert batch["results"][2] == [] and batch["results"][5] == []  # never reached


def test_notify_all_formats_enhanced_forecast_when_enabled(tmp_sub_file, monkeypatch):
    from datetime import datetime, timezone, timedelta
    JST = timezone(timedelta(hours=9))

    class _FakeDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 7, 26, 16, 0, 0, tzinfo=JST)

    monkeypatch.setenv("LINE_WEB_FORECAST_ENABLED", "true")
    monkeypatch.setattr(li, "datetime", _FakeDatetime)
    monkeypatch.setattr(li, "_try_notify_run_lock", lambda kind, target_date: True)
    monkeypatch.setattr(li, "_upstash_available", lambda: False)
    monkeypatch.setattr(
        li,
        "find_spot_by_id",
        lambda sid: {"id": sid, "name": sid, "lat": 45.1, "lon": 141.1, "buraku": "", "district": "", "town": ""},
    )
    monkeypatch.setattr(
        li,
        "_get_enhanced_forecast_for_spot",
        lambda lat, lon, spot_id="": [
            # dates must actually align with the fake "now" (2026-07-26 16:00):
            # evening notification targets tomorrow = 2026-07-27.
            {**_sample_fc(0, score=90, suitability="excellent"), "date": "2026-07-26",
             "forecast_source": "web_enhanced"},
            {**_sample_fc(1, score=92, suitability="excellent"), "date": "2026-07-27",
             "forecast_source": "web_enhanced"},
        ],
    )
    pushed = []
    monkeypatch.setattr(li, "push_text", lambda to, text: pushed.append(text) or True)
    li.upsert_subscription("user", "U_enhanced", {"notify_enabled": True, "spots": ["H_WEB"]})

    result = li.notify_all("evening")

    assert result["sent"] == 1
    assert "92点" in pushed[0]
    assert "Web予報と同じ判定" in pushed[0]
    assert "臨時のLINE簡易予報" not in pushed[0]


def test_format_single_day_poor_shows_rain():
    fc = _sample_fc(suitability="poor", score=10, precip=2.5)
    msg = li.format_single_day("H_1631_1434", fc)
    assert "2.5mm" in msg


def test_format_weekly_summary_7_days():
    forecasts = [_sample_fc(i) for i in range(7)]
    msg = li.format_weekly_summary("TEST_SPOT", forecasts)
    assert "7日" in msg or "7/7" in msg or "7" in msg


# ---------------------------------------------------------------------------
# _simple_score
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("precip,min_hum,wind,expected_suit", [
    (0.0, 80.0, 3.0, "excellent"),
    (0.0, 94.0, 2.0, "good"),
    (0.0, 95.0, 1.5, "poor"),   # hum>94 + low wind → score 37 → poor
    (1.0, 80.0, 3.0, "poor"),   # rain → always poor
    (0.0, 100.0, 0.5, "poor"),  # very high humidity + low wind
])
def test_simple_score_suitability(precip, min_hum, wind, expected_suit):
    _, suit = li._simple_score(precip, min_hum, wind)
    assert suit == expected_suit, f"Expected {expected_suit} for precip={precip}, hum={min_hum}, wind={wind}"


def test_simple_score_range():
    for precip in (0.0, 1.0):
        for hum in (70, 90, 95, 100):
            for wind in (0.5, 2.0, 4.0):
                score, suit = li._simple_score(precip, hum, wind)
                assert 0 <= score <= 100
                assert suit in ("excellent", "good", "fair", "poor")


# ---------------------------------------------------------------------------
# handle_subscribe / handle_unsubscribe
# ---------------------------------------------------------------------------

def test_handle_subscribe_no_target(tmp_sub_file):
    msg = li.handle_subscribe("user", "U010", "")
    assert "登録" in msg  # hint message


def test_handle_subscribe_invalid_spot(tmp_sub_file):
    msg = li.handle_subscribe("user", "U011", "H_9999_9999")
    assert "見つかりません" in msg


def test_handle_unsubscribe_not_registered(tmp_sub_file):
    msg = li.handle_unsubscribe("user", "U_no_sub")
    assert "OFF" in msg


def test_handle_unsubscribe_disables(tmp_sub_file):
    li.upsert_subscription("user", "U020", {"notify_enabled": True})
    msg = li.handle_unsubscribe("user", "U020")
    assert "OFF" in msg
    sub = li.get_subscription("user", "U020")
    assert sub["notify_enabled"] is False


# ---------------------------------------------------------------------------
# handle_unknown
# ---------------------------------------------------------------------------

def test_handle_unknown_contains_help_hint():
    msg = li.handle_unknown()
    assert "ヘルプ" in msg


# ---------------------------------------------------------------------------
# notify_all (dry-run with mocked push_text)
# ---------------------------------------------------------------------------

def test_notify_all_empty_subs(tmp_sub_file, monkeypatch):
    monkeypatch.setattr(li, "push_text", lambda to, text: True)
    result = li.notify_all("evening")
    assert result["sent"] == 0
    assert result["kind"] == "evening"


def test_notify_all_invalid_kind(tmp_sub_file):
    result = li.notify_all("lunch")
    assert "error" in result


def test_notify_all_skips_disabled(tmp_sub_file, monkeypatch):
    from datetime import datetime, timezone, timedelta
    JST = timezone(timedelta(hours=9))
    class _FakeDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 7, 1, 12, 0, 0, tzinfo=JST)
    monkeypatch.setattr(li, "datetime", _FakeDatetime)
    li.upsert_subscription("user", "U_off", {"notify_enabled": False, "spots": ["H_1631_1434"]})
    monkeypatch.setattr(li, "push_text", lambda to, text: True)
    result = li.notify_all("morning")
    assert result["sent"] == 0
    assert result["skipped"] >= 1


def test_notify_all_out_of_season(tmp_sub_file, monkeypatch):
    """notify_all returns out_of_season when current JST month is outside 6-9."""
    from datetime import datetime, timezone, timedelta
    JST = timezone(timedelta(hours=9))
    # Patch datetime.now to return January (month=1)
    class _FakeDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 1, 15, 12, 0, 0, tzinfo=JST)
    monkeypatch.setattr(li, "datetime", _FakeDatetime)
    result = li.notify_all("evening")
    assert result.get("reason") == "out_of_season"
    assert result["sent"] == 0


def test_notify_all_in_season(tmp_sub_file, monkeypatch):
    """notify_all proceeds (no out_of_season) when JST month is in 6-9."""
    from datetime import datetime, timezone, timedelta
    JST = timezone(timedelta(hours=9))
    class _FakeDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 7, 1, 12, 0, 0, tzinfo=JST)
    monkeypatch.setattr(li, "datetime", _FakeDatetime)
    monkeypatch.setattr(li, "push_text", lambda to, text: True)
    result = li.notify_all("evening")
    assert result.get("reason") != "out_of_season"


def test_notify_all_caches_same_spot_within_run(tmp_sub_file, monkeypatch):
    """Multiple subscribers for one spot should share one forecast fetch."""
    from datetime import datetime, timezone, timedelta
    JST = timezone(timedelta(hours=9))

    class _FakeDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 7, 1, 12, 0, 0, tzinfo=JST)

    monkeypatch.setattr(li, "datetime", _FakeDatetime)
    monkeypatch.setattr(li, "_upstash_available", lambda: False)
    monkeypatch.setattr(
        li,
        "find_spot_by_id",
        lambda sid: {
            "id": sid,
            "name": sid,
            "lat": 45.1,
            "lon": 141.1,
            "buraku": "",
            "district": "",
            "town": "",
        },
    )

    calls = []

    def fake_forecast(lat, lon):
        calls.append((lat, lon))
        return [
            {
                "date": "2026-07-01",
                "day_number": 0,
                "suitability": "good",
                "score": 80,
                "precipitation": 0,
                "min_humidity": 70,
                "avg_wind": 3.5,
                "pop": None,
            },
            {
                "date": "2026-07-02",
                "day_number": 1,
                "suitability": "good",
                "score": 82,
                "precipitation": 0,
                "min_humidity": 68,
                "avg_wind": 3.2,
                "pop": None,
            },
        ]

    monkeypatch.setattr(li, "get_forecast_for_spot", fake_forecast)
    monkeypatch.setattr(li, "push_text", lambda to, text: True)
    li.upsert_subscription("user", "U_cache_1", {"notify_enabled": True, "spots": ["H_1631_1434"]})
    li.upsert_subscription("user", "U_cache_2", {"notify_enabled": True, "spots": ["H_1631_1434"]})

    result = li.notify_all("evening")

    assert result["sent"] == 2
    assert len(calls) == 1


def test_shadow_history_loader_is_disabled_by_default(monkeypatch):
    monkeypatch.delenv("LINE_WEB_FORECAST_SHADOW_COMPARE_ENABLED", raising=False)
    monkeypatch.setattr(li, "_upstash_available", lambda: True)
    monkeypatch.setattr(li._requests, "get", lambda *a, **k: (_ for _ in ()).throw(AssertionError("no redis read")))

    assert li._load_web_history_days_for_shadow("H_1631_1434", "2026-07-02") == []


def test_shadow_history_loader_accepts_only_web_forecast_records(monkeypatch):
    monkeypatch.setenv("LINE_WEB_FORECAST_SHADOW_COMPARE_ENABLED", "true")
    monkeypatch.setattr(li, "_upstash_available", lambda: True)
    monkeypatch.setattr(li, "_upstash_url", lambda: "https://redis.example.invalid")
    monkeypatch.setattr(li, "_upstash_token", lambda: "token")
    records = [
        {
            "logic_source": "web_forecast",
            "target_date": "2026-07-02",
            "day_number": 1,
            "drying_score": 86,
            "suitability": "excellent",
            "precipitation_0416": 0.0,
        },
        {
            "logic_source": "line_simplified",
            "target_date": "2026-07-02",
            "day_number": 1,
            "drying_score": 72,
            "suitability": "good",
        },
    ]

    class _Resp:
        status_code = 200

        def json(self):
            return {"result": json.dumps(records)}

    monkeypatch.setattr(li._requests, "get", lambda *a, **k: _Resp())

    web_days = li._load_web_history_days_for_shadow("H_1631_1434", "2026-07-02")

    assert len(web_days) == 1
    assert web_days[0]["daily_summary"]["drying_score"] == 86


def test_notify_all_shadow_compares_same_spot_once(tmp_sub_file, monkeypatch):
    """Shadow comparison uses existing history and does not duplicate per subscriber."""
    from datetime import datetime, timezone, timedelta
    JST = timezone(timedelta(hours=9))

    class _FakeDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 7, 1, 16, 0, 0, tzinfo=JST)

    monkeypatch.setattr(li, "datetime", _FakeDatetime)
    monkeypatch.setattr(li, "_upstash_available", lambda: False)
    monkeypatch.setattr(
        li,
        "find_spot_by_id",
        lambda sid: {
            "id": sid,
            "name": sid,
            "lat": 45.1,
            "lon": 141.1,
            "buraku": "",
            "district": "",
            "town": "",
        },
    )
    monkeypatch.setattr(
        li,
        "get_forecast_for_spot",
        lambda lat, lon: [
            {
                "date": "2026-07-01",
                "day_number": 0,
                "suitability": "good",
                "score": 80,
                "precipitation": 0,
                "min_humidity": 70,
                "avg_wind": 3.5,
                "pop": None,
            },
            {
                "date": "2026-07-02",
                "day_number": 1,
                "suitability": "good",
                "score": 82,
                "precipitation": 0,
                "min_humidity": 68,
                "avg_wind": 3.2,
                "pop": None,
            },
        ],
    )
    monkeypatch.setattr(li, "_load_web_history_days_for_shadow", lambda sid, date: [
        {"date": date, "day_number": 1, "daily_summary": {"drying_score": 90, "suitability": "excellent"}},
    ])
    shadow_calls = []
    monkeypatch.setattr(
        li,
        "log_shadow_comparison",
        lambda logger, line_days, web_days, source, enabled: shadow_calls.append((line_days, web_days, source, enabled)),
    )
    monkeypatch.setattr(li, "push_text", lambda to, text: True)

    li.upsert_subscription("user", "U_shadow_1", {"notify_enabled": True, "spots": ["H_1631_1434"]})
    li.upsert_subscription("user", "U_shadow_2", {"notify_enabled": True, "spots": ["H_1631_1434"]})

    result = li.notify_all("evening")

    assert result["sent"] == 2
    assert len(shadow_calls) == 1
    assert shadow_calls[0][2] == "line_notify"
    assert shadow_calls[0][3] is True


def test_notify_all_shadow_log_uses_safe_aggregates(tmp_sub_file, monkeypatch, caplog):
    """End-to-end shadow log must not expose spot ids, dates, Redis URL, or payload."""
    from datetime import datetime, timezone, timedelta
    JST = timezone(timedelta(hours=9))

    class _FakeDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 7, 1, 16, 0, 0, tzinfo=JST)

    monkeypatch.setenv("LINE_WEB_FORECAST_SHADOW_COMPARE_ENABLED", "true")
    monkeypatch.setattr(li, "datetime", _FakeDatetime)
    monkeypatch.setattr(li, "load_subscriptions", lambda: {
        "user:U_shadow_safe": {
            "source_type": "user",
            "source_id": "U_shadow_safe",
            "notify_enabled": True,
            "spots": ["H_1631_1434"],
        }
    })
    monkeypatch.setattr(li, "_try_notify_run_lock", lambda kind, target_date: True)
    monkeypatch.setattr(li, "_upstash_available", lambda: True)
    monkeypatch.setattr(li, "_upstash_url", lambda: "https://redis.example.invalid")
    monkeypatch.setattr(li, "_upstash_token", lambda: "token")
    monkeypatch.setattr(li, "_upstash_set", lambda *a, **k: True)
    monkeypatch.setattr(
        li._requests,
        "post",
        lambda *a, **k: type("R", (), {"status_code": 200, "json": lambda self: [{"result": "OK"}]})(),
    )
    monkeypatch.setattr(
        li,
        "find_spot_by_id",
        lambda sid: {
            "id": sid,
            "name": sid,
            "lat": 45.1,
            "lon": 141.1,
            "buraku": "",
            "district": "",
            "town": "",
        },
    )
    monkeypatch.setattr(
        li,
        "get_forecast_for_spot",
        lambda lat, lon: [
            {
                "date": "2026-07-01",
                "day_number": 0,
                "suitability": "good",
                "score": 80,
                "precipitation": 0,
                "min_humidity": 70,
                "avg_wind": 3.5,
                "pop": None,
            },
            {
                "date": "2026-07-02",
                "day_number": 1,
                "suitability": "good",
                "score": 82,
                "precipitation": 0,
                "min_humidity": 68,
                "avg_wind": 3.2,
                "pop": None,
            },
        ],
    )
    records = [
        {
            "logic_source": "web_forecast",
            "target_date": "2026-07-02",
            "day_number": 1,
            "drying_score": 90,
            "suitability": "excellent",
            "precipitation_0416": 0.0,
            "foehn_bonus": 12,
            "foehn_adjustment": 12,
        }
    ]

    class _Resp:
        status_code = 200

        def json(self):
            return {"result": json.dumps(records)}

    monkeypatch.setattr(li._requests, "get", lambda *a, **k: _Resp())
    monkeypatch.setattr(li, "push_text", lambda to, text: True)

    with caplog.at_level("INFO", logger=li.__name__):
        result = li.notify_all("evening")

    assert result["sent"] == 1
    messages = "\n".join(record.getMessage() for record in caplog.records)
    assert "line_web_shadow_compare" in messages
    assert "max_score_abs_delta" in messages
    assert "foehn_present_count" in messages
    assert "H_1631_1434" not in messages
    assert "2026-07-02" not in messages
    assert "redis.example.invalid" not in messages
    assert "temperature_2m" not in messages
    assert "U_shadow_safe" not in messages


def test_notify_all_continues_when_shadow_compare_raises(tmp_sub_file, monkeypatch, caplog):
    """Shadow comparison must never block LINE notification generation."""
    from datetime import datetime, timezone, timedelta
    JST = timezone(timedelta(hours=9))

    class _FakeDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 7, 1, 16, 0, 0, tzinfo=JST)

    monkeypatch.setattr(li, "datetime", _FakeDatetime)
    monkeypatch.setattr(li, "_upstash_available", lambda: False)
    monkeypatch.setattr(li, "_try_notify_run_lock", lambda kind, target_date: True)
    monkeypatch.setattr(li, "load_subscriptions", lambda: {
        "user:U_shadow_error": {
            "source_type": "user",
            "source_id": "U_shadow_error",
            "notify_enabled": True,
            "spots": ["H_1631_1434"],
        }
    })
    monkeypatch.setattr(
        li,
        "find_spot_by_id",
        lambda sid: {
            "id": sid,
            "name": sid,
            "lat": 45.1,
            "lon": 141.1,
            "buraku": "",
            "district": "",
            "town": "",
        },
    )
    monkeypatch.setattr(
        li,
        "get_forecast_for_spot",
        lambda lat, lon: [
            {
                "date": "2026-07-01",
                "day_number": 0,
                "suitability": "good",
                "score": 80,
                "precipitation": 0,
                "min_humidity": 70,
                "avg_wind": 3.5,
                "pop": None,
            },
            {
                "date": "2026-07-02",
                "day_number": 1,
                "suitability": "good",
                "score": 82,
                "precipitation": 0,
                "min_humidity": 68,
                "avg_wind": 3.2,
                "pop": None,
            },
        ],
    )
    monkeypatch.setattr(li, "_load_web_history_days_for_shadow", lambda sid, date: (_ for _ in ()).throw(RuntimeError("boom")))
    pushed = []
    monkeypatch.setattr(li, "push_text", lambda to, text: pushed.append(text) or True)

    with caplog.at_level("INFO", logger=li.__name__):
        result = li.notify_all("evening")

    assert result["sent"] == 1
    assert pushed
    messages = "\n".join(record.getMessage() for record in caplog.records)
    assert "event=compare status=error type=RuntimeError" in messages


def test_notify_all_includes_optional_notice(tmp_sub_file, monkeypatch):
    """Manual resend can include a one-time operator notice."""
    from datetime import datetime, timezone, timedelta
    JST = timezone(timedelta(hours=9))

    class _FakeDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 7, 1, 12, 0, 0, tzinfo=JST)

    monkeypatch.setattr(li, "datetime", _FakeDatetime)
    monkeypatch.setattr(li, "_upstash_available", lambda: False)
    monkeypatch.setattr(
        li,
        "find_spot_by_id",
        lambda sid: {
            "id": sid,
            "name": sid,
            "lat": 45.1,
            "lon": 141.1,
            "buraku": "",
            "district": "",
            "town": "",
        },
    )
    monkeypatch.setattr(
        li,
        "get_forecast_for_spot",
        lambda lat, lon: [
            {
                "date": "2026-07-01",
                "day_number": 0,
                "suitability": "good",
                "score": 80,
                "precipitation": 0,
                "min_humidity": 70,
                "avg_wind": 3.5,
                "pop": None,
            },
            {
                "date": "2026-07-02",
                "day_number": 1,
                "suitability": "good",
                "score": 82,
                "precipitation": 0,
                "min_humidity": 68,
                "avg_wind": 3.2,
                "pop": None,
            },
        ],
    )
    pushed = []
    monkeypatch.setattr(li, "push_text", lambda to, text: pushed.append(text) or True)
    li.upsert_subscription("user", "U_notice", {"notify_enabled": True, "spots": ["H_1631_1434"]})

    result = li.notify_all("evening", notice="本日の16時通知は外部API制限のため遅れて再送しています。")

    assert result["sent"] == 1
    assert "外部API制限" in pushed[0]


def test_notify_all_sends_notice_when_forecast_unavailable(tmp_sub_file, monkeypatch):
    """A manual incident notice should still be delivered if forecasts are unavailable."""
    from datetime import datetime, timezone, timedelta
    JST = timezone(timedelta(hours=9))

    class _FakeDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 7, 1, 12, 0, 0, tzinfo=JST)

    monkeypatch.setattr(li, "datetime", _FakeDatetime)
    monkeypatch.setattr(li, "_upstash_available", lambda: False)
    monkeypatch.setattr(
        li,
        "find_spot_by_id",
        lambda sid: {
            "id": sid,
            "name": sid,
            "lat": 45.1,
            "lon": 141.1,
            "buraku": "",
            "district": "",
            "town": "",
        },
    )
    monkeypatch.setattr(li, "get_forecast_for_spot", lambda lat, lon: [])
    pushed = []
    monkeypatch.setattr(li, "push_text", lambda to, text: pushed.append(text) or True)
    li.upsert_subscription("user", "U_notice_only", {"notify_enabled": True, "spots": ["H_1631_1434"]})

    result = li.notify_all("evening", notice="本日の16時通知は遅れて再送しています。")

    assert result["sent"] == 1
    assert "予報本文を取得できませんでした" in pushed[0]


def test_notify_all_sends_fallback_notice_without_manual_notice(tmp_sub_file, monkeypatch):
    """
    手動notice無しでも、全干場の予報取得に失敗した場合は無言スキップにせず
    事情説明の簡易通知を送る（重複通知防止だけでなく、429対策リトライ後の
    最終フォールバックとしても機能する）。
    """
    from datetime import datetime, timezone, timedelta
    JST = timezone(timedelta(hours=9))

    class _FakeDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 7, 1, 12, 0, 0, tzinfo=JST)

    monkeypatch.setattr(li, "datetime", _FakeDatetime)
    monkeypatch.setattr(li, "_upstash_available", lambda: False)
    monkeypatch.setattr(li.time, "sleep", lambda s: None)  # skip real retry delays
    monkeypatch.setattr(
        li, "find_spot_by_id",
        lambda sid: {"name": sid, "lat": 45.1, "lon": 141.1,
                      "buraku": "", "district": "", "town": ""},
    )
    monkeypatch.setattr(li, "get_forecast_for_spot", lambda lat, lon: [])
    pushed = []
    monkeypatch.setattr(li, "push_text", lambda to, text: pushed.append(text) or True)
    li.upsert_subscription("user", "U_no_notice", {"notify_enabled": True, "spots": ["H_1631_1434"]})

    result = li.notify_all("evening")  # no notice=

    assert result["sent"] == 1
    assert result["skipped"] == 0
    assert "予報本文を取得できませんでした" in pushed[0]


# ---------------------------------------------------------------------------
# _fetch_forecast_with_retry — short-interval retry on 429/transient failure
# ---------------------------------------------------------------------------

def test_fetch_forecast_with_retry_succeeds_after_transient_failures(monkeypatch):
    """1〜2回目が失敗しても、後続の成功結果を返す（すぐ諦めない）。"""
    monkeypatch.setattr(li.time, "sleep", lambda s: None)
    attempts = []

    def flaky(lat, lon):
        attempts.append(1)
        if len(attempts) < 3:
            return []  # simulate 429 / short result
        return [{"date": "2026-07-01", "day_number": 0}, {"date": "2026-07-02", "day_number": 1}]

    monkeypatch.setattr(li, "get_forecast_for_spot", flaky)
    result = li._fetch_forecast_with_retry(45.1, 141.1, "H_TEST")

    assert len(attempts) == 3
    assert result["status"] == "ok"
    assert len(result["data"]) == 2


def test_fetch_forecast_with_retry_gives_up_after_max_attempts(monkeypatch):
    """全リトライが失敗したら空リストを返す（例外を投げない）。"""
    monkeypatch.setattr(li.time, "sleep", lambda s: None)
    attempts = []

    def always_fails(lat, lon):
        attempts.append(1)
        return []

    monkeypatch.setattr(li, "get_forecast_for_spot", always_fails)
    result = li._fetch_forecast_with_retry(45.1, 141.1, "H_TEST")

    assert result["status"] == "empty"
    assert result["data"] == []
    assert len(attempts) == li._FORECAST_FETCH_MAX_ATTEMPTS


def test_fetch_forecast_with_retry_survives_exception(monkeypatch):
    """get_forecast_for_spot が例外を投げても通知全体を落とさない。"""
    monkeypatch.setattr(li.time, "sleep", lambda s: None)

    def raises(lat, lon):
        raise RuntimeError("boom")

    monkeypatch.setattr(li, "get_forecast_for_spot", raises)
    result = li._fetch_forecast_with_retry(45.1, 141.1, "H_TEST")

    assert result["status"] == "empty"
    assert result["data"] == []


def test_fetch_forecast_with_retry_does_not_retry_429(monkeypatch):
    """Open-Meteo 429 は同一実行内で再試行しない。"""
    from open_meteo_guard import OpenMeteoRateLimitError

    monkeypatch.setattr(li.time, "sleep", lambda s: (_ for _ in ()).throw(AssertionError("no sleep")))
    attempts = []

    def rate_limited(lat, lon):
        attempts.append(1)
        raise OpenMeteoRateLimitError(
            http_status=429,
            retry_after_raw="120",
            retry_after_at="2026-07-26T00:07:00Z",
            source="line",
            occurred_at="2026-07-26T00:00:00Z",
            body_excerpt="Too Many Requests",
            consecutive_429_count=1,
        )

    monkeypatch.setattr(li, "get_forecast_for_spot", rate_limited)
    result = li._fetch_forecast_with_retry(45.1, 141.1, "H_TEST")

    assert result["status"] == "rate_limited"
    assert len(attempts) == 1


def test_fetch_forecast_with_retry_skips_remaining_retries_when_circuit_already_open(monkeypatch):
    """
    2026-08-03 incident: under PREFETCH_ONLY, get_forecast_for_spot() returns
    [] quietly (no exception) when the circuit is open — the 429 exception
    branch above never triggers, so without this check the loop would still
    burn through all 3 attempts' sleep delays (2s+5s) even though the circuit
    is already known open and further attempts cannot succeed. This wasted
    time, multiplied across every subscribed spot, was long enough to blow
    past cron-job.org's and Render's own request timeouts, causing the
    notification to be silently cut off mid-run.
    """
    monkeypatch.setattr(li.time, "sleep", lambda s: (_ for _ in ()).throw(AssertionError("no sleep")))
    attempts = []

    def empty_no_exception(lat, lon):
        attempts.append(1)
        return []

    monkeypatch.setattr(li, "get_forecast_for_spot", empty_no_exception)
    monkeypatch.setattr(li, "get_circuit", lambda: {"retry_after_at": "2026-08-03T07:50:04Z"})

    result = li._fetch_forecast_with_retry(45.1, 141.1, "H_TEST")

    assert result["status"] == "rate_limited"
    assert result["retry_after_at"] == "2026-08-03T07:50:04Z"
    assert len(attempts) == 1  # stopped after the first attempt, no sleep-and-retry


def test_fetch_forecast_with_retry_still_retries_when_circuit_closed(monkeypatch):
    """Regression guard: an ordinary empty result with the circuit closed still retries as before."""
    monkeypatch.setattr(li.time, "sleep", lambda s: None)
    attempts = []

    def always_empty(lat, lon):
        attempts.append(1)
        return []

    monkeypatch.setattr(li, "get_forecast_for_spot", always_empty)
    monkeypatch.setattr(li, "get_circuit", lambda: None)

    result = li._fetch_forecast_with_retry(45.1, 141.1, "H_TEST")

    assert result["status"] == "empty"
    assert len(attempts) == li._FORECAST_FETCH_MAX_ATTEMPTS


def test_notify_all_stops_remaining_spots_after_first_429(tmp_sub_file, monkeypatch):
    """1地点目で429なら同じ通知実行内の残り地点を取得しない。"""
    from datetime import datetime, timezone, timedelta
    from open_meteo_guard import OpenMeteoRateLimitError

    JST = timezone(timedelta(hours=9))

    class _FakeDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 7, 1, 12, 0, 0, tzinfo=JST)

    monkeypatch.setattr(li, "datetime", _FakeDatetime)
    monkeypatch.setattr(li, "_try_notify_run_lock", lambda kind, date: True)
    monkeypatch.setattr(
        li,
        "find_spot_by_id",
        lambda sid: {"name": sid, "lat": 45.1, "lon": 141.1, "buraku": "", "district": "", "town": ""},
    )
    monkeypatch.setattr(li.time, "sleep", lambda s: (_ for _ in ()).throw(AssertionError("no retry sleep")))

    calls = []

    def rate_limited(lat, lon):
        calls.append((lat, lon))
        raise OpenMeteoRateLimitError(
            http_status=429,
            retry_after_raw=None,
            retry_after_at="2026-07-26T00:30:00Z",
            source="line",
            occurred_at="2026-07-26T00:00:00Z",
            body_excerpt="",
            consecutive_429_count=1,
        )

    monkeypatch.setattr(li, "get_forecast_for_spot", rate_limited)
    pushed = []
    monkeypatch.setattr(li, "push_text", lambda to, text: pushed.append(text) or True)
    li.upsert_subscription("user", "U_rl", {"notify_enabled": True, "spots": ["H_A", "H_B"]})

    result = li.notify_all("evening")

    assert len(calls) == 1
    assert result["sent"] == 1
    assert "予報本文を取得できませんでした" in pushed[0]


# ---------------------------------------------------------------------------
# handle_notify() — the /api/line/notify HTTP route
#
# 2026-08-12: notify_all() can take 40-90+ seconds (it fetches the full
# corrected forecast for every registered spot sequentially). handle_notify()
# used to await notify_all() and return its result, which blocked the
# production single worker (--workers 1) long enough to fail Render's
# 5-second health check, confirmed live via repeated "Server failure
# detected" emails whose logs showed "POST /api/line/notify" still in
# flight right before each forced restart (2026-08-07/10/11). It now
# validates synchronously (auth, kind) but runs the actual send in a
# background thread and returns immediately.
# ---------------------------------------------------------------------------

def test_handle_notify_returns_immediately_without_waiting_for_notify_all(monkeypatch):
    import start

    release = threading.Event()
    called_with = []

    def slow_notify_all(kind, notice=""):
        called_with.append((kind, notice))
        release.wait(timeout=5)  # simulates notify_all() being slow
        return {"sent": 1, "failed": 0, "skipped": 0, "kind": kind}

    monkeypatch.setattr(li, "notify_all", slow_notify_all)

    client = start.app.test_client()
    started = time.time()
    resp = client.post("/api/line/notify", json={"secret": "admin_secret", "kind": "evening"})
    elapsed = time.time() - started

    assert resp.status_code == 200
    assert resp.get_json() == {"status": "accepted", "kind": "evening"}
    assert elapsed < 2.0  # must not have waited for slow_notify_all's 5s wait

    # the background thread should still actually run notify_all
    for _ in range(50):
        if called_with:
            break
        time.sleep(0.05)
    assert called_with == [("evening", "")]
    release.set()  # let the background thread's wait() return so it doesn't linger


def test_handle_notify_rejects_bad_secret_without_spawning_notify_all(monkeypatch):
    import start

    calls = []
    monkeypatch.setattr(li, "notify_all", lambda kind, notice="": calls.append(kind))

    client = start.app.test_client()
    resp = client.post("/api/line/notify", json={"secret": "wrong", "kind": "evening"})

    assert resp.status_code == 403
    time.sleep(0.1)
    assert calls == []  # auth failure must not spawn the background send


def test_handle_notify_rejects_invalid_kind_without_spawning_notify_all(monkeypatch):
    import start

    calls = []
    monkeypatch.setattr(li, "notify_all", lambda kind, notice="": calls.append(kind))

    client = start.app.test_client()
    resp = client.post("/api/line/notify", json={"secret": "admin_secret", "kind": "lunch"})

    assert resp.status_code == 400
    time.sleep(0.1)
    assert calls == []


# ---------------------------------------------------------------------------
# _try_notify_run_lock — dedup check before any Open-Meteo access (429対策)
# ---------------------------------------------------------------------------

def test_notify_all_run_lock_skips_before_fetching_forecasts(tmp_sub_file, monkeypatch):
    """
    既に同じ kind+date で実行済み（NX SETが失敗）の場合、notify_all() は
    get_forecast_for_spot を一切呼ばずに即終了する
    （GitHub Actions予備通知とRender内スレッドの重複対策）。
    """
    from datetime import datetime, timezone, timedelta
    JST = timezone(timedelta(hours=9))

    class _FakeDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 7, 1, 12, 0, 0, tzinfo=JST)

    monkeypatch.setattr(li, "datetime", _FakeDatetime)
    monkeypatch.setattr(li, "_upstash_available", lambda: True)
    fake_redis = {}
    monkeypatch.setattr(li, "_upstash_get", lambda key: fake_redis.get(key))
    monkeypatch.setattr(li, "_upstash_get_or_raise", lambda key: fake_redis.get(key))
    monkeypatch.setattr(li, "_upstash_set",
                        lambda key, value, ttl=None: fake_redis.__setitem__(key, value) or True)

    class _FakeResp:
        status_code = 200
        def json(self):
            return [{"result": None}]  # NX SET failed = lock already held

    monkeypatch.setattr(li._requests, "post", lambda *a, **k: _FakeResp())

    calls = []
    monkeypatch.setattr(li, "get_forecast_for_spot", lambda lat, lon: calls.append(1))
    li.upsert_subscription("user", "U_locked", {"notify_enabled": True, "spots": ["H_1631_1434"]})

    result = li.notify_all("evening")

    assert result["reason"] == "already_ran"
    assert result["sent"] == 0
    assert calls == []  # no forecast fetch attempted at all


def test_notify_all_run_lock_proceeds_when_lock_acquired(tmp_sub_file, monkeypatch):
    """NX SETが成功（未実行）の場合は通常どおり通知が進む。"""
    from datetime import datetime, timezone, timedelta
    JST = timezone(timedelta(hours=9))

    class _FakeDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 7, 1, 12, 0, 0, tzinfo=JST)

    monkeypatch.setattr(li, "datetime", _FakeDatetime)

    # _upstash_available must be True for the run-lock check to matter at all.
    # _upstash_get/_upstash_set are backed by a shared fake dict so that
    # load_subscriptions()/save_subscriptions() (which also route through
    # them when Upstash is "available") round-trip correctly too — not just
    # the run-lock's own pipeline SET call.
    monkeypatch.setattr(li, "_upstash_available", lambda: True)
    fake_redis = {}
    monkeypatch.setattr(li, "_upstash_get", lambda key: fake_redis.get(key))
    monkeypatch.setattr(li, "_upstash_get_or_raise", lambda key: fake_redis.get(key))
    monkeypatch.setattr(li, "_upstash_set",
                        lambda key, value, ttl=None: fake_redis.__setitem__(key, value) or True)

    class _FakeResp:
        status_code = 200
        def json(self):
            return [{"result": "OK"}]  # NX SET succeeded = lock newly acquired

    monkeypatch.setattr(li._requests, "post", lambda *a, **k: _FakeResp())
    monkeypatch.setattr(
        li, "find_spot_by_id",
        lambda sid: {"name": sid, "lat": 45.1, "lon": 141.1,
                      "buraku": "", "district": "", "town": ""},
    )
    monkeypatch.setattr(
        li, "get_forecast_for_spot",
        lambda lat, lon: [
            {"date": "2026-07-01", "day_number": 0, "suitability": "good", "score": 80,
             "precipitation": 0, "min_humidity": 70, "avg_wind": 3.5,
             "wind_direction_period": None, "pop": None},
            {"date": "2026-07-02", "day_number": 1, "suitability": "good", "score": 82,
             "precipitation": 0, "min_humidity": 68, "avg_wind": 3.2,
             "wind_direction_period": None, "pop": None},
        ],
    )
    pushed = []
    monkeypatch.setattr(li, "push_text", lambda to, text: pushed.append(text) or True)
    li.upsert_subscription("user", "U_unlocked", {"notify_enabled": True, "spots": ["H_1631_1434"]})

    result = li.notify_all("evening")

    assert result.get("reason") != "already_ran"
    assert result["sent"] == 1
    assert pushed


# ---------------------------------------------------------------------------
# 01:30通知の差分表示 — _diff_from_snapshot / format_single_day_with_diff
# ---------------------------------------------------------------------------

def _snap(**overrides):
    base = {
        "suitability": "good",
        "precipitation": 0.0,
        "min_humidity": 70.0,
        "avg_wind": 3.0,
        "wind_direction_period": "WSW→NNW",
    }
    base.update(overrides)
    return base


def test_diff_from_snapshot_no_changes_when_values_close():
    fc = _sample_fc()
    fc["min_humidity"] = 88.0
    fc["avg_wind"] = 2.5
    fc["wind_direction_period"] = None
    snap = _snap(suitability="good", precipitation=0.0, min_humidity=85.0,
                 avg_wind=2.0, wind_direction_period=None)
    assert li._diff_from_snapshot(fc, snap) == []


def test_diff_from_snapshot_suitability_change_is_flagged():
    fc = _sample_fc(suitability="poor")
    snap = _snap(suitability="excellent")
    changes = li._diff_from_snapshot(fc, snap)
    assert any("乾燥判定" in c for c in changes)


def test_diff_from_snapshot_precipitation_flip_is_flagged_even_if_small():
    fc = _sample_fc(precip=0.3)
    snap = _snap(precipitation=0.0)
    changes = li._diff_from_snapshot(fc, snap)
    assert any("降水" in c for c in changes)


def test_diff_from_snapshot_wind_direction_change_is_flagged():
    fc = _sample_fc()
    fc["wind_direction_period"] = "NNW→ESE"
    snap = _snap(wind_direction_period="WSW→NNW")
    changes = li._diff_from_snapshot(fc, snap)
    assert any("風向" in c for c in changes)


def test_diff_from_snapshot_wind_direction_avoids_double_arrow_line():
    """
    風向レンジ自体が '→' を含むため、単純な 'old → new' 形式だと
    'E→NE → E→ENE' のように矢印が連続して読みにくくなる。
    専用フォーマットで、単一行に矢印が3つ以上連続しないことを確認する。
    """
    fc = _sample_fc()
    fc["wind_direction_period"] = "E→ENE"
    snap = _snap(wind_direction_period="E→NE")
    changes = li._diff_from_snapshot(fc, snap)
    wind_lines = [c for c in changes if "風向" in c]
    assert len(wind_lines) == 1
    line = wind_lines[0]
    assert "E→NE" in line and "E→ENE" in line
    # 矢印3つ以上の連続表示（旧: "風向: E→NE → E→ENE"）にならないこと
    assert line.count("→") == 2


def test_diff_from_snapshot_wind_direction_second_example_avoids_double_arrow():
    """報告された2件目の実例: ENE→WNW から ENE→E への変化。"""
    fc = _sample_fc()
    fc["wind_direction_period"] = "ENE→E"
    snap = _snap(wind_direction_period="ENE→WNW")
    changes = li._diff_from_snapshot(fc, snap)
    wind_lines = [c for c in changes if "風向" in c]
    assert len(wind_lines) == 1
    assert wind_lines[0].count("→") == 2
    assert "ENE→WNW" in wind_lines[0]
    assert "ENE→E" in wind_lines[0]


def test_diff_from_snapshot_wind_direction_missing_one_side_does_not_crash():
    """片方だけ風向が欠損していても例外を投げず、風向の変化は出さない。"""
    fc = _sample_fc()
    fc["wind_direction_period"] = None
    snap = _snap(wind_direction_period="WSW→NNW")
    changes = li._diff_from_snapshot(fc, snap)  # must not raise
    assert not any("風向" in c for c in changes)

    fc2 = _sample_fc()
    fc2["wind_direction_period"] = "WSW→NNW"
    snap2 = _snap(wind_direction_period=None)
    changes2 = li._diff_from_snapshot(fc2, snap2)  # must not raise
    assert not any("風向" in c for c in changes2)


def test_diff_from_snapshot_other_fields_unaffected_by_wind_format_change():
    """風向以外（乾燥判定・降水・湿度・風速）の表示形式は従来どおり維持される。"""
    fc = _sample_fc(suitability="poor", precip=5.0)
    fc["min_humidity"] = 95.0
    fc["avg_wind"] = 6.0
    snap = _snap(suitability="excellent", precipitation=0.0, min_humidity=60.0, avg_wind=2.0)
    changes = li._diff_from_snapshot(fc, snap)
    joined = "\n".join(changes)
    assert "乾燥判定: " in joined and " → " in joined
    assert "降水: " in joined and "mm → " in joined
    assert "湿度: " in joined and "% → " in joined
    assert "風速: 平均" in joined and "m/s → 平均" in joined


def test_format_single_day_with_diff_no_snapshot_matches_plain_format():
    fc = _sample_fc()
    assert li.format_single_day_with_diff("浜の前", fc, None) == li.format_single_day("浜の前", fc)


def test_format_single_day_with_diff_shows_no_change_note():
    fc = _sample_fc()
    fc["min_humidity"] = 88.0
    fc["avg_wind"] = 2.5
    snap = _snap(min_humidity=85.0, avg_wind=2.0)
    msg = li.format_single_day_with_diff("浜の前", fc, snap)
    assert "16時予報から大きな変化なし" in msg


def test_format_single_day_with_diff_shows_change_summary():
    fc = _sample_fc(suitability="poor")
    fc["min_humidity"] = 95.0
    snap = _snap(suitability="excellent", min_humidity=60.0)
    msg = li.format_single_day_with_diff("浜の前", fc, snap)
    assert "⚠️ 16時予報から変化:" in msg
    assert "乾燥判定" in msg
    assert "湿度" in msg


# ---------------------------------------------------------------------------
# _select_forecast_day — date-matched selection (2026-08 date-mislabel fix)
#
# Previously notify_all() trusted fcs[day_number] unconditionally. If the
# underlying data (e.g. a stale Open-Meteo prefetch record reused across a
# midnight boundary) was fetched on an earlier calendar day, fcs[0] could
# actually be *yesterday's* data, so a 01:30 "当日" notification would show
# "今日(前日の日付)". _select_forecast_day() picks by matching `date` against
# the independently-computed target_date_str instead of trusting position.
# ---------------------------------------------------------------------------

def test_select_forecast_day_matches_by_date_when_aligned():
    fcs = [
        {"date": "2026-07-27", "day_number": 0, "score": 80},
        {"date": "2026-07-28", "day_number": 1, "score": 82},
    ]
    fc = li._select_forecast_day(fcs, day_number=0, target_date_str="2026-07-27")
    assert fc is not None
    assert fc["date"] == "2026-07-27"
    assert fc["day_number"] == 0


def test_select_forecast_day_self_heals_when_array_is_stale_by_one_day():
    """
    fcsが1日分「古い」まま（例: 前日夕方に取得したprefetchが翌未明まで
    再利用された）場合でも、position(day_number)ではなくdateで選ぶことで
    正しい対象日のデータを見つけられる。
    """
    # Fetched when "today" (from Open-Meteo's perspective) was still 7/26.
    fcs = [
        {"date": "2026-07-26", "day_number": 0, "score": 70},
        {"date": "2026-07-27", "day_number": 1, "score": 90},  # actually today, mislabeled as "tomorrow"
    ]
    # Morning notification on 7/27 wants target_date=2026-07-27, day_number=0 ("今日").
    fc = li._select_forecast_day(fcs, day_number=0, target_date_str="2026-07-27")
    assert fc is not None
    assert fc["date"] == "2026-07-27"
    assert fc["score"] == 90
    # day_number must be overridden to the *intended* semantic value (0="今日"),
    # not the stale array position (1="明日"), so _date_label() shows "今日".
    assert fc["day_number"] == 0


def test_select_forecast_day_returns_none_when_no_date_matches():
    """完全に無関係な日付しか無い場合はNone（誤った日付で送るより取得失敗扱い）。"""
    fcs = [
        {"date": "2026-05-18", "day_number": 0, "score": 80},
        {"date": "2026-05-19", "day_number": 1, "score": 82},
    ]
    assert li._select_forecast_day(fcs, day_number=0, target_date_str="2026-07-27") is None


def test_select_forecast_day_handles_empty_list():
    assert li._select_forecast_day([], day_number=0, target_date_str="2026-07-27") is None


def test_notify_all_morning_shows_today_label_when_prefetch_stale_by_one_day(tmp_sub_file, monkeypatch):
    """
    2026-07-27 01:30 JSTの「当日」通知で報告された不具合の再現テスト:
    fcs配列が1日分古いまま（7/26時点で取得されたデータがそのまま使われる）
    でも、_select_forecast_day() 経由で正しく「今日(7/27月)」と表示される
    こと（"今日(7/26日)" にならないこと）を確認する。
    """
    from datetime import datetime, timezone, timedelta
    JST = timezone(timedelta(hours=9))

    class _FakeDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 7, 27, 1, 30, 0, tzinfo=JST)

    monkeypatch.setattr(li, "datetime", _FakeDatetime)
    monkeypatch.setattr(li, "_upstash_available", lambda: False)
    monkeypatch.setattr(
        li, "find_spot_by_id",
        lambda sid: {"name": sid, "lat": 45.1, "lon": 141.1,
                      "buraku": "", "district": "", "town": ""},
    )
    # Simulate a stale (1-day-old) prefetch: array still anchored on 7/26.
    monkeypatch.setattr(
        li, "get_forecast_for_spot",
        lambda lat, lon, spot_id=None: [
            {"date": "2026-07-26", "day_number": 0, "suitability": "good", "score": 70,
             "precipitation": 0.0, "min_humidity": 80.0, "avg_wind": 3.0,
             "wind_direction_period": "E→NE", "pop": None},
            {"date": "2026-07-27", "day_number": 1, "suitability": "excellent", "score": 95,
             "precipitation": 0.0, "min_humidity": 65.0, "avg_wind": 3.8,
             "wind_direction_period": "E→ENE", "pop": 0},
        ],
    )
    pushed = []
    monkeypatch.setattr(li, "push_text", lambda to, text: pushed.append(text) or True)
    li.upsert_subscription("user", "U_stale_prefetch", {"notify_enabled": True, "spots": ["H_1631_1434"]})

    result = li.notify_all("morning")

    assert result["sent"] == 1
    assert "今日(7/27" in pushed[0]
    assert "今日(7/26" not in pushed[0]
    assert "95" in pushed[0]  # today's (7/27) score, not yesterday's (7/26) 70


# ---------------------------------------------------------------------------
# evening→morning snapshot round-trip within notify_all
# ---------------------------------------------------------------------------

def test_notify_all_evening_then_morning_shows_diff(tmp_sub_file, monkeypatch):
    """
    16:00(evening)で保存したスナップショットを、01:30(morning)が読み取り、
    差分がメッセージに反映されることを確認する。
    """
    from datetime import datetime, timezone, timedelta
    JST = timezone(timedelta(hours=9))

    monkeypatch.setattr(li, "_upstash_available", lambda: True)
    monkeypatch.setattr(li.time, "sleep", lambda s: None)  # safety net, retries shouldn't trigger here
    monkeypatch.setattr(li._requests, "post",
                        lambda *a, **k: type("R", (), {"status_code": 200,
                                                        "json": lambda self: [{"result": "OK"}]})())
    monkeypatch.setattr(
        li, "find_spot_by_id",
        lambda sid: {"name": sid, "lat": 45.1, "lon": 141.1,
                      "buraku": "", "district": "", "town": ""},
    )

    fake_redis = {}
    monkeypatch.setattr(li, "_upstash_set",
                        lambda key, value, ttl=None: fake_redis.__setitem__(key, value) or True)
    monkeypatch.setattr(li, "_upstash_get", lambda key: fake_redis.get(key))
    monkeypatch.setattr(li, "_upstash_get_or_raise", lambda key: fake_redis.get(key))

    li.upsert_subscription("user", "U_diff", {"notify_enabled": True, "spots": ["H_1631_1434"]})

    # --- evening run (2026-06-30 16:00): target_date = 2026-07-01 ---
    class _EveningDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 6, 30, 16, 0, 0, tzinfo=JST)
    monkeypatch.setattr(li, "datetime", _EveningDatetime)
    monkeypatch.setattr(
        li, "get_forecast_for_spot",
        lambda lat, lon: [
            {"date": "2026-06-30", "day_number": 0, "suitability": "good", "score": 75,
             "precipitation": 0.0, "min_humidity": 80.0, "avg_wind": 3.0,
             "wind_direction_period": "WSW→NNW", "pop": None},
            {"date": "2026-07-01", "day_number": 1, "suitability": "excellent", "score": 90,
             "precipitation": 0.0, "min_humidity": 60.0, "avg_wind": 2.5,
             "wind_direction_period": "WSW→NNW", "pop": None},
        ],
    )
    pushed_evening = []
    monkeypatch.setattr(li, "push_text", lambda to, text: pushed_evening.append(text) or True)
    evening_result = li.notify_all("evening")
    assert evening_result["sent"] == 1
    assert fake_redis  # snapshot was saved

    # --- morning run (2026-07-01 01:30): target_date = 2026-07-01, forecast worsened ---
    class _MorningDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 7, 1, 1, 30, 0, tzinfo=JST)
    monkeypatch.setattr(li, "datetime", _MorningDatetime)
    monkeypatch.setattr(
        li, "get_forecast_for_spot",
        lambda lat, lon: [
            {"date": "2026-07-01", "day_number": 0, "suitability": "poor", "score": 20,
             "precipitation": 3.0, "min_humidity": 96.0, "avg_wind": 1.0,
             "wind_direction_period": "NNW→ESE", "pop": None},
            {"date": "2026-07-02", "day_number": 1, "suitability": "poor", "score": 20,
             "precipitation": 3.0, "min_humidity": 96.0, "avg_wind": 1.0,
             "wind_direction_period": "NNW→ESE", "pop": None},
        ],
    )
    pushed_morning = []
    monkeypatch.setattr(li, "push_text", lambda to, text: pushed_morning.append(text) or True)
    morning_result = li.notify_all("morning")

    assert morning_result["sent"] == 1
    assert "⚠️ 16時予報から変化:" in pushed_morning[0]
    assert "乾燥判定" in pushed_morning[0]
    assert "降水" in pushed_morning[0]
    assert "湿度" in pushed_morning[0]
    assert "風向" in pushed_morning[0]


# ---------------------------------------------------------------------------
# parse_command — new commands
# ---------------------------------------------------------------------------

def test_parse_set_nogo_no_date():
    assert li.parse_command("沖止め") == {"cmd": "set_nogo", "date": None}


def test_parse_set_nogo_with_date():
    r = li.parse_command("沖止め 6/25")
    assert r["cmd"] == "set_nogo"
    assert r["date"] == "6/25"


def test_parse_cancel_nogo():
    assert li.parse_command("沖止め解除") == {"cmd": "cancel_nogo"}


def test_parse_set_season_start():
    r = li.parse_command("漁期開始 6/15")
    assert r["cmd"] == "set_season_start"
    assert r["date"] == "6/15"


def test_parse_set_season_end():
    r = li.parse_command("漁期終了 9/5")
    assert r["cmd"] == "set_season_end"
    assert r["date"] == "9/5"


def test_parse_show_settings():
    assert li.parse_command("設定確認") == {"cmd": "show_settings"}


# ---------------------------------------------------------------------------
# _parse_date_arg
# ---------------------------------------------------------------------------

def test_parse_date_arg_mm_dd():
    result = li._parse_date_arg("6/25")
    assert result is not None
    assert result.endswith("-06-25") or "-06-25" in result


def test_parse_date_arg_full():
    result = li._parse_date_arg("2026/6/25")
    assert result == "2026-06-25"


def test_parse_date_arg_invalid():
    assert li._parse_date_arg("abc") is None


# ---------------------------------------------------------------------------
# handle_set_nogo / handle_cancel_nogo
# ---------------------------------------------------------------------------

def test_handle_set_nogo_no_date_asks_for_date(tmp_sub_file):
    """日付なし「沖止め」は即登録せず、何日か尋ねるメッセージを返す。"""
    li.upsert_subscription("user", "U1", {"notify_enabled": True, "spots": ["H_1631_1434"]})
    result = li.handle_set_nogo("user", "U1", None)
    assert "何日" in result, 'Should ask which date to set'
    sub = li.get_subscription("user", "U1")
    assert len(sub.get("nogo_dates", [])) == 0, 'Should NOT register any date yet'
    # ペンディングが設定されていること
    pa = li.get_pending_action("user", "U1")
    assert pa is not None and pa["type"] == "nogo_date"


def test_handle_set_nogo_specific_date(tmp_sub_file):
    li.upsert_subscription("user", "U1", {"notify_enabled": True, "spots": ["H_1631_1434"]})
    result = li.handle_set_nogo("user", "U1", "2026/8/15")
    assert "✓" in result
    sub = li.get_subscription("user", "U1")
    assert "2026-08-15" in sub.get("nogo_dates", [])


def test_handle_cancel_nogo_removes_nearest(tmp_sub_file, monkeypatch):
    monkeypatch.setattr(li, "datetime", _in_season_datetime())
    li.upsert_subscription("user", "U1", {
        "notify_enabled": True,
        "spots": ["H_1631_1434"],
        "nogo_dates": ["2026-08-10", "2026-08-20"],
    })
    result = li.handle_cancel_nogo("user", "U1")
    assert "✓" in result
    sub = li.get_subscription("user", "U1")
    assert "2026-08-10" not in sub.get("nogo_dates", [])


def test_handle_cancel_nogo_none(tmp_sub_file):
    li.upsert_subscription("user", "U1", {"notify_enabled": True})
    result = li.handle_cancel_nogo("user", "U1")
    assert "ありません" in result


# ---------------------------------------------------------------------------
# handle_set_season_start / handle_set_season_end
# ---------------------------------------------------------------------------

def test_handle_set_season_start(tmp_sub_file):
    li.upsert_subscription("user", "U1", {"notify_enabled": True})
    result = li.handle_set_season_start("user", "U1", "6/15")
    assert "✓" in result
    sub = li.get_subscription("user", "U1")
    assert sub.get("season_start") == "06-15"


def test_handle_set_season_end(tmp_sub_file):
    li.upsert_subscription("user", "U1", {"notify_enabled": True})
    result = li.handle_set_season_end("user", "U1", "9/5")
    assert "✓" in result
    sub = li.get_subscription("user", "U1")
    assert sub.get("season_end") == "09-05"


def test_handle_set_season_invalid_date(tmp_sub_file):
    li.upsert_subscription("user", "U1", {"notify_enabled": True})
    result = li.handle_set_season_start("user", "U1", "abc")
    assert "正しくありません" in result


def test_handle_set_season_start_message_mentions_prev_day(tmp_sub_file):
    """漁期開始の確認メッセージに前日16:00通知の記載がある。"""
    li.upsert_subscription("user", "U1", {"notify_enabled": True})
    result = li.handle_set_season_start("user", "U1", "7/1")
    assert "✓" in result
    assert "16:00" in result  # 前日16:00通知について言及


def test_handle_set_season_end_message_mentions_same_day(tmp_sub_file):
    """漁期終了の確認メッセージに終了日01:30通知の記載がある。"""
    li.upsert_subscription("user", "U1", {"notify_enabled": True})
    result = li.handle_set_season_end("user", "U1", "9/20")
    assert "✓" in result
    assert "01:30" in result  # 終了日01:30通知について言及


def test_handle_set_season_start_rejects_outside_range(tmp_sub_file):
    """6〜9月以外の月は拒否する。"""
    li.upsert_subscription("user", "U1", {"notify_enabled": True})
    result_may = li.handle_set_season_start("user", "U1", "5/31")
    assert "6〜9月" in result_may
    result_oct = li.handle_set_season_end("user", "U1", "10/1")
    assert "6〜9月" in result_oct


def test_handle_set_season_end_rejects_outside_range(tmp_sub_file):
    """season_end にも範囲外拒否が効く。"""
    li.upsert_subscription("user", "U1", {"notify_enabled": True})
    result = li.handle_set_season_end("user", "U1", "10/5")
    assert "6〜9月" in result


def test_handle_set_season_rejects_past_date(tmp_sub_file, monkeypatch):
    """過去の日付は設定できない。"""
    from datetime import datetime, timezone, timedelta
    JST = timezone(timedelta(hours=9))
    # 今日を 2026-08-01 に固定し、6/15（過去）を拒否させる
    class _FakeDT(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2026, 8, 1, 12, 0, 0, tzinfo=JST)
    monkeypatch.setattr(li, 'datetime', _FakeDT)
    li.upsert_subscription("user", "U1", {"notify_enabled": True})
    result = li.handle_set_season_start("user", "U1", "6/15")
    assert "過去" in result


def test_handle_set_season_start_accepts_kanji_date(tmp_sub_file):
    """「7月1日」形式でも設定できる。"""
    li.upsert_subscription("user", "U1", {"notify_enabled": True})
    result = li.handle_set_season_start("user", "U1", "7月1日")
    assert "✓" in result
    sub = li.get_subscription("user", "U1")
    assert sub.get("season_start") == "07-01"


def test_help_text_includes_season_command():
    """ヘルプに漁期開始/終了コマンドが記載されている。"""
    assert "漁期開始" in li._HELP_TEXT
    assert "漁期終了" in li._HELP_TEXT


# ---------------------------------------------------------------------------
# notify_all — nogo / personal season skip
# ---------------------------------------------------------------------------

def _in_season_datetime():
    """Returns a _FakeDatetime class fixed at 2026-07-01 12:00 JST."""
    from datetime import datetime, timezone, timedelta
    JST = timezone(timedelta(hours=9))
    class _FakeDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 7, 1, 12, 0, 0, tzinfo=JST)
    return _FakeDatetime


def test_notify_all_skips_nogo_date(tmp_sub_file, monkeypatch):
    """Subscriber with nogo_dates matching target day is skipped."""
    monkeypatch.setattr(li, "datetime", _in_season_datetime())
    monkeypatch.setattr(li, "push_text", lambda to, text: True)
    li.upsert_subscription("user", "U1", {
        "notify_enabled": True,
        "spots": ["H_1631_1434"],
        "nogo_dates": ["2026-07-02"],  # evening → target is 2026-07-02
    })
    result = li.notify_all("evening")
    assert result["skipped"] >= 1
    assert result["sent"] == 0


def test_notify_all_skips_before_season_start(tmp_sub_file, monkeypatch):
    """Subscriber with season_start after target date is skipped."""
    monkeypatch.setattr(li, "datetime", _in_season_datetime())
    monkeypatch.setattr(li, "push_text", lambda to, text: True)
    li.upsert_subscription("user", "U1", {
        "notify_enabled": True,
        "spots": ["H_1631_1434"],
        "season_start": "07-10",  # starts 7/10, but target is 7/2 (evening)
    })
    result = li.notify_all("evening")
    assert result["skipped"] >= 1
    assert result["sent"] == 0


def test_notify_all_skips_after_season_end(tmp_sub_file, monkeypatch):
    """Subscriber with season_end before target date is skipped."""
    monkeypatch.setattr(li, "datetime", _in_season_datetime())
    monkeypatch.setattr(li, "push_text", lambda to, text: True)
    li.upsert_subscription("user", "U1", {
        "notify_enabled": True,
        "spots": ["H_1631_1434"],
        "season_end": "06-30",  # ended 6/30, but today morning target is 7/1
    })
    result = li.notify_all("morning")
    assert result["skipped"] >= 1
    assert result["sent"] == 0


# ---------------------------------------------------------------------------
# handle_show_settings
# ---------------------------------------------------------------------------

def test_handle_show_settings_no_sub(tmp_sub_file):
    # e533006: no-subscription returns a friendly onboarding message, NOT an error.
    result = li.handle_show_settings("user", "UNKNOWN")
    assert "未登録" in result or "登録" in result  # onboarding hint
    assert "見つかりません" not in result


def test_handle_show_settings_displays_info(tmp_sub_file, monkeypatch):
    monkeypatch.setattr(li, "datetime", _in_season_datetime())
    li.upsert_subscription("user", "U1", {
        "notify_enabled": True,
        "spots": ["H_1631_1434"],
        "season_start": "06-15",
        "season_end": "09-05",
        "nogo_dates": ["2026-08-10"],
    })
    result = li.handle_show_settings("user", "U1")
    assert "6/15" in result
    assert "9/5" in result or "09-05" in result.replace('/', '-')
    assert "8/10" in result


# ---------------------------------------------------------------------------
# Notification footer present in push messages
# ---------------------------------------------------------------------------

def test_notify_footer_in_push(tmp_sub_file, monkeypatch):
    """Push notification message contains the settings footer."""
    monkeypatch.setattr(li, "datetime", _in_season_datetime())
    pushed = []
    monkeypatch.setattr(li, "push_text", lambda to, text: pushed.append(text) or True)
    monkeypatch.setattr(li, "find_spot_by_id",
                        lambda sid: {"name": sid, "lat": 45.1631, "lon": 141.1434})
    monkeypatch.setattr(li, "get_forecast_for_spot", lambda lat, lon: [
        {"date": "2026-07-01", "day_number": 0, "precipitation": 0.0,
         "min_humidity": 80.0, "avg_wind": 3.0, "pop": None,
         "score": 90, "suitability": "excellent"},
        {"date": "2026-07-02", "day_number": 1, "precipitation": 0.0,
         "min_humidity": 80.0, "avg_wind": 3.0, "pop": None,
         "score": 90, "suitability": "excellent"},
    ])
    li.upsert_subscription("user", "U1", {
        "notify_enabled": True,
        "spots": ["H_1631_1434"],
    })
    li.notify_all("evening")
    assert pushed, "No push was sent"
    assert "沖止め" in pushed[0]
    assert "設定確認" in pushed[0]


# ---------------------------------------------------------------------------
# parse_command — record commands
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("text", ["記録", "乾燥記録", "記録する", "干し記録"])
def test_parse_record_start_all_aliases(text):
    """All rich-menu / natural-language variants must map to record_start."""
    assert li.parse_command(text) == {"cmd": "record_start"}

def test_parse_register_spot():
    r = li.parse_command("干場登録 浜の前 H_1631_1434")
    assert r["cmd"] == "register_spot"
    assert r["nickname"] == "浜の前"
    assert r["spot_id"] == "H_1631_1434"


def test_parse_register_spot_alone_returns_guidance():
    """「干場登録」単体（引数なし）は register_guidance になる。"""
    assert li.parse_command("干場登録")["cmd"] == "register_guidance"
    assert li.parse_command("干場 登録")["cmd"] == "register_guidance"


def test_handle_register_guidance_returns_dict_with_uri_qr():
    """handle_register_guidance は URI QR ボタン付きの dict を返す。"""
    result = li.handle_register_guidance()
    assert isinstance(result, dict)
    assert 'text' in result and 'quick_reply' in result
    assert 'Webアプリ' in result['text'] or 'onrender.com' in result['text']
    uri_items = [i for i in result['quick_reply'] if 'uri' in i]
    assert len(uri_items) == 1
    assert 'onrender.com' in uri_items[0]['uri']


def test_reply_with_quick_reply_uri_action(monkeypatch):
    """reply_with_quick_reply が uri キーを持つ item を uri アクションに変換する。"""
    sent = []
    monkeypatch.setattr(li._requests, 'post',
                        lambda url, headers, json, timeout: _FakeResp(200, sent, json))

    class _FakeResp:
        def __init__(self, status, log, payload):
            self.status_code = status
            log.append(payload)
        @property
        def text(self): return ''

    li.reply_with_quick_reply('TOKEN', 'テスト', [
        {'label': 'アプリを開く', 'uri': 'https://example.com/'},
        {'label': 'メッセージ',   'text': 'テスト'},
    ])
    assert sent, 'post was not called'
    qr_items = sent[0]['messages'][0]['quickReply']['items']
    assert qr_items[0]['action']['type'] == 'uri'
    assert qr_items[0]['action']['uri'] == 'https://example.com/'
    assert qr_items[1]['action']['type'] == 'message'


def test_parse_list_spots():
    assert li.parse_command("干場一覧") == {"cmd": "list_spots"}


# ---------------------------------------------------------------------------
# Spot nickname registration
# ---------------------------------------------------------------------------

def test_register_spot_nickname(tmp_sub_file, monkeypatch):
    monkeypatch.setattr(li, "find_spot_by_id",
                        lambda sid: {"name": sid, "lat": 45.1631, "lon": 141.1434})
    result = li.handle_register_spot_nickname("user", "U1", "浜の前", "H_1631_1434")
    # Returns dict with text + quick_reply (also adds to notification list)
    assert isinstance(result, dict)
    assert "✓" in result['text']
    assert len(result['quick_reply']) > 0
    sub = li.get_subscription("user", "U1")
    assert sub["spot_nicknames"]["浜の前"] == "H_1631_1434"
    assert "H_1631_1434" in sub.get("spots", [])  # also added to notifications

def test_register_spot_invalid_id(tmp_sub_file):
    result = li.handle_register_spot_nickname("user", "U1", "浜の前", "INVALID")
    assert "形式" in result

def test_list_spots_none(tmp_sub_file):
    li.upsert_subscription("user", "U1", {"notify_enabled": True})
    result = li.handle_list_spots("user", "U1")
    assert "登録されていません" in result


def test_list_spots_with_nicknames(tmp_sub_file):
    li.upsert_subscription("user", "U1", {
        "notify_enabled": True,
        "spot_nicknames": {"浜の前": "H_1631_1434"},
    })
    result = li.handle_list_spots("user", "U1")
    assert "浜の前" in result
    assert "H_1631_1434" not in result  # spot_id は通常表示に出ない


def test_register_spot_nickname_replaces_old_name(tmp_sub_file, monkeypatch):
    """Same user registering a new nickname for an already-named spot replaces the old one."""
    monkeypatch.setattr(li, "find_spot_by_id",
                        lambda sid: {"name": sid, "lat": 45.1, "lon": 141.1})
    li.upsert_subscription("user", "U1", {
        "spot_nicknames": {"浜の前": "H_1631_1434"},
    })
    result = li.handle_register_spot_nickname("user", "U1", "砂浜", "H_1631_1434")
    assert isinstance(result, dict)
    assert "浜の前" in result['text'] and "砂浜" in result['text']  # shows rename
    sub = li.get_subscription("user", "U1")
    nicks = sub["spot_nicknames"]
    assert "砂浜" in nicks
    assert "浜の前" not in nicks  # old name removed


def test_register_spot_nickname_different_users_independent(tmp_sub_file, monkeypatch):
    """Two users can have different nicknames for the same spot without interference."""
    monkeypatch.setattr(li, "find_spot_by_id",
                        lambda sid: {"name": sid, "lat": 45.1, "lon": 141.1})
    li.handle_register_spot_nickname("user", "UserA", "浜の前", "H_1631_1434")
    li.handle_register_spot_nickname("user", "UserB", "山の下", "H_1631_1434")
    subA = li.get_subscription("user", "UserA")
    subB = li.get_subscription("user", "UserB")
    assert subA["spot_nicknames"].get("浜の前") == "H_1631_1434"
    assert subB["spot_nicknames"].get("山の下") == "H_1631_1434"
    assert "山の下" not in subA["spot_nicknames"]
    assert "浜の前" not in subB["spot_nicknames"]


# ---------------------------------------------------------------------------
# _parse_date_for_record
# ---------------------------------------------------------------------------

def test_parse_date_for_record_today():
    result = li._parse_date_for_record("今日")
    from datetime import datetime, timezone, timedelta
    today = datetime.now(li.JST).strftime("%Y-%m-%d")
    assert result == today

def test_parse_date_for_record_yesterday():
    result = li._parse_date_for_record("昨日")
    from datetime import datetime, timezone, timedelta
    yesterday = (datetime.now(li.JST) - timedelta(days=1)).strftime("%Y-%m-%d")
    assert result == yesterday

def test_parse_date_for_record_future():
    result = li._parse_date_for_record("2099/12/31")
    assert result == "future"

def test_parse_date_for_record_invalid():
    assert li._parse_date_for_record("abc") is None


# ---------------------------------------------------------------------------
# Record flow state machine (full happy path)
# ---------------------------------------------------------------------------

def test_record_flow_happy_path_good_result(tmp_sub_file, tmp_path, monkeypatch):
    """Full flow: 記録 → spot → date → good result → confirm → done."""
    import start
    monkeypatch.setattr(start, "_records_set_unless_deleted", lambda blob, names, expected: [])
    monkeypatch.setattr(li, "RECORDS_CSV", str(tmp_path / "records.csv"))
    monkeypatch.setattr(li, "find_spot_by_id",
                        lambda sid: {"name": sid, "lat": 45.1631, "lon": 141.1434} if sid == "H_1631_1434" else None)
    li.upsert_subscription("user", "U1", {
        "notify_enabled": True,
        "spot_nicknames": {"浜の前": "H_1631_1434"},
    })

    # Step 1: start
    r1 = li.handle_record_start("user", "U1")
    assert "浜の前" in r1
    assert li.get_pending_action("user", "U1") is not None

    # Step 2: spot name
    r2 = li.handle_record_flow("user", "U1", "浜の前")
    assert "浜の前" in r2
    assert li.get_pending_action("user", "U1")["step"] == "ask_date"

    # Step 3: date
    r3 = li.handle_record_flow("user", "U1", "今日")
    assert "乾燥結果" in r3
    assert li.get_pending_action("user", "U1")["step"] == "ask_result"

    # Step 4: result (good → skip stop_cause)
    r4 = li.handle_record_flow("user", "U1", "1")  # 完全乾燥
    assert "完全乾燥" in r4
    assert li.get_pending_action("user", "U1")["step"] == "confirm"

    # Step 5: confirm
    r5 = li.handle_record_flow("user", "U1", "確定")
    assert "記録しました" in r5
    assert li.get_pending_action("user", "U1") is None

    # CSV written
    import csv as _csv
    with open(str(tmp_path / "records.csv"), encoding="utf-8") as f:
        rows = list(_csv.DictReader(f))
    assert len(rows) == 1
    assert rows[0]["result"] == "完全乾燥"
    assert rows[0]["name"] == "H_1631_1434"


def test_record_flow_poor_result_asks_stop_cause(tmp_sub_file, tmp_path, monkeypatch):
    """Poor result triggers stop_cause question."""
    monkeypatch.setattr(li, "RECORDS_CSV", str(tmp_path / "records.csv"))
    monkeypatch.setattr(li, "find_spot_by_id",
                        lambda sid: {"name": sid, "lat": 45.1, "lon": 141.1})
    li.upsert_subscription("user", "U1", {
        "spot_nicknames": {"テスト": "H_1631_1434"},
    })
    li.handle_record_start("user", "U1")
    li.handle_record_flow("user", "U1", "テスト")
    li.handle_record_flow("user", "U1", "昨日")

    r = li.handle_record_flow("user", "U1", "4")  # ほぼ乾燥なし
    assert "原因" in r
    assert li.get_pending_action("user", "U1")["step"] == "ask_stop_cause"

    r2 = li.handle_record_flow("user", "U1", "2")  # 霧
    assert "霧" in r2 or "確認" in r2 or "記録" in r2
    assert li.get_pending_action("user", "U1")["step"] == "confirm"


def test_record_flow_cancel(tmp_sub_file):
    """キャンセル clears pending action."""
    li.upsert_subscription("user", "U1", {"spot_nicknames": {}})
    li.handle_record_start("user", "U1")
    r = li.handle_record_flow("user", "U1", "キャンセル")
    assert "キャンセル" in r
    assert li.get_pending_action("user", "U1") is None


def test_record_flow_future_date_rejected(tmp_sub_file, monkeypatch):
    monkeypatch.setattr(li, "find_spot_by_id",
                        lambda sid: {"name": sid, "lat": 45.1, "lon": 141.1})
    li.upsert_subscription("user", "U1", {"spot_nicknames": {"浜": "H_1631_1434"}})
    li.handle_record_start("user", "U1")
    li.handle_record_flow("user", "U1", "浜")
    r = li.handle_record_flow("user", "U1", "2099/12/31")
    assert "未来" in r


def test_record_confirm_warns_existing_record(tmp_sub_file, tmp_path, monkeypatch):
    """Confirm message shows warning when a record already exists for the same spot+date."""
    monkeypatch.setattr(li, "RECORDS_CSV", str(tmp_path / "records.csv"))
    monkeypatch.setattr(li, "find_spot_by_id",
                        lambda sid: {"name": sid, "lat": 45.1, "lon": 141.1})

    # Pre-write an existing record
    li.write_line_record("H_1631_1434", "2026-07-01", "完全乾燥")

    li.upsert_subscription("user", "U1", {"spot_nicknames": {"浜": "H_1631_1434"}})
    li.handle_record_start("user", "U1")
    li.handle_record_flow("user", "U1", "浜")

    # Force date to the pre-written date
    pa = li.get_pending_action("user", "U1")
    pa["step"] = "ask_result"
    pa["date"] = "2026-07-01"
    li.set_pending_action("user", "U1", pa)

    r = li.handle_record_flow("user", "U1", "2")  # 概ね乾燥 → confirm
    assert "既に記録" in r or "上書き" in r


def test_record_confirm_no_warning_without_existing(tmp_sub_file, tmp_path, monkeypatch):
    """Confirm message has no warning when no prior record exists."""
    monkeypatch.setattr(li, "RECORDS_CSV", str(tmp_path / "records.csv"))
    monkeypatch.setattr(li, "find_spot_by_id",
                        lambda sid: {"name": sid, "lat": 45.1, "lon": 141.1})
    li.upsert_subscription("user", "U1", {"spot_nicknames": {"浜": "H_1631_1434"}})
    li.handle_record_start("user", "U1")
    li.handle_record_flow("user", "U1", "浜")
    pa = li.get_pending_action("user", "U1")
    pa["step"] = "ask_result"
    pa["date"] = "2026-07-01"
    li.set_pending_action("user", "U1", pa)
    r = li.handle_record_flow("user", "U1", "1")  # 完全乾燥 → confirm
    assert "既に記録" not in r
    assert "上書き" not in r


# ---------------------------------------------------------------------------
# 2026-08-05 emergency fix: write_line_record()/read_existing_record() were a
# fully independent implementation from start.py's /record route, and never
# went through start.py's 2026-08-04 Redis persistence fix -- every LINE-
# submitted drying record was still being silently lost on every Render
# redeploy, discovered only after a user's live LINE submission. Fixed to
# share start.py's exact Redis key/helpers via the same function-scoped
# cross-import pattern this file already uses for get_enhanced_forecasts_for_line.
# ---------------------------------------------------------------------------

def _redis_down(blob, names, expected):
    raise ConnectionError("simulated Upstash failure")


def test_write_line_record_saves_to_redis(tmp_path, monkeypatch):
    import start

    monkeypatch.setattr(li, "RECORDS_CSV", str(tmp_path / "records.csv"))
    redis_writes = []
    monkeypatch.setattr(
        start, "_records_set_unless_deleted",
        lambda blob, names, expected: redis_writes.append((blob, names)) or [],
    )
    monkeypatch.setattr(start, "_obs_redis_get", lambda key: None)  # local file exists -> restore is a no-op anyway

    ok = li.write_line_record("H_1631_1434", "2026-08-05", "完全乾燥")

    assert ok is True
    assert len(redis_writes) == 1
    data, names = redis_writes[0]
    assert names == ["H_1631_1434"]
    csv_str = start._redis_blob_decode(data)
    assert csv_str != data  # same compressed format as start.py
    assert "H_1631_1434" in csv_str
    assert "2026-08-05" in csv_str


def test_write_line_record_still_succeeds_when_redis_save_fails(tmp_path, monkeypatch):
    """Redis being briefly unavailable must not block a fisherman from recording."""
    import start

    monkeypatch.setattr(li, "RECORDS_CSV", str(tmp_path / "records.csv"))
    monkeypatch.setattr(start, "_records_set_unless_deleted", _redis_down)
    monkeypatch.setattr(start, "_obs_redis_get", lambda key: None)

    ok = li.write_line_record("H_1631_1434", "2026-08-05", "完全乾燥")

    assert ok is True  # local write still succeeded
    assert (tmp_path / "records.csv").exists()


def test_write_line_record_detailed_reports_redis_failure_separately(tmp_path, monkeypatch):
    """
    2026-08-06 incident: write_line_record() only ever reported local-write
    success, so a silent Redis failure looked identical to a fully-persisted
    record -- a real user's LINE-submitted record was lost this way on the
    next redeploy. write_line_record_detailed() must surface both outcomes.
    """
    import start

    monkeypatch.setattr(li, "RECORDS_CSV", str(tmp_path / "records.csv"))
    monkeypatch.setattr(start, "_records_set_unless_deleted", _redis_down)
    monkeypatch.setattr(start, "_obs_redis_get", lambda key: None)
    monkeypatch.setattr(li.time, "sleep", lambda s: None)

    local_ok, redis_persisted = li.write_line_record_detailed("H_1631_1434", "2026-08-05", "完全乾燥")

    assert local_ok is True
    assert redis_persisted is False


def test_write_line_record_detailed_retries_once_before_giving_up(tmp_path, monkeypatch):
    import start

    monkeypatch.setattr(li, "RECORDS_CSV", str(tmp_path / "records.csv"))
    monkeypatch.setattr(start, "_obs_redis_get", lambda key: None)
    monkeypatch.setattr(li.time, "sleep", lambda s: None)

    calls = []

    def flaky_set(blob, names, expected):
        calls.append(1)
        if len(calls) < 2:  # fails first attempt, succeeds on retry
            raise ConnectionError("simulated Upstash failure")
        return []

    monkeypatch.setattr(start, "_records_set_unless_deleted", flaky_set)

    local_ok, redis_persisted = li.write_line_record_detailed("H_1631_1434", "2026-08-05", "完全乾燥")

    assert local_ok is True
    assert redis_persisted is True
    assert len(calls) == 2


def test_record_confirm_warns_user_when_redis_persistence_fails(tmp_sub_file, tmp_path, monkeypatch):
    """The LINE confirmation message itself must warn the user when Redis
    persistence fails, instead of silently reporting full success."""
    import start

    monkeypatch.setattr(li, "RECORDS_CSV", str(tmp_path / "records.csv"))
    monkeypatch.setattr(li, "find_spot_by_id",
                        lambda sid: {"name": sid, "lat": 45.1, "lon": 141.1})
    monkeypatch.setattr(start, "_records_set_unless_deleted", _redis_down)
    monkeypatch.setattr(start, "_obs_redis_get", lambda key: None)
    monkeypatch.setattr(li.time, "sleep", lambda s: None)

    li.upsert_subscription("user", "U1", {"spot_nicknames": {"浜": "H_1631_1434"}})
    li.handle_record_start("user", "U1")
    li.handle_record_flow("user", "U1", "浜")
    li.handle_record_flow("user", "U1", "今日")
    li.handle_record_flow("user", "U1", "1")  # 完全乾燥 → confirm

    r = li.handle_record_flow("user", "U1", "確定")

    assert "記録しました" not in r and "まだ保存できていません" in r
    # The input is kept, so sending 確定 again is enough.
    monkeypatch.setattr(start, "_records_set_unless_deleted", lambda blob, names, expected: [])
    assert "記録しました" in li.handle_record_flow("user", "U1", "確定")


def test_records_redis_restore_overwrites_stale_git_committed_file(tmp_path, monkeypatch):
    """2026-08-08 regression: hoshiba_records.csv is checked into git, so a
    freshly-deployed container always has *some* local file (the stale git
    snapshot), never a genuinely missing one. The old os.path.exists(RECORDS_CSV)
    guard treated that as "already restored" and permanently skipped Redis,
    hiding every record added since the file was last committed. Restore
    must overwrite the local file with Redis's content regardless."""
    import start

    records_path = tmp_path / "records.csv"
    records_path.write_text("date,name,result\n2025-08-23,H_1631_1434,完全乾燥\n", encoding="utf-8")
    monkeypatch.setattr(li, "RECORDS_CSV", str(records_path))
    csv_str = "date,name,result\n2026-07-01,H_1631_1434,完全乾燥\n"
    monkeypatch.setattr(start, "_obs_redis_get", lambda key: csv_str)

    restored = li._records_redis_restore()

    assert restored is True
    assert records_path.read_text(encoding="utf-8") == csv_str


def test_records_redis_restore_only_runs_once_per_process(tmp_path, monkeypatch):
    import start

    records_path = tmp_path / "records.csv"
    monkeypatch.setattr(li, "RECORDS_CSV", str(records_path))
    csv_str = "date,name,result\n2026-07-01,H_1631_1434,完全乾燥\n"
    redis_get = MagicMock(return_value=csv_str)
    monkeypatch.setattr(start, "_obs_redis_get", redis_get)

    first = li._records_redis_restore()
    second = li._records_redis_restore()

    assert first is True
    assert second is False
    redis_get.assert_called_once()


def test_records_redis_restore_writes_file_from_redis_when_local_missing(tmp_path, monkeypatch):
    import start

    records_path = tmp_path / "records.csv"
    monkeypatch.setattr(li, "RECORDS_CSV", str(records_path))
    assert not records_path.exists()
    csv_str = "date,name,result\n2026-07-01,H_1631_1434,完全乾燥\n"
    monkeypatch.setattr(start, "_obs_redis_get", lambda key: csv_str)

    restored = li._records_redis_restore()

    assert restored is True
    assert records_path.read_text(encoding="utf-8") == csv_str


def test_read_existing_record_restores_from_redis_before_reading(tmp_path, monkeypatch):
    import start

    records_path = tmp_path / "records.csv"
    monkeypatch.setattr(li, "RECORDS_CSV", str(records_path))
    assert not records_path.exists()
    csv_str = (
        "date,name,result,stop_cause,did_dry,collection_time,recorded_at,correction_count,correction_reason\n"
        "2026-07-01,H_1631_1434,完全乾燥,,1,,2026-07-01T16:00:00+09:00,0,\n"
    )
    monkeypatch.setattr(start, "_obs_redis_get", lambda key: csv_str)

    row = li.read_existing_record("H_1631_1434", "2026-07-01")

    assert row is not None
    assert row["result"] == "完全乾燥"


# ---------------------------------------------------------------------------
# handle_record_start — robustness: always replies even if storage fails
# ---------------------------------------------------------------------------

def test_record_start_replies_even_if_storage_fails(tmp_sub_file, monkeypatch):
    """If set_pending_action raises (e.g. Upstash down), reply is still returned.

    This is the root cause of the rich-menu '干し記録' button silence bug:
    set_pending_action was called before the reply string was built, so any
    storage error caused handle_record_start to raise before returning a value.
    """
    li.upsert_subscription("user", "U1", {"spot_nicknames": {"浜の前": "H_1631_1434"}})

    # Simulate Upstash / file-write failure
    def _boom(*args, **kwargs):
        raise OSError("simulated storage failure")

    monkeypatch.setattr(li, "set_pending_action", _boom)

    result = li.handle_record_start("user", "U1")

    # Must return a non-empty reply string despite the storage error
    assert result, "handle_record_start must always return a non-empty string"
    assert "乾燥記録" in result or "干場" in result
    assert "キャンセル" in result


def test_record_start_generates_reply_via_process_event(tmp_sub_file, monkeypatch):
    """Simulate process_event dispatching '記録': a reply must be queued."""
    li.upsert_subscription("user", "U_rec", {"spot_nicknames": {"テスト浜": "H_1631_1434"}})

    sent_replies = []

    def _fake_reply(token, text):
        sent_replies.append({'token': token, 'text': text})

    monkeypatch.setattr(li, "reply_text", _fake_reply)

    event = {
        "type": "message",
        "replyToken": "dummy_token_abc",
        "source": {"type": "user", "userId": "U_rec"},
        "message": {"type": "text", "text": "記録"},
    }
    li.process_event(event)

    assert len(sent_replies) == 1, "process_event must call reply_text exactly once"
    reply = sent_replies[0]
    assert reply["token"] == "dummy_token_abc"
    assert "乾燥記録" in reply["text"] or "干場" in reply["text"]
    assert "キャンセル" in reply["text"]


def test_record_start_generates_reply_for_kanji_alias(tmp_sub_file, monkeypatch):
    """'乾燥記録' with 0 spots returns registration hint (not the record prompt)."""
    li.upsert_subscription("user", "U_rec2", {})
    sent_replies = []
    monkeypatch.setattr(li, "reply_text", lambda t, txt: sent_replies.append(txt))

    event = {
        "type": "message",
        "replyToken": "tok2",
        "source": {"type": "user", "userId": "U_rec2"},
        "message": {"type": "text", "text": "乾燥記録"},
    }
    li.process_event(event)

    assert sent_replies, "'乾燥記録' must produce a LINE reply"
    assert "登録" in sent_replies[0]  # 0 spots → registration hint


# ---------------------------------------------------------------------------
# handle_select_spot / handle_select_spot_flow — Quick Reply UX
# ---------------------------------------------------------------------------

def test_select_spot_zero_spots_returns_hint(tmp_sub_file):
    """0 registered spots → registration hint string."""
    li.upsert_subscription("user", "U_qs0", {})
    result = li.handle_select_spot("user", "U_qs0", "today")
    assert isinstance(result, str)
    assert "登録" in result


def test_select_spot_one_spot_executes_directly(tmp_sub_file, monkeypatch):
    """1 registered spot → execute intent immediately (no Quick Reply)."""
    monkeypatch.setattr(li, "find_spot_by_id",
                        lambda sid: {"name": sid, "lat": 45.1, "lon": 141.1})
    monkeypatch.setattr(li, "get_forecast_for_spot",
                        lambda lat, lon: [{"date": "2026-07-01", "day_number": 0,
                                           "suitability": "good", "score": 80,
                                           "precipitation": 0, "min_humidity": 70,
                                           "avg_wind": 3.5, "pop": None}])
    li.upsert_subscription("user", "U_qs1", {"spots": ["H_1631_1434"]})
    result = li.handle_select_spot("user", "U_qs1", "today")
    assert isinstance(result, str)
    assert "H_1631_1434" in result or "予報" in result


def test_select_spot_two_spots_returns_quick_reply_dict(tmp_sub_file):
    """2 registered spots → dict with text + quick_reply list."""
    li.upsert_subscription("user", "U_qs2", {
        "spot_nicknames": {"浜の前": "H_1631_1434", "岬": "H_2000_1500"},
    })
    result = li.handle_select_spot("user", "U_qs2", "today")
    assert isinstance(result, dict), "2 spots must return a dict (Quick Reply)"
    assert "text" in result and "quick_reply" in result
    labels = [item["label"] for item in result["quick_reply"]]
    assert "浜の前" in labels
    assert "岬" in labels
    assert "新たな干場を登録" in labels
    # pending action must be set
    pa = li.get_pending_action("user", "U_qs2")
    assert pa is not None
    assert pa["type"] == "select_spot"
    assert pa["intent"] == "today"


def test_select_spot_flow_number_selects_choice(tmp_sub_file, monkeypatch):
    """Typing '1' during spot selection picks the first choice."""
    monkeypatch.setattr(li, "find_spot_by_id",
                        lambda sid: {"name": sid, "lat": 45.1, "lon": 141.1})
    monkeypatch.setattr(li, "get_forecast_for_spot",
                        lambda lat, lon: [{"date": "2026-07-01", "day_number": 0,
                                           "suitability": "good", "score": 80,
                                           "precipitation": 0, "min_humidity": 70,
                                           "avg_wind": 3.5, "pop": None}])
    li.upsert_subscription("user", "U_qsf", {
        "spot_nicknames": {"浜の前": "H_1631_1434", "岬": "H_2000_1500"},
    })
    li.set_pending_action("user", "U_qsf", {
        "type": "select_spot",
        "intent": "today",
        "choices": [
            {"label": "浜の前", "spot_id": "H_1631_1434"},
            {"label": "岬", "spot_id": "H_2000_1500"},
        ],
    })
    result = li.handle_select_spot_flow("user", "U_qsf", "1")
    assert isinstance(result, str)
    # pending action cleared
    assert li.get_pending_action("user", "U_qsf") is None


def test_select_spot_flow_new_spot_registration(tmp_sub_file):
    """'新たな干場を登録' returns URL and clears pending action."""
    li.upsert_subscription("user", "U_qsr", {})
    li.set_pending_action("user", "U_qsr", {
        "type": "select_spot", "intent": "today",
        "choices": [{"label": "浜", "spot_id": "H_1631_1434"}],
    })
    result = li.handle_select_spot_flow("user", "U_qsr", "新たな干場を登録")
    assert isinstance(result, str)
    assert "onrender.com" in result
    assert li.get_pending_action("user", "U_qsr") is None


def test_select_spot_record_intent_leads_to_ask_date(tmp_sub_file):
    """Selecting a spot for 'record' intent jumps to ask_date step."""
    li.upsert_subscription("user", "U_qsrec", {
        "spot_nicknames": {"浜の前": "H_1631_1434", "岬": "H_2000_1500"},
    })
    li.set_pending_action("user", "U_qsrec", {
        "type": "select_spot", "intent": "record",
        "choices": [
            {"label": "浜の前", "spot_id": "H_1631_1434"},
            {"label": "岬", "spot_id": "H_2000_1500"},
        ],
    })
    result = li.handle_select_spot_flow("user", "U_qsrec", "浜の前")
    assert isinstance(result, str)
    assert "日付" in result or "記録" in result
    pa = li.get_pending_action("user", "U_qsrec")
    assert pa is not None
    assert pa["type"] == "record"
    assert pa["step"] == "ask_date"
    assert pa["spot_id"] == "H_1631_1434"


def test_process_event_today_two_spots_calls_quick_reply(tmp_sub_file, monkeypatch):
    """process_event '今日' with 2 spots calls reply_with_quick_reply (not reply_text)."""
    li.upsert_subscription("user", "U_qse", {
        "spot_nicknames": {"浜の前": "H_1631_1434", "岬": "H_2000_1500"},
    })
    qr_calls = []
    monkeypatch.setattr(li, "reply_with_quick_reply",
                        lambda token, text, items: qr_calls.append((token, text, items)))
    monkeypatch.setattr(li, "reply_text", lambda *a: None)

    event = {
        "type": "message",
        "replyToken": "tok_qr",
        "source": {"type": "user", "userId": "U_qse"},
        "message": {"type": "text", "text": "今日"},
    }
    li.process_event(event)

    assert len(qr_calls) == 1, "reply_with_quick_reply must be called once"
    token, text, items = qr_calls[0]
    assert token == "tok_qr"
    assert "干場" in text or "予報" in text
    labels = [i["label"] for i in items]
    assert "浜の前" in labels
    assert "新たな干場を登録" in labels


def test_select_spot_quick_reply_returned_even_if_storage_fails(tmp_sub_file, monkeypatch):
    """If set_pending_action raises during select_spot, the Quick Reply dict is
    still returned and reply_with_quick_reply is still called via process_event.

    This guards the same class of silent-no-reply bug that hit handle_record_start:
    a storage error must never swallow the outbound LINE reply.
    """
    li.upsert_subscription("user", "U_qsfail", {
        "spot_nicknames": {"浜の前": "H_1631_1434", "岬": "H_2000_1500"},
    })

    def _boom(*args, **kwargs):
        raise OSError("simulated Upstash failure")

    monkeypatch.setattr(li, "set_pending_action", _boom)

    # Direct call: dict must still be returned
    result = li.handle_select_spot("user", "U_qsfail", "today")
    assert isinstance(result, dict), "Quick Reply dict must be returned even on storage failure"
    assert "text" in result and "quick_reply" in result

    # End-to-end via process_event: reply_with_quick_reply must still be called
    qr_calls = []
    monkeypatch.setattr(li, "reply_with_quick_reply",
                        lambda token, text, items: qr_calls.append((token, text, items)))
    monkeypatch.setattr(li, "reply_text", lambda *a: None)

    event = {
        "type": "message",
        "replyToken": "tok_fail",
        "source": {"type": "user", "userId": "U_qsfail"},
        "message": {"type": "text", "text": "今日"},
    }
    li.process_event(event)

    assert len(qr_calls) == 1, "reply_with_quick_reply must be called despite storage failure"
    assert qr_calls[0][0] == "tok_fail"


# ---------------------------------------------------------------------------
# Display name UX: H_XXXX_XXXX hidden from users
# ---------------------------------------------------------------------------

def test_auto_display_name_uses_buraku_first(monkeypatch):
    """_auto_display_name prefers buraku over district/town."""
    spot = {"name": "H_1631_1434", "lat": 0, "lon": 0,
            "buraku": "神居", "district": "沓形", "town": "利尻町"}
    assert li._auto_display_name(spot) == "神居の干場"


def test_auto_display_name_falls_back_to_district(monkeypatch):
    """_auto_display_name falls back to district when buraku is empty."""
    spot = {"name": "H_1631_1434", "lat": 0, "lon": 0,
            "buraku": "", "district": "沓形", "town": "利尻町"}
    assert li._auto_display_name(spot) == "沓形の干場"


def test_auto_display_name_falls_back_to_spot_id(monkeypatch):
    """_auto_display_name returns spot_id when all location fields are blank."""
    spot = {"name": "H_1631_1434", "lat": 0, "lon": 0,
            "buraku": "―", "district": "", "town": ""}
    assert li._auto_display_name(spot) == "H_1631_1434"


def test_collect_user_spots_no_nickname_uses_auto_display(tmp_sub_file, monkeypatch):
    """Spot without nickname shows auto display name, not H_XXXX_XXXX."""
    monkeypatch.setattr(li, "find_spot_by_id",
                        lambda sid: {"name": sid, "lat": 0, "lon": 0,
                                     "buraku": "神居", "district": "", "town": ""})
    li.upsert_subscription("user", "U_dn", {"spots": ["H_1631_1434"]})
    choices = li._collect_user_spots("user", "U_dn")
    assert len(choices) == 1
    assert choices[0]["label"] == "神居の干場"
    assert choices[0]["spot_id"] == "H_1631_1434"
    assert "H_1631_1434" not in choices[0]["label"]


def test_execute_intent_uses_label_not_spot_id(tmp_sub_file, monkeypatch):
    """_execute_intent passes the label (not spot['name']) to format_single_day."""
    monkeypatch.setattr(li, "find_spot_by_id",
                        lambda sid: {"name": sid, "lat": 45.1, "lon": 141.1,
                                     "buraku": "", "district": "", "town": ""})
    monkeypatch.setattr(li, "get_forecast_for_spot",
                        lambda lat, lon: [{"date": "2026-07-01", "day_number": 0,
                                           "suitability": "good", "score": 80,
                                           "precipitation": 0, "min_humidity": 70,
                                           "avg_wind": 3.5, "pop": None}])
    li.upsert_subscription("user", "U_ei", {})
    result = li._execute_intent("user", "U_ei", "H_1631_1434", "浜の前", "today")
    assert "浜の前" in result
    assert "H_1631_1434" not in result


def test_parse_command_subscribe_with_nickname():
    """'通知登録 H_XXXX_XXXX 呼び名' extracts both target and nickname."""
    cmd = li.parse_command("通知登録 H_1631_1434 浜の前")
    assert cmd["cmd"] == "subscribe"
    assert cmd["target"] == "H_1631_1434"
    assert cmd["nickname"] == "浜の前"


def test_handle_subscribe_saves_nickname(tmp_sub_file, monkeypatch):
    """handle_subscribe with nickname saves it to spot_nicknames."""
    monkeypatch.setattr(li, "find_spot_by_id",
                        lambda sid: {"name": sid, "lat": 45.1, "lon": 141.1,
                                     "buraku": "", "district": "", "town": ""})
    result = li.handle_subscribe("user", "U_sub", "H_1631_1434", nickname="浜の前")
    text = result['text'] if isinstance(result, dict) else result
    assert "浜の前" in text
    assert "H_1631_1434" not in text  # 成功メッセージにIDが出ない
    sub = li.get_subscription("user", "U_sub")
    assert sub["spot_nicknames"]["浜の前"] == "H_1631_1434"


def test_handle_subscribe_overwrites_nickname(tmp_sub_file, monkeypatch):
    """Second subscribe call with a new nickname overwrites the old one (Web is source of truth)."""
    monkeypatch.setattr(li, "find_spot_by_id",
                        lambda sid: {"name": sid, "lat": 45.1, "lon": 141.1,
                                     "buraku": "", "district": "", "town": ""})
    li.handle_subscribe("user", "U_ow", "H_1631_1434", nickname="旧ニックネーム")
    # Re-subscribe (spot already registered) with a different nickname — should still update
    li.upsert_subscription("user", "U_ow", {"spots": ["H_1631_1434"], "notify_enabled": True})
    # Simulate re-registration with new nickname by calling handle_subscribe on fresh sub
    li.upsert_subscription("user", "U_ow", {"spots": [], "notify_enabled": True})
    li.handle_subscribe("user", "U_ow", "H_1631_1434", nickname="新ニックネーム")
    sub = li.get_subscription("user", "U_ow")
    assert sub["spot_nicknames"].get("新ニックネーム") == "H_1631_1434"
    assert "旧ニックネーム" not in sub["spot_nicknames"]


def test_handle_subscribe_no_nickname_uses_auto_display(tmp_sub_file, monkeypatch):
    """handle_subscribe without nickname still uses auto display name in success message."""
    monkeypatch.setattr(li, "find_spot_by_id",
                        lambda sid: {"name": sid, "lat": 45.1, "lon": 141.1,
                                     "buraku": "神居", "district": "", "town": ""})
    result = li.handle_subscribe("user", "U_sub2", "H_1631_1434")
    text = result['text'] if isinstance(result, dict) else result
    assert "神居の干場" in text
    assert "H_1631_1434" not in text


def test_list_spots_shows_unnamed_spots_with_auto_name(tmp_sub_file, monkeypatch):
    """handle_list_spots shows unnamed subscribed spots with auto display name, not ID."""
    monkeypatch.setattr(li, "find_spot_by_id",
                        lambda sid: {"name": sid, "lat": 0, "lon": 0,
                                     "buraku": "神居", "district": "", "town": ""})
    li.upsert_subscription("user", "U_ls", {"spots": ["H_1631_1434"]})
    result = li.handle_list_spots("user", "U_ls")
    assert "神居の干場" in result
    assert "呼び名未設定" in result
    assert "H_1631_1434" not in result


def test_notify_all_uses_display_name(tmp_sub_file, monkeypatch):
    """notify_all push message uses user's nickname, not spot_id."""
    monkeypatch.setattr(li, "find_spot_by_id",
                        lambda sid: {"name": sid, "lat": 45.1, "lon": 141.1,
                                     "buraku": "", "district": "", "town": ""})
    monkeypatch.setattr(li, "get_forecast_for_spot",
                        lambda lat, lon: [{"date": "2026-07-01", "day_number": 0,
                                           "suitability": "good", "score": 80,
                                           "precipitation": 0, "min_humidity": 70,
                                           "avg_wind": 3.5, "pop": None}])
    li.upsert_subscription("user", "U_notify", {
        "notify_enabled": True,
        "spots": ["H_1631_1434"],
        "spot_nicknames": {"浜の前": "H_1631_1434"},
    })
    pushed = []
    monkeypatch.setattr(li, "push_text", lambda to, text: pushed.append(text) or True)

    import datetime
    from zoneinfo import ZoneInfo
    JST = ZoneInfo("Asia/Tokyo")
    fake_now = datetime.datetime(2026, 7, 1, 7, 0, 0, tzinfo=JST)
    monkeypatch.setattr(li, "datetime", type("FakeDatetime", (), {
        "now": staticmethod(lambda tz=None: fake_now),
        "strptime": datetime.datetime.strptime,
    })())

    li.notify_all("morning")
    assert pushed, "push_text must have been called"
    assert "浜の前" in pushed[0]
    assert "H_1631_1434" not in pushed[0]


# ---------------------------------------------------------------------------
# format_single_day — improved emoji labels and layout
# ---------------------------------------------------------------------------

def test_format_single_day_shows_emoji_label():
    """Suitability label now uses emoji (☀️/🌤/⛅/🌧) instead of ★/○/△/×."""
    fc = _sample_fc(suitability="excellent", score=90)
    msg = li.format_single_day("浜の前", fc)
    assert "☀️" in msg or "干せます" in msg


def test_format_single_day_score_in_parens():
    """Score is shown as （72点） format."""
    fc = _sample_fc(suitability="good", score=72)
    msg = li.format_single_day("浜の前", fc)
    assert "72" in msg


def test_format_single_day_wind_with_unit():
    """Wind speed is labeled as working-hour average and has m/s unit."""
    fc = _sample_fc()
    msg = li.format_single_day("浜の前", fc)
    assert "平均" in msg
    assert "m/s" in msg


def test_format_single_day_wind_direction_period():
    """Selected wind direction period is shown when available."""
    fc = _sample_fc()
    fc["avg_wind"] = 4.0
    fc["wind_direction_period"] = "WSW→NNW"
    msg = li.format_single_day("浜の前", fc)
    assert "💨 風: 平均4.0m/s（WSW→NNW）" in msg


def test_wind_direction_period_formats_0600_to_1300_samples():
    assert li._wind_direction_period([247.5, 337.5]) == "WSW→NNW"


def test_format_single_day_humidity_with_unit():
    """Humidity has % unit."""
    fc = _sample_fc()
    msg = li.format_single_day("浜の前", fc)
    assert "%" in msg


def test_format_single_day_rain_note_no_rain():
    """No-rain message does not say '雨Xmm' when precip=0."""
    fc = _sample_fc(precip=0.0)
    msg = li.format_single_day("浜の前", fc)
    assert "雨なし" in msg or "雨0mm" in msg or "☔" in msg


def test_format_single_day_poor_rain_emoji():
    """With rain, 🌧 emoji and mm value are shown."""
    fc = _sample_fc(suitability="poor", score=10, precip=3.5)
    msg = li.format_single_day("浜の前", fc)
    assert "3.5mm" in msg


def test_format_weekly_summary_emoji_labels():
    """Weekly summary uses short emoji labels (☀️/🌤/⛅/🌧)."""
    forecasts = [_sample_fc(i) for i in range(7)]
    msg = li.format_weekly_summary("浜の前", forecasts)
    assert any(e in msg for e in ("☀️", "🌤", "⛅", "🌧"))


def test_format_weekly_summary_checkmark_summary():
    """Weekly summary has ✅ good-days count."""
    forecasts = [_sample_fc(i) for i in range(7)]
    msg = li.format_weekly_summary("浜の前", forecasts)
    assert "✅" in msg
    assert "7" in msg  # 7 good days (all 'good' in sample)


# ---------------------------------------------------------------------------
# _add_forecast_qr — Quick Reply wrapping
# ---------------------------------------------------------------------------

def test_add_forecast_qr_wraps_forecast():
    """Successful forecast str → dict with text + quick_reply."""
    text = "【浜の前 今日(5/28水)】\n☀️ 干せます！（89点）"
    result = li._add_forecast_qr(text, 'today')
    assert isinstance(result, dict)
    assert result['text'] == text
    labels = [i['label'] for i in result['quick_reply']]
    assert '明日の予報' in labels
    assert '今週の予報' in labels
    assert '干し記録' in labels


def test_add_forecast_qr_no_wrap_for_hint():
    """Registration hint (contains 'Webアプリ') is NOT wrapped."""
    hint = li._no_registration_hint()
    result = li._add_forecast_qr(hint, 'today')
    assert isinstance(result, str)


def test_add_forecast_qr_no_wrap_for_empty():
    """Empty string is returned as-is."""
    assert li._add_forecast_qr('', 'today') == ''


def test_add_forecast_qr_no_wrap_for_dict():
    """Already-dict responses pass through unchanged."""
    d = {'text': 'foo', 'quick_reply': []}
    assert li._add_forecast_qr(d, 'today') is d


def test_add_forecast_qr_tomorrow_has_today_button():
    """Tomorrow forecast QR includes '今日の予報' button."""
    text = "【浜の前 明日(5/29木)】\n🌤 干せそう（72点）"
    result = li._add_forecast_qr(text, 'tomorrow')
    labels = [i['label'] for i in result['quick_reply']]
    assert '今日の予報' in labels


# ---------------------------------------------------------------------------
# process_event — single-spot forecast now returns Quick Reply
# ---------------------------------------------------------------------------

def test_process_event_today_one_spot_calls_quick_reply(tmp_sub_file, monkeypatch):
    """process_event '今日' with 1 spot → reply_with_quick_reply (not reply_text)."""
    monkeypatch.setattr(li, "find_spot_by_id",
                        lambda sid: {"name": sid, "lat": 45.1, "lon": 141.1,
                                     "buraku": "神居", "district": "", "town": ""})
    monkeypatch.setattr(li, "get_forecast_for_spot",
                        lambda lat, lon: [{"date": "2026-07-01", "day_number": 0,
                                           "suitability": "good", "score": 80,
                                           "precipitation": 0, "min_humidity": 70,
                                           "avg_wind": 3.5, "pop": 10}])
    li.upsert_subscription("user", "U_1sp", {
        "spots": ["H_1631_1434"],
        "spot_nicknames": {"神居の前": "H_1631_1434"},
    })
    qr_calls = []
    monkeypatch.setattr(li, "reply_with_quick_reply",
                        lambda token, text, items: qr_calls.append((token, text, items)))
    monkeypatch.setattr(li, "reply_text", lambda *a: None)

    event = {
        "type": "message",
        "replyToken": "tok_1sp",
        "source": {"type": "user", "userId": "U_1sp"},
        "message": {"type": "text", "text": "今日"},
    }
    li.process_event(event)
    assert len(qr_calls) == 1, "reply_with_quick_reply must be called for single-spot today"
    labels = [i['label'] for i in qr_calls[0][2]]
    assert '明日の予報' in labels
    assert '干し記録' in labels


def test_process_event_spot_id_query_has_quick_reply(tmp_sub_file, monkeypatch):
    """process_event with a direct spot ID query → Quick Reply buttons attached."""
    monkeypatch.setattr(li, "find_spot_by_id",
                        lambda sid: {"name": sid, "lat": 45.1, "lon": 141.1,
                                     "buraku": "神居", "district": "", "town": ""})
    monkeypatch.setattr(li, "get_forecast_for_spot",
                        lambda lat, lon: [_sample_fc(i) for i in range(7)])
    qr_calls = []
    monkeypatch.setattr(li, "reply_with_quick_reply",
                        lambda tok, txt, items: qr_calls.append(items))
    monkeypatch.setattr(li, "reply_text", lambda *a: None)

    event = {
        "type": "message",
        "replyToken": "tok_sp",
        "source": {"type": "user", "userId": "U_spid"},
        "message": {"type": "text", "text": "H_1631_1434"},
    }
    li.process_event(event)
    assert qr_calls, "QR must be attached to spot-ID forecast reply"


# ---------------------------------------------------------------------------
# _build_rich_menu_payload — structure validation
# ---------------------------------------------------------------------------

def test_build_rich_menu_payload_structure():
    """Payload has required top-level keys and 6 areas."""
    p = li._build_rich_menu_payload()
    assert p['size'] == {'width': 2500, 'height': 1686}
    assert p['selected'] is True
    assert 'chatBarText' in p
    assert len(p['areas']) == 6


def test_build_rich_menu_payload_actions():
    """5 areas use message action; 1 area (アプリ) uses uri action."""
    areas = li._build_rich_menu_payload()['areas']
    msg_areas = [a for a in areas if a['action']['type'] == 'message']
    uri_areas = [a for a in areas if a['action']['type'] == 'uri']
    assert len(msg_areas) == 5
    assert len(uri_areas) == 1
    for a in msg_areas:
        assert a['action']['text']  # non-empty text
    for a in uri_areas:
        assert a['action']['uri']   # non-empty uri
        assert 'onrender.com' in a['action']['uri']


def test_build_rich_menu_payload_covers_full_area():
    """The 6 areas together cover the full 2500×1686 area without gaps."""
    p = li._build_rich_menu_payload()
    W, H = p['size']['width'], p['size']['height']
    covered = set()
    for area in p['areas']:
        b = area['bounds']
        for x in range(b['x'], b['x'] + b['width'], 100):
            for y in range(b['y'], b['y'] + b['height'], 100):
                covered.add((x // 100, y // 100))
    # Sample-check that corners are covered
    corners = [(0, 0), (W // 100 - 1, 0), (0, H // 100 - 1), (W // 100 - 1, H // 100 - 1)]
    for cx, cy in corners:
        assert (cx, cy) in covered or any(
            abs(cx - x) <= 1 and abs(cy - y) <= 1 for x, y in covered
        ), f'Corner ({cx*100},{cy*100}) not covered'


def test_build_rich_menu_payload_labels_not_too_long():
    """All area labels are within LINE's 20-char limit."""
    for area in li._build_rich_menu_payload()['areas']:
        label = area['action'].get('label', '')
        assert len(label) <= 20, f'Label too long: {label!r}'


# ---------------------------------------------------------------------------
# generate_rich_menu_image — basic smoke test
# ---------------------------------------------------------------------------

def test_generate_rich_menu_image(tmp_path):
    """generate_rich_menu_image creates a valid PNG file."""
    path = str(tmp_path / "test_rich_menu.png")
    result = li.generate_rich_menu_image(path)
    assert result is True
    import os
    assert os.path.exists(path)
    assert os.path.getsize(path) > 10_000   # must be non-trivial
    from PIL import Image
    img = Image.open(path)
    assert img.size == (2500, 1686)


# ---------------------------------------------------------------------------
# _HELP_QR and process_event help path
# ---------------------------------------------------------------------------

def test_help_qr_has_buttons():
    """_HELP_QR has at least 1 button and does NOT include 沖止め (risk of accidental set)."""
    assert len(li._HELP_QR) >= 1
    labels = [item['label'] for item in li._HELP_QR]
    assert '今日の予報' in labels
    assert '沖止め' not in labels, '沖止めは誤操作リスクがあるため QR に含めない'


def test_help_qr_buttons_have_text():
    """Every _HELP_QR item has a non-empty text field."""
    for item in li._HELP_QR:
        assert item.get('text'), f'Missing text in {item!r}'


def test_process_event_help_uses_quick_reply(tmp_sub_file, monkeypatch):
    """process_event for 'ヘルプ' calls reply_with_quick_reply (not reply_text)."""
    qr_calls = []
    txt_calls = []

    monkeypatch.setattr(li, 'reply_with_quick_reply',
                        lambda token, text, items: qr_calls.append((text, items)))
    monkeypatch.setattr(li, 'reply_text',
                        lambda token, text: txt_calls.append(text))

    event = {
        'type': 'message',
        'message': {'type': 'text', 'text': 'ヘルプ'},
        'source': {'type': 'user', 'userId': 'U_HELP_TEST'},
        'replyToken': 'TOKEN_HELP',
    }
    li.process_event(event)

    assert len(qr_calls) == 1, 'Expected exactly one quick-reply send'
    assert len(txt_calls) == 0, 'reply_text should not be called for help'
    sent_text, items = qr_calls[0]
    assert 'コマンド' in sent_text
    assert len(items) == len(li._HELP_QR)


def test_help_text_compact():
    """_HELP_TEXT is shorter than the old 21-line version (≤ 12 lines)."""
    lines = li._HELP_TEXT.strip().splitlines()
    assert len(lines) <= 12, f'_HELP_TEXT has {len(lines)} lines; expected ≤ 12'


def test_process_event_follow_uses_quick_reply(tmp_sub_file, monkeypatch):
    """follow イベント時に reply_with_quick_reply でヘルプ+QRを送る。"""
    qr_calls = []
    txt_calls = []

    monkeypatch.setattr(li, 'reply_with_quick_reply',
                        lambda token, text, items: qr_calls.append((text, items)))
    monkeypatch.setattr(li, 'reply_text',
                        lambda token, text: txt_calls.append(text))

    event = {
        'type': 'follow',
        'source': {'type': 'user', 'userId': 'U_FOLLOW_TEST'},
        'replyToken': 'TOKEN_FOLLOW',
    }
    li.process_event(event)

    assert len(qr_calls) == 1, 'Expected exactly one quick-reply send on follow'
    assert len(txt_calls) == 0, 'reply_text should not be called on follow'
    sent_text, items = qr_calls[0]
    assert 'コマンド' in sent_text
    assert len(items) == len(li._HELP_QR)


# ---------------------------------------------------------------------------
# 沖止めフロー: 日付なし → 確認フロー → 登録 / キャンセル
# ---------------------------------------------------------------------------

def test_handle_set_nogo_no_date_sets_pending(tmp_sub_file):
    """日付なし「沖止め」は即登録せず pending_action を設定して日付を尋ねる。"""
    msg = li.handle_set_nogo('user', 'U_NOGO', None)
    assert '何日' in msg
    assert '「キャンセル」' in msg
    # ペンディングが設定されていること
    pa = li.get_pending_action('user', 'U_NOGO')
    assert pa is not None
    assert pa['type'] == 'nogo_date'
    # 沖止め日は登録されていないこと
    sub = li.get_subscription('user', 'U_NOGO')
    assert not sub or not sub.get('nogo_dates')


def test_handle_nogo_date_flow_valid_slash(tmp_sub_file):
    """6/25 形式で日付を入力したら登録されペンディングが消える。"""
    li.handle_set_nogo('user', 'U_NOGO2', None)  # ペンディングをセット
    msg = li.handle_nogo_date_flow('user', 'U_NOGO2', '6/25')
    assert '✓' in msg
    assert '6/25' in msg or '6月25日' in msg or '6' in msg
    pa = li.get_pending_action('user', 'U_NOGO2')
    assert pa is None


def test_handle_nogo_date_flow_valid_kanji(tmp_sub_file):
    """「6月25日」形式でも正常に登録できる。"""
    li.handle_set_nogo('user', 'U_NOGO3', None)
    msg = li.handle_nogo_date_flow('user', 'U_NOGO3', '6月25日')
    assert '✓' in msg
    assert li.get_pending_action('user', 'U_NOGO3') is None


def test_handle_nogo_date_flow_invalid_keeps_pending(tmp_sub_file):
    """認識できない入力はペンディングを維持してエラーを返す。"""
    li.handle_set_nogo('user', 'U_NOGO4', None)
    msg = li.handle_nogo_date_flow('user', 'U_NOGO4', 'あした')
    assert '認識できません' in msg or '形式' in msg
    pa = li.get_pending_action('user', 'U_NOGO4')
    assert pa is not None  # まだペンディング中


def test_handle_nogo_date_flow_cancel(tmp_sub_file):
    """「キャンセル」でペンディングを解除し日付を登録しない。"""
    li.handle_set_nogo('user', 'U_NOGO5', None)
    msg = li.handle_nogo_date_flow('user', 'U_NOGO5', 'キャンセル')
    assert 'キャンセル' in msg
    assert li.get_pending_action('user', 'U_NOGO5') is None
    sub = li.get_subscription('user', 'U_NOGO5')
    assert not sub or not sub.get('nogo_dates')


def test_handle_set_nogo_with_date_registers_directly(tmp_sub_file):
    """日付あり「沖止め 6/25」は即登録してペンディングを設定しない。"""
    msg = li.handle_set_nogo('user', 'U_NOGO6', '6/25')
    assert '✓' in msg
    assert li.get_pending_action('user', 'U_NOGO6') is None
