"""
2026-12-23: LINE registrations live in one Redis value holding every user.
Each change reads it all, edits one entry and writes it all back. A failed read
used to look like "nobody is registered", so the write-back erased everyone
else. Upstash is faked at the HTTP level, as in
test_line_record_preserves_history.py.
"""
import json
import threading
import time

import pytest

import start  # noqa: F401  (import before env monkeypatching, see test_field_cache.py)
import line_integration as li

KEY = li._UPSTASH_REDIS_KEY
SPOT, OTHER = "H_1631_1434", "H_2480_2198"


class Upstash:
    def __init__(self, subs):
        self.value = None if subs is None else json.dumps(subs)
        self.fail_reads = 0
        self.fail_writes = []  # one flag per write, True = fail; writes past the end succeed
        self.delay = 0

    @property
    def subs(self):
        return json.loads(self.value)

    def get(self, url, **kw):
        if self.fail_reads:
            self.fail_reads -= 1
            raise ConnectionError("simulated Upstash failure")
        value = self.value
        time.sleep(self.delay)
        return self._resp({"result": value})

    def post(self, url, json=None, **kw):
        if self.fail_writes and self.fail_writes.pop(0):
            raise ConnectionError("simulated Upstash failure")
        self.value = json[0][2]
        return self._resp([{"result": "OK"}])

    @staticmethod
    def _resp(body):
        class Response:
            status_code = 200
            text = ""

            def json(self):
                return body
        return Response()


def _sub(uid, **extra):
    return {"source_id": uid, "source_type": "user", "spots": [], "areas": [],
            "notify_enabled": True, **extra}


@pytest.fixture
def upstash(tmp_path, monkeypatch):
    fake = Upstash({
        "user:U0": _sub("U0", spots=[SPOT], spot_nicknames={"浜の前": SPOT}, nogo_dates=["2099-06-25"]),
        **{f"user:U{i}": _sub(f"U{i}") for i in range(1, 5)},
    })
    monkeypatch.setenv("UPSTASH_REDIS_REST_URL", "http://upstash.test")
    monkeypatch.setenv("UPSTASH_REDIS_REST_TOKEN", "x")
    monkeypatch.setattr(li._requests, "get", fake.get)
    monkeypatch.setattr(li._requests, "post", fake.post)
    monkeypatch.setattr(li, "SUBSCRIPTIONS_FILE", str(tmp_path / "subs.json"))
    monkeypatch.setattr(li, "find_spot_by_id", lambda sid: {"name": sid, "lat": 45.1, "lon": 141.1})
    return fake


@pytest.fixture
def replies(monkeypatch):
    sent = []
    monkeypatch.setattr(li, "reply_text", lambda token, text: sent.append(text))
    monkeypatch.setattr(li, "reply_with_quick_reply", lambda token, text, qr: sent.append(text))
    return sent


def _event(uid, text=None, type_="message"):
    event = {"type": type_, "replyToken": "r", "source": {"type": "user", "userId": uid}}
    if text is not None:
        event["message"] = {"type": "text", "text": text}
    return event


def test_one_failed_read_is_retried_and_keeps_everyone(upstash, monkeypatch):
    monkeypatch.setattr(li.time, "sleep", lambda s: None)
    upstash.fail_reads = 1
    li.upsert_subscription("user", "Unew", {"notify_enabled": True})
    assert len(upstash.subs) == 6


@pytest.mark.parametrize("text", [
    "記録", "登録解除 浜の前", f"通知登録 {OTHER} 裏", f"干場登録 裏 {OTHER}", "通知解除", "沖止め 6/25", "明日",
])
@pytest.mark.parametrize("failed_reads", [2, 4, 1000])
def test_message_during_outage_changes_nothing_or_only_its_own_entry(
        upstash, replies, monkeypatch, text, failed_reads):
    """Reads may recover part-way through a command (2, 4) or never (1000)."""
    monkeypatch.setattr(li.time, "sleep", lambda s: None)
    before = upstash.subs
    upstash.fail_reads = failed_reads

    li.process_event(_event("U0", text))

    assert upstash.subs == before
    assert replies == [li._SUBS_UNAVAILABLE_TEXT]


def test_partial_outage_does_not_drop_the_users_own_spots(upstash, monkeypatch):
    """First read fails, the write-back's read works: the handler must not
    rebuild this user's list from an empty one."""
    monkeypatch.setattr(li.time, "sleep", lambda s: None)
    upstash.fail_reads = 2
    with pytest.raises(li.SubscriptionsUnavailable):
        li.handle_subscribe("user", "U0", OTHER, "裏")
    assert upstash.subs["user:U0"]["spot_nicknames"] == {"浜の前": SPOT}

    li.handle_subscribe("user", "U0", OTHER, "裏")
    assert upstash.subs["user:U0"]["spots"] == [SPOT, OTHER]
    assert upstash.subs["user:U0"]["spot_nicknames"] == {"浜の前": SPOT, "裏": OTHER}


@pytest.mark.parametrize("type_", ["follow", "join"])
def test_welcome_is_still_sent_during_outage(upstash, replies, monkeypatch, type_):
    monkeypatch.setattr(li.time, "sleep", lambda s: None)
    before, upstash.fail_reads = upstash.subs, 1000
    li.process_event(_event("Unew", type_=type_))
    assert upstash.subs == before
    assert replies == [li._WELCOME_TEXT]


@pytest.mark.parametrize("value", ["[]", '"text"', "{broken"])
def test_unreadable_value_is_not_overwritten(upstash, value):
    upstash.value = value
    with pytest.raises(li.SubscriptionsUnavailable):
        li.upsert_subscription("user", "Unew", {})
    assert upstash.value == value


def test_first_ever_registration_still_works(upstash):
    upstash.value = None
    li.upsert_subscription("user", "Unew", {"notify_enabled": True})
    assert list(upstash.subs) == ["user:Unew"]


def test_spot_label_falls_back_during_outage(upstash, monkeypatch):
    """notify_all() labels spots mid-broadcast; an outage must not abort it."""
    monkeypatch.setattr(li.time, "sleep", lambda s: None)
    upstash.fail_reads = 1000
    assert isinstance(li._get_spot_label("user", "U0", SPOT), str)


def test_simultaneous_registrations_are_all_kept(upstash):
    upstash.delay = 0.02
    threads = [threading.Thread(target=li.upsert_subscription, args=("user", f"N{i}", {})) for i in range(5)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert len(upstash.subs) == 10


DOWN = [True] * 1000


@pytest.mark.parametrize("text", [
    "記録", "登録解除 浜の前", f"通知登録 {OTHER} 裏", f"干場登録 裏 {OTHER}", "通知解除", "沖止め 6/25",
    "沖止め", "沖止め解除", "漁期開始 9/30",
])
def test_user_is_told_when_the_change_was_not_saved(upstash, replies, monkeypatch, text):
    monkeypatch.setattr(li.time, "sleep", lambda s: None)
    monkeypatch.setattr(li, "_validate_season_date", lambda *a: (li.datetime(2099, 6, 15), ""))
    before, upstash.fail_writes = upstash.subs, list(DOWN)
    li.process_event(_event("U0", text))
    assert upstash.subs == before
    assert replies == [li._SUBS_NOT_SAVED_TEXT]


def test_spot_choice_is_not_offered_when_it_cannot_be_remembered(upstash, replies, monkeypatch):
    monkeypatch.setattr(li.time, "sleep", lambda s: None)
    li.upsert_subscription("user", "U0", {"spots": [SPOT, OTHER]})
    upstash.fail_writes = list(DOWN)
    li.process_event(_event("U0", "今日"))
    assert replies == [li._SUBS_NOT_SAVED_TEXT]


def test_one_failed_write_is_retried(upstash, monkeypatch):
    monkeypatch.setattr(li.time, "sleep", lambda s: None)
    upstash.fail_writes = [True]
    li.upsert_subscription("user", "Unew", {})
    assert "user:Unew" in upstash.subs


@pytest.mark.parametrize("command", [f"通知登録 {OTHER} 裏", f"干場登録 裏 {OTHER}"])
@pytest.mark.parametrize("good_writes", [0, 1])
def test_resending_a_registration_saves_spot_and_nickname(upstash, replies, monkeypatch, command, good_writes):
    """Spot and nickname used to be two writes. If only the first landed, the
    resend answered "already registered" and the nickname was lost."""
    monkeypatch.setattr(li.time, "sleep", lambda s: None)
    upstash.fail_writes = [False] * good_writes + DOWN
    li.process_event(_event("U0", command))
    upstash.fail_writes = []
    li.process_event(_event("U0", command))
    entry = upstash.subs["user:U0"]
    assert entry["spots"] == [SPOT, OTHER]
    assert entry["spot_nicknames"] == {"浜の前": SPOT, "裏": OTHER}


@pytest.mark.parametrize("good_writes", [0, 1])
def test_resending_a_nogo_date_reply_works(upstash, replies, monkeypatch, good_writes):
    monkeypatch.setattr(li.time, "sleep", lambda s: None)
    li.set_pending_action("user", "U0", {"type": "nogo_date"})
    upstash.fail_writes = [False] * good_writes + DOWN
    li.process_event(_event("U0", "2099/6/26"))
    upstash.fail_writes = []
    if good_writes == 0:
        li.process_event(_event("U0", "2099/6/26"))
    entry = upstash.subs["user:U0"]
    assert entry["nogo_dates"] == ["2099-06-25", "2099-06-26"]
    assert entry["pending_action"] is None


def test_record_can_be_confirmed_again_after_a_failed_save(upstash, replies, monkeypatch):
    monkeypatch.setattr(li.time, "sleep", lambda s: None)
    written = []
    monkeypatch.setattr(li, "write_line_record_detailed", lambda *a: written.append(a) or (True, True))
    li.set_pending_action("user", "U0", {
        "type": "record", "step": "confirm", "nickname": "浜の前", "spot_id": SPOT,
        "date": "2026-07-01", "result": "完全乾燥"})
    upstash.fail_writes = list(DOWN)
    li.process_event(_event("U0", "確定"))
    assert (written, replies) == ([], [li._SUBS_NOT_SAVED_TEXT])
    upstash.fail_writes = []
    li.process_event(_event("U0", "確定"))
    assert len(written) == 1


@pytest.mark.parametrize("type_", ["follow", "join"])
def test_welcome_is_still_sent_when_saving_fails(upstash, replies, monkeypatch, type_):
    monkeypatch.setattr(li.time, "sleep", lambda s: None)
    upstash.fail_writes = list(DOWN)
    li.process_event(_event("Unew", type_=type_))
    assert replies == [li._WELCOME_TEXT]


@pytest.mark.parametrize("choice", ["2", "裏"])
@pytest.mark.parametrize("good_writes", [0, 1])
def test_record_spot_choice_can_be_resent(upstash, replies, monkeypatch, choice, good_writes):
    monkeypatch.setattr(li.time, "sleep", lambda s: None)
    li.upsert_subscription("user", "U0", {
        "spots": [SPOT, OTHER], "spot_nicknames": {"浜の前": SPOT, "裏": OTHER}})
    li.process_event(_event("U0", "記録"))
    upstash.fail_writes = [False] * good_writes + DOWN
    li.process_event(_event("U0", choice))
    upstash.fail_writes = []
    if good_writes == 0:
        li.process_event(_event("U0", choice))
    pending = upstash.subs["user:U0"]["pending_action"]
    assert (pending["step"], pending["spot_id"]) == ("ask_date", OTHER)
