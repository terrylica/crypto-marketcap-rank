#!/usr/bin/env python3
"""Report the outcome of one daily collection run (ADR-0010, amends the 2025-12-03 Pushover ADR).

Runs in the "Monitor Daily Collection" workflow, which starts when "Daily Cryptocurrency Rankings
Collection" completes (``workflow_run``) and every six hours as a safety net (``schedule``).

Every outcome of a collection run becomes one record in the owner's records store (a Firestore
``events`` document, the same schema the owner's other writers use). Pushover is kept only for what
needs attention:

- failure or cancellation: paged when the previous completed collection run did not already page
  (page on change);
- success right after a run that paged: a "recovered" push, paired with that page;
- routine success: a record only, no push.

The record is written before any push, create-only (``exists: false``), with an id derived from the
collection run and attempt. It is also the memory that stops repeats: the six-hourly sweep and a
manual dispatch push only when they are the first to write that run's record (``written``); a run
already recorded (``ALREADY_EXISTS``) was handled before. When the record cannot be written, only
the ``workflow_run`` trigger, which fires once per completed run, still pushes.

Credential: the job's own GitHub OIDC token, exchanged at Google STS through the records store's
workload identity pool (no stored key, no GitHub secret). Configuration is three repository
variables, ``RECORDS_GCP_PROJECT``, ``RECORDS_WIF_PROVIDER`` and ``RECORDS_AREA`` (the store's area
name, which its schema requires); without them the record is skipped with a warning. Pushover's
credentials stay in Doppler and are fetched with the ``DOPPLER_TOKEN`` service token only when a
push is due.

Best effort, never fails the job: every error is logged as a workflow warning and the exit code is 0.

Usage (from the workflow, with the env it sets): ``python3 .github/scripts/report_run.py``
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Mapping
from typing import Any

SCHEMA = 1
SOURCE = "crypto-marketcap-rank/daily-collection"
JOB = "daily-collection"
HOST = "github-actions"
COLLECTION_WORKFLOW = "daily-collection.yml"
SUMMARY_MAX = 500
ERROR_MAX = 300
TIMEOUT_S = 15
CROCKFORD = "0123456789abcdefghjkmnpqrstvwxyz"
STS_URL = "https://sts.googleapis.com/v1/token"
FIRESTORE_URL = "https://firestore.googleapis.com/v1"
GITHUB_API = "https://api.github.com"
PUSHOVER_URL = "https://api.pushover.net/1/messages.json"
DOPPLER_URL = "https://api.doppler.com/v3/configs/config/secrets/download"
DOPPLER_PROJECT = "crypto-marketcap-rank"
DOPPLER_CONFIG = "prd"
TIME_FIELDS = {"ts", "queued_at"}
# Conclusions of a previous run that sent a page; a success after one of them sends "recovered".
PAGED_CONCLUSIONS = {"failure", "cancelled", "timed_out", "startup_failure"}
FAILED_CONCLUSIONS = {"failure", "timed_out", "startup_failure"}
STATE_FOR_CONCLUSION = {
    "success": "ok",
    "failure": "failed",
    "timed_out": "failed",
    "startup_failure": "failed",
    "skipped": "skipped",
}
# Log lines worth quoting in a failure page, e.g. "❌ DuckDB build failed: ...".
ERROR_LINE = re.compile(r"❌|##\[error\]|Traceback|\b\w*(Error|Exception)\b")
LOG_PREFIX = re.compile(r"^\S+Z\s+")  # GitHub's timestamp in front of every log line

# (method, url, headers, body) -> (HTTP status, parsed JSON, or {"text": ...} when not JSON)
Http = Callable[[str, str, Mapping[str, str], bytes | None], tuple[int, Any]]


def warn(msg: str) -> None:
    """A workflow warning annotation: visible on the run page, never fails the step."""
    print(f"::warning title=report_run::{msg}")


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


_OPENER = urllib.request.build_opener(_NoRedirect)


def http(method: str, url: str, headers: Mapping[str, str], body: bytes | None) -> tuple[int, Any]:
    """One request, redirects not followed (a job log answers 302 to a signed URL that must not
    receive the GitHub token); a redirect returns {"location": ...}."""
    req = urllib.request.Request(url, data=body, method=method, headers=dict(headers))
    try:
        with _OPENER.open(req, timeout=TIMEOUT_S) as r:
            raw = r.read()
            status = r.status
    except urllib.error.HTTPError as e:
        if e.code in (301, 302, 303, 307, 308):
            return e.code, {"location": e.headers.get("Location", "")}
        raw = e.read()
        status = e.code
    try:
        return status, json.loads(raw) if raw else {}
    except ValueError:
        return status, {"text": raw.decode("utf-8", "replace")}


def stable_id(key: str) -> str:
    """20 characters of the records store's id alphabet, derived from the run (not time-ordered)."""
    return "".join(CROCKFORD[b & 31] for b in hashlib.sha256(key.encode()).digest()[:20])


def iso(t: dt.datetime) -> str:
    return t.astimezone(dt.UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def parse_time(v: str | None) -> dt.datetime | None:
    if not v:
        return None
    try:
        return dt.datetime.fromisoformat(v.replace("Z", "+00:00"))
    except ValueError:
        return None


def _lines(*pairs: tuple[str, str | None]) -> str:
    """'Label: value' lines, leaving out every value that is absent."""
    return "\n".join(f"{label}: {value}" for label, value in pairs if value)


# --- GitHub: the collection run being reported, and the one before it -------------------------


def _gh_headers(env: Mapping[str, str]) -> dict[str, str]:
    headers = {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28"}
    if env.get("GH_TOKEN"):
        headers["Authorization"] = f"Bearer {env['GH_TOKEN']}"
    return headers


def newest_completed(runs: list[Mapping[str, Any]], before: str | None = None) -> Mapping[str, Any] | None:
    """The newest completed run, optionally only among those created before ``before``."""
    done = [
        r for r in runs if r.get("status") == "completed" and (before is None or str(r.get("created_at", "")) < before)
    ]
    done.sort(key=lambda r: str(r.get("created_at", "")), reverse=True)
    return done[0] if done else None


def subject_run(env: Mapping[str, str], call: Http) -> Mapping[str, Any] | None:
    """The collection run to report: the one that triggered this monitor run, else the newest
    completed one (schedule, dispatch). None when there is none or the lookup failed."""
    repo = env.get("GITHUB_REPOSITORY", "")
    headers = _gh_headers(env)
    run_id = env.get("SUBJECT_RUN_ID", "")
    if run_id.isdigit():
        status, j = call("GET", f"{GITHUB_API}/repos/{repo}/actions/runs/{run_id}", headers, None)
        if status == 200:
            return j
        warn(f"GitHub lookup of collection run {run_id} failed (HTTP {status})")
        return None
    url = (
        f"{GITHUB_API}/repos/{repo}/actions/workflows/{COLLECTION_WORKFLOW}/runs?per_page=20&exclude_pull_requests=true"
    )
    status, j = call("GET", url, headers, None)
    if status != 200:
        warn(f"GitHub lookup of collection runs failed (HTTP {status})")
        return None
    return newest_completed(j.get("workflow_runs", []))


def previous_conclusion(env: Mapping[str, str], run: Mapping[str, Any], call: Http) -> str | None:
    """Conclusion of the collection run completed just before ``run``: its own previous attempt
    after a re-run, else the newest completed run on the same branch created before it. None when
    there is none or the lookup failed (a failure then pages: a duplicate beats a missed page)."""
    repo = env.get("GITHUB_REPOSITORY", "")
    headers = _gh_headers(env)
    attempt = int(run.get("run_attempt") or 1)
    if attempt > 1:
        url = f"{GITHUB_API}/repos/{repo}/actions/runs/{run['id']}/attempts/{attempt - 1}"
        status, j = call("GET", url, headers, None)
        if status == 200:
            return j.get("conclusion")
        warn(f"GitHub lookup of the previous attempt failed (HTTP {status})")
        return None
    query = {"per_page": "20", "exclude_pull_requests": "true"}
    if run.get("head_branch"):
        query["branch"] = str(run["head_branch"])
    url = f"{GITHUB_API}/repos/{repo}/actions/workflows/{COLLECTION_WORKFLOW}/runs?{urllib.parse.urlencode(query)}"
    status, j = call("GET", url, headers, None)
    if status != 200:
        warn(f"GitHub lookup of earlier collection runs failed (HTTP {status})")
        return None
    others = [r for r in j.get("workflow_runs", []) if r.get("id") != run.get("id")]
    prev = newest_completed(others, before=str(run.get("created_at", "")))
    return prev.get("conclusion") if prev else None


def failure_detail(env: Mapping[str, str], run: Mapping[str, Any], call: Http) -> tuple[str | None, str | None]:
    """(failed step, error excerpt) of a failed run, each None if unknown."""
    repo = env.get("GITHUB_REPOSITORY", "")
    headers = _gh_headers(env)
    status, j = call("GET", f"{GITHUB_API}/repos/{repo}/actions/runs/{run['id']}/jobs", headers, None)
    if status != 200:
        return None, None
    failed = [x for x in j.get("jobs", []) if x.get("conclusion") == "failure"]
    if not failed:
        return None, None
    job = failed[0]
    steps = [s.get("name") for s in job.get("steps", []) if s.get("conclusion") == "failure"]
    step = f"{job.get('name')} / {steps[0]}" if steps else job.get("name")
    status, j = call("GET", f"{GITHUB_API}/repos/{repo}/actions/jobs/{job['id']}/logs", headers, None)
    if status in (301, 302, 303, 307, 308) and j.get("location"):
        status, j = call("GET", j["location"], {}, None)  # signed URL: no GitHub token
    text = j.get("text") if status == 200 else None
    if not text:
        return step, None
    hits = [LOG_PREFIX.sub("", ln).strip() for ln in text.splitlines() if ERROR_LINE.search(ln)]
    hits = [h for h in hits if h and "Process completed with exit code" not in h]
    if not hits:
        return step, None
    excerpt = "\n".join(dict.fromkeys(hits[-3:]))
    return step, excerpt[: ERROR_MAX - 1] + "…" if len(excerpt) > ERROR_MAX else excerpt


# --- Decisions --------------------------------------------------------------------------------


def pushover_notice(
    conclusion: str, previous: str | None, *, started: str | None, step: str | None, error: str | None
) -> tuple[str, str, str, int] | None:
    """(title, message, sound, priority) to push, or None when the run is a record only.

    Pages on change (owner's rule, 2026-12-06): a failure or cancellation pages only when the
    previous completed run did not already page; a repeat of a paged state is a record only. The
    first success after a paged run sends "Recovered", paired with that page. When the previous run
    is unknown (lookup failed, or no earlier run) a failure pages: missing a page is worse than a
    duplicate. The run link travels in Pushover's url field (send_pushover)."""
    if conclusion == "success":
        if previous not in PAGED_CONCLUSIONS:
            return None
        return (
            "✅ Daily Collection Recovered",
            _lines(("Recovered after", previous), ("Run started", started)),
            "magic",
            0,
        )
    if conclusion not in PAGED_CONCLUSIONS or previous in PAGED_CONCLUSIONS:
        return None
    if conclusion in FAILED_CONCLUSIONS:
        body = _lines(("Conclusion", conclusion), ("Failed at", step), ("Run started", started))
        if error:
            body = f"{body}\n\n{error}"
        return "❌ Daily Collection Failed", body, "siren", 1
    return "⚠️ Daily Collection Cancelled", _lines(("Conclusion", conclusion), ("Run started", started)), "mechanical", 0


def notice_kind(notice: tuple[str, str, str, int] | None, conclusion: str) -> str | None:
    if notice is None:
        return None
    return "recovered" if conclusion == "success" else "page"


def build_event(
    env: Mapping[str, str],
    run: Mapping[str, Any],
    *,
    now: dt.datetime,
    previous: str | None,
    notice: str | None,
    step: str | None,
    error: str | None,
) -> dict[str, Any]:
    conclusion = str(run.get("conclusion") or "")
    state = STATE_FOR_CONCLUSION.get(conclusion, "warning")
    run_id = run.get("id")
    attempt = int(run.get("run_attempt") or 1)
    started = parse_time(run.get("run_started_at"))
    ended = parse_time(run.get("updated_at"))
    duration_ms = max(0, round((ended - started).total_seconds() * 1000)) if started and ended else None

    if state == "ok":
        parts = ["daily rankings collected and released"]
    else:
        parts = [f"daily-collection {conclusion}" if conclusion else "daily-collection"]
        if step:
            parts.append(f"at {step}")
    if started:
        parts.append(f"started {iso(started)}")
    if duration_ms is not None:
        parts.append(f"{round(duration_ms / 60000)} min")
    if error:
        parts.append(error.splitlines()[-1])
    summary = ", ".join(parts)
    if len(summary) > SUMMARY_MAX:
        summary = summary[: SUMMARY_MAX - 1] + "…"

    repo = env.get("GITHUB_REPOSITORY", "")
    return {
        "schema": SCHEMA,
        "id": stable_id(f"{repo}/{run_id}/{attempt}/{JOB}"),
        "ts": iso(ended or now),
        "area": env.get("RECORDS_AREA") or None,
        "source": SOURCE,
        "host": HOST,
        "job": JOB,
        "state": state,
        "exit_code": 0 if state == "ok" else None,  # GitHub exposes no job exit code
        "duration_ms": duration_ms,
        "summary": summary,
        "text": None,
        "text_sha256": None,
        "channel": None,
        "to": None,
        "run_id": f"{run_id}/{attempt}" if run_id else None,
        "url": run.get("html_url") or None,
        "extra": {
            "repository": repo,
            "conclusion": conclusion or None,
            "trigger": run.get("event") or None,
            "branch": run.get("head_branch") or None,
            "sha": run.get("head_sha") or None,
            "failed_step": step,
            "error": error,
            "previous_conclusion": previous,
            "notice": notice,  # the push decided for this run: "page", "recovered" or None
            "reported_by": env.get("TRIGGER") or None,
            "monitor_run_id": env.get("GITHUB_RUN_ID") or None,
        },
        "queued_at": iso(now),
    }


# --- Records store ----------------------------------------------------------------------------


def encode_value(v: Any, key: str | None = None) -> dict[str, Any]:
    if v is None:
        return {"nullValue": None}
    if isinstance(v, bool):
        return {"booleanValue": v}
    if isinstance(v, int):
        return {"integerValue": str(v)}
    if isinstance(v, float):
        return {"doubleValue": v}
    if isinstance(v, str):
        return {"timestampValue": v} if key in TIME_FIELDS else {"stringValue": v}
    if isinstance(v, list):
        return {"arrayValue": {"values": [encode_value(x) for x in v]}}
    if isinstance(v, dict):
        return {"mapValue": {"fields": {k: encode_value(x) for k, x in v.items()}}}
    raise TypeError(f"cannot store a {type(v).__name__}")


def commit_body(project: str, event: Mapping[str, Any]) -> dict[str, Any]:
    """One create-only write (needs only datastore.entities.create); Firestore stamps received_at."""
    name = f"projects/{project}/databases/(default)/documents/events/{event['id']}"
    return {
        "writes": [
            {
                "update": {"name": name, "fields": {k: encode_value(v, k) for k, v in event.items()}},
                "currentDocument": {"exists": False},
                "updateTransforms": [{"fieldPath": "received_at", "setToServerValue": "REQUEST_TIME"}],
            }
        ]
    }


def access_token(env: Mapping[str, str], provider: str, call: Http) -> str:
    """GitHub OIDC token -> Google STS federated access token (no service account)."""
    req_url, req_token = env.get("ACTIONS_ID_TOKEN_REQUEST_URL"), env.get("ACTIONS_ID_TOKEN_REQUEST_TOKEN")
    if not req_url or not req_token:
        raise RuntimeError("no GitHub OIDC token (the job needs permissions: id-token: write)")
    audience = urllib.parse.quote(f"https://iam.googleapis.com/{provider}", safe="")
    status, j = call("GET", f"{req_url}&audience={audience}", {"Authorization": f"bearer {req_token}"}, None)
    if status != 200 or not j.get("value"):
        raise RuntimeError(f"GitHub OIDC token request failed: HTTP {status}")
    body = {
        "grant_type": "urn:ietf:params:oauth:grant-type:token-exchange",
        "audience": f"//iam.googleapis.com/{provider}",
        "scope": "https://www.googleapis.com/auth/datastore",
        "requested_token_type": "urn:ietf:params:oauth:token-type:access_token",
        "subject_token_type": "urn:ietf:params:oauth:token-type:jwt",
        "subject_token": j["value"],
    }
    status, j = call("POST", STS_URL, {"Content-Type": "application/json"}, json.dumps(body).encode())
    if status != 200 or not j.get("access_token"):
        raise RuntimeError(
            f"STS token exchange failed: HTTP {status} {j.get('error', '')} {j.get('error_description', '')}".strip()
        )
    return str(j["access_token"])


def write_record(event: Mapping[str, Any], env: Mapping[str, str], call: Http) -> str:
    """'written', 'already' or 'skipped: <why>'. Raises on a failed write."""
    missing = [k for k in ("RECORDS_GCP_PROJECT", "RECORDS_WIF_PROVIDER", "RECORDS_AREA") if not env.get(k)]
    if missing:
        return f"skipped: repository variables not set: {', '.join(missing)}"
    project, provider = env["RECORDS_GCP_PROJECT"], env["RECORDS_WIF_PROVIDER"]
    token = access_token(env, provider, call)
    url = f"{FIRESTORE_URL}/projects/{project}/databases/(default)/documents:commit"
    headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
    status, j = call("POST", url, headers, json.dumps(commit_body(project, event)).encode())
    if status == 200:
        return "written"
    if status == 409 or (j.get("error") or {}).get("status") == "ALREADY_EXISTS":
        return "already"
    raise RuntimeError(f"Firestore commit failed: HTTP {status} {(j.get('error') or {}).get('message', '')}".strip())


# --- Pushover ---------------------------------------------------------------------------------


def pushover_credentials(env: Mapping[str, str], call: Http) -> tuple[str, str] | None:
    """(app token, user key) from Doppler, read with the DOPPLER_TOKEN service token."""
    if not env.get("DOPPLER_TOKEN"):
        warn("DOPPLER_TOKEN is missing; the push was not sent")
        return None
    query = urllib.parse.urlencode({"project": DOPPLER_PROJECT, "config": DOPPLER_CONFIG, "format": "json"})
    headers = {"Authorization": f"Bearer {env['DOPPLER_TOKEN']}", "Accept": "application/json"}
    status, j = call("GET", f"{DOPPLER_URL}?{query}", headers, None)
    token, user = (j.get("PUSHOVER_APP_TOKEN"), j.get("PUSHOVER_USER_KEY")) if status == 200 else (None, None)
    if not token or not user:
        warn(f"Pushover credentials not read from Doppler (HTTP {status}); the push was not sent")
        return None
    print(f"::add-mask::{token}")
    print(f"::add-mask::{user}")
    return str(token), str(user)


def send_pushover(
    env: Mapping[str, str], run: Mapping[str, Any], notice: tuple[str, str, str, int], call: Http
) -> bool:
    creds = pushover_credentials(env, call)
    if creds is None:
        return False
    title, message, sound, priority = notice
    form = {
        "token": creds[0],
        "user": creds[1],
        "title": title,
        "message": message or title,
        "sound": sound,
        "priority": str(priority),
    }
    if run.get("html_url"):
        form |= {"url": str(run["html_url"]), "url_title": "GitHub Actions run"}
    headers = {"Content-Type": "application/x-www-form-urlencoded"}
    status, j = call("POST", PUSHOVER_URL, headers, urllib.parse.urlencode(form).encode())
    if status == 200:
        print(f"Pushover sent: {title}")
        return True
    warn(f"Pushover failed: HTTP {status} {j.get('errors', '')}")
    return False


def should_push(result: str, trigger: str) -> bool:
    """Push only from the evaluation that owns the outcome: the one that wrote the record, or, when
    no record could be written, the workflow_run trigger (it fires once per completed run)."""
    if result == "written":
        return True
    if result == "already":
        return False
    return trigger == "workflow_run"


def step_summary(env: Mapping[str, str], lines: list[str]) -> None:
    path = env.get("GITHUB_STEP_SUMMARY")
    if not path:
        return
    try:
        with open(path, "a", encoding="utf-8") as f:
            f.write("## Daily collection report\n\n" + "\n".join(f"- {ln}" for ln in lines) + "\n")
    except OSError:
        pass


def main(env: Mapping[str, str] = os.environ, call: Http = http, now: dt.datetime | None = None) -> int:
    try:
        run = subject_run(env, call)
    except Exception as e:  # best effort: nothing to report is not a failed job
        warn(f"GitHub lookup error: {e}")
        run = None
    if run is None:
        print("No completed collection run to report")
        return 0

    conclusion = str(run.get("conclusion") or "")
    try:
        previous = previous_conclusion(env, run, call)
    except Exception as e:
        warn(f"GitHub lookup error: {e}")
        previous = None
    step = error = None
    if conclusion in FAILED_CONCLUSIONS:
        try:
            step, error = failure_detail(env, run, call)
        except Exception as e:
            warn(f"failure detail not read: {e}")

    notice = pushover_notice(conclusion, previous, started=run.get("run_started_at"), step=step, error=error)
    event = build_event(
        env,
        run,
        now=now or dt.datetime.now(dt.UTC),
        previous=previous,
        notice=notice_kind(notice, conclusion),
        step=step,
        error=error,
    )
    try:
        result = write_record(event, env, call)
    except Exception as e:
        warn(f"record {event['id']} not written: {e}")
        result = "error"
    if result.startswith("skipped"):
        warn(f"record {event['id']} {result}")
    elif result in ("written", "already"):
        print(f"Record {event['id']} {result}: {event['state']} - {event['summary']}")

    trigger = env.get("TRIGGER", "")
    pushed = False
    if notice is None:
        why = f"previous run ({previous}) already paged" if previous in PAGED_CONCLUSIONS else "routine outcome"
        print(f"No Pushover ({why}): record only")
    elif not should_push(result, trigger):
        print(f"No Pushover: collection run {run.get('id')} was already reported (record {result})")
    else:
        try:
            pushed = send_pushover(env, run, notice, call)
        except Exception as e:
            warn(f"Pushover error: {e}")

    lines = [
        f"Collection run: {run.get('html_url') or run.get('id')} (attempt {run.get('run_attempt') or 1})",
        f"Conclusion: {conclusion}" if conclusion else None,
        f"Previous run's conclusion: {previous}" if previous else None,
        f"Record {event['id']}: {result}",
        f"Pushover sent: {notice[0]}" if notice and pushed else "Pushover: none",
    ]
    step_summary(env, [ln for ln in lines if ln])
    return 0


if __name__ == "__main__":
    sys.exit(main())
