"""One Render process: imports start.py from the tree given as argv[1] and runs
against the shim at argv[2] the commands it reads as JSON lines. Real restore/refresh/save code and Lua.

`barrier`: the first save (EVAL) waits until `parties` processes are about to save,
so all of them have read the same version of the records.
`lose_reply`: the save reaches Redis but its reply is lost.
`never_sent`: the save is still on its way when we give up; nothing else gets through either.
`late`: the save held back by `never_sent` arrives just before this job's own save.
`blackout`: as `lose_reply`, and nothing after it gets through either.
"""
import csv
import gzip
import json
import os
import shutil
import sys
import tempfile
import time
import types

tree, url = sys.argv[1:]
assert url.startswith("http://127.0.0.1:")
for name in ("UPSTASH_REDIS_REST_URL", "UPSTASH_REDIS_REST_TOKEN"):
    os.environ.pop(name, None)  # the rate limiter would connect to it on import
sys.path.insert(0, tree)
os.chdir(tree)
import start  # noqa: E402
import line_integration as li  # noqa: E402

os.environ.update(UPSTASH_REDIS_REST_URL=url, UPSTASH_REDIS_REST_TOKEN="test")
start.limiter.enabled = False
send = start._upstash_command
work = tempfile.mkdtemp()
held = []
# The same records compress to the same bytes at any time of day, so that nothing passes
# only because two saves were a second apart.
gzip.time = types.SimpleNamespace(time=lambda: 0)


def restart():
    """A new process after a deploy: git's CSV on disk, nothing restored yet."""
    path = os.path.join(work, "hoshiba_records.csv")
    shutil.copy(os.path.join(tree, "hoshiba_records.csv"), path)
    start.RECORD_FILE = li.RECORDS_CSV = path
    start._records_restore_attempted = start._records_restore_blocked = start._records_stale = False
    start._records_synced_csv = None
    start._records_unconfirmed = []
    start.FEEDBACK_FILE = os.path.join(work, "feedback_log.csv")


def run(job):
    state = {"armed": True}

    def command(cmd, *args, **kwargs):
        if (job.get("blackout") or job.get("never_sent")) and not state["armed"]:
            raise ConnectionError("no connection")
        if cmd[0] != "EVAL" or not state["armed"]:
            return send(cmd, *args, **kwargs)
        state["armed"] = False
        if job.get("never_sent"):
            held.append(cmd)
            raise ConnectionError("timed out")
        if job.get("late"):
            assert send(held.pop()) == ["saved"]
        if job.get("barrier"):
            send(["INCR", job["barrier"]])
            deadline = time.time() + 20
            while int(send(["GET", job["barrier"]])) < job["parties"]:
                assert time.time() < deadline, "barrier timed out"
                time.sleep(0.002)
        result = send(cmd, *args, **kwargs)
        if job.get("lose_reply") or job.get("blackout"):
            raise ConnectionError("reply lost")
        return result

    start._upstash_command = command
    if job["op"] == "restart":
        restart()
        return {}
    if job["op"] == "arrive":  # the save held back by `never_sent`
        return {"reply": send(held.pop())}
    if job["op"] == "read":
        start._load_records()
        with open(start.RECORD_FILE, encoding="utf-8", newline="") as f:
            return {"rows": [[r["date"], r["name"], r["result"], r.get("correction_count")] for r in csv.DictReader(f)]}
    if job["op"] == "web":
        resp = start.app.test_client().post("/record", json={k: job[k] for k in ("name", "date", "result")})
        body = resp.get_json()
        return {"ok": resp.status_code == 200 and body["status"] == "success" and body.get("redis_persisted") is True,
                "http": resp.status_code, "body": body}
    if job["op"] == "line":
        try:
            local, persisted = li.write_line_record_detailed(job["name"], job["date"], job["result"])
        except Exception as e:
            return {"ok": False, "error": type(e).__name__}
        return {"ok": local and persisted}
    if job["op"] == "delete":
        resp = start.app.test_client().delete(f"/record/{job['name']}/{job['date']}", headers={"X-Admin-Secret": "test"})
        return {"ok": resp.status_code == 200, "http": resp.status_code}
    raise ValueError(job["op"])


restart()
out = os.fdopen(os.dup(1), "w")
os.dup2(2, 1)  # start.py prints; keep the protocol stream clean
print("ready", file=out, flush=True)
for line in sys.stdin:
    print(json.dumps(run(json.loads(line)), ensure_ascii=False), file=out, flush=True)
shutil.rmtree(work, ignore_errors=True)
