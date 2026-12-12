/**
 * Non-time chart types.
 *
 * Each builder turns a time series into a synthetic bar series that lives in its
 * own index space. Downstream nothing changes: the engine still draws bar `i` at
 * `x(i)`, indicators still compute on the returned closes, and drawings still
 * resolve by timestamp (`_tIndex` picks the nearest bar).
 *
 * Every synthetic bar keeps the `ts` of the source candle that created or last
 * extended it, so the axis and drawings stay meaningful.
 *
 * Sizing: with no explicit parameter, brick/box/range size comes from the median
 * ATR(14) of the source series. That adapts to the instrument and to the
 * timeframe without a dialog, and it is deterministic, so screenshots and tests
 * do not drift.
 */

import { atr } from './indicators.js';

export const NON_TIME_TYPES = ['renko', 'kagi', 'linebreak', 'pf', 'range'];

export function isNonTime(type) {
  return NON_TIME_TYPES.includes(type);
}

/** Median of the finite values in a series. */
function median(values) {
  const clean = values.filter((v) => v != null && Number.isFinite(v) && v > 0).sort((a, b) => a - b);
  if (!clean.length) return null;
  const mid = clean.length >> 1;
  return clean.length % 2 ? clean[mid] : (clean[mid - 1] + clean[mid]) / 2;
}

/** Round to one significant figure, so 1.83 becomes 2 and 0.42 becomes 0.4. */
function niceNumber(value) {
  if (!Number.isFinite(value) || value <= 0) return 1;
  const pow = 10 ** Math.floor(Math.log10(value));
  const frac = value / pow;
  const step = frac >= 7 ? 10 : frac >= 3.5 ? 5 : frac >= 1.5 ? 2 : 1;
  return step * pow;
}

/** Default sizing parameter for a type, from median ATR(14). */
export function defaultParam(type, source) {
  const atrSeries = atr(source, 14);
  const base = median(atrSeries) ?? median(source.map((c) => c.high - c.low)) ?? 1;
  if (type === 'renko') return niceNumber(base);
  if (type === 'range') return niceNumber(base * 1.5);
  if (type === 'pf') return niceNumber(base * 0.7);
  if (type === 'linebreak') return 3; // lines to reverse
  if (type === 'kagi') return 0.5; // fraction of median ATR that reverses a line
  return null;
}

function bar(ts, open, high, low, close, volume, extra = {}) {
  return {
    ts,
    open,
    high,
    low,
    close,
    volume: volume || 0,
    ...extra,
  };
}

/* ------------------------------------------------------------------- Renko */

/**
 * Traditional Renko: a new brick appears only when price moves a full brick
 * beyond the last brick's edge. Only one direction can print per source bar,
 * which is what makes Renko immune to time noise.
 */
export function renko(source, brick) {
  if (!source.length) return [];
  const B = brick || defaultParam('renko', source);
  const bars = [];
  let anchor = source[0].close;

  for (const c of source) {
    if (c.high - anchor >= B) {
      const count = Math.floor((c.high - anchor) / B);
      for (let n = 0; n < count; n += 1) {
        const open = anchor;
        anchor += B;
        bars.push(bar(c.ts, open, anchor, open, anchor, c.volume / count, { btype: 'renko' }));
      }
    } else if (anchor - c.low >= B) {
      const count = Math.floor((anchor - c.low) / B);
      for (let n = 0; n < count; n += 1) {
        const open = anchor;
        anchor -= B;
        bars.push(bar(c.ts, open, open, anchor, anchor, c.volume / count, { btype: 'renko' }));
      }
    }
  }

  // With a range too small for one brick there is nothing honest to draw; fall
  // back to a single brick at the last price so the chart is not blank.
  if (!bars.length) {
    const last = source[source.length - 1].close;
    bars.push(bar(source[source.length - 1].ts, last, last, last, last, 0, { btype: 'renko' }));
  }
  return bars;
}

/* -------------------------------------------------------------- Range bars */

/**
 * Range bars: each bar covers exactly `range` of price. Price walks O -> H ->
 * L -> C inside the source candle; every time a boundary is reached the bar
 * closes there and a new one opens.
 */
export function rangeBars(source, range) {
  if (!source.length) return [];
  const R = range || defaultParam('range', source);
  const bars = [];

  let open = source[0].open;
  let high = open;
  let low = open;
  let close = open;
  let ts = source[0].ts;
  let volume = 0;

  const emit = (barLow, barHigh, at) => {
    bars.push(bar(ts, Math.min(barHigh, Math.max(barLow, open)), barHigh, barLow, at, volume, {
      btype: 'range',
    }));
  };

  for (const c of source) {
    volume += c.volume || 0;
    ts = c.ts;
    // Walk the candle's path. A bar closes the instant its span reaches R, at
    // whichever extreme completed it, which keeps every completed bar exactly R
    // tall no matter where the open sat inside it.
    for (const p of [c.open, c.high, c.low, c.close]) {
      let guard = 0;
      while (guard < 1000) {
        guard += 1;
        if (p >= high) {
          high = p;
          if (high - low >= R) {
            const bottom = high - R;
            emit(bottom, high, high);
            open = high;
            low = high;
            volume = 0;
            continue;
          }
        } else if (p <= low) {
          low = p;
          if (high - low >= R) {
            const top = low + R;
            emit(low, top, low);
            open = low;
            high = low;
            volume = 0;
            continue;
          }
        }
        break;
      }
      close = p;
    }
  }

  // The final bar is still forming; it is legitimately shorter than R.
  if (high > low || close !== open) bars.push(bar(ts, open, high, low, close, volume, { btype: 'range' }));
  return bars;
}

/* ------------------------------------------------------------ Line break */

/**
 * N-line break: a column extends while price makes new extremes, and reverses
 * only after price breaks the extreme of the previous N columns.
 */
export function lineBreak(source, lines = 3) {
  if (!source.length) return [];
  const cols = [];

  const newCol = (c, dir) => {
    cols.push({
      ts: c.ts,
      dir,
      open: dir > 0 ? c.low : c.high,
      high: c.high,
      low: c.low,
      close: dir > 0 ? c.high : c.low,
    });
  };

  for (const c of source) {
    if (!cols.length) {
      newCol(c, c.close >= c.open ? 1 : -1);
      continue;
    }
    const last = cols[cols.length - 1];
    if (last.dir > 0) {
      if (c.high > last.high) {
        last.high = c.high;
        last.close = c.high;
        last.ts = c.ts;
        continue;
      }
      const window = cols.slice(-lines);
      const breakLow = Math.min(...window.map((col) => col.low));
      if (c.low < breakLow) {
        cols.push({
          ts: c.ts, dir: -1, open: breakLow, high: breakLow, low: c.low, close: c.low,
        });
      }
    } else {
      if (c.low < last.low) {
        last.low = c.low;
        last.close = c.low;
        last.ts = c.ts;
        continue;
      }
      const window = cols.slice(-lines);
      const breakHigh = Math.max(...window.map((col) => col.high));
      if (c.high > breakHigh) {
        cols.push({
          ts: c.ts, dir: 1, open: breakHigh, high: c.high, low: breakHigh, close: c.high,
        });
      }
    }
  }

  return cols.map((col) => bar(col.ts, col.open, col.high, col.low, col.close, 0, {
    btype: 'linebreak', dir: col.dir,
  }));
}

/* ------------------------------------------------------------------- Kagi */

/**
 * Kagi: one vertical line per swing. A line thickens (yang) while the trend
 * holds and thins (yin) when price penetrates the previous shoulder. The
 * reversal threshold is a fraction of median ATR, which is the closest thing to
 * a universal default here.
 */
export function kagi(source, threshold) {
  if (!source.length) return [];
  const atrSeries = atr(source, 14);
  const base = median(atrSeries) ?? 1;
  const T = (threshold ?? 0.5) * base;

  const bars = [];
  let dir = source.length > 1 && source[1].close >= source[0].close ? 1 : -1;
  let turn = source[0].close; // price where the current line started
  let extreme = source[0].close; // furthest price reached in this direction
  let start = 0;

  const emit = () => {
    if (start === 0 && extreme === source[0].close) return;
    const open = turn;
    const close = extreme;
    bars.push(bar(source[start]?.ts ?? source[0].ts, open, Math.max(open, close), Math.min(open, close), close, 0, {
      btype: 'kagi', dir,
    }));
  };

  for (let i = 1; i < source.length; i += 1) {
    const p = source[i].close;
    if (dir > 0) {
      if (p > extreme) {
        extreme = p;
      } else if (extreme - p >= T) {
        // Yang ends at the high; the new yin line starts there.
        emit();
        dir = -1;
        turn = extreme;
        extreme = p;
        start = i;
      }
    } else if (p < extreme) {
      extreme = p;
    } else if (p - extreme >= T) {
      emit();
      dir = 1;
      turn = extreme;
      extreme = p;
      start = i;
    }
  }
  emit();

  if (!bars.length) {
    const p = source[source.length - 1].close;
    bars.push(bar(source[source.length - 1].ts, p, p, p, p, 0, { btype: 'kagi', dir }));
  }
  return bars;
}

/* --------------------------------------------------------- Point & Figure */

/**
 * Point & figure: columns of X (rising) and O (falling) on a fixed box grid,
 * with a reversal of `reversal` boxes required to switch columns.
 */
export function pointFigure(source, boxSize, reversal = 3) {
  if (!source.length) return [];
  const B = boxSize || defaultParam('pf', source);
  const cols = [];

  const snap = () => {
    const lo = Math.min(bottom, top);
    const hi = Math.max(bottom, top);
    // The topmost glyph occupies box `hi`, so its drawn extent reaches
    // (hi + 1) * B; the price scale must include that or the top row clips.
    return bar(ts, dir > 0 ? lo * B : hi * B, (hi + 1) * B, lo * B, dir > 0 ? hi * B : lo * B, 0, {
      btype: 'pf', dir, from: lo, to: hi, box: B,
    });
  };

  // Current column, in box indices. An X column only grows upward and an O
  // column only grows downward. A column ends when price reverses by at least
  // `reversal` boxes, and the next column starts one box back from the old
  // extreme. A single source bar may extend a column or start a reversal, never
  // both, which is what keeps the column count linear in the input.
  let dir = 1;
  let top = Math.floor(source[0].close / B);
  let bottom = top;
  let ts = source[0].ts;

  for (const c of source) {
    const hiB = Math.floor(c.high / B);
    const loB = Math.floor(c.low / B);
    if (dir > 0) {
      if (hiB > top) { top = hiB; ts = c.ts; continue; }
      if (top - loB >= reversal) {
        cols.push(snap());
        dir = -1;
        top -= 1;
        bottom = loB;
        ts = c.ts;
      }
      continue;
    }
    if (loB < bottom) { bottom = loB; ts = c.ts; continue; }
    if (hiB - bottom >= reversal) {
      cols.push(snap());
      dir = 1;
      bottom += 1;
      top = hiB;
      ts = c.ts;
    }
  }
  cols.push(snap());
  return cols;
}

/* ------------------------------------------------------------- dispatcher */

/**
 * Build the bar space for a chart type. Time-based types return the source
 * untouched, so the common path stays free of transforms.
 */
export function buildBars(type, source, params = {}) {
  switch (type) {
    case 'renko': return renko(source, params.renko);
    case 'range': return rangeBars(source, params.range);
    case 'linebreak': return lineBreak(source, params.lines ?? 3);
    case 'kagi': return kagi(source, params.kagi);
    case 'pf': return pointFigure(source, params.pf, params.reversal ?? 3);
    default: return source;
  }
}
