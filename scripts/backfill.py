"""Populate the parquet cache through the normal history service.

    python -m scripts.backfill AAPL MSFT --tf 1d --years 5

Intraday runs are meant to be repeated (e.g. hourly via cron): free sources keep
only a few weeks of intraday bars, so the local cache is what accumulates.
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import sys
from datetime import timedelta

from app.config import get_settings
from app.main import build_runtime, configure_logging
from app.models import Timeframe, utc_now, validate_symbol
from app.providers.base import AllProvidersFailed


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Backfill the local parquet candle cache."
    )
    parser.add_argument("symbols", nargs="+", help="Tickers, e.g. AAPL MSFT BRK.B")
    parser.add_argument(
        "--tf",
        default=Timeframe.D1.value,
        choices=[tf.value for tf in Timeframe],
        help="Timeframe (default: 1d)",
    )
    parser.add_argument(
        "--years",
        type=float,
        default=5.0,
        help="How far back to request, in years (default: 5)",
    )
    return parser.parse_args(argv)


async def backfill(symbols: list[str], timeframe: Timeframe, years: float) -> int:
    runtime = build_runtime(get_settings())
    end = utc_now()
    start = end - timedelta(days=round(years * 365.25))

    print(
        f"backfill tf={timeframe.value} window={start.isoformat()}..{end.isoformat()} "
        f"data_dir={runtime.settings.data_dir}"
    )

    exit_code = 0
    total_added = 0
    try:
        for raw_symbol in symbols:
            try:
                symbol = validate_symbol(raw_symbol)
            except ValueError as exc:
                print(f"{raw_symbol}: SKIPPED ({exc})")
                exit_code = 1
                continue

            before = runtime.history.rows_cached(symbol, timeframe)
            try:
                result = await runtime.history.get_history(
                    symbol=symbol,
                    timeframe=timeframe,
                    start=start,
                    end=end,
                    adjusted=False,  # storage is always raw
                )
            except AllProvidersFailed as exc:
                print(f"{symbol}: FAILED ({exc})")
                exit_code = 1
                continue

            after = runtime.history.rows_cached(symbol, timeframe)
            added = after - before
            total_added += max(0, added)
            providers = ",".join(result.providers) or "cache"
            print(
                f"{symbol}: +{added} rows (cache={after}, returned={len(result.candles)}, "
                f"providers={providers}, stale={result.stale})"
            )
    finally:
        await runtime.aclose()

    print(f"done: +{total_added} rows across {len(symbols)} symbol(s)")
    return exit_code


def main(argv: list[str] | None = None) -> int:
    configure_logging(logging.INFO)
    args = _parse_args(argv)
    timeframe = Timeframe(args.tf)
    if args.years <= 0:
        print("error: --years must be positive", file=sys.stderr)
        return 2
    return asyncio.run(backfill(args.symbols, timeframe, args.years))


if __name__ == "__main__":
    raise SystemExit(main())
