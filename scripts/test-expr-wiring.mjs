/**
 * Phase 8 wiring: one grammar, three consumers, and a rule field that behaves.
 * Run: node --test scripts/test-expr-wiring.mjs
 *
 * The parity harness proves JS and Python agree. This file proves the consumers
 * actually use that shared grammar — alerts, the strategy tester and the
 * screener — and that the inline rule field reports the right state without a
 * server round trip.
 */

import test from 'node:test';
import assert from 'node:assert/strict';

import { EXPRESSION_DOCS, SERIES_NAMES, FUNCTIONS, ruleError } from '../app/web/js/expr.js';
import { esc } from '../app/web/js/util.js';
import { expressionHelpHTML, attachRuleInput } from '../app/web/js/expr-ui.js';
import { ALERT_PRESETS } from '../app/web/js/alerts.js';
import { STRATEGY_PRESETS } from '../app/web/js/backtest.js';
import api from '../app/web/js/api.js';

function fakeInput(value = '') {
  const classes = new Set();
  const attrs = {};
  const listeners = {};
  return {
    value,
    classList: {
      toggle(name, on) { if (on) classes.add(name); else classes.delete(name); },
      contains: (name) => classes.has(name),
    },
    setAttribute(key, val) { attrs[key] = val; },
    getAttribute: (key) => attrs[key],
    addEventListener(type, fn) { (listeners[type] ||= []).push(fn); },
    fire(type) { (listeners[type] || []).forEach((fn) => fn({ target: this })); },
  };
}

function fakeNote() {
  const state = {
    textContent: '',
    down: false,
    classList: {
      toggle(name, on) { if (name === 'down') state.down = Boolean(on); },
    },
  };
  return state;
}

test('all three consumers use the same grammar', () => {
  // Alerts: every preset the manager offers.
  for (const preset of ALERT_PRESETS) {
    assert.equal(ruleError(preset.expression), null, `alert preset ${preset.id}: ${ruleError(preset.expression)}`);
  }
  // Strategy tester: both sides of every strategy.
  for (const preset of STRATEGY_PRESETS) {
    for (const expression of [preset.entry, preset.exit]) {
      assert.equal(ruleError(expression), null, `strategy ${preset.id}: ${ruleError(expression)}`);
    }
  }
  // Screener: the same docs examples are offered in all three help popovers.
  for (const example of EXPRESSION_DOCS.examples) {
    assert.equal(ruleError(example), null, `screener example: ${example}`);
  }
});

test('api.screen posts the exact ScreenIn body to /screen', async () => {
  const calls = [];
  globalThis.window = { location: { origin: 'http://127.0.0.1:8000' } };
  globalThis.fetch = async (url, init) => {
    calls.push({ url: String(url), init });
    return {
      ok: true,
      status: 200,
      statusText: 'OK',
      json: async () => ({ rows: [], matched: [], evaluated: 0, requested: 1 }),
    };
  };
  try {
    const body = { symbols: ['AAPL', 'MSFT'], expression: 'close > sma(close, 20)', timeframe: '1d' };
    const result = await api.screen(body);
    assert.deepEqual(result, { rows: [], matched: [], evaluated: 0, requested: 1 });
    assert.equal(calls.length, 1);
    assert.match(calls[0].url, /^http:\/\/127\.0\.0\.1:8000\/screen$/);
    assert.equal(calls[0].init.method, 'POST');
    assert.equal(calls[0].init.headers['Content-Type'], 'application/json');
    assert.deepEqual(JSON.parse(calls[0].init.body), body);
  } finally {
    delete globalThis.window;
    delete globalThis.fetch;
  }
});

test('the rule field is neutral when empty, then reports and clears errors', () => {
  const input = fakeInput('');
  const note = fakeNote();
  const rule = attachRuleInput(input, note, { hint: 'pick a rule' });

  assert.equal(note.textContent, 'pick a rule');
  assert.equal(input.getAttribute('aria-invalid'), 'false');
  assert.equal(input.classList.contains('is-invalid'), false);

  input.value = 'close';
  input.fire('input');
  assert.equal(input.getAttribute('aria-invalid'), 'true');
  assert.equal(input.classList.contains('is-invalid'), true);
  assert.equal(note.down, true);
  assert.match(note.textContent, /comparison/);

  input.value = 'close > sma(close, 20)';
  input.fire('input');
  assert.equal(input.getAttribute('aria-invalid'), 'false');
  assert.equal(input.classList.contains('is-invalid'), false);
  assert.equal(note.down, false);
  assert.equal(note.textContent, 'pick a rule');

  assert.equal(rule.check(false), null);
});

test('required mode flags an untouched field without greying out typing', () => {
  const input = fakeInput('   ');
  const note = fakeNote();
  const rule = attachRuleInput(input, note, { hint: 'hint' });
  assert.equal(rule.check(true), 'a rule is required here');
  assert.equal(input.getAttribute('aria-invalid'), 'true');
  assert.match(note.textContent, /required/);

  input.value = 'rsi(14) > 70';
  assert.equal(rule.check(true), null);
  assert.equal(input.getAttribute('aria-invalid'), 'false');
});

test('a changed hint is shown until the rule goes invalid', () => {
  const input = fakeInput('');
  const note = fakeNote();
  const rule = attachRuleInput(input, note, { hint: 'first' });
  rule.hint('Buy when price crosses its average');
  assert.equal(note.textContent, 'Buy when price crosses its average');

  input.value = 'close >';
  input.fire('input');
  assert.match(note.textContent, /expected|unexpected/);
});

test('the help panel documents every series and function, and offers usable examples', () => {
  const html = expressionHelpHTML();
  for (const name of SERIES_NAMES) assert.ok(html.includes(`>${name}<`), `missing series ${name}`);
  for (const name of FUNCTIONS) assert.ok(html.includes(`${name}(`), `missing function ${name}`);
  for (const example of EXPRESSION_DOCS.examples) {
    // The attribute is HTML-escaped; the browser decodes it back on parse.
    assert.ok(html.includes(`data-example="${esc(example)}"`), `missing example ${example}`);
  }
  assert.match(html, /server re-validates/);
  // Nothing user-supplied is interpolated here, but the panel must still be markup-safe.
  assert.equal(/<script/i.test(html), false);
});
