# ADR-0011: CoinGecko Demo Key, Hardened Collector, Recorded Data-Licence Risk

**Status**: Accepted

**Date**: 2026-12-11

**Amends**: [ADR-0002](/docs/architecture/decisions/0002-cicd-daily-rankings-database.md) (2025-11-21): its CoinGecko rate figures, its call count and its collector behaviour. Its decision drivers stay, including "**Cost**: Must operate within free tiers (GitHub + CoinGecko)": the Demo plan is free.

## Context

The daily collection has never used an API key. The workflow passes `COINGECKO_API_KEY` from a repository secret that was never set, so every run used CoinGecko's keyless pool and the collector silently fell back to it (it logged `API Key: ✗ Not configured` and paced at 20 s).

- **The keyless pool is per IP and shared.** CoinGecko: "All keyless requests share an IP-based rate pool: Coingecko endpoints: ~5 calls/min (dynamic, varies by server load)" and "The keyless API is not suitable for production workloads, scheduled polling, or high-frequency updates" (<https://docs.coingecko.com/docs/keyless-public-api>). GitHub-hosted runner addresses "include IP addresses used by unrelated services and customers" (<https://docs.github.com/en/actions/reference/runners/github-hosted-runners>), so other workloads on the same address use up the same pool.
- **Failures.** On 2026-09-29 the CDN refused page 1 three times with an HTML 403 page. On 2026-11-27 a run got 20 × 429 and took 43.6 min instead of about 23. On 2026-12-10 a run got 22 × 429, then a plain `Throttled` body, and failed after 37.8 min.
- **The collector made it worse.** On a 429 it slept a fixed 60 s and re-requested at once, backed off 1 s and 2 s between attempts, ignored `Retry-After`, sent the key (when present) as a query parameter, guessed 20,000 coins instead of reading the API's count, and on failure threw away every page already fetched (14,482 coins on 2026-12-10). `src/utils/checkpoint_manager.py` and `src/utils/rate_limiter.py` existed but nothing called them.
- **Date hazard.** The collection date came from the runner clock when Python started, the release tag from the clock again in a later job, so a run crossing midnight UTC could publish one day's data under the next day's tag. A `workflow_dispatch` `date` input stamped today's snapshot with a past date; `/coins/markets` has no history, so that was a mislabel, not a backfill.
- **Demo plan** (free): "100 calls/min" (<https://docs.coingecko.com/docs/errors-and-rate-limits>, raised from 30 on 2026-05-17 per <https://docs.coingecko.com/changelog>), a 10,000-call monthly cap, attribution required (<https://www.coingecko.com/en/api/pricing>). "Each successful request (HTTP 200) deducts 1 credit from your monthly quota" and the key goes in the "**Header** (recommended) `x-cg-demo-api-key`"; "Avoid query string parameters in production" (<https://docs.coingecko.com/demo/reference/authentication>). "All requests count toward your per-minute rate limit — including 4xx and 5xx errors" (errors page).

## Decision

The owner decided on 2026-12-11: a free Demo key now, then a hardened collector; keep publishing the daily releases and record the licence risk.

1. **Key.** A CoinGecko Demo key, created by the owner in CoinGecko's developer dashboard (there is no API to mint one). Its source of truth is the self-custody vault (scope `coingecko`, path `demo_api_key`); the repository secret `COINGECKO_API_KEY` is a deploy copy set from it. It is not stored in the Doppler project that holds the Pushover pair (ADR-0010 item 7).
2. **Header auth.** The key is sent as `x-cg-demo-api-key`, never in the query string, and never logged.
3. **No silent keyless fallback.** A missing or empty key fails the run with an error naming the secret. A local run may pass `--keyless` (paced at 20 s); `--keyless` is refused when `GITHUB_ACTIONS=true`.
4. **Pacing.** One request every 3 s with the key (20/min, a fifth of the Demo limit, so 429s are not expected); 20 s keyless. Measured between request starts.
5. **Retry policy.** No error is re-requested at once.
   - 429: wait the larger of `Retry-After` (seconds or HTTP-date, when sent) and the backoff below; a plain `Throttled` body (an edge-level block) waits at least 120 s.
   - Backoff: 30 s, 60 s, 120 s, 240 s, then 300 s, each times a random factor in [0.75, 1].
   - 403: retried after at least 60 s; the third 403 on one page fails the run as a block (an IP or key block does not lift by waiting).
   - 5xx and network errors: backoff. 401 (key rejected) and other 4xx: fail at once.
   - Budget: 20 min of waiting per page; when the next wait would exceed it, the run fails. Every tunable is a flag (`--interval`, `--page-budget-minutes`, `--resume-max-age-hours`).
6. **Page count from the API.** Pages = ⌈`total` header ÷ 250⌉; the run also ends on a short or empty page. Without the header, the bound is 200 pages.
7. **Keep and resume.** Each page is written atomically to `data/raw/pages/<date>/page-NNNN.json` as it arrives. A failure keeps them; the next run for the same date resumes from the first missing page. Pages are dropped when the oldest is over 6 h old, so one snapshot does not span longer. They are removed once the combined raw file is written. In GitHub Actions, a failed or cancelled job saves them with `actions/cache/save`, and the next attempt the same day restores them (`actions/cache/restore`, keyed by date).
8. **One date.** The workflow decides the collection date once, in UTC, at the start of the collect job; the collector gets it with `--date` and the release job reads it from the job output. `--date` accepts only today or yesterday (UTC). The `workflow_dispatch` `date` input is removed.
9. **Host.** The job stays on GitHub Actions. With a key the runner's IP no longer sets the limit, and ADR-0010's monitor watches this workflow.
10. **Licence risk, recorded.** CoinGecko's API terms say users are "not permitted to sell, rent, lease, sub-license, re-distribute or syndicate access to the Coingecko API or part thereof", and "you are not allowed to duplicate, reproduce, copy, store, derive from or translate any Data" except as permitted (<https://www.coingecko.com/en/api_terms>). Paid "Commercial" plans keep the redistribution bar; only a custom Enterprise licence covers it. This public repository republishes the full daily list as release assets. The owner chose to keep publishing and to record the risk here. The README and each release credit CoinGecko as the data source, as the Demo plan's attribution requires.

## Consequences

- A normal run makes about 70 calls in about 4 min instead of about 23 min, which also shrinks the window in which a run can cross midnight. About 2,100 credits a month, 21 % of the Demo cap.
- Until the secret is set, every run fails at once with `COINGECKO_API_KEY is not set`, and ADR-0010's monitor pages once. The secret must be set before this change is merged.
- If the key is revoked or the monthly cap is reached, the run fails loudly (401 or 429 past the budget) and pages once.
- A transient 429, 403 or 5xx costs minutes, not the day. A run that still fails leaves its pages for a re-run the same day.
- A day that fails entirely is still lost: `/coins/markets` returns only the current snapshot.
- If CoinGecko objects to the redistribution, the options are a written permission, an Enterprise licence, or making the release assets private; none is taken now.

## Removed with this change

The never-called `src/utils/` package (`RateLimiter` with 30/min and 10k/month hard-coded, `CheckpointManager`) and its two tests; the November 2025 no-key experiment (`tools/test_no_api_key_threshold.py`, `tools/monitor_no_api_key_collection.sh`, `docs/warnings/NO_API_KEY_EXPERIMENT.md`, `docs/warnings/EXPERIMENT_FILES_GUIDE.md`); three standalone collectors that duplicated the production one (`tools/collect_coingecko.py`, `tools/fetch_current_rankings.py`, `tools/fetch_all_coin_ids.py`); `scripts/test_builders.py` (it imported a Parquet builder that no longer exists); and the unused `python-dateutil` dependency and `collection` extra.
