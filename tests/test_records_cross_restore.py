"""
2026-12-23: regression tests for the "all drying records wiped" bug.

start.py has stored `hoshiba_records:csv` as gzip+base64 since 2026-09-10,
but line_integration.py kept writing the raw Redis value straight to
hoshiba_records.csv. The first LINE read/write in a process therefore replaced
the CSV with base64 text, and the following save pushed "just the new row"
back to Redis. Web and LINE also kept separate "already restored" latches, so
whichever ran second could clobber a record that only existed locally.

These tests drive both modules against one shared file and one fake Redis,
as in production (gunicorn --workers 1).
"""
import csv
import io

import pytest

import line_integration as li
import start

HEADER = ",".join(start.RECORD_COLUMNS) + "\n"
OLD_ROWS = (
    "2026-07-01,H_1631_1434,完全乾燥,,1,,2026-07-01T16:00:00+09:00,0,\n"
    "2026-07-02,H_2480_2198,半乾燥,霧が出た・昆布が湿り戻った,0,,2026-07-02T16:00:00+09:00,0,\n"
)
STORED_CSV = HEADER + OLD_ROWS
GIT_CSV = "date,name,result\n2025-07-29,H_1631_1434,完全乾燥\n"
KEY = start._RECORDS_REDIS_KEY


class FakeRedis:
    def __init__(self):
        self.data = {}
        self.fail_set = False
        self.sets = 0

    def get(self, key):
        return self.data.get(key)

    def set(self, key, value, ttl=None):
        if self.fail_set:
            return False
        self.sets += 1
        self.data[key] = value
        return True


@pytest.fixture
def redis(monkeypatch):
    fake = FakeRedis()
    monkeypatch.setattr(start, "_obs_redis_get", fake.get)
    monkeypatch.setattr(start, "_obs_redis_set", fake.set)
    return fake


@pytest.fixture
def records(tmp_path, monkeypatch):
    """A freshly started process: shared local file = stale git snapshot."""
    path = tmp_path / "hoshiba_records.csv"
    path.write_text(GIT_CSV, encoding="utf-8")
    spots = tmp_path / "hoshiba_spots.csv"
    spots.write_text("name,lat,lon\nH_1631_1434,45.1631,141.1434\n", encoding="utf-8")
    monkeypatch.setattr(start, "RECORD_FILE", str(path))
    monkeypatch.setattr(start, "CSV_FILE", str(spots))
    monkeypatch.setattr(start, "_record_forecast_feedback", lambda *a, **k: None)
    monkeypatch.setattr(li, "RECORDS_CSV", str(path))
    monkeypatch.setattr(li.time, "sleep", lambda s: None)
    # raising=False: these latches moved/appeared with the fix under test.
    monkeypatch.setattr(start, "_records_restore_attempted", False)
    monkeypatch.setattr(start, "_records_save_blocked", False, raising=False)
    monkeypatch.setattr(start, "_records_restore_pending_since", None)
    monkeypatch.setattr(li, "_records_restore_attempted", False, raising=False)
    return path


def _keys(csv_text):
    return {(r["date"], r["name"]) for r in csv.DictReader(io.StringIO(csv_text))}


def _redis_keys(redis):
    return _keys(start._redis_blob_decode(redis.data[KEY]))


def _web_record(date):
    return start.app.test_client().post("/record", json={
        "name": "H_1631_1434", "date": date, "result": "完全乾燥",
    }).get_json()


OLD_KEYS = {("2026-07-01", "H_1631_1434"), ("2026-07-02", "H_2480_2198")}


@pytest.mark.parametrize("stored", [
    start._redis_blob_encode(STORED_CSV),  # current format
    STORED_CSV,                            # legacy uncompressed format
], ids=["gzip", "legacy"])
def test_line_record_keeps_existing_rows(records, redis, stored):
    redis.data[KEY] = stored

    assert li.write_line_record_detailed("H_1631_1434", "2026-08-05", "完全乾燥") == (True, True)

    expected = OLD_KEYS | {("2026-08-05", "H_1631_1434")}
    assert _keys(records.read_text(encoding="utf-8")) == expected
    assert _redis_keys(redis) == expected
    # saved in start.py's compressed format, not as raw CSV
    assert start._redis_blob_decode(redis.data[KEY]) != redis.data[KEY]


def test_line_read_restores_gzip_value(records, redis):
    redis.data[KEY] = start._redis_blob_encode(STORED_CSV)

    assert li.read_existing_record("H_2480_2198", "2026-07-02")["result"] == "半乾燥"
    assert records.read_text(encoding="utf-8") == STORED_CSV


def test_web_record_then_line_record_keeps_both(records, redis):
    """The reported reproduction: /record, then one LINE confirmation."""
    redis.data[KEY] = start._redis_blob_encode(STORED_CSV)

    assert _web_record("2026-08-04")["redis_persisted"] is True
    assert li.write_line_record_detailed("H_1631_1434", "2026-08-05", "完全乾燥") == (True, True)

    assert _redis_keys(redis) == OLD_KEYS | {
        ("2026-08-04", "H_1631_1434"), ("2026-08-05", "H_1631_1434")}
    body = start.app.test_client().get("/record/H_1631_1434/2026-08-04").get_json()
    assert body["exists"] is True


@pytest.mark.parametrize("bad", [
    start._redis_blob_encode(STORED_CSV)[:-40],               # truncated blob
    "not a csv at all",
    start._redis_blob_encode("foo,bar\n1,2\n"),               # wrong header
    {"unexpected": "json"},
], ids=["truncated", "garbage", "wrong-header", "non-string"])
@pytest.mark.parametrize("via", ["line", "web"])
def test_invalid_redis_value_is_never_restored_or_overwritten(records, redis, bad, via):
    redis.data[KEY] = bad

    if via == "line":
        assert li.write_line_record_detailed("H_1631_1434", "2026-08-05", "完全乾燥") == (True, False)
        assert _web_record("2026-08-06")["redis_persisted"] is False
    else:
        assert _web_record("2026-08-06")["redis_persisted"] is False
        assert li.write_line_record_detailed("H_1631_1434", "2026-08-05", "完全乾燥") == (True, False)

    assert redis.data[KEY] == bad  # evidence kept for manual recovery
    assert redis.sets == 0
    # local rows survive, and the new records are kept locally as a last resort
    assert _keys(records.read_text(encoding="utf-8")) == {
        ("2025-07-29", "H_1631_1434"), ("2026-08-05", "H_1631_1434"), ("2026-08-06", "H_1631_1434")}


def test_line_first_restore_keeps_local_only_web_record(records, redis):
    redis.data[KEY] = start._redis_blob_encode(STORED_CSV)
    redis.fail_set = True
    assert _web_record("2026-08-04")["redis_persisted"] is False  # local-only

    redis.fail_set = False
    assert li.read_existing_record("H_1631_1434", "2026-08-04") is not None
    assert li.write_line_record_detailed("H_1631_1434", "2026-08-05", "完全乾燥") == (True, True)

    # the next successful save also rescues the earlier local-only record
    assert _redis_keys(redis) == OLD_KEYS | {
        ("2026-08-04", "H_1631_1434"), ("2026-08-05", "H_1631_1434")}


def test_web_first_restore_keeps_local_only_line_record(records, redis):
    """Same hazard in the opposite direction."""
    redis.data[KEY] = start._redis_blob_encode(STORED_CSV)
    redis.fail_set = True
    assert li.write_line_record_detailed("H_1631_1434", "2026-08-05", "完全乾燥") == (True, False)

    redis.fail_set = False
    assert _web_record("2026-08-04")["redis_persisted"] is True

    assert _redis_keys(redis) == OLD_KEYS | {
        ("2026-08-04", "H_1631_1434"), ("2026-08-05", "H_1631_1434")}


def test_failed_local_write_during_restore_blocks_save(records, redis, monkeypatch, tmp_path):
    """If the restored CSV cannot be written, the local file is stale; saving
    it would replace the good Redis copy."""
    redis.data[KEY] = good = start._redis_blob_encode(STORED_CSV)
    assert start._records_redis_restore(str(tmp_path / "missing_dir" / "x.csv")) is False

    assert _web_record("2026-08-04")["redis_persisted"] is False
    assert redis.data[KEY] == good
