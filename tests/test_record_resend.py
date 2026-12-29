"""
A record from the device's queue may already be saved (the answer was lost), or be
older than what is stored now. Sending it again must neither count as a correction
nor overwrite the newer record.

    python -m pytest tests/test_record_resend.py -v
"""
from datetime import datetime, timedelta

import pytest

import start  # noqa: E402  (import before any env monkeypatching, see test_field_cache.py)
import line_integration as li
from test_line_record_preserves_history import redis, store  # noqa: F401
from test_record_reflected_in_accuracy import DAY, SPOT, app  # noqa: F401

RAIN = {"result": "ほぼ乾燥なし", "stop_cause": "雨が降った", "did_dry": "干した", "collection_time": "07:30"}
DRY = {"result": "完全乾燥"}


def send(record, ago=None, **extra):
    body = {"name": SPOT, "date": DAY, **record, **extra}
    if ago is not None:
        body["entered_seconds_ago"] = ago
    return start.app.test_client().post("/record", json=body)


def stored():
    return start.app.test_client().get(f"/record/{SPOT}/{DAY}").get_json().get("record")


@pytest.mark.parametrize("record", [RAIN, DRY])
def test_a_repeated_send_is_not_a_correction(app, record):  # noqa: F811
    send(record)
    first = stored()
    for _ in range(2):
        reply = send(record, ago=120)
        assert (reply.status_code, reply.get_json()["redis_persisted"]) == (200, True)
    assert stored() == first
    assert first["correction_count"] == 0


def test_a_repeated_correction_counts_once(app):  # noqa: F811
    send(RAIN)
    reason = {"correction_reason": "その他"}
    send(DRY, ago=0, **reason)
    send(DRY, ago=60, **reason)
    assert (stored()["result"], stored()["correction_count"]) == ("完全乾燥", 1)


def test_a_send_that_only_reached_the_local_file_is_stored_by_the_next_one(app, monkeypatch):  # noqa: F811
    monkeypatch.setattr(start.time, "sleep", lambda s: None)
    app.fail = lambda command: command == "EVAL"
    assert send(RAIN).status_code == 503
    app.fail = lambda command: False
    assert SPOT not in start._stored_records_csv() or DAY not in start._stored_records_csv()
    assert send(RAIN, ago=60).get_json()["redis_persisted"] is True
    assert f"{DAY},{SPOT},ほぼ乾燥なし" in start._stored_records_csv()
    assert stored()["correction_count"] == 0


@pytest.mark.parametrize("newer", ["web", "line"])
def test_an_older_entry_does_not_replace_a_newer_record(app, newer):  # noqa: F811
    if newer == "web":
        send(DRY)
    else:
        li.write_line_record_detailed(SPOT, DAY, "完全乾燥")
    before = stored()
    reply = send(RAIN, ago=3600)
    assert reply.status_code == 409
    assert reply.get_json()["restriction_type"] == "record_conflict"
    assert stored() == before


def test_a_newer_entry_replaces_an_older_record(app, monkeypatch):  # noqa: F811
    send(RAIN)
    real = start.datetime

    class Later(real):
        @classmethod
        def now(cls, tz=None):
            return real.now(tz) + timedelta(hours=2)
    monkeypatch.setattr(start, "datetime", Later)
    assert send(DRY, ago=3600).status_code == 200
    assert (stored()["result"], stored()["correction_count"]) == ("完全乾燥", 1)


def test_a_direct_entry_works_as_before(app):  # noqa: F811
    send(RAIN)
    send(RAIN)
    assert stored()["correction_count"] == 1


@pytest.mark.parametrize("ago", ["60", True, -5, float("nan"), None, [1]])
def test_an_unusable_age_is_ignored(app, ago):  # noqa: F811
    send(RAIN)
    assert send(DRY, entered_seconds_ago=ago).status_code == 200


@pytest.mark.parametrize("ago", [1e300, float("inf")])
def test_a_huge_age_is_just_old(app, ago):  # noqa: F811
    send(RAIN)
    assert send(DRY, ago=ago).status_code == 409


@pytest.mark.parametrize("recorded_at,newer", [
    (None, False), (float("nan"), False), ("", False), ("not a time", False),
    ("2026-08-01T10:00:00+09:00", False), ("2026-08-01T12:00:01+09:00", True), ("2026-08-01 12:00:01", True),
])
def test_records_without_a_time_can_be_replaced(recorded_at, newer):
    entered = datetime(2026, 8, 1, 12, tzinfo=start.JST)
    assert start._changed_after({"recorded_at": recorded_at}, entered) is newer
