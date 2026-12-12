/**
 * Phase 2 acceptance: the 12 new studies.
 * Run: node --test scripts/test-indicators.mjs
 *
 * Two layers:
 *   1. exact hand-checkable cases (small series with arithmetic you can do in
 *      your head), which catch conceptual mistakes;
 *   2. a numeric diff against scripts/indicator_reference.py, an independent
 *      Python implementation of the same published formulas, which catches
 *      transcription mistakes.
 *
 * Regenerate the reference with:
 *   .venv/bin/python scripts/indicator_reference.py > tests/fixtures/indicator-reference.json
 */

import test from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import { dirname, join } from 'node:path';

import {
  stochastic, adx, cci, williamsR, psar, supertrend, ichimoku,
  obv, mfi, keltner, donchian, pivots, ema,
} from '../app/web/js/indicators.js';
import { STUDIES, computeCache } from '../app/web/js/studies/registry.js';

const HERE = dirname(fileURLToPath(import.meta.url));
const REFERENCE = JSON.parse(
  readFileSync(join(HERE, '../tests/fixtures/indicator-reference.json'), 'utf8'),
);

/** Same deterministic series as the Python reference. */
function fixture(n = 200) {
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

function dailyFixture(n = 40) {
  const base = 1_700_000_000_000;
  const out = [];
  let price = 100;
  for (let i = 0; i < n; i += 1) {
    price += Math.sin(i / 3) * 2 + 0.3;
    const open = price - 0.6;
    out.push({
      ts: base + i * 86_400_000,
      open,
      high: Math.max(open, price) + 1.1,
      low: Math.min(open, price) - 0.9,
      close: price,
      volume: 5000 + (i % 11) * 400,
    });
  }
  return out;
}

function tail(values, keep = 60) {
  return values.slice(-keep);
}

function assertClose(actual, expected, label, tol = 1e-6) {
  assert.equal(actual.length, expected.length, `${label}: length`);
  for (let i = 0; i < expected.length; i += 1) {
    const e = expected[i];
    const a = actual[i];
    if (e == null) {
      assert.ok(a == null || !Number.isFinite(a), `${label}[${i}]: expected null, got ${a}`);
      continue;
    }
    assert.ok(a != null && Number.isFinite(a), `${label}[${i}]: expected ${e}, got ${a}`);
    assert.ok(Math.abs(a - e) <= tol, `${label}[${i}]: expected ${e}, got ${a} (diff ${Math.abs(a - e)})`);
  }
}

/* ------------------------------------------------------------ hand-checkable */

test('Donchian on a ramp is the window extreme', () => {
  const candles = Array.from({ length: 30 }, (_, i) => ({
    ts: i, open: i, close: i, high: i, low: i - 1, volume: 1,
  }));
  const { upper, lower } = donchian(candles, 5);
  assert.deepEqual(upper.slice(4, 8), [4, 5, 6, 7]);
  assert.deepEqual(lower.slice(4, 8), [-1, 0, 1, 2]);
  assert.equal(upper[3], null);
});

test('OBV only moves with the close, by the bar volume', () => {
  const closes = [10, 11, 10, 10];
  const vols = [5, 6, 7, 8];
  const candles = closes.map((c, i) => ({ ts: i, open: c, high: c, low: c, close: c, volume: vols[i] }));
  assert.deepEqual(obv(candles), [0, 6, -1, -1]);
});

test('Williams %R is 0 at the high and -100 at the low', () => {
  const candles = [
    { ts: 0, open: 9, high: 10, low: 8, close: 10, volume: 1 },
    { ts: 1, open: 9, high: 10, low: 8, close: 8, volume: 1 },
  ];
  const out = williamsR(candles, 1);
  assert.equal(out[0], 0);
  assert.equal(out[1], -100);
});

test('Stochastic %K is 100 when every close is the window high', () => {
  const candles = Array.from({ length: 6 }, (_, i) => ({
    ts: i, open: i, close: i, high: i, low: i - 1, volume: 1,
  }));
  const { k } = stochastic(candles, 3, 1, 1);
  assert.equal(k[4], 100);
});

test('CCI is 0 on a constant price', () => {
  const candles = Array.from({ length: 25 }, (_, i) => ({
    ts: i, open: 50, close: 50, high: 50, low: 50, volume: 1,
  }));
  assert.equal(cci(candles, 20)[24], 0);
});

test('MFI is 100 when every bar gains', () => {
  const candles = Array.from({ length: 20 }, (_, i) => ({
    ts: i, open: i, close: i, high: i + 1, low: i - 1, volume: 10,
  }));
  assert.equal(mfi(candles, 14)[19], 100);
});

test('classic pivots come from the previous session', () => {
  // Day one: H 10, L 4, C 7  -> P 7, R1 10, S1 4, R2 13, S2 1, R3 16, S3 -2.
  const day = (ts, close) => ({ ts, open: close, close, high: 10, low: 4, volume: 1 });
  const candles = [day(0, 7), day(86_400_000, 8), day(2 * 86_400_000, 9)];
  const { p, r1, s1, r2, s2, r3, s3 } = pivots(candles);
  assert.equal(p[0], null, 'no previous session on day one');
  assert.equal(p[1], 7);
  assert.equal(r1[1], 10);
  assert.equal(s1[1], 4);
  assert.equal(r2[1], 13);
  assert.equal(s2[1], 1);
  assert.equal(r3[1], 16);
  assert.equal(s3[1], -2);
});

test('Keltner basis is the EMA and the band is symmetric', () => {
  const candles = fixture(120);
  const { mid, upper, lower } = keltner(candles);
  const expected = ema(candles.map((c) => c.close), 20);
  assertClose(tail(mid), tail(expected), 'keltner.mid');
  for (let i = 30; i < candles.length; i += 1) {
    if (mid[i] == null || upper[i] == null) continue;
    const mid2 = (upper[i] + lower[i]) / 2;
    assert.ok(Math.abs(mid[i] - mid2) < 1e-9, `band not symmetric at ${i}`);
  }
});

test('PSAR stays outside the price range it is trending with', () => {
  const candles = fixture(200);
  const sar = psar(candles);
  let flips = 0;
  for (let i = 2; i < candles.length; i += 1) {
    if (sar[i] == null) continue;
    if (sar[i] <= candles[i].high && sar[i] >= candles[i].low) {
      // Inside the bar is only legal on the bar where the trend flipped.
      const prevAbove = sar[i - 1] >= candles[i - 1].high;
      const prevBelow = sar[i - 1] <= candles[i - 1].low;
      assert.ok(prevAbove || prevBelow, `SAR inside range at ${i} without a flip`);
      flips += 1;
    }
  }
  assert.ok(sar.slice(2).every((v) => v == null || Number.isFinite(v)), 'SAR finite');
  assert.ok(flips < candles.length / 2, 'SAR should not flip constantly');
});

test('Supertrend is single-sided and direction agrees with the side', () => {
  const candles = fixture(200);
  const { up, down, dir } = supertrend(candles);
  for (let i = 0; i < candles.length; i += 1) {
    assert.ok(!(up[i] != null && down[i] != null), `both sides at ${i}`);
    if (up[i] != null) assert.equal(dir[i], 1);
    if (down[i] != null) assert.equal(dir[i], -1);
  }
});

test('ADX and DI stay inside 0-100', () => {
  const { adx: line, plus, minus } = adx(fixture(200));
  for (const series of [line, plus, minus]) {
    for (const v of series) {
      if (v == null) continue;
      assert.ok(v >= 0 && v <= 100, `out of range: ${v}`);
    }
  }
  assert.ok(line.at(-1) != null, 'ADX should be warmed up');
});

/* ------------------------------------------------- independent Python parity */

test('indicator values match the Python reference', () => {
  const candles = fixture(REFERENCE.fixture.n);
  const daily = dailyFixture(REFERENCE.daily_fixture.n);
  const ref = REFERENCE.values;

  const stoch = stochastic(candles);
  assertClose(tail(stoch.k), ref.stoch.k, 'stoch.k');
  assertClose(tail(stoch.d), ref.stoch.d, 'stoch.d');

  const dm = adx(candles);
  assertClose(tail(dm.adx), ref.adx.adx, 'adx.adx');
  assertClose(tail(dm.plus), ref.adx.plus, 'adx.plus');
  assertClose(tail(dm.minus), ref.adx.minus, 'adx.minus');

  assertClose(tail(cci(candles)), ref.cci, 'cci');
  assertClose(tail(williamsR(candles)), ref.wpr, 'wpr');
  assertClose(tail(psar(candles)), ref.psar, 'psar');

  const st = supertrend(candles);
  assertClose(tail(st.up), ref.supertrend.up, 'supertrend.up');
  assertClose(tail(st.down), ref.supertrend.down, 'supertrend.down');

  const ich = ichimoku(candles);
  for (const key of ['tenkan', 'kijun', 'senkouA', 'senkouB', 'chikou']) {
    assertClose(tail(ich[key]), ref.ichimoku[key], `ichimoku.${key}`);
  }

  assertClose(tail(obv(candles)), ref.obv, 'obv');
  assertClose(tail(mfi(candles)), ref.mfi, 'mfi');

  const kc = keltner(candles);
  for (const key of ['mid', 'upper', 'lower']) assertClose(tail(kc[key]), ref.keltner[key], `keltner.${key}`);

  const dc = donchian(candles);
  for (const key of ['upper', 'lower', 'mid']) assertClose(tail(dc[key]), ref.donchian[key], `donchian.${key}`);

  const pv = pivots(daily);
  for (const key of ['p', 'r1', 's1', 'r2', 's2', 'r3', 's3']) {
    assertClose(tail(pv[key], 40), ref.pivots[key], `pivots.${key}`);
  }
});

/* --------------------------------------------------------------- registry glue */

test('each new study computes through the registry and warms up', () => {
  const ids = ['stoch', 'adx', 'cci', 'wpr', 'obv', 'mfi', 'keltner', 'donchian', 'ichimoku', 'supertrend', 'psar', 'pivots'];
  const indicators = Object.fromEntries(ids.map((id) => [id, true]));
  const candles = fixture(200);
  const daily = dailyFixture(40);

  for (const id of ids) {
    const study = STUDIES.find((s) => s.id === id);
    assert.ok(study, `${id} missing from the registry`);
    // Pivots need multiple sessions, so they run on the daily series.
    const rows = id === 'pivots' ? daily : candles;
    const cache = computeCache({ [id]: true }, { candles: rows, closes: rows.map((c) => c.close) });
    const value = cache[id];
    assert.ok(value != null, `${id} produced no value`);
    const series = study.plots.map((p) => (p.key ? value[p.key] : value));
    for (const s of series) {
      assert.ok(Array.isArray(s), `${id} plot is not an array`);
      assert.ok(s.some((v) => v != null), `${id} plot never produced a value`);
    }
  }
});
