"""
GitHub Actions job: Upstash Redis key-space maintenance for this project's
"rishiri-line" Redis database.

Background (2026-12-05 incident): rishiri-line hit Upstash's 10GB/month free-
tier bandwidth cap and was suspended. The dominant cause (see
jobs/compute_field_grid.py's item-3 fix) was a duplicate-GET bug in the
compute job, not unbounded key growth -- but that incident is also the
reason this job exists: a standing, low-risk way to inventory what is
actually in this Redis instance, account for its size, and clean up the one
*confirmed* dead key pattern this codebase's own comments already document
(see _KEY_PATTERNS below), without ever touching anything this project
treats as data of record.

HARD SAFETY RULES (do not relax these without the project owner's explicit
sign-off -- see CLAUDE.md's hard constraints for this workstream):
  - This job NEVER deletes, modifies, or backfills a TTL onto any key that
    matches a "protected" pattern in _KEY_PATTERNS, no matter what.
    Protected includes (and is intentionally broader than the four data
    categories named in the task, since all of these feed into them):
      * hoshiba_records:csv            (干場記録 / records)
      * feedback_log:csv,
        feedback_log:archive:csv       (フィードバック / feedback)
      * forecast:hist:*                (予報履歴 / forecast history)
      * nowcast:daily:*                (feeds 精度データ / accuracy)
      * amedas:obs:*                   (feeds 精度データ / accuracy, and the
                                         forecast fallback data path)
      * line_subscriptions             (live LINE registration data --
                                         not a cache at all; never touched,
                                         never TTL-backfilled either, since
                                         giving it a TTL would eventually
                                         un-register every subscriber)
  - A key that matches NO pattern in _KEY_PATTERNS is "unknown" and is never
    deleted or modified -- it is only counted and logged (key name only, up
    to a small cap) so a human can decide whether to add a classification
    for it. Ambiguous defaults to "don't touch", not "probably fine".
  - Deletion only ever applies to keys classified "legacy_dead_safe_to_delete"
    (currently just the single `fc:*` pattern -- see its note below). Every
    other classification is inventory-only; this job does not try to be
    clever about pruning keys that already carry a correct TTL, since
    Redis already removes those on its own and early deletion would just
    cause avoidable cache misses for zero space benefit.
  - Dry-run by default. Only when the environment variable
    DB_MAINTENANCE_APPLY is exactly "true" (case-insensitive) does this job
    actually call DEL. Every other run (including every scheduled run
    unless explicitly configured otherwise) only computes and logs what it
    WOULD do.
  - Value reads (Redis GET) are never done for every key -- only metadata
    (SCAN to list keys, TTL to check expiry) is read at full-inventory
    scale. GET is used only for a small, bounded sample per pattern
    (_SIZE_SAMPLE_PER_PATTERN) purely to estimate average payload size.

TTL backfill (item 4's third requirement): this job's actual survey of
every Redis-key-writing call site in start.py, open_meteo_prefetch.py,
line_integration.py and jobs/*.py (2026-12-05) found that every single
write that is meant to be a cache already passes an explicit TTL at write
time (_fc_redis_set, _obs_redis_set's ttl=_OBS_KEY_TTL default, every
redis_set_json(..., ttl_seconds) call, every lock key via
_try_acquire_notify_lock's NX+EX). The only key with no TTL at all is
line_subscriptions -- which is live data, not a cache, and must stay
TTL-less by design. So there is currently no real key in this codebase
that both (a) lacks a TTL and (b) is safe to backfill one onto. Rather
than invent a target, _TTL_BACKFILL_SECONDS below is deliberately empty;
the backfill code path is still fully implemented and tested (see
tests/test_db_maintenance.py) as a defensive mechanism for the future --
e.g. a bug that writes a cache key without its intended TTL -- and will
report "0 keys backfilled" against the current real data, which is the
correct, honest result of this investigation, not a bug in the job.
"""
from __future__ import annotations

import fnmatch
import os
import sys
import time

import requests

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def log_event(**fields) -> None:
    import json as _json
    print(_json.dumps({"job": "db_maintenance", **fields}, ensure_ascii=False, sort_keys=True))


# ---------------------------------------------------------------------------
# Key classification table
# ---------------------------------------------------------------------------
# Patterns are checked in order; the first match wins. fnmatch glob syntax
# ('*' matches any run of characters). Keep this list in sync with every
# Redis-key-writing call site surveyed in this module's docstring above --
# if a new key pattern is introduced elsewhere in the codebase and not added
# here, it will correctly fall through to "unknown" (counted, never touched)
# rather than being silently mis-classified.

PROTECTED = "protected"
LEGACY_DEAD_SAFE_TO_DELETE = "legacy_dead_safe_to_delete"
KNOWN_CACHE_NO_ACTION = "known_cache_no_action"
UNKNOWN = "unknown"

_KEY_PATTERNS: list[tuple[str, str, str]] = [
    ("hoshiba_records:csv", PROTECTED,
     "干場記録 (records) -- hard constraint, never touch"),
    ("feedback_log:csv", PROTECTED,
     "フィードバック (feedback) -- hard constraint, never touch"),
    ("feedback_log:archive:csv", PROTECTED,
     "フィードバック archive -- hard constraint, never touch"),
    ("forecast:hist:*", PROTECTED,
     "予報履歴 (forecast history), feeds 精度データ (accuracy) -- never touch"),
    ("nowcast:daily:*", PROTECTED,
     "ナウキャストスナップショット。精度検証 (forecast vs actual) の入力 -- never touch"),
    ("amedas:obs:*", PROTECTED,
     "アメダス実測データ。精度検証の入力 + 予報フォールバック -- never touch"),
    ("line_subscriptions", PROTECTED,
     "LINE通知登録 (現役ユーザーデータ、キャッシュではない) -- never touch, never TTL-backfill"),

    ("fc:*", LEGACY_DEAD_SAFE_TO_DELETE,
     "2026-08-05 に _FC_KEY_PREFIX が 'fc:' -> 'fc2:' へ変更された旧キー。"
     "start.py のコメント (_FC_KEY_PREFIX 定義の直前) に『二度と読まれない』と明記され、"
     "現行コードのどこからも GET されない。元々 TTL 付きで自然失効する設計だが、"
     "残っていれば即削除して安全 (この判定は本ジョブの中で最も根拠が強いので唯一"
     "実際に削除対象とする)。"),

    ("fc2:*", KNOWN_CACHE_NO_ACTION,
     "現行の島内分布フィールドキャッシュ。_FIELD_CACHE_TTL/_FIELD_CACHE_STALE_TTL で"
     "自然失効管理されており、早期削除してもキャッシュミスが増えるだけで得はない。"),
    ("om:prefetch:v1:*", KNOWN_CACHE_NO_ACTION,
     "Open-Meteo prefetch キャッシュ (line_forecast/enhanced_forecast/summit_forecast/"
     "marine/field_grid)。各リクエストの TTL で自然失効管理。"),
    ("om:circuit:v1*", KNOWN_CACHE_NO_ACTION,
     "レート制限サーキットブレーカー状態。短 TTL で自然失効。"),
    ("integrity_check:*", KNOWN_CACHE_NO_ACTION,
     "日次整合性チェックのレポートキャッシュ。再生成可能、90日TTL。"),
    ("integrity_check_lock:*", KNOWN_CACHE_NO_ACTION,
     "整合性チェックの重複実行防止ロック。1時間TTL。"),
    ("line_notify_lock:*", KNOWN_CACHE_NO_ACTION,
     "LINE通知の重複送信防止ロック。1時間TTL。"),
    ("forecast_snapshot_lock:*", KNOWN_CACHE_NO_ACTION,
     "予報スナップショット保存の重複実行防止ロック。1時間TTL。"),
    ("nowcast:snap_done:*", KNOWN_CACHE_NO_ACTION,
     "ナウキャストスナップショット重複防止マーカー。1時間TTL。"),
]

# Patterns eligible for TTL backfill (classification -> TTL seconds to apply
# when a matching key is found with no TTL at all). Deliberately empty --
# see the module docstring's "TTL backfill" section for why. A future
# addition here MUST NOT include "line_subscriptions" or any PROTECTED
# pattern; _backfill_ttls() asserts this at call time as a defensive check.
_TTL_BACKFILL_SECONDS: dict[str, int] = {}

_SIZE_SAMPLE_PER_PATTERN = 5  # bounded GETs per pattern, for size estimation only
_SCAN_COUNT = 500             # SCAN page size, matches start.py's _obs_redis_scan_keys
_DELETE_BATCH_SIZE = 50       # keys per pipelined DEL call
_TTL_BATCH_SIZE = 50          # keys per pipelined TTL call


def classify_key(key: str) -> tuple[str, str]:
    """Return (classification, note) for a raw Redis key. Falls through to
    (UNKNOWN, "") when nothing in _KEY_PATTERNS matches."""
    for pattern, classification, note in _KEY_PATTERNS:
        if fnmatch.fnmatchcase(key, pattern):
            return classification, note
    return UNKNOWN, ""


def _is_protected(key: str) -> bool:
    classification, _ = classify_key(key)
    return classification == PROTECTED


# ---------------------------------------------------------------------------
# Minimal Upstash REST client (requests only -- no start.py/pandas import,
# so this job's install step stays as light as jobs/fetch_field_grid_cache.py's).
# ---------------------------------------------------------------------------

def _redis_url() -> str:
    return os.environ.get("UPSTASH_REDIS_REST_URL", "").strip().rstrip("/")


def _redis_token() -> str:
    return os.environ.get("UPSTASH_REDIS_REST_TOKEN", "")


def _redis_headers() -> dict:
    return {"Authorization": f"Bearer {_redis_token()}"}


def redis_scan_all(pattern: str = "*", count: int = _SCAN_COUNT,
                    requests_module=requests) -> list[str]:
    """SCAN the whole keyspace for `pattern`, paging via cursor. Metadata
    only -- never reads a value."""
    rest_url = _redis_url()
    if not rest_url or not _redis_token():
        return []
    keys: list[str] = []
    cursor = "0"
    while True:
        resp = requests_module.get(
            f"{rest_url}/scan/{cursor}",
            headers=_redis_headers(),
            params={"match": pattern, "count": str(count)},
            timeout=10,
        )
        if resp.status_code != 200:
            break
        result = resp.json().get("result", ["0", []])
        cursor = str(result[0])
        keys.extend(result[1] if len(result) > 1 else [])
        if cursor == "0":
            break
    return keys


def redis_pipeline(commands: list[list], requests_module=requests) -> list:
    """POST a batch of Redis commands to Upstash's /pipeline endpoint.
    Returns the raw list of {"result": ...} / {"error": ...} dicts, one per
    command, in order. Empty list on any transport error (caller treats
    that the same as "no information", never as "safe to proceed")."""
    rest_url = _redis_url()
    if not rest_url or not _redis_token() or not commands:
        return []
    try:
        resp = requests_module.post(
            f"{rest_url}/pipeline",
            headers={**_redis_headers(), "Content-Type": "application/json"},
            json=commands,
            timeout=15,
        )
        if resp.status_code != 200:
            return []
        result = resp.json()
        return result if isinstance(result, list) else []
    except Exception:
        return []


def redis_get_raw(key: str, requests_module=requests) -> str | None:
    """GET a key's raw stored string (not JSON-decoded) -- used only for
    size sampling, where the exact stored byte length is what matters."""
    rest_url = _redis_url()
    if not rest_url or not _redis_token():
        return None
    try:
        resp = requests_module.get(
            f"{rest_url}/get/{key}", headers=_redis_headers(), timeout=5,
        )
        if resp.status_code != 200:
            return None
        return resp.json().get("result")
    except Exception:
        return None


def redis_dbsize(requests_module=requests) -> int | None:
    rest_url = _redis_url()
    if not rest_url or not _redis_token():
        return None
    try:
        resp = requests_module.post(
            rest_url, headers={**_redis_headers(), "Content-Type": "application/json"},
            json=["DBSIZE"], timeout=10,
        )
        if resp.status_code != 200:
            return None
        return resp.json().get("result")
    except Exception:
        return None


# ---------------------------------------------------------------------------
# Inventory
# ---------------------------------------------------------------------------

def _chunk(items: list, size: int):
    for i in range(0, len(items), size):
        yield items[i:i + size]


def build_inventory(requests_module=requests) -> dict:
    """SCAN the whole keyspace once, classify every key, and estimate size
    per pattern via a small bounded sample. Returns a dict keyed by
    (pattern, classification) with counts, a size estimate, and a bounded
    list of example keys (for the "unknown" bucket's human-review log)."""
    all_keys = redis_scan_all("*", requests_module=requests_module)

    by_pattern: dict[str, dict] = {}
    for key in all_keys:
        classification, note = classify_key(key)
        pattern_label = key if classification == UNKNOWN else _matching_pattern(key)
        bucket = by_pattern.setdefault(pattern_label, {
            "classification": classification,
            "note": note,
            "keys": [],
            "count": 0,
        })
        bucket["count"] += 1
        if len(bucket["keys"]) < _SIZE_SAMPLE_PER_PATTERN:
            bucket["keys"].append(key)

    # Size sampling: bounded GETs, only on the keys already collected above
    # (never more than _SIZE_SAMPLE_PER_PATTERN per pattern).
    for label, bucket in by_pattern.items():
        sample_sizes = []
        for key in bucket["keys"]:
            raw = redis_get_raw(key, requests_module=requests_module)
            if raw is not None:
                sample_sizes.append(len(raw.encode("utf-8")) if isinstance(raw, str) else 0)
        bucket["avg_sample_bytes"] = (
            round(sum(sample_sizes) / len(sample_sizes), 1) if sample_sizes else 0
        )
        bucket["estimated_total_bytes"] = round(bucket["avg_sample_bytes"] * bucket["count"])

    return {
        "total_keys": len(all_keys),
        "by_pattern": by_pattern,
    }


def _matching_pattern(key: str) -> str:
    for pattern, _classification, _note in _KEY_PATTERNS:
        if fnmatch.fnmatchcase(key, pattern):
            return pattern
    return key


# ---------------------------------------------------------------------------
# TTL backfill
# ---------------------------------------------------------------------------

def _backfill_ttls(inventory: dict, apply: bool, requests_module=requests) -> dict:
    """For every pattern in _TTL_BACKFILL_SECONDS, find keys with TTL == -1
    (no expiry) and EXPIRE them. Dry-run unless apply=True. Refuses on
    principle to act on a PROTECTED pattern or "line_subscriptions",
    regardless of what _TTL_BACKFILL_SECONDS contains -- defense in depth
    against a future editing mistake."""
    result = {"checked": 0, "no_ttl_found": [], "backfilled": 0}
    if not _TTL_BACKFILL_SECONDS:
        return result

    for pattern, ttl_seconds in _TTL_BACKFILL_SECONDS.items():
        classification, _ = classify_key(pattern.replace("*", "sentinel"))
        if classification == PROTECTED or pattern == "line_subscriptions":
            raise RuntimeError(
                f"refusing to TTL-backfill protected pattern {pattern!r} -- "
                "this is a bug in _TTL_BACKFILL_SECONDS, not a runtime condition"
            )
        bucket = inventory["by_pattern"].get(pattern)
        if not bucket:
            continue
        keys = bucket["keys"]
        for chunk in _chunk(keys, _TTL_BATCH_SIZE):
            result["checked"] += len(chunk)
            ttl_results = redis_pipeline([["TTL", k] for k in chunk], requests_module=requests_module)
            no_ttl_keys = [
                k for k, r in zip(chunk, ttl_results)
                if isinstance(r, dict) and r.get("result") == -1
            ]
            result["no_ttl_found"].extend(no_ttl_keys)
            if apply and no_ttl_keys:
                expire_results = redis_pipeline(
                    [["EXPIRE", k, ttl_seconds] for k in no_ttl_keys],
                    requests_module=requests_module,
                )
                result["backfilled"] += sum(
                    1 for r in expire_results if isinstance(r, dict) and r.get("result") == 1
                )
    return result


# ---------------------------------------------------------------------------
# Deletion (legacy_dead_safe_to_delete only)
# ---------------------------------------------------------------------------

def _delete_legacy_keys(inventory: dict, apply: bool, requests_module=requests) -> dict:
    """Delete every key classified LEGACY_DEAD_SAFE_TO_DELETE. Dry-run
    unless apply=True. Re-validates each key's classification right before
    deleting it (not just trusting the inventory snapshot), and hard-stops
    if a single one of them is PROTECTED -- this should be structurally
    impossible given _KEY_PATTERNS, but the check costs nothing and this is
    the one place in the job that can actually destroy data."""
    targets: list[str] = []
    for label, bucket in inventory["by_pattern"].items():
        if bucket["classification"] != LEGACY_DEAD_SAFE_TO_DELETE:
            continue
        targets.extend(bucket["keys"])

    # The inventory only samples up to _SIZE_SAMPLE_PER_PATTERN example keys
    # per pattern; re-SCAN the legacy pattern(s) specifically to get the full
    # set of keys to delete, not just the bounded sample.
    full_targets: list[str] = []
    for pattern, classification, _note in _KEY_PATTERNS:
        if classification == LEGACY_DEAD_SAFE_TO_DELETE:
            full_targets.extend(redis_scan_all(pattern, requests_module=requests_module))

    for key in full_targets:
        if _is_protected(key):
            raise RuntimeError(
                f"refusing to delete {key!r}: classified protected on re-check "
                "-- this must never happen and indicates a bug in _KEY_PATTERNS"
            )

    deleted = 0
    if apply:
        for chunk in _chunk(full_targets, _DELETE_BATCH_SIZE):
            del_results = redis_pipeline([["DEL", k] for k in chunk], requests_module=requests_module)
            deleted += sum(
                int(r.get("result", 0)) for r in del_results if isinstance(r, dict)
            )

    return {
        "candidates": len(full_targets),
        "deleted": deleted if apply else 0,
        "dry_run": not apply,
        "sample_keys": full_targets[:_SIZE_SAMPLE_PER_PATTERN],
    }


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

def main(argv=None) -> int:
    rest_url = _redis_url()
    token = _redis_token()
    if not rest_url or not token:
        log_event(event="missing_credentials",
                   note="UPSTASH_REDIS_REST_URL / UPSTASH_REDIS_REST_TOKEN not set")
        return 1

    apply = os.environ.get("DB_MAINTENANCE_APPLY", "").strip().lower() == "true"
    t_start = time.perf_counter()

    dbsize_before = redis_dbsize()
    inventory = build_inventory()
    ttl_result = _backfill_ttls(inventory, apply=apply)
    delete_result = _delete_legacy_keys(inventory, apply=apply)
    dbsize_after = redis_dbsize() if apply else dbsize_before

    by_classification: dict[str, dict] = {}
    for label, bucket in inventory["by_pattern"].items():
        agg = by_classification.setdefault(bucket["classification"], {"count": 0, "estimated_bytes": 0, "patterns": 0})
        agg["count"] += bucket["count"]
        agg["estimated_bytes"] += bucket["estimated_total_bytes"]
        agg["patterns"] += 1

    unknown_examples = [
        label for label, bucket in inventory["by_pattern"].items()
        if bucket["classification"] == UNKNOWN
    ][:20]

    log_event(
        event="run_summary",
        dry_run=not apply,
        elapsed_seconds=round(time.perf_counter() - t_start, 2),
        total_keys_scanned=inventory["total_keys"],
        dbsize_before=dbsize_before,
        dbsize_after=dbsize_after,
        by_classification=by_classification,
        unknown_key_examples=unknown_examples,
        unknown_pattern_count=len([
            b for b in inventory["by_pattern"].values() if b["classification"] == UNKNOWN
        ]),
        ttl_backfill=ttl_result,
        legacy_delete=delete_result,
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
