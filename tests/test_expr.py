"""Expression evaluator: series math, edge semantics, and the safety envelope.

The alert evaluator is the server's only judge of an indicator condition, so
these tests pin the formulas (against ``scripts/indicator_reference.py`` where
one exists), the false->true edge rule, and the cases that must be rejected
before a stored expression can run.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from app.models import Candle
from app.services.expr import (
    ExprError,
    condition_label,
    evaluate_condition,
    evaluate_series,
    parse,
    validate_expression,
)

BASE = datetime(2026, 1, 5, 14, 30, tzinfo=timezone.utc)


def bars(closes, *, spread: float = 1.0, volumes=None) -> list[Candle]:
    out = []
    for i, close in enumerate(closes):
        volume = 1_000.0 if volumes is None else float(volumes[i])
        out.append(
            Candle(
                symbol="TEST",
                provider="test",
                ts=BASE + timedelta(minutes=i),
                open=close - 0.2,
                high=close + spread / 2,
                low=close - spread / 2,
                close=close,
                volume=volume,
            )
        )
    return out


def test_sma_and_ema_match_the_independent_reference():
    from scripts.indicator_reference import ema as ref_ema
    from scripts.indicator_reference import sma as ref_sma

    closes = [100 + (i % 7) - (i % 3) for i in range(40)]
    candles = bars(closes)
    values = [float(c.close) for c in candles]

    # Put the indicator on the left so the probe exposes its latest value.
    sma = evaluate_condition("sma(close, 5) < close", candles)
    assert sma.bars == 40
    expected_sma = ref_sma(values, 5)[-1]
    assert sma.value == pytest.approx(expected_sma, rel=1e-12)

    ema = evaluate_condition("ema(close, 9) < close", candles)
    assert ema.value == pytest.approx(ref_ema(values, 9)[-1], rel=1e-12)


def test_rsi_is_100_when_every_bar_rises_and_0_when_every_bar_falls():
    rising = evaluate_condition("rsi(close, 14) > 70", bars([1.0 + i for i in range(20)]))
    assert rising.value == pytest.approx(100.0)
    assert rising.latest is True

    falling = evaluate_condition("rsi(close, 14) < 30", bars([40.0 - i for i in range(20)]))
    assert falling.value == pytest.approx(0.0)
    assert falling.latest is True


def test_rsi_defaults_to_close_when_given_only_a_period():
    with_close = evaluate_condition("rsi(close, 14) > 50", bars([10.0 + i for i in range(20)]))
    shorthand = evaluate_condition("rsi(14) > 50", bars([10.0 + i for i in range(20)]))
    assert shorthand.value == pytest.approx(with_close.value)


def test_highest_lowest_and_arithmetic():
    candles = bars([10, 12, 11, 15, 9, 14])
    result = evaluate_condition("close > highest(high, 3)", candles)
    assert result.latest is False  # 14 is not above the rolling high
    result = evaluate_condition("close < lowest(low, 3)", candles)
    assert result.latest is False
    result = evaluate_condition("sma(close, 3) < close", candles)
    assert result.value == pytest.approx((15 + 9 + 14) / 3)


def test_atr_uses_true_range_and_wilder_smoothing():
    candles = bars([100, 101, 102, 103, 104, 105], spread=2.0)
    result = evaluate_condition("atr(3) > 0", candles)
    assert result.value is not None and result.value > 1.5
    assert result.latest is True


def test_level_comparison_is_edge_triggered():
    # The last bar is the first one above 2.0, so it fires once.
    result = evaluate_condition("close > 2", bars([1, 1, 3]))
    assert (result.previous, result.latest, result.fires) == (False, True, True)

    # Still above: no second edge.
    result = evaluate_condition("close > 2", bars([1, 3, 4]))
    assert (result.previous, result.latest, result.fires) == (True, True, False)


def test_cross_above_needs_the_threshold_between_the_two_bars():
    result = evaluate_condition("cross_above(close, 2)", bars([1, 3]))
    assert result.fires is True
    # Jumped from above to further above: no crossing.
    assert evaluate_condition("cross_above(close, 2)", bars([3, 4])).fires is False
    # Bar one has no predecessor, so it can never be a crossing.
    assert evaluate_condition("cross_above(close, 2)", bars([3])).fires is False
    assert evaluate_condition("cross_below(close, 2)", bars([3, 1])).fires is True


def test_indicator_cross_uses_the_indicator_series():
    # Price dips under SMA(2) and then pops back above it.
    candles = bars([3, 2, 4])
    result = evaluate_condition("close > sma(close, 2)", candles)
    assert (result.previous, result.latest, result.fires) == (False, True, True)


def test_and_or_not_combine_comparisons():
    candles = bars([1, 2, 6])
    combined = evaluate_condition("close > 5 and volume > 500", candles)
    assert combined.latest is True
    combined = evaluate_condition("close > 5 or volume > 5000", candles)
    assert combined.latest is True
    combined = evaluate_condition("not (close > 5)", candles)
    assert combined.latest is False
    with pytest.raises(ExprError, match="needs two comparisons"):
        evaluate_condition("close and volume", candles)


def test_division_by_zero_yields_none_instead_of_raising():
    result = evaluate_condition("close / 0 > 1", bars([1, 2, 3]))
    assert result.latest is None and result.fires is False


def test_new_entry_on_the_latest_bar_does_not_invent_a_crossing():
    # An indicator needs warm-up; until it exists the comparison is None.
    result = evaluate_condition("close > sma(close, 50)", bars([1, 2, 3]))
    assert result.latest is None and result.fires is False


@pytest.mark.parametrize(
    "source",
    [
        "",
        "   ",
        "close >",
        "close >> 2",
        "(close > 1",
        "close > 1 and",
        "unknown_series > 1",
        "supertrend(14) > 1",
        "sma(close) > 1",
        "sma(close, 0) > 1",
        "sma(close, 1.5) > 1",
        "sma(close, 5000) > 1",
        "close > 1 > 0",
        "close + 1",
        "1 + 2",
        "close > 1 and 2",
    ],
)
def test_invalid_expressions_are_rejected(source):
    with pytest.raises(ExprError):
        validate_expression(source)


def test_expression_length_is_bounded():
    source = "close > 1" + " and close > 1" * 200
    assert len(source) > 2000
    with pytest.raises(ExprError, match="longer than"):
        validate_expression(source)


def test_deep_nesting_is_bounded():
    source = "(" * 30 + "close > 1" + ")" * 30
    with pytest.raises(ExprError, match="nested too deeply"):
        validate_expression(source)


def test_deep_function_nesting_is_bounded_without_recursion_error():
    source = "abs(" * 350 + "close" + ")" * 350
    assert len(source) < 2000
    with pytest.raises(ExprError, match="nested too deeply"):
        validate_expression(source)


def test_valid_expressions_pass_validation():
    for source in [
        "close > sma(close, 20)",
        "rsi(close, 14) < 30",
        "cross_above(close, ema(close, 50))",
        "close > 100 and rsi(14) < 70",
        "atr(14) > 1.5",
        "volume > sma(volume, 20) * 2",
        "close > bb_upper(close, 20, 2) and roc(close, 10) > 0",
        "change(wma(close, 5), 2) < sum(stdev(close, 10), 1)",
        "hl2 > ohlc4",
        "close > 1 or (volume > 100 and not (close > 2))",
    ]:
        validate_expression(source)


def test_parse_returns_a_tree_and_labels_never_raise():
    assert parse("close > 1")[0] == "cmp"
    assert condition_label("close > 1") == "close > 1"
    assert condition_label("close >") == "close >"


def test_wma_weights_the_newest_bar_most():
    # closes 1..5, period 3 at the last bar: (3*1 + 4*2 + 5*3) / 6 = 26/6
    result = evaluate_condition("wma(close, 3) < close", bars([1, 2, 3, 4, 5]))
    assert result.value == pytest.approx((3 * 1 + 4 * 2 + 5 * 3) / 6)


def test_stdev_and_sum_and_change_and_roc():
    candles = bars([10, 12, 14, 16], volumes=[100, 200, 300, 400])
    stdev = evaluate_condition("stdev(close, 4) > 0", candles)
    assert stdev.value == pytest.approx(((3 ** 2 + 1 + 1 + 3 ** 2) / 4) ** 0.5)
    total = evaluate_condition("sum(volume, 3) > 0", candles)
    assert total.value == pytest.approx(900.0)
    change = evaluate_condition("change(close, 2) > 0", candles)
    assert change.value == pytest.approx(4.0)
    roc = evaluate_condition("roc(close, 2) > 0", candles)
    assert roc.value == pytest.approx((16 - 12) / 12 * 100)


def test_bollinger_bands_use_sma_plus_minus_multiplier_stdev():
    candles = bars([10, 12, 14, 16])
    mean = 13.0
    sd = ((9 + 1 + 1 + 9) / 4) ** 0.5
    upper = evaluate_condition("bb_upper(close, 4, 2) > 0", candles)
    lower = evaluate_condition("bb_lower(close, 4, 2) > 0", candles)
    assert upper.value == pytest.approx(mean + 2 * sd)
    assert lower.value == pytest.approx(mean - 2 * sd)


def test_new_functions_reject_bad_arguments():
    for source in [
        "wma(close) > 0",
        "stdev(close, 0) > 0",
        "sum(close) > 0",
        "change(close) > 0",
        "roc(close, 0) > 0",
        "bb_upper(close, 20) > 0",
        "bb_upper(close, 20, 0) > 0",
        "bb_lower(close, 20, close) > 0",
    ]:
        with pytest.raises(ExprError):
            validate_expression(source)


def test_scripts_assign_series_and_match_the_inline_form():
    candles = bars([10, 11, 12, 11, 13, 14, 13, 15])
    script = "fast = sma(close, 2)\nslow = sma(close, 4)\ncross_above(fast, slow)"
    inline = "cross_above(sma(close, 2), sma(close, 4))"
    result = evaluate_condition(script, candles)
    direct = evaluate_condition(inline, candles)
    assert (result.latest, result.fires) == (direct.latest, direct.fires)
    assert evaluate_series(script, candles) == evaluate_series(inline, candles)


def test_script_comments_semicolons_and_boolean_variables():
    candles = bars([1, 2, 6])
    source = "// rising close\n# up = close > 5; volume > 100\nup = close > 5\nup and volume > 100"
    result = evaluate_condition(source, candles)
    assert result.latest is True
    assert result.fires is True
    inline = "up = close > 5; up and volume > 100"
    assert evaluate_condition(inline, candles).latest is True


def test_script_validation_rejects_bad_programs():
    for source in [
        "x = close",
        "x = \nclose > 0",
        "close = 1 > 0",
        "sma = 1\nclose > 0",
        "and = 1\nclose > 0",
        "x = 1\nx = 2\nclose > x",
        "x = close > 0\nx > 0",
        "close > 0; close > 1",
    ]:
        with pytest.raises(ExprError):
            validate_expression(source)


def test_script_statement_and_variable_bounds():
    many = "\n".join(f"v{i} = close + {i}" for i in range(30)) + "\nclose > 0"
    with pytest.raises(ExprError, match="more than"):
        validate_expression(many)
    variables = "\n".join(f"v{i} = close" for i in range(20)) + "\nclose > 0"
    with pytest.raises(ExprError, match="more than"):
        validate_expression(variables)


def test_conditional_if_and_nz_fill_unknowns():
    candles = bars([10, 20, 30])
    chosen = evaluate_condition("if(close > 15, close, 0) > 25", candles)
    assert chosen.latest is True
    filled = evaluate_condition("nz(sma(close, 5), 1) > 0", candles)
    assert filled.latest is True and filled.value == pytest.approx(1.0)
    default_zero = evaluate_condition("nz(sma(close, 5)) > 0", candles)
    assert default_zero.latest is False


def test_math_helpers_and_their_unknown_cases():
    candles = bars([4, 9, 16])
    assert evaluate_condition("sqrt(close) > 3", candles).value == pytest.approx(4.0)
    assert evaluate_condition("pow(close, 2) > 200", candles).value == pytest.approx(256.0)
    assert evaluate_condition("floor(close / 2) > 7", candles).value == pytest.approx(8.0)
    assert evaluate_condition("ceil(close / 2) > 7", candles).value == pytest.approx(8.0)
    assert evaluate_condition("round(close / 2) > 7", candles).value == pytest.approx(8.0)
    assert evaluate_condition("sign(close - 9) < 0", candles).value == pytest.approx(1.0)
    assert evaluate_condition("sqrt(0 - close) > 0", candles).latest is None
    assert evaluate_condition("pow(0 - close, 0.5) > 0", candles).latest is None


def test_script_and_math_functions_reject_bad_arguments():
    for source in [
        "if(close, close, 0) > 0",
        "if(close > 0, close) > 0",
        "nz() > 0",
        "nz(close, 1, 2) > 0",
        "pow(close) > 0",
        "sqrt(close, 2) > 0",
        "round() > 0",
    ]:
        with pytest.raises(ExprError):
            validate_expression(source)
