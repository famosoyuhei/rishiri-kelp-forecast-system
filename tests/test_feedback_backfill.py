"""
Filling in a day the nightly comparison missed (2026-12-04, 05, 12, 15 and 17):
the rows must equal what the nightly run would have written, nothing that exists may
change, and nothing may be written from incomplete source data.

    python -m pytest tests/test_feedback_backfill.py -v
"""
import csv
import json

import pytest

import start  # noqa: E402  (import before any env monkeypatching, see test_field_cache.py)
from test_line_record_preserves_history import HISTORY, SPOT, redis, store  # noqa: F401

OTHER = "H_1631_1434"
DAY, COMPACT = "2026-12-15", "20261215"
TIMES = [f"{h:02d}:{m:02d}" for h in range(4, 17) for m in range(0, 60, 10) if "04:10" <= f"{h:02d}:{m:02d}" <= "16:00"]


def forecast(issued, precip=0.0, score=70, suitability="good"):
    return {"forecast_date": issued, "precipitation_0416": precip, "drying_score": score, "suitability": suitability}


def snapshots(rain_at=None, times=TIMES, spots=(SPOT, OTHER)):
    return [{"time": t, "spots": {s: 3.0 if (t, s) == rain_at else 0.0 for s in spots}} for t in times]


@pytest.fixture
def app(redis, tmp_path, monkeypatch):  # noqa: F811
    store(redis, HISTORY)
    monkeypatch.setattr(start, "FEEDBACK_FILE", str(tmp_path / "feedback_log.csv"))
    monkeypatch.setattr(start, "FORECAST_HISTORY_DIR", str(tmp_path / "none"))
    monkeypatch.setattr(start, "AMEDAS_DATA_DIR", str(tmp_path / "none"))
    monkeypatch.setenv("LINE_ADMIN_NOTIFY_SECRET", "s")
    monkeypatch.setattr(start, "_records_synced_csv", None)
    monkeypatch.setattr(start, "_obs_redis_scan_keys",
                        lambda pattern: [k for k in redis.data if k.startswith("forecast:hist:") and k.endswith(COMPACT)])
    redis.data[f"nowcast:daily:{COMPACT}"] = json.dumps(snapshots(rain_at=("12:00", SPOT)))
    for spot in (SPOT, OTHER):
        redis.data[f"forecast:hist:{spot}:{COMPACT}"] = json.dumps(
            [forecast("20261214", 1.5, 20, "poor"), forecast("20261215")])
    redis.feedback = tmp_path / "feedback_log.csv"
    return redis


def backfill(secret="s", **body):
    resp = start.app.test_client().post("/api/validation/feedback/backfill", headers={"X-Admin-Secret": secret},
                                        json={"date": DAY, **body})
    return resp.status_code, resp.get_json()


def write_log(app, *rows):
    text = ",".join(start.FEEDBACK_COLUMNS) + "\n"
    for r in rows:
        text += ",".join(str(r.get(c, "")) for c in start.FEEDBACK_COLUMNS) + "\n"
    app.data[start._FEEDBACK_REDIS_KEY] = json.dumps(start._redis_blob_encode(text))


def stored_log(app):
    text = start._redis_blob_decode(json.loads(app.data[start._FEEDBACK_REDIS_KEY]))
    return list(csv.DictReader(text.splitlines()))


NEIGHBOUR = {"date": "2026-12-14", "spot_name": SPOT, "days_ahead": 0, "actual_precip_0416_mm": "0.10", "recorded_at": "old"}


def test_dry_run_is_the_default_and_writes_nothing(app):
    write_log(app, NEIGHBOUR)
    before = dict(app.data)
    for body in ({}, {"apply": "true"}, {"apply": 1}):
        status, out = backfill(**body)
        assert status == 200 and out["applied"] is False and out["added"] == 0
        assert out["rows_to_add"] == 4 and out["existing_rows"] == 0 and out["nowcast_snapshots"] == 72
        assert out["by_days_ahead"] == [
            {"days_ahead": 0, "rows": 2, "forecast_rain": 0, "actual_rain": 1, "correct": 1},
            {"days_ahead": 1, "rows": 2, "forecast_rain": 2, "actual_rain": 1, "correct": 1}]
    assert app.data == before


@pytest.mark.parametrize("amedas", [False, True])
def test_rows_equal_those_of_the_nightly_comparison(app, amedas):
    if amedas:
        app.data[f"amedas:obs:11151:{COMPACT}"] = json.dumps(
            {"hourly": [{"time": f"{DAY}T12:00", "precipitation": 1.0}], "daily_summary": {"total_precipitation": 2.5}})
    store(app, HISTORY + f"{DAY},{SPOT},完全乾燥" + "," * (len(HISTORY.splitlines()[0].split(",")) - 3) + "\n")
    write_log(app, NEIGHBOUR)
    base = dict(app.data)
    status, out = backfill(apply=True)
    assert status == 200 and out["added"] == 4 and out["feedback_persisted"] is True and out["drying_records"] == 1
    filled = stored_log(app)

    app.data.clear()
    app.data.update(base)
    app.feedback.unlink()
    assert start._auto_compare_precip_forecast(COMPACT, use_other_station=False) == 4
    nightly = stored_log(app)
    for rows in (filled, nightly):
        assert rows[0]["recorded_at"] == "old" and rows[0]["actual_precip_0416_mm"] == "0.10"
        for r in rows[1:]:
            assert r.pop("recorded_at")
    by_key = lambda r: (r["date"], r["spot_name"], r["days_ahead"])  # noqa: E731
    assert sorted(filled, key=by_key) == sorted(nightly, key=by_key)


def test_existing_rows_stay_and_a_second_run_adds_nothing(app):
    kept = {"date": DAY, "spot_name": SPOT, "days_ahead": 0, "actual_result": "完全乾燥",
            "has_drying_record": True, "recorded_at": "old"}
    write_log(app, NEIGHBOUR, kept)
    status, out = backfill(apply=True)
    assert status == 200 and out["existing_rows"] == 1 and out["added"] == 3
    rows = stored_log(app)
    assert len(rows) == 5
    assert [r for r in rows if r["recorded_at"] == "old" and r["date"] == DAY][0]["actual_result"] == "完全乾燥"
    before = dict(app.data)
    status, out = backfill(apply=True)
    assert status == 200 and out["rows_to_add"] == 0 and out["added"] == 0
    assert app.data == before


def test_nothing_is_written_from_incomplete_sources(app):
    good = dict(app.data)

    def broken(**changes):
        app.data.clear()
        app.data.update(good)
        for key, value in changes.items():
            name = {"nowcast": f"nowcast:daily:{COMPACT}", "history": f"forecast:hist:{OTHER}:{COMPACT}"}[key]
            if value is None:
                app.data.pop(name)
            else:
                app.data[name] = json.dumps(value)
        before = dict(app.data)
        status, out = backfill(apply=True)
        assert app.data == before and not app.feedback.exists()
        return status, out["message"]

    assert broken(nowcast=None)[0] == 409
    assert broken(nowcast=snapshots(times=TIMES[1:])) == (409, "nowcast is incomplete: 71/72 snapshots, 2/2 spots")
    assert broken(nowcast=snapshots(spots=(SPOT,)))[0] == 409
    assert "1 spot(s)" in broken(history=None)[1]
    assert broken(history=[])[0] == 409


@pytest.mark.parametrize("key", ["nowcast:", "forecast:hist:", "hoshiba_records:", "feedback_log:"])
def test_failed_read_writes_nothing(app, key):
    write_log(app, NEIGHBOUR)
    before, run = dict(app.data), app.run

    def flaky(command):
        if command[0] in ("GET", "EXISTS") and command[1].startswith(key):
            raise ConnectionError("simulated Upstash failure")
        return run(command)

    app.run = flaky
    status, out = backfill(apply=True)
    assert status in (409, 500) and out["status"] == "error"
    assert app.data == before


def test_unsaved_rows_are_reported_and_sent_again(app):
    write_log(app, NEIGHBOUR)
    app.fail = lambda name: name == "SET"
    status, out = backfill(apply=True)
    assert status == 503 and out["feedback_persisted"] is False and len(stored_log(app)) == 1
    app.fail = lambda name: False
    status, out = backfill(apply=True)
    assert status == 200 and out["feedback_persisted"] is True and out["added"] == 0
    assert len(stored_log(app)) == 5


def test_only_the_administrator_and_only_past_days(app, monkeypatch):
    assert backfill(secret="wrong")[0] == 401
    today = start.datetime.now(tz=start.JST).strftime("%Y-%m-%d")
    for bad in (today, "2999-01-01", "20261215", None):
        assert backfill(date=bad)[0] == 400
    monkeypatch.delenv("LINE_ADMIN_NOTIFY_SECRET")
    assert backfill()[0] == 503
    assert not app.feedback.exists()
