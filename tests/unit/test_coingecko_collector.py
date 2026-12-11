"""Collector rate-limit, error and resume behaviour (ADR-0011). Offline: the HTTP session, the clock,
sleep and jitter are all fakes, so no test waits or touches the network."""

import json
from datetime import UTC, date, datetime, timedelta

import pytest
import requests
from requests.structures import CaseInsensitiveDict

from collectors import coingecko_collector as cg
from collectors.coingecko_collector import (
    API_KEY_HEADER,
    COINS_PER_PAGE,
    BlockedError,
    CoinGeckoCollector,
    CollectionError,
    MissingApiKeyError,
    RateLimitError,
    parse_retry_after,
    resolve_collection_date,
)

START = datetime(2026, 12, 11, 16, 0, tzinfo=UTC)
DATE = "2026-12-11"


class FakeTime:
    """Monotonic clock and wall clock that only move when the collector sleeps."""

    def __init__(self):
        self.t = 0.0
        self.sleeps: list[float] = []

    def clock(self) -> float:
        return self.t

    def now(self) -> datetime:
        return START + timedelta(seconds=self.t)

    def sleep(self, s: float) -> None:
        self.sleeps.append(s)
        self.t += s


class Resp:
    def __init__(self, status=200, body=None, headers=None, text=None):
        self.status_code = status
        self._body = body
        self.headers = CaseInsensitiveDict(headers or {})
        self.text = text if text is not None else (json.dumps(body) if body is not None else "")

    def json(self):
        return self._body


class FakeSession:
    """Returns scripted responses in order; records each call's time, params and headers."""

    def __init__(self, ft: FakeTime, responses):
        self.ft = ft
        self.responses = list(responses)
        self.calls: list[dict] = []

    def get(self, url, params=None, headers=None, timeout=None):
        self.calls.append({"t": self.ft.t, "page": params["page"], "params": params, "headers": headers})
        r = self.responses.pop(0)
        if isinstance(r, Exception):
            raise r
        return r


def coins(page: int, n: int = COINS_PER_PAGE) -> list[dict]:
    return [{"id": f"coin-{page}-{i}", "market_cap_rank": (page - 1) * COINS_PER_PAGE + i + 1} for i in range(n)]


def ok(page: int, n: int = COINS_PER_PAGE, total: int | None = None) -> Resp:
    return Resp(200, coins(page, n), {"total": str(total)} if total is not None else {})


def make(tmp_path, responses, ft=None, **kw):
    ft = ft or FakeTime()
    session = FakeSession(ft, responses)
    kw.setdefault("api_key", "test-key")
    collector = CoinGeckoCollector(
        output_dir=tmp_path,
        session=session,
        sleep=ft.sleep,
        clock=ft.clock,
        now=ft.now,
        jitter=lambda: 1.0,  # upper end: waits are exactly 30, 60, 120 ... s
        env=kw.pop("env", {}),
        **kw,
    )
    return collector, session, ft


def read_output(path):
    return json.loads(path.read_text())


# ---------------------------------------------------------------- key


def test_missing_key_fails_loudly(tmp_path):
    with pytest.raises(MissingApiKeyError, match="COINGECKO_API_KEY"):
        CoinGeckoCollector(output_dir=tmp_path, env={})


def test_empty_key_from_unset_secret_fails(tmp_path):
    # GitHub Actions passes an unset secret as an empty string
    with pytest.raises(MissingApiKeyError):
        CoinGeckoCollector(output_dir=tmp_path, env={"COINGECKO_API_KEY": "  ", "GITHUB_ACTIONS": "true"})


def test_keyless_flag_refused_in_github_actions(tmp_path):
    with pytest.raises(MissingApiKeyError, match="local runs only"):
        CoinGeckoCollector(output_dir=tmp_path, allow_keyless=True, env={"GITHUB_ACTIONS": "true"})


def test_keyless_local_run_sends_no_key_and_paces_slowly(tmp_path):
    c, s, _ = make(tmp_path, [ok(1, total=300), ok(2, 50)], api_key=None, allow_keyless=True)
    assert c.interval_s == cg.KEYLESS_INTERVAL_S
    c.collect_all_coins(DATE)
    assert all(API_KEY_HEADER not in call["headers"] for call in s.calls)
    assert s.calls[1]["t"] - s.calls[0]["t"] == pytest.approx(cg.KEYLESS_INTERVAL_S)


def test_key_from_env_is_sent_as_header_not_query(tmp_path):
    c, s, _ = make(tmp_path, [ok(1, 10)], api_key=None, env={"COINGECKO_API_KEY": "abc"})
    c.collect_all_coins(DATE)
    call = s.calls[0]
    assert call["headers"][API_KEY_HEADER] == "abc"
    assert not any("key" in k for k in call["params"])


def test_401_fails_at_once(tmp_path):
    c, s, _ = make(tmp_path, [Resp(401, {"status": {"error_code": 10002}})])
    with pytest.raises(CollectionError, match="401"):
        c.collect_all_coins(DATE)
    assert len(s.calls) == 1


# ---------------------------------------------------------------- pacing and page count


def test_pacing_and_total_header_bound(tmp_path):
    # total=500 → exactly 2 full pages; no third request
    c, s, _ = make(tmp_path, [ok(1, total=500), ok(2, total=500)])
    out = c.collect_all_coins(DATE)
    assert [call["page"] for call in s.calls] == [1, 2]
    assert s.calls[1]["t"] - s.calls[0]["t"] == pytest.approx(cg.KEYED_INTERVAL_S)
    data = read_output(out)
    assert data["metadata"]["total_coins"] == 500
    assert data["metadata"]["total_header"] == 500
    assert data["metadata"]["collection_date"] == DATE


def test_partial_page_ends_without_total_header(tmp_path):
    c, s, _ = make(tmp_path, [ok(1), ok(2), ok(3, 7)])
    out = c.collect_all_coins(DATE)
    assert len(s.calls) == 3
    assert read_output(out)["metadata"]["total_coins"] == 2 * COINS_PER_PAGE + 7


def test_duplicates_across_pages_dropped(tmp_path):
    page2 = coins(2, 10) + [coins(1, 1)[0]]  # a coin that moved down across the boundary
    c, _, _ = make(tmp_path, [ok(1), Resp(200, page2)])
    out = c.collect_all_coins(DATE)
    ids = [x["id"] for x in read_output(out)["coins"]]
    assert len(ids) == len(set(ids)) == COINS_PER_PAGE + 10


# ---------------------------------------------------------------- 429


def test_429_honours_retry_after(tmp_path):
    c, s, ft = make(tmp_path, [Resp(429, text="{}", headers={"Retry-After": "45"}), ok(1, 10)])
    c.collect_all_coins(DATE)
    assert s.calls[1]["t"] - s.calls[0]["t"] == pytest.approx(45)  # max(45, backoff 30)
    assert c.metrics.rate_limited == 1


def test_429_retry_after_never_shortens_backoff(tmp_path):
    # Retry-After 5 s is honoured (never earlier), but the backoff floor still applies
    c, s, _ = make(tmp_path, [Resp(429, headers={"Retry-After": "5"}), ok(1, 10)])
    c.collect_all_coins(DATE)
    assert s.calls[1]["t"] - s.calls[0]["t"] == pytest.approx(30)


def test_429_without_retry_after_backs_off_exponentially(tmp_path):
    responses = [Resp(429, text='{"status":{"error_code":429}}')] * 5 + [ok(1, 10)]
    c, s, _ = make(tmp_path, responses)
    c.collect_all_coins(DATE)
    gaps = [b["t"] - a["t"] for a, b in zip(s.calls, s.calls[1:], strict=False)]
    assert gaps == pytest.approx([30, 60, 120, 240, 300])  # capped at 300
    assert min(gaps) > 0  # never an immediate re-request


def test_backoff_jitter_stays_within_bounds(tmp_path):
    c, _, _ = make(tmp_path, [])
    c._jitter = lambda: 0.0  # lower end of the jitter range
    assert c._backoff(0) == pytest.approx(22.5)
    assert c._backoff(10) == pytest.approx(225)


def test_throttled_waits_at_least_two_minutes(tmp_path):
    c, s, _ = make(tmp_path, [Resp(429, text="Throttled"), ok(1, 10)])
    c.collect_all_coins(DATE)
    assert s.calls[1]["t"] - s.calls[0]["t"] == pytest.approx(cg.THROTTLED_MIN_WAIT_S)


def test_persistent_429_fails_within_budget_and_keeps_pages(tmp_path):
    responses = [ok(1, total=1000), ok(2, total=1000)] + [Resp(429, text="Throttled")] * 50
    c, s, ft = make(tmp_path, responses)
    with pytest.raises(RateLimitError, match="Page 3"):
        c.collect_all_coins(DATE)
    assert sum(ft.sleeps) <= cg.PAGE_BUDGET_S + 2 * cg.KEYED_INTERVAL_S
    saved = sorted(p.name for p in (tmp_path / "pages" / DATE).iterdir())
    assert saved == ["page-0001.json", "page-0002.json"]


# ---------------------------------------------------------------- 403, 5xx, network

CDN_403 = '<!DOCTYPE HTML PUBLIC "-//W3C//DTD HTML 4.01 Transitional//EN">\n<TITLE>ERROR</TITLE>'


def test_cdn_403_retried_then_blocked(tmp_path):
    c, s, _ = make(tmp_path, [Resp(403, text=CDN_403)] * 5)
    with pytest.raises(BlockedError, match="403 Forbidden 3 times"):
        c.collect_all_coins(DATE)
    assert len(s.calls) == cg.MAX_FORBIDDEN
    gaps = [b["t"] - a["t"] for a, b in zip(s.calls, s.calls[1:], strict=False)]
    assert all(g >= cg.FORBIDDEN_MIN_WAIT_S for g in gaps)


def test_single_403_recovers(tmp_path):
    c, s, _ = make(tmp_path, [Resp(403, text=CDN_403), ok(1, 10)])
    c.collect_all_coins(DATE)
    assert len(s.calls) == 2


def test_server_error_and_network_error_retried(tmp_path):
    c, s, _ = make(tmp_path, [Resp(502, text="bad gateway"), requests.ConnectionError("reset"), ok(1, 10)])
    c.collect_all_coins(DATE)
    assert len(s.calls) == 3
    assert c.metrics.retries == 2


def test_other_4xx_not_retried(tmp_path):
    c, s, _ = make(tmp_path, [Resp(400, text="bad request")])
    with pytest.raises(CollectionError, match="not retryable"):
        c.collect_all_coins(DATE)
    assert len(s.calls) == 1


# ---------------------------------------------------------------- resume


def test_rerun_resumes_from_first_missing_page(tmp_path):
    ft = FakeTime()
    first, _, _ = make(tmp_path, [ok(1, total=600), ok(2, total=600), Resp(503, text="x")], ft=ft, page_budget_s=10)
    with pytest.raises(CollectionError):
        first.collect_all_coins(DATE)

    second, s, _ = make(tmp_path, [ok(3, 100, total=600)], ft=ft)
    out = second.collect_all_coins(DATE)
    assert [call["page"] for call in s.calls] == [3]
    data = read_output(out)
    assert data["metadata"]["total_coins"] == 600
    assert data["metadata"]["pages_resumed"] == 2
    assert data["metadata"]["pages_fetched"] == 1
    assert data["metadata"]["total_header"] == 600
    assert not (tmp_path / "pages" / DATE).exists()  # removed once the combined file is written


def test_resume_complete_set_makes_no_request(tmp_path):
    pages_dir = tmp_path / "pages" / DATE
    pages_dir.mkdir(parents=True)
    for n, count in ((1, COINS_PER_PAGE), (2, 3)):
        record = {"page": n, "fetched_at": START.isoformat(), "total": None, "coins": coins(n, count)}
        (pages_dir / f"page-{n:04d}.json").write_text(json.dumps(record))
    c, s, _ = make(tmp_path, [])
    out = c.collect_all_coins(DATE)
    assert s.calls == []
    assert read_output(out)["metadata"]["total_coins"] == COINS_PER_PAGE + 3


def test_stale_saved_pages_are_dropped(tmp_path):
    pages_dir = tmp_path / "pages" / DATE
    pages_dir.mkdir(parents=True)
    old = START - timedelta(hours=7)
    record = {"page": 1, "fetched_at": old.isoformat(), "total": 600, "coins": coins(1)}
    (pages_dir / "page-0001.json").write_text(json.dumps(record))
    c, s, _ = make(tmp_path, [ok(1, 10)])
    c.collect_all_coins(DATE)
    assert [call["page"] for call in s.calls] == [1]


def test_unreadable_saved_page_is_fetched_again(tmp_path):
    pages_dir = tmp_path / "pages" / DATE
    pages_dir.mkdir(parents=True)
    good = {"page": 1, "fetched_at": START.isoformat(), "total": None, "coins": coins(1)}
    (pages_dir / "page-0001.json").write_text(json.dumps(good))
    (pages_dir / "page-0002.json").write_text("{truncated")
    c, s, _ = make(tmp_path, [ok(2, 5)])
    c.collect_all_coins(DATE)
    assert [call["page"] for call in s.calls] == [2]


# ---------------------------------------------------------------- helpers


def test_parse_retry_after_forms():
    now = datetime(2026, 12, 11, 16, 0, tzinfo=UTC)
    assert parse_retry_after("32", now) == 32
    assert parse_retry_after("Fri, 11 Dec 2026 16:01:00 GMT", now) == 60
    assert parse_retry_after("Fri, 11 Dec 2026 15:59:00 GMT", now) == 0
    assert parse_retry_after("soon", now) is None
    assert parse_retry_after(None, now) is None


def test_collection_date_cannot_be_backfilled():
    today = date(2026, 12, 11)
    assert resolve_collection_date(None, today) == "2026-12-11"
    assert resolve_collection_date("2026-12-10", today) == "2026-12-10"  # run crossed midnight
    with pytest.raises(ValueError, match="current"):
        resolve_collection_date("2026-12-01", today)
    with pytest.raises(ValueError, match="YYYY-MM-DD"):
        resolve_collection_date("12/11/2026", today)


def test_pipeline_exits_nonzero_without_key(monkeypatch, tmp_path, capsys):
    import main as pipeline

    monkeypatch.delenv("COINGECKO_API_KEY", raising=False)
    assert pipeline.main(["--output-dir", str(tmp_path)]) == 1
    assert "COINGECKO_API_KEY is not set" in capsys.readouterr().out


def test_pipeline_refuses_backfill_date(monkeypatch, tmp_path, capsys):
    import main as pipeline

    monkeypatch.setenv("COINGECKO_API_KEY", "test-key")
    assert pipeline.main(["--date", "2020-01-01", "--output-dir", str(tmp_path)]) == 1
    assert "current" in capsys.readouterr().out
