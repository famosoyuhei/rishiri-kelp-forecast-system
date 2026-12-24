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
    """One of the two values stands, the other counts as corrected, never both or none."""
    p, q, reader = start_round(world)
    results = together((p, "web", {"name": B, "date": "2026-07-02", "result": "完全乾燥"}),
                       (q, "web", {"name": B, "date": "2026-07-02", "result": "半乾燥"}))
    rows = stored(reader)
    assert len(rows) == 2 and any(r["ok"] for r in results)
    value, corrections = rows[("2026-07-02", B)]
    winners = {v for r, v in zip(results, ("完全乾燥", "半乾燥")) if r["ok"]}
    assert value in winners
    assert int(float(corrections)) == len(winners) - 1


def test_correction_never_reports_success_for_a_deletion_that_did_not_happen(world):
    p, q, reader = start_round(world)
    deleted, corrected = together((p, "delete", {"name": A, "date": "2026-07-01"}),
                                  (q, "web", {"name": A, "date": "2026-07-01", "result": "半乾燥"}))
    rows = stored(reader)
    assert corrected["ok"] and rows[("2026-07-01", A)][0] == "半乾燥"
    if deleted["ok"]:  # then the correction was saved after it, as a record of its own
        assert len(rows) == 1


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
