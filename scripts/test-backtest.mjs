/**
 * Phase 7 acceptance: strategy presets, request mapping and rule validity.
 * Run: node --test scripts/test-backtest.mjs
 *
 * The browser never simulates a trade. It posts two expressions and renders the
 * server's result, so the contracts worth testing are (a) every preset rule is
 * accepted by `app/services/expr.py`, and (b) the form maps to the exact JSON
 * field names `/backtest` validates.
 */

import test from 'node:test';
import assert from 'node:assert/strict';
import { execFileSync } from 'node:child_process';
import { fileURLToPath } from 'node:url';
import { dirname, join } from 'node:path';

import { STRATEGY_PRESETS, toRequest } from '../app/web/js/backtest.js';

const ROOT = join(dirname(fileURLToPath(import.meta.url)), '..');
const PYTHON = join(ROOT, '.venv/bin/python');

function validate(expressions) {
  const script = `
import json, sys
from app.services.expr import validate_expression
rules = json.load(sys.stdin)
bad = {}
for rule in rules:
    try:
        validate_expression(rule)
    except Exception as exc:
        bad[rule] = str(exc)
print(json.dumps(bad))
`;
  const output = execFileSync(PYTHON, ['-c', script], {
    cwd: ROOT,
    input: JSON.stringify(expressions),
  });
  return JSON.parse(output.toString());
}

test('presets are unique and every rule pair is present', () => {
  assert.ok(STRATEGY_PRESETS.length >= 5);
  assert.equal(new Set(STRATEGY_PRESETS.map((p) => p.id)).size, STRATEGY_PRESETS.length);
  assert.equal(new Set(STRATEGY_PRESETS.map((p) => p.label)).size, STRATEGY_PRESETS.length);
  for (const preset of STRATEGY_PRESETS) {
    assert.ok(preset.entry.trim(), `${preset.id} needs an entry`);
    assert.ok(preset.exit.trim(), `${preset.id} needs an exit`);
    assert.notEqual(preset.entry, preset.exit, `${preset.id} would exit instantly`);
    assert.ok(preset.hint.length > 15, `${preset.id} needs a hint`);
  }
});

test('both sides of every preset are condition expressions the server accepts', () => {
  const rules = STRATEGY_PRESETS.flatMap((preset) => [preset.entry, preset.exit]);
  assert.deepEqual(validate(rules), {});
});

test('the validator rejects a bare series and a syntax error for the same reason', () => {
  const rejected = validate(['close', 'cross_above(close, sma(close, 20)', 'supertrend(14) > close']);
  assert.deepEqual(
    Object.keys(rejected).sort(),
    ['close', 'cross_above(close, sma(close, 20)', 'supertrend(14) > close'],
  );
  // A bare series is the one a backtest form most plausibly gets wrong.
  assert.match(rejected.close, /comparison|cross_above/);
});

test('the buy-and-hold baseline enters and never exits', () => {
  const preset = STRATEGY_PRESETS.find((item) => item.id === 'buy-hold');
  assert.ok(preset);
  assert.equal(preset.entry, 'close > 0');
  assert.equal(preset.exit, 'close < 0');
});

test('presets span crossing, level and indicator families', () => {
  const rules = STRATEGY_PRESETS.map((preset) => preset.entry).join(' ');
  assert.match(rules, /cross_above/);
  assert.match(rules, /rsi\(/);
  assert.match(rules, /atr\(/);
});

test('form values map to the exact /backtest field names', () => {
  const body = {
    symbol: 'aapl',
    entry: 'close > sma(close, 20)',
    exit: 'close < sma(close, 20)',
    timeframe: '1d',
    lookback: 730,
    cash: 25000,
    position: 60,
    fees: 5,
    slippage: 2,
  };
  assert.deepEqual(toRequest(body), {
    symbol: 'aapl',
    timeframe: '1d',
    entry: 'close > sma(close, 20)',
    exit: 'close < sma(close, 20)',
    lookback_days: 730,
    initial_cash: 25000,
    position_pct: 60,
    fees_bps: 5,
    slippage_bps: 2,
  });
});

test('lookback is an integer because the API validates ge/le on an int', () => {
  const mapped = toRequest({
    symbol: 'MSFT',
    entry: 'close > 1',
    exit: 'close < 1',
    timeframe: '1d',
    lookback: 401.6,
    cash: 10000,
    position: 100,
    fees: 0,
    slippage: 0,
  });
  assert.equal(mapped.lookback_days, 402);
  assert.equal(Number.isInteger(mapped.lookback_days), true);
});
