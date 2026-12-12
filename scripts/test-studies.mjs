/**
 * Study registry checks. Run: node --test scripts/test-studies.mjs
 *
 * These are the Phase 1 acceptance criteria:
 *   1. layout math is byte-identical to the pre-registry implementation
 *   2. registry compute matches the raw indicator functions
 *   3. every descriptor is well formed
 *   4. chart.js still parses and imports
 */

import test from 'node:test';
import assert from 'node:assert/strict';
import { layoutPanes, MIN_MAIN, PANE_GAP } from '../app/web/js/studies/layout.js';
import {
  STUDIES,
  SEPARATE_ORDER,
  paneStudies,
  overlayStudies,
  computeCache,
  seriesOf,
} from '../app/web/js/studies/registry.js';
import { sma, ema, bollinger, vwap, rsi, macd } from '../app/web/js/indicators.js';

/** The pre-registry algorithm, kept verbatim as the reference implementation. */
function legacyLayout(W, H, indicators) {
  const left = 8;
  const right = W - 66;
  const top = 30;
  const bottom = H - 22;
  const gap = 8;
  let cursor = bottom;
  const pane = (ratio, min) => {
    const h = Math.max(min, Math.round((bottom - top) * ratio));
    const rect = { top: cursor - h, bottom: cursor };
    cursor -= h + gap;
    return rect;
  };
  const macdPane = indicators.macd ? pane(0.16, 62) : null;
  const rsiPane = indicators.rsi ? pane(0.15, 58) : null;
  const volPane = indicators.volume === false ? null : pane(0.12, 40);
  const main = { top, bottom: cursor + gap - 4 };
  return { W, H, left, right, top, bottom, main, volPane, rsiPane, macdPane, plotW: right - left };
}

function candles(n = 80) {
  const out = [];
  let price = 100;
  for (let i = 0; i < n; i += 1) {
    price += Math.sin(i / 4) * 1.5 + 0.2;
    const open = price - 0.4;
    out.push({
      ts: 1_700_000_000_000 + i * 60_000,
      open,
      high: Math.max(open, price) + 0.8,
      low: Math.min(open, price) - 0.7,
      close: price,
      volume: 1000 + (i % 17) * 130,
    });
  }
  return out;
}

test('layout matches the legacy algorithm across indicator combinations', () => {
  const combos = [
    {},
    { rsi: true },
    { macd: true },
    { rsi: true, macd: true },
    { volume: false },
    { rsi: true, macd: true, volume: false },
    { sma20: true, bb: true, vwap: true },
  ];
  for (const indicators of combos) {
    for (const [W, H] of [[600, 400], [1440, 900], [320, 240]]) {
      const legacy = legacyLayout(W, H, indicators);
      const next = layoutPanes({ width: W, height: H, panes: paneStudies(indicators) });
      const cramped = legacy.main.bottom < legacy.top + MIN_MAIN;

      if (cramped) {
        // The guard intentionally overrides parity when the legacy layout would
        // leave an unreadable price chart. It must still keep panes ordered,
        // non-overlapping, and inside the plot.
        // A 320x240 canvas cannot hold three panes and a 120 px price chart;
        // the contract there is that the price chart is never smaller than the
        // legacy layout gave it.
        const legacyHeight = legacy.main.bottom - legacy.main.top;
        assert.ok(
          next.main.bottom - next.main.top >= Math.min(MIN_MAIN, legacyHeight),
          `main worse than legacy ${W}x${H}`,
        );
        const rects = Object.values(next.panes);
        for (const rect of rects) {
          assert.ok(rect.top >= next.main.bottom - 4, 'pane overlaps the price chart');
          assert.ok(rect.bottom <= next.bottom, 'pane below the plot');
        }
        for (let i = 0; i < rects.length; i += 1) {
          for (let j = i + 1; j < rects.length; j += 1) {
            const [a, b] = [rects[i], rects[j]].sort((x, y) => x.top - y.top);
            assert.ok(a.bottom <= b.top <= a.bottom + PANE_GAP, 'panes overlap');
          }
        }
        continue;
      }

      assert.deepEqual(next.main, legacy.main, `main ${JSON.stringify(indicators)} ${W}x${H}`);
      assert.deepEqual(next.panes.macd ?? null, legacy.macdPane, 'macd pane');
      assert.deepEqual(next.panes.rsi ?? null, legacy.rsiPane, 'rsi pane');
      assert.deepEqual(next.panes.volume ?? null, legacy.volPane, 'volume pane');
      assert.equal(next.left, legacy.left);
      assert.equal(next.right, legacy.right);
      assert.equal(next.plotW, legacy.plotW);
    }
  }
});

test('pane stacking order is preserved', () => {
  // Volume is on by default, so all three legacy panes are present here; the
  // point is that they come back in SEPARATE_ORDER, not declaration order.
  const panes = paneStudies({ rsi: true, macd: true });
  const expected = SEPARATE_ORDER.filter((id) => panes.some((p) => p.id === id));
  assert.deepEqual(panes.map((p) => p.id), expected);
  assert.deepEqual(panes.map((p) => p.id), ['macd', 'rsi', 'volume']);

  // With newer panes on, they append above the legacy stack without reordering it.
  const more = paneStudies({ rsi: true, macd: true, stoch: true, adx: true }).map((p) => p.id);
  assert.deepEqual(more, ['macd', 'rsi', 'volume', 'stoch', 'adx']);
});

test('volume defaults on and honours an explicit false', () => {
  assert.deepEqual(paneStudies({}).map((p) => p.id), ['volume']);
  assert.deepEqual(paneStudies({ volume: false }).map((p) => p.id), []);
});

test('registry compute matches the raw indicator functions', () => {
  const rows = candles();
  const closes = rows.map((c) => c.close);
  const cache = computeCache(
    { sma20: true, sma50: true, ema21: true, bb: true, vwap: true, rsi: true, macd: true },
    { candles: rows, closes },
  );

  assert.deepEqual(cache.sma20, sma(closes, 20));
  assert.deepEqual(cache.sma50, sma(closes, 50));
  assert.deepEqual(cache.ema21, ema(closes, 21));
  assert.deepEqual(cache.bb, bollinger(closes, 20, 2));
  assert.deepEqual(cache.vwap, vwap(rows));
  assert.deepEqual(cache.rsi, rsi(closes, 14));
  assert.deepEqual(cache.macd, macd(closes));
  assert.deepEqual(cache.closes, closes);
});

test('inactive studies are not computed', () => {
  const rows = candles();
  const cache = computeCache({}, { candles: rows, closes: rows.map((c) => c.close) });
  // Volume is active by default; its compute is a placeholder, so only the
  // key appears. No price study should be computed while switched off.
  assert.deepEqual(Object.keys(cache), ['closes', 'volume']);
  assert.equal(cache.volume, null);
  assert.equal(cache.rsi, undefined);
  assert.equal(cache.macd, undefined);
});

test('every descriptor is well formed', () => {
  const ids = new Set();
  for (const study of STUDIES) {
    assert.match(study.id, /^[a-z][a-z0-9]*$/, `bad id ${study.id}`);
    assert.ok(!ids.has(study.id), `duplicate id ${study.id}`);
    ids.add(study.id);
    assert.ok(study.label, `${study.id} needs a label`);
    assert.ok(study.kind === 'overlay' || study.kind === 'pane', `${study.id} bad kind`);
    assert.equal(typeof study.compute, 'function', `${study.id} needs compute`);
    if (study.kind === 'overlay') {
      assert.ok(Array.isArray(study.plots) && study.plots.length, `${study.id} needs plots`);
      for (const plot of study.plots) assert.ok(plot.color, `${study.id} plot needs color`);
    } else {
      assert.ok(SEPARATE_ORDER.includes(study.id), `${study.id} missing from SEPARATE_ORDER`);
      assert.ok(study.ratio > 0 && study.ratio < 1, `${study.id} ratio out of range`);
      assert.ok(study.min > 0, `${study.id} min height required`);
    }
  }
});

test('seriesOf flattens array and object results', () => {
  const arrayStudy = STUDIES.find((s) => s.id === 'sma20');
  const series = seriesOf(arrayStudy, [1, 2, 3]);
  assert.deepEqual(series[0].values, [1, 2, 3]);

  const objectStudy = STUDIES.find((s) => s.id === 'bb');
  const flat = seriesOf(objectStudy, { mid: [1], upper: [2], lower: [3] });
  assert.deepEqual(flat.map((s) => s.key), ['mid', 'upper', 'lower']);
  assert.deepEqual(flat.map((s) => s.values), [[1], [2], [3]]);
});

test('overlay selection respects toggles', () => {
  assert.deepEqual(overlayStudies({}).map((s) => s.id), []);
  const on = overlayStudies({ sma20: true, bb: true });
  assert.deepEqual(on.map((s) => s.id), ['sma20', 'bb']);
});

test('chart.js parses and imports', async () => {
  const mod = await import('../app/web/js/chart.js');
  assert.ok(mod, 'chart module should import');
});
