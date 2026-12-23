"""Sheets同期が、精度データを小さな期間に分けて取得することのテスト。

2026-12-17、同期が90日分を1回で要求してRenderのメモリ上限を超えるため停止した。
/summary も応答は小さいがサーバー内部で同じ90日分を展開するので、使ってはいけない。
"""
import csv
import random
from datetime import date, datetime, timedelta
from urllib.parse import parse_qs, urlsplit

import pytest

import rishiri_sheets_sync as sync
import start

SPOTS = [
    ("H_1631_1434", "利尻町", "沓形", "神居"),
    ("H_1782_1394", "利尻町", "沓形", "泉町"),
    ("H_2480_2198", "利尻富士町", "鴛泊", "栄町"),
    ("spot_45.24_141.23", None, None, None),  # 地図の任意地点。町などが無い
]
SUMMARY_TABLES = {
    "summary_by_day": "by_day",
    "summary_by_days_ahead": "by_days_ahead",
    "summary_by_area": "by_area",
    "summary_by_buraku": "by_buraku",
}


@pytest.fixture
def app_client(tmp_path, monkeypatch):
    rng = random.Random(7)
    today = datetime.now(start.JST).date()
    feedback = tmp_path / "feedback_log.csv"
    with open(feedback, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, start.FEEDBACK_COLUMNS)
        writer.writeheader()
        for back in range(100, -1, -1):  # 90日の窓より古い行も含める
            for name, town, district, buraku in SPOTS:
                for horizon in range(3):
                    rain, forecast_rain = rng.random() < .3, rng.random() < .3
                    actual = rng.choice([None, "可", "不可"])
                    label = rng.choice(["可", "不可"])
                    writer.writerow({
                        "date": today - timedelta(days=back), "spot_name": name,
                        "days_ahead": horizon, "town": town, "district": district,
                        "buraku": buraku, "actual_rain_0416": rain,
                        "forecast_precip_mm": 0.5 if forecast_rain else 0.0,
                        "forecast_rain": forecast_rain,
                        "precip_forecast_correct": rng.choice([rain == forecast_rain, None]),
                        "forecast_score": rng.choice([rng.randint(0, 100), None]),
                        "forecast_label": label, "actual_label": actual,
                        "judgment_correct": None if actual is None else actual == label,
                        "has_drying_record": actual is not None,
                        "data_source": "jma_nowcast_per_spot",
                    })
    spots = tmp_path / "spots.csv"
    with open(spots, "w", newline="", encoding="utf-8") as f:
        writer = csv.writer(f)
        writer.writerow(["name", "lat", "lon", "town", "district", "buraku"])
        writer.writerows([n, 45.2, 141.2, t, d, b] for n, t, d, b in SPOTS[:3])
    monkeypatch.setattr(start, "FEEDBACK_FILE", str(feedback))
    monkeypatch.setattr(start, "CSV_FILE", str(spots))
    return start.app.test_client()


@pytest.fixture
def run_sync(app_client, monkeypatch):
    """main()を、本物のAPIとメモリ上のシートに対して実行する。"""
    def run(fetch=None):
        requests, tabs = [], {}

        def fetch_json(path):
            path = path.replace("{days}", "90")
            requests.append(path)
            if not path.startswith("/api/validation/accuracy/"):
                return {"columns": [], "rows": []}
            if fetch:
                return fetch(path)
            response = app_client.get(path)
            assert response.status_code == 200, (path, response.data[:200])
            return response.get_json()

        monkeypatch.setattr(sync, "SPREADSHEET_ID", "test")
        monkeypatch.setattr(sync, "CHUNK_PAUSE", 0, raising=False)
        monkeypatch.setattr(sync, "access_token", lambda: "token")
        monkeypatch.setattr(sync, "report_grid_sizes", lambda token: None)
        monkeypatch.setattr(sync, "ensure_tabs", lambda token, names: None)
        monkeypatch.setattr(sync, "trim_synced_tabs", lambda token, names: None)
        monkeypatch.setattr(sync, "fetch_json", fetch_json)
        monkeypatch.setattr(sync, "run_section", lambda token, tab, mode, key, payload:
                            tabs.__setitem__(tab, payload) or {"tab": tab})
        return sync.main(), requests, tabs
    return run


def _days_covered(path):
    query = {k: v[0] for k, v in parse_qs(urlsplit(path).query).items()}
    if "start" in query:
        return (date.fromisoformat(query["end"]) - date.fromisoformat(query["start"])).days + 1
    return int(query.get("days", 90))


def test_no_request_makes_the_app_load_the_whole_window(run_sync):
    code, requests, _ = run_sync()
    accuracy = [p for p in requests if p.startswith("/api/validation/accuracy/")]
    assert code == 0
    assert max(_days_covered(p) for p in accuracy) <= 7


def test_synced_tabs_match_the_single_request_results(run_sync, app_client):
    _, _, tabs = run_sync()
    whole = app_client.get("/api/validation/accuracy/sheets?days=90").get_json()
    assert tabs["raw_feedback"]["columns"] == whole["columns"]
    assert len(whole["rows"]) == 91 * len(SPOTS) * 3
    assert tabs["raw_feedback"]["rows"] == whole["rows"]

    summary = app_client.get("/api/validation/accuracy/sheets/summary?days=90").get_json()
    for tab, table in SUMMARY_TABLES.items():
        expected = summary["tables"][table]
        assert tabs[tab]["rows"] == expected, tab
        assert tabs[tab]["columns"] == list(expected[0]), tab


def test_failed_range_leaves_accuracy_tabs_untouched(run_sync, app_client):
    calls = []

    def fetch(path):
        calls.append(path)
        if len(calls) == 3:
            raise RuntimeError("HTTP 502")
        return app_client.get(path).get_json()

    code, _, tabs = run_sync(fetch)
    assert code == 1
    assert "raw_feedback" not in tabs and not set(SUMMARY_TABLES) & set(tabs)
    assert "forecast_snapshot" in tabs  # ほかのタブは続行する


def test_app_without_range_support_is_asked_once_for_a_few_days(run_sync, app_client):
    calls = []

    def old_app(path):
        calls.append(path)
        payload = app_client.get(path).get_json()
        payload.pop("range", None)
        return payload

    code, _, tabs = run_sync(old_app)
    assert code == 1
    assert "raw_feedback" not in tabs
    assert len(calls) == 1
    assert int(parse_qs(urlsplit(calls[0]).query)["days"][0]) <= 7


@pytest.mark.parametrize("days,size", [(90, 7), (1, 7), (365, 7), (6, 7), (7, 7), (13, 1)])
def test_date_chunks_cover_each_day_once(days, size):
    today = date(2026, 12, 24)
    seen = [s + timedelta(days=i) for s, e in sync.date_chunks(today, days, size)
            for i in range((e - s).days + 1)]
    assert sorted(seen) == [today - timedelta(days=i) for i in range(days, -1, -1)]


def test_api_returns_only_the_requested_range(app_client):
    today = datetime.now(start.JST).date()
    first, last = (today - timedelta(days=12)).isoformat(), (today - timedelta(days=10)).isoformat()
    data = app_client.get(f"/api/validation/accuracy/sheets?start={first}&end={last}").get_json()
    assert data["range"] == {"start": first, "end": last}
    dates = sorted({r["date"] for r in data["rows"]})
    assert (dates[0], dates[-1], len(dates)) == (first, last, 3)


@pytest.mark.parametrize("query", [
    "start=2026-12-01", "end=2026-12-01", "start=2026-12-02&end=2026-12-01",
    "start=20261201&end=20261202", "start=x&end=2026-12-01",
])
def test_api_rejects_a_bad_range(app_client, query):
    assert app_client.get(f"/api/validation/accuracy/sheets?{query}").status_code == 400
