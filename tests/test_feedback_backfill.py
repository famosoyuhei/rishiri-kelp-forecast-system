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
    write_log(redis)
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
    assert status == 200 and out["added"] == 4 and out["drying_records"] == 1
    filled = stored_log(app)

    app.data.clear()
    app.data.update(base)
    app.feedback.unlink(missing_ok=True)
    assert start._auto_compare_precip_forecast(COMPACT, use_other_station=False) == 4
    nightly = stored_log(app)
    for rows in (filled, nightly):
        assert rows[0]["recorded_at"] == "old" and rows[0]["actual_precip_0416_mm"] == "0.10"
        for r in rows[1:]:
            assert r.pop("recorded_at")
            r["data_source"] = r["data_source"].removesuffix("_backfill")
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
        assert app.data == before and stored_log(app) == []
        return status, out["message"]

    assert broken(nowcast=None)[0] == 409
    assert broken(nowcast=snapshots(times=TIMES[1:])) == (409, "nowcast is incomplete: 71/72 expected times, 71 snapshot(s)")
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


@pytest.mark.parametrize("arrived", [False, True])
def test_an_unconfirmed_save_can_be_run_again(app, arrived):
    write_log(app, NEIGHBOUR)
    start._feedback_log_redis_restore()
    run = app.run

    def lost(command):
        if command[0] == "EVAL":
            if arrived:
                run(command)
            raise ConnectionError("simulated Upstash failure")
        return run(command)

    app.run = lost
    status, out = backfill(apply=True)
    assert status == 503 and out["status"] == "error" and "added" not in out
    assert len(stored_log(app)) == (5 if arrived else 1)
    app.run = run
    # The next writer in this process must not start from a copy without the added rows.
    assert not app.feedback.exists()
    status, out = backfill(apply=True)
    assert status == 200 and out["added"] == (0 if arrived else 4) and len(stored_log(app)) == 5


def test_only_the_administrator_and_only_past_days(app, monkeypatch):
    assert backfill(secret="wrong")[0] == 401
    today = start.datetime.now(tz=start.JST).strftime("%Y-%m-%d")
    for bad in (today, "2999-01-01", "20261215", None):
        assert backfill(date=bad)[0] == 400
    monkeypatch.delenv("LINE_ADMIN_NOTIFY_SECRET")
    assert backfill()[0] == 503
    assert stored_log(app) == []


# ── Independent review of f48249b ────────────────────────────────────────────

def raw_log(app, text):
    app.data[start._FEEDBACK_REDIS_KEY] = json.dumps(start._redis_blob_encode(text))


def log_text(*rows, columns=None):
    columns = columns or start.FEEDBACK_COLUMNS
    return "\n".join([",".join(columns)] + [",".join(str(r.get(c, "")) for c in columns) for r in rows]) + "\n"


def test_a_byte_order_mark_does_not_hide_the_other_days(app):
    raw_log(app, "\ufeff" + log_text(NEIGHBOUR))
    assert backfill()[1]["rows_to_add"] == 4
    status, out = backfill(apply=True)
    assert status == 200 and out["added"] == 4
    assert [r["date"] for r in stored_log(app)] == ["2026-12-14"] + [DAY] * 4


@pytest.mark.parametrize("text", ["not a table\n1\n", "day,spot_name,days_ahead\n2026-12-14,x,0\n",
                                  "date,spot_name\n2026-12-14,x\n"])
@pytest.mark.parametrize("write", [
    lambda: backfill(apply=True),
    lambda: start._auto_compare_precip_forecast(COMPACT),
    lambda: start._record_forecast_feedback(SPOT, DAY, "完全乾燥"),
    lambda: start._archive_and_prune_old_feedback_rows()])
def test_an_unreadable_log_is_never_overwritten(app, text, write):
    raw_log(app, text)
    before = dict(app.data)
    try:
        write()
    except RuntimeError:
        pass
    assert app.data == before


def replace_history(app, *forecasts):
    app.data[f"forecast:hist:{OTHER}:{COMPACT}"] = json.dumps(list(forecasts))


@pytest.mark.parametrize("bad", [
    {"precipitation_0416": "bad"}, {"precipitation_0416": None}, {"precipitation_0416": float("nan")},
    {"precipitation_0416": -1}, {"precipitation_0416": True}, {"precipitation_0416": ...},
    {"forecast_date": 20261214}, {"forecast_date": "2026-12-14"}, {"forecast_date": None}, {"forecast_date": ...},
    {"forecast_date": "20261216"}, {"suitability": ["good"]}])
def test_one_bad_forecast_stops_the_whole_day(app, bad):
    write_log(app, NEIGHBOUR)
    fc = {k: v for k, v in {**forecast("20261214"), **bad}.items() if v is not ...}
    replace_history(app, fc, forecast("20261215"))
    before = dict(app.data)
    for body in ({}, {"apply": True}):
        status, out = backfill(**body)
        assert status == 409 and OTHER in out["message"], out
        assert app.data == before


def test_older_forecasts_with_only_the_daily_total_are_used(app):
    fc = forecast("20261214")
    fc["precipitation"] = fc.pop("precipitation_0416") + 2
    replace_history(app, fc)
    status, out = backfill(apply=True)
    assert status == 200 and out["added"] == 3
    assert [r["forecast_precip_mm"] for r in stored_log(app) if r["spot_name"] == OTHER] == ["2.0"]


def test_repeated_forecasts_count_once_and_contradicting_ones_stop_the_day(app):
    replace_history(app, forecast("20261214"), forecast("20261214"))
    assert backfill()[1]["rows_to_add"] == 3
    replace_history(app, forecast("20261214"), forecast("20261214", 2.0))
    status, out = backfill(apply=True)
    assert status == 409 and OTHER in out["message"] and stored_log(app) == []


@pytest.mark.parametrize("value", [None, "bad", float("nan"), -0.5, True, ...])
def test_a_missing_observation_is_not_a_dry_one(app, value):
    snaps = snapshots()
    if value is ...:
        del snaps[10]["spots"][OTHER]
    else:
        snaps[10]["spots"][OTHER] = value
    app.data[f"nowcast:daily:{COMPACT}"] = json.dumps(snaps)
    before = dict(app.data)
    status, out = backfill(apply=True)
    assert status == 409 and "nowcast" in out["message"] and app.data == before


@pytest.mark.parametrize("change", ["moved", "repeated", "repeated instead of missing", "unreadable"])
def test_every_observation_time_is_needed_exactly_once(app, change):
    snaps = snapshots()
    if change == "moved":
        snaps[0]["time"] = "04:01"
    elif change == "repeated":
        snaps.append(dict(snaps[5]))
    elif change == "repeated instead of missing":
        snaps[6] = dict(snaps[5])
    else:
        snaps[6] = "x"
    app.data[f"nowcast:daily:{COMPACT}"] = json.dumps(snaps)
    status, out = backfill(apply=True)
    assert status == 409 and "nowcast" in out["message"] and stored_log(app) == []


def test_existing_rows_of_the_same_day_keep_their_text(app):
    kept = {"date": DAY, "spot_name": SPOT, "days_ahead": "1.0", "town": "NA", "district": "007",
            "actual_precip_0416_mm": "0.10", "recorded_at": "old"}
    write_log(app, kept, NEIGHBOUR)
    before = stored_log(app)
    status, out = backfill(apply=True)
    assert status == 200 and out["added"] == 3
    assert stored_log(app)[:2] == before


def test_a_copy_left_by_an_earlier_dry_run_does_not_erase_later_rows(app):
    """Another process filled in 2026-12-13 between this one's dry run and its apply."""
    write_log(app, NEIGHBOUR)
    backfill()
    write_log(app, NEIGHBOUR, {**NEIGHBOUR, "date": "2026-12-13"})
    assert backfill(apply=True)[0] == 200
    assert [r["date"] for r in stored_log(app)] == ["2026-12-14", "2026-12-13"] + [DAY] * 4


@pytest.mark.parametrize("body, source", [({}, "jma_nowcast_per_spot_backfill"),
                                          ({"observation_mismatch": True}, "jma_nowcast_per_spot_backfill_mismatch")])
def test_filled_rows_are_marked(app, body, source):
    assert backfill(**body)[1]["data_source"] == source
    assert backfill(apply=True, **body)[0] == 200
    assert {r["data_source"] for r in stored_log(app)} == {source}


def test_an_unclear_mismatch_mark_is_refused(app):
    assert backfill(apply=True, observation_mismatch="true")[0] == 400 and stored_log(app) == []


@pytest.mark.parametrize("days_ahead", ["", "x", "0.5"])
def test_an_existing_row_without_a_lead_time_stops_the_day(app, days_ahead):
    write_log(app, {"date": DAY, "spot_name": SPOT, "days_ahead": days_ahead})
    before = dict(app.data)
    assert backfill(apply=True)[0] == 409 and app.data == before


def test_an_error_while_comparing_one_forecast_saves_nothing(app, monkeypatch):
    write_log(app, NEIGHBOUR)
    before, real = dict(app.data), start._suitability_to_label
    calls = []

    def fails_on_the_last(suitability):
        calls.append(suitability)
        if len(calls) == 4:
            raise ValueError("simulated")
        return real(suitability)

    monkeypatch.setattr(start, "_suitability_to_label", fails_on_the_last)
    assert backfill(apply=True)[0] == 500 and len(calls) == 4 and app.data == before


@pytest.mark.parametrize("write", [
    lambda: start._auto_compare_precip_forecast(COMPACT),
    lambda: start._record_forecast_feedback(SPOT, DAY, "完全乾燥"),
    lambda: start._archive_and_prune_old_feedback_rows()])
def test_other_writers_also_keep_the_rows_of_a_marked_log(app, write):
    old = {**NEIGHBOUR, "date": "2020-01-01"}
    raw_log(app, "\ufeff" + log_text(old, NEIGHBOUR))
    start._feedback_log_redis_restore()
    write()
    assert "2026-12-14" in [r["date"] for r in stored_log(app)]


def test_columns_of_the_stored_log_may_be_in_another_order(app):
    columns = ["days_ahead", "extra", "spot_name", "date"] + start.FEEDBACK_COLUMNS[3:]
    raw_log(app, log_text({**NEIGHBOUR, "extra": "kept"}, columns=columns))
    assert backfill(apply=True)[0] == 200
    rows = stored_log(app)
    assert rows[0]["extra"] == "kept" and rows[0]["recorded_at"] == "old"
    assert {(r["date"], r["spot_name"], r["days_ahead"]) for r in rows[1:]} == {
        (DAY, s, d) for s in (SPOT, OTHER) for d in "01"}


# ── Independent review of 1eae9b0 ────────────────────────────────────────────

@pytest.mark.parametrize("text", [
    "date,spot_name,days_ahead\n2026-12-13,X,0,FAKE\n",
    "date,spot_name,days_ahead\n2026-12-13,X\n",
    'date,spot_name,days_ahead\n2026-12-13,"X,0\n2026-12-14,Y,0\n',
    'date,spot_name,days_ahead\n2026-12-13,"X"Y,0\n',
    "date,spot_name,days_ahead,date\n2026-12-13,X,0,2026-12-13\n",
    ""])
def test_a_malformed_log_is_not_rewritten(app, text):
    raw_log(app, text)
    before = dict(app.data)
    for body in ({}, {"apply": True}):
        assert backfill(**body)[0] == 409 and app.data == before


@pytest.mark.parametrize("line", ["2026-12-13,X,0,FAKE", '2026-12-13,"X,0'])
@pytest.mark.parametrize("write", [
    lambda: start._auto_compare_precip_forecast(COMPACT),
    lambda: start._record_forecast_feedback(SPOT, DAY, "完全乾燥")])
def test_other_writers_do_not_move_values_to_another_column(app, line, write):
    raw_log(app, "date,spot_name,days_ahead\n" + line + "\n")
    before = dict(app.data)
    try:
        write()
    except Exception:
        pass
    assert app.data == before


def test_quotes_and_line_breaks_inside_values_are_kept(app):
    raw_log(app, 'date,spot_name,days_ahead,note\n2026-12-13,X,0,"a, ""b""\nc"\n')
    assert backfill(apply=True)[0] == 200
    text = start._redis_blob_decode(json.loads(app.data[start._FEEDBACK_REDIS_KEY]))
    rows = list(csv.DictReader(text.splitlines(keepends=True)))
    assert rows[0]["note"] == 'a, "b"\nc' and len(rows) == 5


def test_a_save_by_another_process_in_between_is_not_overwritten(app):
    write_log(app, NEIGHBOUR)
    run = app.run

    def other_process_saves_first(command):
        if command[0] in ("SET", "EVAL"):
            app.run = run
            write_log(app, NEIGHBOUR, {**NEIGHBOUR, "date": "2026-12-13"})
        return run(command)

    app.run = other_process_saves_first
    status, out = backfill(apply=True)
    assert status == 409 and "another process" in out["message"]
    assert [r["date"] for r in stored_log(app)] == ["2026-12-14", "2026-12-13"]
    assert backfill(apply=True)[1]["added"] == 4 and len(stored_log(app)) == 6


@pytest.mark.parametrize("apply", [False, True])
def test_unsaved_local_rows_must_be_saved_first(app, apply):
    write_log(app, NEIGHBOUR)
    start._feedback_log_redis_restore()
    open(start._feedback_unsaved_mark(), "w").close()
    write_log(app, NEIGHBOUR, {**NEIGHBOUR, "date": "2026-12-13"})
    before, local = dict(app.data), app.feedback.read_bytes()
    assert backfill(apply=apply)[0] == 409
    assert app.data == before and app.feedback.read_bytes() == local


def test_a_missing_stored_log_is_not_recreated(app):
    write_log(app, NEIGHBOUR)
    start._feedback_log_redis_restore()
    del app.data[start._FEEDBACK_REDIS_KEY]
    before = dict(app.data)
    assert backfill(apply=True)[0] == 409 and app.data == before and app.feedback.exists()


def test_a_dry_run_never_touches_the_local_copy(app):
    write_log(app, NEIGHBOUR)
    start._feedback_log_redis_restore()
    local = app.feedback.read_bytes()
    for text in ("not a table\n1\n", log_text(NEIGHBOUR, NEIGHBOUR)):
        raw_log(app, text)
        backfill()
        assert app.feedback.read_bytes() == local
    assert [f.name for f in app.feedback.parent.iterdir() if "backfill" in f.name] == []


@pytest.mark.parametrize("mismatch, suffix", [(False, "_backfill"), (True, "_backfill_mismatch")])
def test_the_mark_survives_a_later_comparison(app, mismatch, suffix):
    backfill(apply=True, observation_mismatch=mismatch)
    for _ in range(2):
        assert start._auto_compare_precip_forecast(COMPACT) == 4
        assert [r["data_source"] for r in stored_log(app)] == ["jma_nowcast_per_spot" + suffix] * 4


def test_a_different_mark_for_a_filled_day_is_refused(app):
    backfill(apply=True)
    before = dict(app.data)
    for body in ({}, {"apply": True}):
        status, out = backfill(observation_mismatch=True, **body)
        assert status == 409 and "jma_nowcast_per_spot_backfill'" in out["message"] and app.data == before
    assert backfill()[1]["existing_sources"] == {"jma_nowcast_per_spot_backfill": 4}


def test_a_failed_replacement_does_not_claim_unsaved_rows(app, monkeypatch):
    write_log(app, NEIGHBOUR)
    start._feedback_log_redis_restore()
    before, local = dict(app.data), app.feedback.read_bytes()

    def fails(src, dst):
        raise OSError("simulated")

    monkeypatch.setattr(start.os, "replace", fails)
    with pytest.raises(OSError):
        start._auto_compare_precip_forecast(COMPACT)
    monkeypatch.undo()
    assert app.data == before and app.feedback.read_bytes() == local
    assert not (app.feedback.parent / "feedback_log.csv.unsaved").exists()


def test_the_date_must_be_written_in_full(app):
    for bad in ("2026-1-1", "2026-12-5", " 2026-12-15"):
        assert backfill(date=bad)[0] == 400
