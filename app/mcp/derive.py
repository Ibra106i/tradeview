"""Derived maths for the MCP adapter.

The chart already aggregates bars and computes indicators in the browser; this
module mirrors those rules in Python so an agent gets exactly the numbers the UI
would draw. Nothing here writes to storage or calls a provider.
"""

from __future__ import annotations

import math
from datetime import datetime, timedelta, timezone
from typing import Any, Iterable, Sequence

Number = float | None


def to_ts(value: Any) -> datetime:
    """Parse an ISO timestamp and normalise it to UTC.

    Aggregation buckets (hours, weeks, months) must not depend on the offset a
    caller happened to send, so an aware input is converted rather than kept.
    """
    if isinstance(value, datetime):
        parsed = value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    else:
        text = str(value).strip().replace("Z", "+00:00")
        parsed = datetime.fromisoformat(text)
        if not parsed.tzinfo:
            parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def normalise_candles(candles: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for raw in candles:
        try:
            # ``_ts`` is the normalised shape ``aggregate_candles`` emits; accept
            # it so an aggregated series can be re-normalised by callers.
            ts = to_ts(raw.get("ts") or raw.get("t") or raw.get("_ts"))
            row = {
                "_ts": ts,
                "o": float(raw.get("open", raw.get("o"))),
                "h": float(raw.get("high", raw.get("h"))),
                "l": float(raw.get("low", raw.get("l"))),
                "c": float(raw.get("close", raw.get("c"))),
                "v": float(raw.get("volume", raw.get("v")) or 0.0),
            }
        except (TypeError, ValueError):
            continue
        rows.append(row)
    rows.sort(key=lambda row: row["_ts"])
    return rows


def row_iso(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "t": row["_ts"].astimezone(timezone.utc).isoformat().replace("+00:00", "Z"),
        "o": _round(row["o"]),
        "h": _round(row["h"]),
        "l": _round(row["l"]),
        "c": _round(row["c"]),
        "v": _round(row["v"]),
    }


def _round(value: Number, digits: int = 6) -> float | None:
    if value is None or not math.isfinite(value):
        return None
    return round(float(value), digits)


def _bucket(ts: datetime, interval: str) -> datetime:
    ts = ts.astimezone(timezone.utc)
    if interval == "4h":
        return ts.replace(minute=0, second=0, microsecond=0, hour=(ts.hour // 4) * 4)
    if interval == "1W":
        day = ts.replace(hour=0, minute=0, second=0, microsecond=0)
        return day - timedelta(days=day.weekday())
    if interval == "M":
        return ts.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    raise ValueError(f"cannot aggregate to {interval!r}")


def aggregate_candles(candles: Iterable[dict[str, Any]], interval: str) -> list[dict[str, Any]]:
    """Open-first / high-max / low-min / close-last / volume-sum buckets.

    ``4h`` groups UTC hours; ``1W`` groups Monday-Sunday; ``M`` groups calendar
    months. The bucket timestamp is the first bar's bucket start, matching the
    chart's own aggregation.
    """
    grouped: dict[datetime, list[dict[str, Any]]] = {}
    for row in normalise_candles(candles):
        grouped.setdefault(_bucket(row["_ts"], interval), []).append(row)
    out: list[dict[str, Any]] = []
    for stamp in sorted(grouped):
        bars = grouped[stamp]
        out.append(
            {
                "_ts": stamp,
                "o": bars[0]["o"],
                "h": max(bar["h"] for bar in bars),
                "l": min(bar["l"] for bar in bars),
                "c": bars[-1]["c"],
                "v": sum(bar["v"] for bar in bars),
            }
        )
    return out


# ------------------------------------------------------------------- indicators
def sma(values: Sequence[float], period: int) -> list[Number]:
    out: list[Number] = [None] * len(values)
    if period <= 0:
        return out
    running = 0.0
    for index, value in enumerate(values):
        running += value
        if index >= period:
            running -= values[index - period]
        if index >= period - 1:
            out[index] = running / period
    return out


def ema(values: Sequence[float], period: int) -> list[Number]:
    out: list[Number] = [None] * len(values)
    if period <= 0 or len(values) < period:
        return out
    seed = sum(values[:period]) / period
    out[period - 1] = seed
    multiplier = 2.0 / (period + 1)
    previous = seed
    for index in range(period, len(values)):
        previous = (values[index] - previous) * multiplier + previous
        out[index] = previous
    return out


def rma(values: Sequence[float], period: int) -> list[Number]:
    """Wilder's smoothing (used by RSI/ADX)."""
    out: list[Number] = [None] * len(values)
    if period <= 0 or len(values) < period:
        return out
    seed = sum(values[:period]) / period
    out[period - 1] = seed
    previous = seed
    for index in range(period, len(values)):
        previous = (previous * (period - 1) + values[index]) / period
        out[index] = previous
    return out


def rsi(values: Sequence[float], period: int = 14) -> list[Number]:
    out: list[Number] = [None] * len(values)
    if len(values) <= period:
        return out
    gains: list[float] = [0.0]
    losses: list[float] = [0.0]
    for index in range(1, len(values)):
        delta = values[index] - values[index - 1]
        gains.append(max(delta, 0.0))
        losses.append(max(-delta, 0.0))
    avg_gain = rma(gains, period)
    avg_loss = rma(losses, period)
    for index in range(len(values)):
        gain = avg_gain[index]
        loss = avg_loss[index]
        if gain is None or loss is None:
            continue
        if loss == 0:
            out[index] = 100.0 if gain > 0 else 50.0
        else:
            rs = gain / loss
            out[index] = 100.0 - (100.0 / (1.0 + rs))
    return out


def macd(values: Sequence[float], fast: int = 12, slow: int = 26, signal: int = 9) -> dict[str, list[Number]]:
    fast_line = ema(values, fast)
    slow_line = ema(values, slow)
    line: list[Number] = [
        (fast_line[i] - slow_line[i]) if fast_line[i] is not None and slow_line[i] is not None else None
        for i in range(len(values))
    ]
    dense = [value if value is not None else 0.0 for value in line]
    signal_line = ema(dense, signal)
    histogram: list[Number] = [
        (line[i] - signal_line[i]) if line[i] is not None and signal_line[i] is not None else None
        for i in range(len(values))
    ]
    return {"macd": line, "signal": signal_line, "hist": histogram}


def bollinger(values: Sequence[float], period: int = 20, mult: float = 2.0) -> dict[str, list[Number]]:
    middle = sma(values, period)
    upper: list[Number] = [None] * len(values)
    lower: list[Number] = [None] * len(values)
    for index in range(period - 1, len(values)):
        window = values[index - period + 1 : index + 1]
        mean = sum(window) / period
        variance = sum((value - mean) ** 2 for value in window) / period
        deviation = math.sqrt(variance)
        upper[index] = mean + mult * deviation
        lower[index] = mean - mult * deviation
    return {"middle": middle, "upper": upper, "lower": lower}


def vwap(candles: Sequence[dict[str, Any]]) -> list[Number]:
    out: list[Number] = []
    cumulative_value = 0.0
    cumulative_volume = 0.0
    for row in candles:
        typical = (row["h"] + row["l"] + row["c"]) / 3.0
        cumulative_value += typical * row["v"]
        cumulative_volume += row["v"]
        out.append(cumulative_value / cumulative_volume if cumulative_volume else None)
    return out


def stochastic(candles: Sequence[dict[str, Any]], period: int = 14, smooth: int = 3) -> dict[str, list[Number]]:
    k: list[Number] = [None] * len(candles)
    for index in range(period - 1, len(candles)):
        window = candles[index - period + 1 : index + 1]
        high = max(row["h"] for row in window)
        low = min(row["l"] for row in window)
        current = candles[index]["c"]
        k[index] = 100.0 * (current - low) / (high - low) if high != low else 50.0
    dense = [value if value is not None else 50.0 for value in k]
    d = sma(dense, smooth)
    return {"k": k, "d": d}


def cci(candles: Sequence[dict[str, Any]], period: int = 20) -> list[Number]:
    typical = [(row["h"] + row["l"] + row["c"]) / 3.0 for row in candles]
    moving = sma(typical, period)
    out: list[Number] = [None] * len(candles)
    for index in range(period - 1, len(candles)):
        window = typical[index - period + 1 : index + 1]
        mean = moving[index]
        if mean is None:
            continue
        deviation = sum(abs(value - mean) for value in window) / period
        out[index] = (typical[index] - mean) / (0.015 * deviation) if deviation else 0.0
    return out


def momentum(values: Sequence[float], period: int = 10) -> list[Number]:
    out: list[Number] = [None] * len(values)
    for index in range(period, len(values)):
        out[index] = values[index] - values[index - period]
    return out


def adx(candles: Sequence[dict[str, Any]], period: int = 14) -> dict[str, list[Number]]:
    tr: list[float] = []
    plus_dm: list[float] = []
    minus_dm: list[float] = []
    for index, row in enumerate(candles):
        if index == 0:
            tr.append(row["h"] - row["l"])
            plus_dm.append(0.0)
            minus_dm.append(0.0)
            continue
        previous = candles[index - 1]
        tr.append(
            max(
                row["h"] - row["l"],
                abs(row["h"] - previous["c"]),
                abs(row["l"] - previous["c"]),
            )
        )
        up = row["h"] - previous["h"]
        down = previous["l"] - row["l"]
        plus_dm.append(up if up > down and up > 0 else 0.0)
        minus_dm.append(down if down > up and down > 0 else 0.0)

    atr = rma(tr, period)
    plus = rma(plus_dm, period)
    minus = rma(minus_dm, period)
    plus_di: list[Number] = []
    minus_di: list[Number] = []
    dx: list[Number] = []
    for index in range(len(candles)):
        if atr[index] in (None, 0):
            plus_di.append(None)
            minus_di.append(None)
            dx.append(None)
            continue
        pdi = 100.0 * (plus[index] or 0.0) / atr[index]
        mdi = 100.0 * (minus[index] or 0.0) / atr[index]
        plus_di.append(pdi)
        minus_di.append(mdi)
        total = pdi + mdi
        dx.append(100.0 * abs(pdi - mdi) / total if total else 0.0)
    dense_dx = [value if value is not None else 0.0 for value in dx]
    adx_line = rma(dense_dx, period)
    return {"adx": adx_line, "plus_di": plus_di, "minus_di": minus_di}


def latest(series: Sequence[Number]) -> float | None:
    for value in reversed(series):
        if value is not None:
            return float(value)
    return None


# --------------------------------------------------------------- run_indicator
def indicator_series(
    candles: Iterable[dict[str, Any]],
    indicator: str,
    params: dict[str, Any] | None = None,
) -> tuple[dict[str, list[Number]], list[dict[str, Any]], dict[str, Any]]:
    rows = normalise_candles(candles)
    closes = [row["c"] for row in rows]
    params = params or {}
    name = indicator.strip().lower()
    metainfo: dict[str, Any] = {"indicator": name, "bars": len(rows)}

    if name == "sma":
        period = _int_param(params, "period", 20)
        plots = {"plot_0": sma(closes, period)}
        metainfo.update({"plots": [{"id": "plot_0", "title": f"SMA {period}"}], "params": {"period": period}})
    elif name == "ema":
        period = _int_param(params, "period", 21)
        plots = {"plot_0": ema(closes, period)}
        metainfo.update({"plots": [{"id": "plot_0", "title": f"EMA {period}"}], "params": {"period": period}})
    elif name == "rsi":
        period = _int_param(params, "period", 14)
        plots = {"plot_0": rsi(closes, period)}
        metainfo.update({"plots": [{"id": "plot_0", "title": f"RSI {period}"}], "params": {"period": period}})
    elif name == "macd":
        fast = _int_param(params, "fast", 12)
        slow = _int_param(params, "slow", 26)
        signal = _int_param(params, "signal", 9)
        plots = macd(closes, fast, slow, signal)
        metainfo.update(
            {
                "plots": [
                    {"id": "macd", "title": "MACD"},
                    {"id": "signal", "title": "Signal"},
                    {"id": "hist", "title": "Histogram"},
                ],
                "params": {"fast": fast, "slow": slow, "signal": signal},
            }
        )
    elif name == "bollinger":
        period = _int_param(params, "period", 20)
        mult = _float_param(params, "mult", 2.0)
        plots = bollinger(closes, period, mult)
        metainfo.update(
            {
                "plots": [
                    {"id": "middle", "title": "Basis"},
                    {"id": "upper", "title": "Upper"},
                    {"id": "lower", "title": "Lower"},
                ],
                "params": {"period": period, "mult": mult},
            }
        )
    elif name == "vwap":
        plots = {"plot_0": vwap(rows)}
        metainfo.update({"plots": [{"id": "plot_0", "title": "VWAP"}], "params": {}})
    else:
        raise ValueError(
            f"unknown indicator {indicator!r}; use sma, ema, rsi, macd, bollinger or vwap"
        )

    values = []
    for index, row in enumerate(rows):
        item: dict[str, Any] = {"t": row_iso(row)["t"]}
        for plot_id, series in plots.items():
            item[plot_id] = _round(series[index] if index < len(series) else None)
        values.append(item)
    last_values = {plot_id: _round(latest(series)) for plot_id, series in plots.items()}
    return plots, values, {**metainfo, "last_values": last_values}


def _int_param(params: dict[str, Any], key: str, default: int) -> int:
    try:
        return max(1, int(params.get(key, default)))
    except (TypeError, ValueError):
        return default


def _float_param(params: dict[str, Any], key: str, default: float) -> float:
    try:
        return float(params.get(key, default))
    except (TypeError, ValueError):
        return default


# ------------------------------------------------------------ technical rating
def technicals_rating(candles: Iterable[dict[str, Any]]) -> dict[str, Any]:
    rows = normalise_candles(candles)
    closes = [row["c"] for row in rows]
    price = closes[-1] if closes else None
    components: list[dict[str, Any]] = []

    def add(name: str, group: str, value: float | None, signal: str) -> None:
        components.append(
            {
                "name": name,
                "group": group,
                "value": _round(value),
                "signal": signal if value is not None else "neutral",
                "available": value is not None,
            }
        )

    if price is not None:
        osc: list[tuple[str, float | None, str]] = []
        rsi_value = latest(rsi(closes, 14))
        osc.append(("RSI(14)", rsi_value, _band(rsi_value, 30, 70)))
        stoch = stochastic(rows, 14, 3)
        stoch_k = latest(stoch["k"])
        osc.append(("Stochastic %K(14,3,3)", stoch_k, _band(stoch_k, 20, 80)))
        cci_value = latest(cci(rows, 20))
        osc.append(("CCI(20)", cci_value, _band(cci_value, -100, 100)))
        momentum_value = latest(momentum(closes, 10))
        osc.append(("Momentum(10)", momentum_value, _sign(momentum_value)))
        for name, value, signal in osc:
            add(name, "oscillators", value, signal)

        for period in (10, 20, 30, 50, 100, 200):
            add(f"SMA({period})", "moving_averages", latest(sma(closes, period)), _ma_signal(price, latest(sma(closes, period))))
            add(f"EMA({period})", "moving_averages", latest(ema(closes, period)), _ma_signal(price, latest(ema(closes, period))))

        adx_values = adx(rows, 14)
        add("ADX(14)", "moving_averages", latest(adx_values["adx"]), "neutral")
    else:
        for name, value, signal in (
            ("RSI(14)", None, "neutral"),
            ("Stochastic %K(14,3,3)", None, "neutral"),
            ("CCI(20)", None, "neutral"),
            ("Momentum(10)", None, "neutral"),
        ):
            add(name, "oscillators", value, signal)

    # A signal only counts when the indicator actually has a value: a long
    # SMA/EMA with too little history is unavailable, not "neutral".
    counts = {"buy": 0, "sell": 0, "neutral": 0}
    for item in components:
        if not item["available"]:
            continue
        counts[item["signal"]] = counts.get(item["signal"], 0) + 1
    summary = "buy" if counts["buy"] > counts["sell"] else "sell" if counts["sell"] > counts["buy"] else "neutral"
    ma_counts = _counts([item for item in components if item["group"] == "moving_averages"])
    osc_counts = _counts([item for item in components if item["group"] == "oscillators"])

    expected_osc, expected_ma = 4, 12
    osc_available = sum(
        1 for item in components if item["group"] == "oscillators" and item["available"]
    )
    # ADX rides in the moving-average group but is not one of the documented 12.
    ma_available = sum(
        1
        for item in components
        if item["group"] == "moving_averages"
        and item["available"]
        and not item["name"].startswith("ADX")
    )
    complete = osc_available == expected_osc and ma_available == expected_ma

    note = (
        "Local subset of TradingView's proprietary Recommend aggregate "
        "(4 oscillators, 12 moving averages). Not TradingView's rating."
    )
    if not complete:
        note += (
            f" Only {osc_available + ma_available} of {expected_osc + expected_ma} "
            f"indicators have values in this {len(rows)}-bar window: the longest "
            "SMA/EMA periods need more history, so they are unavailable rather "
            "than neutral."
        )
    return {
        "price": _round(price),
        "summary": summary,
        "moving_averages": _label(ma_counts),
        "oscillators": _label(osc_counts),
        "counts": counts,
        "moving_average_counts": ma_counts,
        "oscillator_counts": osc_counts,
        "components": components,
        "coverage": {
            "oscillators": osc_available,
            "moving_averages": ma_available,
            "expected_oscillators": expected_osc,
            "expected_moving_averages": expected_ma,
            "bars": len(rows),
            "complete": complete,
        },
        "method": "tradeview_local_v1",
        "note": note,
    }


def _ma_signal(price: float | None, average: float | None) -> str:
    if price is None or average is None:
        return "neutral"
    return "buy" if price > average else "sell" if price < average else "neutral"


def _band(value: float | None, low: float, high: float) -> str:
    if value is None:
        return "neutral"
    if value >= high:
        return "sell"
    if value <= low:
        return "buy"
    return "neutral"


def _sign(value: float | None) -> str:
    if value is None or value == 0:
        return "neutral"
    return "buy" if value > 0 else "sell"


def _counts(items: Sequence[dict[str, Any]]) -> dict[str, int]:
    out = {"buy": 0, "sell": 0, "neutral": 0}
    for item in items:
        if not item.get("available", True):
            continue
        out[item["signal"]] = out.get(item["signal"], 0) + 1
    return out


def _label(counts: dict[str, int]) -> str:
    return "buy" if counts["buy"] > counts["sell"] else "sell" if counts["sell"] > counts["buy"] else "neutral"


# -------------------------------------------------------------------- screener
SCREENER_COLUMNS: list[dict[str, Any]] = [
    {"field": "name", "title": "Name", "group": "directory", "type": "string"},
    {"field": "symbol", "title": "Symbol", "group": "directory", "type": "string"},
    {"field": "description", "title": "Description", "group": "directory", "type": "string"},
    {"field": "type", "title": "Type", "group": "directory", "type": "string"},
    {"field": "exchange", "title": "Exchange", "group": "directory", "type": "string"},
    {"field": "market", "title": "Market", "group": "directory", "type": "string"},
    {"field": "sector", "title": "Sector", "group": "directory", "type": "string"},
    {"field": "industry", "title": "Industry", "group": "directory", "type": "string"},
    {"field": "category", "title": "Category", "group": "directory", "type": "string"},
    {"field": "market_cap", "title": "Market cap", "group": "directory", "type": "number"},
    {"field": "currency", "title": "Currency", "group": "directory", "type": "string"},
    {"field": "close", "title": "Last price", "group": "quote", "type": "number"},
    {"field": "change", "title": "Change %", "group": "quote", "type": "number"},
    {"field": "change_abs", "title": "Change", "group": "quote", "type": "number"},
    {"field": "volume", "title": "Volume", "group": "quote", "type": "number"},
]

QUOTE_FIELDS = {"close", "price", "change", "change_percent", "change_abs", "volume"}
_FIELD_ALIASES = {
    "description": "name",
    "ticker": "symbol",
    "regular_market_price": "close",
    "last": "close",
    "change_percent": "change",
    "market_cap_basic": "market_cap",
}

_OPERATORS = {
    ">": "gt",
    "greater": "gt",
    "above": "gt",
    ">=": "gte",
    "greater_or_equal": "gte",
    "greater_equal": "gte",
    "<": "lt",
    "less": "lt",
    "below": "lt",
    "<=": "lte",
    "less_or_equal": "lte",
    "less_equal": "lte",
    "=": "eq",
    "==": "eq",
    "equal": "eq",
    "!=": "neq",
    "not_equal": "neq",
    "in": "in",
    "in_range": "in",
    "not_in_range": "not_in",
    "not_in": "not_in",
    "match": "contains",
    "contains": "contains",
}


def screener_columns(
    market: str | None = None, group: str | None = None, search: str | None = None
) -> list[dict[str, Any]]:
    rows = list(SCREENER_COLUMNS)
    if group:
        rows = [row for row in rows if row["group"] == group.strip().lower()]
    if search:
        needle = search.strip().lower()
        rows = [row for row in rows if needle in row["field"] or needle in row["title"].lower()]
    if market:
        # Columns are the same for every venue; echo the market in the metadata
        # rather than pretending there is a separate catalog.
        rows = [{**row, "market": market} for row in rows]
    return rows


def normalise_filters(filters: Any) -> list[tuple[str, str, Any]]:
    out: list[tuple[str, str, Any]] = []
    if not filters:
        return out
    if isinstance(filters, dict):
        for field, value in filters.items():
            name = str(field)
            if isinstance(value, dict):
                if "min" in value:
                    out.append((name, "gte", value["min"]))
                if "max" in value:
                    out.append((name, "lte", value["max"]))
                if "operator" in value and "value" in value:
                    out.append((name, _OPERATORS.get(str(value["operator"]).lower(), "eq"), value["value"]))
            elif isinstance(value, (list, tuple)):
                out.append((name, "in", list(value)))
            else:
                out.append((name, "eq", value))
        return out
    if isinstance(filters, list):
        for item in filters:
            if not isinstance(item, dict):
                continue
            field = item.get("field") or item.get("left")
            operator = item.get("operator") or item.get("operation")
            value = item.get("value", item.get("right"))
            if field is None:
                continue
            out.append((str(field), _OPERATORS.get(str(operator or "eq").lower(), "eq"), value))
    return out


def field_value(row: dict[str, Any], field: str, quotes: dict[str, dict[str, Any]] | None = None) -> Any:
    name = _FIELD_ALIASES.get(field.strip().lower(), field.strip().lower())
    if name in QUOTE_FIELDS:
        quote = (quotes or {}).get(row.get("symbol", "").upper())
        if quote is None:
            return None
        if name in ("close", "price"):
            return quote.get("price")
        if name == "change":
            return quote.get("change_percent")
        if name == "change_abs":
            return quote.get("change")
        if name == "volume":
            return quote.get("volume")
    if name == "description":
        return row.get("name")
    return row.get(name)


def matches(value: Any, operator: str, expected: Any) -> bool:
    if value is None:
        return False
    try:
        if operator == "gt":
            return float(value) > float(expected)
        if operator == "gte":
            return float(value) >= float(expected)
        if operator == "lt":
            return float(value) < float(expected)
        if operator == "lte":
            return float(value) <= float(expected)
        if operator == "eq":
            if isinstance(value, (int, float)) and isinstance(expected, (int, float)):
                return float(value) == float(expected)
            return str(value).lower() == str(expected).lower()
        if operator == "neq":
            return str(value).lower() != str(expected).lower()
        if operator == "in":
            return value in expected if isinstance(expected, (list, tuple, set)) else False
        if operator == "not_in":
            return value not in expected if isinstance(expected, (list, tuple, set)) else True
        if operator == "contains":
            return str(expected).lower() in str(value).lower()
    except (TypeError, ValueError):
        return False
    return False


def filter_rows(
    rows: Iterable[dict[str, Any]],
    filters: Any,
    quotes: dict[str, dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    parsed = normalise_filters(filters)
    if not parsed:
        return list(rows)
    return [
        row
        for row in rows
        if all(matches(field_value(row, field, quotes), operator, expected) for field, operator, expected in parsed)
    ]


def sort_rows(
    rows: list[dict[str, Any]],
    sort_by: str | None,
    sort_order: str = "desc",
    quotes: dict[str, dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    if not sort_by:
        return rows
    reverse = str(sort_order).lower() != "asc"
    present = [row for row in rows if field_value(row, sort_by, quotes) is not None]
    missing = [row for row in rows if field_value(row, sort_by, quotes) is None]

    def key(row: dict[str, Any]) -> Any:
        return field_value(row, sort_by, quotes)

    try:
        present.sort(key=key, reverse=reverse)
    except TypeError:
        present.sort(
            key=lambda row: str(field_value(row, sort_by, quotes) or ""),
            reverse=reverse,
        )
    # Unavailable values always sit at the bottom, in either direction.
    return present + missing


def uses_quote_fields(filters: Any, sort_by: str | None = None) -> bool:
    fields = [field for field, _operator, _value in normalise_filters(filters)]
    if sort_by:
        fields.append(sort_by)
    return any(_FIELD_ALIASES.get(field.strip().lower(), field.strip().lower()) in QUOTE_FIELDS for field in fields)


__all__ = [
    "SCREENER_COLUMNS",
    "aggregate_candles",
    "bollinger",
    "cci",
    "ema",
    "field_value",
    "filter_rows",
    "indicator_series",
    "latest",
    "macd",
    "momentum",
    "normalise_candles",
    "normalise_filters",
    "row_iso",
    "rsi",
    "screener_columns",
    "sma",
    "sort_rows",
    "stochastic",
    "technicals_rating",
    "uses_quote_fields",
    "vwap",
]
