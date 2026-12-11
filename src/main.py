#!/usr/bin/env python3
# /// script
# dependencies = [
#   "requests>=2.31.0",
#   "duckdb>=1.5.0",
#   "pyarrow>=15.0.0",
#   "pandas>=2.0.0",
# ]
# ///
"""
Main entry point: daily cryptocurrency rankings collection.

1. Collect every ranked coin from CoinGecko (src/collectors/coingecko_collector.py, ADR-0011)
2. Build and validate the DuckDB database

Parquet export is available on demand via DuckDBBuilder.export_parquet().

Usage:
    uv run src/main.py [--date YYYY-MM-DD] [--keyless] [...]   (see --help)

The daily workflow decides the date once, in UTC, and passes it with --date, so the data, the
database and the release tag carry the same date even when a run crosses midnight.

GitHub Issue: https://github.com/terrylica/crypto-marketcap-rank/issues/5
"""

import argparse
import sys
from datetime import UTC, datetime

from builders.base_builder import BuildError
from builders.build_duckdb import DuckDBBuilder
from collectors.coingecko_collector import CollectionError, add_arguments, collector_from_args


def main(argv: list[str] | None = None) -> int:
    """Collect, build and validate. Returns the process exit code."""
    parser = argparse.ArgumentParser(description="Collect CoinGecko rankings and build the DuckDB database.")
    add_arguments(parser)
    args = parser.parse_args(argv)

    try:
        collector, date = collector_from_args(args)
    except (CollectionError, ValueError) as e:
        print(f"❌ {e}")
        return 1

    print(f"{'=' * 80}")
    print("Crypto Market Cap Rankings - Daily Collection")
    print(f"{'=' * 80}")
    print(f"Date: {date}")
    print(f"Start time: {datetime.now(UTC):%Y-%m-%d %H:%M:%SZ}")
    print(f"{'=' * 80}\n")

    print("STEP 1: Data Collection")
    print("-" * 80)
    try:
        raw_file = collector.collect_all_coins(date=date)
    except CollectionError as e:
        print(f"❌ Collection failed: {e}")
        return 1
    print(f"✅ Collection complete: {raw_file}\n")

    print("\nSTEP 2: Database Building")
    print("-" * 80)
    try:
        builder = DuckDBBuilder()
        duckdb_file = builder.build(raw_file)
        builder.validate(duckdb_file)
    except BuildError as e:
        print(f"❌ DuckDB build failed: {e}")
        return 1
    print(f"✅ DuckDB complete: {duckdb_file}")

    print(f"\n{'=' * 80}")
    print("✅ Pipeline Complete!")
    print(f"{'=' * 80}")
    print(f"Date: {date}")
    print(f"End time: {datetime.now(UTC):%Y-%m-%d %H:%M:%SZ}")
    print("\nOutput files:")
    print(f"  Raw JSON:  {raw_file}")
    print(f"  DuckDB:    {duckdb_file} ({duckdb_file.stat().st_size / (1024 * 1024):.1f} MB)")
    print(f"{'=' * 80}\n")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        print("\n\n⚠️  Pipeline interrupted by user")
        sys.exit(130)
