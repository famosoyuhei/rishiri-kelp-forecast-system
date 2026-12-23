"""
A record must never be stored for a spot that Cloudflare's /delete removed from
D1, whichever way it arrives: the web form, a direct request to Render, or LINE.
Render and LINE cannot see D1; /delete leaves a mark in Redis for them.
"""
import json

import pytest

import start  # noqa: E402  (import before any env monkeypatching, see test_field_cache.py)
import line_integration as li
from test_line_record_preserves_history import (  # noqa: F401
    HISTORY, SPOT, redis, store, web_record,
)

MARKS = "spots:d1_deleted"
DAY = "2026-08-02"


def names(fake):
    return {r["name"] for r in fake.rows()}


@pytest.fixture
def stored(redis):  # noqa: F811
    store(redis, HISTORY)
    return redis


def test_web_record_for_a_deleted_spot_is_refused_and_leaves_nothing(stored):
    stored.data[MARKS] = {SPOT: "1:x"}
    resp = web_record(DAY, SPOT)
    assert resp.status_code == 400
    assert "存在しません" in resp.get_json()["message"]
    assert SPOT not in names(stored) and SPOT not in stored.path.read_text(encoding="utf-8")
    assert len(stored.rows()) == 20


def test_line_record_for_a_deleted_spot_is_refused_and_leaves_nothing(stored):
    stored.data[MARKS] = {SPOT: "1:x"}
    with pytest.raises(li.SpotDeletedError):
        li.write_line_record_detailed(SPOT, DAY, "完全乾燥")
    assert SPOT not in names(stored) and SPOT not in stored.path.read_text(encoding="utf-8")
    assert len(stored.rows()) == 20


def test_line_user_is_told_that_the_spot_is_gone(stored, monkeypatch):
    stored.data[MARKS] = {SPOT: "1:x"}
    pa = {"type": "record", "step": "confirm", "spot_id": SPOT, "nickname": "浜", "date": DAY, "result": "完全乾燥"}
    monkeypatch.setattr(li, "get_pending_action", lambda *a: pa)
    monkeypatch.setattr(li, "clear_pending_action", lambda *a: None)
    reply = li.handle_record_flow("user", "U1", "確定")
    assert "削除されている" in reply and "記録しました" not in reply


def test_other_spots_are_still_recorded(stored):
    stored.data[MARKS] = {SPOT: "1:x"}
    assert web_record(DAY).get_json()["redis_persisted"] is True
    assert li.write_line_record_detailed("H_1631_1434", "2026-08-03", "完全乾燥") == (True, True)
    assert len(stored.rows()) == 22


def test_row_kept_only_locally_does_not_come_back_after_the_spot_is_deleted(stored):
    """Redis was down for SPOT's save, so /delete saw no record of it."""
    web_record("2026-08-01")
    stored.fail = lambda command: command in ("SET", "EVAL")
    assert web_record(DAY, SPOT).get_json()["redis_persisted"] is False
    stored.fail = lambda command: False
    stored.data[MARKS] = {SPOT: "1:x"}
    assert web_record("2026-08-03").get_json()["redis_persisted"] is True
    assert names(stored) == {"H_1631_1434"}
    assert len(stored.rows()) == 22


@pytest.mark.parametrize("name", [SPOT, "H_1631_1434"])
def test_stored_records_survive_a_delete_that_is_about_to_be_refused(stored, name):
    """/delete has set its mark but not yet found SPOT's record."""
    assert web_record(DAY, SPOT).get_json()["redis_persisted"] is True
    stored.data[MARKS] = {SPOT: "1:x"}
    assert web_record("2026-08-03", name).get_json()["redis_persisted"] is True
    assert len(stored.rows()) == 22 and SPOT in names(stored)


def test_unreadable_store_drops_no_row(stored):
    web_record("2026-08-01")
    stored.data[MARKS] = {SPOT: "1:x"}
    before = json.dumps(stored.data[start._RECORDS_REDIS_KEY])
    stored.fail = lambda command: command == "GET"
    assert web_record("2026-08-03").status_code == 200  # nothing marked is involved
    stored.path.write_text(stored.path.read_text(encoding="utf-8") + f"{DAY},{SPOT},完全乾燥,,,,,0,\n", encoding="utf-8")
    after = json.dumps(stored.data[start._RECORDS_REDIS_KEY])
    assert after != before
    assert web_record("2026-08-04").get_json()["redis_persisted"] is False
    assert SPOT in stored.path.read_text(encoding="utf-8")
    assert json.dumps(stored.data[start._RECORDS_REDIS_KEY]) == after


@pytest.fixture
def adding(stored, monkeypatch):
    monkeypatch.setattr(start, "validate_terrain_for_spot", lambda lat, lon: {"valid": True})
    monkeypatch.setattr(start, "sync_all_files_from_csv", lambda: {"kml": True, "js": True})
    return stored


def add():
    return start.app.test_client().post("/add", json={"lat": 45.2222, "lon": 141.2222})


def test_adding_a_spot_on_render_removes_its_mark(adding):
    name = start.generate_spot_name(45.2222, 141.2222)
    adding.data[MARKS] = {name: "1:x"}
    assert add().status_code == 200
    assert web_record(DAY, name).get_json()["status"] == "success"


def test_spot_is_not_added_while_its_mark_cannot_be_removed(adding):
    adding.fail = lambda command: command == "HDEL"
    assert add().status_code == 503
    assert "2222" not in open(start.CSV_FILE, encoding="utf-8").read()
