"""Honest replacement for the Pine script group: compute one built-in indicator."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

from app.mcp.derive import aggregate_candles, indicator_series
from app.mcp.format import DATA_NOTICE, delayed_notice, header, markdown_table
from app.mcp.registry import ToolRegistry
from app.mcp.schemas import Outcome, ToolFailure
from app.mcp.symbols import tv_symbol

_BASE = {"1m": "1m", "5m": "5m", "15m": "15m", "30m": "30m", "1h": "1h", "4h": "1h", "1d": "1d"}


def _start(interval: str, bars: int, end: datetime) -> datetime:
    if interval == "1d":
        return end - timedelta(days=max(60, bars * 1.8 + 20))
    if interval == "4h":
        return end - timedelta(days=max(20, bars * 1.8 / 1.75 + 10))
    if interval == "1h":
        return end - timedelta(days=max(10, bars * 1.8 / 6.5 + 5))
    return end - timedelta(days=max(2, bars * 1.8 / 78 + 2))


async def run_indicator(
    symbol: str,
    interval: str = "1D",
    indicator: str = "sma",
    params: dict[str, Any] | None = None,
    return_bars: int = 120,
) -> Outcome:
    """Compute SMA/EMA/RSI/MACD/Bollinger/VWAP over delayed candles."""
    ctx = REGISTRY.context
    resolved = ctx.resolve(symbol)
    key = str(interval or "1D").lower()
    if key not in _BASE:
        raise ToolFailure(
            "invalid_argument",
            f"unknown interval {interval!r}",
            hint="Use 1m, 5m, 15m, 30m, 1h, 4h or 1D.",
        )
    bars = max(1, min(int(return_bars or 120), ctx.config.max_rows))
    end = datetime.now(timezone.utc)
    payload = await ctx.client.get(
        "/history",
        symbol=resolved.symbol,
        tf=_BASE[key],
        start=_start(key, bars, end).isoformat(),
        end=end.isoformat(),
        adjusted="true",
    )
    candles = payload.get("candles") or []
    if key == "4h":
        candles = aggregate_candles(candles, "4h")
    if not candles:
        raise ToolFailure(
            "no_data",
            f"no candles available for {resolved.symbol}",
            hint="Check the symbol and that the terminal has a working provider.",
        )
    try:
        _plots, values, metainfo = indicator_series(candles, indicator, params)
    except ValueError as exc:
        raise ToolFailure("invalid_argument", str(exc)) from exc
    tail = values[-bars:]
    structured = {
        **resolved.fields(),
        "tv_symbol": tv_symbol(resolved.symbol, exchange=resolved.exchange, directory=ctx.directory),
        "interval": interval,
        "indicator": indicator.lower(),
        "values": tail,
        "last_values": metainfo["last_values"],
        "metainfo": metainfo,
        "bars": len(tail),
        "delayed": True,
        "as_of": payload.get("end"),
        "data_notice": DATA_NOTICE,
    }
    plots = [plot["title"] for plot in metainfo.get("plots") or []]
    plot_ids = [plot["id"] for plot in metainfo.get("plots") or []]
    lines = [header(f"{resolved.symbol} · {indicator.upper()} · {interval}", sanitize_title(resolved))]
    lines.append(
        markdown_table(
            ["time (UTC)", *plots],
            [
                (
                    str(row["t"]).replace("T", " ")[:19],
                    *[row.get(plot_id) for plot_id in plot_ids],
                )
                for row in tail[-12:]
            ],
            max_rows=12,
        )
    )
    lines.append(
        "\n**Last values:** "
        + ", ".join(
            f"{plot['title']} {metainfo['last_values'].get(plot['id'])}"
            for plot in metainfo.get("plots") or []
        )
    )
    lines.append(f"\n_{delayed_notice()}_")
    return Outcome(structured, "\n".join(lines))


def sanitize_title(resolved) -> str:
    return resolved.name or resolved.symbol


REGISTRY: ToolRegistry


def register(registry: ToolRegistry) -> None:
    global REGISTRY
    REGISTRY = registry
    registry.add(
        run_indicator,
        description=(
            "Compute one built-in indicator (sma, ema, rsi, macd, bollinger, vwap) "
            "over delayed candles. Returns TV-style values rows, last_values and "
            "metainfo. There is no Pine parser or strategy tester."
        ),
    )


__all__ = ["register", "run_indicator"]
