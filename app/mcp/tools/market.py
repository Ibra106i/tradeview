"""Market data tools: OHLCV, symbol search, market directory."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

from app.mcp.derive import aggregate_candles, normalise_candles, row_iso
from app.mcp.format import (
    DATA_NOTICE,
    delayed_notice,
    fit_tail_rows,
    header,
    markdown_table,
    sanitize_text,
)
from app.mcp.registry import ToolRegistry
from app.mcp.schemas import Outcome, ToolFailure
from app.mcp.symbols import VENUES, SymbolNotFound, tv_symbol

INTERVALS = ("1m", "5m", "15m", "30m", "1h", "4h", "1D", "1W", "M")
_TF = {
    "1m": "1m",
    "5m": "5m",
    "15m": "15m",
    "30m": "30m",
    "1h": "1h",
    "4h": "1h",
    "1d": "1d",
    "1w": "1d",
    "m": "1d",
}
_AGG = {"4h": "4h", "1w": "1W", "m": "M"}


def _interval(value: str) -> tuple[str, str | None]:
    key = str(value or "1D").strip()
    lowered = key.lower()
    if lowered in _TF:
        return _TF[lowered], _AGG.get(lowered)
    raise ToolFailure(
        "invalid_argument",
        f"unknown interval {value!r}",
        hint="Use one of 1m, 5m, 15m, 30m, 1h, 4h, 1D, 1W, M.",
    )


def _parse_date(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError as exc:
        raise ToolFailure(
            "invalid_argument",
            f"invalid date {value!r}; use ISO 8601 (2024-01-31 or 2024-01-31T14:30:00Z)",
        ) from exc
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def _default_start(interval: str, count: int, end: datetime) -> datetime:
    if interval == "1m":
        return end - timedelta(days=7)
    if interval in ("5m", "15m", "30m"):
        return end - timedelta(days=max(7, count * 1.8 / 78 + 3))
    if interval == "1h":
        return end - timedelta(days=max(7, count * 1.8 / 7 + 5))
    if interval == "4h":
        return end - timedelta(days=max(10, count * 1.8 / 1.75 + 6))
    if interval == "1W":
        return end - timedelta(days=max(21, count * 7 * 1.8 + 14))
    if interval == "M":
        return end - timedelta(days=max(62, count * 31 * 1.8 + 30))
    return end - timedelta(days=max(30, count * 1.8 + 14))


def _summary(rows: list[dict[str, Any]]) -> dict[str, Any] | None:
    if not rows:
        return None
    first, last = rows[0], rows[-1]
    highs = [row["h"] for row in rows]
    lows = [row["l"] for row in rows]
    volumes = [row["v"] for row in rows]
    change = ((last["c"] - first["o"]) / first["o"] * 100.0) if first["o"] else None
    return {
        "first_close": round(first["c"], 6),
        "last_close": round(last["c"], 6),
        "period_high": round(max(highs), 6),
        "period_low": round(min(lows), 6),
        "change_percent": round(change, 4) if change is not None else None,
        "average_volume": round(sum(volumes) / len(volumes), 2) if volumes else None,
        "bar_count": len(rows),
    }


async def get_ohlcv(
    symbol: str,
    interval: str = "1D",
    count: int = 300,
    date_from: str | None = None,
    date_to: str | None = None,
    format: str = "rows",
    summary: bool = False,
) -> Outcome:
    """Fetch OHLCV bars, with TradingView-compatible intervals and pagination."""
    ctx = REGISTRY.context
    resolved = ctx.resolve(symbol)
    base_tf, aggregation = _interval(interval)
    requested_count = max(1, int(count or 300))
    applied_count = ctx.config.clamped_rows(requested_count, 300)
    out_format = str(format or "rows").strip().lower()
    if out_format not in ("rows", "columns"):
        raise ToolFailure("invalid_argument", "format must be rows or columns")

    end = _parse_date(date_to) or datetime.now(timezone.utc)
    explicit_start = _parse_date(date_from)
    start = explicit_start or _default_start(base_tf, applied_count, end)

    payload = await ctx.client.get(
        "/history",
        symbol=resolved.symbol,
        tf=base_tf,
        start=start.isoformat(),
        end=end.isoformat(),
        adjusted="true",
    )
    candles = payload.get("candles") or []
    rows = aggregate_candles(candles, aggregation) if aggregation else normalise_candles(candles)
    all_rows = rows

    truncated = len(rows) > applied_count
    has_more = truncated and not explicit_start
    if explicit_start:
        rows = rows[:applied_count]
    else:
        rows = rows[-applied_count:]

    next_date_to = None
    if has_more and rows:
        next_date_to = (
            (rows[0]["_ts"] - timedelta(seconds=1)).isoformat().replace("+00:00", "Z")
        )

    fields = resolved.fields()
    currency = resolved.currency or payload.get("currency")
    coverage = {
        "coverage_complete": bool(payload.get("coverage_complete")),
        "missing_ranges": payload.get("missing_ranges") or [],
        "history_truncated": payload.get("out_of_capability") is not None,
        "window_available_min": payload.get("out_of_capability"),
    }

    def _cutoff(kept: list[dict[str, Any]]) -> str | None:
        if not kept:
            return None
        return (kept[0]["_ts"] - timedelta(seconds=1)).isoformat().replace("+00:00", "Z")

    def _payload(
        kept: list[dict[str, Any]], *, byte_limited: bool = False
    ) -> dict[str, Any]:
        kept_rows = [row_iso(row) for row in kept]
        budget_note = (
            f"The window held more bars than the {ctx.config.max_bytes}-byte response "
            "budget. Newest bars are returned; page back with "
            f"date_to={_cutoff(kept)}."
        )
        body: dict[str, Any] = {
            **fields,
            "interval": interval,
            "requested_interval": interval,
            "count": len(kept_rows),
            "count_limit": len(kept_rows) if byte_limited else applied_count,
            "has_more": has_more or byte_limited,
            "truncated": truncated or byte_limited,
            "next_date_to": (_cutoff(kept) if byte_limited else next_date_to),
            "delayed": True,
            "as_of": payload.get("end"),
            "currency": currency,
            "description": resolved.name,
            "coverage": coverage,
            "summary": _summary(kept),
            "notice": delayed_notice(),
            "data_notice": DATA_NOTICE,
        }
        if summary:
            body["summary_only"] = True
        elif out_format == "columns":
            body["data"] = {
                key: [row[key] for row in kept_rows]
                for key in ("t", "o", "h", "l", "c", "v")
            }
        else:
            body["rows"] = kept_rows
        if byte_limited:
            body["byte_limited"] = True
            body["note"] = budget_note
        return body

    # The window can be legitimately larger than the response budget; return the
    # newest bars that fit and say so, instead of failing the call.
    fitted = rows
    if not summary and rows:
        fitted = fit_tail_rows(
            lambda kept: _payload(kept, byte_limited=True),
            rows,
            max(4096, ctx.config.max_bytes - 2048),
        )
    byte_limited = len(fitted) < len(rows)
    rows = (fitted or rows[-1:]) if byte_limited else rows
    data_rows = [row_iso(row) for row in rows]
    stats = _summary(rows)
    structured = _payload(rows, byte_limited=byte_limited)

    title = f"{resolved.symbol} · {interval} · {len(data_rows)} bars"
    lines = [header(title, f"{sanitize_text(resolved.name or resolved.symbol)} · delayed free data")]
    if stats:
        lines.append(
            f"Last {stats['last_close']} · change {stats['change_percent']}% · "
            f"range {stats['period_low']}–{stats['period_high']} · avg vol {stats['average_volume']}"
        )
    if not data_rows:
        lines.append("\nNo bars were available for this window.")
    elif summary:
        lines.append("\n_Aggregate stats only; pass `summary=false` for the bars._")
    else:
        lines.append("")
        lines.append(
            markdown_table(
                ["time (UTC)", "open", "high", "low", "close", "volume"],
                [
                    (row["t"].replace("T", " ")[:19], row["o"], row["h"], row["l"], row["c"], row["v"])
                    for row in data_rows[-12:]
                ],
                max_rows=12,
            )
        )
    if has_more:
        lines.append(f"\nOlder bars are available: pass `date_to={next_date_to}`.")
    lines.append(f"\n_{delayed_notice()}_")
    return Outcome(structured, "\n".join(lines))


async def search_symbols(query: str, type_filter: str | None = None) -> Outcome:
    """Search the local directory and Yahoo, returning ``EXCHANGE:TICKER`` symbols."""
    ctx = REGISTRY.context
    needle = (query or "").strip()
    if not needle:
        raise ToolFailure("invalid_argument", "query must not be empty")
    wanted = (type_filter or "").strip().lower()
    if wanted and wanted not in ("stock", "etf", "index"):
        raise ToolFailure("invalid_argument", "type_filter must be stock, etf or index")

    payload = await ctx.client.get("/symbols/search", q=needle, limit=20)
    raw = payload.get("results") or []
    if not raw:
        fallback = await ctx.client.get("/symbols", q=needle, limit=20)
        raw = fallback.get("symbols") or []

    rows: list[dict[str, Any]] = []
    for item in raw:
        symbol = str(item.get("symbol") or "").upper()
        if not symbol:
            continue
        kind = str(item.get("type") or "stock").lower()
        if wanted and kind != wanted:
            continue
        rows.append(
            {
                "symbol": tv_symbol(symbol, exchange=item.get("exchange"), directory=ctx.directory),
                "ticker": symbol,
                "description": sanitize_text(item.get("name") or symbol, 160),
                "type": kind,
                "exchange": sanitize_text(item.get("exchange") or "", 40),
                "sector": sanitize_text(item.get("sector") or "", 60) or None,
                "market": item.get("market"),
                "currency": item.get("currency"),
            }
        )
        if len(rows) >= 20:
            break

    structured = {
        "query": needle,
        "count": len(rows),
        "results": rows,
        "data_notice": DATA_NOTICE,
    }
    lines = [header(f"Search: {needle}", f"{len(rows)} match(es) across supported venues")]
    if rows:
        lines.append(
            markdown_table(
                ["symbol", "name", "type", "exchange", "sector"],
                [(row["symbol"], row["description"], row["type"], row["exchange"], row["sector"]) for row in rows],
            )
        )
    else:
        lines.append("\nNo listings matched. Try a broader name or the bare ticker.")
    return Outcome(structured, "\n".join(lines))


async def list_markets() -> Outcome:
    """Describe every venue the resolver accepts, with its current session state."""
    ctx = REGISTRY.context
    payload = await ctx.client.get("/symbols/markets")
    built = {
        str(item.get("market") or "").upper(): item for item in payload.get("markets") or []
    }
    rows: list[dict[str, Any]] = []
    for code in VENUES:
        item = built.get(code) or {}
        status: dict[str, Any] = {}
        try:
            status = await ctx.client.get("/market/status", market=code)
        except Exception:
            status = {}
        listings = item.get("count")
        rows.append(
            {
                "market": code,
                "label": sanitize_text(
                    item.get("label") or status.get("market_label") or code, 80
                ),
                "listings": listings,
                "directory_built": bool(item),
                "generated_at": item.get("generated_at"),
                "currency": status.get("currency"),
                "timezone": status.get("timezone"),
                "session": status.get("label") or status.get("status"),
                "is_open": status.get("is_open"),
                "open": status.get("open"),
                "close": status.get("close"),
            }
        )
    structured = {
        "count": len(rows),
        "markets": rows,
        "note": (
            "listings is null for a venue with no built directory: symbols still "
            "resolve by suffix (.HK, .KA, .TW) and quotes work, but screening over "
            "that venue needs a directory build."
        ),
    }
    lines = [header("Markets", "Supported venues and their current session")]
    if rows:
        lines.append(
            markdown_table(
                ["market", "venue", "listings", "session", "open", "close", "currency"],
                [
                    (
                        row["market"],
                        row["label"],
                        row["listings"],
                        row["session"],
                        row["open"],
                        row["close"],
                        row["currency"],
                    )
                    for row in rows
                ],
            )
        )
    else:
        lines.append("\nNo market directory is loaded. Run `python scripts/build_directory.py`.")
    return Outcome(structured, "\n".join(lines))


REGISTRY: ToolRegistry


def register(registry: ToolRegistry) -> None:
    global REGISTRY
    REGISTRY = registry
    registry.add(
        get_ohlcv,
        description=(
            "Fetch OHLCV bars for a symbol. Intervals follow TradingView: 1m,5m,15m,"
            "30m,1h,4h,1D,1W,M. Symbols accept EXCHANGE:TICKER or a Yahoo ticker. "
            "Returns rows or column arrays, a summary, and pagination metadata."
        ),
    )
    registry.add(
        search_symbols,
        description=(
            "Search stocks, ETFs and indices across the supported venues. Returns "
            "TradingView-style symbols (EXCHANGE:TICKER) plus ticker and venue fields."
        ),
    )
    registry.add(
        list_markets,
        description="List every supported venue with listing count and current session state.",
    )


__all__ = ["get_ohlcv", "list_markets", "register", "search_symbols"]
