"""
Tests for hoshiba_records.csv's Redis persistence (2026-08-04 emergency fix).

Background: /record wrote only to Render's ephemeral local disk, with no
Redis backup (unlike forecast_history and feedback_log.csv, which already
had this fix). Every redeploy silently wiped whatever drying records had
been submitted since the last deploy -- discovered after a full season of
user-submitted records had likely already been lost this way.

Covers:
  - _records_redis_save() / _records_redis_restore(): same whole-CSV-as-a-
    string pattern already used for feedback_log.csv
  - _load_records(): restores from Redis when the local file is missing,
    and backfills Redis when Redis is empty but local data exists
  - add_record(): writes through to Redis on every save, not just the local file
  - delete_spot(): the "has drying records" block-reason check goes through
    _load_records() (Redis-aware), not a direct file read
  - _redis_blob_encode()/_redis_blob_decode() (2026-09-10 fix): the CSV blob
    is now gzip+base64 compressed before being sent to Redis, because
    feedback_log.csv grew past Upstash's free-tier 10MB "Max Request Size"
    limit and every save had been silently failing since 2026-09-01 (see
    test_records_feedback_integrity_check.py and the Upstash warning
    emails). Decode falls back to returning the input unchanged when it
    isn't valid gzip+base64, so pre-2026-09-10 uncompressed Redis values
    restore correctly too.

Run from project root:
    python -m pytest tests/test_records_persistence.py -v
"""
from unittest.mock import patch, MagicMock

import pytest

# Import start.py exactly once, here, before any test's monkeypatched env vars
# could be active (see tests/test_field_cache.py for the full rationale --
# Flask-Limiter reads UPSTASH_REDIS_REST_URL at module import time).
import start  # noqa: E402


SAMPLE_CSV = (
    "date,name,result,stop_cause,did_dry,collection_time,recorded_at,correction_count,correction_reason\n"
    "2026-07-01,H_1631_1434,完全乾燥,,True,15:00,2026-07-01T16:00:00+09:00,0,\n"
)


@pytest.fixture
def record_file(tmp_path, monkeypatch):
    path = tmp_path / "hoshiba_records.csv"
    monkeypatch.setattr(start, "RECORD_FILE", str(path))
    # _records_restore_attempted is a per-process "already tried" latch (see
    # 2026-08-08 fix below) -- reset it per test so each test gets a fresh restore attempt.
    monkeypatch.setattr(start, "_records_restore_attempted", False)
    return path


# ---------------------------------------------------------------------------
# _redis_blob_encode / _redis_blob_decode (2026-09-10 fix)
# ---------------------------------------------------------------------------

def test_redis_blob_round_trips():
    assert start._redis_blob_decode(start._redis_blob_encode(SAMPLE_CSV)) == SAMPLE_CSV


def test_redis_blob_encode_shrinks_repetitive_csv_well_below_10mb():
    """The exact regression: feedback_log.csv had grown to 8,829,889 chars
    (8.8MB) -- close enough to Upstash's free-tier 10MB request-size cap
    that every SET since 2026-09-01 was silently failing. CSV text is highly
    repetitive (dates, True/False, spot IDs), so gzip should compress it
    to a small fraction of the original, restoring plenty of headroom."""
    big_csv = SAMPLE_CSV.split("\n")[0] + "\n" + "2026-07-01,H_1631_1434,完全乾燥,,True,15:00,2026-07-01T16:00:00+09:00,0,\n" * 200_000
    assert len(big_csv) > 8_000_000

    blob = start._redis_blob_encode(big_csv)

    assert len(blob) < 1_000_000  # compressed well under the 10MB limit
    assert start._redis_blob_decode(blob) == big_csv


def test_redis_blob_decode_falls_back_to_input_for_legacy_uncompressed_values():
    """Values saved before 2026-09-10 are plain uncompressed CSV strings,
    not valid gzip+base64 -- decode must return them unchanged rather than
    raising, so restore doesn't break on data written by the old code."""
    assert start._redis_blob_decode(SAMPLE_CSV) == SAMPLE_CSV


# ---------------------------------------------------------------------------
# _records_redis_save / _records_redis_restore
# ---------------------------------------------------------------------------

def _redis_down(blob, names, expected):
    raise ConnectionError("simulated Upstash failure")


def test_records_redis_save_writes_csv_string_with_long_ttl(monkeypatch):
    calls = []
    monkeypatch.setattr(
        start, "_upstash_command",
        lambda command: calls.append(command) or ["saved"],
    )
    df = start.pd.DataFrame([{"date": "2026-07-01", "name": "H_1631_1434", "result": "完全乾燥"}])

    ok = start._records_redis_save(df)

    assert ok is True
    assert len(calls) == 1
    _eval, _script, _numkeys, key, _marks, _receipt, data, ttl, _expected, _receipt_ttl, *names = calls[0]
    ttl = int(ttl)
    assert key == start._RECORDS_REDIS_KEY
    assert names == ["H_1631_1434"]
    # 2026-09-10: gzip+base64で圧縮して送るため、生データではなくデコードして確認する
    assert "H_1631_1434" in start._redis_blob_decode(data)
    assert ttl == start._RECORDS_REDIS_TTL
    assert ttl >= 365 * 24 * 3600  # must survive at least a year, not the 90-day obs TTL


def test_records_redis_save_returns_false_and_logs_on_redis_failure(monkeypatch):
    monkeypatch.setattr(start, "_records_set_unless_deleted", _redis_down)
    df = start.pd.DataFrame([{"date": "2026-07-01", "name": "H_1631_1434", "result": "完全乾燥"}])

    ok = start._records_redis_save(df)

    assert ok is False


def test_records_redis_restore_overwrites_stale_git_committed_file(record_file, monkeypatch):
    """2026-08-08 regression: hoshiba_records.csv is checked into git, so a
    freshly-deployed container always has *some* local file on disk (the
    stale git snapshot) -- it is never actually "missing". The old
    os.path.exists(RECORD_FILE) guard treated that as "already restored"
    and silently skipped Redis forever, making every 2026 record invisible
    on any new deploy even though Redis had the up-to-date data all along.
    Restore must overwrite the local file with Redis's content regardless
    of whether a (possibly stale, git-sourced) local file already exists."""
    record_file.write_text("date,name,result\n2025-08-23,H_1631_1434,完全乾燥\n", encoding="utf-8")
    monkeypatch.setattr(start, "_obs_redis_get", lambda key: SAMPLE_CSV)

    restored = start._records_redis_restore()

    assert restored is True
    assert record_file.read_text(encoding="utf-8") == SAMPLE_CSV


def test_records_redis_restore_only_runs_once_per_process(record_file, monkeypatch):
    """The restore should hit Redis at most once per process lifetime, not
    on every _load_records() call -- otherwise every request pays a Redis
    round trip. A module-level "already attempted" flag replaces the old
    (broken) os.path.exists() check for this purpose."""
    redis_get = MagicMock(return_value=SAMPLE_CSV)
    monkeypatch.setattr(start, "_obs_redis_get", redis_get)

    first = start._records_redis_restore()
    second = start._records_redis_restore()

    assert first is True
    assert second is False
    redis_get.assert_called_once()


def test_records_redis_restore_writes_file_from_redis_when_local_missing(record_file, monkeypatch):
    assert not record_file.exists()
    monkeypatch.setattr(start, "_obs_redis_get", lambda key: SAMPLE_CSV)

    restored = start._records_redis_restore()

    assert restored is True
    assert record_file.exists()
    assert record_file.read_text(encoding="utf-8") == SAMPLE_CSV


def test_records_redis_restore_returns_false_when_redis_also_empty(record_file, monkeypatch):
    assert not record_file.exists()
    monkeypatch.setattr(start, "_obs_redis_get", lambda key: None)

    restored = start._records_redis_restore()

    assert restored is False
    assert not record_file.exists()


# ---------------------------------------------------------------------------
# _load_records(): restore-then-read, and lazy Redis backfill
# ---------------------------------------------------------------------------

def test_load_records_calls_restore_before_reading(record_file, monkeypatch):
    call_order = []
    monkeypatch.setattr(start, "_records_redis_restore", lambda: call_order.append("restore") or False)
    monkeypatch.setattr(start, "_obs_redis_get", lambda key: "anything")  # avoid backfill branch noise
    monkeypatch.setattr(start, "_records_redis_save", lambda df: call_order.append("save"))

    start._load_records()

    assert call_order[0] == "restore"


def test_load_records_backfills_redis_when_redis_empty_but_local_has_data(record_file, monkeypatch):
    record_file.write_text(SAMPLE_CSV, encoding="utf-8")
    monkeypatch.setattr(start, "_records_redis_restore", lambda: False)
    monkeypatch.setattr(start, "_obs_redis_get", lambda key: None)  # Redis has nothing yet
    save_calls = []
    monkeypatch.setattr(start, "_records_redis_save", lambda df: save_calls.append(df) or True)

    df = start._load_records()

    assert len(df) == 1
    assert len(save_calls) == 1  # existing local data got pushed to Redis


def test_load_records_does_not_redundantly_backfill_when_redis_already_populated(record_file, monkeypatch):
    record_file.write_text(SAMPLE_CSV, encoding="utf-8")
    monkeypatch.setattr(start, "_records_redis_restore", lambda: False)
    monkeypatch.setattr(start, "_obs_redis_get", lambda key: SAMPLE_CSV)  # Redis already has data
    save_calls = []
    monkeypatch.setattr(start, "_records_redis_save", lambda df: save_calls.append(df) or True)

    start._load_records()

    assert save_calls == []


def test_load_records_returns_empty_frame_when_no_local_and_no_redis(record_file, monkeypatch):
    monkeypatch.setattr(start, "_records_redis_restore", lambda: False)

    df = start._load_records()

    assert df.empty
    assert list(df.columns) == start.RECORD_COLUMNS


# ---------------------------------------------------------------------------
# add_record(): writes through to Redis, not just the local file
# ---------------------------------------------------------------------------

def test_add_record_writes_to_redis(record_file, monkeypatch, tmp_path):
    spots_file = tmp_path / "hoshiba_spots.csv"
    spots_file.write_text("name,lat,lon\nH_1631_1434,45.1631,141.1434\n", encoding="utf-8")
    monkeypatch.setattr(start, "CSV_FILE", str(spots_file))
    monkeypatch.setattr(start, "_records_redis_restore", lambda: False)
    monkeypatch.setattr(start, "_obs_redis_get", lambda key: None)

    redis_saves = []
    monkeypatch.setattr(start, "_records_redis_save", lambda df: redis_saves.append(df) or True)
    monkeypatch.setattr(start, "_record_forecast_feedback", lambda *a, **k: None)

    client = start.app.test_client()
    resp = client.post("/record", json={
        "name": "H_1631_1434", "date": "2026-08-04", "result": "完全乾燥",
    })

    assert resp.status_code == 200
    assert resp.get_json()["status"] == "success"
    assert len(redis_saves) == 1
    saved_df = redis_saves[-1]
    assert "H_1631_1434" in saved_df["name"].values


def test_add_record_keeps_the_row_but_reports_no_success_when_redis_save_fails(record_file, monkeypatch, tmp_path):
    """The row stays in the local file and goes out with the next save, but until
    then a redeploy would lose it, so it must not be reported as saved."""
    spots_file = tmp_path / "hoshiba_spots.csv"
    spots_file.write_text("name,lat,lon\nH_1631_1434,45.1631,141.1434\n", encoding="utf-8")
    monkeypatch.setattr(start, "CSV_FILE", str(spots_file))
    monkeypatch.setattr(start, "_records_redis_restore", lambda: False)
    monkeypatch.setattr(start, "_obs_redis_get", lambda key: None)
    monkeypatch.setattr(start, "_records_redis_save", lambda df: False)
    monkeypatch.setattr(start, "_record_forecast_feedback", lambda *a, **k: None)

    client = start.app.test_client()
    resp = client.post("/record", json={
        "name": "H_1631_1434", "date": "2026-08-04", "result": "完全乾燥",
    })

    assert resp.status_code == 503
    assert resp.get_json()["status"] == "error" and resp.get_json()["redis_persisted"] is False
    assert "2026-08-04" in record_file.read_text(encoding="utf-8")


# ---------------------------------------------------------------------------
# delete_spot(): "has records" check must be Redis-aware, not a raw file read
# ---------------------------------------------------------------------------

def test_delete_spot_blocked_by_redis_only_record(record_file, monkeypatch, tmp_path):
    """
    2026-08-04: before this fix, delete_spot() read RECORD_FILE directly --
    if the local file had been wiped by a redeploy but Redis still had the
    record (or vice versa before restore ran), a spot with real drying
    history could be deleted. Must go through _load_records() instead.
    """
    spots_file = tmp_path / "hoshiba_spots.csv"
    spots_file.write_text("name,lat,lon\nH_1631_1434,45.1631,141.1434\n", encoding="utf-8")
    monkeypatch.setattr(start, "CSV_FILE", str(spots_file))
    assert not record_file.exists()  # local file wiped, e.g. by a redeploy

    import pandas as pd
    redis_backed_df = pd.DataFrame([{
        "date": "2026-07-01", "name": "H_1631_1434", "result": "完全乾燥",
        "stop_cause": None, "did_dry": True, "collection_time": None,
        "recorded_at": "2026-07-01T16:00:00+09:00", "correction_count": 0, "correction_reason": None,
    }])
    monkeypatch.setattr(start, "_load_records", lambda: redis_backed_df)
    monkeypatch.setattr(
        "line_integration.load_subscriptions",
        lambda: {}, raising=False,
    )

    client = start.app.test_client()
    resp = client.post("/delete", json={"name": "H_1631_1434"})

    body = resp.get_json()
    assert body["status"] == "error"
    assert "乾燥記録がある" in body.get("message", "") or any(
        "乾燥記録がある" in r for r in body.get("reasons", [])
    )


# ---------------------------------------------------------------------------
# delete_record() / list_recent_records(): admin-only mis-entry cleanup
# (added 2026-08-08 after a fisherman submitted a duplicate/mistaken record
# via LINE and asked for it to be removed -- there was previously no way to
# remove a row at all, only to overwrite its result via add_record()).
# ---------------------------------------------------------------------------

def test_delete_record_requires_admin_secret(record_file, monkeypatch):
    monkeypatch.setenv("LINE_ADMIN_NOTIFY_SECRET", "s3cret")
    client = start.app.test_client()
    resp = client.delete("/record/H_1631_1434/2026-08-04")
    assert resp.status_code == 401


def test_delete_record_removes_row_and_persists_to_redis(record_file, monkeypatch):
    monkeypatch.setenv("LINE_ADMIN_NOTIFY_SECRET", "s3cret")
    record_file.write_text(
        "date,name,result,stop_cause,did_dry,collection_time,recorded_at,correction_count,correction_reason\n"
        "2026-07-02,H_2480_2198,完全乾燥,,True,,2026-08-08T16:43:56+09:00,0,\n"
        "2026-06-29,H_2480_2198,完全乾燥,,True,,2026-06-29T16:00:00+09:00,0,\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(start, "_records_redis_restore", lambda: False)
    monkeypatch.setattr(start, "_obs_redis_get", lambda key: "dummy")  # skip _load_records() backfill save

    redis_saves = []
    monkeypatch.setattr(start, "_records_redis_save", lambda df: redis_saves.append(df) or True)

    client = start.app.test_client()
    resp = client.delete(
        "/record/H_2480_2198/2026-07-02",
        headers={"X-Admin-Secret": "s3cret"},
    )

    assert resp.status_code == 200
    body = resp.get_json()
    assert body["status"] == "success"
    assert body["removed"]["date"] == "2026-07-02"
    assert len(redis_saves) == 1
    remaining = redis_saves[-1]
    assert "2026-07-02" not in remaining["date"].values
    assert "2026-06-29" in remaining["date"].values


def test_delete_record_returns_404_when_not_found(record_file, monkeypatch):
    monkeypatch.setenv("LINE_ADMIN_NOTIFY_SECRET", "s3cret")
    record_file.write_text(
        "date,name,result,stop_cause,did_dry,collection_time,recorded_at,correction_count,correction_reason\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(start, "_records_redis_restore", lambda: False)

    client = start.app.test_client()
    resp = client.delete(
        "/record/H_9999_9999/2026-01-01",
        headers={"X-Admin-Secret": "s3cret"},
    )
    assert resp.status_code == 404


def test_list_recent_records_filters_by_recorded_at(record_file, monkeypatch):
    monkeypatch.setenv("LINE_ADMIN_NOTIFY_SECRET", "s3cret")
    recent_ts = start.pd.Timestamp.now(tz="UTC").tz_convert("Asia/Tokyo") - start.pd.Timedelta(hours=1)
    record_file.write_text(
        "date,name,result,stop_cause,did_dry,collection_time,recorded_at,correction_count,correction_reason\n"
        f"2026-08-08,H_1631_1434,完全乾燥,,True,,{recent_ts.strftime('%Y-%m-%dT%H:%M:%S+09:00')},0,\n"
        "2025-06-20,H_2065_1375,中止,,False,,2025-06-20T09:00:00+09:00,0,\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(start, "_records_redis_restore", lambda: False)
    monkeypatch.setattr(start, "_obs_redis_get", lambda key: None)
    monkeypatch.setattr(start, "_records_redis_save", lambda df: True)

    client = start.app.test_client()
    resp = client.get(
        "/api/records/recent?hours=24",
        headers={"X-Admin-Secret": "s3cret"},
    )

    assert resp.status_code == 200
    body = resp.get_json()
    assert body["status"] == "ok"
    assert body["count"] == 1
    assert body["records"][0]["name"] == "H_1631_1434"


# ---------------------------------------------------------------------------
# 2025 records predate the correction_count column, so it is NaN for them once
# loaded. `int(NaN or 0)` raises (NaN is truthy), which made every 2025 record
# answer 500 in production.
# ---------------------------------------------------------------------------

@pytest.fixture
def legacy_client(record_file, monkeypatch, tmp_path):
    record_file.write_text(
        SAMPLE_CSV + "2025-07-29,H_1631_1434,完全乾燥,,,,,,\n2025-08-01,H_2480_2198,完全乾燥,,,,,,\n", encoding="utf-8")
    spots_file = tmp_path / "hoshiba_spots.csv"
    spots_file.write_text("name,lat,lon\nH_1631_1434,45.1631,141.1434\n", encoding="utf-8")
    monkeypatch.setattr(start, "CSV_FILE", str(spots_file))
    monkeypatch.setattr(start, "_records_redis_restore", lambda: False)
    monkeypatch.setattr(start, "_obs_redis_get", lambda key: "present")
    monkeypatch.setattr(start, "_records_redis_save", lambda df: True)
    monkeypatch.setattr(start, "_record_forecast_feedback", lambda *a, **k: None)
    monkeypatch.setattr(start.limiter, "enabled", False)
    return start.app.test_client()


def test_legacy_record_without_correction_count_is_shown(legacy_client):
    resp = legacy_client.get("/record/H_1631_1434/2025-07-29")
    assert resp.status_code == 200
    body = resp.get_json()
    assert body["exists"] is True
    assert body["record"]["result"] == "完全乾燥"
    assert body["record"]["correction_count"] == 0


def test_legacy_record_can_be_corrected_repeatedly(legacy_client):
    for expected, result in ((1, "ほぼ乾燥なし"), (2, "完全乾燥")):
        resp = legacy_client.post("/record", json={"name": "H_1631_1434", "date": "2025-07-29", "result": result,
                                                     "correction_reason": start.VALID_CORRECTION_REASONS[0]})
        assert resp.status_code == 200, resp.get_json()
        record = legacy_client.get("/record/H_1631_1434/2025-07-29").get_json()["record"]
        assert (record["result"], record["correction_count"]) == (result, expected)
    # the other legacy row is untouched
    assert legacy_client.get("/record/H_2480_2198/2025-08-01").get_json()["record"]["result"] == "完全乾燥"
