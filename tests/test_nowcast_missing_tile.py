"""取得・解読できなかったナウキャストのタイルを「降水なし」と記録しないこと。

以前は、タイルの取得に失敗しても、PNGを解読できなくても 0.0 mm/h になり、
nowcast:daily:{date} に「観測された降水なし」として残っていた。夜間の照合は
それを実測として使うため、雨の予報が外れたことになっていた。
"""
import logging
import struct
import zlib

import pytest

import start

WEST = "H_1631_1434"   # タイル (913, 367)
EAST = "H_2000_3300"   # タイル (914, 367)
WEST_TILE = "/913/367.png"
EAST_TILE = "/914/367.png"
DAY = "20261220"

SPOTS_CSV = (
    "name,lat,lon,town,district,buraku\n"
    f"{WEST},45.1631,141.1434,利尻町,沓形,神居\n"
    f"{EAST},45.2000,141.3300,利尻富士町,鬼脇,旭浜\n"
)


def _chunk(kind, data):
    return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))


def _tile(index, *, row_filter=0, level=0, bit_depth=4):
    """JMAの実タイルと同じ形式（256px、パレット10色、先頭2色が透明）で全面が1色のPNG。"""
    row = bytes([row_filter]) + bytes([index << 4 | index]) * 128
    return (
        b"\x89PNG\r\n\x1a\n"
        + _chunk(b"IHDR", struct.pack(">IIBBBBB", 256, 256, bit_depth, 3, 0, 0, 0))
        + _chunk(b"PLTE", bytes(30))
        + _chunk(b"tRNS", bytes([0, 0] + [255] * 8))
        + _chunk(b"IDAT", zlib.compress(row * 256, level))
        + _chunk(b"IEND", b"")
    )


DRY = _tile(0)
RAIN = _tile(3)              # 1-5mm/h → 3.0
BLANK = _tile(0, level=9)    # 500バイト以下の全透明タイル
FAIL = OSError("timed out")


class _Response:
    def __init__(self, body):
        self._body = body

    def read(self):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        return False


@pytest.fixture
def jma(monkeypatch, tmp_path):
    """JMAとRedisの代わり。tiles の値を変えると、次の取得結果が変わる。"""
    spots_file = tmp_path / "spots.csv"
    spots_file.write_text(SPOTS_CSV, encoding="utf-8")

    class Jma:
        tiles = {WEST_TILE: DRY, EAST_TILE: DRY}
        store = {}
        requested = []

    env = Jma()
    env.tiles, env.store, env.requested = dict(Jma.tiles), {}, []

    def urlopen(req, timeout=None):
        url = req.full_url
        env.requested.append(url)
        if url == start.HRPNS_TIMES_URL:
            return _Response(b'[{"basetime": "20261220010000"}]')
        body = next(v for k, v in env.tiles.items() if url.endswith(k))
        if isinstance(body, Exception):
            raise body
        return _Response(body)

    monkeypatch.setattr("urllib.request.urlopen", urlopen)
    monkeypatch.setattr(start, "CSV_FILE", str(spots_file))
    monkeypatch.setattr(start, "_NOWCAST_CACHE", {"data": None, "fetched_at": None})
    monkeypatch.setattr(start, "_obs_redis_get", lambda key: env.store.get(key))
    monkeypatch.setattr(start, "_obs_redis_set", lambda key, value, *a, **k: env.store.__setitem__(key, value))
    monkeypatch.delenv("UPSTASH_REDIS_REST_URL", raising=False)
    monkeypatch.delenv("UPSTASH_REDIS_REST_TOKEN", raising=False)
    monkeypatch.setattr(start.limiter, "enabled", False)
    return env


def _snapshot(env, hhmm):
    """_record_nowcast_snapshot() を実行し、保存時刻だけを DAY hhmm に置き換える。"""
    start._NOWCAST_CACHE.update(data=None, fetched_at=None)
    before = set(env.store)
    start._record_nowcast_snapshot()
    saved = [key for key in env.store if key not in before]
    for key in saved:
        snap = env.store.pop(key)[-1]
        env.store.setdefault("day", []).append({**snap, "time": hhmm})


def _use_day(env):
    env.store[f"nowcast:daily:{DAY}"] = env.store.pop("day", [])


# ── 取得と解読 ────────────────────────────────────────────────────────────────

def test_spot_on_a_failed_tile_is_missing_not_dry(jma):
    jma.tiles[EAST_TILE] = FAIL
    data = start._fetch_nowcast_precip_rishiri()
    assert data["spots"] == {WEST: 0.0}
    assert data["missing_spots"] == [EAST]
    assert data["tiles_fetched"] == 1
    assert data["any_rain"] is None  # 欠けた地点の雨は分からない


@pytest.mark.parametrize("body", [
    DRY[:len(DRY) // 2],                                   # 途中で切れたPNG
    b"<html>" + b"x" * 600,                                # PNGではない応答
    b"<html>Service Unavailable</html>",                   # 小さいがPNGではない応答
    b"",                                                   # 空の応答
    _tile(0, bit_depth=2),                                 # 対応していない形式
    _tile(0, row_filter=2),                                # 対応していないフィルター
    _tile(12),                                             # パレットにない色
], ids=[  # 中身を名前にすると長すぎて、Windowsの環境変数の上限を超える
    "truncated", "not_png", "small_not_png", "empty", "bit_depth", "row_filter", "unknown_color",
])
def test_undecodable_tile_is_missing_not_dry(jma, body):
    jma.tiles[EAST_TILE] = body
    data = start._fetch_nowcast_precip_rishiri()
    assert data["spots"] == {WEST: 0.0}
    assert data["missing_spots"] == [EAST]


def test_blank_and_transparent_tiles_are_still_dry(jma):
    assert len(BLANK) <= 500 < len(DRY)
    jma.tiles[EAST_TILE] = BLANK
    data = start._fetch_nowcast_precip_rishiri()
    assert data["spots"] == {WEST: 0.0, EAST: 0.0}
    assert data["missing_spots"] == []
    assert data["any_rain"] is False
    assert data["max_precip_mmh"] == 0.0


@pytest.mark.parametrize("index, mmh", [(2, 0.5), (3, 3.0)])
def test_rain_in_a_small_tile_is_reported(jma, index, mmh):
    """よく圧縮されたタイルは、雨があっても500バイト以下になる（2026-12-28の実タイルで確認）。"""
    tile = _tile(index, level=9)
    assert len(tile) <= 500
    jma.tiles[EAST_TILE] = tile
    data = start._fetch_nowcast_precip_rishiri()
    assert data["spots"] == {WEST: 0.0, EAST: mmh}
    assert data["any_rain"] is True


def _rgba_tile(alpha):
    """JMAが雨のない場所などに返す、256pxの8-bit RGBA PNG。"""
    row = b"\x00" + bytes([0, 0, 0, alpha]) * 256
    return (
        b"\x89PNG\r\n\x1a\n"
        + _chunk(b"IHDR", struct.pack(">IIBBBBB", 256, 256, 8, 6, 0, 0, 0))
        + _chunk(b"IDAT", zlib.compress(row * 256, 9))
        + _chunk(b"IEND", b"")
    )


def test_transparent_rgba_tile_is_dry(jma):
    jma.tiles[EAST_TILE] = _rgba_tile(0)
    assert start._fetch_nowcast_precip_rishiri()["spots"] == {WEST: 0.0, EAST: 0.0}


def test_small_truncated_tile_is_missing(jma):
    jma.tiles[EAST_TILE] = BLANK[:120]
    assert start._fetch_nowcast_precip_rishiri()["missing_spots"] == [EAST]


def test_rain_on_the_other_tile_is_still_reported(jma):
    jma.tiles.update({WEST_TILE: RAIN, EAST_TILE: FAIL})
    data = start._fetch_nowcast_precip_rishiri()
    assert data["spots"] == {WEST: 3.0}
    assert data["any_rain"] is True
    assert data["max_precip_mmh"] == 3.0


@pytest.mark.parametrize("body", [FAIL, b"<html>" + b"x" * 600])
def test_failure_is_logged_once_per_tile_through_app_logger(jma, caplog, body):
    jma.tiles[EAST_TILE] = body
    with caplog.at_level(logging.WARNING, logger=start.app.logger.name):
        start._fetch_nowcast_precip_rishiri()
    lines = [r.getMessage() for r in caplog.records if r.name == start.app.logger.name and "914" in r.getMessage()]
    assert len(lines) == 1


def test_incomplete_result_is_not_cached(jma):
    jma.tiles[EAST_TILE] = FAIL
    start._fetch_nowcast_precip_rishiri()
    jma.tiles[EAST_TILE] = RAIN
    assert start._fetch_nowcast_precip_rishiri()["spots"] == {WEST: 0.0, EAST: 3.0}


def test_complete_result_is_cached(jma):
    start._fetch_nowcast_precip_rishiri()
    count = len(jma.requested)
    start._fetch_nowcast_precip_rishiri()
    assert len(jma.requested) == count


# ── /api/nowcast/precip ──────────────────────────────────────────────────────

def test_api_leaves_out_the_missing_spot(jma):
    jma.tiles[EAST_TILE] = FAIL
    response = start.app.test_client().get("/api/nowcast/precip")
    assert response.status_code == 200
    assert response.get_json()["spots"] == {WEST: 0.0}


def test_api_returns_503_when_no_tile_was_read(jma):
    jma.tiles.update({WEST_TILE: FAIL, EAST_TILE: FAIL})
    assert start.app.test_client().get("/api/nowcast/precip").status_code == 503


# ── 保存と日別集計 ────────────────────────────────────────────────────────────

def test_day_with_one_missed_tile_is_incomplete_for_that_spot_only(jma):
    _snapshot(jma, "04:00")
    jma.tiles[EAST_TILE] = FAIL
    _snapshot(jma, "04:10")
    _use_day(jma)

    rows, summary = start._load_nowcast_daily_summary_rows(DAY)
    by_spot = {row["spot_name"]: row for row in rows}
    assert by_spot[WEST]["coverage_pct"] == 100.0
    assert by_spot[EAST]["coverage_pct"] == 50.0
    assert summary["complete"] is False
    assert summary["missing_spots_sample"] == [EAST]

    raw, raw_summary = start._load_nowcast_observation_rows(DAY)
    assert (EAST, "04:10") not in {(r["spot_name"], r["observed_time_jst"]) for r in raw}
    assert raw_summary["complete_for_recorded_snapshots"] is False


def test_snapshot_with_every_tile_failed_still_lowers_coverage(jma):
    """全滅した回を保存しないと、その回がなかったことになり coverage_pct が100のまま残る。"""
    _snapshot(jma, "04:00")
    jma.tiles.update({WEST_TILE: FAIL, EAST_TILE: FAIL})
    _snapshot(jma, "04:10")
    _use_day(jma)

    rows, summary = start._load_nowcast_daily_summary_rows(DAY)
    assert summary["snapshot_count"] == 2
    assert {row["coverage_pct"] for row in rows} == {50.0}


def test_spot_never_observed_has_no_rain_verdict(jma):
    jma.tiles[EAST_TILE] = FAIL
    _snapshot(jma, "04:00")
    _use_day(jma)
    rows, _ = start._load_nowcast_daily_summary_rows(DAY, EAST)
    assert rows[0]["snapshot_count"] == 0
    assert rows[0]["observed_rain_0416"] is None
    assert rows[0]["observed_precip_sum_0416_mm"] is None
    assert rows[0]["observed_precip_max_mmh"] is None


def test_explicit_null_in_a_stored_snapshot_is_missing(jma):
    jma.store[f"nowcast:daily:{DAY}"] = [{"time": "04:00", "spots": {WEST: 0.0, EAST: None}}]
    rows, _ = start._load_nowcast_daily_summary_rows(DAY, EAST)
    assert rows[0]["coverage_pct"] == 0.0
    assert start._load_nowcast_observation_rows(DAY, EAST)[0] == []


def test_duplicate_snapshot_does_not_hide_a_missed_one(jma):
    """同じ分の記録が2件あっても、別の回の欠測を埋めたことにしない。"""
    jma.store[f"nowcast:daily:{DAY}"] = [
        {"time": "04:00", "spots": {EAST: 0.0}},
        {"time": "04:00", "spots": {EAST: 0.0}},
        {"time": "04:10", "spots": {}},
    ]
    rows, _ = start._load_nowcast_daily_summary_rows(DAY, EAST)
    assert rows[0]["coverage_pct"] == 50.0


# ── 夜間の照合 ────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("amedas_available", [True, False])
def test_nightly_comparison_does_not_use_a_missed_tile_as_dry(jma, monkeypatch, amedas_available):
    _snapshot(jma, "04:00")
    jma.tiles[EAST_TILE] = FAIL
    _snapshot(jma, "04:10")
    _use_day(jma)
    for name in (WEST, EAST):
        jma.store[f"forecast:hist:{name}:{DAY}"] = [{"forecast_date": DAY, "precipitation_0416": 2.0}]
    if amedas_available:
        for station in start._AMEDAS_ARCHIVE_STATIONS:
            jma.store[f'amedas:obs:{station["id"]}:{DAY}'] = {
                "hourly": [{"time": "2026-12-20T05:00", "precipitation": 1.0}]}
    monkeypatch.setattr(start, "_obs_redis_scan_keys",
                        lambda pattern: [k for k in jma.store if k.startswith("forecast:hist:")])
    monkeypatch.setattr(start, "_load_records", lambda: None)
    seen = {}

    def write(date_str, entries, nowcast_by_spot, amedas_by_station, *_a):
        seen.update(nowcast=set(nowcast_by_spot), stations=set(amedas_by_station))
        return 0

    monkeypatch.setattr(start, "_write_feedback_day", write)
    start._auto_compare_precip_forecast(DAY)
    assert seen["nowcast"] == {WEST}  # EASTはアメダスへ、それもなければ照合しない
    assert bool(seen["stations"]) is amedas_available


def test_persistence_check_does_not_accept_only_failed_snapshots(jma, monkeypatch):
    monkeypatch.setattr(start, "_obs_redis_scan_keys", lambda pattern: [])
    jma.store[f"nowcast:daily:{DAY}"] = [{"time": "04:00", "spots": {}}]
    checks = start._check_redis_persistence(DAY)["checks"]
    assert checks[f"nowcast_{DAY}"]["ok"] is False
