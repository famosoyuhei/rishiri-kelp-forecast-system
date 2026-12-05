"""
Unit tests for jobs/db_maintenance.py (2026-12-05 bandwidth/DB-maintenance
follow-up, item 4 -- the user's primary focus for this workstream).

Covers: key classification (protected / legacy-dead / known-cache /
unknown), dry-run-by-default behavior, DB_MAINTENANCE_APPLY gating,
the protected-pattern deletion guard, and TTL backfill's defensive
refusal to ever touch a protected pattern.

Run from project root:
    python -m pytest tests/test_db_maintenance.py -v
"""
import json

import jobs.db_maintenance as dbm


def _resp(status_code, data):
    class _R:
        def __init__(self):
            self.status_code = status_code
        def json(self):
            return data
    return _R()


# ---------------------------------------------------------------------------
# classify_key()
# ---------------------------------------------------------------------------

def test_classify_protected_records_key():
    classification, note = dbm.classify_key("hoshiba_records:csv")
    assert classification == dbm.PROTECTED
    assert note


def test_classify_protected_feedback_keys():
    for key in ("feedback_log:csv", "feedback_log:archive:csv"):
        classification, _ = dbm.classify_key(key)
        assert classification == dbm.PROTECTED


def test_classify_protected_forecast_history_is_prefix_matched():
    classification, _ = dbm.classify_key("forecast:hist:H_1631_1434:20261205")
    assert classification == dbm.PROTECTED


def test_classify_protected_nowcast_and_amedas():
    assert dbm.classify_key("nowcast:daily:20261205")[0] == dbm.PROTECTED
    assert dbm.classify_key("amedas:obs:11151:20261205")[0] == dbm.PROTECTED


def test_classify_protected_line_subscriptions():
    assert dbm.classify_key("line_subscriptions")[0] == dbm.PROTECTED


def test_classify_legacy_dead_fc_prefix():
    classification, note = dbm.classify_key("fc:score:0:10")
    assert classification == dbm.LEGACY_DEAD_SAFE_TO_DELETE
    assert "fc2" in note


def test_classify_current_fc2_prefix_is_known_cache_not_legacy():
    """fc2:* must never be confused with the dead fc:* prefix -- this is
    the live field-analysis cache, still read on every request."""
    classification, _ = dbm.classify_key("fc2:score:0:10")
    assert classification == dbm.KNOWN_CACHE_NO_ACTION


def test_classify_known_cache_patterns():
    for key in (
        "om:prefetch:v1:field_grid:abc123",
        "om:circuit:v1",
        "om:circuit:v1:github_actions",
        "integrity_check:20261205",
        "integrity_check_lock:20261205",
        "line_notify_lock:evening:20261205",
        "forecast_snapshot_lock:20261205",
        "nowcast:snap_done:20261205:1630",
    ):
        assert dbm.classify_key(key)[0] == dbm.KNOWN_CACHE_NO_ACTION, key


def test_classify_unknown_key_falls_through():
    classification, note = dbm.classify_key("some_totally_new_key:42")
    assert classification == dbm.UNKNOWN
    assert note == ""


# ---------------------------------------------------------------------------
# build_inventory()
# ---------------------------------------------------------------------------

def test_build_inventory_classifies_every_scanned_key(monkeypatch):
    def fake_get(url, headers=None, params=None, timeout=None):
        if "/scan/" in url:
            return _resp(200, {"result": ["0", [
                "fc:old1", "fc2:current1", "hoshiba_records:csv",
                "line_subscriptions", "mystery:key1",
            ]]})
        if "/get/" in url:
            return _resp(200, {"result": json.dumps({"x": 1})})
        return _resp(404, {})

    monkeypatch.setattr(dbm.requests, "get", fake_get)
    monkeypatch.setenv("UPSTASH_REDIS_REST_URL", "https://fake.upstash.io")
    monkeypatch.setenv("UPSTASH_REDIS_REST_TOKEN", "tok")

    inventory = dbm.build_inventory()

    assert inventory["total_keys"] == 5
    classifications = {
        label: bucket["classification"] for label, bucket in inventory["by_pattern"].items()
    }
    assert classifications["fc:*"] == dbm.LEGACY_DEAD_SAFE_TO_DELETE
    assert classifications["fc2:*"] == dbm.KNOWN_CACHE_NO_ACTION
    assert classifications["hoshiba_records:csv"] == dbm.PROTECTED
    assert classifications["line_subscriptions"] == dbm.PROTECTED
    assert classifications["mystery:key1"] == dbm.UNKNOWN


def test_build_inventory_size_sampling_is_bounded(monkeypatch):
    """Even with many keys under one pattern, GET is called at most
    _SIZE_SAMPLE_PER_PATTERN times for that pattern -- never once per key."""
    many_keys = [f"fc:entry{i}" for i in range(50)]
    get_calls = {"scan": 0, "get": 0}

    def fake_get(url, headers=None, params=None, timeout=None):
        if "/scan/" in url:
            get_calls["scan"] += 1
            if get_calls["scan"] == 1:
                return _resp(200, {"result": ["0", many_keys]})
            return _resp(200, {"result": ["0", []]})
        if "/get/" in url:
            get_calls["get"] += 1
            return _resp(200, {"result": json.dumps({"x": 1})})
        return _resp(404, {})

    monkeypatch.setattr(dbm.requests, "get", fake_get)
    monkeypatch.setenv("UPSTASH_REDIS_REST_URL", "https://fake.upstash.io")
    monkeypatch.setenv("UPSTASH_REDIS_REST_TOKEN", "tok")

    inventory = dbm.build_inventory()

    assert inventory["by_pattern"]["fc:*"]["count"] == 50
    assert get_calls["get"] <= dbm._SIZE_SAMPLE_PER_PATTERN


def test_build_inventory_returns_empty_without_credentials(monkeypatch):
    monkeypatch.delenv("UPSTASH_REDIS_REST_URL", raising=False)
    monkeypatch.delenv("UPSTASH_REDIS_REST_TOKEN", raising=False)
    inventory = dbm.build_inventory()
    assert inventory["total_keys"] == 0


# ---------------------------------------------------------------------------
# _delete_legacy_keys() -- the one place this job can destroy data
# ---------------------------------------------------------------------------

def _inventory_with(keys_by_pattern_scan: dict, monkeypatch):
    """Wire a fake requests.get whose SCAN response depends on the `match`
    pattern requested, then build+return a real inventory from it."""
    def fake_get(url, headers=None, params=None, timeout=None):
        if "/scan/" in url:
            pattern = (params or {}).get("match", "*")
            return _resp(200, {"result": ["0", keys_by_pattern_scan.get(pattern, [])]})
        if "/get/" in url:
            return _resp(200, {"result": json.dumps({"x": 1})})
        return _resp(404, {})

    monkeypatch.setattr(dbm.requests, "get", fake_get)
    monkeypatch.setenv("UPSTASH_REDIS_REST_URL", "https://fake.upstash.io")
    monkeypatch.setenv("UPSTASH_REDIS_REST_TOKEN", "tok")
    return dbm.build_inventory()


def test_delete_legacy_keys_dry_run_deletes_nothing(monkeypatch):
    inventory = _inventory_with(
        {"*": ["fc:old1", "fc:old2"], "fc:*": ["fc:old1", "fc:old2"]}, monkeypatch
    )

    del_calls = []
    def fake_post(url, headers=None, json=None, timeout=None):
        if url.endswith("/pipeline"):
            for cmd in json:
                if cmd[0] == "DEL":
                    del_calls.append(cmd[1])
            return _resp(200, [{"result": 1} for _ in json])
        return _resp(200, {"result": 2})
    monkeypatch.setattr(dbm.requests, "post", fake_post)

    result = dbm._delete_legacy_keys(inventory, apply=False)

    assert result["dry_run"] is True
    assert result["deleted"] == 0
    assert del_calls == []
    assert result["candidates"] == 2


def test_delete_legacy_keys_apply_actually_deletes(monkeypatch):
    inventory = _inventory_with(
        {"*": ["fc:old1", "fc:old2"], "fc:*": ["fc:old1", "fc:old2"]}, monkeypatch
    )

    del_calls = []
    def fake_post(url, headers=None, json=None, timeout=None):
        if url.endswith("/pipeline"):
            for cmd in json:
                if cmd[0] == "DEL":
                    del_calls.append(cmd[1])
            return _resp(200, [{"result": 1} for _ in json])
        return _resp(200, {"result": 0})
    monkeypatch.setattr(dbm.requests, "post", fake_post)

    result = dbm._delete_legacy_keys(inventory, apply=True)

    assert result["dry_run"] is False
    assert result["deleted"] == 2
    assert set(del_calls) == {"fc:old1", "fc:old2"}


def test_delete_legacy_keys_never_touches_protected_or_unknown(monkeypatch):
    """Even if the inventory somehow contained protected/unknown keys,
    _delete_legacy_keys() only ever re-SCANs the LEGACY_DEAD_SAFE_TO_DELETE
    pattern(s) for its actual delete targets -- a protected key sitting in
    the same inventory snapshot can never be reached."""
    inventory = _inventory_with({
        "*": ["fc:old1", "hoshiba_records:csv", "line_subscriptions", "mystery:1"],
        "fc:*": ["fc:old1"],
    }, monkeypatch)

    del_calls = []
    def fake_post(url, headers=None, json=None, timeout=None):
        if url.endswith("/pipeline"):
            for cmd in json:
                if cmd[0] == "DEL":
                    del_calls.append(cmd[1])
            return _resp(200, [{"result": 1} for _ in json])
        return _resp(200, {"result": 0})
    monkeypatch.setattr(dbm.requests, "post", fake_post)

    result = dbm._delete_legacy_keys(inventory, apply=True)

    assert del_calls == ["fc:old1"]
    assert "hoshiba_records:csv" not in del_calls
    assert "line_subscriptions" not in del_calls
    assert "mystery:1" not in del_calls
    assert result["candidates"] == 1


def test_delete_legacy_keys_raises_if_a_protected_key_is_misclassified(monkeypatch):
    """Defense-in-depth: if _KEY_PATTERNS were ever edited so that the
    legacy pattern's own SCAN could somehow surface a protected key, the
    job must hard-stop rather than delete it."""
    inventory = _inventory_with({"*": [], "fc:*": ["fc:old1"]}, monkeypatch)
    monkeypatch.setattr(dbm, "_is_protected", lambda key: True)

    import pytest
    with pytest.raises(RuntimeError):
        dbm._delete_legacy_keys(inventory, apply=True)


# ---------------------------------------------------------------------------
# _backfill_ttls() -- deliberately a no-op against today's real key set,
# but the mechanism itself is tested here with a synthetic target.
# ---------------------------------------------------------------------------

def test_backfill_ttls_is_noop_when_target_table_is_empty(monkeypatch):
    inventory = {"by_pattern": {}}
    result = dbm._backfill_ttls(inventory, apply=True)
    assert result == {"checked": 0, "no_ttl_found": [], "backfilled": 0}


def test_backfill_ttls_refuses_protected_pattern(monkeypatch):
    monkeypatch.setitem(dbm._TTL_BACKFILL_SECONDS, "hoshiba_records:csv", 3600)
    inventory = {"by_pattern": {"hoshiba_records:csv": {"keys": ["hoshiba_records:csv"]}}}

    import pytest
    with pytest.raises(RuntimeError):
        dbm._backfill_ttls(inventory, apply=True)

    dbm._TTL_BACKFILL_SECONDS.pop("hoshiba_records:csv", None)


def test_backfill_ttls_refuses_line_subscriptions_even_if_added(monkeypatch):
    monkeypatch.setitem(dbm._TTL_BACKFILL_SECONDS, "line_subscriptions", 3600)
    inventory = {"by_pattern": {"line_subscriptions": {"keys": ["line_subscriptions"]}}}

    import pytest
    with pytest.raises(RuntimeError):
        dbm._backfill_ttls(inventory, apply=True)

    dbm._TTL_BACKFILL_SECONDS.pop("line_subscriptions", None)


def test_backfill_ttls_dry_run_finds_but_does_not_expire(monkeypatch):
    monkeypatch.setitem(dbm._TTL_BACKFILL_SECONDS, "som:test:*", 3600)
    inventory = {"by_pattern": {"som:test:*": {"keys": ["som:test:1", "som:test:2"]}}}

    expire_calls = []
    def fake_post(url, headers=None, json=None, timeout=None):
        if url.endswith("/pipeline"):
            out = []
            for cmd in json:
                if cmd[0] == "TTL":
                    out.append({"result": -1})
                elif cmd[0] == "EXPIRE":
                    expire_calls.append(cmd[1])
                    out.append({"result": 1})
            return _resp(200, out)
        return _resp(200, {"result": 0})
    monkeypatch.setattr(dbm.requests, "post", fake_post)
    monkeypatch.setenv("UPSTASH_REDIS_REST_URL", "https://fake.upstash.io")
    monkeypatch.setenv("UPSTASH_REDIS_REST_TOKEN", "tok")

    result = dbm._backfill_ttls(inventory, apply=False)

    assert result["checked"] == 2
    assert set(result["no_ttl_found"]) == {"som:test:1", "som:test:2"}
    assert result["backfilled"] == 0
    assert expire_calls == []

    dbm._TTL_BACKFILL_SECONDS.pop("som:test:*", None)


def test_backfill_ttls_apply_expires_only_keys_with_no_ttl(monkeypatch):
    monkeypatch.setitem(dbm._TTL_BACKFILL_SECONDS, "som:test:*", 3600)
    inventory = {"by_pattern": {"som:test:*": {"keys": ["som:test:1", "som:test:2"]}}}

    expire_calls = []
    def fake_post(url, headers=None, json=None, timeout=None):
        if url.endswith("/pipeline"):
            out = []
            for cmd in json:
                if cmd[0] == "TTL":
                    # som:test:1 already has a TTL; only som:test:2 doesn't.
                    out.append({"result": 1800 if cmd[1] == "som:test:1" else -1})
                elif cmd[0] == "EXPIRE":
                    expire_calls.append(cmd[1])
                    out.append({"result": 1})
            return _resp(200, out)
        return _resp(200, {"result": 0})
    monkeypatch.setattr(dbm.requests, "post", fake_post)
    monkeypatch.setenv("UPSTASH_REDIS_REST_URL", "https://fake.upstash.io")
    monkeypatch.setenv("UPSTASH_REDIS_REST_TOKEN", "tok")

    result = dbm._backfill_ttls(inventory, apply=True)

    assert result["no_ttl_found"] == ["som:test:2"]
    assert expire_calls == ["som:test:2"]
    assert result["backfilled"] == 1

    dbm._TTL_BACKFILL_SECONDS.pop("som:test:*", None)


# ---------------------------------------------------------------------------
# main()
# ---------------------------------------------------------------------------

def test_main_returns_1_when_credentials_missing(monkeypatch):
    monkeypatch.delenv("UPSTASH_REDIS_REST_URL", raising=False)
    monkeypatch.delenv("UPSTASH_REDIS_REST_TOKEN", raising=False)
    assert dbm.main() == 1


def test_main_dry_run_by_default_does_not_delete(monkeypatch, capsys):
    monkeypatch.setenv("UPSTASH_REDIS_REST_URL", "https://fake.upstash.io")
    monkeypatch.setenv("UPSTASH_REDIS_REST_TOKEN", "tok")
    monkeypatch.delenv("DB_MAINTENANCE_APPLY", raising=False)

    del_calls = []
    def fake_get(url, headers=None, params=None, timeout=None):
        if "/scan/" in url:
            return _resp(200, {"result": ["0", ["fc:old1"]]})
        if "/get/" in url:
            return _resp(200, {"result": json.dumps({"x": 1})})
        return _resp(404, {})
    def fake_post(url, headers=None, json=None, timeout=None):
        if url.endswith("/pipeline"):
            for cmd in json:
                if cmd[0] == "DEL":
                    del_calls.append(cmd[1])
            return _resp(200, [{"result": 1} for _ in json])
        return _resp(200, {"result": 1})

    monkeypatch.setattr(dbm.requests, "get", fake_get)
    monkeypatch.setattr(dbm.requests, "post", fake_post)

    rc = dbm.main()

    assert rc == 0
    assert del_calls == []
    out = json.loads(capsys.readouterr().out.strip())
    assert out["dry_run"] is True
    assert out["legacy_delete"]["deleted"] == 0


def test_main_apply_true_actually_deletes(monkeypatch, capsys):
    monkeypatch.setenv("UPSTASH_REDIS_REST_URL", "https://fake.upstash.io")
    monkeypatch.setenv("UPSTASH_REDIS_REST_TOKEN", "tok")
    monkeypatch.setenv("DB_MAINTENANCE_APPLY", "true")

    del_calls = []
    def fake_get(url, headers=None, params=None, timeout=None):
        if "/scan/" in url:
            return _resp(200, {"result": ["0", ["fc:old1"]]})
        if "/get/" in url:
            return _resp(200, {"result": json.dumps({"x": 1})})
        return _resp(404, {})
    def fake_post(url, headers=None, json=None, timeout=None):
        if url.endswith("/pipeline"):
            for cmd in json:
                if cmd[0] == "DEL":
                    del_calls.append(cmd[1])
            return _resp(200, [{"result": 1} for _ in json])
        return _resp(200, {"result": 0})

    monkeypatch.setattr(dbm.requests, "get", fake_get)
    monkeypatch.setattr(dbm.requests, "post", fake_post)

    rc = dbm.main()

    assert rc == 0
    assert del_calls == ["fc:old1"]
    out = json.loads(capsys.readouterr().out.strip())
    assert out["dry_run"] is False
    assert out["legacy_delete"]["deleted"] == 1


def test_main_apply_requires_exact_string_true(monkeypatch):
    """DB_MAINTENANCE_APPLY=1 or =TRUE-with-typo must NOT be treated as
    enabling deletion -- only the exact case-insensitive string 'true'."""
    monkeypatch.setenv("UPSTASH_REDIS_REST_URL", "https://fake.upstash.io")
    monkeypatch.setenv("UPSTASH_REDIS_REST_TOKEN", "tok")
    monkeypatch.setenv("DB_MAINTENANCE_APPLY", "1")

    def fake_get(url, headers=None, params=None, timeout=None):
        if "/scan/" in url:
            return _resp(200, {"result": ["0", []]})
        return _resp(404, {})
    def fake_post(url, headers=None, json=None, timeout=None):
        return _resp(200, {"result": 0})
    monkeypatch.setattr(dbm.requests, "get", fake_get)
    monkeypatch.setattr(dbm.requests, "post", fake_post)

    import io, contextlib
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        dbm.main()
    out = json.loads(buf.getvalue().strip())
    assert out["dry_run"] is True
