"""
Every stored drying record whose forecast of that time still exists must reach the
accuracy data, whichever way it was entered; one without a forecast must be reported
as such, never invented and never hidden (T-022 P0-2, 11 unreflected records on
2026-12-24).

    python -m pytest tests/test_record_reflected_in_accuracy.py -v
"""
import csv
import json
import threading

import pytest

import start  # noqa: E402  (import before any env monkeypatching, see test_field_cache.py)
import line_integration as li
from test_line_record_preserves_history import HISTORY, redis, store  # noqa: F401

SPOT, DAY = "H_1631_1434", "2026-08-01"
REAL_FEEDBACK = start._record_forecast_feedback
FC_KEY = f"forecast:hist:{SPOT}:20260801"

# The records behind "records_missing_feedback=11" in the 2026-12-24 05:00 log.
PRODUCTION_11 = [("H_2480_2198", d) for d in ("11", "12", "13", "16", "30")] + \
                [("H_1631_1434", d) for d in ("15", "20", "21", "22", "23")] + [("H_1094_2687", "23")]


def forecast(issued="20260731", suitability="poor"):
    return {"forecast_date": issued, "suitability": suitability, "drying_score": 30, "precipitation_0416": 0.0}


@pytest.fixture
def app(redis, tmp_path, monkeypatch):  # noqa: F811
    store(redis, HISTORY)
    monkeypatch.setattr(start, "_record_forecast_feedback", REAL_FEEDBACK)
    monkeypatch.setattr(start, "FEEDBACK_FILE", str(tmp_path / "feedback_log.csv"))
    monkeypatch.setattr(start, "FORECAST_HISTORY_DIR", str(tmp_path / "none"))
    monkeypatch.setattr(start, "_load_spot_metadata_map", lambda: {})
    monkeypatch.setenv("LINE_ADMIN_NOTIFY_SECRET", "s")
    (tmp_path / "hoshiba_spots.csv").write_text(
        "name,lat,lon\nH_1631_1434,45.1,141.1\nH_2480_2198,45.2,141.2\nH_1094_2687,45.1,141.2\n", encoding="utf-8")
    redis.feedback = tmp_path / "feedback_log.csv"
    return redis


def web(name=SPOT, date=DAY, result="完全乾燥"):
    return start.app.test_client().post("/record", json={"name": name, "date": date, "result": result}).get_json()


def line(name=SPOT, date=DAY, result="完全乾燥"):
    return li.write_line_record_detailed(name, date, result)


def judged(fake):
    """{(date, spot, days_ahead): judgment_correct} of rows that carry a record."""
    if not fake.feedback.exists():
        return {}
    with open(fake.feedback, encoding="utf-8", newline="") as f:
        return {(r["date"], r["spot_name"], r["days_ahead"]): r["judgment_correct"]
                for r in csv.DictReader(f) if r["has_drying_record"] == "True"}


def reapply(**body):
    resp = start.app.test_client().post("/api/validation/feedback/reapply", headers={"X-Admin-Secret": "s"},
                                        json={"start": DAY, "end": DAY, **body})
    return resp.status_code, resp.get_json()


@pytest.mark.parametrize("save", [web, line])
def test_record_of_a_past_day_is_reflected(app, save):
    app.data[FC_KEY] = json.dumps([forecast("20260731"), forecast("20260801", "good")])
    save()
    assert judged(app) == {(DAY, SPOT, "1"): "False", (DAY, SPOT, "0"): "True"}
    stored = start._redis_blob_decode(json.loads(app.data[start._FEEDBACK_REDIS_KEY]))
    assert stored == app.feedback.read_text(encoding="utf-8")
    assert start._check_records_have_feedback()["ok"] is True


@pytest.mark.parametrize("save", [web, line])
def test_correction_updates_the_judgment(app, save):
    app.data[FC_KEY] = json.dumps([forecast()])
    save()
    save(result="ほぼ乾燥なし")
    assert judged(app) == {(DAY, SPOT, "1"): "True"}


def test_the_eleven_records_have_no_forecast_and_are_still_counted(app):
    for name, day in PRODUCTION_11:
        assert web(name, f"2026-06-{day}")["status"] == "success"
    check = start._check_records_have_feedback()
    assert check["missing_count"] == 11 and check["ok"] is False
    assert check["missing_by_reason"] == {"unreflected": 0, "no_forecast": 11, "unconfirmed": 0}
    status, body = reapply(start="2026-06-01", end="2026-06-30", apply=True)
    assert status == 200 and body["counts"] == {"no_forecast": 11}
    assert judged(app) == {} and start._FEEDBACK_REDIS_KEY not in app.data


def test_failed_forecast_lookup_is_reported_and_can_be_reapplied(app):
    app.data[FC_KEY] = json.dumps([forecast()])
    run = app.run

    def flaky(command):
        if FC_KEY in command:
            raise ConnectionError("simulated Upstash failure")
        return run(command)

    app.run = flaky
    assert web()["status"] == "success"  # the record itself is safe
    assert judged(app) == {}
    assert start._check_records_have_feedback()["missing_by_reason"]["unconfirmed"] == 1
    assert reapply()[1]["counts"] == {"unconfirmed": 1}
    app.run = run
    check = start._check_records_have_feedback()
    assert check["missing_count"] == 1 and check["missing_by_reason"]["unreflected"] == 1

    before = dict(app.data)
    status, body = reapply()  # dry run by default
    assert status == 200 and body["applied"] is False
    assert body["records"] == [{"date": DAY, "name": SPOT, "result": "完全乾燥", "status": "reflect", "days_ahead": [1]}]
    assert app.data == before and judged(app) == {}
    assert reapply(apply="true")[1]["applied"] is False  # only a JSON true writes

    assert reapply(apply=True)[1]["counts"] == {"reflected": 1}
    assert judged(app) == {(DAY, SPOT, "1"): "False"}
    before = dict(app.data)
    assert reapply(apply=True)[1]["counts"] == {"already": 1}
    assert app.data == before


def log_rows(*rows):
    out = ",".join(start.FEEDBACK_COLUMNS) + "\n"
    for r in rows:
        out += ",".join(str(r.get(c, "")) for c in start.FEEDBACK_COLUMNS) + "\n"
    return out


def test_forecast_kept_only_in_the_feedback_log_is_used(app):
    """forecast:hist expires after 90 days, the judged rows stay for 365."""
    text = log_rows({"date": DAY, "spot_name": SPOT, "days_ahead": 2, "forecast_label": "可", "actual_precip_0416_mm": 0.4,
                     "has_drying_record": False},
                    {"date": "2026-08-02", "spot_name": SPOT, "days_ahead": 2, "forecast_label": "可"})
    store_key(app, text)
    line()
    assert judged(app) == {(DAY, SPOT, "2"): "True"}
    with open(app.feedback, encoding="utf-8", newline="") as f:
        rows = list(csv.DictReader(f))
    assert len(rows) == 2 and "0.4" in [r["actual_precip_0416_mm"] for r in rows]


def store_key(fake, text):
    fake.data[start._FEEDBACK_REDIS_KEY] = json.dumps(start._redis_blob_encode(text))


@pytest.mark.parametrize("save", [web, line])
def test_unreadable_feedback_log_is_not_overwritten(app, save):
    """A failed restore must not leave Redis with only the day just written."""
    app.data[FC_KEY] = json.dumps([forecast()])
    store_key(app, log_rows({"date": "2026-07-01", "spot_name": SPOT, "days_ahead": 0, "forecast_label": "可"}))
    before, run = app.data[start._FEEDBACK_REDIS_KEY], app.run

    def flaky(command):
        if command[0] in ("GET", "EXISTS") and command[1] == start._FEEDBACK_REDIS_KEY:
            raise ConnectionError("simulated Upstash failure")
        return run(command)

    app.run = flaky
    save()
    assert app.data[start._FEEDBACK_REDIS_KEY] == before


def test_reapply_needs_the_secret_and_a_valid_range(app):
    client = start.app.test_client()
    assert client.post("/api/validation/feedback/reapply", json={"start": DAY, "end": DAY}).status_code == 401
    assert reapply(start="x")[0] == 400
    assert reapply(start="2026-01-01")[0] == 400


@pytest.mark.parametrize("apply", [False, True])
def test_reapply_does_not_fill_an_empty_store(app, apply):
    """Without the records key there is nothing to reflect, and the git copy must not be stored."""
    del app.data[start._RECORDS_REDIS_KEY]
    before = dict(app.data)
    status, body = reapply(apply=apply)
    assert status == 503 and body["status"] == "error"
    assert app.data == before


def fail_saves(fake, monkeypatch):
    """The next saves never reach Redis."""
    run = fake.run

    def flaky(command):
        if command[0] == "EVAL":
            raise ConnectionError("simulated Upstash failure")
        return run(command)

    monkeypatch.setattr(fake, "run", flaky)
    assert web()["redis_persisted"] is False
    monkeypatch.setattr(fake, "run", run)


def test_record_that_is_not_stored_is_not_reflected(app, monkeypatch):
    app.data[FC_KEY] = json.dumps([forecast()])
    fail_saves(app, monkeypatch)
    before = dict(app.data)
    for apply in (False, True):
        status, body = reapply(apply=apply)
        assert body["counts"] == {"unsaved": 1}
    assert app.data == before and judged(app) == {}

    assert web(date="2026-08-02")["status"] == "success"  # sends the unsaved one along
    assert judged(app) == {(DAY, SPOT, "1"): "False"}


def test_daily_comparison_leaves_out_a_record_that_is_not_stored(app, monkeypatch):
    monkeypatch.setattr(start, "_obs_redis_scan_keys", lambda pattern: [FC_KEY])
    seen = []
    monkeypatch.setattr(start, "_write_feedback_day", lambda *a: seen.append(a[4]) or 0)
    monkeypatch.setattr(start, "_load_nowcast_daily_summary_rows", lambda *a, **k: (
        [{"spot_name": SPOT, "coverage_pct": 100.0}], {}))
    app.data[FC_KEY] = json.dumps([forecast()])
    fail_saves(app, monkeypatch)
    start._auto_compare_precip_forecast("20260801")
    assert seen == [{}]
    web()
    start._auto_compare_precip_forecast("20260801")
    assert seen[1] == {SPOT: "完全乾燥"}


def test_reapply_is_refused_where_no_secret_is_configured(app, monkeypatch):
    monkeypatch.delenv("LINE_ADMIN_NOTIFY_SECRET")
    monkeypatch.delenv("RENDER", raising=False)
    assert reapply()[0] == 503


def test_reapply_writes_a_limited_number_of_records_per_call(app, monkeypatch):
    """Each one rewrites the whole feedback log while other saves wait."""
    monkeypatch.setattr(start, "_REAPPLY_MAX_RECORDS", 1, raising=False)
    for day in ("20260801", "20260802"):
        app.data[f"forecast:hist:{SPOT}:{day}"] = json.dumps([forecast()])
    with monkeypatch.context() as m:
        m.setattr(start, "_record_forecast_feedback", lambda *a: None)
        web(), web(date="2026-08-02")
    span = {"end": "2026-08-02", "apply": True}
    assert reapply(**span)[1]["counts"] == {"reflected": 1, "reflect": 1}
    assert reapply(**span)[1]["counts"] == {"already": 1, "reflected": 1}
    assert reapply(**span)[1]["counts"] == {"already": 2}


def stored_judgments(fake):
    raw = fake.data.get(start._FEEDBACK_REDIS_KEY)
    if raw is None:
        return set()
    rows = csv.DictReader(start._redis_blob_decode(json.loads(raw)).splitlines())
    return {r["date"] for r in rows if r["has_drying_record"] == "True"}


@pytest.mark.parametrize("worker_restarts", [False, True])
def test_reapplying_repairs_a_feedback_log_that_was_not_stored(app, monkeypatch, worker_restarts):
    """2nd review of PR #53, 3: the local file had the row, so it was "already" there for ever."""
    days = [f"2026-08-{d:02d}" for d in range(1, 4)]
    for day in days:
        app.data[f"forecast:hist:{SPOT}:{day.replace('-', '')}"] = json.dumps([forecast()])
    with monkeypatch.context() as m:
        m.setattr(start, "_record_forecast_feedback", lambda *a: None)
        for day in days:
            web(date=day)
    span = {"end": days[-1], "apply": True}
    real, calls = start._obs_redis_set, []

    def third_save_fails(key, *a, **k):
        calls.append(key)
        return False if len(calls) == 3 else real(key, *a, **k)

    with monkeypatch.context() as m:
        m.setattr(start, "_obs_redis_set", third_save_fails)
        assert reapply(**span)[1]["counts"] == {"reflected": 2, "not_persisted": 1}
    assert stored_judgments(app) == set(days[:2])
    if worker_restarts:  # gunicorn starts a new worker on the same disk
        monkeypatch.setattr(start, "_records_restore_attempted", False)

    assert reapply(end=days[-1])[1]["feedback_persisted"] is False
    assert reapply(end=days[-1])[1]["counts"] == {"not_persisted": 3}  # a dry run says so and writes nothing
    assert stored_judgments(app) == set(days[:2])
    body = reapply(**span)[1]
    assert body["counts"] == {"already": 3} and body["feedback_persisted"] is True
    assert stored_judgments(app) == set(days)
    assert reapply(end=days[-1])[1]["counts"] == {"already": 3}


def test_record_whose_save_was_confirmed_later_is_reflected(app, monkeypatch):
    app.data[FC_KEY] = json.dumps([forecast()])
    run, state = app.run, {"saved": False}

    def blackout_after_save(command):
        if state["saved"]:
            raise ConnectionError("no connection")
        reply = run(command)
        if command[0] == "EVAL":
            state["saved"] = True
            raise ConnectionError("reply lost")
        return reply

    app.run = blackout_after_save
    assert web()["redis_persisted"] is False
    app.run = run
    assert judged(app) == {}
    assert web(date="2026-08-02")["status"] == "success"
    assert judged(app) == {(DAY, SPOT, "1"): "False"}


def test_reapply_with_a_damaged_store_answers_503(app):
    app.data[start._RECORDS_REDIS_KEY] = json.dumps("H4sIbroken")
    before = dict(app.data)
    for apply in (False, True):
        assert reapply(apply=apply)[0] == 503
    assert app.data == before


def test_reapply_does_not_write_a_result_that_changed_meanwhile(app, monkeypatch):
    app.data[FC_KEY] = json.dumps([forecast()])
    with monkeypatch.context() as m:
        m.setattr(start, "_record_forecast_feedback", lambda *a: None)
        web()
    plan = start._plan_record_feedback

    def corrected_after_planning(*args):
        monkeypatch.setattr(start, "_plan_record_feedback", plan)
        text = start._redis_blob_decode(json.loads(app.data[start._RECORDS_REDIS_KEY]))
        store(app, text.replace(f"{DAY},{SPOT},完全乾燥", f"{DAY},{SPOT},ほぼ乾燥なし"))
        return plan(*args)

    monkeypatch.setattr(start, "_plan_record_feedback", corrected_after_planning)
    assert reapply(apply=True)[1]["counts"] == {"changed": 1}
    assert judged(app) == {}


def test_correction_during_the_daily_comparison_is_not_undone(app, monkeypatch):
    """2nd review of PR #53, 8: records were read first and written to the log later, unlocked."""
    app.data[FC_KEY] = json.dumps([forecast()])
    web()
    monkeypatch.setattr(start, "_obs_redis_scan_keys", lambda pattern: [FC_KEY])
    monkeypatch.setattr(start, "_load_nowcast_daily_summary_rows", lambda *a, **k: (
        [{"spot_name": SPOT, "coverage_pct": 100.0, "observed_rain_0416": False}], {}))
    real, others = start._write_feedback_day, []

    def corrected_meanwhile(*args):
        t = threading.Thread(target=web, kwargs={"result": "ほぼ乾燥なし"})
        t.start()
        t.join(0.5)
        others.append(t)
        return real(*args)

    monkeypatch.setattr(start, "_write_feedback_day", corrected_meanwhile)
    start._auto_compare_precip_forecast("20260801")
    others[0].join()
    with open(app.feedback, encoding="utf-8", newline="") as f:
        assert [r["actual_result"] for r in csv.DictReader(f)] == ["ほぼ乾燥なし"]


def test_reapplying_lets_other_saves_in_between(app, monkeypatch):
    days = [f"2026-08-{d:02d}" for d in range(1, 9)]
    with monkeypatch.context() as m:
        m.setattr(start, "_record_forecast_feedback", lambda *a: None)
        for day in days:
            web(date=day)
    plan, planned, others = start._plan_record_feedback, [], []

    def slow_plan(*args):
        if not planned:
            others.append(threading.Thread(target=save_meanwhile))
            others[0].start()
        planned.append(args[1])
        threading.Event().wait(0.05)
        return plan(*args)

    def save_meanwhile():
        with start._records_lock:
            others.append(len(planned))

    monkeypatch.setattr(start, "_plan_record_feedback", slow_plan)
    reapply(end=days[-1])
    others[0].join()
    assert len(planned) == 8 and others[1] <= 2
