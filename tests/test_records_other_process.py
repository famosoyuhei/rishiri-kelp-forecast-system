"""
During a deploy the old and the new Render process run side by side, each with
its own copy of hoshiba_records.csv, and every save writes the whole CSV to
Redis. A process must therefore pick up what the other one stored before it
saves, or it erases those records.

The other process is played by writing to the fake Redis directly.

Run from project root:
    python -m pytest tests/test_records_other_process.py -v
"""
import csv
import io
import json

import pytest

import line_integration as li
import start

SPOT = "H_1631_1434"
OLD, OTHER, MINE = "2026-07-01", "2026-08-11", "2026-08-12"


class FakeRedis:
    def __init__(self):
        self.value, self.readable, self.writable = None, True, True
        self.just_before_save = []  # what the other process does between our read and our save

    def rows(self):
        return {r["date"]: r for r in csv.DictReader(io.StringIO(start._redis_blob_decode(self.value)))}

    def store(self, rows):
        out = io.StringIO()
        writer = csv.DictWriter(out, fieldnames=start.RECORD_COLUMNS, restval="", lineterminator="\n")
        writer.writeheader()
        writer.writerows(rows.values())
        self.value = start._redis_blob_encode(out.getvalue())

    def other_process(self, date, result="完全乾燥", recorded_at="2026-08-11T10:00:00+09:00"):
        """The other process saves a record, or deletes it when result is None."""
        rows = self.rows()
        rows.pop(date, None)
        if result:
            rows[date] = {"date": date, "name": SPOT, "result": result, "recorded_at": recorded_at}
        self.store(rows)


@pytest.fixture
def redis(tmp_path, monkeypatch):
    fake = FakeRedis()
    fake.store({OLD: {"date": OLD, "name": SPOT, "result": "完全乾燥", "recorded_at": "2026-07-01T16:00:00+09:00"}})

    def raw():
        return None if fake.value is None else json.dumps(fake.value)

    def write(blob, names, expected):  # same contract as start._SAVE_RECORDS_LUA
        if not fake.writable:
            raise RuntimeError("write failed")
        if fake.just_before_save:
            fake.just_before_save.pop(0)()
        if raw() != expected:
            return None
        fake.value = blob
        return []

    def command(cmd):
        if not fake.readable:
            raise RuntimeError("read failed")
        if cmd[0] == "MGET":  # which of our unconfirmed saves arrived: none, see write()
            return [None] * (len(cmd) - 1)
        assert cmd == ["GET", start._RECORDS_REDIS_KEY]
        return raw()

    path = str(tmp_path / "hoshiba_records.csv")
    monkeypatch.setattr(start, "RECORD_FILE", path)
    monkeypatch.setattr(li, "RECORDS_CSV", path)
    monkeypatch.setattr(start, "_records_restore_attempted", False)
    monkeypatch.setattr(start, "_records_restore_blocked", False)
    monkeypatch.setattr(start, "_records_synced_csv", None, raising=False)
    monkeypatch.setattr(start, "_records_stale", False, raising=False)
    monkeypatch.setattr(start, "_obs_redis_get", lambda key: fake.value if fake.readable else None)
    monkeypatch.setattr(start, "_records_set_unless_deleted", write)
    monkeypatch.setattr(start, "_upstash_command", command)
    monkeypatch.setattr(start, "_records_key_confirmed_absent", lambda: fake.readable and fake.value is None)
    monkeypatch.setattr(start, "_record_forecast_feedback", lambda *a, **k: None)
    monkeypatch.setattr("time.sleep", lambda s: None)
    monkeypatch.setenv("LINE_ADMIN_NOTIFY_SECRET", "s")
    start.limiter.enabled = False
    start._load_records()  # this process has read the records
    yield fake
    start.limiter.enabled = True


def web(date, result="完全乾燥"):
    resp = start.app.test_client().post("/record", json={"name": SPOT, "date": date, "result": result})
    return resp.status_code, resp.get_json()


def line(date, result="完全乾燥"):
    return li.write_line_record_detailed(SPOT, date, result)


def delete(date):
    return start.app.test_client().delete(f"/record/{SPOT}/{date}", headers={"X-Admin-Secret": "s"}).status_code


@pytest.mark.parametrize("save", [web, line])
def test_saving_keeps_a_record_the_other_process_stored(redis, save):
    redis.other_process(OTHER)
    save(MINE)
    assert set(redis.rows()) == {OLD, OTHER, MINE}


def test_deleting_keeps_a_record_the_other_process_stored(redis):
    redis.other_process(OTHER)
    assert delete(OLD) == 200
    assert set(redis.rows()) == {OTHER}


@pytest.mark.parametrize("save", [web, line])
def test_saving_keeps_the_other_process_corrections_and_deletions(redis, save):
    save(MINE)
    redis.other_process(OLD, None)
    redis.other_process(MINE, "半乾燥", "2099-01-01T00:00:00+09:00")
    save(OTHER)
    assert {d: r["result"] for d, r in redis.rows().items()} == {MINE: "半乾燥", OTHER: "完全乾燥"}


def test_reads_show_the_other_process_records(redis):
    redis.other_process(OTHER)
    assert start.app.test_client().get(f"/record/{SPOT}/{OTHER}").get_json()["exists"] is True
    assert li.read_existing_record(SPOT, OTHER) is not None


@pytest.mark.parametrize("save", [web, line])
def test_a_record_that_failed_to_persist_is_saved_with_the_next_one(redis, save):
    redis.writable = False
    save(MINE)
    redis.writable = True
    redis.other_process(OTHER)
    save("2026-08-13")
    assert set(redis.rows()) == {OLD, OTHER, MINE, "2026-08-13"}


def test_a_failed_save_does_not_undo_what_the_other_process_changed(redis):
    redis.writable = False
    web(MINE)
    redis.writable = True
    redis.other_process(OLD, None)
    redis.other_process(MINE, "半乾燥", "2099-01-01T00:00:00+09:00")
    web(OTHER)
    assert {d: r["result"] for d, r in redis.rows().items()} == {MINE: "半乾燥", OTHER: "完全乾燥"}


def test_a_deletion_that_failed_to_persist_is_not_undone(redis):
    redis.writable = False
    delete(OLD)
    redis.writable = True
    redis.other_process(OTHER)
    web(MINE)
    assert set(redis.rows()) == {OTHER, MINE}


@pytest.mark.parametrize("save", [web, line])
def test_nothing_is_overwritten_while_the_stored_records_cannot_be_read(redis, save):
    redis.other_process(OTHER)
    redis.readable = False
    if save is web:
        status, body = web(MINE)
        assert status == 503 and body["status"] == "error" and body["redis_persisted"] is False
    else:
        assert line(MINE) == (True, False)
    assert set(redis.rows()) == {OLD, OTHER}
    assert start.app.test_client().get(f"/record/{SPOT}/{OLD}").get_json()["exists"] is True
    redis.readable = True
    save("2026-08-13")
    assert set(redis.rows()) == {OLD, OTHER, MINE, "2026-08-13"}


# --- the other process saves between our read and our save (T-022 P0-1) ---

LATER, EARLIER = "2099-01-01T00:00:00+09:00", "2020-01-01T00:00:00+09:00"


@pytest.mark.parametrize("save", [web, line])
def test_independent_record_saved_in_between_is_kept(redis, save):
    redis.just_before_save = [lambda: redis.other_process(OTHER), lambda: redis.other_process("2026-08-13")]
    assert save(MINE)[0] in (200, True)
    assert set(redis.rows()) == {OLD, OTHER, "2026-08-13", MINE}
    assert start._records_synced_raw == json.dumps(redis.value)


@pytest.mark.parametrize("theirs_at", [EARLIER, LATER, "", "same"])
def test_record_changed_in_between_is_kept_and_ours_is_not_reported_as_saved(redis, monkeypatch, theirs_at):
    """Whatever the clocks say: we answered a question about a record that has changed since."""
    if theirs_at == "same":
        class Now(start.datetime):
            @classmethod
            def now(cls, tz=None):
                return cls(2026, 8, 12, 17, 0, 0, tzinfo=tz)
        monkeypatch.setattr(start, "datetime", Now)
        monkeypatch.setattr(li, "datetime", Now)
        theirs_at = "2026-08-12T17:00:00+09:00"

    def theirs(date):
        return [lambda: redis.other_process(date, "半乾燥", theirs_at)]

    redis.just_before_save = theirs(MINE)
    status, body = web(MINE)
    assert status == 409 and body["status"] == "error"
    assert redis.rows()[MINE]["result"] == "半乾燥"

    redis.just_before_save = theirs(OTHER)
    with pytest.raises(li.RecordSupersededError):
        line(OTHER)
    assert redis.rows()[OTHER]["result"] == "半乾燥"

    redis.just_before_save = theirs(OLD)
    assert delete(OLD) == 409
    assert redis.rows()[OLD]["result"] == "半乾燥"

    assert web(MINE)[0] == 200  # doing it again, now knowing the other value, is a correction
    assert redis.rows()[MINE]["result"] == "完全乾燥" and float(redis.rows()[MINE]["correction_count"]) == 1


@pytest.mark.parametrize("field,value", [("collection_time", "16:00"), ("stop_cause", "雨"), ("did_dry", "False"),
                                         ("correction_reason", "x"), ("correction_count", "3")])
def test_difference_in_any_field_is_a_conflict(redis, monkeypatch, field, value):
    """Same spot, day, result and second, but e.g. another collection time (review of PR #53, 1)."""
    class Now(start.datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2026, 8, 12, 17, 0, 0, tzinfo=tz)

    monkeypatch.setattr(start, "datetime", Now)

    def other():
        rows = redis.rows()
        rows[MINE] = {"date": MINE, "name": SPOT, "result": "完全乾燥", "collection_time": "15:00",
                      "recorded_at": "2026-08-12T17:00:00+09:00", "correction_count": "0", field: value}
        redis.store(rows)

    redis.just_before_save = [other]
    resp = start.app.test_client().post(
        "/record", json={"name": SPOT, "date": MINE, "result": "完全乾燥", "collection_time": "15:00"})
    assert resp.status_code == 409
    assert redis.rows()[MINE][field] == value


@pytest.mark.parametrize("save", [web, line])
def test_correcting_a_record_deleted_in_between_does_not_bring_it_back(redis, save):
    redis.just_before_save = [lambda: redis.other_process(OLD, None)]
    if save is web:
        assert web(OLD, "半乾燥")[0] == 409
    else:
        with pytest.raises(li.RecordSupersededError):
            line(OLD)
    assert redis.rows() == {}
    assert save(OLD)[0] in (200, True)  # entering it again on purpose works
    assert set(redis.rows()) == {OLD}


def test_unsaved_change_does_not_undo_a_later_change_of_the_same_record(redis):
    redis.writable = False
    assert web(OLD, "半乾燥")[0] == 503
    redis.writable = True
    redis.other_process(OLD, None)
    assert web(MINE)[0] == 200
    assert set(redis.rows()) == {MINE}


@pytest.mark.parametrize("ours,theirs", [("1234567", "1234568"), ("0.1", "0.10"), ("1e3", "1000"), ("09:30", "9:30"),
                                         ("nan", ""), ("NaN", "nan"), ("inf", "Infinity")])
def test_texts_that_look_like_numbers_are_compared_as_written(redis, ours, theirs):
    """2nd review of PR #53, 2."""
    def other():
        rows = redis.rows()
        rows[MINE] = {"date": MINE, "name": SPOT, "result": "完全乾燥", "collection_time": theirs}
        redis.store(rows)

    redis.just_before_save = [other]
    # same second or not makes no difference to this helper: only collection_time may differ
    row = {"date": MINE, "name": SPOT, "result": "完全乾燥"}
    assert start._record_version([{**row, "collection_time": ours}]) \
        != start._record_version([{**row, "collection_time": theirs}])
    resp = start.app.test_client().post(
        "/record", json={"name": SPOT, "date": MINE, "result": "完全乾燥", "collection_time": ours})
    assert resp.status_code == 409
    assert redis.rows()[MINE]["collection_time"] == theirs


@pytest.mark.parametrize("value", ["1234567", "09:30", "nan", "NA", "1e3"])
def test_collection_time_is_stored_as_entered(redis, value):
    start.app.test_client().post(
        "/record", json={"name": SPOT, "date": MINE, "result": "完全乾燥", "collection_time": value})
    web(OTHER)  # reads the file with pandas and writes it again
    assert redis.rows()[MINE]["collection_time"] == value


def test_large_whole_numbers_are_told_apart():
    a, b = ([{"correction_count": n}] for n in ("9007199254740992", "9007199254740993"))
    assert start._record_version(a) != start._record_version(b)


def test_numbers_rewritten_by_pandas_are_no_change(redis):
    header = ",".join(start.RECORD_COLUMNS)
    before = f"{header}\n{OLD},{SPOT},完全乾燥,,1,,t,0,\n"
    after = f"{header}\n{OLD},{SPOT},完全乾燥,,1.0,,t,0.0,\n"
    assert start._unsaved_record_keys(after, before) == set()


def test_record_deleted_in_between_stays_deleted(redis):
    redis.just_before_save = [lambda: redis.other_process(OLD, None)]
    web(MINE)
    assert set(redis.rows()) == {MINE}


def test_gives_up_without_success_when_every_save_conflicts(redis):
    n = iter(range(1000))
    redis.just_before_save = [lambda: redis.other_process(OTHER, recorded_at=f"2026-08-11T10:{next(n):02d}:00+09:00")] * 50
    status, body = web(MINE)
    assert status == 503 and body["redis_persisted"] is False
    assert MINE not in redis.rows()
    redis.just_before_save = []
    web("2026-08-13")  # nothing was lost meanwhile
    assert set(redis.rows()) == {OLD, OTHER, MINE, "2026-08-13"}


def test_first_save_to_an_empty_store_keeps_what_another_process_put_there(redis, monkeypatch):
    """The git copy is written to an empty Redis; the other process gets there first."""
    seed = redis.value
    redis.value = None
    monkeypatch.setattr(start, "_records_restore_attempted", False)

    def other():
        redis.value = seed
        redis.other_process(OTHER)

    redis.just_before_save = [other]
    assert web(MINE)[0] == 200
    assert set(redis.rows()) == {OLD, OTHER, MINE}


def test_carried_over_record_is_reflected_when_it_is_finally_saved(redis, monkeypatch):
    seen = []
    monkeypatch.setattr(start, "_record_forecast_feedback", lambda name, date, result: seen.append(date))
    redis.writable = False
    web(MINE)
    assert seen == []
    redis.writable = True
    line(OTHER)
    assert sorted(seen) == sorted([MINE, OTHER])
