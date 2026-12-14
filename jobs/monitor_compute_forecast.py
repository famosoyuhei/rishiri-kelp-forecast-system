"""
Checklist condition 3 (cutover checklist, PR #25 §⑤ / PR #29 §④ / PR #30's
follow-up): external monitoring of jobs/compute_forecast.py's batch job
itself (.github/workflows/compute-forecast-batch.yml).

Why this exists: get_forecast()'s LIVE path is currently the only path
Render actually serves (FORECAST_CUTOVER_ENABLED defaults off -- see
start.py), so a failure of the batch job today self-heals on the next
request. Once the cutover flag is eventually turned on, the batch job
becomes a single point of failure for every spot's forecast, so it needs
its own, independent watcher *before* that happens -- the same role
UptimeRobot already plays for Render's own `/health` endpoint (see
CLAUDE.md's "UptimeRobot設定" entry and docs/RENDER_FREE_TIER_KEEPALIVE.md),
but for a batch job UptimeRobot (an HTTP-ping service) cannot watch.

Design: a SEPARATE, READ-ONLY script/workflow from compute-forecast-batch.yml
itself -- see .github/workflows/monitor-compute-forecast.yml's own comment
for why this is a separate workflow rather than a step added there. This
script never calls Upstash, Open-Meteo, Render, or anything in start.py /
compute_forecast.py; it only reads from the GitHub Actions REST API (via
the workflow's own default GITHUB_TOKEN -- no new PAT, no write scopes)
and, only when an unhealthy condition is found, POSTs a short alert to a
Discord webhook URL read from the RISHIRI_ALERT_DISCORD_WEBHOOK env var
(backed by a GitHub secret of the same name -- see this repo's PR body for
the setup steps; adding that secret is Yuhei's own follow-up task, not
done here).

Alert conditions (all three from the task's own wording):
  (a) the latest COMPLETED run of compute-forecast-batch.yml did not
      conclude as "success" (failure / cancelled / timed_out / ...).
  (b) no run has concluded as "success" within
      EXPECTED_INTERVAL_MINUTES * STALE_MULTIPLIER minutes of now
      (default 360 * 2.0 = 720 minutes = 12h -- 2x
      compute-forecast-batch.yml's own backup `schedule: "0 */6 * * *"`,
      matching the task's own suggested "2x the normal interval" rule).
  (c) the latest successful run's "compute" job logs -- the job id in
      compute-forecast-batch.yml with no explicit `name:`, so the Actions
      API reports its name as the literal job id "compute" -- contain a
      run_summary event (see compute_forecast.py's log_event() calls)
      whose spots_written is below MIN_SPOTS_WRITTEN_RATIO * spots_total
      (default 95%), or whose production_blocked_reason is not null (only
      meaningful once COMPUTE_WRITE_PRODUCTION_KEYS is eventually turned
      on -- while it's off, compute_forecast.py's run_summary always logs
      production_blocked_reason=null, per PR #30's own tests, so this
      branch is simply inert today). If NO run_summary line is found at
      all in that job's logs (e.g. a skip_run exit -- see
      compute_forecast.py main()'s `point_data_list is None` branch, which
      returns 0 without ever calling log_event(event="run_summary")),
      that counts as condition (c) too: spots_written is implicitly 0.

Exit code / "monitor's own failure" (PR body item ⑤): this script's job
is to detect a problem in compute_forecast.py's OWN run history and, if
possible, alert on it -- doing that successfully (finding zero alerts, OR
finding some and logging/sending them, OR finding some but having no
webhook secret configured yet and skipping the send) is all a NORMAL,
successful execution of the monitor itself, so main() returns 0 in every
one of those cases. The one thing that is NOT normal is the monitor being
unable to even perform its own check -- an uncaught exception from the
GitHub API calls in evaluate_health() (bad/expired GITHUB_TOKEN, a
genuinely malformed API response, a network error) propagates out of
main() uncaught, which makes the Python process exit non-zero and the
GitHub Actions job show red. THAT failure path is deliberately left to
GitHub's own "workflow run failed" notification e-mail as the last
resort -- see the workflow file's own comment and the PR body.
"""
from __future__ import annotations

import json
import os
import sys
from datetime import datetime, timezone

import requests

GITHUB_API_BASE = "https://api.github.com"
DEFAULT_WORKFLOW_FILE = "compute-forecast-batch.yml"
DEFAULT_EXPECTED_INTERVAL_MINUTES = 360.0  # matches compute-forecast-batch.yml's own `schedule: "0 */6 * * *"`
DEFAULT_STALE_MULTIPLIER = 2.0  # task wording: "定期実行の間隔の2倍以上"
DEFAULT_MIN_SPOTS_WRITTEN_RATIO = 0.95  # "大幅に不足" threshold; 95% of 334 spots ~= 317
COMPUTE_JOB_NAME = "compute"  # compute-forecast-batch.yml's job id (no explicit `name:` -> displays as its id)
REQUEST_TIMEOUT_SECONDS = 20
DISCORD_CONTENT_LIMIT = 1900  # Discord's hard 2000-char `content` cap, with margin


def log_event(**fields) -> None:
    print(json.dumps({"job": "monitor_compute_forecast", **fields}, ensure_ascii=False, sort_keys=True))


def _github_headers(token: str) -> dict:
    return {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }


def list_recent_runs(repo: str, workflow_file: str, token: str, per_page: int = 15) -> list[dict]:
    url = f"{GITHUB_API_BASE}/repos/{repo}/actions/workflows/{workflow_file}/runs"
    resp = requests.get(
        url, headers=_github_headers(token), params={"per_page": per_page},
        timeout=REQUEST_TIMEOUT_SECONDS,
    )
    resp.raise_for_status()
    return resp.json().get("workflow_runs", [])


def list_run_jobs(repo: str, run_id, token: str) -> list[dict]:
    url = f"{GITHUB_API_BASE}/repos/{repo}/actions/runs/{run_id}/jobs"
    resp = requests.get(url, headers=_github_headers(token), timeout=REQUEST_TIMEOUT_SECONDS)
    resp.raise_for_status()
    return resp.json().get("jobs", [])


def fetch_job_logs(repo: str, job_id, token: str) -> str:
    url = f"{GITHUB_API_BASE}/repos/{repo}/actions/jobs/{job_id}/logs"
    resp = requests.get(url, headers=_github_headers(token), timeout=REQUEST_TIMEOUT_SECONDS)
    resp.raise_for_status()
    return resp.text


def _parse_run_summary(log_text: str):
    """Returns the LAST `{"event": ..., "job": "compute_forecast", ...,
    "event": "run_summary", ...}`-shaped line's parsed dict from a
    compute_forecast.py "compute" job's raw log text, or None if no such
    line is present (e.g. a skip_run exit). GitHub's job-log API prefixes
    every physical line with its own timestamp before the script's own
    stdout, and compute_forecast.py's log_event() dumps with
    sort_keys=True, so "job" is NOT necessarily the first key in the
    object -- this matches on both the "job" and "event" substrings
    appearing anywhere in the line, then parses from the line's first `{`
    onward, rather than assuming either positional order."""
    found = None
    for line in log_text.splitlines():
        if '"job": "compute_forecast"' not in line or '"event": "run_summary"' not in line:
            continue
        start = line.find("{")
        if start == -1:
            continue
        try:
            parsed = json.loads(line[start:])
        except (ValueError, TypeError):
            continue
        if parsed.get("job") == "compute_forecast" and parsed.get("event") == "run_summary":
            found = parsed
    return found


def evaluate_health(
    repo: str,
    token: str,
    *,
    workflow_file: str = DEFAULT_WORKFLOW_FILE,
    expected_interval_minutes: float = DEFAULT_EXPECTED_INTERVAL_MINUTES,
    stale_multiplier: float = DEFAULT_STALE_MULTIPLIER,
    min_spots_written_ratio: float = DEFAULT_MIN_SPOTS_WRITTEN_RATIO,
    now: datetime | None = None,
) -> dict:
    """All GitHub API I/O for this script lives here, so main() only has
    to decide what to do with the result (log, alert-or-skip, exit code).
    Returns {"alerts": [str, ...], "details": {...}} -- an empty "alerts"
    list means healthy. Raises on a GitHub API failure for
    list_recent_runs() (the one call every code path needs); failures of
    the two deeper, optional calls (list_run_jobs/fetch_job_logs) are
    caught locally and turned into their own alert message instead, since
    "couldn't verify spots_written for an otherwise-successful run" is
    itself worth surfacing rather than crashing the whole check."""
    now = now or datetime.now(timezone.utc)
    alerts: list[str] = []
    details: dict = {}

    runs = list_recent_runs(repo, workflow_file, token)
    completed_runs = [r for r in runs if r.get("status") == "completed"]
    if not completed_runs:
        alerts.append(f"no completed runs of {workflow_file} found in recent history")
        return {"alerts": alerts, "details": details}

    # (a) latest completed run's own conclusion.
    latest = completed_runs[0]
    details["latest_run_id"] = latest.get("id")
    details["latest_run_conclusion"] = latest.get("conclusion")
    details["latest_run_html_url"] = latest.get("html_url")
    if latest.get("conclusion") != "success":
        alerts.append(
            f"latest run (#{latest.get('run_number')}, id {latest.get('id')}) "
            f"concluded as {latest.get('conclusion')!r}, not success: {latest.get('html_url')}"
        )

    # (b) time since the most recent SUCCESSFUL run.
    successful = [r for r in completed_runs if r.get("conclusion") == "success"]
    stale_threshold_minutes = expected_interval_minutes * stale_multiplier
    if not successful:
        alerts.append(
            f"no successful run of {workflow_file} found in recent history "
            f"(stale threshold {stale_threshold_minutes:.0f} minutes)"
        )
        return {"alerts": alerts, "details": details}

    latest_success = successful[0]
    details["latest_success_run_id"] = latest_success.get("id")
    finished_at = latest_success.get("updated_at") or latest_success.get("run_started_at")
    age_minutes = None
    if finished_at:
        finished_dt = datetime.fromisoformat(finished_at.replace("Z", "+00:00"))
        age_minutes = (now - finished_dt).total_seconds() / 60.0
        details["latest_success_age_minutes"] = round(age_minutes, 1)
    if age_minutes is None or age_minutes > stale_threshold_minutes:
        alerts.append(
            f"last successful run was {age_minutes} minutes ago "
            f"(threshold {stale_threshold_minutes:.0f} minutes): {latest_success.get('html_url')}"
        )

    # (c) run_summary content of the latest successful run's "compute" job.
    try:
        jobs_list = list_run_jobs(repo, latest_success.get("id"), token)
    except Exception as e:
        alerts.append(
            f"could not list jobs for latest successful run id {latest_success.get('id')}: {type(e).__name__}"
        )
        jobs_list = None

    if jobs_list is not None:
        compute_job = next((j for j in jobs_list if j.get("name") == COMPUTE_JOB_NAME), None)
        if compute_job is None:
            alerts.append(
                f"latest successful run (id {latest_success.get('id')}) has no "
                f"'{COMPUTE_JOB_NAME}' job in its job list"
            )
        else:
            try:
                log_text = fetch_job_logs(repo, compute_job.get("id"), token)
            except Exception as e:
                alerts.append(
                    f"could not fetch logs for '{COMPUTE_JOB_NAME}' job id {compute_job.get('id')}: "
                    f"{type(e).__name__}"
                )
                log_text = None

            if log_text is not None:
                summary = _parse_run_summary(log_text)
                details["run_summary"] = summary
                if summary is None:
                    alerts.append(
                        f"latest successful run's '{COMPUTE_JOB_NAME}' job logged no run_summary "
                        f"event (possibly a skip_run) -- treating spots_written as 0"
                    )
                else:
                    spots_total = summary.get("spots_total") or 0
                    spots_written = summary.get("spots_written") or 0
                    min_required = spots_total * min_spots_written_ratio
                    if spots_total > 0 and spots_written < min_required:
                        alerts.append(
                            f"run_summary spots_written={spots_written} is below the "
                            f"{min_spots_written_ratio:.0%} threshold of spots_total={spots_total} "
                            f"(min required {min_required:.1f})"
                        )
                    blocked_reason = summary.get("production_blocked_reason")
                    if blocked_reason:
                        alerts.append(
                            f"run_summary production_blocked_reason={blocked_reason!r} "
                            f"(production_keys_enabled={summary.get('production_keys_enabled')})"
                        )

                    # 2026-12-14 fix: this check previously only looked at
                    # spots_written (shadow) and production_blocked_reason --
                    # it never read production_spots_written/
                    # production_spots_failed at all. Combined with
                    # compute_forecast.py's own exit-code bug (fixed the same
                    # day: the job used to report success even if EVERY
                    # production-key write failed, as long as production
                    # writes were attempted, i.e. production_blocked_reason
                    # was None), that meant a run where all 334 production
                    # writes failed would both exit 0 AND pass this check
                    # silently -- no alert, ever, for a completely unwritten
                    # production cache. The exit-code fix means such a run no
                    # longer counts as this workflow's "latest successful
                    # run" at all (so condition (a) above already catches it),
                    # but this direct check is kept as well: it surfaces the
                    # specific reason (not just "run failed, go read the
                    # logs"), and it still matters for an OLDER already-
                    # fixed job version's logs, or any future non-fatal
                    # partial-failure design that does not flip the exit code.
                    production_spots_failed = summary.get("production_spots_failed") or 0
                    if (
                        summary.get("production_keys_enabled")
                        and blocked_reason is None
                        and production_spots_failed > 0
                    ):
                        alerts.append(
                            f"run_summary production_spots_failed={production_spots_failed} "
                            f"(production_keys_enabled=True, production_blocked_reason=None, "
                            f"production_spots_written={summary.get('production_spots_written')}) -- "
                            f"production-key writes failed on an otherwise-successful run"
                        )

    return {"alerts": alerts, "details": details}


def send_discord_alert(webhook_url: str, repo: str, alerts: list) -> bool:
    """POSTs a short alert message to a Discord webhook. Returns True on
    a successful (2xx) response, False on ANY exception (network error,
    non-2xx, timeout) -- caught here, never propagated, because a flaky
    Discord endpoint is not this monitor's own failure (see module
    docstring's "monitor's own failure" section); it is only logged."""
    lines = [f"compute_forecast monitor: {len(alerts)} issue(s) detected for {repo}"]
    lines.extend(f"- {a}" for a in alerts)
    content = "\n".join(lines)[:DISCORD_CONTENT_LIMIT]
    try:
        resp = requests.post(webhook_url, json={"content": content}, timeout=REQUEST_TIMEOUT_SECONDS)
        resp.raise_for_status()
        return True
    except Exception as e:
        log_event(event="discord_send_failed", error=type(e).__name__)
        return False


def main(argv=None) -> int:
    repo = os.environ.get("GITHUB_REPOSITORY")
    token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")
    if not repo or not token:
        log_event(event="config_error", reason="missing_repo_or_token")
        return 1

    workflow_file = os.environ.get("COMPUTE_FORECAST_WORKFLOW_FILE", DEFAULT_WORKFLOW_FILE)
    expected_interval_minutes = float(
        os.environ.get("COMPUTE_FORECAST_EXPECTED_INTERVAL_MINUTES", DEFAULT_EXPECTED_INTERVAL_MINUTES)
    )
    stale_multiplier = float(os.environ.get("COMPUTE_FORECAST_STALE_MULTIPLIER", DEFAULT_STALE_MULTIPLIER))
    min_spots_written_ratio = float(
        os.environ.get("COMPUTE_FORECAST_MIN_SPOTS_WRITTEN_RATIO", DEFAULT_MIN_SPOTS_WRITTEN_RATIO)
    )

    result = evaluate_health(
        repo,
        token,
        workflow_file=workflow_file,
        expected_interval_minutes=expected_interval_minutes,
        stale_multiplier=stale_multiplier,
        min_spots_written_ratio=min_spots_written_ratio,
    )
    alerts = result["alerts"]
    log_event(event="health_check_result", alert_count=len(alerts), alerts=alerts, details=result["details"])

    if not alerts:
        log_event(event="healthy")
        return 0

    webhook_url = os.environ.get("RISHIRI_ALERT_DISCORD_WEBHOOK", "").strip()
    if not webhook_url:
        log_event(event="alert_skipped_no_webhook_secret", alert_count=len(alerts))
        return 0

    sent = send_discord_alert(webhook_url, repo, alerts)
    log_event(event="alert_dispatched" if sent else "alert_dispatch_failed", alert_count=len(alerts))
    return 0


if __name__ == "__main__":
    sys.exit(main())
