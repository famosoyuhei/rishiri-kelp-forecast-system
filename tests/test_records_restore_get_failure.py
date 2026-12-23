"""
2026-12-23: _obs_redis_get() returns None both for "key missing" and "request
failed". A single failed GET on the first restore after boot used to be taken
as "Redis is empty", so the stale git CSV plus one new row was saved over the
real data. These tests mock HTTP (not the helpers) to cover that distinction.
"""
import csv
import io
import json

import pytest

import line_integration as li
import start

KEY = start._RECORDS_REDIS_KEY
HEADER = ",".join(start.RECORD_COLUMNS) + "\n"
STORED_CSV = HEADER + (
    "2026-07-01,H_1631_1434,完全乾燥,,1,,2026-07-01T16:00:00+09:00,0,\n"
    "2026-07-02,H_2480_2198,半乾燥,,0,,2026-07-02T16:00:00+09:00,0,\n"
)
GIT_CSV = "date,name,result\n2025-07-29,H_1631_1434,完全乾燥\n"
STORED = {("2026-07-01", "H_1631_1434"), ("2026-07-02", "H_2480_2198")}


class Resp:
    def __init__(self, body, status=200):
        self.status_code = status
        self._body = body

    def json(self):
        return self._body


class FakeUpstash:
    """REST API fake. `down` = every request errors; `fail_gets` = next N GETs do."""

    def __init__(self):
        self.data = {}
        self.down = False
        self.fail_gets = 0

    def get(self, url, **kw):
        if self.down or self.fail_gets:
            self.fail_gets = max(0, self.fail_gets - 1)
            return Resp({"error": "unavailable"}, 503)
        return Resp({"result": self.data.get(url.split("/get/", 1)[1])})

    def post(self, url, json=None, **kw):
        if self.down:
            raise start.requests.exceptions.ConnectionError("down")
        out = []
        for cmd in json:
            if cmd[0] == "SET":
                self.data[cmd[1]] = cmd[2]
                out.append({"result": "OK"})
            elif cmd[0] == "EXISTS":
                out.append({"result": int(cmd[1] in self.data)})
        return Resp(out)

    def rows(self):
        text = start._redis_blob_decode(json.loads(self.data[KEY]))
        return {(r["date"], r["name"]): r for r in csv.DictReader(io.StringIO(text))}


@pytest.fixture
def upstash(tmp_path, monkeypatch):
    fake = FakeUpstash()
    monkeypatch.setenv("UPSTASH_REDIS_REST_URL", "http://upstash.test")
    monkeypatch.setenv("UPSTASH_REDIS_REST_TOKEN", "t")
    monkeypatch.setattr(start.requests, "get", fake.get)
    monkeypatch.setattr(start.requests, "post", fake.post)
    monkeypatch.setattr(li.time, "sleep", lambda s: None)
    path = tmp_path / "hoshiba_records.csv"
    path.write_text(GIT_CSV, encoding="utf-8")
    spots = tmp_path / "hoshiba_spots.csv"
    spots.write_text("name,lat,lon\nH_1631_1434,45.1631,141.1434\n", encoding="utf-8")
    monkeypatch.setattr(start, "RECORD_FILE", str(path))
    monkeypatch.setattr(start, "CSV_FILE", str(spots))
    monkeypatch.setattr(li, "RECORDS_CSV", str(path))
    monkeypatch.setattr(start, "_record_forecast_feedback", lambda *a, **k: None)
    monkeypatch.setattr(start, "_records_restore_attempted", False)
    monkeypatch.setattr(start, "_records_save_blocked", False)
    monkeypatch.setattr(start, "_records_restore_pending_since", None, raising=False)
    fake.path = path
    fake.data[KEY] = json.dumps(start._redis_blob_encode(STORED_CSV))
    return fake


def _record(via, date):
    """Record one row; return whether it was reported as persisted."""
    if via == "line":
        local_ok, persisted = li.write_line_record_detailed("H_1631_1434", date, "完全乾燥")
        assert local_ok
        return persisted
    return start.app.test_client().post("/record", json={
        "name": "H_1631_1434", "date": date, "result": "完全乾燥"}).get_json()["redis_persisted"]


via = pytest.mark.parametrize("via", ["line", "web"])


@via
def test_single_failed_get_is_retried(upstash, via):
    upstash.fail_gets = 1
    assert _record(via, "2026-08-05") is True
    assert set(upstash.rows()) == STORED | {("2026-08-05", "H_1631_1434")}


@via
def test_outage_never_overwrites_redis_then_recovers_and_merges(upstash, via):
    before = upstash.data[KEY]
    upstash.down = True
    assert _record(via, "2026-08-05") is False
    assert upstash.data[KEY] == before

    upstash.down = False
    # Redis is back: the next record restores, and rescues the outage-time row.
    assert _record(via, "2026-08-06") is True
    assert set(upstash.rows()) == STORED | {
        ("2026-08-05", "H_1631_1434"), ("2026-08-06", "H_1631_1434")}


@via
def test_get_fails_but_writes_work(upstash, via):
    """The dangerous half-outage: reads fail while SET would succeed."""
    before = upstash.data[KEY]
    upstash.fail_gets = 100
    assert _record(via, "2026-08-05") is False
    assert upstash.data[KEY] == before


def test_recovery_on_plain_read_pushes_outage_rows_to_redis(upstash):
    upstash.down = True
    _record("web", "2026-08-05")
    upstash.down = False

    assert li.read_existing_record("H_2480_2198", "2026-07-02") is not None
    assert set(upstash.rows()) == STORED | {("2026-08-05", "H_1631_1434")}


def test_outage_time_correction_wins_over_redis_row(upstash):
    upstash.down = True
    li.write_line_record_detailed("H_1631_1434", "2026-07-01", "ほぼ乾燥なし", "雨が降った")
    upstash.down = False
    li.read_existing_record("H_1631_1434", "2026-07-01")

    rows = upstash.rows()
    assert set(rows) == STORED
    assert rows[("2026-07-01", "H_1631_1434")]["result"] == "ほぼ乾燥なし"


@via
def test_genuinely_missing_key_still_bootstraps_redis(upstash, via):
    del upstash.data[KEY]
    assert _record(via, "2026-08-05") is True
    assert set(upstash.rows()) == {("2025-07-29", "H_1631_1434"), ("2026-08-05", "H_1631_1434")}


def test_recovery_cannot_interleave_with_a_record_in_progress(upstash):
    """A background thread recovering mid-request must not unblock saving of
    the stale data that request already loaded."""
    import threading
    upstash.down = True
    real_read, seen = start.pd.read_csv, []

    def read_csv(path, *a, **k):
        df = real_read(path, *a, **k)
        if str(path) == str(upstash.path) and not seen:
            upstash.down = False
            t = threading.Thread(target=start._records_redis_restore)
            seen.append(t)
            t.start()
            t.join(0.3)
        return df

    start.pd.read_csv = read_csv
    try:
        _record("web", "2026-08-05")
    finally:
        start.pd.read_csv = real_read
    seen[0].join(5)
    assert set(upstash.rows()) == STORED | {("2026-08-05", "H_1631_1434")}
