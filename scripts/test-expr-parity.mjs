/**
 * Phase 8 acceptance: the browser expression language matches the Python one.
 * Run: node --test scripts/test-expr-parity.mjs
 *
 * The server remains authoritative. This test feeds identical bars and rules to
 * `app/web/js/expr.js` and `app/services/expr.py` and requires three things:
 *   - the same true/false/null on every bar of a boolean rule,
 *   - the same numeric value on every bar, to 1e-9 relative (a boolean result
 *     alone would hide drift that never happens to cross a threshold),
 *   - the same accept/reject decision on a list of malformed rules.
 */

import test from 'node:test';
import assert from 'node:assert/strict';
import { execFileSync } from 'node:child_process';
import { fileURLToPath } from 'node:url';
import { dirname, join } from 'node:path';

import {
  EXPRESSION_DOCS,
  FUNCTIONS,
  SERIES_NAMES,
  evaluateRaw,
  evaluateSeries,
  ruleError,
  validateExpression,
} from '../app/web/js/expr.js';

const ROOT = join(dirname(fileURLToPath(import.meta.url)), '..');
const PYTHON = join(ROOT, '.venv/bin/python');

/* Deterministic LCG: the same bars every run, and the same bars in Python. */
function seeded(seed) {
  let state = seed >>> 0;
  return () => {
    state = (Math.imul(state, 1664525) + 1013904223) >>> 0;
    return state / 4294967296;
  };
}

function makeBars() {
  const rand = seeded(42);
  const bars = [];
  let price = 100;
  for (let i = 0; i < 80; i += 1) {
    const open = price;
    const close = Math.max(1, open + (rand() - 0.48) * 2);
    const high = Math.max(open, close) + rand();
    const low = Math.max(0.5, Math.min(open, close) - rand());
    bars.push({
      open: Number(open.toFixed(6)),
      high: Number(high.toFixed(6)),
      low: Number(low.toFixed(6)),
      close: Number(close.toFixed(6)),
      volume: 900 + Math.round(rand() * 600),
    });
    price = close;
  }
  return bars;
}

const BARS = makeBars();
const FLAT = Array.from({ length: 40 }, () => ({
  open: 100, high: 101, low: 99, close: 100, volume: 1000,
}));
const RISE = Array.from({ length: 40 }, (_, i) => ({
  open: 100 + i, high: 101 + i, low: 99 + i, close: 100 + i, volume: 1000,
}));
const FALL = Array.from({ length: 40 }, (_, i) => ({
  open: 200 - i, high: 201 - i, low: 199 - i, close: 200 - i, volume: 1000,
}));

const EXPRESSIONS = [
  'close > open',
  'high >= low',
  'close < sma(close, 5)',
  'sma(close, 5) > ema(close, 5)',
  'ema(close, 9) > sma(close, 9)',
  'rsi(close, 14) < 30',
  'rsi(14) > 70',
  'rsi(close, 200) > 50',
  'atr(14) > 1',
  'atr(14) > close * 0.01',
  'close > highest(close, 10)',
  'close < lowest(low, 10)',
  'highest(high, 3) >= close',
  'abs(close - open) > 0.5',
  'min(close, open) < max(close, open)',
  'cross_above(close, sma(close, 10))',
  'cross_below(close, ema(close, 9))',
  'cross_above(close, 0)',
  'not (close > open)',
  'close > open and volume > sma(volume, 5)',
  'close > open or close < open',
  '(close - open) / open > 0.01',
  'close / 0 > 1',
  'close > sma(close, 2 + 3)',
  'close > sma(close, 5 * 1)',
  '-close < -open',
  'close > 0',
  'hl2 > hlc3',
  'ohlc4 > close',
  'close > sma(close, 1000)',
  'not (close > 0 and volume > 0)',
  'sma(close, 5) - sma(close, 10) > 0',
  'atr(1) > 0',
  'highest(close, 1) >= close',
  'lowest(close, 1) <= close',
  'close > wma(close, 5)',
  'stdev(close, 10) > 0',
  'sum(volume, 5) > 0',
  'change(close, 3) > 0',
  'roc(close, 5) > 0',
  'close > bb_upper(close, 10, 2)',
  'close < bb_lower(close, 10, 2)',
  'if(close > open, close, open) > open',
  'nz(close / 0, close) > 0',
  'pow(close, 2) > 0',
  'sqrt(abs(close - open)) > 0',
  'round(close) >= floor(close)',
  'ceil(close) >= floor(close)',
  'sign(close - open) >= -1',
  'fast = sma(close, 5)\nslow = sma(close, 10)\ncross_above(fast, slow)',
  'up = close > open\nup and volume > 0',
  '// comment line\nzone = if(close > open, high, low)\nclose >= nz(zone, close)',
  'a = close - open; b = abs(a)\nb > 0',
];

/* Numeric rules compared value-by-value. Booleans cannot prove this: drift in a
 * moving average only shows up when a comparison happens to flip. */
const NUMERIC_EXPRESSIONS = [
  'close',
  'open',
  'volume',
  'hl2',
  'hlc3',
  'ohlc4',
  'sma(close, 5)',
  'sma(close, 1000)',
  'ema(close, 9)',
  'rsi(close, 14)',
  'rsi(14)',
  'atr(14)',
  'atr(1)',
  'highest(high, 10)',
  'lowest(low, 7)',
  'abs(close - open)',
  'min(close, open)',
  'max(close, open)',
  'close / 0',
  '-close',
  'sma(close, 2 + 3)',
  'close - sma(close, 5)',
  'atr(14) / close',
  'hl2 - hlc3',
  'ohlc4 - close',
  'ema(close, 5) - ema(close, 10)',
  'wma(close, 7)',
  'stdev(close, 9)',
  'sum(volume, 5)',
  'change(close, 4)',
  'roc(close, 6)',
  'bb_upper(close, 10, 2)',
  'bb_lower(close, 10, 2)',
  'if(close > open, close, open)',
  'nz(close / 0, 1)',
  'nz(close / 0)',
  'pow(close, 2)',
  'pow(close, 0.5)',
  'pow(0 - close, 0.5)',
  'sqrt(abs(close - open))',
  'sqrt(0 - close)',
  'floor(close)',
  'ceil(close)',
  'round(close)',
  'sign(close - open)',
  'base = sma(close, 5)\nbase - close',
  'span = high - low; span / close',
];

const VALIDATION = [
  'close > open',
  'rsi(14) < 30',
  'not (close > open)',
  'cross_above(close, sma(close, 5))',
  'close > sma(close, 2 + 3)',
  'close',                       // bare series
  'close >',                     // truncated
  'foo > 1',                     // unknown series
  'price > 1',                   // unknown series
  'sma(close) > 0',              // arity
  'sma(close, 0) > 0',           // period too small
  'sma(close, 1001) > 0',        // period too large
  'sma(close, 2.5) > 0',         // non-integer period
  'sma(close, close) > 0',       // non-constant period
  'close and volume',            // boolean/number mix
  'not close',                   // not needs a comparison
  'close > open > 1',            // comparison is not associative
  'cross_above(close) > 0',      // arity
  'atr(14, 2) > 0',              // arity
  'abs(1, 2) > 0',               // arity
  'min(close) > 0',              // arity
  'rsi() > 0',                   // arity
  'rsi(close) > 0',              // arity
  'close > 1.2.3',               // bad number token
  'close ** 2 > 1',              // unsupported operator
  'close != 0',                  // supported
  'close == close',              // supported
  'wma(close) > 0',              // arity
  'stdev(close, 0) > 0',         // period too small
  'change(close) > 0',           // arity
  'roc(close, 0) > 0',           // period too small
  'bb_upper(close, 10) > 0',     // arity
  'bb_upper(close, 10, 0) > 0',  // multiplier too small
  'bb_lower(close, 10, close) > 0', // non-constant multiplier
  'bb_upper(close, 10, 2) > bb_lower(close, 10, 2)', // supported
  'if(close > open, high, low) > 0', // supported
  'if(close, high, low) > 0',       // condition is not a comparison
  'if(close > open, high) > 0',     // arity
  'nz(close) > 0',                  // supported
  'nz(close / 0, 1) > 0',           // supported
  'pow(close, 2) > 0',              // supported
  'sqrt(close) > 0',                // supported
  'floor(close) > 0',               // supported
  'ceil(close) > 0',                // supported
  'round(close) > 0',               // supported
  'sign(close) > 0',                // supported
  'a = sma(close, 5)\nclose > a',   // script valid
  'a = sma(close, 5); close > a',   // semicolon valid
  'a = sma(close, 5)\na',           // ends numeric
  'a = close',                      // ends on assignment
  'a = \nclose > 0',                // empty assignment
  'sma = 1\nclose > 0',             // reserved function name
  'a = 1\na = 2\nclose > a',        // duplicate variable
  'close > 0\nclose > 1',           // two conditions
  '# only a comment',               // no statements
  'a = close > 0\nb = a and volume > 0\nb', // boolean variables valid
  'abs('.repeat(30) + 'close' + ')'.repeat(30) + ' > 0', // nested calls too deep
];

const SERIES_CASES = { flat: FLAT, rise: RISE, fall: FALL };
const CASE_EXPRESSIONS = ['close >= open', 'rsi(14) > 50', 'close < sma(close, 5)', 'atr(5) >= 0'];

function serverCompare({ bars, expressions, numeric, validation, cases }) {
  const script = `
import json, sys
from app.services.expr import (
    _Context, _eval, evaluate_series, parse, validate_expression,
)
payload = json.load(sys.stdin)
out = {"series": {}, "raw": {}, "validation": {}, "cases": {}}
for expression in payload["expressions"]:
    try:
        out["series"][expression] = {"values": evaluate_series(expression, payload["bars"])}
    except Exception as exc:
        out["series"][expression] = {"error": str(exc)}
for expression in payload["numeric"]:
    try:
        kind, values = _eval(parse(expression), _Context(payload["bars"]))
        out["raw"][expression] = {"kind": kind, "values": values}
    except Exception as exc:
        out["raw"][expression] = {"error": str(exc)}
for expression in payload["validation"]:
    try:
        validate_expression(expression)
        out["validation"][expression] = None
    except Exception as exc:
        out["validation"][expression] = str(exc)
for name, case in payload["cases"].items():
    out["cases"][name] = {}
    for expression in case["expressions"]:
        out["cases"][name][expression] = evaluate_series(expression, case["bars"])
print(json.dumps(out))
`;
  const output = execFileSync(PYTHON, ['-c', script], {
    cwd: ROOT,
    input: JSON.stringify({ bars, expressions, numeric, validation, cases }),
  });
  return JSON.parse(output.toString());
}

const PY = serverCompare({
  bars: BARS,
  expressions: EXPRESSIONS,
  numeric: NUMERIC_EXPRESSIONS,
  validation: VALIDATION,
  cases: Object.fromEntries(
    Object.entries(SERIES_CASES).map(([name, bars]) => [name, { bars, expressions: CASE_EXPRESSIONS }]),
  ),
});

function assertSeriesClose(actual, expected, label) {
  assert.equal(actual.length, expected.length, `${label}: length ${actual.length} != ${expected.length}`);
  for (let i = 0; i < expected.length; i += 1) {
    const want = expected[i];
    const got = actual[i];
    if (want === null || got === null) {
      assert.equal(got, want, `${label}: bar ${i} expected ${want}, got ${got}`);
      continue;
    }
    if (typeof want === 'boolean') {
      assert.equal(got, want, `${label}: bar ${i} expected ${want}, got ${got}`);
      continue;
    }
    const diff = Math.abs(got - want);
    const scale = Math.max(1, Math.abs(want));
    assert.ok(
      diff / scale <= 1e-9,
      `${label}: bar ${i} expected ${want}, got ${got} (diff ${diff})`,
    );
  }
}

test('every expression yields identical true/false/null bars in JS and Python', () => {
  for (const expression of EXPRESSIONS) {
    const expected = PY.series[expression];
    if (expected.error) {
      assert.throws(() => evaluateSeries(expression, BARS), `${expression} should throw`);
      continue;
    }
    let actual;
    try {
      actual = evaluateSeries(expression, BARS);
    } catch (err) {
      assert.fail(`JS rejected '${expression}': ${err.message}`);
    }
    assert.deepEqual(actual, expected.values, `bar mismatch for '${expression}'`);
  }
});

test('numeric series match Python to 1e-9 on every bar', () => {
  for (const expression of NUMERIC_EXPRESSIONS) {
    const expected = PY.raw[expression];
    if (expected.error) {
      assert.throws(() => evaluateRaw(expression, BARS), `${expression} should throw`);
      continue;
    }
    const actual = evaluateRaw(expression, BARS);
    assert.equal(actual.kind, expected.kind, `kind mismatch for '${expression}'`);
    assertSeriesClose(actual.values, expected.values, expression);
  }
});

test('Python and JS agree on which rules are valid', () => {
  for (const expression of VALIDATION) {
    const serverError = PY.validation[expression];
    let localError = null;
    try {
      validateExpression(expression);
    } catch (err) {
      localError = err.message;
    }
    if (serverError) assert.ok(localError, `JS accepted '${expression}' but Python rejected it`);
    else assert.equal(localError, null, `JS rejected '${expression}' but Python accepted it`);
  }
});

test('the RSI quirk is shared, not reimplemented differently', () => {
  // Python returns 100 when the average loss is zero, even on a flat series.
  const flat = evaluateSeries('rsi(close, 14) > 99', FLAT);
  const rise = evaluateSeries('rsi(close, 14) > 99', RISE);
  const fall = evaluateSeries('rsi(close, 14) < 1', FALL);
  assert.equal(flat.at(-1), true);
  assert.equal(rise.at(-1), true);
  assert.equal(fall.at(-1), true);
  assert.equal(flat[13], null, 'warm-up bars stay null');
});

test('crossing is an edge over two bars, with warm-up nulls', () => {
  const bars = [1, 2, 3, 2, 1].map((close) => ({
    open: close, high: close, low: close, close, volume: 1,
  }));
  assert.deepEqual(evaluateSeries('cross_above(close, 2)', bars), [null, false, true, false, false]);
  assert.deepEqual(evaluateSeries('cross_below(close, 2)', bars), [null, false, false, false, true]);
});

test('rules run on flat, rising and falling series without divergence', () => {
  for (const [name, bars] of Object.entries(SERIES_CASES)) {
    for (const expression of CASE_EXPRESSIONS) {
      assert.deepEqual(
        evaluateSeries(expression, bars),
        PY.cases[name][expression],
        `${name}: '${expression}' diverged`,
      );
    }
  }
});

test('the docs cover every series and function exactly once', () => {
  assert.deepEqual(EXPRESSION_DOCS.series.map((s) => s.name), SERIES_NAMES);
  assert.equal(EXPRESSION_DOCS.functions.length, FUNCTIONS.length);
  for (const fn of FUNCTIONS) {
    assert.ok(
      EXPRESSION_DOCS.functions.some((doc) => doc.signature.startsWith(`${fn}(`)),
      `missing help for ${fn}`,
    );
  }
  assert.ok(EXPRESSION_DOCS.operators.length >= 3);
  for (const example of EXPRESSION_DOCS.examples) {
    assert.equal(ruleError(example), null, `example failed: ${example}`);
  }
});

test('ruleError reports emptiness and the first syntax problem', () => {
  assert.equal(ruleError('   '), 'expression is empty');
  assert.match(ruleError('close'), /comparison/);
  assert.match(ruleError('close >'), /unexpected|expected/);
  assert.equal(ruleError('close > open'), null);
});
