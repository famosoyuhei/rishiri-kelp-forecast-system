"""
Unit tests for jobs/monitor_compute_forecast.py (cutover checklist
condition 3: external monitoring of jobs/compute_forecast.py's batch job).

All GitHub API calls are mocked via monkeypatch on
`jobs.monitor_compute_forecast.requests.get/post` -- the same
`monkeypatch.setattr(module.requests, "get", fake)` pattern already used
throughout tests/test_fetch_all_spots_forecast_cache.py for the same
reason (never make a real HTTP request from a unit test).

Covers the 5 scenarios the task's own prompt lists:
  1. healthy (latest run succeeded, recent, good run_summary) -> no alerts.
  2. latest run failed -> alert present.
  3. no run within the stale-interval window -> alert present.
  4. spots shortfall / production_blocked_reason set -> alert present.
  5. no Discord webhook secret configured -> send is skipped (no POST
     attempted) and main() still returns 0 ("treated as success" -- see
     the module docstring's "monitor's own failure" section), even when
     alerts ARE present.

Run from project root:
    python -m pytest tests/test_monitor_compute_forecast.py -v
"""
from __future__ import annotations

import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import jobs.monitor_compute_forecast as m  # noqa: E402


class _FakeResponse:
    def __init__(self, status_code: int = 200, json_data=None, text: str = ""):
        self.status_code = status_code
        self._json_data = json_data
        self.text = text

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")

    def json(self):
        return self._json_data


def _run_summary_log_line(
    spots_total: int = 334,
    spots_written: int = 334,
    production_blocked_reason=None,
    production_keys_enabled: bool = False,
    production_spots_written: int = 0,
    production_spots_failed: int = 0,
) -> str:
    """Builds one realistic GitHub-Actions-log-style line: a timestamp
    prefix (GitHub's own API behavior) followed by compute_forecast.py's
    actual log_event() output shape (sort_keys=True, so "job" is not
    first)."""
    import json as _json

    payload = {
        "job": "compute_forecast",
        "event": "run_summary",
        "spots_total": spots_total,
        "spots_written": spots_written,
        "spots_failed": spots_total - spots_written,
        "compute_fail_count": 0,
        "production_keys_enabled": production_keys_enabled,
        "production_blocked_reason": production_blocked_reason,
        "production_spots_written": production_spots_written,
        "production_spots_failed": production_spots_failed,
    }
    line = _json.dumps(payload, sort_keys=True, ensure_ascii=False)
    return f"2026-12-13T00:00:05.1234567Z {line}\n"


def _run(run_id=1, conclusion="success", run_number=10, updated_at=None, html_url="http://example/run"):
    return {
        "id": run_id,
        "run_number": run_number,
        "status": "completed",
        "conclusion": conclusion,
        "updated_at": updated_at,
        "run_started_at": updated_at,
        "html_url": html_url,
    }


def _install_api(monkeypatch, *, runs, jobs_by_run=None, logs_by_job=None, post_status=204):
    """Wires fake GET/POST handlers for the three endpoints this script
    calls: list runs, list jobs for a run, fetch a job's logs, plus the
    Discord webhook POST."""
    jobs_by_run = jobs_by_run or {}
    logs_by_job = logs_by_job or {}
    calls = {"get": [], "post": []}

    def _fake_get(url, headers=None, params=None, timeout=None):
        calls["get"].append(url)
        if url.endswith("/actions/workflows/compute-forecast-batch.yml/runs"):
            return _FakeResponse(200, json_data={"workflow_runs": runs})
        if "/actions/runs/" in url and url.endswith("/jobs"):
            run_id = int(url.split("/actions/runs/")[1].split("/jobs")[0])
            return _FakeResponse(200, json_data={"jobs": jobs_by_run.get(run_id, [])})
        if "/actions/jobs/" in url and url.endswith("/logs"):
            job_id = int(url.split("/actions/jobs/")[1].split("/logs")[0])
            return _FakeResponse(200, text=logs_by_job.get(job_id, ""))
        raise AssertionError(f"unexpected GET {url}")

    def _fake_post(url, json=None, timeout=None):
        calls["post"].append((url, json))
        return _FakeResponse(post_status)

    monkeypatch.setattr(m.requests, "get", _fake_get)
    monkeypatch.setattr(m.requests, "post", _fake_post)
    return calls


# ---------------------------------------------------------------------------
# 1. Healthy: latest run succeeded, recent, good run_summary -> no alerts.
# ---------------------------------------------------------------------------

def test_healthy_run_has_no_alerts(monkeypatch):
    now = datetime(2026, 12, 13, 6, 0, 0, tzinfo=timezone.utc)
    recent = (now - timedelta(hours=1)).isoformat().replace("+00:00", "Z")
    runs = [_run(run_id=100, conclusion="success", updated_at=recent)]
    jobs_by_run = {100: [{"id": 9001, "name": "compute"}]}
    logs_by_job = {9001: _run_summary_log_line(spots_total=334, spots_written=334)}
    _install_api(monkeypatch, runs=runs, jobs_by_run=jobs_by_run, logs_by_job=logs_by_job)

    result = m.evaluate_health("acme/repo", "tok", now=now)

    assert result["alerts"] == []
    assert result["details"]["run_summary"]["spots_written"] == 334


# ---------------------------------------------------------------------------
# 2. Latest run failed -> alert present.
# ---------------------------------------------------------------------------

def test_latest_run_failure_triggers_alert(monkeypatch):
    now = datetime(2026, 12, 13, 6, 0, 0, tzinfo=timezone.utc)
    recent = (now - timedelta(hours=1)).isoformat().replace("+00:00", "Z")
    runs = [
        _run(run_id=101, conclusion="failure", updated_at=recent, run_number=11),
        _run(run_id=100, conclusion="success", updated_at=recent, run_number=10),
    ]
    jobs_by_run = {100: [{"id": 9001, "name": "compute"}]}
    logs_by_job = {9001: _run_summary_log_line()}
    _install_api(monkeypatch, runs=runs, jobs_by_run=jobs_by_run, logs_by_job=logs_by_job)

    result = m.evaluate_health("acme/repo", "tok", now=now)

    assert any("concluded as 'failure'" in a for a in result["alerts"])
    assert result["details"]["latest_run_conclusion"] == "failure"


# ---------------------------------------------------------------------------
# 3. No run within the stale-interval window -> alert present.
# ---------------------------------------------------------------------------

def test_no_run_within_interval_triggers_alert(monkeypatch):
    now = datetime(2026, 12, 13, 6, 0, 0, tzinfo=timezone.utc)
    long_ago = (now - timedelta(hours=20)).isoformat().replace("+00:00", "Z")
    runs = [_run(run_id=100, conclusion="success", updated_at=long_ago)]
    jobs_by_run = {100: [{"id": 9001, "name": "compute"}]}
    logs_by_job = {9001: _run_summary_log_line()}
    _install_api(monkeypatch, runs=runs, jobs_by_run=jobs_by_run, logs_by_job=logs_by_job)

    result = m.evaluate_health(
        "acme/repo", "tok", now=now,
        expected_interval_minutes=360.0, stale_multiplier=2.0,
    )

    assert any("minutes ago" in a and "threshold" in a for a in result["alerts"])
    assert result["details"]["latest_success_age_minutes"] > 720


def test_no_completed_runs_at_all_triggers_alert(monkeypatch):
    _install_api(monkeypatch, runs=[])
    result = m.evaluate_health("acme/repo", "tok")
    assert any("no completed runs" in a for a in result["alerts"])


# ---------------------------------------------------------------------------
# 4. Spots shortfall / production_blocked_reason -> alert present.
# ---------------------------------------------------------------------------

def test_spots_written_shortfall_triggers_alert(monkeypatch):
    now = datetime(2026, 12, 13, 6, 0, 0, tzinfo=timezone.utc)
    recent = (now - timedelta(hours=1)).isoformat().replace("+00:00", "Z")
    runs = [_run(run_id=100, conclusion="success", updated_at=recent)]
    jobs_by_run = {100: [{"id": 9001, "name": "compute"}]}
    logs_by_job = {9001: _run_summary_log_line(spots_total=334, spots_written=200)}
    _install_api(monkeypatch, runs=runs, jobs_by_run=jobs_by_run, logs_by_job=logs_by_job)

    result = m.evaluate_health("acme/repo", "tok", now=now)

    assert any("spots_written=200" in a for a in result["alerts"])


def test_production_blocked_reason_triggers_alert(monkeypatch):
    now = datetime(2026, 12, 13, 6, 0, 0, tzinfo=timezone.utc)
    recent = (now - timedelta(hours=1)).isoformat().replace("+00:00", "Z")
    runs = [_run(run_id=100, conclusion="success", updated_at=recent)]
    jobs_by_run = {100: [{"id": 9001, "name": "compute"}]}
    logs_by_job = {
        9001: _run_summary_log_line(
            production_keys_enabled=True, production_blocked_reason="partial_compute_failure",
        )
    }
    _install_api(monkeypatch, runs=runs, jobs_by_run=jobs_by_run, logs_by_job=logs_by_job)

    result = m.evaluate_health("acme/repo", "tok", now=now)

    assert any("production_blocked_reason='partial_compute_failure'" in a for a in result["alerts"])


def test_production_spots_failed_triggers_alert_even_when_not_blocked(monkeypatch):
    """2026-12-14 fix: this check previously never read
    production_spots_written/production_spots_failed at all -- only
    spots_written (shadow) and production_blocked_reason. A run where
    production writes were attempted (production_blocked_reason=None,
    i.e. not blocked up front) but every individual write then failed
    (production_spots_failed > 0) used to pass this check completely
    silently, with no alert, even though the production cache went
    unwritten."""
    now = datetime(2026, 12, 13, 6, 0, 0, tzinfo=timezone.utc)
    recent = (now - timedelta(hours=1)).isoformat().replace("+00:00", "Z")
    runs = [_run(run_id=100, conclusion="success", updated_at=recent)]
    jobs_by_run = {100: [{"id": 9001, "name": "compute"}]}
    logs_by_job = {
        9001: _run_summary_log_line(
            production_keys_enabled=True,
            production_blocked_reason=None,
            production_spots_written=0,
            production_spots_failed=334,
        )
    }
    _install_api(monkeypatch, runs=runs, jobs_by_run=jobs_by_run, logs_by_job=logs_by_job)

    result = m.evaluate_health("acme/repo", "tok", now=now)

    assert any("production_spots_failed=334" in a for a in result["alerts"])


def test_production_spots_failed_zero_triggers_no_extra_alert(monkeypatch):
    """Companion to the above: a healthy run (production writes all
    succeed) must not gain a spurious new alert from this check."""
    now = datetime(2026, 12, 13, 6, 0, 0, tzinfo=timezone.utc)
    recent = (now - timedelta(hours=1)).isoformat().replace("+00:00", "Z")
    runs = [_run(run_id=100, conclusion="success", updated_at=recent)]
    jobs_by_run = {100: [{"id": 9001, "name": "compute"}]}
    logs_by_job = {
        9001: _run_summary_log_line(
            production_keys_enabled=True,
            production_blocked_reason=None,
            production_spots_written=334,
            production_spots_failed=0,
        )
    }
    _install_api(monkeypatch, runs=runs, jobs_by_run=jobs_by_run, logs_by_job=logs_by_job)

    result = m.evaluate_health("acme/repo", "tok", now=now)

    assert result["alerts"] == []


def test_missing_run_summary_line_treated_as_shortfall(monkeypatch):
    """A skip_run exit (compute_forecast.py main()'s point_data_list-is-None
    branch) never logs a run_summary event at all -- the parser must treat
    that as condition (c) too, per the module docstring."""
    now = datetime(2026, 12, 13, 6, 0, 0, tzinfo=timezone.utc)
    recent = (now - timedelta(hours=1)).isoformat().replace("+00:00", "Z")
    runs = [_run(run_id=100, conclusion="success", updated_at=recent)]
    jobs_by_run = {100: [{"id": 9001, "name": "compute"}]}
    logs_by_job = {9001: '2026-12-13T00:00:05Z {"job": "compute_forecast", "event": "skip_run", "reason": "all_spots_forecast_miss"}\n'}
    _install_api(monkeypatch, runs=runs, jobs_by_run=jobs_by_run, logs_by_job=logs_by_job)

    result = m.evaluate_health("acme/repo", "tok", now=now)

    assert any("no run_summary" in a for a in result["alerts"])
    assert result["details"]["run_summary"] is None


# ---------------------------------------------------------------------------
# 5. No Discord webhook secret configured -> skip send, main() still
#    returns 0, even with alerts present.
# ---------------------------------------------------------------------------

def test_main_skips_send_and_still_succeeds_when_secret_unset(monkeypatch):
    now_runs = [_run(run_id=100, conclusion="failure", updated_at=None)]  # guaranteed alert
    calls = _install_api(monkeypatch, runs=now_runs)
    monkeypatch.setenv("GITHUB_REPOSITORY", "acme/repo")
    monkeypatch.setenv("GITHUB_TOKEN", "tok")
    monkeypatch.delenv("RISHIRI_ALERT_DISCORD_WEBHOOK", raising=False)

    logged = []
    monkeypatch.setattr(m, "log_event", lambda **fields: logged.append(fields))

    exit_code = m.main()

    assert exit_code == 0
    assert calls["post"] == []  # never attempted to send
    assert any(e.get("event") == "alert_skipped_no_webhook_secret" for e in logged)


def test_main_sends_alert_when_secret_present(monkeypatch):
    now_runs = [_run(run_id=100, conclusion="failure", updated_at=None)]
    calls = _install_api(monkeypatch, runs=now_runs)
    monkeypatch.setenv("GITHUB_REPOSITORY", "acme/repo")
    monkeypatch.setenv("GITHUB_TOKEN", "tok")
    monkeypatch.setenv("RISHIRI_ALERT_DISCORD_WEBHOOK", "https://discord.example/webhook")

    logged = []
    monkeypatch.setattr(m, "log_event", lambda **fields: logged.append(fields))

    exit_code = m.main()

    assert exit_code == 0
    assert len(calls["post"]) == 1
    assert calls["post"][0][0] == "https://discord.example/webhook"
    assert any(e.get("event") == "alert_dispatched" for e in logged)


def test_main_healthy_run_sends_nothing_even_with_secret_present(monkeypatch):
    now = datetime(2026, 12, 13, 6, 0, 0, tzinfo=timezone.utc)

    class _FakeDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return now
    monkeypatch.setattr(m, "datetime", _FakeDatetime)  # main() reads the real clock
    recent = (now - timedelta(hours=1)).isoformat().replace("+00:00", "Z")
    runs = [_run(run_id=100, conclusion="success", updated_at=recent)]
    jobs_by_run = {100: [{"id": 9001, "name": "compute"}]}
    logs_by_job = {9001: _run_summary_log_line()}
    calls = _install_api(monkeypatch, runs=runs, jobs_by_run=jobs_by_run, logs_by_job=logs_by_job)
    monkeypatch.setenv("GITHUB_REPOSITORY", "acme/repo")
    monkeypatch.setenv("GITHUB_TOKEN", "tok")
    monkeypatch.setenv("RISHIRI_ALERT_DISCORD_WEBHOOK", "https://discord.example/webhook")

    exit_code = m.main()

    assert exit_code == 0
    assert calls["post"] == []


def test_main_returns_1_when_repo_or_token_missing(monkeypatch):
    monkeypatch.delenv("GITHUB_REPOSITORY", raising=False)
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    monkeypatch.delenv("GH_TOKEN", raising=False)
    assert m.main() == 1


def test_discord_send_failure_is_caught_and_logged_not_raised(monkeypatch):
    def _fake_post(url, json=None, timeout=None):
        return _FakeResponse(500)

    monkeypatch.setattr(m.requests, "post", _fake_post)
    logged = []
    monkeypatch.setattr(m, "log_event", lambda **fields: logged.append(fields))

    sent = m.send_discord_alert("https://discord.example/webhook", "acme/repo", ["issue 1"])

    assert sent is False
    assert any(e.get("event") == "discord_send_failed" for e in logged)
