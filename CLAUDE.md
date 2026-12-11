# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Project Overview

**Goal:** Daily automated collection of comprehensive cryptocurrency market cap rankings for every ranked CoinGecko coin (about 17,000 in December 2026).

**Current Status:** Production-ready system with daily GitHub Actions automation.

**Distribution:** DuckDB databases via GitHub Releases (daily tags); Parquet on demand via `DuckDBBuilder.export_parquet()`.

## Architecture

```
Collection → Build → Validate → Release
    ↓          ↓         ↓          ↓
  ~70 API   DuckDB     5 rules   Daily
  calls     built      enforced   tags
```

### Technical Stack

- **Collection**: Python + CoinGecko Demo API key (about 70 calls/day; ADR-0011)
- **Databases**: DuckDB (Parquet export on demand)
- **Schema**: PyArrow Schema V2 (native DATE and BIGINT types)
- **Validation**: Comprehensive validation layer (5 rules)
- **CI/CD**: GitHub Actions (daily cron + manual trigger)
- **Distribution**: GitHub Releases (daily tags: `daily-YYYY-MM-DD`)
- **Versioning**: semantic-release (conventional commits)

## Repository Structure

```
crypto-marketcap-rank/
├── .github/workflows/      # CI/CD automation
│   ├── daily-collection.yml  # Daily data collection + release
│   └── monitor-collection.yml # Records and failure pages (ADR-0010)
├── src/                    # Production code
│   ├── collectors/         # CoinGecko API collector
│   ├── builders/           # DuckDB builder (Parquet export)
│   ├── schemas/            # PyArrow Schema V2 definition
│   ├── validators/         # Comprehensive validation layer
│   └── main.py             # Entry point
├── tests/                  # Unit tests
├── docs/                   # Architecture decisions & plans
├── data/                   # Data storage (gitignored)
│   ├── raw/               # Raw JSON from API (raw/pages/<date>/: saved pages for resume)
│   └── processed/         # Built databases
├── logs/                   # Execution logs
└── research/              # Historical research (archived)
```

## Schema V2

All formats share the same PyArrow-native schema (single source of truth):

| Column                 | Type    | PyArrow Type   | Description                  |
| ---------------------- | ------- | -------------- | ---------------------------- |
| `date`                 | DATE    | `pa.date32()`  | Collection date (YYYY-MM-DD) |
| `rank`                 | BIGINT  | `pa.int64()`   | Market cap rank (1-based)    |
| `coin_id`              | VARCHAR | `pa.string()`  | CoinGecko coin identifier    |
| `symbol`               | VARCHAR | `pa.string()`  | Ticker symbol (lowercase)    |
| `name`                 | VARCHAR | `pa.string()`  | Full coin name               |
| `market_cap`           | DOUBLE  | `pa.float64()` | Market capitalization (USD)  |
| `price`                | DOUBLE  | `pa.float64()` | Current price (USD)          |
| `volume_24h`           | DOUBLE  | `pa.float64()` | 24-hour trading volume (USD) |
| `price_change_24h_pct` | DOUBLE  | `pa.float64()` | 24-hour price change (%)     |

**Source of Truth:** `/Users/terryli/eon/crypto-marketcap-rank/src/schemas/crypto_rankings_schema.py`

**Breaking Change (v2.0.0):** Schema V2 uses native DATE type instead of STRING.

## Python Execution Standard

**CRITICAL:** All Python scripts use PEP 723 inline dependencies. Execute with:

```bash
uv run scriptname.py
```

**Never use:** `pip install`, `python scriptname.py`, `conda`, `poetry`, or `setuptools`.

### Dependency Declaration Pattern

All scripts include PEP 723 metadata at the top:

```python
#!/usr/bin/env python3
# /// script
# dependencies = [
#   "requests>=2.31.0",
#   "pyarrow>=15.0.0",
# ]
# ///
```

## Common Development Tasks

### Run Full Collection Pipeline

```bash
# Run from repository root; the key's source of truth is the self-custody vault (ADR-0011)
vault run coingecko -- uv run src/main.py

# Without a key (slow shared keyless pool, local only; refused under GitHub Actions)
uv run src/main.py --keyless

# Every tunable is a flag: --date, --keyless, --output-dir, --interval, --page-budget-minutes, --resume-max-age-hours
uv run src/main.py --help
```

This executes:

1. CoinGecko API collection (about 70 pages of 250, count from the API's `total` header)
2. DuckDB database build
3. Comprehensive validation (5 rules)

### Run Individual Components

```bash
# Collector only (saves raw JSON; same flags as src/main.py)
uv run src/collectors/coingecko_collector.py

# Build DuckDB from raw JSON
uv run src/builders/build_duckdb.py data/raw/coingecko_rankings_2025-11-24.json
```

### Run Tests

The local quality gate is moon (`moon.yml`, project `cmr`); proto pins uv (`.prototools`) and `.python-version` pins Python 3.13.

```bash
# Local gate: ruff format check + ruff lint + unit + integration tests (offline; network is mocked)
moon run cmr:check

# Rewrite formatting (not part of the gate)
moon run cmr:fmt

# Run all tests
uv run pytest tests/ -v

# Run specific test file
uv run pytest tests/unit/test_coingecko_collector.py -v
```

## Data Flow

### Collection Phase

**CoinGecko API:**

- Endpoint: `/coins/markets`, Demo key sent as the `x-cg-demo-api-key` header (ADR-0011)
- Pagination: 250 coins per page (API hard limit); page count = ⌈`total` header ÷ 250⌉ (about 70)
- Pacing: one request every 3 s with the key (20/min of the Demo plan's 100/min), 20 s keyless
- Errors: 429 and `Throttled`, 403, 5xx and network errors wait (Retry-After when sent, else 30 s doubling to a 300 s cap, with jitter; never an immediate retry) within a 20-minute budget per page; 401 and other 4xx fail at once; a third 403 on a page fails as a block
- Resume: each page is saved to `data/raw/pages/<date>/` as it arrives; a re-run for the same date resumes from the first missing page (pages older than 6 h are dropped), and the pages are removed once the combined file is written
- Output: `data/raw/coingecko_rankings_YYYY-MM-DD_<timestamp>.json`

### Build Phase

**DuckDB Builder:**

- Input: Raw JSON from collector
- Transformation: PyArrow Table with Schema V2
- Output: `data/processed/crypto_rankings_YYYY-MM-DD.duckdb`
- Size: ~150-200 MB compressed
- Features: Indexed (date, rank, coin_id), zero-copy Arrow integration

**Parquet export** (on demand, not built by the pipeline): `DuckDBBuilder.export_parquet()`

### Validation Phase

Comprehensive validation enforces 5 rules:

1. **Schema Conformance**: Exact PyArrow Schema V2 match
2. **Duplicate Detection**: No duplicate (date, rank) pairs
3. **NULL Checks**: Required fields (date, rank, coin_id) non-null
4. **Range Validation**: Ranks sequential (1 to N, no gaps)
5. **Value Constraints**: market_cap, price, volume_24h ≥ 0

## API Quota Usage

- **Plan**: CoinGecko Demo (free): 100 calls/min, 10,000 credits/month; only HTTP 200 responses use credits
- **Daily API Calls**: about 70 (⌈`total` ÷ 250⌉)
- **Monthly Usage**: about 2,100 credits (21% of 10,000)
- **Key**: repository secret `COINGECKO_API_KEY`, a copy of the self-custody vault entry (scope `coingecko`, path `demo_api_key`); the collector fails when it is missing (ADR-0011)

## CI/CD Automation

### Daily Collection Workflow

**File:** `.github/workflows/daily-collection.yml`

**Schedule:** Daily at 6:00 AM UTC (cron: `0 6 * * *`)

**Steps:**

1. Decide the collection date once, in UTC; the collector and the release both use it (ADR-0011)
2. Restore pages saved by a failed attempt the same day (`actions/cache`)
3. Run collection pipeline (`uv run src/main.py --date <date>`), including the 5-rule validation
4. On failure or cancellation, save the fetched pages for a re-run
5. Create GitHub Release (tag: `daily-<date>`) with the DuckDB file

**Manual Trigger:** `workflow_dispatch`, no inputs (the API has no history, so there is no backfill)

**Note:** NO testing or linting in GitHub Actions per workspace policy (local-first development); the gate is `moon run cmr:check`

## Release Strategy

### Daily Releases

- **Tag Pattern**: `daily-YYYY-MM-DD` (perpetual storage)
- **Latest Tag**: Points to most recent release (`make_latest: true`)
- **Contents**: DuckDB for each collection date
- **Retention**: Perpetual (all daily releases kept indefinitely)

### Semantic Versioning

- **Tool**: semantic-release (conventional commits)
- **Major version bumps**: Breaking schema changes (e.g., v2.0.0 for Schema V2)
- **Minor version bumps**: New features
- **Patch version bumps**: Bug fixes

## Critical Implementation Notes

### Schema V2 Migration (Completed)

**Commit:** `a5597cd` (Nov 2025)

**Changes:**

- `date`: STRING → pa.date32() (native DATE type)
- `rank`: pa.int32() → pa.int64() (BIGINT)
- DuckDB zero-copy Arrow integration
- Removed CSV format (deprecated)

**Migration Plan:** `docs/development/plan/0003-schema-v2-migration/plan.md`

### Resume Capability

The collector saves each page to `data/raw/pages/<date>/` as it arrives (ADR-0011). A failure keeps them; the next run for the same date, local or a workflow re-run (through `actions/cache`), resumes from the first missing page. Pages older than 6 h (`--resume-max-age-hours`) are dropped so one snapshot does not span too long.

### Data Licence (recorded risk)

CoinGecko's API terms bar redistributing its data, on every plan below Enterprise. The owner chose to keep publishing the daily releases and recorded the risk in ADR-0011.

### Data Validation Rules

Before accepting any data:

- ✅ Row count verification
- ✅ Rank validation (no duplicates, all >= 1, max reasonable)
- ✅ Duplicate detection (date, coin_id pairs)
- ✅ NULL check on required fields
- ✅ Schema compliance (exact PyArrow match)

> **Note**: CoinGecko API naturally has rank gaps when coins lack market cap data. Gaps are allowed; duplicate ranks are not.

## Project Evolution

### Research Phase (Archived)

The `research/` directory contains historical API investigations:

- CoinPaprika, CoinGecko, CoinCap, Messari, CryptoCompare tests
- Historical market cap data exploration
- Kaggle dataset analysis

**Note:** This research informed the current production implementation but is no longer actively used.

### Production Phase (Current)

**Pivot:** From historical data collection → daily automated rankings

**Key Decision:** Focus on CoinGecko API for current market cap rankings instead of 15-year historical data.

**Rationale:**

- CoinGecko provides comprehensive coverage (about 17,000 ranked coins in December 2026)
- The free Demo plan supports daily automation (about 70 API calls/day)
- Real-time market cap data (not estimated)
- Established reliability and data quality

## Troubleshooting

### Collection Failures

**Symptom:** `COINGECKO_API_KEY is not set`

**Solution:** Set the repository secret from the vault (ADR-0011). Locally: `vault run coingecko -- uv run src/main.py`, or `--keyless` for a slow test run

**Symptom:** API rate limiting (429, `Throttled`) or 403

**Solution:** The collector waits (Retry-After, else capped exponential backoff) within a 20-minute budget per page, then fails and keeps its pages; re-run the workflow the same day to resume. A third 403 on one page means an IP or key block

### Validation Failures

**Symptom:** Schema mismatch errors

**Solution:** Check `CRYPTO_RANKINGS_SCHEMA_V2` definition matches actual data

### Build Failures

**Symptom:** Type conversion errors

**Solution:** Verify raw JSON contains expected field types

## Documentation

### Architecture Decisions

See `docs/architecture/decisions/` for detailed ADRs:

- ADR-0002: CI/CD Daily Rankings Database
- ADR-0010: Records for success, Pushover for failures
- ADR-0011: CoinGecko Demo key, hardened collector, recorded data-licence risk
- ADR-0007: GitHub Actions Prohibition of Testing and Linting

### Development Plans

See `docs/development/plan/` for implementation plans:

- 0003-schema-v2-migration: Schema V2 migration plan (completed)

## Support

- **Issues**: [GitHub Issues](https://github.com/terrylica/crypto-marketcap-rank/issues)
- **Discussions**: [GitHub Discussions](https://github.com/terrylica/crypto-marketcap-rank/discussions)
- **API Docs**: [CoinGecko API](https://docs.coingecko.com/reference/coins-markets)

---

**Status**: ✅ Production-ready (Daily automated collections active)
