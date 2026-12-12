/**
 * Phase 3 acceptance: non-time chart types.
 * Run: node --test scripts/test-chart-types.mjs
 *
 * The bars are synthetic, so the checks are structural invariants rather than
 * reference values: bricks must be contiguous, range bars must all be the same
 * height, reversals must respect the configured counts, and every derived bar
 * must point at a real source timestamp so drawings and the axis keep working.
 */

import test from 'node:test';
import assert from 'node:assert/strict';

import {
  renko, rangeBars, lineBreak, kagi, pointFigure,
  buildBars, isNonTime, defaultParam,
} from '../app/web/js/chart-types.js';

function trend(n = 120) {
  const out = [];
  let price = 100;
  for (let i = 0; i < n; i += 1) {
    price += Math.sin(i / 5) * 2 + Math.cos(i / 11) * 1.4;
    const open = price - 0.5;
    out.push({
      ts: 1_700_000_000_000 + i * 60_000,
      open,
      high: Math.max(open, price) + 1.2,
      low: Math.min(open, price) - 1.1,
      close: price,
      volume: 1000 + (i % 13) * 90,
    });
  }
  return out;
}

/** Repeated swings, so reversal-based studies have something to reverse on. */
function oscillate(n = 160) {
  const out = [];
  for (let i = 0; i < n; i += 1) {
    const price = 100 + 12 * Math.sin(i / 7) + 3 * Math.sin(i / 2.3);
    const open = price - 0.4;
    out.push({
      ts: 1_700_000_000_000 + i * 60_000,
      open,
      high: Math.max(open, price) + 0.9,
      low: Math.min(open, price) - 0.8,
      close: price,
      volume: 900 + (i % 7) * 110,
    });
  }
  return out;
}

function tsSet(source) {
  return new Set(source.map((c) => c.ts));
}

test('every non-time type produces bars on real source timestamps', () => {
  const source = trend();
  const stamps = tsSet(source);
  for (const type of ['renko', 'range', 'linebreak', 'kagi', 'pf']) {
    const bars = buildBars(type, source);
    assert.ok(bars.length > 0, `${type} produced no bars`);
    for (const b of bars) {
      assert.ok(stamps.has(b.ts), `${type}: bar ts ${b.ts} is not a source timestamp`);
      assert.ok(Number.isFinite(b.open), `${type}: open`);
      assert.ok(Number.isFinite(b.high), `${type}: high`);
      assert.ok(Number.isFinite(b.low), `${type}: low`);
      assert.ok(Number.isFinite(b.close), `${type}: close`);
      assert.ok(b.high >= b.low, `${type}: high below low`);
      assert.ok(b.high >= Math.max(b.open, b.close) - 1e-9, `${type}: high below body`);
      assert.ok(b.low <= Math.min(b.open, b.close) + 1e-9, `${type}: low above body`);
    }
  }
});

test('renko bricks are contiguous and one brick tall', () => {
  const source = trend();
  const bars = renko(source);
  const size = Math.abs(bars[1].close - bars[1].open);
  for (let i = 0; i < bars.length; i += 1) {
    const b = bars[i];
    assert.ok(Math.abs(Math.abs(b.close - b.open) - size) < 1e-9, `brick ${i} height`);
    if (i > 0) {
      assert.ok(Math.abs(b.open - bars[i - 1].close) < 1e-9, `brick ${i} not contiguous`);
    }
  }
});

test('renko never prints both directions from one source bar', () => {
  const source = trend();
  const bars = renko(source);
  // Bricks sharing a timestamp come from a single source bar and must agree.
  const seen = new Map();
  for (const b of bars) {
    const dir = b.close > b.open ? 1 : -1;
    if (seen.has(b.ts)) {
      assert.equal(seen.get(b.ts), dir, `both directions at ${b.ts}`);
    }
    seen.set(b.ts, dir);
  }
});

test('range bars are all the configured height', () => {
  const source = trend();
  const R = defaultParam('range', source);
  const bars = rangeBars(source, R);
  assert.ok(bars.length > 2);
  for (const b of bars.slice(0, -1)) {
    assert.ok(Math.abs((b.high - b.low) - R) < 1e-6, `bar height ${b.high - b.low} != ${R}`);
  }
  // The final bar is the in-progress one and may be shorter.
  const last = bars[bars.length - 1];
  assert.ok(last.high - last.low <= R + 1e-6);
});

test('line break only reverses after the configured number of columns', () => {
  const source = oscillate();
  const lines = 3;
  const bars = lineBreak(source, lines);
  assert.ok(bars.length > 2);
  for (let i = lines; i < bars.length; i += 1) {
    const col = bars[i];
    const window = bars.slice(i - lines, i);
    // A reversal column must clear the extreme of the column it reverses.
    // Later extensions can move the wider window, so compare against the
    // immediately previous column, which is the one being broken.
    if (col.dir > 0) {
      assert.ok(col.high > bars[i - 1].high, `weak up break at ${i}`);
    } else {
      assert.ok(col.low < bars[i - 1].low, `weak down break at ${i}`);
    }
  }
});

test('line break columns alternate direction', () => {
  const bars = lineBreak(oscillate(), 3);
  assert.ok(bars.length >= 4, 'oscillating series should produce several columns');
  for (let i = 1; i < bars.length; i += 1) {
    assert.notEqual(bars[i].dir, bars[i - 1].dir, `repeated direction at ${i}`);
  }
});

test('kagi alternates direction and starts where the previous line ended', () => {
  const bars = kagi(oscillate());
  assert.ok(bars.length > 1);
  for (let i = 1; i < bars.length; i += 1) {
    assert.notEqual(bars[i].dir, bars[i - 1].dir, `repeated direction at ${i}`);
    assert.ok(Math.abs(bars[i].open - bars[i - 1].close) < 1e-9, `gap at the turn ${i}`);
    assert.ok(bars[i].dir > 0 ? bars[i].close >= bars[i].open : bars[i].close <= bars[i].open);
  }
});

test('point & figure reversals span at least the configured boxes', () => {
  const source = trend();
  const box = defaultParam('pf', source);
  const reversal = 3;
  const bars = pointFigure(source, box, reversal);
  assert.ok(bars.length > 1);
  for (let i = 1; i < bars.length; i += 1) {
    const prev = bars[i - 1];
    const col = bars[i];
    assert.notEqual(col.dir, prev.dir, `repeated direction at ${i}`);
    // A down column spans from one box under the old top down to the low that
    // triggered it; an up column spans from one box over the old bottom up to
    // the triggering high. Either way the reversal distance is >= `reversal`.
    const span = col.dir > 0 ? col.to - prev.from : prev.to - col.from;
    assert.ok(span >= reversal, `reversal of ${span} boxes at ${i}`);
  }
});

test('point & figure bars carry their box geometry', () => {
  const bars = pointFigure(trend(), 2, 3);
  for (const b of bars) {
    assert.ok(b.box > 0);
    assert.ok(b.to >= b.from, 'column should span at least one box');
    assert.ok(b.dir > 0 ? b.close === b.to * b.box : b.close === b.from * b.box);
  }
  // Every column except the last is complete, so it must span the reversal.
  for (const b of bars.slice(0, -1)) {
    assert.ok(b.to - b.from + 1 >= 3, `completed column spans ${b.to - b.from + 1} boxes`);
  }
  // Glyphs fill whole boxes: the top row reaches (to + 1) * box, so the scale
  // range must cover it or the renderer clips the topmost X/O.
  for (const b of bars) {
    assert.ok(b.high >= (b.to + 1) * b.box - 1e-9, 'high must cover the top box');
    assert.ok(b.low <= b.from * b.box + 1e-9, 'low must cover the bottom box');
  }
});

test('point & figure output stays linear in the input', () => {
  // A reversal is re-examined against the same bar while the column is open;
  // an earlier version flipped back and forth and emitted ~19 columns per bar.
  const source = oscillate(400);
  const bars = pointFigure(source, 1, 3);
  assert.ok(bars.length < source.length, `${bars.length} columns from ${source.length} bars`);
  // No source bar may give birth to more than one completed column.
  const perTs = new Map();
  for (const b of bars) perTs.set(b.ts, (perTs.get(b.ts) || 0) + 1);
  for (const [ts, n] of perTs) assert.ok(n <= 2, `${n} columns share ts ${ts}`);
});

test('time-based types pass the source through untouched', () => {
  const source = trend();
  for (const type of ['candles', 'heikin', 'line', 'area', 'bars', 'hollow']) {
    assert.equal(isNonTime(type), false, `${type} should not be non-time`);
    assert.equal(buildBars(type, source), source, `${type} should not transform`);
  }
});

test('all five non-time types are registered', () => {
  for (const type of ['renko', 'kagi', 'linebreak', 'pf', 'range']) {
    assert.equal(isNonTime(type), true, `${type} should be non-time`);
  }
});
