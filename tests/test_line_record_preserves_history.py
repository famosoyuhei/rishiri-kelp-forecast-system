"""
Recording from LINE must never drop the records already stored in Redis.

start.py stores hoshiba_records as gzip+base64 since 2026-09-10, but
line_integration.py kept writing that blob into the CSV undecoded, so the first
LINE record after every process start replaced the whole history with one row.
The other cases here end the same way by a different route: a failed Redis read
taken for "no data", a second restore undoing local rows, and interleaved writes.
"""
import csv
import hashlib
import io
import json
import threading
import time

import pytest

import start  # noqa: E402  (import before any env monkeypatching, see test_field_cache.py)
import line_integration as li

HEADER = ",".join(start.RECORD_COLUMNS) + "\n"
HISTORY = HEADER + "".join(
    f"2026-07-{d:02d},H_1631_1434,完全乾燥,,True,,2026-07-{d:02d}T16:00:00+09:00,0,\n" for d in range(1, 21)
)
STALE_GIT_COPY = "date,name,result\n2025-08-23,H_1631_1434,完全乾燥\n"
SPOT = "H_1025_2483"


class FakeRedis:
    """Upstash REST at the HTTP level, so start.py's own helpers are exercised."""

    def __init__(self):
        self.data = {}
        self.fail = lambda command: False
        self.delay = 0

    def run(self, command):
        if self.fail(command[0]):
            raise ConnectionError("simulated Upstash failure")
        time.sleep(self.delay)
        if command[0] == "GET":
            return self.data.get(command[1])
        if command[0] == "MGET":
            return [self.data.get(key) for key in command[1:]]
        if command[0] == "EXISTS":
            return int(command[1] in self.data)
        if command[0] == "SET":
            self.data[command[1]] = command[2]
            return "OK"
        if command[0] == "EVAL" and command[1] == getattr(start, "_APPEND_FEEDBACK_LUA", None):
            _script, _numkeys, key, sha1, blob, _ttl = command[1:]
            if hashlib.sha1(self.data.get(key, "").encode()).hexdigest() != sha1:
                return "conflict"
            self.data[key] = blob
            return "saved"
        if command[0] == "EVAL":  # start._SAVE_RECORDS_LUA
            numkeys = int(command[2])
            records_key, marks_key, *saved_key = command[3:3 + numkeys]
            blob, _ttl, expected, *names = command[3 + numkeys:]
            if saved_key:
                _receipt_ttl, *names = names
                if any(key in self.data for key in saved_key):
                    return ["repeated"]
            if (self.data.get(records_key) or "") != expected:
                return ["conflict"]
            gone = [n for n in names if n in self.data.get(marks_key, {})]
            if gone:
                return ["deleted", *gone]
            self.data[records_key] = blob
            if saved_key:
                self.data[saved_key[0]] = "1"
            return ["saved"]
        if command[0] == "HDEL":
            return int(self.data.get(command[1], {}).pop(command[2], None) is not None)
        raise AssertionError(command)

    def rows(self):
        text = start._redis_blob_decode(json.loads(self.data[start._RECORDS_REDIS_KEY]))
        return list(csv.DictReader(io.StringIO(text)))


@pytest.fixture
def redis(tmp_path, monkeypatch):
    fake = FakeRedis()

    class Response:
        status_code = 200
        text = ""

        def __init__(self, body):
            self.body = body

        def json(self):
            return self.body

    monkeypatch.setenv("UPSTASH_REDIS_REST_URL", "http://upstash.test")
    monkeypatch.setenv("UPSTASH_REDIS_REST_TOKEN", "x")
    monkeypatch.setattr(start.requests, "get",
                        lambda url, **k: Response({"result": fake.run(["GET", url.split("/get/")[1]])}))
    monkeypatch.setattr(start.requests, "post",
                        lambda url, json=None, **k: Response([{"result": fake.run(c)} for c in json]))
    path = tmp_path / "hoshiba_records.csv"
    path.write_text(STALE_GIT_COPY, encoding="utf-8")
    spots = tmp_path / "hoshiba_spots.csv"
    spots.write_text(f"name,lat,lon\n{SPOT},45.1,141.2\nH_1631_1434,45.1,141.1\n", encoding="utf-8")
    monkeypatch.setattr(start, "RECORD_FILE", str(path))
    monkeypatch.setattr(li, "RECORDS_CSV", str(path))
    monkeypatch.setattr(start, "CSV_FILE", str(spots))
    monkeypatch.setattr(start, "_record_forecast_feedback", lambda *a, **k: None)
    monkeypatch.setattr(start, "_records_restore_attempted", False)
    monkeypatch.setattr(start, "_records_restore_blocked", False, raising=False)
    monkeypatch.setattr(li, "_records_restore_attempted", False, raising=False)
    monkeypatch.setattr(start.limiter, "enabled", False)
    fake.path = path
    return fake


def store(fake, text, compress=True):
    fake.data[start._RECORDS_REDIS_KEY] = json.dumps(start._redis_blob_encode(text) if compress else text)


def web_record(date="2026-08-01", name="H_1631_1434"):
    return start.app.test_client().post("/record", json={"name": name, "date": date, "result": "完全乾燥"})


@pytest.mark.parametrize("compress", [True, False])
def test_first_line_record_after_start_keeps_history(redis, compress):
    store(redis, HISTORY, compress)
    assert li.write_line_record_detailed(SPOT, "2026-08-02", "完全乾燥") == (True, True)
    assert len(redis.rows()) == 21
    assert redis.rows()[-1]["name"] == SPOT


def test_line_saves_in_the_compressed_format(redis):
    store(redis, HISTORY)
    li.write_line_record_detailed(SPOT, "2026-08-02", "完全乾燥")
    assert json.loads(redis.data[start._RECORDS_REDIS_KEY]).startswith("H4sI")


def test_line_sees_the_existing_record_of_that_day(redis):
    store(redis, HISTORY)
    assert li.read_existing_record("H_1631_1434", "2026-07-03")["result"] == "完全乾燥"


def test_line_record_keeps_web_row_that_only_reached_the_local_file(redis):
    store(redis, HISTORY)
    redis.fail = lambda op: op in ("SET", "EVAL")
    assert web_record().get_json()["redis_persisted"] is False
    redis.fail = lambda op: False
    li.write_line_record_detailed(SPOT, "2026-08-02", "完全乾燥")
    assert len(redis.rows()) == 22


@pytest.mark.parametrize("via", ["line", "web"])
def test_failed_redis_read_never_overwrites_history(redis, via):
    store(redis, HISTORY)
    redis.fail = lambda op: op in ("GET", "EXISTS")  # reads fail, writes would succeed
    if via == "line":
        assert li.write_line_record_detailed(SPOT, "2026-08-02", "完全乾燥") == (False, False)
    else:
        assert web_record().status_code == 503
    assert len(redis.rows()) == 20

    redis.fail = lambda op: False  # recovers without a restart
    if via == "line":
        assert li.write_line_record_detailed(SPOT, "2026-08-02", "完全乾燥") == (True, True)
    else:
        assert web_record().status_code == 200
    assert len(redis.rows()) == 21


def test_reading_during_a_redis_failure_does_not_backfill_stale_data(redis):
    store(redis, HISTORY)
    redis.fail = lambda op: op in ("GET", "EXISTS")
    start._load_records()
    assert len(redis.rows()) == 20


def test_unreadable_redis_value_is_left_alone(redis):
    store(redis, "H4sIbroken", compress=False)
    before = dict(redis.data)
    assert li.write_line_record_detailed(SPOT, "2026-08-02", "完全乾燥") == (False, False)
    assert web_record().status_code == 503
    assert redis.data == before
    assert redis.path.read_text(encoding="utf-8") == STALE_GIT_COPY


def test_recording_works_when_redis_has_no_records_yet(redis):
    assert li.write_line_record_detailed(SPOT, "2026-08-02", "完全乾燥") == (True, True)
    assert len(redis.rows()) == 2


def test_recording_continues_when_redis_fails_after_a_successful_restore(redis):
    store(redis, HISTORY)
    li.read_existing_record(SPOT, "2026-08-02")
    redis.fail = lambda op: True
    assert li.write_line_record_detailed(SPOT, "2026-08-02", "完全乾燥") == (True, False)


def test_simultaneous_line_and_web_records_are_all_kept(redis):
    store(redis, HISTORY)
    redis.delay = 0.02
    jobs = [threading.Thread(target=li.write_line_record_detailed, args=(SPOT, f"2026-08-{d:02d}", "完全乾燥"))
            for d in range(1, 6)]
    jobs += [threading.Thread(target=web_record, args=(f"2026-08-{d:02d}",)) for d in range(1, 6)]
    for j in jobs:
        j.start()
    for j in jobs:
        j.join()
    assert len(redis.rows()) == 30


# ---------------------------------------------------------------------------
# /delete: "has records" must not be answered from the stale git copy
# ---------------------------------------------------------------------------

@pytest.fixture
def delete(redis, monkeypatch):
    synced = []
    monkeypatch.setattr(start, "sync_all_files_from_csv",
                        lambda: synced.append(1) or {"kml": True, "js": True})
    monkeypatch.setattr(li, "SUBSCRIPTIONS_FILE", str(redis.path.parent / "subs.json"))

    def call(name):
        resp = start.app.test_client().post("/delete", json={"name": name})
        still_there = name in open(start.CSV_FILE, encoding="utf-8").read()
        assert bool(synced) is not still_there
        return resp.status_code, resp.get_json(), still_there
    return call


@pytest.mark.parametrize("break_redis", ["read_fails", "corrupt_value"])
def test_delete_spot_refused_while_records_cannot_be_checked(redis, delete, break_redis):
    """SPOT has a record only in Redis; the git copy knows nothing about it."""
    good = json.dumps(start._redis_blob_encode(HEADER + f"2026-07-01,{SPOT},完全乾燥,,True,,,0,\n"))
    redis.data[start._RECORDS_REDIS_KEY] = good
    if break_redis == "read_fails":
        redis.fail = lambda command: True
    else:
        redis.data[start._RECORDS_REDIS_KEY] = json.dumps("broken")

    status, body, still_there = delete(SPOT)
    assert (status, body["restriction_type"], still_there) == (503, "records_unavailable", True)

    # once Redis is readable again, the real reason is reported
    redis.fail = lambda command: False
    redis.data[start._RECORDS_REDIS_KEY] = good
    status, body, still_there = delete(SPOT)
    assert (status, body["block_reasons"], still_there) == (403, ["乾燥記録がある"], True)


def test_delete_spot_without_records_still_works(redis, delete):
    redis.data[start._RECORDS_REDIS_KEY] = json.dumps(start._redis_blob_encode(HISTORY))
    status, _, still_there = delete(SPOT)
    assert (status, still_there) == (200, False)


def _subs(**sub):
    return json.dumps({"user:U1": {"notify_enabled": True, **sub}})


@pytest.mark.parametrize("failure", ["read_fails", "not_an_object", "bad_entry"])
def test_delete_spot_refused_while_line_registrations_cannot_be_checked(redis, delete, failure):
    store(redis, HISTORY)
    start._records_redis_restore()  # records were read fine; only the LINE lookup fails
    good = _subs(spots=[], spot_nicknames={"浜": SPOT})
    redis.data["line_subscriptions"] = good
    if failure == "read_fails":
        redis.fail = lambda command: True
    elif failure == "not_an_object":
        redis.data["line_subscriptions"] = json.dumps(["broken"])
    else:
        redis.data["line_subscriptions"] = json.dumps({"user:U1": "broken"})

    status, body, still_there = delete(SPOT)
    assert (status, body["restriction_type"], still_there) == (503, "line_subscriptions_unavailable", True)

    redis.fail = lambda command: False
    redis.data["line_subscriptions"] = good
    status, body, still_there = delete(SPOT)
    assert (status, body["block_reasons"], still_there) == (403, ["LINE通知に登録しているユーザーがいる"], True)


def test_delete_spot_reports_records_even_if_line_lookup_fails(redis, delete):
    store(redis, HEADER + f"2026-07-01,{SPOT},完全乾燥,,True,,,0,\n")
    start._records_redis_restore()
    redis.fail = lambda command: True
    status, body, still_there = delete(SPOT)
    assert (status, body["block_reasons"], still_there) == (403, ["乾燥記録がある"], True)


def test_delete_spot_ignores_other_and_disabled_registrations(redis, delete):
    store(redis, HISTORY)
    redis.data["line_subscriptions"] = json.dumps({
        "user:U1": {"notify_enabled": True, "spots": ["H_1631_1434"], "spot_nicknames": None},
        "user:U2": {"notify_enabled": False, "spots": [SPOT]},
        "user:U3": None,
    })
    status, _, still_there = delete(SPOT)
    assert (status, still_there) == (200, False)


@pytest.mark.parametrize("via", ["line", "web"])
def test_record_deleted_while_we_retry_is_not_saved_a_second_time(redis, via):
    """The save arrives, its reply is lost, and a deletion restores the exact value we had
    read, all before the retry. Comparing the stored value alone cannot notice that."""
    store(redis, HISTORY)
    original, run = redis.data[start._RECORDS_REDIS_KEY], redis.run

    def lose_first_reply(command):
        reply = run(command)
        if command[0] == "EVAL":
            redis.run = run
            redis.data[start._RECORDS_REDIS_KEY] = original
            raise ConnectionError("reply lost")
        return reply

    redis.run = lose_first_reply
    if via == "line":
        with pytest.raises(li.RecordSupersededError):
            li.write_line_record_detailed(SPOT, "2026-08-02", "完全乾燥")
    else:
        assert web_record().status_code == 409
    assert len(redis.rows()) == 20


def test_two_records_of_the_same_spot_and_day_are_both_kept(redis):
    """Old data may hold such rows; merging with another process must not drop one."""
    twice = "2025-07-01,H_1631_1434,半乾燥\n2025-07-01,H_1631_1434,中止\n"
    store(redis, HISTORY + twice)
    run = redis.run

    def another_process_saves_first(command):
        if command[0] == "EVAL":
            redis.run = run
            store(redis, HISTORY + twice + f"2026-08-09,{SPOT},完全乾燥\n")
        return run(command)

    redis.run = another_process_saves_first
    assert web_record().status_code == 200
    rows = redis.rows()
    assert len(rows) == 24 and {r["result"] for r in rows if r["date"] == "2025-07-01"} == {"半乾燥", "中止"}


def test_local_copy_with_a_byte_order_mark(redis):
    """No stored records yet: the local file is all there is, and LINE reads it by column name."""
    redis.path.write_text("\ufeff" + STALE_GIT_COPY, encoding="utf-8")
    assert li.write_line_record_detailed(SPOT, "2026-08-02", "完全乾燥") == (True, True)
    assert [(r["date"], r["name"]) for r in redis.rows()] == [("2025-08-23", "H_1631_1434"), ("2026-08-02", SPOT)]
