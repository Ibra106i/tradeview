"""Long-only bar-by-bar backtester over the same history the chart uses.

A strategy is two boolean expressions (``entry`` and ``exit``) in the language
of ``app/services/expr.py``. The engine is deliberately small and mechanical:

* a signal is read at the **close** of a bar and filled at the **open** of the
  next bar, so the result cannot look ahead;
* position size is a percentage of current cash, long only;
* fees and slippage are charged on both sides and included in trade P&L;
* an open position at the end is closed at the last close and labelled
  ``end_of_data`` rather than silently ignored.

All metrics are computed from the closed-trade list and the marked-to-market
equity curve, so they can be reproduced with a calculator.
"""

from __future__ import annotations

import math
from datetime import datetime
from typing import Any, Sequence

from app.models import Timeframe
from app.services.expr import ExprError, evaluate_series

# Bars per year for annualising Sharpe. Intraday assumes a 6.5 h US session.
_BARS_PER_YEAR: dict[Timeframe, float] = {
    Timeframe.M1: 252 * 390,
    Timeframe.M5: 252 * 78,
    Timeframe.M15: 252 * 26,
    Timeframe.M30: 252 * 13,
    Timeframe.H1: 252 * 6.5,
    Timeframe.D1: 252,
}


class BacktestError(ValueError):
    """Raised when a run cannot be simulated (bad size, no bars, bad rule)."""


def _round(value: float | None, digits: int = 2) -> float | None:
    if value is None or not math.isfinite(value):
        return None
    return round(value, digits)


def _timestamp(bar: Any) -> datetime:
    ts = getattr(bar, "ts", None)
    if ts is None and isinstance(bar, dict):
        ts = bar.get("ts")
    if not isinstance(ts, datetime):
        raise BacktestError("every bar needs a timestamp")
    return ts


def _price(bar: Any, field: str) -> float:
    value = getattr(bar, field, None)
    if value is None and isinstance(bar, dict):
        value = bar.get(field)
    try:
        return float(value)
    except (TypeError, ValueError) as exc:
        raise BacktestError(f"bar is missing a numeric {field}") from exc


def _downsample(points: list[tuple[datetime, float]], limit: int) -> list[dict[str, Any]]:
    if len(points) <= limit:
        chosen = points
    else:
        step = math.ceil(len(points) / limit)
        chosen = points[::step]
        if chosen[-1] is not points[-1]:
            chosen.append(points[-1])
    return [
        {"ts": ts.isoformat(), "equity": _round(equity, 2)} for ts, equity in chosen
    ]


def _sharpe(equities: list[float], timeframe: Timeframe | None) -> float | None:
    if len(equities) < 4:
        return None
    returns: list[float] = []
    for previous, current in zip(equities, equities[1:]):
        if previous > 0:
            returns.append(current / previous - 1)
    if len(returns) < 3:
        return None
    mean = sum(returns) / len(returns)
    variance = sum((value - mean) ** 2 for value in returns) / (len(returns) - 1)
    if variance <= 0:
        return 0.0
    periods = _BARS_PER_YEAR.get(timeframe or Timeframe.D1, 252)
    return mean / math.sqrt(variance) * math.sqrt(periods)


def run_backtest(
    candles: Sequence[Any],
    *,
    entry: str,
    exit: str,
    initial_cash: float = 10_000.0,
    position_pct: float = 100.0,
    fees_bps: float = 0.0,
    slippage_bps: float = 0.0,
    timeframe: Timeframe | None = None,
    max_curve_points: int = 600,
) -> dict[str, Any]:
    """Simulate ``entry``/``exit`` and return stats, equity points and trades."""
    bars = list(candles)
    if len(bars) < 3:
        raise BacktestError("need at least 3 bars to backtest")
    if not (initial_cash > 0):
        raise BacktestError("initial_cash must be positive")
    if not 0 < position_pct <= 100:
        raise BacktestError("position_pct must be between 0 and 100")
    if not 0 <= fees_bps <= 1000:
        raise BacktestError("fees_bps must be between 0 and 1000")
    if not 0 <= slippage_bps <= 1000:
        raise BacktestError("slippage_bps must be between 0 and 1000")
    if not entry.strip() or not exit.strip():
        raise BacktestError("entry and exit expressions are required")

    try:
        entry_flags = evaluate_series(entry, bars)
        exit_flags = evaluate_series(exit, bars)
    except ExprError as exc:
        raise BacktestError(str(exc)) from exc

    fee_rate = fees_bps / 10_000
    slip = slippage_bps / 10_000
    cash = float(initial_cash)
    qty = 0.0
    entry_fill: float | None = None
    entry_at: datetime | None = None
    entry_index = 0
    entry_fee = 0.0
    pending: str | None = None
    trades: list[dict[str, Any]] = []
    points: list[tuple[datetime, float]] = []
    fees_paid = 0.0
    bars_in_market = 0

    for index, bar in enumerate(bars):
        opened = _price(bar, "open")
        closed = _price(bar, "close")
        stamp = _timestamp(bar)

        if pending == "buy" and qty == 0:
            fill = opened * (1 + slip)
            notional = (cash * position_pct / 100) / (1 + fee_rate)
            if fill > 0 and notional > 0:
                qty = notional / fill
                fee = notional * fee_rate
                cash -= notional + fee
                fees_paid += fee
                entry_fill = fill
                entry_fee = fee
                entry_at = stamp
                entry_index = index
        elif pending == "sell" and qty > 0 and entry_fill is not None and entry_at is not None:
            fill = opened * (1 - slip)
            proceeds = qty * fill
            fee = proceeds * fee_rate
            cash += proceeds - fee
            fees_paid += fee
            pnl = (fill - entry_fill) * qty - entry_fee - fee
            trades.append(
                {
                    "entry_at": entry_at.isoformat(),
                    "entry_price": _round(entry_fill, 4),
                    "exit_at": stamp.isoformat(),
                    "exit_price": _round(fill, 4),
                    "qty": _round(qty, 6),
                    "pnl": _round(pnl, 2),
                    "return_pct": _round(
                        (pnl / (entry_fill * qty)) * 100 if entry_fill * qty else 0.0
                    ),
                    "fees": _round(entry_fee + fee, 2),
                    "bars": index - entry_index,
                    "exit_reason": "signal",
                }
            )
            qty = 0.0
            entry_fill = None
            entry_at = None
            entry_fee = 0.0
        pending = None

        if qty > 0:
            bars_in_market += 1
        points.append((stamp, cash + qty * closed))

        # Signals are read after the close, so the next open is the first fill.
        if qty == 0:
            if entry_flags[index] is True:
                pending = "buy"
        elif exit_flags[index] is True:
            pending = "sell"

    last_bar = bars[-1]
    last_stamp = _timestamp(last_bar)
    last_close = _price(last_bar, "close")
    if qty > 0 and entry_fill is not None and entry_at is not None:
        # Close the book at the final close so the summary is complete.
        fill = last_close * (1 - slip)
        proceeds = qty * fill
        fee = proceeds * fee_rate
        cash += proceeds - fee
        fees_paid += fee
        pnl = (fill - entry_fill) * qty - entry_fee - fee
        trades.append(
            {
                "entry_at": entry_at.isoformat(),
                "entry_price": _round(entry_fill, 4),
                "exit_at": last_stamp.isoformat(),
                "exit_price": _round(fill, 4),
                "qty": _round(qty, 6),
                "pnl": _round(pnl, 2),
                "return_pct": _round(
                    (pnl / (entry_fill * qty)) * 100 if entry_fill * qty else 0.0
                ),
                "fees": _round(entry_fee + fee, 2),
                "bars": len(bars) - 1 - entry_index,
                "exit_reason": "end_of_data",
            }
        )
        points[-1] = (last_stamp, cash)

    equities = [equity for _ts, equity in points]
    final_equity = equities[-1]
    total_return = (final_equity / initial_cash - 1) * 100

    peak = equities[0]
    max_drawdown = 0.0
    for equity in equities:
        peak = max(peak, equity)
        if peak > 0:
            max_drawdown = max(max_drawdown, (peak - equity) / peak * 100)

    first_close = _price(bars[0], "close")
    buy_hold = (last_close / first_close - 1) * 100 if first_close else 0.0
    days = (last_stamp - _timestamp(bars[0])).total_seconds() / 86_400
    cagr = None
    if days >= 1 and final_equity > 0:
        cagr = ((final_equity / initial_cash) ** (365.25 / days) - 1) * 100

    wins = [trade for trade in trades if trade["pnl"] > 0]
    losses = [trade for trade in trades if trade["pnl"] < 0]
    gross_profit = sum(trade["pnl"] for trade in wins)
    gross_loss = abs(sum(trade["pnl"] for trade in losses))
    returns = [trade["return_pct"] for trade in trades]
    average = sum(returns) / len(returns) if returns else None

    stats = {
        "initial_cash": _round(initial_cash, 2),
        "final_equity": _round(final_equity, 2),
        "total_return_pct": _round(total_return, 2),
        "cagr_pct": _round(cagr, 2),
        "buy_hold_return_pct": _round(buy_hold, 2),
        "trades": len(trades),
        "wins": len(wins),
        "losses": len(losses),
        "win_rate_pct": _round(len(wins) / len(trades) * 100 if trades else 0.0, 1),
        "profit_factor": _round(gross_profit / gross_loss, 3) if gross_loss > 0 else None,
        "avg_trade_pct": _round(average, 2),
        "avg_win_pct": _round(
            sum(trade["return_pct"] for trade in wins) / len(wins) if wins else None, 2
        ),
        "avg_loss_pct": _round(
            sum(trade["return_pct"] for trade in losses) / len(losses) if losses else None, 2
        ),
        "best_trade_pct": _round(max(returns) if returns else None, 2),
        "worst_trade_pct": _round(min(returns) if returns else None, 2),
        "max_drawdown_pct": _round(max_drawdown, 2),
        "exposure_pct": _round(bars_in_market / len(bars) * 100, 1),
        "bars": len(bars),
        "bars_in_market": bars_in_market,
        "fees_paid": _round(fees_paid, 2),
        "sharpe": _round(_sharpe(equities, timeframe), 2),
        "period_days": _round(days, 1),
    }

    return {
        "symbol": str(getattr(bars[0], "symbol", "") or ""),
        "timeframe": timeframe.value if timeframe else None,
        "params": {
            "entry": entry,
            "exit": exit,
            "initial_cash": _round(initial_cash, 2),
            "position_pct": _round(position_pct, 2),
            "fees_bps": _round(fees_bps, 2),
            "slippage_bps": _round(slippage_bps, 2),
        },
        "period": {
            "start": _timestamp(bars[0]).isoformat(),
            "end": last_stamp.isoformat(),
            "bars": len(bars),
            "days": _round(days, 1),
        },
        "stats": stats,
        "equity": _downsample(points, max(50, min(max_curve_points, 2000))),
        "trades": trades,
        "simulated": True,
        "prices_delayed": True,
    }


__all__ = ["BacktestError", "run_backtest"]
