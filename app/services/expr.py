"""Small, safe expression language over OHLCV series.

Phase 6 uses this to evaluate indicator alerts on the server, so the browser
never has to be open. Phase 8 will share the same grammar with the screener
and the backtester.

This is deliberately **not** ``eval()``. A hand-written tokenizer plus a
recursive-descent parser admit only:

* series names: ``open high low close volume hl2 hlc3 ohlc4``
* functions: ``sma ema rsi atr highest lowest abs min max cross_above cross_below``
* arithmetic: ``+ - * /``
* comparisons: ``> < >= <= == !=``
* booleans: ``and or not``

Everything in that list is a pure function of the bars passed in, so a stored
expression cannot reach files, network or Python objects. Length, nesting depth
and periods are bounded for the same reason.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Iterable, Sequence

MAX_EXPRESSION_LENGTH = 400
MAX_DEPTH = 24
MAX_PERIOD = 1000
SERIES_NAMES = ("open", "high", "low", "close", "volume", "hl2", "hlc3", "ohlc4")
FUNCTIONS = (
    "sma", "ema", "rsi", "atr", "highest", "lowest",
    "abs", "min", "max", "cross_above", "cross_below",
)

_OPERATORS = (">=", "<=", "==", "!=", ">", "<", "+", "-", "*", "/", "(", ")", ",")


class ExprError(ValueError):
    """Raised for any invalid expression: syntax, name, arity or type."""


@dataclass(frozen=True)
class ConditionResult:
    """Outcome of evaluating one expression over the latest closed bar."""

    expression: str
    bars: int
    latest: bool | None
    previous: bool | None
    fires: bool
    value: float | None
    close: float | None
    bar_ts: datetime | None


# --------------------------------------------------------------------- tokenizer
def _tokenize(source: str) -> list[tuple[str, Any]]:
    tokens: list[tuple[str, Any]] = []
    i, n = 0, len(source)
    while i < n:
        ch = source[i]
        if ch.isspace():
            i += 1
            continue
        if ch.isdigit() or (ch == "." and i + 1 < n and source[i + 1].isdigit()):
            j = i
            seen_dot = False
            while j < n and (source[j].isdigit() or source[j] == "."):
                if source[j] == ".":
                    if seen_dot:
                        break
                    seen_dot = True
                j += 1
            try:
                tokens.append(("num", float(source[i:j])))
            except ValueError as exc:  # pragma: no cover - guarded by the loop
                raise ExprError(f"bad number {source[i:j]!r}") from exc
            i = j
            continue
        if ch.isalpha() or ch == "_":
            j = i
            while j < n and (source[j].isalnum() or source[j] == "_"):
                j += 1
            tokens.append(("name", source[i:j].lower()))
            i = j
            continue
        for op in _OPERATORS:
            if source.startswith(op, i):
                tokens.append(("op", op))
                i += len(op)
                break
        else:
            raise ExprError(f"unexpected character {ch!r}")
    tokens.append(("end", ""))
    return tokens


# ------------------------------------------------------------------------ parser
class _Parser:
    def __init__(self, source: str):
        if not source or not source.strip():
            raise ExprError("expression is empty")
        if len(source) > MAX_EXPRESSION_LENGTH:
            raise ExprError(f"expression is longer than {MAX_EXPRESSION_LENGTH} characters")
        self.source = source
        self.tokens = _tokenize(source)
        self.pos = 0
        self.depth = 0

    # -- token helpers
    def peek(self) -> tuple[str, Any]:
        return self.tokens[self.pos]

    def take(self) -> tuple[str, Any]:
        token = self.tokens[self.pos]
        self.pos += 1
        return token

    def accept_op(self, *ops: str) -> str | None:
        kind, value = self.peek()
        if kind == "op" and value in ops:
            self.pos += 1
            return value
        return None

    def accept_name(self, *names: str) -> str | None:
        kind, value = self.peek()
        if kind == "name" and value in names:
            self.pos += 1
            return value
        return None

    def expect_op(self, op: str) -> None:
        kind, value = self.take()
        if kind != "op" or value != op:
            raise ExprError(f"expected {op!r}")

    # -- grammar
    def parse(self) -> tuple:
        node = self._or()
        kind, value = self.peek()
        if kind != "end":
            raise ExprError(f"unexpected {value!r}")
        return node

    def _enter(self) -> None:
        self.depth += 1
        if self.depth > MAX_DEPTH:
            raise ExprError("expression is nested too deeply")

    def _leave(self) -> None:
        self.depth -= 1

    def _or(self) -> tuple:
        node = self._and()
        while self.accept_name("or"):
            node = ("or", node, self._and())
        return node

    def _and(self) -> tuple:
        node = self._not()
        while self.accept_name("and"):
            node = ("and", node, self._not())
        return node

    def _not(self) -> tuple:
        if self.accept_name("not"):
            self._enter()
            try:
                return ("not", self._not())
            finally:
                self._leave()
        return self._comparison()

    def _comparison(self) -> tuple:
        node = self._additive()
        op = self.accept_op(">", "<", ">=", "<=", "==", "!=")
        if op:
            return ("cmp", op, node, self._additive())
        return node

    def _additive(self) -> tuple:
        node = self._term()
        while True:
            op = self.accept_op("+", "-")
            if not op:
                return node
            node = ("bin", op, node, self._term())

    def _term(self) -> tuple:
        node = self._unary()
        while True:
            op = self.accept_op("*", "/")
            if not op:
                return node
            node = ("bin", op, node, self._unary())

    def _unary(self) -> tuple:
        if self.accept_op("-"):
            self._enter()
            try:
                return ("neg", self._unary())
            finally:
                self._leave()
        return self._primary()

    def _primary(self) -> tuple:
        kind, value = self.take()
        if kind == "num":
            return ("num", float(value))
        if kind == "op" and value == "(":
            self._enter()
            try:
                node = self._or()
            finally:
                self._leave()
            self.expect_op(")")
            return node
        if kind == "name":
            if value in ("and", "or", "not"):
                raise ExprError(f"{value!r} is a keyword, not a value")
            if self.accept_op("("):
                args: list[tuple] = []
                if not self.accept_op(")"):
                    args.append(self._or())
                    while self.accept_op(","):
                        args.append(self._or())
                    self.expect_op(")")
                return ("call", value, args)
            return ("series", value)
        raise ExprError(f"unexpected {value!r}")


def parse(source: str) -> tuple:
    return _Parser(source).parse()


# --------------------------------------------------------------------- evaluator
def _value(bar: Any, name: str) -> float:
    raw = getattr(bar, name, None)
    if raw is None and isinstance(bar, dict):
        raw = bar.get(name)
    if raw is None:
        return 0.0
    return float(raw)


class _Context:
    def __init__(self, candles: Sequence[Any]):
        self.candles = candles
        self.n = len(candles)
        self._cache: dict[str, list[float | None]] = {}

    def field(self, name: str) -> list[float | None]:
        if name in self._cache:
            return self._cache[name]
        bars = self.candles
        if name in ("open", "high", "low", "close", "volume"):
            values = [_value(bar, name) for bar in bars]
        elif name == "hl2":
            values = [(_value(b, "high") + _value(b, "low")) / 2 for b in bars]
        elif name == "hlc3":
            values = [(_value(b, "high") + _value(b, "low") + _value(b, "close")) / 3 for b in bars]
        elif name == "ohlc4":
            values = [
                (_value(b, "open") + _value(b, "high") + _value(b, "low") + _value(b, "close")) / 4
                for b in bars
            ]
        else:
            raise ExprError(f"unknown series {name!r}; use one of {', '.join(SERIES_NAMES)}")
        self._cache[name] = values
        return values


def _same_length(left: list, right: list, n: int) -> None:
    if len(left) != n or len(right) != n:  # pragma: no cover - internal invariant
        raise ExprError("series length mismatch")


def _numeric(kind: str, values: list, label: str) -> list:
    if kind != "num":
        raise ExprError(f"{label} needs a numeric series, not a boolean comparison")
    return values


def _period(kind: str, values: list, label: str) -> int:
    series = _numeric(kind, values, label)
    known = [v for v in series if v is not None]
    if not known:
        raise ExprError(f"{label} needs a constant period")
    first = known[0]
    if any(abs(v - first) > 1e-9 for v in known):
        raise ExprError(f"{label} must be a constant")
    if abs(first - round(first)) > 1e-9:
        raise ExprError(f"{label} must be a whole number")
    period = int(round(first))
    if not 1 <= period <= MAX_PERIOD:
        raise ExprError(f"{label} must be between 1 and {MAX_PERIOD}")
    return period


def _rolling_mean(values: list[float | None], period: int) -> list[float | None]:
    n = len(values)
    out: list[float | None] = [None] * n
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
        if i >= period - 1 and count == period:
            out[i] = total / period
    return out


def _ema(values: list[float | None], period: int) -> list[float | None]:
    n = len(values)
    out: list[float | None] = [None] * n
    k = 2.0 / (period + 1)
    prev: float | None = None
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


def _rma(values: list[float | None], period: int) -> list[float | None]:
    n = len(values)
    out: list[float | None] = [None] * n
    prev: float | None = None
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


def _rsi(values: list[float | None], period: int) -> list[float | None]:
    """Wilder RSI, matching ``app/web/js/indicators.js`` exactly."""
    n = len(values)
    out: list[float | None] = [None] * n
    clean = [v for v in values]
    if n < period + 1 or any(v is None for v in clean):
        return out
    gain = 0.0
    loss = 0.0
    for i in range(1, period + 1):
        delta = clean[i] - clean[i - 1]
        if delta >= 0:
            gain += delta
        else:
            loss -= delta
    avg_gain = gain / period
    avg_loss = loss / period
    out[period] = 100.0 if avg_loss == 0 else 100.0 - 100.0 / (1 + avg_gain / avg_loss)
    for i in range(period + 1, n):
        delta = clean[i] - clean[i - 1]
        gain = delta if delta > 0 else 0.0
        loss = -delta if delta < 0 else 0.0
        avg_gain = (avg_gain * (period - 1) + gain) / period
        avg_loss = (avg_loss * (period - 1) + loss) / period
        out[i] = 100.0 if avg_loss == 0 else 100.0 - 100.0 / (1 + avg_gain / avg_loss)
    return out


def _true_range(candles: Sequence[Any]) -> list[float | None]:
    out: list[float | None] = []
    for i, bar in enumerate(candles):
        high = _value(bar, "high")
        low = _value(bar, "low")
        if i == 0:
            out.append(high - low)
            continue
        prev_close = _value(candles[i - 1], "close")
        out.append(max(high - low, abs(high - prev_close), abs(low - prev_close)))
    return out


def _atr(candles: Sequence[Any], period: int) -> list[float | None]:
    if not candles:
        return []
    return [None, *_rma(_true_range(candles)[1:], period)]


def _rolling_extreme(
    values: list[float | None], period: int, *, hi: bool
) -> list[float | None]:
    n = len(values)
    out: list[float | None] = [None] * n
    for i in range(period - 1, n):
        window = values[i - period + 1 : i + 1]
        if any(v is None for v in window):
            continue
        out[i] = max(window) if hi else min(window)  # type: ignore[arg-type]
    return out


def _binary(kind: str, op: str, left: list, right: list, n: int) -> list:
    if kind == "bool":
        out: list[bool | None] = [None] * n
        for i in range(n):
            a, b = left[i], right[i]
            if a is None or b is None:
                continue
            out[i] = (a and b) if op == "and" else (a or b)
        return out
    out_num: list[float | None] = [None] * n
    for i in range(n):
        a, b = left[i], right[i]
        if a is None or b is None:
            continue
        if op == "+":
            out_num[i] = a + b
        elif op == "-":
            out_num[i] = a - b
        elif op == "*":
            out_num[i] = a * b
        elif op == "/":
            out_num[i] = None if b == 0 else a / b
        else:  # pragma: no cover - parser only emits the four above
            raise ExprError(f"unknown operator {op!r}")
    return out_num


_COMPARE = {
    ">": lambda a, b: a > b,
    "<": lambda a, b: a < b,
    ">=": lambda a, b: a >= b,
    "<=": lambda a, b: a <= b,
    "==": lambda a, b: a == b,
    "!=": lambda a, b: a != b,
}


def _compare(op: str, left: list, right: list, n: int) -> list[bool | None]:
    fn = _COMPARE[op]
    out: list[bool | None] = [None] * n
    for i in range(n):
        a, b = left[i], right[i]
        if a is None or b is None:
            continue
        out[i] = bool(fn(a, b))
    return out


def _cross(left: list, right: list, n: int, *, up: bool) -> list[bool | None]:
    out: list[bool | None] = [None] * n
    for i in range(1, n):
        a0, b0, a1, b1 = left[i - 1], right[i - 1], left[i], right[i]
        if a0 is None or b0 is None or a1 is None or b1 is None:
            continue
        out[i] = (a0 <= b0 and a1 > b1) if up else (a0 >= b0 and a1 < b1)
    return out


def _eval(node: tuple, ctx: _Context) -> tuple[str, list]:
    tag = node[0]
    n = ctx.n
    if tag == "num":
        return "num", [node[1]] * n
    if tag == "series":
        return "num", ctx.field(node[1])
    if tag == "neg":
        kind, values = _eval(node[1], ctx)
        return "num", [None if v is None else -v for v in _numeric(kind, values, "negation")]
    if tag == "bin":
        kind_l, left = _eval(node[2], ctx)
        kind_r, right = _eval(node[3], ctx)
        _same_length(left, right, n)
        return "num", _binary("num", node[1], _numeric(kind_l, left, node[1]), _numeric(kind_r, right, node[1]), n)
    if tag == "cmp":
        kind_l, left = _eval(node[2], ctx)
        kind_r, right = _eval(node[3], ctx)
        _same_length(left, right, n)
        return "bool", _compare(node[1], _numeric(kind_l, left, node[1]), _numeric(kind_r, right, node[1]), n)
    if tag in ("and", "or"):
        kind_l, left = _eval(node[1], ctx)
        kind_r, right = _eval(node[2], ctx)
        _same_length(left, right, n)
        if kind_l != "bool" or kind_r != "bool":
            raise ExprError(f"{tag} needs two comparisons")
        return "bool", _binary("bool", tag, left, right, n)
    if tag == "not":
        kind, values = _eval(node[1], ctx)
        if kind != "bool":
            raise ExprError("not needs a comparison")
        return "bool", [None if v is None else not v for v in values]
    if tag == "call":
        return _call(node[1], node[2], ctx)
    raise ExprError(f"unknown node {tag!r}")  # pragma: no cover


def _call(name: str, arg_nodes: list[tuple], ctx: _Context) -> tuple[str, list]:
    if name not in FUNCTIONS:
        raise ExprError(f"unknown function {name!r}; use one of {', '.join(FUNCTIONS)}")
    n = ctx.n
    args = [_eval(arg, ctx) for arg in arg_nodes]

    if name in ("sma", "ema", "highest", "lowest", "rsi"):
        if name == "rsi" and len(args) == 1:
            source = ("num", ctx.field("close"))
            period = _period(args[0][0], args[0][1], "rsi period")
        elif len(args) == 2:
            source = args[0]
            period = _period(args[1][0], args[1][1], f"{name} period")
        else:
            raise ExprError(f"{name} takes (series, period)" + (" or (period)" if name == "rsi" else ""))
        values = _numeric(source[0], source[1], name)
        if name == "sma":
            return "num", _rolling_mean(values, period)
        if name == "ema":
            return "num", _ema(values, period)
        if name == "rsi":
            return "num", _rsi(values, period)
        return "num", _rolling_extreme(values, period, hi=name == "highest")

    if name == "atr":
        if len(args) != 1:
            raise ExprError("atr takes (period)")
        period = _period(args[0][0], args[0][1], "atr period")
        return "num", _atr(ctx.candles, period)

    if name in ("abs", "min", "max"):
        expected = 1 if name == "abs" else 2
        if len(args) != expected:
            raise ExprError(f"{name} takes {expected} numeric argument(s)")
        values = [_numeric(kind, vals, name) for kind, vals in args]
        if name == "abs":
            return "num", [None if v is None else abs(v) for v in values[0]]
        left, right = values
        out: list[float | None] = [None] * n
        for i in range(n):
            a, b = left[i], right[i]
            if a is None or b is None:
                continue
            out[i] = min(a, b) if name == "min" else max(a, b)
        return "num", out

    if name in ("cross_above", "cross_below"):
        if len(args) != 2:
            raise ExprError(f"{name} takes (series, series)")
        left = _numeric(args[0][0], args[0][1], name)
        right = _numeric(args[1][0], args[1][1], name)
        return "bool", _cross(left, right, n, up=name == "cross_above")

    raise ExprError(f"unknown function {name!r}")  # pragma: no cover


def _probe(node: tuple) -> tuple | None:
    """First comparison operand, used to show the value that triggered."""
    tag = node[0]
    if tag == "cmp":
        return node[2]
    if tag in ("and", "or"):
        return _probe(node[1]) or _probe(node[2])
    if tag == "not":
        return _probe(node[1])
    if tag == "call" and node[1] in ("cross_above", "cross_below") and node[2]:
        return node[2][0]
    return None


def evaluate_series(expression: str, candles: Sequence[Any]) -> list[bool | None]:
    """Evaluate a boolean expression on every bar.

    ``None`` marks "not known yet" (indicator warm-up, division by zero) and
    stays distinct from ``False``, so callers can choose to skip those bars.
    This is the shared primitive behind alerts, the screener and the backtester.
    """
    if not candles:
        raise ExprError("no bars to evaluate")
    tree = parse(expression)
    kind, values = _eval(tree, _Context(candles))
    if kind != "bool":
        raise ExprError(
            "expression must be a comparison, cross_above/cross_below, or a combination of them"
        )
    return [None if value is None else bool(value) for value in values]


def evaluate_condition(expression: str, candles: Sequence[Any]) -> ConditionResult:
    """Evaluate ``expression`` and report whether it became true on the last bar.

    ``fires`` is the edge: true on the latest bar and not true on the one
    before. That makes ``close > sma(close, 20)`` fire once when the price
    crosses up, exactly like the broker-style crossing alert it replaces.
    """
    tree = parse(expression)
    ctx = _Context(candles)
    kind, values = _eval(tree, ctx)
    if kind != "bool":
        raise ExprError("expression must be a comparison, cross_above/cross_below, or a combination of them")
    if not values:  # pragma: no cover - guarded by callers
        raise ExprError("no bars to evaluate")

    latest = None if values[-1] is None else bool(values[-1])
    previous = None
    if len(values) > 1:
        previous = None if values[-2] is None else bool(values[-2])
    fires = bool(latest) and not bool(previous)

    probe = _probe(tree)
    value = None
    if probe is not None:
        value_kind, series = _eval(probe, ctx)
        if value_kind == "num" and series:
            raw = series[-1]
            value = None if raw is None else float(raw)

    last = candles[-1]
    close = _value(last, "close")
    bar_ts = getattr(last, "ts", None)
    if bar_ts is None and isinstance(last, dict):
        bar_ts = last.get("ts")
    return ConditionResult(
        expression=expression,
        bars=len(candles),
        latest=latest,
        previous=previous,
        fires=fires,
        value=value,
        close=close,
        bar_ts=bar_ts if isinstance(bar_ts, datetime) else None,
    )


def validate_expression(expression: str) -> None:
    """Parse and type-check without touching real history.

    A synthetic three-bar series is enough to catch unknown names, wrong
    arity, boolean/number mix-ups and non-constant periods.
    """
    from app.models import Candle
    from datetime import timedelta, timezone

    base = datetime(2026, 1, 1, tzinfo=timezone.utc)
    bars = [
        Candle(
            symbol="TEST", provider="test", ts=base + timedelta(minutes=i),
            open=100.0 + i, high=101.0 + i, low=99.0 + i, close=100.5 + i, volume=1_000.0,
        )
        for i in range(3)
    ]
    tree = parse(expression)
    kind, _ = _eval(tree, _Context(bars))
    if kind != "bool":
        raise ExprError("expression must be a comparison, cross_above/cross_below, or a combination of them")


def condition_label(expression: str) -> str:
    """Readable one-liner for the alert manager (never raises)."""
    try:
        parse(expression)
    except ExprError:
        return expression[:120]
    return expression


__all__ = [
    "ConditionResult",
    "ExprError",
    "FUNCTIONS",
    "SERIES_NAMES",
    "condition_label",
    "evaluate_condition",
    "evaluate_series",
    "parse",
    "validate_expression",
]
