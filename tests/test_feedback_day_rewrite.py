"""feedback_log.csv の書き換えを「対象日の行だけ」にした修正のテスト（2026-12-24）。

背景: 照合は毎晩 feedback_log.csv 全体（数十万行）をDataFrameに読み込んでおり、
2026-12-16・18の3:01にOOMで再起動して、前日分の答え合わせが抜けた。また、アメダス
1局の取得に失敗しただけで照合ごと飛ばしていた（2026-12-12分など）。
"""
import csv
import threading

import pytest

import start

DAY = "20260714"
ISO = "2026-07-14"
SPOTS = ["H_0001_0001", "H_0002_0002", "H_0003_0003"]


def _row(date, spot, ahead, **extra):
    row = dict.fromkeys(start.FEEDBACK_COLUMNS, "")
    row.update(date=date, spot_name=spot, days_ahead=str(ahead), forecast_score="80",
               actual_precip_0416_mm="0.10", has_drying_record="False", recorded_at="old")
    row.update(extra)
    return row


def _write(path, rows, columns=None):
    with open(path, "w", encoding="utf-8", newline="") as f:
        w = csv.DictWriter(f, columns or start.FEEDBACK_COLUMNS, lineterminator="\n", extrasaction="ignore")
        w.writeheader()
        w.writerows(rows)


def _read(path):
    with open(path, encoding="utf-8", newline="") as f:
        return list(csv.DictReader(f))


@pytest.fixture
def env(tmp_path, monkeypatch):
    feedback = tmp_path / "feedback_log.csv"
    monkeypatch.setattr(start, "FEEDBACK_FILE", str(feedback))
    monkeypatch.setattr(start, "RECORD_FILE", str(tmp_path / "records.csv"))
    monkeypatch.setattr(start, "_load_records", lambda: None)
    monkeypatch.setattr(start, "_load_spot_metadata_map", lambda: {})
    monkeypatch.setattr(start, "_obs_redis_set", lambda *a, **k: True)
    monkeypatch.setattr(start, "_obs_redis_scan_keys", lambda p: [f"forecast:hist:{s}:{DAY}" for s in SPOTS])
    monkeypatch.setattr(start, "_obs_redis_get", lambda key: [
        {"forecast_date": "20260714", "precipitation_0416": 0.0, "drying_score": 70, "suitability": "good"},
        {"forecast_date": "20260713", "precipitation_0416": 1.5, "drying_score": 20, "suitability": "poor"},
    ] if key.startswith("forecast:hist:") else None)
    monkeypatch.setattr(start, "_load_nowcast_daily_summary_rows", lambda d, s=None: ([
        {"spot_name": x, "coverage_pct": 100.0, "observed_rain_0416": False,
         "observed_precip_sum_0416_mm": 0.0, "first_rain_time": None, "last_rain_time": None}
        for x in SPOTS], {}))
    return feedback


def test_other_days_are_copied_unchanged_and_in_order(env):
    before = [_row("2026-07-13", s, a) for s in SPOTS for a in range(3)]
    after = [_row("2026-07-15", s, a, town='利尻町, "沓形"') for s in SPOTS for a in range(3)]
    existing = _row(ISO, SPOTS[1], 0, actual_result="完全乾燥", has_drying_record="True")
    _write(env, before + [existing] + after)

    assert start._auto_compare_precip_forecast(DAY) == 6

    rows = _read(env)
    assert rows[:9] == before and rows[10:19] == after  # 値の書式（0.10など）も含めて元のまま
    assert rows[9]["spot_name"] == SPOTS[1] and rows[9]["recorded_at"] != "old"
    assert rows[9]["actual_result"] == "完全乾燥"  # 記録の内容は消えない
    assert len(rows) == 9 + 9 + 6
    assert len({(r["date"], r["spot_name"], r["days_ahead"]) for r in rows}) == len(rows)


def test_compare_and_record_never_load_the_whole_file(env, monkeypatch):
    _write(env, [_row(f"2026-06-{d:02d}", s, a) for d in range(1, 31) for s in SPOTS for a in range(7)])
    real, sizes = start.pd.read_csv, []

    def spy(*args, **kwargs):
        out = real(*args, **kwargs)
        sizes.append(len(out))
        return out
    monkeypatch.setattr(start.pd, "read_csv", spy)

    start._auto_compare_precip_forecast(DAY)
    start._record_forecast_feedback(SPOTS[0], ISO, "完全乾燥")
    start._archive_and_prune_old_feedback_rows()

    assert max(sizes, default=0) <= 6  # 対象日の行だけ
    assert len(_read(env)) == 630 + 6


def test_columns_missing_from_an_older_file_are_added(env):
    columns = [c for c in start.FEEDBACK_COLUMNS if c != "data_source"]
    _write(env, [_row("2026-07-13", SPOTS[0], 0)], columns)

    start._auto_compare_precip_forecast(DAY)

    rows = _read(env)
    assert rows[0]["data_source"] == "" and rows[0]["recorded_at"] == "old"
    assert {r["data_source"] for r in rows[1:]} == {"jma_nowcast_per_spot"}


def test_record_then_compare_keeps_both_results(env):
    """空の列しかない日の行にも、文字列の列を書き込める。"""
    start._auto_compare_precip_forecast(DAY)
    start._record_forecast_feedback(SPOTS[0], ISO, "完全乾燥")
    start._auto_compare_precip_forecast(DAY)

    rows = _read(env)
    assert len(rows) == 6
    mine = [r for r in rows if r["spot_name"] == SPOTS[0]]
    assert {r["actual_result"] for r in mine} == {"完全乾燥"}
    assert {r["days_ahead"]: r["judgment_correct"] for r in mine} == {"0": "True", "1": "False"}
    assert {r["actual_rain_0416"] for r in mine} == {"False"}


def test_failed_write_leaves_the_original_file(env, monkeypatch):
    _write(env, [_row("2026-07-13", SPOTS[0], 0)])
    original = env.read_bytes()
    monkeypatch.setattr(start.os, "replace", lambda *a: (_ for _ in ()).throw(OSError("disk full")))

    with pytest.raises(OSError):
        start._auto_compare_precip_forecast(DAY)

    assert env.read_bytes() == original


def test_concurrent_record_and_compare_lose_nothing(env):
    _write(env, [_row("2026-07-13", s, a) for s in SPOTS for a in range(300)])
    threads = [threading.Thread(target=start._auto_compare_precip_forecast, args=(DAY,)) for _ in range(3)]
    threads += [threading.Thread(target=start._record_forecast_feedback, args=(s, ISO, "完全乾燥")) for s in SPOTS]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    rows = _read(env)
    assert len(rows) == 900 + 6
    assert {r["actual_result"] for r in rows if r["date"] == ISO} == {"完全乾燥"}


def test_redis_blob_round_trip(env, monkeypatch):
    text = "date,spot_name\n" + "2026-07-14,干場\n" * 5000
    env.write_text(text, encoding="utf-8", newline="\n")
    sent = []
    monkeypatch.setattr(start, "_obs_redis_set", lambda key, data, ttl=0: sent.append(data) or True)
    assert start._feedback_log_redis_save(str(env))
    assert start._redis_blob_decode(sent[0]) == text  # 旧版でも読める形式

    env.unlink()
    monkeypatch.setattr(start, "_obs_redis_get", lambda key: sent[0])
    assert start._feedback_log_redis_restore() is True
    assert env.read_text(encoding="utf-8") == text


@pytest.fixture
def daily(monkeypatch):
    """_daily_amedas_collection() を1周だけ動かす。"""
    class Stop(Exception):
        pass
    calls = {"collect": 0, "compare": [], "snapshot": 0}

    def run(results, compare=None):
        results = iter(results)

        def collect(day):
            calls["collect"] += 1
            return next(results)

        def fake_compare(day, **kw):
            calls["compare"].append(kw)
            if compare:
                compare()

        def snapshot():
            calls["snapshot"] += 1
            raise Stop
        monkeypatch.setattr("time.sleep", lambda s: None)
        monkeypatch.setattr(start, "_collect_amedas_from_openmeteo", collect)
        monkeypatch.setattr(start, "_auto_compare_precip_forecast", fake_compare)
        monkeypatch.setattr(start, "_record_nowcast_snapshot", snapshot)
        with pytest.raises(Stop):
            start._daily_amedas_collection()
        return calls
    return run


def test_daily_compare_runs_even_if_amedas_fails_twice(daily):
    calls = daily([False, False])
    assert calls["collect"] == 2
    assert calls["compare"] == [{"use_other_station": False}]


def test_daily_compare_after_success_or_retry(daily):
    assert daily([False, True])["compare"] == [{"use_other_station": True}]


def test_daily_thread_survives_a_compare_error(daily):
    def boom():
        raise ValueError("bad data")
    assert daily([True], compare=boom)["snapshot"] == 1


def test_far_station_is_not_used_when_a_station_failed(env, monkeypatch):
    """ナウキャストも最寄り局もない干場を、山の反対側の局で判定しない。"""
    monkeypatch.setattr(start, "_load_nowcast_daily_summary_rows", lambda d, s=None: ([], {}))
    monkeypatch.setattr(start, "_load_spot_metadata_map", lambda: {
        SPOTS[0]: {"lat": 45.1783, "lon": 141.1383}, SPOTS[1]: {"lat": 45.2417, "lon": 141.1867}})
    forecasts = start._obs_redis_get
    kutsugata = {"hourly": [{"time": f"{ISO}T10:00", "precipitation": 0.0}], "daily_summary": {}}
    monkeypatch.setattr(start, "_obs_redis_get",
                        lambda k: kutsugata if k == f"amedas:obs:11151:{DAY}" else forecasts(k))

    start._auto_compare_precip_forecast(DAY, use_other_station=False)

    assert {r["spot_name"] for r in _read(env)} == {SPOTS[0]}
