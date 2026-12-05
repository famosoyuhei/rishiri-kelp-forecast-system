#!/usr/bin/env python3
"""THROWAWAY diagnostic -- 2026-12-05 db_maintenance Redis-target audit.

Not part of the application. Never imported by start.py, line_integration.py,
or any production job. Exists only to answer one question, read-only:
does *this* execution context's UPSTASH_REDIS_REST_URL/TOKEN point at the
same Upstash database as another execution context's?

Prints ONLY:
  - sha256(hostname)[:12]   -- never the URL itself, never the token
  - DBSIZE
  - per-pattern key counts for a handful of known production patterns
    (fc:*, fc2:*, om:prefetch:v1:*, forecast:hist:*, nowcast:daily:*,
    amedas:obs:*) plus EXISTS checks for the two singleton keys
    (hoshiba_records:csv, line_subscriptions)

No value is ever read (no GET of any payload) -- only key names/counts and
TTL-free existence checks (EXISTS), matching the same "metadata only, never
bulk payload reads" rule jobs/db_maintenance.py itself follows.

Delete this file once the audit is done; it is not meant to be merged to
main or to run on any schedule.
"""
from __future__ import annotations

import hashlib
import json
import os
import sys
from urllib.parse import urlparse

import requests

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

# Import the two existing, already-shipped URL-builders verbatim -- this
# diagnostic does not reimplement connection logic, it just calls what
# production code already calls, side by side.
import jobs.db_maintenance as dbm  # noqa: E402
import open_meteo_prefetch as omp  # noqa: E402

_PATTERNS = [
    "fc:*",
    "fc2:*",
    "om:prefetch:v1:*",
    "forecast:hist:*",
    "nowcast:daily:*",
    "amedas:obs:*",
]
_SINGLETONS = ["hoshiba_records:csv", "line_subscriptions"]


def _host_hash(url: str) -> str | None:
    if not url:
        return None
    host = urlparse(url).netloc or urlparse(url).path  # path fallback if urlparse
    # saw no scheme (shouldn't happen for a valid https:// URL, but be safe)
    if not host:
        return None
    return hashlib.sha256(host.encode("utf-8")).hexdigest()[:12]


def _dbsize(rest_url: str, token: str) -> int | None:
    if not rest_url or not token:
        return None
    try:
        resp = requests.post(
            rest_url,
            headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
            json=["DBSIZE"],
            timeout=10,
        )
        if resp.status_code != 200:
            return {"_error_status": resp.status_code}
        return resp.json().get("result")
    except Exception as e:
        return {"_error": type(e).__name__}


def _exists(rest_url: str, token: str, key: str) -> int | None:
    try:
        resp = requests.post(
            rest_url,
            headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
            json=["EXISTS", key],
            timeout=10,
        )
        if resp.status_code != 200:
            return None
        return resp.json().get("result")
    except Exception:
        return None


def main() -> int:
    raw_env_url = os.environ.get("UPSTASH_REDIS_REST_URL", "")
    raw_env_token = os.environ.get("UPSTASH_REDIS_REST_TOKEN", "")

    dbm_url = dbm._redis_url()
    omp_url = omp._redis_url()
    token = dbm._redis_token()  # identical token logic in both modules

    result = {
        "diag": "redis_target_audit_2026-12-05",
        "env_var_present": bool(raw_env_url) and bool(raw_env_token),
        "dbm_url_host_hash12": _host_hash(dbm_url),
        "omp_url_host_hash12": _host_hash(omp_url),
        "dbm_vs_omp_url_identical": dbm_url == omp_url,
        "dbsize": _dbsize(dbm_url, token),
        "pattern_counts": {},
        "singleton_exists": {},
    }

    for pattern in _PATTERNS:
        keys = dbm.redis_scan_all(pattern)
        result["pattern_counts"][pattern] = len(keys)

    for key in _SINGLETONS:
        result["singleton_exists"][key] = _exists(dbm_url, token, key)

    print(json.dumps(result, ensure_ascii=False, sort_keys=True, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
