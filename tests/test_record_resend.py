"""
A record from the device's queue may already be saved (the answer was lost), or be
older than what is stored now. Sending it again must neither count as a correction
nor overwrite a record that the user had not seen. The request says which stored
record the user had seen (seen_record), because no clock can tell how long it was
on its way.

    python -m pytest tests/test_record_resend.py -v
"""
import json
from datetime import timedelta

import pytest

import start  # noqa: E402  (import before any env monkeypatching, see test_field_cache.py)
import line_integration as li
from test_line_record_preserves_history import redis, store  # noqa: F401
from test_record_reflected_in_accuracy import DAY, SPOT, app  # noqa: F401

RAIN = {"result": "ほぼ乾燥なし", "stop_cause": "雨が降った", "did_dry": "干した", "collection_time": "07:30"}
DRY = {"result": "完全乾燥"}
REASON = {"correction_reason": "その他"}


def send(record, **extra):
    return start.app.test_client().post("/record", json={"name": SPOT, "date": DAY, **record, **extra})


def resend(record, seen=None, **extra):
    return send(record, seen_record=seen, **extra)


def stored():
    return start.app.test_client().get(f"/record/{SPOT}/{DAY}").get_json().get("record")


def delete():
    return start.app.test_client().delete(f"/record/{SPOT}/{DAY}", headers={"X-Admin-Secret": "s"})


@pytest.mark.parametrize("record", [RAIN, DRY, {**DRY, **REASON}])
def test_a_repeated_send_is_not_a_correction(app, record):  # noqa: F811
    send(record)
    first = stored()
    for _ in range(2):
        reply = resend(record)
        assert (reply.status_code, reply.get_json()["redis_persisted"]) == (200, True)
    assert stored() == first
    assert first["correction_count"] == 0


def test_a_repeated_correction_counts_once(app):  # noqa: F811
    send(RAIN)
    seen = stored()
    for _ in range(2):
        assert resend(DRY, seen, **REASON).status_code == 200
    assert (stored()["result"], stored()["correction_count"]) == ("完全乾燥", 1)


def test_a_send_that_only_reached_the_local_file_is_stored_by_the_next_one(app, monkeypatch):  # noqa: F811
    monkeypatch.setattr(start.time, "sleep", lambda s: None)
    app.fail = lambda command: command == "EVAL"
    assert send(RAIN).status_code == 503
    app.fail = lambda command: False
    assert f"{DAY},{SPOT}" not in start._stored_records_csv()
    assert resend(RAIN).get_json()["redis_persisted"] is True
    assert f"{DAY},{SPOT},ほぼ乾燥なし" in start._stored_records_csv()
    assert stored()["correction_count"] == 0


def test_a_delayed_send_does_not_replace_a_newer_record(app, monkeypatch):  # noqa: F811
    """0s entered, 1s sent, 3s someone else saves, 10s the first one arrives."""
    real = start.datetime
    began = real.now(start.JST)

    def at(seconds):
        class Clock(real):
            @classmethod
            def now(cls, tz=None):
                return (began + timedelta(seconds=seconds)).astimezone(tz)
        monkeypatch.setattr(start, "datetime", Clock)

    at(3)
    send(DRY)
    before = stored()
    at(10)
    # entered_seconds_ago is what the first version of the queue sent; it must not matter
    assert resend(RAIN, entered_seconds_ago=1).status_code == 409
    assert stored() == before
    assert (before["result"], before["correction_count"]) == ("完全乾燥", 0)


@pytest.mark.parametrize("newer", ["web", "line"])
@pytest.mark.parametrize("had_seen", [False, True])
def test_a_record_the_user_had_not_seen_is_kept(app, newer, had_seen):  # noqa: F811
    seen = None
    if had_seen:
        send({"result": "半乾燥", "stop_cause": "雨が降った"})
        seen = stored()
    if newer == "web":
        send(DRY)
    else:
        li.write_line_record_detailed(SPOT, DAY, "完全乾燥")
    before = start._stored_records_csv()
    reply = resend(RAIN, seen)
    assert (reply.status_code, reply.get_json()["restriction_type"]) == (409, "record_conflict")
    assert start._stored_records_csv() == before


def test_a_record_saved_by_another_process_during_the_send_is_kept(app, monkeypatch):  # noqa: F811
    send({"result": "半乾燥", "stop_cause": "雨が降った"})
    seen, save = stored(), start._records_redis_save

    def saved_meanwhile(df):
        theirs = start._stored_records_csv().replace(",半乾燥,雨が降った", ",完全乾燥,")
        start._upstash_command(["SET", start._RECORDS_REDIS_KEY, json.dumps(start._redis_blob_encode(theirs))])
        return save(df)

    monkeypatch.setattr(start, "_records_redis_save", saved_meanwhile)
    assert resend(RAIN, seen).status_code == 409
    assert f"{DAY},{SPOT},完全乾燥" in start._stored_records_csv()


def test_the_record_the_user_had_seen_can_be_replaced(app):  # noqa: F811
    send(RAIN)
    assert resend(DRY, stored()).status_code == 200
    assert (stored()["result"], stored()["correction_count"]) == ("完全乾燥", 1)


def test_the_answer_names_the_saved_record_as_seen(app):  # noqa: F811
    saved = send(RAIN).get_json()["record"]
    assert (saved["result"], saved["collection_time"], saved["correction_count"]) == ("ほぼ乾燥なし", "07:30", "0")
    saved = resend(DRY, saved).get_json()["record"]
    assert resend(RAIN, saved).status_code == 200
    assert stored()["correction_count"] == 2


def test_the_answer_says_whether_this_send_wrote_the_record(app):  # noqa: F811
    assert resend(RAIN).get_json()["action"] == "added"
    assert resend(RAIN).get_json()["action"] == "unchanged"
    assert resend(DRY, stored()).get_json()["action"] == "updated"
    assert send(DRY).get_json()["action"] == "updated"


def test_only_number_columns_are_compared_as_numbers(app):  # noqa: F811
    send({**RAIN, "collection_time": "07:30.0"})
    assert resend(RAIN).status_code == 409
    delete()
    send({**RAIN, "did_dry": 1})
    assert resend({**RAIN, "did_dry": 1}).get_json()["action"] == "unchanged"
    assert resend(DRY, stored()).status_code == 200


def test_a_text_that_looks_like_a_missing_number_can_be_corrected(app):  # noqa: F811
    send({**RAIN, "collection_time": "nan"})
    assert stored()["collection_time"] == "nan"
    assert resend(DRY, stored()).status_code == 200


def test_a_record_deleted_since_is_not_brought_back(app):  # noqa: F811
    send(RAIN)
    seen = stored()
    assert delete().status_code == 200
    assert resend(DRY, seen).status_code == 409
    assert stored() is None


@pytest.mark.parametrize("seen", [None, "x", 1, True, [1], {}, {"correction_count": [1]}, {"result": {"a": 1}}])
def test_an_unusable_seen_record_never_overwrites(app, seen):  # noqa: F811
    send(RAIN)
    assert resend(DRY, seen).status_code == 409
    assert stored()["result"] == "ほぼ乾燥なし"


def test_a_direct_entry_works_as_before(app):  # noqa: F811
    send(RAIN)
    send(RAIN)
    send(DRY)
    assert (stored()["result"], stored()["correction_count"]) == ("完全乾燥", 2)
