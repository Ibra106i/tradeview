"""Screener, symbol data and technical-rating tools."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any, Iterable

from app.mcp.derive import (
    SCREENER_COLUMNS,
    aggregate_candles,
    filter_rows,
    screener_columns,
    sort_rows,
    technicals_rating,
    uses_quote_fields,
)
from app.mcp.format import DATA_NOTICE, delayed_notice, header, markdown_table, sanitize_text
from app.mcp.registry import ToolRegistry
from app.mcp.schemas import Outcome, ToolFailure
from app.mcp.symbols import market_code, tv_symbol

_MAX_BATCH = 50
_MAX_SYMBOLSET = 300


def _chunks(values: list[str], size: int = 100) -> Iterable[list[str]]:
    for index in range(0, len(values), size):
        yield values[index : index + size]


def _pick(row: dict[str, Any], columns: list[str] | None) -> dict[str, Any]:
    if not columns:
        return row
    wanted = [str(column).strip() for column in columns if str(column).strip()]
    return {key: row.get(key) for key in wanted}


def _directory_rows(ctx, market: str | None) -> list[dict[str, Any]]:
    code = market_code(market, market.strip().upper() if market else None)
    markets = [code] if code else ["US", "DE", "L", "HK", "KA", "TW"]
    rows: list[dict[str, Any]] = []
    for item in markets:
        info = ctx.directory.market(item) if ctx.directory is not None else None
        if info is None:
            continue
        for row in info.rows:
            rows.append(_row_dict(row))
    return rows


def _row_dict(row) -> dict[str, Any]:
    return {
        "symbol": row.symbol,
        "name": row.name,
        "type": row.type,
        "exchange": row.exchange,
        "market": row.market,
        "sector": row.sector,
        "industry": row.industry,
        "category": row.category,
        "market_cap": row.market_cap,
        "currency": row.currency,
    }


async def run_screener(
    market: str | None = None,
    filters: Any = None,
    sort_by: str | None = None,
    sort_order: str = "desc",
    limit: int = 50,
    columns: list[str] | None = None,
    symbol_types: list[str] | None = None,
    filter_preset: str | None = None,
    symbolset: list[str] | None = None,
) -> Outcome:
    """Filter and sort the symbol directory; quote fields need an explicit symbolset."""
    ctx = REGISTRY.context
    if market is not None:
        code = market_code(market)
        if code is None:
            raise ToolFailure(
                "invalid_argument",
                f"unknown market {market!r}",
                hint="Use america, uk, germany, hk, pakistan, taiwan, or US/DE/L/HK/KA/TW.",
            )

    if symbolset:
        symbols = [str(item).strip().upper() for item in symbolset if str(item).strip()]
        if len(symbols) > _MAX_SYMBOLSET:
            raise ToolFailure("invalid_argument", f"symbolset is capped at {_MAX_SYMBOLSET} symbols")
        rows = []
        for symbol in symbols:
            static = ctx.directory.get(symbol)
            rows.append(
                _row_dict(static)
                if static is not None
                else {
                    "symbol": symbol,
                    "name": symbol,
                    "type": "stock",
                    "exchange": None,
                    "market": None,
                    "sector": None,
                    "industry": None,
                    "category": None,
                    "market_cap": None,
                    "currency": None,
                }
            )
        hint = None
    else:
        rows = _directory_rows(ctx, market)
        hint = None

    if symbol_types:
        wanted = {str(item).strip().lower() for item in symbol_types}
        rows = [row for row in rows if str(row.get("type") or "").lower() in wanted]

    preset = (filter_preset or "").strip().lower()
    if preset:
        if preset == "large_cap":
            rows = [row for row in rows if (row.get("market_cap") or 0) >= 10_000_000_000]
        elif preset == "mega_cap":
            rows = [row for row in rows if (row.get("market_cap") or 0) >= 200_000_000_000]
        elif preset in ("top_gainers", "top_losers", "most_active") and not symbolset:
            hint = (
                f"filter_preset {filter_preset!r} needs a symbolset; directory fields can "
                "filter the full market."
            )
            rows = []
        elif preset not in ("top_gainers", "top_losers", "most_active"):
            hint = f"unknown filter_preset {filter_preset!r}; ignored"

    quotes: dict[str, dict[str, Any]] = {}
    if uses_quote_fields(filters, sort_by):
        if not symbolset:
            hint = (
                "price and volume filters need a symbolset; directory fields filter the "
                "full market."
            )
            rows = []
        else:
            symbols = [row["symbol"] for row in rows]
            for chunk in _chunks(symbols):
                chunk_quotes, _errors = await ctx.quotes(chunk)
                quotes.update(chunk_quotes)

    if symbolset and quotes:
        # Quote fields are columns in their own right, not just filter inputs.
        for row in rows:
            quote = quotes.get(str(row["symbol"]).upper())
            if quote is None:
                continue
            row.update(
                {
                    "close": quote.get("price"),
                    "change": quote.get("change_percent"),
                    "change_abs": quote.get("change"),
                    "volume": quote.get("volume"),
                }
            )

    rows = filter_rows(rows, filters, quotes)
    rows = sort_rows(rows, sort_by, sort_order, quotes)

    applied_limit = max(1, min(int(limit or 50), 500))
    total = len(rows)
    page = rows[:applied_limit]
    if symbolset:
        # Keep the directory symbol canonical but include TV-format symbols too.
        for row in page:
            row["tv_symbol"] = tv_symbol(
                row["symbol"], exchange=row.get("exchange"), directory=ctx.directory
            )
    page = [_pick(row, columns) for row in page]

    requested_columns = columns or []
    structured = {
        "market": market,
        "count": len(page),
        "total": total,
        "truncated": total > len(page),
        "limit": applied_limit,
        "rows": page,
        "columns": requested_columns or [row["field"] for row in SCREENER_COLUMNS],
        "hint": hint,
        "delayed": True,
        "data_notice": DATA_NOTICE,
    }

    lines = [header("Screener", f"{total:,} matching listing(s); showing {len(page)}")]
    if hint:
        lines.append(f"\n> {hint}")
    if page:
        keys = requested_columns or [
            key for key in ("symbol", "name", "type", "exchange", "market", "market_cap", "currency")
            if key in page[0]
        ]
        lines.append("")
        lines.append(markdown_table(keys, [[row.get(key) for key in keys] for row in page], max_rows=40))
    elif not hint:
        lines.append("\nNo listings matched those filters.")
    lines.append("\n_Directory fields are static; quote fields are delayed free data._")
    return Outcome(structured, "\n".join(lines))


async def get_screener_columns(
    market: str | None = None,
    group: str | None = None,
    search: str | None = None,
) -> Outcome:
    """List the fields ``run_screener`` accepts, with their types and groups."""
    rows = screener_columns(market, group, search)
    structured = {"market": market, "count": len(rows), "columns": rows}
    lines = [header("Screener columns", f"{len(rows)} field(s)")]
    if rows:
        lines.append(
            markdown_table(
                ["field", "title", "group", "type"],
                [(row["field"], row["title"], row["group"], row["type"]) for row in rows],
            )
        )
    else:
        lines.append("\nNo columns matched that group/search.")
    return Outcome(structured, "\n".join(lines))


def _symbol_row(
    ctx,
    resolved,
    info: dict[str, Any],
    quote: dict[str, Any] | None,
    columns: list[str] | None,
) -> dict[str, Any]:
    row = {
        "symbol": resolved.symbol,
        "tv_symbol": tv_symbol(resolved.symbol, exchange=info.get("exchange"), directory=ctx.directory),
        "ticker": resolved.symbol,
        "description": sanitize_text(info.get("name") or resolved.name or resolved.symbol, 160),
        "type": info.get("type") or resolved.type,
        "exchange": info.get("exchange") or resolved.exchange,
        "market": info.get("market") or resolved.market,
        "sector": info.get("sector"),
        "industry": info.get("industry"),
        "category": info.get("category"),
        "market_cap": info.get("market_cap"),
        "currency": info.get("currency") or (quote or {}).get("currency") or resolved.currency,
        "close": (quote or {}).get("price"),
        "change": (quote or {}).get("change_percent"),
        "change_abs": (quote or {}).get("change"),
        "volume": (quote or {}).get("volume"),
        "quote_available": quote is not None,
        "stale": (quote or {}).get("stale"),
    }
    row.update(resolved.fields())
    return _pick(row, columns)


async def get_symbol_data(symbol: str, columns: list[str] | None = None) -> Outcome:
    """Profile plus delayed quote for one symbol, with optional column selection."""
    ctx = REGISTRY.context
    resolved = ctx.resolve(symbol)
    info = await ctx.client.get(f"/symbols/{resolved.symbol}")
    quote = None
    quote_error = None
    try:
        quote = await ctx.quote(resolved.symbol)
    except Exception as exc:  # noqa: BLE001 - profile is still useful without a quote
        code = getattr(exc, "code", None)
        quote_error = f"{code}: {exc}" if code else str(exc)
    row = _symbol_row(ctx, resolved, info, quote, columns)
    structured = {
        **row,
        "delayed": True,
        "as_of": (quote or {}).get("ts"),
        "quote_error": quote_error,
        "data_notice": DATA_NOTICE,
    }
    lines = [header(sanitize_text(row.get("description") or resolved.symbol), row.get("tv_symbol"))]
    lines.append(markdown_table(["field", "value"], list(row.items()), max_rows=40))
    if quote_error:
        lines.append(f"\n_Quote unavailable: {sanitize_text(quote_error, 200)}_")
    else:
        lines.append(f"\n_{delayed_notice()}_")
    return Outcome(structured, "\n".join(lines))


async def get_symbol_data_batch(
    symbols: list[str], columns: list[str] | None = None
) -> Outcome:
    """Profile and delayed quote for up to 50 symbols in one call."""
    ctx = REGISTRY.context
    cleaned = [str(item).strip() for item in (symbols or []) if str(item).strip()]
    if not cleaned:
        raise ToolFailure("invalid_argument", "symbols must contain at least one ticker")
    if len(cleaned) > _MAX_BATCH:
        raise ToolFailure("invalid_argument", f"at most {_MAX_BATCH} symbols per batch")

    resolved_rows = []
    for value in cleaned:
        try:
            resolved_rows.append(ctx.resolve(value))
        except Exception:  # noqa: BLE001 - report the failed row, do not drop the batch
            resolved_rows.append(None)

    canonical = [row.symbol for row in resolved_rows if row is not None]
    quotes: dict[str, dict[str, Any]] = {}
    for chunk in _chunks(canonical):
        chunk_quotes, _errors = await ctx.quotes(chunk)
        quotes.update(chunk_quotes)

    rows: list[dict[str, Any]] = []
    for value, resolved in zip(cleaned, resolved_rows):
        if resolved is None:
            rows.append({"symbol": value, "error": "symbol_not_found"})
            continue
        static = ctx.directory.get(resolved.symbol)
        info = _row_dict(static) if static is not None else {
            "name": resolved.name or resolved.symbol,
            "type": resolved.type,
            "exchange": resolved.exchange,
            "market": resolved.market,
            "currency": resolved.currency,
        }
        rows.append(_symbol_row(ctx, resolved, info, quotes.get(resolved.symbol), columns))

    structured = {
        "count": len(rows),
        "rows": rows,
        "delayed": True,
        "data_notice": DATA_NOTICE,
    }
    keys = columns or ["symbol", "tv_symbol", "description", "close", "change", "currency"]
    lines = [header("Symbol data", f"{len(rows)} symbol(s) · delayed free data")]
    lines.append(
        markdown_table(
            [key for key in keys if any(key in row for row in rows)],
            [[row.get(key) for key in keys] for row in rows],
            max_rows=50,
        )
    )
    return Outcome(structured, "\n".join(lines))


async def get_technicals_rating(symbol: str, interval: str = "1D") -> Outcome:
    """Local technical rating (documented subset, not TradingView's proprietary value)."""
    ctx = REGISTRY.context
    resolved = ctx.resolve(symbol)
    interval_key = str(interval or "1D").lower()
    # TradingView accepts 4h/1W/1M here. Aggregate them from the base series the
    # same way ``get_ohlcv`` does, with enough history for the 200-period averages.
    tf, aggregation, lookback_days = {
        "1m": ("1m", None, 7),
        "5m": ("5m", None, 60),
        "15m": ("15m", None, 60),
        "30m": ("30m", None, 60),
        "1h": ("1h", None, 90),
        "4h": ("1h", "4h", 180),
        "1d": ("1d", None, 420),
        "1w": ("1d", "1W", 2_000),
        "m": ("1d", "M", 8_000),
        "1mo": ("1d", "M", 8_000),
        "month": ("1d", "M", 8_000),
    }.get(interval_key, (None, None, 0))
    if tf is None:
        raise ToolFailure(
            "invalid_argument",
            f"unknown interval {interval!r}",
            hint="Use one of 1m, 5m, 15m, 30m, 1h, 4h, 1D, 1W, M.",
        )
    end = datetime.now(timezone.utc)
    start = end - timedelta(days=lookback_days)
    payload = await ctx.client.get(
        "/history",
        symbol=resolved.symbol,
        tf=tf,
        start=start.isoformat(),
        end=end.isoformat(),
        adjusted="true",
    )
    candles = payload.get("candles") or []
    if aggregation:
        candles = aggregate_candles(candles, aggregation)
    if not candles:
        raise ToolFailure(
            "no_data",
            f"no candles available for {resolved.symbol}",
            hint="Check the symbol and that the terminal is running with a working provider.",
        )
    rating = technicals_rating(candles)
    structured = {
        **resolved.fields(),
        "tv_symbol": tv_symbol(resolved.symbol, exchange=resolved.exchange, directory=ctx.directory),
        "interval": interval,
        "rating": rating,
        "delayed": True,
        "as_of": payload.get("end"),
        "data_notice": DATA_NOTICE,
    }
    coverage = rating["coverage"]
    if not coverage["complete"]:
        structured["coverage_note"] = (
            "Use a longer interval or a symbol with a longer record for full coverage."
        )
    lines = [
        header(
            f"{resolved.symbol} technicals · {interval}",
            sanitize_text(resolved.name or resolved.symbol),
        ),
        f"**Summary: {rating['summary'].upper()}** · moving averages {rating['moving_averages']} · "
        f"oscillators {rating['oscillators']}",
        "",
        markdown_table(
            ["component", "group", "value", "signal"],
            [
                (item["name"], item["group"], item["value"], item["signal"])
                for item in rating["components"]
            ],
            max_rows=30,
        ),
    ]
    notes = [rating["note"]]
    if structured.get("coverage_note"):
        notes.append(structured["coverage_note"])
    lines.append(f"\n_{' '.join(notes)}_")
    return Outcome(structured, "\n".join(lines))


REGISTRY: ToolRegistry


def register(registry: ToolRegistry) -> None:
    global REGISTRY
    REGISTRY = registry
    registry.add(
        run_screener,
        description=(
            "Filter and sort the multi-market symbol directory. Directory fields work "
            "for the full market; price/volume fields require an explicit symbolset. "
            "Market accepts america/uk/germany/hk/pakistan/taiwan or US/DE/L/HK/KA/TW."
        ),
    )
    registry.add(
        get_screener_columns,
        description="List screener fields, their group (directory/quote) and type.",
    )
    registry.add(
        get_symbol_data,
        description="Return profile fields plus a delayed quote for one symbol.",
    )
    registry.add(
        get_symbol_data_batch,
        description="Return profile and delayed quote fields for up to 50 symbols.",
    )
    registry.add(
        get_technicals_rating,
        description=(
            "Compute a local technical rating from RSI, Stochastic, CCI, Momentum, "
            "EMA/SMA 10-200 and ADX. Returns method=tradeview_local_v1 and coverage; "
            "it is not TradingView's proprietary Recommend value."
        ),
    )


__all__ = [
    "get_screener_columns",
    "get_symbol_data",
    "get_symbol_data_batch",
    "get_technicals_rating",
    "register",
    "run_screener",
]
