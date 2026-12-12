#!/usr/bin/env python3
"""Independent Python reference for the Phase 2 indicators.

The JS studies return arrays aligned to the candles; this computes the same
series from the same deterministic fixture so the two implementations can be
diffed. It is deliberately written with plain loops and numpy only, in the
shape of the published formulas, so a typo in either language shows up as a
numeric difference rather than as two matching mistakes copied across.

Usage:
    python scripts/indicator_reference.py > tests/fixtures/indicator-reference.json
"""

from __future__ import annotations

import json
import math
from typing import Callable

import numpy as np


def fixture(n: int = 200) -> list[dict]:
    """Same deterministic candles as scripts/test-indicators.mjs."""
    out = []
    price = 100.0
    for i in range(n):
        price += math.sin(i / 4) * 1.5 + 0.2
        open_ = price - 0.4
        out.append(
            {
                "ts": 1_700_000_000_000 + i * 60_000,
                "open": open_,
                "high": max(open_, price) + 0.8,
                "low": min(open_, price) - 0.7,
                "close": price,
                "volume": 1000 + (i % 17) * 130,
            }
        )
    return out


def daily_fixture(n: int = 40) -> list[dict]:
    """One candle per ET day, so pivot sessions are unambiguous."""
    base = 1_700_000_000_000  # 2023-11-14T22:13:20Z, a Tuesday
    out = []
    price = 100.0
    for i in range(n):
        price += math.sin(i / 3) * 2 + 0.3
        open_ = price - 0.6
        out.append(
            {
                "ts": base + i * 86_400_000,
                "open": open_,
                "high": max(open_, price) + 1.1,
                "low": min(open_, price) - 0.9,
                "close": price,
                "volume": 5000 + (i % 11) * 400,
            }
        )
    return out


def rolling_mean(values: list[float | None], period: int) -> list[float | None]:
    out: list[float | None] = [None] * len(values)
    for i in range(period - 1, len(values)):
        window = values[i - period + 1 : i + 1]
        if any(v is None for v in window):
            continue
        out[i] = float(np.mean(window))
    return out


def rolling_extreme(values: list[float | None], period: int, pick: str) -> list[float | None]:
    out: list[float | None] = [None] * len(values)
    for i in range(period - 1, len(values)):
        window = values[i - period + 1 : i + 1]
        if any(v is None for v in window):
            continue
        out[i] = float(max(window) if pick == "max" else min(window))
    return out


def ema(values: list[float | None], period: int) -> list[float | None]:
    out: list[float | None] = [None] * len(values)
    k = 2 / (period + 1)
    prev = None
    seed = 0.0
    count = 0
    for i, v in enumerate(values):
        if v is None:
            out[i] = prev
            continue
        if prev is None:
            seed += v
            count += 1
            if count == period:
                prev = seed / period
                out[i] = prev
            continue
        prev = v * k + prev * (1 - k)
        out[i] = prev
    return out


def sma(values: list[float | None], period: int) -> list[float | None]:
    out: list[float | None] = [None] * len(values)
    total = 0.0
    count = 0
    for i, v in enumerate(values):
        if v is None:
            continue
        total += v
        count += 1
        if i >= period:
            old = values[i - period]
            if old is not None:
                total -= old
                count -= 1
        if i >= period - 1:
            out[i] = total / period
    return out


def true_range(candles: list[dict]) -> list[float]:
    out = []
    for i, c in enumerate(candles):
        if i == 0:
            out.append(c["high"] - c["low"])
        else:
            prev = candles[i - 1]["close"]
            out.append(max(c["high"] - c["low"], abs(c["high"] - prev), abs(c["low"] - prev)))
    return out


def rma(values: list[float | None], period: int) -> list[float | None]:
    out: list[float | None] = [None] * len(values)
    prev = None
    seed = 0.0
    count = 0
    for i, v in enumerate(values):
        if v is None:
            out[i] = prev
            continue
        if prev is None:
            seed += v
            count += 1
            if count == period:
                prev = seed / period
                out[i] = prev
            continue
        prev = (prev * (period - 1) + v) / period
        out[i] = prev
    return out


def stochastic(candles: list[dict], period=14, smooth=3, d_period=3) -> dict:
    hh = rolling_extreme([c["high"] for c in candles], period, "max")
    ll = rolling_extreme([c["low"] for c in candles], period, "min")
    raw = []
    for c, h, l in zip(candles, hh, ll):
        if h is None or l is None:
            raw.append(None)
        elif h == l:
            raw.append(50.0)
        else:
            raw.append((c["close"] - l) / (h - l) * 100)
    k = rolling_mean(raw, smooth)
    d = rolling_mean(k, d_period)
    return {"k": k, "d": d}


def adx(candles: list[dict], period=14) -> dict:
    n = len(candles)
    tr = true_range(candles)
    plus = [None] * n
    minus = [None] * n
    for i in range(1, n):
        up = candles[i]["high"] - candles[i - 1]["high"]
        down = candles[i - 1]["low"] - candles[i]["low"]
        plus[i] = up if (up > down and up > 0) else 0.0
        minus[i] = down if (down > up and down > 0) else 0.0

    def wilder(values: list[float | None], start: int) -> list[float | None]:
        out: list[float | None] = [None] * n
        seed = sum(values[start : start + period]) / period
        out[start + period - 1] = seed
        prev = seed
        for i in range(start + period, n):
            prev = (prev * (period - 1) + (values[i] or 0.0)) / period
            out[i] = prev
        return out

    tr_s = wilder(tr, 1)
    plus_s = wilder(plus, 1)
    minus_s = wilder(minus, 1)

    plus_di: list[float | None] = [None] * n
    minus_di: list[float | None] = [None] * n
    dx: list[float | None] = [None] * n
    for i in range(n):
        if not tr_s[i]:
            continue
        plus_di[i] = 100 * plus_s[i] / tr_s[i]
        minus_di[i] = 100 * minus_s[i] / tr_s[i]
        total = plus_di[i] + minus_di[i]
        if total != 0:
            dx[i] = 100 * abs(plus_di[i] - minus_di[i]) / total

    adx_line: list[float | None] = [None] * n
    first = next((i for i, v in enumerate(dx) if v is not None), None)
    if first is not None:
        end = first + period - 1
        if end < n and all(v is not None for v in dx[first : end + 1]):
            prev = sum(dx[first : end + 1]) / period
            adx_line[end] = prev
            for i in range(end + 1, n):
                if dx[i] is None:
                    continue
                prev = (prev * (period - 1) + dx[i]) / period
                adx_line[i] = prev
    return {"adx": adx_line, "plus": plus_di, "minus": minus_di}


def cci(candles: list[dict], period=20) -> list[float | None]:
    tp = [(c["high"] + c["low"] + c["close"]) / 3 for c in candles]
    mean = rolling_mean(tp, period)
    out: list[float | None] = [None] * len(candles)
    for i in range(period - 1, len(candles)):
        if mean[i] is None:
            continue
        dev = sum(abs(tp[j] - mean[i]) for j in range(i - period + 1, i + 1)) / period
        out[i] = 0.0 if dev == 0 else (tp[i] - mean[i]) / (0.015 * dev)
    return out


def williams_r(candles: list[dict], period=14) -> list[float | None]:
    hh = rolling_extreme([c["high"] for c in candles], period, "max")
    ll = rolling_extreme([c["low"] for c in candles], period, "min")
    out: list[float | None] = [None] * len(candles)
    for i, c in enumerate(candles):
        if hh[i] is None or ll[i] is None:
            continue
        span = hh[i] - ll[i]
        out[i] = -50.0 if span == 0 else -100 * (hh[i] - c["close"]) / span
    return out


def psar(candles: list[dict], step=0.02, max_step=0.2) -> list[float | None]:
    n = len(candles)
    out: list[float | None] = [None] * n
    if not n:
        return out
    up = candles[1]["close"] >= candles[0]["close"] if n > 1 else True
    sar = candles[0]["low"] if up else candles[0]["high"]
    ep = candles[0]["high"] if up else candles[0]["low"]
    af = step
    out[0] = sar
    for i in range(1, n):
        c = candles[i]
        nxt = sar + af * (ep - sar)
        if up:
            if i >= 2:
                nxt = min(nxt, candles[i - 1]["low"], candles[i - 2]["low"])
            else:
                nxt = min(nxt, candles[i - 1]["low"])
            if c["low"] < nxt:
                up = False
                nxt = ep
                ep = c["low"]
                af = step
            elif c["high"] > ep:
                ep = c["high"]
                af = min(max_step, af + step)
        else:
            if i >= 2:
                nxt = max(nxt, candles[i - 1]["high"], candles[i - 2]["high"])
            else:
                nxt = max(nxt, candles[i - 1]["high"])
            if c["high"] > nxt:
                up = True
                nxt = ep
                ep = c["high"]
                af = step
            elif c["low"] < ep:
                ep = c["low"]
                af = min(max_step, af + step)
        sar = nxt
        out[i] = sar
    return out


def atr_wilder(candles: list[dict], period=14) -> list[float | None]:
    return [None] + rma(true_range(candles)[1:], period)


def supertrend(candles: list[dict], period=10, mult=3) -> dict:
    n = len(candles)
    atr = atr_wilder(candles, period)
    upper: list[float | None] = [None] * n
    lower: list[float | None] = [None] * n
    line: list[float | None] = [None] * n
    direction: list[int | None] = [None] * n
    fu = fl = None
    trend = 1
    for i in range(n):
        if atr[i] is None:
            continue
        hl2 = (candles[i]["high"] + candles[i]["low"]) / 2
        bu = hl2 + mult * atr[i]
        bl = hl2 - mult * atr[i]
        fu = bu if (fu is None or bu < fu or candles[i - 1]["close"] > fu) else fu
        fl = bl if (fl is None or bl > fl or candles[i - 1]["close"] < fl) else fl
        if i > 0 and line[i - 1] is not None:
            if candles[i]["close"] > fu:
                trend = 1
            elif candles[i]["close"] < fl:
                trend = -1
        upper[i] = fu
        lower[i] = fl
        line[i] = fl if trend == 1 else fu
        direction[i] = trend
    return {
        "up": [v if (v is not None and direction[i] == 1) else None for i, v in enumerate(line)],
        "down": [v if (v is not None and direction[i] == -1) else None for i, v in enumerate(line)],
        "dir": direction,
    }


def ichimoku(candles: list[dict], conversion=9, base=26, span_b=52, shift=26) -> dict:
    n = len(candles)
    highs = [c["high"] for c in candles]
    lows = [c["low"] for c in candles]

    def mid(period: int) -> list[float | None]:
        hh = rolling_extreme(highs, period, "max")
        ll = rolling_extreme(lows, period, "min")
        return [None if h is None or l is None else (h + l) / 2 for h, l in zip(hh, ll)]

    tenkan = mid(conversion)
    kijun = mid(base)
    senkou_a = [None if a is None or b is None else (a + b) / 2 for a, b in zip(tenkan, kijun)]
    senkou_b = mid(span_b)

    def forward(values: list[float | None]) -> list[float | None]:
        out: list[float | None] = [None] * n
        for i, v in enumerate(values):
            if v is not None:
                out[min(n - 1, i + shift)] = v
        return out

    def backward(values: list[float | None]) -> list[float | None]:
        out: list[float | None] = [None] * n
        for i, v in enumerate(values):
            if i >= shift:
                out[i - shift] = v
        return out

    return {
        "tenkan": tenkan,
        "kijun": kijun,
        "senkouA": forward(senkou_a),
        "senkouB": forward(senkou_b),
        "chikou": backward([c["close"] for c in candles]),
    }


def obv(candles: list[dict]) -> list[float]:
    out = []
    total = 0.0
    for i, c in enumerate(candles):
        vol = c.get("volume") or 0
        if i > 0:
            delta = c["close"] - candles[i - 1]["close"]
            if delta > 0:
                total += vol
            elif delta < 0:
                total -= vol
        out.append(total)
    return out


def mfi(candles: list[dict], period=14) -> list[float | None]:
    tp = [(c["high"] + c["low"] + c["close"]) / 3 for c in candles]
    flow = [tp[i] * max(0, candles[i].get("volume") or 0) for i in range(len(candles))]
    out: list[float | None] = [None] * len(candles)
    for i in range(period, len(candles)):
        pos = neg = 0.0
        for j in range(i - period + 1, i + 1):
            if tp[j] > tp[j - 1]:
                pos += flow[j]
            elif tp[j] < tp[j - 1]:
                neg += flow[j]
        if pos + neg == 0:
            out[i] = 50.0
        elif neg == 0:
            out[i] = 100.0
        else:
            out[i] = 100 - 100 / (1 + pos / neg)
    return out


def keltner(candles: list[dict], period=20, atr_period=10, mult=2) -> dict:
    basis = ema([c["close"] for c in candles], period)
    atr = atr_wilder(candles, atr_period)
    return {
        "mid": basis,
        "upper": [None if b is None or a is None else b + mult * a for b, a in zip(basis, atr)],
        "lower": [None if b is None or a is None else b - mult * a for b, a in zip(basis, atr)],
    }


def donchian(candles: list[dict], period=20) -> dict:
    upper = rolling_extreme([c["high"] for c in candles], period, "max")
    lower = rolling_extreme([c["low"] for c in candles], period, "min")
    return {
        "upper": upper,
        "lower": lower,
        "mid": [None if u is None or l is None else (u + l) / 2 for u, l in zip(upper, lower)],
    }


def _et_day(ts: int) -> str:
    from datetime import datetime
    from zoneinfo import ZoneInfo

    return datetime.fromtimestamp(ts / 1000, ZoneInfo("America/New_York")).date().isoformat()


def pivots(candles: list[dict]) -> dict:
    n = len(candles)
    keys = ["p", "r1", "s1", "r2", "s2", "r3", "s3"]
    out: dict[str, list[float | None]] = {k: [None] * n for k in keys}
    day = None
    prev = None
    current = None
    levels = None
    for i, c in enumerate(candles):
        d = _et_day(c["ts"])
        if d != day:
            if current:
                prev = current
            current = {"high": c["high"], "low": c["low"], "close": c["close"]}
            day = d
            levels = None
            if prev:
                h, l, cl = prev["high"], prev["low"], prev["close"]
                p = (h + l + cl) / 3
                levels = {
                    "p": p,
                    "r1": 2 * p - l,
                    "s1": 2 * p - h,
                    "r2": p + (h - l),
                    "s2": p - (h - l),
                    "r3": h + 2 * (p - l),
                    "s3": l - 2 * (h - p),
                }
        else:
            current["high"] = max(current["high"], c["high"])
            current["low"] = min(current["low"], c["low"])
            current["close"] = c["close"]
        if levels:
            for k in keys:
                out[k][i] = levels[k]
    return out


def trim(values: list[float | None], keep: int = 60) -> list[float | None]:
    """Keep the tail that carries signal; leading nulls add no information."""
    return values[-keep:]


def main() -> None:
    candles = fixture()
    daily = daily_fixture()
    payload = {
        "fixture": {"n": len(candles), "start_ts": candles[0]["ts"], "step_ms": 60_000},
        "daily_fixture": {"n": len(daily), "start_ts": daily[0]["ts"], "step_ms": 86_400_000},
        "values": {
            "stoch": {k: trim(v) for k, v in stochastic(candles).items()},
            "adx": {k: trim(v) for k, v in adx(candles).items()},
            "cci": trim(cci(candles)),
            "wpr": trim(williams_r(candles)),
            "psar": trim(psar(candles)),
            "supertrend": {k: trim(v) for k, v in supertrend(candles).items()},
            "ichimoku": {k: trim(v) for k, v in ichimoku(candles).items()},
            "obv": trim(obv(candles)),
            "mfi": trim(mfi(candles)),
            "keltner": {k: trim(v) for k, v in keltner(candles).items()},
            "donchian": {k: trim(v) for k, v in donchian(candles).items()},
            "pivots": {k: trim(v) for k, v in pivots(daily).items()},
        },
    }
    print(json.dumps(payload, separators=(",", ":")))


if __name__ == "__main__":
    main()
