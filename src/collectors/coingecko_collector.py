#!/usr/bin/env python3
# /// script
# dependencies = [
#   "requests>=2.31.0",
# ]
# ///
"""
CoinGecko daily rankings collector (ADR-0011).

Fetches every ranked coin from `/coins/markets`, 250 per page, ordered by market cap. The page
count comes from the API's `total` response header.

Policy (ADR-0011):
- The Demo API key is required. It is read from COINGECKO_API_KEY and sent as the
  `x-cg-demo-api-key` header, never as a query parameter. A run without a key fails, unless the
  caller passes --keyless, which is refused under GitHub Actions.
- Requests are paced at one every 3 s with a key (20/min, a fifth of the Demo plan's 100/min),
  one every 20 s keyless.
- 429 (including the edge's plain-text "Throttled"), 403, 5xx and network errors are retried after
  a wait, never at once. The wait honours Retry-After when present, and otherwise grows
  exponentially (30 s, 60 s, 120 s, 240 s, then 300 s) with jitter. Each page has a 20-minute
  waiting budget; when it runs out, the collection fails.
- Every page is written to data/raw/pages/<date>/ as soon as it arrives. A failed run keeps them,
  and the next run for the same date resumes from the first missing page. They are removed once
  the combined file is written.

Usage:
    uv run src/collectors/coingecko_collector.py [--date YYYY-MM-DD] [--keyless] [...]
"""

from __future__ import annotations

import argparse
import json
import logging
import math
import os
import random
import shutil
import sys
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any

import requests

# SETPROCTITLE-OK: a batch job of a few minutes, not a service.

logging.basicConfig(level=logging.INFO, format="%(asctime)s - %(name)s - %(levelname)s - %(message)s")
logger = logging.getLogger(__name__)

BASE_URL = "https://api.coingecko.com/api/v3"
API_KEY_ENV = "COINGECKO_API_KEY"
API_KEY_HEADER = "x-cg-demo-api-key"
COINS_PER_PAGE = 250  # the endpoint's maximum

KEYED_INTERVAL_S = 3.0  # 20/min, 20 % of the Demo plan's 100/min
KEYLESS_INTERVAL_S = 20.0  # the keyless pool is ~5/min per IP, shared with other users of that IP
BACKOFF_BASE_S = 30.0
BACKOFF_CAP_S = 300.0
THROTTLED_MIN_WAIT_S = 120.0  # the edge's plain "Throttled" is a harder block than the JSON 429
FORBIDDEN_MIN_WAIT_S = 60.0
MAX_FORBIDDEN = 3  # a 403 that persists is an IP or key block; waiting longer does not lift it
PAGE_BUDGET_S = 20 * 60.0  # total waiting allowed on one page before the run fails
RESUME_MAX_AGE_S = 6 * 3600.0  # older saved pages are dropped, so one snapshot spans at most this
NO_TOTAL_MAX_PAGES = 200  # bound when the `total` header is missing (about 70 pages are needed)
REQUEST_TIMEOUT_S = 30


class CollectionError(Exception):
    """The collection cannot complete."""


class MissingApiKeyError(CollectionError):
    """No API key, and keyless collection was not explicitly allowed."""


class RateLimitError(CollectionError):
    """A page stayed rate-limited (429) past its waiting budget."""


class BlockedError(CollectionError):
    """CoinGecko or its CDN refused the request (403) repeatedly."""


@dataclass
class CollectionMetrics:
    """Counters reported at the end of a run and stored in the raw file's metadata."""

    api_calls: int = 0
    rate_limited: int = 0  # 429 responses, including "Throttled"
    retries: int = 0
    waited_s: float = 0.0
    pages_fetched: int = 0
    pages_resumed: int = 0
    total_header: int | None = None
    duration_s: float | None = None
    statuses: dict[str, int] = field(default_factory=dict)


def pages_for(total: int) -> int:
    """Number of pages needed for `total` coins."""
    return max(1, math.ceil(total / COINS_PER_PAGE))


def parse_retry_after(value: str | None, now: datetime) -> float | None:
    """Seconds to wait from a Retry-After header (delta-seconds or HTTP-date), or None."""
    if not value:
        return None
    value = value.strip()
    try:
        return max(0.0, float(value))
    except ValueError:
        pass
    try:
        when = parsedate_to_datetime(value)
    except (TypeError, ValueError):
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=UTC)
    return max(0.0, (when - now).total_seconds())


def resolve_collection_date(value: str | None, today: date) -> str:
    """The collection date: today (UTC) by default. `/coins/markets` returns only the current
    snapshot, so a date other than today or yesterday (a run that crossed midnight) would mislabel
    the data and is refused."""
    if value is None:
        return today.isoformat()
    try:
        chosen = date.fromisoformat(value)
    except ValueError as e:
        raise ValueError(f"--date must be YYYY-MM-DD, got {value!r}") from e
    if chosen not in (today, today - timedelta(days=1)):
        raise ValueError(
            f"--date {value} is not today or yesterday (UTC {today}). The API returns only the current "
            "snapshot, so a collection cannot be labelled with another date."
        )
    return chosen.isoformat()


class CoinGeckoCollector:
    """Collects all ranked coins for one date. See the module docstring for the policy."""

    def __init__(
        self,
        api_key: str | None = None,
        *,
        output_dir: str | Path = "data/raw",
        allow_keyless: bool = False,
        interval_s: float | None = None,
        page_budget_s: float = PAGE_BUDGET_S,
        resume_max_age_s: float = RESUME_MAX_AGE_S,
        session: requests.Session | None = None,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
        jitter: Callable[[], float] = random.random,
        env: Mapping[str, str] = os.environ,
    ):
        key = (api_key if api_key is not None else env.get(API_KEY_ENV, "")).strip()
        if not key:
            if not allow_keyless:
                raise MissingApiKeyError(
                    f"{API_KEY_ENV} is not set. The collection needs the CoinGecko Demo key (ADR-0011); "
                    "in GitHub Actions it comes from the repository secret of the same name. For a local "
                    "test run without a key, pass --keyless."
                )
            if env.get("GITHUB_ACTIONS") == "true":
                raise MissingApiKeyError(
                    f"--keyless is for local runs only; set the {API_KEY_ENV} repository secret (ADR-0011)."
                )
        self.api_key = key or None
        self.output_dir = Path(output_dir)
        self.interval_s = interval_s if interval_s is not None else (KEYED_INTERVAL_S if key else KEYLESS_INTERVAL_S)
        self.page_budget_s = page_budget_s
        self.resume_max_age_s = resume_max_age_s
        self.session = session or requests.Session()
        self._sleep = sleep
        self._clock = clock
        self._now = now
        self._jitter = jitter
        self._last_request: float | None = None
        self.metrics = CollectionMetrics()

        logger.info("CoinGecko collector")
        logger.info(f"  API key: {'present, sent as the ' + API_KEY_HEADER + ' header' if key else 'none (--keyless)'}")
        logger.info(f"  Request interval: {self.interval_s:g}s")
        logger.info(f"  Waiting budget per page: {self.page_budget_s / 60:g} min")
        logger.info(f"  Output directory: {self.output_dir}")

    # ------------------------------------------------------------------ collection

    def collect_all_coins(self, date: str | None = None) -> Path:
        """Collect every ranked coin, resuming from saved pages, and write the combined raw file."""
        date = date or self._now().date().isoformat()
        pages_dir = self.output_dir / "pages" / date
        started = self._clock()
        logger.info(f"Starting collection for {date}")

        pages = self._load_saved_pages(pages_dir)
        self.metrics.pages_resumed = len(pages)
        total = next((p["total"] for p in reversed(pages) if p.get("total") is not None), None)
        self.metrics.total_header = total
        if pages:
            logger.info(f"Resuming after {len(pages)} saved page(s) in {pages_dir}")

        page = len(pages) + 1
        complete = bool(pages) and self._is_last_page(len(pages), pages[-1]["coins"], total)
        while not complete:
            limit = pages_for(total) if total is not None else NO_TOTAL_MAX_PAGES
            if page > limit:
                raise CollectionError(f"Page {page} is past the bound of {limit} pages without reaching the end")
            coins, page_total = self._fetch_page(page)
            if page_total is not None:
                if total is None:
                    logger.info(f"API reports {page_total} coins: {pages_for(page_total)} pages")
                total = page_total
                self.metrics.total_header = page_total
            if not coins:
                logger.info(f"Page {page} is empty: end of the list")
                break
            record = {"page": page, "fetched_at": self._now().isoformat(), "total": page_total, "coins": coins}
            self._write_json(pages_dir / f"page-{page:04d}.json", record)
            pages.append(record)
            self.metrics.pages_fetched += 1
            if page % 10 == 0:
                logger.info(f"Progress: page {page}/{pages_for(total) if total else '?'}")
            complete = self._is_last_page(page, coins, total)
            page += 1

        all_coins, duplicates = self._combine(pages)
        self.metrics.duration_s = self._clock() - started
        output_file = self._save_raw_data(all_coins, date)
        shutil.rmtree(pages_dir, ignore_errors=True)

        m = self.metrics
        logger.info("Collection complete")
        logger.info(f"  Coins: {len(all_coins)} (duplicates skipped: {duplicates})")
        logger.info(f"  Pages: {len(pages)} ({m.pages_resumed} resumed, {m.pages_fetched} fetched)")
        logger.info(
            f"  API calls: {m.api_calls} (429: {m.rate_limited}, retries: {m.retries}, waited {m.waited_s:.0f}s)"
        )
        logger.info(f"  Duration: {m.duration_s:.1f}s")
        logger.info(f"  Saved to: {output_file}")
        return output_file

    @staticmethod
    def _is_last_page(page: int, coins: list, total: int | None) -> bool:
        if len(coins) < COINS_PER_PAGE:
            return True
        return total is not None and page >= pages_for(total)

    @staticmethod
    def _combine(pages: list[dict]) -> tuple[list[dict], int]:
        """Coins in page order, each coin id once (coins can move across a page boundary mid-run)."""
        seen: set[str] = set()
        coins: list[dict] = []
        duplicates = 0
        for record in pages:
            for coin in record["coins"]:
                coin_id = coin.get("id")
                if not coin_id:
                    continue
                if coin_id in seen:
                    duplicates += 1
                    continue
                seen.add(coin_id)
                coins.append(coin)
        return coins, duplicates

    # ------------------------------------------------------------------ one page

    def _fetch_page(self, page: int) -> tuple[list[dict], int | None]:
        """Fetch one page, waiting out rate limits and transient errors within the page budget.

        Returns the coins and the `total` header (None when absent)."""
        params = {
            "vs_currency": "usd",
            "order": "market_cap_desc",
            "per_page": COINS_PER_PAGE,
            "page": page,
            "sparkline": "false",
            "price_change_percentage": "24h",
        }
        headers = {"accept": "application/json"}
        if self.api_key:
            headers[API_KEY_HEADER] = self.api_key

        deadline = self._clock() + self.page_budget_s
        failures = 0
        forbidden = 0
        while True:
            self._pace()
            try:
                response = self.session.get(
                    f"{BASE_URL}/coins/markets", params=params, headers=headers, timeout=REQUEST_TIMEOUT_S
                )
            except requests.RequestException as e:
                reason, error = f"network error: {e}", CollectionError
                wait = self._backoff(failures)
            else:
                self.metrics.api_calls += 1
                status = response.status_code
                self.metrics.statuses[str(status)] = self.metrics.statuses.get(str(status), 0) + 1
                body = (response.text or "")[:200].strip()
                if status == 200:
                    coins = response.json()
                    if not isinstance(coins, list):
                        raise CollectionError(f"Page {page}: expected a JSON list, got {type(coins).__name__}")
                    return coins, _int_header(response.headers.get("total"))
                if status == 429:
                    self.metrics.rate_limited += 1
                    throttled = body.startswith("Throttled")
                    retry_after = parse_retry_after(response.headers.get("Retry-After"), self._now())
                    wait = max(
                        self._backoff(failures),
                        retry_after or 0.0,
                        THROTTLED_MIN_WAIT_S if throttled else 0.0,
                    )
                    reason = "429 Throttled (edge block)" if throttled else "429 rate limited"
                    if retry_after is not None:
                        reason += f", Retry-After {retry_after:g}s"
                    error = RateLimitError
                elif status == 401:
                    raise CollectionError(
                        f"Page {page}: 401, the API key was rejected ({body}). Check the {API_KEY_ENV} value."
                    )
                elif status == 403:
                    forbidden += 1
                    if forbidden >= MAX_FORBIDDEN:
                        raise BlockedError(
                            f"Page {page}: 403 Forbidden {forbidden} times. CoinGecko or its CDN is blocking this "
                            f"client's IP or key; retrying will not lift it. Last body: {body[:120]!r}"
                        )
                    wait = max(self._backoff(failures), FORBIDDEN_MIN_WAIT_S)
                    reason, error = "403 Forbidden", BlockedError
                elif status >= 500:
                    wait = self._backoff(failures)
                    reason, error = f"{status} server error", CollectionError
                else:
                    raise CollectionError(f"Page {page}: HTTP {status}, not retryable: {body}")

            failures += 1
            remaining = deadline - self._clock()
            if wait > remaining:
                raise error(
                    f"Page {page}: {reason}; the next wait ({wait:.0f}s) exceeds the {remaining:.0f}s left of the "
                    f"page's {self.page_budget_s / 60:g}-minute budget after {failures} failed attempt(s). "
                    "Pages already fetched are kept and the next run resumes from this page."
                )
            logger.warning(f"Page {page}: {reason}; waiting {wait:.0f}s (attempt {failures + 1})")
            self.metrics.retries += 1
            self.metrics.waited_s += wait
            self._sleep(wait)

    def _pace(self) -> None:
        """Keep at least `interval_s` between the starts of consecutive requests."""
        if self._last_request is not None:
            gap = self.interval_s - (self._clock() - self._last_request)
            if gap > 0:
                self._sleep(gap)
        self._last_request = self._clock()

    def _backoff(self, failures: int) -> float:
        """Capped exponential backoff with jitter: 30 s, 60 s, 120 s, 240 s, then 300 s, each
        multiplied by a random factor in [0.75, 1]."""
        base = min(BACKOFF_CAP_S, BACKOFF_BASE_S * 2**failures)
        return base * (0.75 + 0.25 * self._jitter())

    # ------------------------------------------------------------------ files

    def _load_saved_pages(self, pages_dir: Path) -> list[dict]:
        """Saved pages 1..n for this date, in order, stopping at the first missing or unreadable one.
        All are dropped when the oldest is older than `resume_max_age_s`."""
        pages: list[dict] = []
        while True:
            n = len(pages) + 1
            path = pages_dir / f"page-{n:04d}.json"
            if not path.exists():
                break
            try:
                record = json.loads(path.read_text())
                if record.get("page") != n or not isinstance(record.get("coins"), list):
                    raise ValueError("unexpected content")
                datetime.fromisoformat(record["fetched_at"])
            except (OSError, ValueError, KeyError, TypeError) as e:
                logger.warning(f"Saved page {path} is unreadable ({e}); fetching again from page {n}")
                break
            pages.append(record)
        if pages:
            age = (self._now() - datetime.fromisoformat(pages[0]["fetched_at"])).total_seconds()
            if age > self.resume_max_age_s:
                logger.warning(
                    f"Saved pages in {pages_dir} are {age / 3600:.1f} h old (limit "
                    f"{self.resume_max_age_s / 3600:g} h); starting again from page 1"
                )
                shutil.rmtree(pages_dir, ignore_errors=True)
                return []
        return pages

    @staticmethod
    def _write_json(path: Path, data: Any) -> None:
        """Write atomically, so an interrupted run never leaves a half-written page."""
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(path.suffix + ".tmp")
        tmp.write_text(json.dumps(data))
        os.replace(tmp, path)

    def _save_raw_data(self, coins: list[dict], date: str) -> Path:
        """Write the combined raw file the builders read: {"metadata": {...}, "coins": [...]}."""
        timestamp = self._now().strftime("%Y%m%d_%H%M%S")
        filepath = self.output_dir / f"coingecko_rankings_{date}_{timestamp}.json"
        m = self.metrics
        data = {
            "metadata": {
                "collection_date": date,
                "collection_timestamp": timestamp,
                "total_coins": len(coins),
                "total_header": m.total_header,
                "api_calls": m.api_calls,
                "rate_limited": m.rate_limited,
                "pages_fetched": m.pages_fetched,
                "pages_resumed": m.pages_resumed,
                "keyed": self.api_key is not None,
                "duration_seconds": m.duration_s,
            },
            "coins": coins,
        }
        self._write_json(filepath, data)
        logger.info(f"Saved raw data: {filepath} ({filepath.stat().st_size / 1024:.1f} KB)")
        return filepath


def _int_header(value: str | None) -> int | None:
    try:
        return int(value) if value is not None else None
    except ValueError:
        return None


# ---------------------------------------------------------------------- CLI


def add_arguments(parser: argparse.ArgumentParser) -> None:
    """Collector flags, shared by this script and src/main.py."""
    parser.add_argument(
        "--date",
        help="collection date YYYY-MM-DD (default: today, UTC); only today or yesterday, since the API has no history",
    )
    parser.add_argument(
        "--keyless",
        action="store_true",
        help=f"allow a local run without {API_KEY_ENV} (slow shared pool; refused under GitHub Actions)",
    )
    parser.add_argument("--output-dir", default="data/raw", help="raw JSON and saved pages (default: data/raw)")
    parser.add_argument(
        "--interval",
        type=float,
        help=f"seconds between requests (default: {KEYED_INTERVAL_S:g} with a key, {KEYLESS_INTERVAL_S:g} without)",
    )
    parser.add_argument(
        "--page-budget-minutes",
        type=float,
        default=PAGE_BUDGET_S / 60,
        help=f"waiting allowed on one page before the run fails (default: {PAGE_BUDGET_S / 60:g})",
    )
    parser.add_argument(
        "--resume-max-age-hours",
        type=float,
        default=RESUME_MAX_AGE_S / 3600,
        help=f"drop saved pages older than this instead of resuming (default: {RESUME_MAX_AGE_S / 3600:g})",
    )


def collector_from_args(args: argparse.Namespace) -> tuple[CoinGeckoCollector, str]:
    """Build the collector and resolve the date from parsed flags."""
    collection_date = resolve_collection_date(args.date, datetime.now(UTC).date())
    collector = CoinGeckoCollector(
        output_dir=args.output_dir,
        allow_keyless=args.keyless,
        interval_s=args.interval,
        page_budget_s=args.page_budget_minutes * 60,
        resume_max_age_s=args.resume_max_age_hours * 3600,
    )
    return collector, collection_date


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Collect all ranked coins from CoinGecko (raw JSON only).")
    add_arguments(parser)
    args = parser.parse_args(argv)
    try:
        collector, collection_date = collector_from_args(args)
        output_file = collector.collect_all_coins(date=collection_date)
    except (CollectionError, ValueError) as e:
        logger.error(f"Collection failed: {e}")
        return 1
    print(f"✅ {collector.metrics.pages_fetched + collector.metrics.pages_resumed} pages → {output_file}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
