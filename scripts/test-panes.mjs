/**
 * Phase 4 acceptance: multi-chart layout rules.
 * Run: node --test scripts/test-panes.mjs
 *
 * The DOM wiring is exercised by loading the app; what is asserted here is the
 * contract that decides how many charts exist and what each one shows, because
 * getting that wrong is what loses a user's symbol when a layout shrinks.
 */

import test from 'node:test';
import assert from 'node:assert/strict';

import {
  LAYOUTS, cellCount, normalizeLayout, clampActive,
  normalizePanes, updatePane, layoutChanged, shrinkKeepingActive,
} from '../app/web/js/panes.js';

const fallback = { symbol: 'AAPL', tf: '1d', chartType: 'candles' };

test('layouts map to the expected cell counts', () => {
  assert.deepEqual(LAYOUTS, ['1', '2', '4']);
  assert.equal(cellCount('1'), 1);
  assert.equal(cellCount('2'), 2);
  assert.equal(cellCount('4'), 4);
});

test('an unknown layout falls back to a single chart', () => {
  for (const bad of ['3', '6', '', null, undefined, 2]) {
    assert.equal(normalizeLayout(bad), bad === 2 ? '2' : '1');
  }
  assert.equal(normalizeLayout('4'), '4');
});

test('the active pane index is clamped into the rendered range', () => {
  assert.equal(clampActive(2, '1'), 0);
  assert.equal(clampActive(3, '2'), 1);
  assert.equal(clampActive(3, '4'), 3);
  assert.equal(clampActive(-1, '4'), 0);
  assert.equal(clampActive(NaN, '2'), 0);
});

test('new panes inherit the pane the user was looking at', () => {
  const panes = normalizePanes('2', [], fallback);
  assert.equal(panes.length, 2);
  assert.deepEqual(panes[0], fallback);
  assert.deepEqual(panes[1], fallback);
});

test('existing panes keep their order, symbol and timeframe', () => {
  const saved = [
    { symbol: 'MSFT', tf: '1h', chartType: 'line' },
    { symbol: 'NVDA', tf: '1d', chartType: 'renko' },
  ];
  const panes = normalizePanes('4', saved, fallback);
  assert.deepEqual(panes[0], saved[0]);
  assert.deepEqual(panes[1], saved[1]);
  // The two extra cells copy the fallback, not the first saved pane.
  assert.deepEqual(panes[2], fallback);
  assert.deepEqual(panes[3], fallback);
});

test('shrinking truncates without disturbing the survivors', () => {
  const saved = [
    { symbol: 'MSFT', tf: '1h', chartType: 'line' },
    { symbol: 'NVDA', tf: '1d', chartType: 'renko' },
    { symbol: 'TSLA', tf: '1d', chartType: 'candles' },
    { symbol: 'SPY', tf: '1d', chartType: 'candles' },
  ];
  const two = normalizePanes('2', saved, fallback);
  assert.deepEqual(two, saved.slice(0, 2));
  // Growing again restores the panes that were still saved.
  const four = normalizePanes('4', saved, fallback);
  assert.deepEqual(four, saved);
});

test('a malformed pane is repaired field by field, not dropped', () => {
  const panes = normalizePanes('2', [{ symbol: 'bad symbol!', tf: '', chartType: null }], fallback);
  assert.deepEqual(panes[0], fallback);
});

test('a pane missing only its chart type keeps symbol and timeframe', () => {
  const panes = normalizePanes('1', [{ symbol: 'NVDA', tf: '1h' }], fallback);
  assert.deepEqual(panes[0], { symbol: 'NVDA', tf: '1h', chartType: 'candles' });
});

test('updatePane replaces one pane and leaves the rest untouched', () => {
  const before = normalizePanes('2', [], fallback);
  const after = updatePane(before, 1, { symbol: 'NVDA', tf: '1h' });
  assert.equal(after[0], before[0]);
  assert.deepEqual(after[1], { symbol: 'NVDA', tf: '1h', chartType: 'candles' });
  assert.equal(before[1].symbol, 'AAPL', 'the input list must not be mutated');
});

test('updatePane ignores an out-of-range index', () => {
  const before = normalizePanes('2', [], fallback);
  assert.deepEqual(updatePane(before, 5, { symbol: 'NVDA' }), before);
  assert.deepEqual(updatePane(before, -1, { symbol: 'NVDA' }), before);
});

test('only a change in cell count needs new cells', () => {
  assert.equal(layoutChanged('1', '1'), false);
  assert.equal(layoutChanged('2', '2'), false);
  assert.equal(layoutChanged('1', '2'), true);
  assert.equal(layoutChanged('2', '4'), true);
  assert.equal(layoutChanged('4', '1'), true);
  assert.equal(layoutChanged('3', '1'), false, 'an invalid layout counts as one cell');
});

test('shrinking keeps the focused pane instead of dropping it', () => {
  const four = normalizePanes('4', [
    { symbol: 'AAPL', tf: '1d', chartType: 'candles' },
    { symbol: 'MSFT', tf: '1d', chartType: 'candles' },
    { symbol: 'NVDA', tf: '1d', chartType: 'candles' },
    { symbol: 'TSLA', tf: '1d', chartType: 'candles' },
  ], fallback);
  // Focused on TSLA (index 3) and switching to a single chart.
  const one = shrinkKeepingActive(four, '1', 3);
  assert.equal(one.active, 0);
  assert.deepEqual(one.panes.map((p) => p.symbol), ['TSLA']);
  // Two charts keeps the focused pane plus the remaining order.
  const two = shrinkKeepingActive(four, '2', 2);
  assert.equal(two.active, 0);
  assert.deepEqual(two.panes.map((p) => p.symbol), ['NVDA', 'AAPL']);
});

test('shrinking keeps order when the focused pane survives', () => {
  const four = normalizePanes('4', [
    { symbol: 'AAPL', tf: '1d', chartType: 'candles' },
    { symbol: 'MSFT', tf: '1d', chartType: 'candles' },
    { symbol: 'NVDA', tf: '1d', chartType: 'candles' },
    { symbol: 'TSLA', tf: '1d', chartType: 'candles' },
  ], fallback);
  const two = shrinkKeepingActive(four, '2', 1);
  assert.equal(two.active, 1);
  assert.deepEqual(two.panes.map((p) => p.symbol), ['AAPL', 'MSFT']);
});

test('growing or same-size never drops a pane', () => {
  const one = normalizePanes('1', [], fallback);
  const grown = shrinkKeepingActive(one, '4', 0);
  assert.equal(grown.panes.length, 1, 'growing is normalizePanes\' job, not this one');
  assert.equal(grown.active, 0);
});
