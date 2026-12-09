"""Tests for .github/scripts/report_run.py (ADR-0010): a record for every collection outcome,
Pushover only for failures on change and recoveries, no repeats from the six-hourly sweep, and
never a failed job."""

import datetime as dt
import importlib.util
import json
import sys
import urllib.parse
from pathlib import Path

import pytest

PATH = Path(__file__).parents[2] / ".github" / "scripts" / "report_run.py"
_spec = importlib.util.spec_from_file_location("report_run", PATH)
assert _spec is not None
assert _spec.loader is not None
rr = importlib.util.module_from_spec(_spec)
sys.modules["report_run"] = rr
_spec.loader.exec_module(rr)

NOW = dt.datetime(2026, 12, 9, 6, 40, tzinfo=dt.UTC)
PROVIDER = "projects/1/locations/global/workloadIdentityPools/records/providers/github-actions"
REPO = "owner/crypto-marketcap-rank"
RUN_URL = f"https://github.com/{REPO}/actions/runs/500"
LOG = (
    "2026-12-09T06:20:00.1Z 2a. Building DuckDB...\n"
    "2026-12-09T06:20:00.2Z ❌ DuckDB build failed: Validation failed: 'DuckDBPyConnection' object "
    "has no attribute 'fetch_arrow_table'\n"
    "2026-12-09T06:20:00.3Z ##[error]Process completed with exit code 1.\n"
)

BASE_ENV = {
    "GITHUB_REPOSITORY": REPO,
    "GITHUB_RUN_ID": "900",
    "GH_TOKEN": "gh-token",
    "TRIGGER": "workflow_run",
    "SUBJECT_RUN_ID": "500",
    "DOPPLER_TOKEN": "dp.st.test",
    "RECORDS_GCP_PROJECT": "records-project",
    "RECORDS_WIF_PROVIDER": PROVIDER,
    "RECORDS_AREA": "test-area",
    "ACTIONS_ID_TOKEN_REQUEST_URL": "https://oidc.example/token?x=1",
    "ACTIONS_ID_TOKEN_REQUEST_TOKEN": "req-token",
}


def gh_run(run_id, conclusion, created, *, status="completed", attempt=1):
    return {
        "id": run_id,
        "status": status,
        "conclusion": conclusion,
        "created_at": created,
        "run_started_at": created,
        "updated_at": created.replace("06:00", "06:25"),
        "run_attempt": attempt,
        "head_branch": "main",
        "head_sha": "abc123",
        "event": "schedule",
        "html_url": f"https://github.com/{REPO}/actions/runs/{run_id}",
    }


class FakeHttp:
    """Answers each endpoint the script calls and records every call."""

    def __init__(
        self,
        conclusion="success",
        previous="success",
        *,
        attempt=1,
        previous_attempt=None,
        latest_in_progress=False,
        firestore_status=200,
        sts_status=200,
        runs_status=200,
        doppler_status=200,
    ):
        self.calls = []
        self.subject = gh_run(500, conclusion, "2026-12-09T06:00:00Z", attempt=attempt)
        self.older = [gh_run(499, previous, "2026-12-08T06:00:00Z")] if previous else []
        self.older.append(gh_run(498, "success", "2026-12-07T06:00:00Z"))
        self.newer = [gh_run(501, None, "2026-12-10T06:00:00Z", status="in_progress")] if latest_in_progress else []
        self.previous_attempt = previous_attempt
        self.firestore_status = firestore_status
        self.sts_status = sts_status
        self.runs_status = runs_status
        self.doppler_status = doppler_status

    def __call__(self, method, url, headers, body):
        self.calls.append((method, url, dict(headers), body))
        api = f"{rr.GITHUB_API}/repos/{REPO}/actions"
        if url == f"{api}/runs/500":
            return self.runs_status, self.subject
        if url == f"{api}/runs/500/attempts/{self.subject['run_attempt'] - 1}":
            return 200, gh_run(500, self.previous_attempt, "2026-12-09T05:00:00Z")
        if url.startswith(f"{api}/workflows/{rr.COLLECTION_WORKFLOW}/runs"):
            if self.runs_status != 200:
                return self.runs_status, {}
            return 200, {"workflow_runs": self.newer + [self.subject] + self.older}
        if url == f"{api}/runs/500/jobs":
            steps = [
                {"name": "Install dependencies", "conclusion": "success"},
                {"name": "Run collection and build", "conclusion": "failure"},
            ]
            return 200, {
                "jobs": [{"id": 77, "name": "Collect & Build Databases", "conclusion": "failure", "steps": steps}]
            }
        if url == f"{api}/jobs/77/logs":
            return 302, {"location": "https://blob.example/log?sig=1"}
        if url == "https://blob.example/log?sig=1":
            return 200, {"text": LOG}
        if url.startswith("https://oidc.example/"):
            return 200, {"value": "github-jwt"}
        if url == rr.STS_URL:
            return self.sts_status, {"access_token": "fed-token"} if self.sts_status == 200 else {
                "error": "invalid_grant"
            }
        if url.endswith("documents:commit"):
            if self.firestore_status == 409:
                return 409, {"error": {"status": "ALREADY_EXISTS"}}
            return self.firestore_status, {} if self.firestore_status == 200 else {"error": {"message": "denied"}}
        if url.startswith(rr.DOPPLER_URL):
            if self.doppler_status != 200:
                return self.doppler_status, {"messages": ["denied"]}
            return 200, {"PUSHOVER_APP_TOKEN": "po-token", "PUSHOVER_USER_KEY": "po-user", "OTHER": "x"}
        if url == rr.PUSHOVER_URL:
            return 200, {"status": 1}
        raise AssertionError(f"unexpected call {method} {url}")

    def to(self, fragment):
        return [c for c in self.calls if fragment in c[1]]


def run(env_overrides=None, **http_kw):
    env = {**BASE_ENV, **(env_overrides or {})}
    fake = FakeHttp(**http_kw)
    assert rr.main(env=env, call=fake, now=NOW) == 0
    return fake


def committed_event(fake):
    ((_, _, headers, body),) = fake.to("documents:commit")
    assert headers["Authorization"] == "Bearer fed-token"
    write = json.loads(body)["writes"][0]
    assert write["currentDocument"] == {"exists": False}
    assert write["updateTransforms"] == [{"fieldPath": "received_at", "setToServerValue": "REQUEST_TIME"}]
    return write["update"]


def extra(fake):
    return committed_event(fake)["fields"]["extra"]["mapValue"]["fields"]


def pushover_form(fake):
    ((_, _, _, body),) = fake.to("api.pushover.net")
    return dict(urllib.parse.parse_qsl(body.decode()))


class TestRoutingByOutcome:
    def test_routine_success_writes_a_record_and_sends_no_push(self):
        fake = run(conclusion="success")
        assert fake.to("api.pushover.net") == []
        assert fake.to("doppler") == []  # credentials are read only when a push is due
        fields = committed_event(fake)["fields"]
        assert fields["state"] == {"stringValue": "ok"}
        assert fields["source"] == {"stringValue": "crypto-marketcap-rank/daily-collection"}
        assert fields["exit_code"] == {"integerValue": "0"}
        assert fields["duration_ms"] == {"integerValue": str(25 * 60 * 1000)}
        assert fields["url"] == {"stringValue": RUN_URL}
        assert fields["run_id"] == {"stringValue": "500/1"}
        assert "collected and released" in fields["summary"]["stringValue"]
        assert extra(fake)["notice"] == {"nullValue": None}

    def test_failure_pages_with_the_error_and_is_recorded(self):
        fake = run(conclusion="failure")
        form = pushover_form(fake)
        assert form["title"] == "❌ Daily Collection Failed"
        assert form["priority"] == "1"
        assert form["token"] == "po-token"
        assert form["user"] == "po-user"
        assert form["url"] == RUN_URL
        assert "Failed at: Collect & Build Databases / Run collection and build" in form["message"]
        assert "fetch_arrow_table" in form["message"]
        assert "exit code 1" not in form["message"]
        fields = committed_event(fake)["fields"]
        assert fields["state"] == {"stringValue": "failed"}
        assert "fetch_arrow_table" in fields["summary"]["stringValue"]
        assert extra(fake)["notice"] == {"stringValue": "page"}
        assert extra(fake)["failed_step"] == {"stringValue": "Collect & Build Databases / Run collection and build"}

    def test_log_redirect_does_not_forward_the_github_token(self):
        fake = run(conclusion="failure")
        ((_, _, headers, _),) = fake.to("blob.example")
        assert "Authorization" not in headers

    def test_cancelled_pages_and_records_a_warning(self):
        fake = run(conclusion="cancelled")
        form = pushover_form(fake)
        assert form["title"] == "⚠️ Daily Collection Cancelled"
        assert form["priority"] == "0"
        assert committed_event(fake)["fields"]["state"] == {"stringValue": "warning"}

    @pytest.mark.parametrize("previous", ["failure", "cancelled", "timed_out"])
    def test_first_success_after_a_page_sends_recovered(self, previous):
        fake = run(conclusion="success", previous=previous)
        form = pushover_form(fake)
        assert form["title"] == "✅ Daily Collection Recovered"
        assert f"Recovered after: {previous}" in form["message"]
        assert extra(fake)["previous_conclusion"] == {"stringValue": previous}
        assert extra(fake)["notice"] == {"stringValue": "recovered"}

    def test_success_with_no_previous_run_sends_no_push(self):
        fake = run(conclusion="success", previous=None)
        assert fake.to("api.pushover.net") == []

    def test_skipped_run_is_a_record_only(self):
        fake = run(conclusion="skipped", previous="success")
        assert fake.to("api.pushover.net") == []
        assert committed_event(fake)["fields"]["state"] == {"stringValue": "skipped"}


class TestPageOnChange:
    """Owner's rule (2026-12-06): a failure pages only when it changes the state."""

    @pytest.mark.parametrize("conclusion", ["failure", "cancelled"])
    @pytest.mark.parametrize("previous", ["failure", "cancelled", "timed_out", "startup_failure"])
    def test_repeat_of_a_paged_state_is_a_record_only(self, conclusion, previous, capsys):
        fake = run(conclusion=conclusion, previous=previous)
        assert fake.to("api.pushover.net") == []
        assert extra(fake)["notice"] == {"nullValue": None}
        assert extra(fake)["previous_conclusion"] == {"stringValue": previous}
        assert "already paged" in capsys.readouterr().out

    @pytest.mark.parametrize("previous", ["success", "skipped", "neutral"])
    def test_failure_after_a_run_that_did_not_page_pages(self, previous):
        fake = run(conclusion="failure", previous=previous)
        assert pushover_form(fake)["title"] == "❌ Daily Collection Failed"

    def test_failure_with_no_previous_run_pages(self):
        fake = FakeHttp(conclusion="failure", previous=None)
        fake.older = []
        assert rr.main(env=BASE_ENV, call=fake, now=NOW) == 0
        assert len(fake.to("api.pushover.net")) == 1

    def test_rerun_compares_with_its_own_previous_attempt(self):
        fake = run(conclusion="failure", previous="success", attempt=2, previous_attempt="failure")
        assert fake.to("api.pushover.net") == []
        assert extra(fake)["previous_conclusion"] == {"stringValue": "failure"}
        assert committed_event(fake)["fields"]["run_id"] == {"stringValue": "500/2"}

    def test_a_failing_streak_pages_once_and_recovers_once(self):
        sequence = [
            ("success", "success"),
            ("failure", "success"),
            ("failure", "failure"),
            ("cancelled", "failure"),
            ("success", "cancelled"),
            ("success", "success"),
        ]
        pushes = []
        for conclusion, previous in sequence:
            fake = run(conclusion=conclusion, previous=previous)
            pushes.append(pushover_form(fake)["title"] if fake.to("api.pushover.net") else None)
            assert len(fake.to("documents:commit")) == 1  # every run is recorded
        assert pushes == [
            None,
            "❌ Daily Collection Failed",
            None,
            None,
            "✅ Daily Collection Recovered",
            None,
        ]


class TestNoRepeatsFromTheSweep:
    """The six-hourly sweep used to page on every run while the last collection was failed."""

    def sweep(self, **kw):
        return run({"TRIGGER": "schedule", "SUBJECT_RUN_ID": ""}, **kw)

    def test_sweep_reports_the_newest_completed_run(self):
        fake = self.sweep(conclusion="failure", latest_in_progress=True)
        assert committed_event(fake)["fields"]["run_id"] == {"stringValue": "500/1"}

    def test_sweep_of_an_already_recorded_failure_sends_nothing(self, capsys):
        fake = self.sweep(conclusion="failure", firestore_status=409)
        assert fake.to("api.pushover.net") == []
        assert "already reported" in capsys.readouterr().out

    def test_sweep_that_first_records_a_missed_failure_pages(self):
        fake = self.sweep(conclusion="failure")
        assert pushover_form(fake)["title"] == "❌ Daily Collection Failed"

    def test_sweep_without_records_sends_nothing(self):
        fake = self.sweep(conclusion="failure", sts_status=403)
        assert fake.to("api.pushover.net") == []

    def test_dispatch_never_repeats_a_page(self):
        fake = run({"TRIGGER": "workflow_dispatch", "SUBJECT_RUN_ID": ""}, conclusion="failure", firestore_status=409)
        assert fake.to("api.pushover.net") == []

    def test_workflow_run_pages_even_when_the_record_fails(self):
        fake = run(conclusion="failure", sts_status=403)
        assert len(fake.to("api.pushover.net")) == 1

    def test_workflow_run_after_the_sweep_recorded_it_sends_nothing(self):
        fake = run(conclusion="failure", firestore_status=409)
        assert fake.to("api.pushover.net") == []

    def test_record_is_written_before_the_push(self):
        fake = run(conclusion="failure")
        urls = [c[1] for c in fake.calls]
        commit = next(i for i, u in enumerate(urls) if u.endswith("documents:commit"))
        push = urls.index(rr.PUSHOVER_URL)
        assert commit < push

    def test_sweep_with_no_completed_run_does_nothing(self, capsys):
        fake = FakeHttp()
        fake.subject["status"] = "in_progress"
        fake.older = []
        assert rr.main(env={**BASE_ENV, "TRIGGER": "schedule", "SUBJECT_RUN_ID": ""}, call=fake, now=NOW) == 0
        assert fake.to("documents:commit") == []
        assert "No completed collection run" in capsys.readouterr().out


class TestRecordWrite:
    def test_credential_exchange_uses_the_oidc_token_and_provider(self):
        fake = run(conclusion="success")
        ((_, oidc_url, oidc_headers, _),) = fake.to("oidc.example")
        assert oidc_headers["Authorization"] == "bearer req-token"
        assert urllib.parse.quote(f"https://iam.googleapis.com/{PROVIDER}", safe="") in oidc_url
        ((_, _, _, sts_body),) = fake.to(rr.STS_URL)
        sts = json.loads(sts_body)
        assert sts["audience"] == f"//iam.googleapis.com/{PROVIDER}"
        assert sts["subject_token"] == "github-jwt"
        assert sts["subject_token_type"] == "urn:ietf:params:oauth:token-type:jwt"

    def test_document_name_and_schema(self):
        update = committed_event(run(conclusion="success"))
        doc_id = update["name"].rsplit("/", 1)[1]
        assert update["name"] == f"projects/records-project/databases/(default)/documents/events/{doc_id}"
        assert len(doc_id) == 20
        assert set(doc_id) <= set(rr.CROCKFORD)
        f = update["fields"]
        assert f["schema"] == {"integerValue": "1"}
        assert f["area"] == {"stringValue": "test-area"}
        assert f["host"] == {"stringValue": "github-actions"}
        assert f["ts"] == {"timestampValue": "2026-12-09T06:25:00.000Z"}  # when the run ended
        assert f["queued_at"] == {"timestampValue": "2026-12-09T06:40:00.000Z"}
        assert f["text"] == {"nullValue": None}
        assert "received_at" not in f  # stamped by Firestore (REQUEST_TIME)

    def test_id_is_stable_per_collection_run_attempt_not_per_monitor_run(self):
        a = committed_event(run(conclusion="success"))["name"]
        b = committed_event(run({"GITHUB_RUN_ID": "901", "TRIGGER": "schedule"}, conclusion="success"))["name"]
        c = committed_event(run(conclusion="success", attempt=2, previous_attempt="failure"))["name"]
        assert a == b != c

    @pytest.mark.parametrize("var", ["RECORDS_GCP_PROJECT", "RECORDS_WIF_PROVIDER", "RECORDS_AREA"])
    def test_missing_variables_skip_the_record_with_a_warning(self, var, capsys):
        fake = run({var: ""}, conclusion="success")
        assert fake.to("documents:commit") == []
        assert fake.to(rr.STS_URL) == []
        assert "::warning" in capsys.readouterr().out

    def test_missing_oidc_permission_warns_and_the_page_still_goes_out(self, capsys):
        fake = run({"ACTIONS_ID_TOKEN_REQUEST_URL": ""}, conclusion="failure")
        assert len(fake.to("api.pushover.net")) == 1
        assert "id-token: write" in capsys.readouterr().out

    @pytest.mark.parametrize("kw", [{"sts_status": 403}, {"firestore_status": 403}])
    def test_write_errors_never_fail_the_job(self, kw, capsys):
        run(conclusion="success", **kw)
        assert "not written" in capsys.readouterr().out

    def test_github_lookup_failure_reports_nothing_and_exits_zero(self, capsys):
        fake = run(conclusion="failure", runs_status=500)
        assert fake.to("documents:commit") == []
        assert fake.to("api.pushover.net") == []
        assert "lookup of collection run 500 failed" in capsys.readouterr().out


class TestPushoverCredentials:
    def test_credentials_come_from_doppler_and_are_masked(self, capsys):
        fake = run(conclusion="failure")
        ((_, url, headers, _),) = fake.to("doppler")
        query = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(url).query))
        assert query == {"project": "crypto-marketcap-rank", "config": "prd", "format": "json"}
        assert headers["Authorization"] == "Bearer dp.st.test"
        out = capsys.readouterr().out
        assert "::add-mask::po-token" in out
        assert "::add-mask::po-user" in out

    def test_doppler_failure_warns_and_exits_zero(self, capsys):
        fake = run(conclusion="failure", doppler_status=403)
        assert fake.to("api.pushover.net") == []
        assert "not read from Doppler" in capsys.readouterr().out

    def test_missing_doppler_token_warns(self, capsys):
        fake = run({"DOPPLER_TOKEN": ""}, conclusion="failure")
        assert fake.to("api.pushover.net") == []
        assert "DOPPLER_TOKEN is missing" in capsys.readouterr().out


def test_newest_completed_ignores_unfinished_and_newer_runs():
    runs = [
        {"id": 5, "status": "in_progress", "created_at": "2026-12-08"},
        {"id": 4, "status": "queued", "created_at": "2026-12-07T12"},
        {"id": 3, "status": "completed", "conclusion": "failure", "created_at": "2026-12-07"},
        {"id": 2, "status": "completed", "conclusion": "success", "created_at": "2026-12-06"},
    ]
    assert rr.newest_completed(runs)["id"] == 3
    assert rr.newest_completed(runs, before="2026-12-07")["id"] == 2
    assert rr.newest_completed(runs[:2]) is None
