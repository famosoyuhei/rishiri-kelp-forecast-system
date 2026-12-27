"""
Two Render processes (the old and the new one during a deploy) that read the same
version of the records and save at the same moment must not erase each other's
record when both reported success (T-022 P0-1).

Real redis-server, real Lua, separate OS processes. Skipped without redis-server;
test_records_other_process.py covers the same rules with a fake.

    python -m pytest tests/test_records_concurrent_processes.py -v

RECORDS_TREE=<dir> runs the same test against another checkout (used to show the
failure before the fix); RECORDS_ROUNDS sets the number of rounds.
"""
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
TREE = os.environ.get("RECORDS_TREE") or os.path.dirname(HERE)
ROUNDS = int(os.environ.get("RECORDS_ROUNDS", "10"))
KEY = "hoshiba_records:csv"
A, B = "H_1631_1434", "H_2480_2198"
sys.path.insert(0, os.path.join(HERE, "concurrency"))

pytestmark = pytest.mark.skipif(not shutil.which("redis-server"), reason="redis-server is not installed")


class Process:
    def __init__(self, url, tree=TREE):
        env = {**os.environ, "LINE_ADMIN_NOTIFY_SECRET": "test", "no_proxy": "127.0.0.1"}
        env.pop("RENDER", None)
        self.log = tempfile.TemporaryFile()
        self.proc = subprocess.Popen([sys.executable, os.path.join(HERE, "concurrency", "record_worker.py"), tree, url],
                                     stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=self.log, env=env, text=True)

    def send(self, op, **job):
        self.proc.stdin.write(json.dumps({"op": op, **job}) + "\n")
        self.proc.stdin.flush()
        return self

    def result(self):
        line = self.proc.stdout.readline()
        assert line, self.stderr()
        return json.loads(line)

    def stderr(self):
        self.proc.wait(10)
        self.log.seek(0)
        return "worker died:\n" + self.log.read().decode()[-3000:]

    def __call__(self, op, **job):
        return self.send(op, **job).result()


@pytest.fixture(scope="module")
def world():
    from upstash_shim import Redis, serve
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    server = subprocess.Popen(["redis-server", "--port", str(port), "--bind", "127.0.0.1", "--save", "",
                               "--appendonly", "no"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                              cwd=tempfile.gettempdir())
    workers = []
    try:
        for _ in range(100):
            try:
                redis = Redis(port)
                break
            except OSError:
                time.sleep(0.05)
        _shim, url = serve(port)
        workers += [Process(url) for _ in range(3)]
        for w in workers:
            assert w.proc.stdout.readline().strip() == "ready", w.stderr()
        yield redis, workers
    finally:
        for w in workers:
            w.proc.kill()
        server.kill()


def start_round(world, result="完全乾燥"):
    """One stored record (2026-07-01), which every process has read."""
    redis, workers = world
    redis("FLUSHALL")
    import start
    csv_str = ",".join(start.RECORD_COLUMNS) + f"\n2026-07-01,{A},{result},,,,2026-07-01T16:00:00+09:00,0,\n"
    redis("SET", KEY, json.dumps(start._redis_blob_encode(csv_str)))
    for w in workers:
        w("restart")
        w("read")
    return workers


def stored(reader):
    """What a process started after the saves sees."""
    reader("restart")
    return {(d, n): (r, c) for d, n, r, c in reader("read")["rows"]}


def together(*jobs):
    """Runs one job per process; each waits just before its save for the others."""
    for w, op, job in jobs:
        w.send(op, barrier="barrier", parties=len(jobs), **job)
    return [w.result() for w, _, _ in jobs]


@pytest.mark.parametrize("ops", [("web", "web"), ("line", "line"), ("web", "line")], ids="+".join)
def test_simultaneous_independent_records_are_all_kept(world, ops):
    lost = []
    for i in range(ROUNDS):
        p, q, reader = start_round(world)
        # odd rounds: same spot, other day / even rounds: other spot, same day
        second = {"name": A, "date": "2026-07-03"} if i % 2 else {"name": B, "date": "2026-07-02"}
        results = together((p, ops[0], {"name": A, "date": "2026-07-02", "result": "完全乾燥"}),
                           (q, ops[1], {**second, "result": "半乾燥"}))
        rows = stored(reader)
        print(f"round {i + 1}: success={[r['ok'] for r in results]} kept={len(rows)}/3")
        assert all(r["ok"] for r in results), results
        if len(rows) != 3:
            lost.append(i + 1)
    assert not lost, f"both saves reported success but a record is gone in {len(lost)}/{ROUNDS} rounds"


def test_three_processes(world):
    workers = start_round(world)
    results = together(*[(w, "web", {"name": A, "date": f"2026-08-0{i}", "result": "完全乾燥"})
                         for i, w in enumerate(workers, 1)])
    assert all(r["ok"] for r in results) and len(stored(workers[0])) == 4


def test_correction_and_independent_record(world):
    p, q, reader = start_round(world)
    results = together((p, "web", {"name": A, "date": "2026-07-01", "result": "半乾燥"}),
                       (q, "line", {"name": B, "date": "2026-07-02", "result": "完全乾燥"}))
    rows = stored(reader)
    assert all(r["ok"] for r in results)
    assert rows[("2026-07-01", A)][0] == "半乾燥" and ("2026-07-02", B) in rows


def test_deletion_and_independent_record(world):
    p, q, reader = start_round(world)
    results = together((p, "delete", {"name": A, "date": "2026-07-01"}),
                       (q, "web", {"name": B, "date": "2026-07-02", "result": "完全乾燥"}))
    assert all(r["ok"] for r in results)
    assert set(stored(reader)) == {("2026-07-02", B)}


def test_same_spot_and_day_is_a_conflict_not_two_records(world):
    """The one saved first stands and the other is told so, never both or none."""
    p, q, reader = start_round(world)
    results = together((p, "web", {"name": B, "date": "2026-07-02", "result": "完全乾燥"}),
                       (q, "web", {"name": B, "date": "2026-07-02", "result": "半乾燥"}))
    rows = stored(reader)
    assert len(rows) == 2 and sorted(r["http"] for r in results) == [200, 409]
    winner, = [v for r, v in zip(results, ("完全乾燥", "半乾燥")) if r["ok"]]
    assert rows[("2026-07-02", B)][0] == winner


@pytest.mark.parametrize("first", ["delete", "correct"])
def test_correction_and_deletion_of_the_same_record(world, first):
    """Both read the record; `first` saves while the other is about to. The second changes nothing."""
    p, q, reader = start_round(world)
    jobs = {"delete": ("delete", {"name": A, "date": "2026-07-01"}),
            "correct": ("web", {"name": A, "date": "2026-07-01", "result": "半乾燥"})}
    op, job = jobs.pop(first)
    (late_op, late_job), = jobs.values()
    p.send(late_op, barrier="barrier", parties=2, **late_job)
    while int(world[0]("GET", "barrier") or 0) < 1:
        time.sleep(0.002)
    assert q(op, **job)["ok"]
    world[0]("INCR", "barrier")
    assert p.result()["http"] == 409
    rows = stored(reader)
    assert rows == ({} if first == "delete" else {("2026-07-01", A): ("半乾燥", rows[("2026-07-01", A)][1])})


def test_correction_and_deletion_at_the_same_moment(world):
    p, q, reader = start_round(world)
    deleted, corrected = together((p, "delete", {"name": A, "date": "2026-07-01"}),
                                  (q, "web", {"name": A, "date": "2026-07-01", "result": "半乾燥"}))
    rows = stored(reader)
    assert sorted((deleted["http"], corrected["http"])) == [200, 409]
    assert set(rows) == (set() if deleted["ok"] else {("2026-07-01", A)})


@pytest.mark.parametrize("op", ["web", "line"])
def test_lost_reply_neither_loses_nor_doubles(world, op):
    """The save arrived but its reply did not; another process saves as well."""
    p, q, reader = start_round(world)
    p.send(op, name=A, date="2026-07-02", result="完全乾燥", barrier="barrier", parties=2, lose_reply=True)
    q.send("web", name=B, date="2026-07-02", result="完全乾燥", barrier="barrier", parties=2)
    assert p.result()["ok"] and q.result()["ok"]
    rows = stored(reader)
    assert len(rows) == 3 and float(rows[("2026-07-02", A)][1]) == 0


def test_continuous_saving_by_three_processes(world):
    """No barrier: every process saves 10 records as fast as it can."""
    workers = start_round(world)
    for i in range(1, 11):
        for w, name in zip(workers, (A, B, "H_1094_2687")):
            w.send("line" if i % 2 else "web", name=name, date=f"2026-08-{i:02d}", result="完全乾燥")
    results = [w.result() for _ in range(10) for w in workers]
    rows = stored(workers[0])
    print(f"success={sum(r['ok'] for r in results)}/30 kept={len(rows) - 1}/30")
    assert all(r["ok"] for r in results) and len(rows) == 31


@pytest.mark.parametrize("op", ["web", "line"])
def test_record_saved_without_our_knowing_and_then_deleted_stays_deleted(world, op):
    """2nd review of PR #53, 1: the reply and every check after it are lost, another process
    deletes the record, and our next save must not bring it back."""
    p, q, reader = start_round(world)
    assert not p(op, name=B, date="2026-07-02", result="完全乾燥", blackout=True)["ok"]
    assert ("2026-07-02", B) in stored(reader)
    assert q("delete", name=B, date="2026-07-02")["ok"]
    assert p("web", name=B, date="2026-07-03", result="完全乾燥")["ok"]
    assert set(stored(reader)) == {("2026-07-01", A), ("2026-07-03", B)}


def test_deletion_saved_without_our_knowing_does_not_remove_the_record_entered_again(world):
    p, q, reader = start_round(world)
    assert not p("delete", name=A, date="2026-07-01", blackout=True)["ok"]
    assert q("web", name=A, date="2026-07-01", result="半乾燥")["ok"]
    assert p("web", name=B, date="2026-07-03", result="完全乾燥")["ok"]
    assert set(stored(reader)) == {("2026-07-01", A), ("2026-07-03", B)}


def test_change_that_loses_a_conflict_writes_nothing(world):
    p, q, _ = start_round(world)
    p.send("web", name=A, date="2026-07-01", result="半乾燥", barrier="barrier", parties=2)
    while int(world[0]("GET", "barrier") or 0) < 1:
        time.sleep(0.002)
    assert q("web", name=A, date="2026-07-01", result="完全乾燥")["ok"]
    before = world[0]("GET", KEY)
    world[0]("INCR", "barrier")
    assert p.result()["http"] == 409
    assert world[0]("GET", KEY) == before


def start_round_as_saved(world):
    """As start_round(), with the records written the way a save writes them, so that adding
    a record and deleting it again leads back to the same text."""
    p, q, reader = start_round(world)
    assert q("web", name=B, date="2026-07-09", result="完全乾燥")["ok"]
    assert q("delete", name=B, date="2026-07-09")["ok"]
    p("restart")
    p("read")
    return p, q, reader


@pytest.mark.parametrize("op", ["web", "line"])
def test_save_that_arrives_late_and_is_then_deleted_stays_deleted(world, op):
    """3rd review of PR #53, 1: we checked for our unanswered save, found nothing, and only
    then did it arrive. Another process deletes it before our next save reaches Redis."""
    p, q, reader = start_round_as_saved(world)
    assert not p(op, name=B, date="2026-07-02", result="完全乾燥", never_sent=True)["ok"]
    assert set(stored(reader)) == {("2026-07-01", A)}
    p.send("web", name=B, date="2026-07-03", result="完全乾燥", late=True, barrier="barrier", parties=2)
    while int(world[0]("GET", "barrier") or 0) < 1:
        time.sleep(0.002)
    assert ("2026-07-02", B) in stored(reader)
    assert q("delete", name=B, date="2026-07-02")["ok"]
    world[0]("INCR", "barrier")
    assert p.result()["ok"]
    assert set(stored(reader)) == {("2026-07-01", A), ("2026-07-03", B)}


def test_save_that_arrives_after_everything_was_undone_changes_nothing(world):
    """Saved again with the next record, both deleted, and only then the first request arrives."""
    p, q, reader = start_round_as_saved(world)
    assert not p("web", name=B, date="2026-07-02", result="完全乾燥", never_sent=True)["ok"]
    assert p("web", name=B, date="2026-07-03", result="完全乾燥")["ok"]
    for date in ("2026-07-02", "2026-07-03"):
        assert q("delete", name=B, date=date)["ok"]
    assert p("arrive")["reply"] == ["conflict"]
    assert set(stored(reader)) == {("2026-07-01", A)}


@pytest.mark.parametrize("op", ["web", "line"])
def test_records_stored_with_a_byte_order_mark(world, op):
    """3rd review of PR #53, 2: the first column was read as "\\ufeffdate" in some places."""
    redis = world[0]
    p, q, reader = start_round(world)
    import base64
    import gzip
    text = gzip.decompress(base64.b64decode(json.loads(redis("GET", KEY)))).decode()
    redis("SET", KEY, json.dumps(base64.b64encode(gzip.compress(("\ufeff" + text).encode())).decode()))
    for w in (p, q, reader):
        w("restart")
    results = together((p, op, {"name": B, "date": "2026-07-02", "result": "完全乾燥"}),
                       (q, "web", {"name": B, "date": "2026-07-03", "result": "完全乾燥"}))
    assert all(r["ok"] for r in results)
    assert set(stored(reader)) == {("2026-07-01", A), ("2026-07-02", B), ("2026-07-03", B)}
    # the same record in both: still one winner
    redis("DEL", "barrier")
    results = together((p, "web", {"name": A, "date": "2026-07-01", "result": "半乾燥"}),
                       (q, "web", {"name": A, "date": "2026-07-01", "result": "ほぼ乾燥なし"}))
    assert sorted(r["http"] for r in results) == [200, 409]
    assert len(stored(reader)) == 3
