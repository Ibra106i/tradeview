/**
 * Phase 6 acceptance: indicator alert presets and labels.
 * Run: node --test scripts/test-alert-expr.mjs
 *
 * The browser never evaluates an alert. It stores one expression string that
 * `app/services/expr.py` evaluates, so the contract worth testing is that every
 * preset the UI offers is accepted by that Python parser.
 */

import test from 'node:test';
import assert from 'node:assert/strict';
import { execFileSync } from 'node:child_process';
import { fileURLToPath } from 'node:url';
import { dirname, join } from 'node:path';

import {
  ALERT_PRESETS,
  presetById,
  prettifyExpression,
  alertCondition,
  alertKindLabel,
} from '../app/web/js/alerts.js';

const ROOT = join(dirname(fileURLToPath(import.meta.url)), '..');
const PYTHON = join(ROOT, '.venv/bin/python');

function serverValidation(expressions) {
  const script = `
import json, sys
from app.services.expr import validate_expression
expressions = json.load(sys.stdin)
bad = {}
for expression in expressions:
    try:
        validate_expression(expression)
    except Exception as exc:
        bad[expression] = str(exc)
print(json.dumps(bad))
`;
  const output = execFileSync(PYTHON, ['-c', script], {
    cwd: ROOT,
    input: JSON.stringify(expressions),
  });
  return JSON.parse(output.toString());
}

test('preset ids and labels are unique', () => {
  assert.equal(new Set(ALERT_PRESETS.map((p) => p.id)).size, ALERT_PRESETS.length);
  assert.equal(new Set(ALERT_PRESETS.map((p) => p.label)).size, ALERT_PRESETS.length);
  assert.equal(new Set(ALERT_PRESETS.map((p) => p.expression)).size, ALERT_PRESETS.length);
});

test('every expression is a condition, not a bare series', () => {
  for (const preset of ALERT_PRESETS) {
    assert.match(
      preset.expression,
      /[<>]|cross_(above|below)/,
      `${preset.id} has no comparison`,
    );
    assert.ok(preset.hint.length > 10, `${preset.id} needs a hint`);
    assert.equal(presetById(preset.id), preset);
  }
});

test('the Python evaluator accepts every preset', () => {
  const rejected = serverValidation(ALERT_PRESETS.map((p) => p.expression));
  assert.deepEqual(rejected, {});
});

test('the Python evaluator rejects nonsense for the same reason the UI would', () => {
  const rejected = serverValidation(['rsi(14) >', 'supertrend(14) > 1', 'close and volume']);
  assert.deepEqual(Object.keys(rejected).sort(), ['close and volume', 'rsi(14) >', 'supertrend(14) > 1']);
});

test('prettifyExpression makes stored conditions readable', () => {
  assert.equal(prettifyExpression('rsi(close, 14) < 30'), 'RSI(14) < 30');
  assert.equal(prettifyExpression('sma(close, 50) < close'), 'SMA(50) < Price');
  assert.equal(prettifyExpression('cross_above(close, 100)'), 'crosses above (Price, 100)');
  assert.equal(prettifyExpression('volume > sma(volume, 20) * 2'), 'Volume > SMA(Volume, 20) * 2');
  assert.equal(prettifyExpression(''), '');
});

test('alertCondition covers price, crossing, drawing and indicator alerts', () => {
  const money = (value) => `$${Number(value).toFixed(2)}`;
  assert.equal(
    alertCondition({ kind: 'price', condition: 'above', target: 120 }, money),
    'Rises above $120.00',
  );
  assert.equal(
    alertCondition({ kind: 'drawing', condition: 'below', serverCondition: 'cross_down', target: 90 }, money),
    'Crosses below $90.00',
  );
  assert.equal(
    alertCondition({ kind: 'indicator', expression: 'rsi(close, 14) < 30', note: '' }),
    'RSI(14) < 30',
  );
  assert.equal(
    alertCondition({ kind: 'indicator', expression: 'rsi(close, 14) < 30', note: 'Oversold' }),
    'Oversold',
  );
});

test('alertKindLabel defaults legacy rows to price', () => {
  assert.equal(alertKindLabel({}), 'price');
  assert.equal(alertKindLabel({ kind: 'drawing' }), 'drawing');
  assert.equal(alertKindLabel({ kind: 'expression' }), 'expression');
});
