# ADR-0010: Records for Success, Pushover for Failures and Recoveries

**Status**: Accepted

**Date**: 2026-12-09

**Amends**: [Pushover Doppler Integration](/docs/adr/2025-12-03-pushover-doppler-integration.md) (2025-12-03): the credentials stay where that ADR put them; what is sent, and when, changes.

## Context

The "Monitor Daily Collection" workflow (`.github/workflows/monitor-collection.yml`) sent two kinds of Pushover notice:

- a priority -1 push on every successful collection, every day;
- a priority 1 page on every run of the monitor while the newest collection run was failed. The monitor also runs on a six-hourly schedule as a safety net, so one failed collection paged again on every sweep until a run succeeded. The collection failed on every run from 2026-10-22 to 2026-12-08 (47 runs, all with DuckDB 2.0's removal of `fetch_arrow_table`), and the monitor paged on each of its runs throughout, so the page stopped carrying news and the outage ran for seven weeks.

The owner's notice rule of 2026-12-06 applies to every scheduled job: routine success goes to the owner's records store (one Firestore document per event, append only, kept forever); Pushover is for failures only, paged when the state changes; a "recovered" push is paired with the page it closes, plus a record; and the old notification path is pruned in the same change. The same pattern is already in production in a sibling repository's database-update workflow (its ADR-0029); this ADR adapts it.

## Decision

1. **One step, `Report run outcome`**, in the monitor workflow runs `.github/scripts/report_run.py` (stdlib only, the runner's system `python3`). It replaces the status check, the Doppler CLI install and both Pushover steps.
2. **The subject is a collection run, not a monitor run.** On `workflow_run` it is the run that triggered the monitor; on `schedule` and `workflow_dispatch` it is the newest completed collection run.
3. **Every outcome is a record**: `success` → `ok`; `failure`, `timed_out`, `startup_failure` → `failed`; `skipped` → `skipped`; anything else (such as `cancelled`) → `warning`. Source `crypto-marketcap-rank/daily-collection`, host `github-actions`. A failure's record carries the failed step and up to three error lines from the failed job's log. The document id is derived from repository, collection run id and attempt, and the write is create-only (`exists: false`), so the same run is recorded once however often the monitor looks at it.
4. **Pushover only when the state changes**: a failure or cancellation pages only when the collection run completed before it (its previous attempt after a re-run, else the previous run on the same branch) did not already page (`failure`, `cancelled`, `timed_out` or `startup_failure`). When that run cannot be looked up, a failure pages (a duplicate is better than a missed page). The first success after a paged run sends "✅ Daily Collection Recovered". A routine success sends nothing. A failing streak sends one page and one recovery. The failure page keeps this repository's priority 1 with the `siren` sound, and carries the failed step and the error lines; the cancellation and recovery pushes are priority 0.
5. **The record is written first, and it stops repeats.** The sibling repository's workflow reports from inside the job, once per run. Here a separate monitor looks at the same collection run from up to two triggers, so the push follows the record: the sweep and a manual dispatch push only when they wrote the run's record themselves (`written`). A record that already exists (`ALREADY_EXISTS`) means the run was handled, so no push. When no record can be written (variables unset, token refused, Firestore down), only `workflow_run` pushes; it fires once per completed run, so the sweep never repeats a page. The record therefore stores the push that was decided (`extra.notice`: `page`, `recovered` or null), not whether Pushover accepted it; delivery shows in the monitor run's log and step summary.
6. **Credential: the job's GitHub OIDC token**, exchanged at Google STS through an OIDC provider in the records store's workload identity pool, then a direct Firestore `commit`. The job needs `id-token: write` (OIDC) and `actions: read` (collection runs, jobs and the failed job's log). Configuration is three repository variables, not secrets: `RECORDS_GCP_PROJECT`, `RECORDS_WIF_PROVIDER` (the provider's resource name, `projects/<number>/locations/global/workloadIdentityPools/<pool>/providers/<provider>`) and `RECORDS_AREA` (the store's area name, which its schema requires; kept out of this public repository). The provider's attribute condition must admit this repository and `.github/workflows/monitor-collection.yml` on `main`.
7. **Pushover credentials stay in Doppler** (`crypto-marketcap-rank/prd`, service token `DOPPLER_TOKEN_CMR`). The script reads them over Doppler's API only when a push is due and masks them in the log; the Doppler CLI is no longer installed.
8. **Best effort**: a missing variable, a refused token, a failed write or a failed lookup is a warning annotation on the monitor run, never a failed job.

## Consequences

- No daily success push. The record and the collection run's page carry the outcome.
- A failed collection pages once, not on every sweep, and its page names the failing step and the error.
- One duplicate is possible: if `workflow_run` paged while the record could not be written, the first sweep that can write it pages again. A duplicate is preferred to a missed page, and it happens at most once per collection run.
- Until the provider admits this workflow and the three variables are set, records are skipped with a warning; failures still page from `workflow_run`, and the sweep stays silent.
- Disabling the provider, or narrowing its condition, cuts this writer off without touching the store's other writers.
- `test-pushover.yml` is unchanged: it still sends a test notice on demand.
