# Cryptocurrency Market Cap Rankings Database

[![Daily Collection](https://github.com/terrylica/crypto-marketcap-rank/actions/workflows/daily-collection.yml/badge.svg)](https://github.com/terrylica/crypto-marketcap-rank/actions/workflows/daily-collection.yml)

Daily automated collection of comprehensive cryptocurrency market cap rankings for every ranked CoinGecko coin (about 17,000 in December 2026). Distributed as queryable database artifacts via GitHub Releases. Data provided by [CoinGecko](https://www.coingecko.com/en/api).

## Features

- **Complete Coverage**: Every ranked cryptocurrency CoinGecko lists
- **Daily Updates**: Automated collection, scheduled at 6:00 AM UTC (GitHub may start it later)
- **Multiple Formats**: DuckDB (SQL queries), Parquet (ClickHouse/analytics)
- **Schema V2**: PyArrow native types with comprehensive validation
- **Zero Cost**: Operates within free tiers (GitHub Actions + CoinGecko's free Demo plan)
- **Public Dataset**: Research-ready, freely downloadable
- **Production Quality**: Validated, versioned, and continuously monitored

## Quick Start

### Download Latest Data

```bash
# Download latest DuckDB database via GitHub API (always current)
curl -sL https://api.github.com/repos/terrylica/crypto-marketcap-rank/releases/latest \
  | grep -o 'https://.*\.duckdb' | head -1 | xargs wget

# Or download specific date
wget https://github.com/terrylica/crypto-marketcap-rank/releases/download/daily-2025-11-25/crypto_rankings_2025-11-25.duckdb

# Query instantly with DuckDB
duckdb crypto_rankings_*.duckdb
```

### Query Examples

```sql
-- Top 10 cryptocurrencies by market cap
SELECT rank, symbol, name, market_cap, price
FROM rankings
ORDER BY rank
LIMIT 10;

-- Find specific coin
SELECT * FROM rankings WHERE symbol = 'btc';

-- Filter by market cap range
SELECT COUNT(*) as coin_count
FROM rankings
WHERE market_cap BETWEEN 1e9 AND 10e9;
```

### Python Usage

```python
import duckdb

# Connect to database
con = duckdb.connect('crypto_rankings_2025-11-21.duckdb')

# Query to pandas DataFrame
df = con.execute("""
    SELECT rank, symbol, name, market_cap, price
    FROM rankings
    ORDER BY rank
    LIMIT 100
""").df()

print(df)
```

## Available Formats

### DuckDB (Primary Distribution)

- **File**: `crypto_rankings_YYYY-MM-DD.duckdb`
- **Size**: ~150-200 MB compressed
- **Schema**: Native DATE and BIGINT types (Schema V2)
- **Use Case**: Instant SQL queries, data analysis, no setup required
- **Best For**: Researchers, analysts, quick exploration

### Parquet (Analytics & Data Pipelines)

- **Directory**: `crypto_rankings_YYYY-MM-DD.parquet/`
- **Size**: ~50-150 MB compressed
- **Partitioning**: Hive-style `year=YYYY/month=MM/day=DD/`
- **Schema**: PyArrow native types (pa.date32(), pa.int64(), pa.float64())
- **Compression**: zstd level 3
- **Use Case**: ClickHouse import, data pipelines, columnar analytics
- **Best For**: Companies, data engineers, ETL workflows

## Schema

**Schema V2** (November 2025): All formats share the same PyArrow-native schema:

| Column                 | Type    | PyArrow Type   | Description                          |
| ---------------------- | ------- | -------------- | ------------------------------------ |
| `date`                 | DATE    | `pa.date32()`  | Collection date (YYYY-MM-DD)         |
| `rank`                 | BIGINT  | `pa.int64()`   | Market cap rank (1-based)            |
| `coin_id`              | VARCHAR | `pa.string()`  | CoinGecko coin identifier            |
| `symbol`               | VARCHAR | `pa.string()`  | Ticker symbol (lowercase, e.g., btc) |
| `name`                 | VARCHAR | `pa.string()`  | Full coin name                       |
| `market_cap`           | DOUBLE  | `pa.float64()` | Market capitalization (USD)          |
| `price`                | DOUBLE  | `pa.float64()` | Current price (USD)                  |
| `volume_24h`           | DOUBLE  | `pa.float64()` | 24-hour trading volume (USD)         |
| `price_change_24h_pct` | DOUBLE  | `pa.float64()` | 24-hour price change (%)             |

> **Breaking Change (v2.0.0)**: Schema V2 uses native DATE type instead of STRING. Historical data (pre-Nov 2025) uses Schema V1. DuckDB automatically handles type conversion in queries.

## Architecture

```
Collection → Build → Validate → Release
    ↓          ↓         ↓          ↓
  ~70 API   DuckDB     5 rules   Daily
  calls     built      enforced   tags
```

### Technical Stack

- **Collection**: Python + CoinGecko Demo API key (about 70 calls/day; ADR-0011)
- **Databases**: DuckDB, Parquet (PyArrow Schema V2)
- **Validation**: Comprehensive schema validation (5 rules: schema conformance, duplicates, nulls, ranges, values)
- **CI/CD**: GitHub Actions (4 workflows)
- **Distribution**: GitHub Releases (daily tags: `daily-YYYY-MM-DD`)
- **Versioning**: semantic-release (conventional commits)

### GitHub Actions Workflows

| Workflow                 | Trigger           | Purpose                                       |
| ------------------------ | ----------------- | --------------------------------------------- |
| `daily-collection.yml`   | Daily 6:00 AM UTC | Collect data, build databases, create release |
| `release.yml`            | Push to main/beta | Semantic versioning and changelog             |
| `monitor-collection.yml` | After each run, every 6 hours | Records each outcome; Pushover on failure change and recovery (ADR-0010) |
| `test-pushover.yml`      | Manual            | Test notification integration                 |

## API Quota Usage

- **Plan**: CoinGecko Demo (free): 100 calls/min, 10,000 credits/month; only HTTP 200 responses use credits
- **Daily API Calls**: about 70 (⌈`total` header ÷ 250⌉), one every 3 s
- **Monthly Usage**: about 2,100 credits (21% of 10,000)
- **Rate limits**: 429 and 403 responses wait (Retry-After, else capped exponential backoff) and never discard fetched pages; a re-run the same day resumes (ADR-0011)

## Development

### Prerequisites

- Python 3.12+
- Node.js >=22.14.0 (for semantic-release)
- [uv](https://docs.astral.sh/uv/) (package manager)

### Setup

```bash
# Clone repository
git clone https://github.com/terrylica/crypto-marketcap-rank.git
cd crypto-marketcap-rank

# Install dependencies
uv sync --extra dev

# Local quality gate (format, lint, unit and integration tests; offline)
moon run cmr:check

# Run collection locally: needs a CoinGecko Demo key in COINGECKO_API_KEY
COINGECKO_API_KEY=... uv run src/main.py

# Without a key (slow shared keyless pool; refused under GitHub Actions)
uv run src/main.py --keyless
```

### Project Structure

```
crypto-marketcap-rank/
├── .github/workflows/      # CI/CD automation
│   ├── daily-collection.yml  # Daily data collection + release
│   └── monitor-collection.yml # Records and failure pages (ADR-0010)
├── src/                    # Production code
│   ├── collectors/         # CoinGecko API collector
│   ├── builders/           # Database builders (DuckDB/Parquet)
│   ├── schemas/            # PyArrow Schema V2 definition
│   ├── validators/         # Comprehensive validation layer
│   └── main.py             # Entry point
├── tests/                  # Unit tests
├── docs/                   # Architecture decisions & plans
├── data/                   # Data storage (gitignored)
│   ├── raw/               # Raw JSON from API (raw/pages/<date>/: saved pages for resume)
│   └── processed/         # Built databases
└── logs/                   # Execution logs
```

## Releases

### Daily Releases

- **Tag Pattern**: `daily-YYYY-MM-DD` (perpetual storage)
- **Latest Tag**: Points to most recent release (`make_latest: true`)
- **Updated**: Daily at 6:00 AM UTC
- **Contents**: DuckDB for each collection date (Parquet: export it with DuckDB, below)
- **Retention**: Perpetual (all daily releases kept indefinitely)

### Example

```bash
# Download specific date
wget https://github.com/terrylica/crypto-marketcap-rank/releases/download/daily-2025-11-25/crypto_rankings_2025-11-25.duckdb

# Download latest via GitHub API (recommended - always current)
curl -sL https://api.github.com/repos/terrylica/crypto-marketcap-rank/releases/latest \
  | grep -o 'https://.*\.duckdb' | head -1 | xargs wget
```

## Quality Assurance

### Automated Validation

- ✅ Row count verification
- ✅ Rank sequence validation (1 to N, no gaps)
- ✅ Duplicate detection (date, rank pairs)
- ✅ NULL check on required fields
- ✅ Schema compliance
- ✅ Anomaly detection (>1000% daily changes)

### SLO Targets

- **Availability**: >95% daily collection success rate
- **Correctness**: Zero data quality issues
- **Observability**: All failures logged, notifications on errors
- **Maintainability**: Documentation updated with each release

## Use Cases

### Research & Analysis

```sql
-- Historical trend analysis
SELECT date, AVG(market_cap) as avg_market_cap
FROM rankings
WHERE rank <= 100
GROUP BY date
ORDER BY date;
```

### ClickHouse Import

```sql
-- Create table
CREATE TABLE crypto_rankings (
    date Date,
    rank UInt32,
    coin_id String,
    symbol String,
    name String,
    market_cap Float64,
    price Float64,
    volume_24h Float64,
    price_change_24h_pct Float64
) ENGINE = MergeTree()
ORDER BY (date, rank);

-- Import Parquet
INSERT INTO crypto_rankings
SELECT * FROM file('crypto_rankings_2025-11-21.parquet/**/*.parquet', Parquet);
```

### Data Science (Python)

```python
import pandas as pd
import duckdb

# Load data
con = duckdb.connect('crypto_rankings_2025-11-21.duckdb')
df = con.execute("SELECT * FROM rankings").df()

# Analyze
top_100 = df[df['rank'] <= 100]
print(f"Top 100 total market cap: ${top_100['market_cap'].sum():,.0f}")
```

## Contributing

Contributions welcome! Please:

1. Follow [conventional commits](https://www.conventionalcommits.org/)
2. Run `uv run pytest` before submitting PR
3. Update documentation for new features
4. Ensure CI passes

## License

MIT License - see LICENSE file for details.

## Acknowledgments

- Data provided by [CoinGecko](https://www.coingecko.com/en/api) (free Demo plan). CoinGecko's API terms restrict redistribution; see [ADR-0011](/docs/architecture/decisions/0011-coingecko-demo-key-and-hardened-collector.md)
- Inspired by [hikeratlas/qrank](https://github.com/hikeratlas/qrank)
- Built with: DuckDB, PyArrow, GitHub Actions

## Architecture Decisions

See [Architecture Decisions](/docs/architecture/decisions/) for detailed ADRs:

- [ADR-0001: Hybrid Free Data Acquisition Strategy](/docs/architecture/decisions/0001-hybrid-free-data-acquisition.md)
- [ADR-0002: CI/CD Daily Rankings Database](/docs/architecture/decisions/0002-cicd-daily-rankings-database.md)
- [ADR-0003: Schema V2 Migration - PyArrow Native Types](/docs/architecture/decisions/0003-schema-v2-migration.md)
- [ADR-0008: Repository Housekeeping and Standards Compliance](/docs/architecture/decisions/0008-repository-housekeeping.md)
- [ADR-0009: Documentation Rectification](/docs/architecture/decisions/0009-documentation-rectification.md)
- [ADR-0010: Records for Success, Pushover for Failures and Recoveries](/docs/architecture/decisions/0010-records-for-success-pushover-for-failures.md)
- [ADR-0011: CoinGecko Demo Key, Hardened Collector, Recorded Data-Licence Risk](/docs/architecture/decisions/0011-coingecko-demo-key-and-hardened-collector.md)

## Support

- **Issues**: [GitHub Issues](https://github.com/terrylica/crypto-marketcap-rank/issues)
- **Discussions**: [GitHub Discussions](https://github.com/terrylica/crypto-marketcap-rank/discussions)
- **API Docs**: [CoinGecko API](https://docs.coingecko.com/reference/coins-markets)

---

**Status**: ✅ Production-ready (Daily automated collections active)
