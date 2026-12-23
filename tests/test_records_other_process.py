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

import pytest

import line_integration as li
import start

SPOT = "H_1631_1434"
OLD, OTHER, MINE = "2026-07-01", "2026-08-11", "2026-08-12"


class FakeRedis:
    def __init__(self):
        self.value, self.readable, self.writable = None, True, True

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

    def write(blob, names):
        if not fake.writable:
            raise RuntimeError("write failed")
        fake.value = blob
        return []

    path = str(tmp_path / "hoshiba_records.csv")
    monkeypatch.setattr(start, "RECORD_FILE", path)
    monkeypatch.setattr(li, "RECORDS_CSV", path)
    monkeypatch.setattr(start, "_records_restore_attempted", False)
    monkeypatch.setattr(start, "_records_restore_blocked", False)
    monkeypatch.setattr(start, "_records_synced_csv", None, raising=False)
    monkeypatch.setattr(start, "_records_stale", False, raising=False)
    monkeypatch.setattr(start, "_obs_redis_get", lambda key: fake.value if fake.readable else None)
    monkeypatch.setattr(start, "_records_set_unless_deleted", write)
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
    assert save(MINE) in [(200, {"status": "success", "redis_persisted": False,
                                 "message": f"記録が追加されました: {SPOT} ({MINE}) - 完全乾燥"}), (True, False)]
    assert set(redis.rows()) == {OLD, OTHER}
    assert start.app.test_client().get(f"/record/{SPOT}/{OLD}").get_json()["exists"] is True
    redis.readable = True
    save("2026-08-13")
    assert set(redis.rows()) == {OLD, OTHER, MINE, "2026-08-13"}
