/* Indicator math. Every function returns an array aligned 1:1 with the input. */

export function sma(values, period) {
  const out = new Array(values.length).fill(null);
  let sum = 0;
  let count = 0;
  for (let i = 0; i < values.length; i += 1) {
    const v = values[i];
    if (v == null) continue;
    sum += v;
    count += 1;
    if (i >= period) {
      const old = values[i - period];
      if (old != null) { sum -= old; count -= 1; }
    }
    if (i >= period - 1) out[i] = sum / period;
  }
  return out;
}

export function ema(values, period) {
  const out = new Array(values.length).fill(null);
  const k = 2 / (period + 1);
  let prev = null;
  let seedSum = 0;
  let seedCount = 0;
  for (let i = 0; i < values.length; i += 1) {
    const v = values[i];
    if (v == null) { out[i] = prev; continue; }
    if (prev == null) {
      seedSum += v;
      seedCount += 1;
      if (seedCount === period) { prev = seedSum / period; out[i] = prev; }
      continue;
    }
    prev = v * k + prev * (1 - k);
    out[i] = prev;
  }
  return out;
}

export function bollinger(values, period = 20, mult = 2) {
  const mid = sma(values, period);
  const upper = new Array(values.length).fill(null);
  const lower = new Array(values.length).fill(null);
  for (let i = period - 1; i < values.length; i += 1) {
    if (mid[i] == null) continue;
    let variance = 0;
    for (let j = i - period + 1; j <= i; j += 1) {
      const v = values[j];
      if (v == null) continue;
      variance += (v - mid[i]) ** 2;
    }
    const sd = Math.sqrt(variance / period);
    upper[i] = mid[i] + mult * sd;
    lower[i] = mid[i] - mult * sd;
  }
  return { mid, upper, lower };
}

/** Session-anchored VWAP: resets whenever the ET calendar day changes. */
export function vwap(candles) {
  const out = new Array(candles.length).fill(null);
  let pv = 0;
  let vol = 0;
  let day = '';
  for (let i = 0; i < candles.length; i += 1) {
    const c = candles[i];
    const current = new Date(c.ts).toLocaleDateString('en-US', { timeZone: 'America/New_York' });
    if (current !== day) { day = current; pv = 0; vol = 0; }
    const price = (c.high + c.low + c.close) / 3;
    const v = Math.max(0, c.volume || 0);
    pv += price * v;
    vol += v;
    out[i] = vol > 0 ? pv / vol : price;
  }
  return out;
}

export function rsi(values, period = 14) {
  const out = new Array(values.length).fill(null);
  if (values.length < period + 1) return out;
  let gain = 0;
  let loss = 0;
  for (let i = 1; i <= period; i += 1) {
    const delta = values[i] - values[i - 1];
    if (delta >= 0) gain += delta; else loss -= delta;
  }
  let avgGain = gain / period;
  let avgLoss = loss / period;
  out[period] = avgLoss === 0 ? 100 : 100 - 100 / (1 + avgGain / avgLoss);
  for (let i = period + 1; i < values.length; i += 1) {
    const delta = values[i] - values[i - 1];
    const g = delta > 0 ? delta : 0;
    const l = delta < 0 ? -delta : 0;
    avgGain = (avgGain * (period - 1) + g) / period;
    avgLoss = (avgLoss * (period - 1) + l) / period;
    out[i] = avgLoss === 0 ? 100 : 100 - 100 / (1 + avgGain / avgLoss);
  }
  return out;
}

export function macd(values, fast = 12, slow = 26, signalPeriod = 9) {
  const fastEma = ema(values, fast);
  const slowEma = ema(values, slow);
  const macdLine = values.map((_, i) => (
    fastEma[i] != null && slowEma[i] != null ? fastEma[i] - slowEma[i] : null
  ));
  const signal = ema(macdLine.map((v) => v ?? 0), signalPeriod).map((v, i) => (macdLine[i] == null ? null : v));
  const hist = macdLine.map((v, i) => (v != null && signal[i] != null ? v - signal[i] : null));
  return { macd: macdLine, signal, hist };
}

export function heikinAshi(candles) {
  const out = [];
  for (let i = 0; i < candles.length; i += 1) {
    const c = candles[i];
    const close = (c.open + c.high + c.low + c.close) / 4;
    const open = i === 0 ? (c.open + c.close) / 2 : (out[i - 1].open + out[i - 1].close) / 2;
    out.push({
      ...c,
      open,
      close,
      high: Math.max(c.high, open, close),
      low: Math.min(c.low, open, close),
    });
  }
  return out;
}

/** Average true range, mostly used for positioning labels. */
export function atr(candles, period = 14) {
  const trs = candles.map((c, i) => {
    if (i === 0) return c.high - c.low;
    const prev = candles[i - 1].close;
    return Math.max(c.high - c.low, Math.abs(c.high - prev), Math.abs(c.low - prev));
  });
  return sma(trs, period);
}

/** ET calendar parts for a timestamp. */
function etParts(ts) {
  const fmt = new Intl.DateTimeFormat('en-CA', {
    timeZone: 'America/New_York', year: 'numeric', month: '2-digit', day: '2-digit',
  });
  const [y, m, d] = fmt.format(new Date(ts)).split('-').map(Number);
  return { y, m, d };
}

/** Aggregate daily candles into weekly (Monday-anchored) or monthly buckets. */
export function aggregateCandles(candles, unit = 'week') {
  if (!Array.isArray(candles) || !candles.length) return [];
  const buckets = new Map();
  let order = [];
  for (const c of candles) {
    const { y, m, d } = etParts(c.ts);
    let key;
    if (unit === 'month') {
      key = `${y}-${String(m).padStart(2, '0')}`;
    } else {
      // Monday-anchored ISO-ish week key in ET.
      const day = new Date(Date.UTC(y, m - 1, d));
      const dow = (day.getUTCDay() + 6) % 7; // Monday = 0
      day.setUTCDate(day.getUTCDate() - dow);
      key = `${day.getUTCFullYear()}-${String(day.getUTCMonth() + 1).padStart(2, '0')}-${String(day.getUTCDate()).padStart(2, '0')}`;
    }
    let row = buckets.get(key);
    if (!row) {
      row = {
        ...c,
        ts: c.ts,
        open: c.open,
        high: c.high,
        low: c.low,
        close: c.close,
        volume: c.volume || 0,
      };
      buckets.set(key, row);
      order.push(key);
      continue;
    }
    row.high = Math.max(row.high, c.high);
    row.low = Math.min(row.low, c.low);
    row.close = c.close;
    row.volume = (row.volume || 0) + (c.volume || 0);
    row.ts = c.ts;
  }
  return order.map((key) => buckets.get(key));
}

/* --------------------------------------------------------------------------
 * Moving averages shared by the newer studies.
 * ------------------------------------------------------------------------ */

/** Wilder's smoothing (RMA): same shape as ema, alpha = 1/period. */
export function rma(values, period) {
  const out = new Array(values.length).fill(null);
  let prev = null;
  let seed = 0;
  let count = 0;
  for (let i = 0; i < values.length; i += 1) {
    const v = values[i];
    if (v == null) { out[i] = prev; continue; }
    if (prev == null) {
      seed += v;
      count += 1;
      if (count === period) { prev = seed / period; out[i] = prev; }
      continue;
    }
    prev = (prev * (period - 1) + v) / period;
    out[i] = prev;
  }
  return out;
}

/** Simple mean over a full window; null while any input in the window is null. */
function rollingMean(values, period) {
  const out = new Array(values.length).fill(null);
  for (let i = period - 1; i < values.length; i += 1) {
    let sum = 0;
    let ok = true;
    for (let j = i - period + 1; j <= i; j += 1) {
      const v = values[j];
      if (v == null) { ok = false; break; }
      sum += v;
    }
    if (ok) out[i] = sum / period;
  }
  return out;
}

/** Highest/lowest over a full window; null while incomplete. */
function rollingExtreme(values, period, pick) {
  const out = new Array(values.length).fill(null);
  for (let i = period - 1; i < values.length; i += 1) {
    let best = pick === 'max' ? -Infinity : Infinity;
    let ok = true;
    for (let j = i - period + 1; j <= i; j += 1) {
      const v = values[j];
      if (v == null) { ok = false; break; }
      if (pick === 'max' ? v > best : v < best) best = v;
    }
    if (ok) out[i] = best;
  }
  return out;
}

/** True range series, aligned with the candles. */
export function trueRange(candles) {
  return candles.map((c, i) => {
    if (i === 0) return c.high - c.low;
    const prev = candles[i - 1].close;
    return Math.max(c.high - c.low, Math.abs(c.high - prev), Math.abs(c.low - prev));
  });
}

/** Wilder ATR: RMA of true range (TradingView's ta.atr). */
export function atrWilder(candles, period = 14) {
  if (!candles.length) return [];
  return [null, ...rma(trueRange(candles).slice(1), period)];
}

/* ---------------------------------------------------------------- oscillators */

/** Stochastic: %K = SMA(rawK, smooth), %D = SMA(%K, d). */
export function stochastic(candles, period = 14, smooth = 3, dPeriod = 3) {
  const highs = candles.map((c) => c.high);
  const lows = candles.map((c) => c.low);
  const hh = rollingExtreme(highs, period, 'max');
  const ll = rollingExtreme(lows, period, 'min');
  const raw = candles.map((c, i) => {
    if (hh[i] == null || ll[i] == null) return null;
    const span = hh[i] - ll[i];
    return span === 0 ? 50 : ((c.close - ll[i]) / span) * 100;
  });
  const k = rollingMean(raw, smooth);
  const d = rollingMean(k, dPeriod);
  return { k, d };
}

/**
 * ADX / directional movement (Wilder). Returns the ADX plus both DI lines scaled
 * 0-100, so one pane can plot all three on a shared axis.
 */
export function adx(candles, period = 14) {
  const n = candles.length;
  const plusDM = new Array(n).fill(null);
  const minusDM = new Array(n).fill(null);
  const tr = trueRange(candles);

  for (let i = 1; i < n; i += 1) {
    const up = candles[i].high - candles[i - 1].high;
    const down = candles[i - 1].low - candles[i].low;
    plusDM[i] = up > down && up > 0 ? up : 0;
    minusDM[i] = down > up && down > 0 ? down : 0;
  }

  /** Wilder seed: sum over [start, start+period-1] / period, then recursive. */
  const wilder = (values, start) => {
    const out = new Array(n).fill(null);
    let sum = 0;
    let ready = false;
    for (let i = start; i < start + period; i += 1) sum += values[i] ?? 0;
    let prev = sum / period;
    out[start + period - 1] = prev;
    ready = true;
    for (let i = start + period; i < n; i += 1) {
      prev = (prev * (period - 1) + (values[i] ?? 0)) / period;
      out[i] = prev;
    }
    return ready ? out : out;
  };

  const trS = wilder(tr, 1);
  const plusS = wilder(plusDM, 1);
  const minusS = wilder(minusDM, 1);

  const plusDI = new Array(n).fill(null);
  const minusDI = new Array(n).fill(null);
  const dx = new Array(n).fill(null);
  for (let i = 0; i < n; i += 1) {
    if (trS[i] == null || trS[i] === 0) continue;
    plusDI[i] = (100 * plusS[i]) / trS[i];
    minusDI[i] = (100 * minusS[i]) / trS[i];
    const sum = plusDI[i] + minusDI[i];
    if (sum !== 0) dx[i] = (100 * Math.abs(plusDI[i] - minusDI[i])) / sum;
  }

  // ADX seeds on the first `period` DX readings, then Wilder-smooths.
  const adxLine = new Array(n).fill(null);
  const firstDx = dx.findIndex((v) => v != null);
  if (firstDx !== -1) {
    const seedEnd = firstDx + period - 1;
    if (seedEnd < n) {
      let sum = 0;
      let ok = true;
      for (let i = firstDx; i <= seedEnd; i += 1) {
        if (dx[i] == null) { ok = false; break; }
        sum += dx[i];
      }
      if (ok) {
        let prev = sum / period;
        adxLine[seedEnd] = prev;
        for (let i = seedEnd + 1; i < n; i += 1) {
          if (dx[i] == null) continue;
          prev = (prev * (period - 1) + dx[i]) / period;
          adxLine[i] = prev;
        }
      }
    }
  }

  return { adx: adxLine, plus: plusDI, minus: minusDI };
}

/** Commodity Channel Index. */
export function cci(candles, period = 20) {
  const tp = candles.map((c) => (c.high + c.low + c.close) / 3);
  const mean = rollingMean(tp, period);
  const out = new Array(candles.length).fill(null);
  for (let i = period - 1; i < candles.length; i += 1) {
    if (mean[i] == null) continue;
    let dev = 0;
    for (let j = i - period + 1; j <= i; j += 1) dev += Math.abs(tp[j] - mean[i]);
    dev /= period;
    out[i] = dev === 0 ? 0 : (tp[i] - mean[i]) / (0.015 * dev);
  }
  return out;
}

/** Williams %R, plotted as a negative 0..-100 value. */
export function williamsR(candles, period = 14) {
  const hh = rollingExtreme(candles.map((c) => c.high), period, 'max');
  const ll = rollingExtreme(candles.map((c) => c.low), period, 'min');
  return candles.map((c, i) => {
    if (hh[i] == null || ll[i] == null) return null;
    const span = hh[i] - ll[i];
    // Written close-first so a close at the high yields +0, not -0.
    return span === 0 ? -50 : (100 * (c.close - hh[i])) / span;
  });
}

/* ------------------------------------------------------------------ trend tools */

/**
 * Parabolic SAR. Clamped to the prior two extremes, the usual Pine behaviour, so
 * it never sits inside the recent range.
 */
export function psar(candles, step = 0.02, maxStep = 0.2) {
  const n = candles.length;
  const out = new Array(n).fill(null);
  if (!n) return out;
  out[0] = candles[0].low;

  let up = n > 1 ? candles[1].close >= candles[0].close : true;
  let sar = up ? candles[0].low : candles[0].high;
  let ep = up ? candles[0].high : candles[0].low;
  let af = step;

  for (let i = 1; i < n; i += 1) {
    const c = candles[i];
    let next = sar + af * (ep - sar);
    if (up) {
      if (i >= 2) next = Math.min(next, candles[i - 1].low, candles[i - 2].low);
      else next = Math.min(next, candles[i - 1].low);
      if (c.low < next) {
        up = false;
        next = ep;
        ep = c.low;
        af = step;
      } else if (c.high > ep) {
        ep = c.high;
        af = Math.min(maxStep, af + step);
      }
    } else {
      if (i >= 2) next = Math.max(next, candles[i - 1].high, candles[i - 2].high);
      else next = Math.max(next, candles[i - 1].high);
      if (c.high > next) {
        up = true;
        next = ep;
        ep = c.high;
        af = step;
      } else if (c.low < ep) {
        ep = c.low;
        af = Math.min(maxStep, af + step);
      }
    }
    sar = next;
    out[i] = sar;
  }
  return out;
}

/** Supertrend: returns the line split by direction so each side can be coloured. */
export function supertrend(candles, period = 10, mult = 3) {
  const n = candles.length;
  const atrW = atrWilder(candles, period);
  const upper = new Array(n).fill(null);
  const lower = new Array(n).fill(null);
  const line = new Array(n).fill(null);
  const dir = new Array(n).fill(null);

  let finalUpper = null;
  let finalLower = null;
  let trend = 1;

  for (let i = 0; i < n; i += 1) {
    if (atrW[i] == null) continue;
    const hl2 = (candles[i].high + candles[i].low) / 2;
    const bUpper = hl2 + mult * atrW[i];
    const bLower = hl2 - mult * atrW[i];

    finalUpper = finalUpper == null || bUpper < finalUpper || candles[i - 1].close > finalUpper ? bUpper : finalUpper;
    finalLower = finalLower == null || bLower > finalLower || candles[i - 1].close < finalLower ? bLower : finalLower;

    if (i > 0 && line[i - 1] != null) {
      if (candles[i].close > finalUpper) trend = 1;
      else if (candles[i].close < finalLower) trend = -1;
    }
    upper[i] = finalUpper;
    lower[i] = finalLower;
    line[i] = trend === 1 ? finalLower : finalUpper;
    dir[i] = trend;
  }

  const up = line.map((v, i) => (v != null && dir[i] === 1 ? v : null));
  const down = line.map((v, i) => (v != null && dir[i] === -1 ? v : null));
  return { up, down, dir };
}

/** Ichimoku cloud with the standard 26-bar displacements. */
export function ichimoku(candles, conversion = 9, base = 26, spanB = 52, shift = 26) {
  const n = candles.length;
  const highs = candles.map((c) => c.high);
  const lows = candles.map((c) => c.low);
  const hh = (p) => rollingExtreme(highs, p, 'max');
  const ll = (p) => rollingExtreme(lows, p, 'min');
  const mid = (p) => hh(p).map((h, i) => (h == null || ll(p)[i] == null ? null : (h + ll(p)[i]) / 2));

  const tenkan = mid(conversion);
  const kijun = mid(base);
  const senkouA = tenkan.map((v, i) => (v == null || kijun[i] == null ? null : (v + kijun[i]) / 2));
  const senkouB = mid(spanB);

  // Senkou spans are plotted `shift` bars ahead; Chikou `shift` bars behind.
  const forward = (values) => {
    const out = new Array(n).fill(null);
    for (let i = 0; i < n; i += 1) if (values[i] != null) out[Math.min(n - 1, i + shift)] = values[i];
    return out;
  };
  const backward = (values) => {
    const out = new Array(n).fill(null);
    for (let i = 0; i < n; i += 1) if (i >= shift) out[i - shift] = values[i];
    return out;
  };

  return {
    tenkan,
    kijun,
    senkouA: forward(senkouA),
    senkouB: forward(senkouB),
    chikou: backward(candles.map((c) => c.close)),
  };
}

/* ------------------------------------------------------------ volume / flow */

/** On-balance volume. */
export function obv(candles) {
  const out = new Array(candles.length).fill(null);
  let total = 0;
  for (let i = 0; i < candles.length; i += 1) {
    const vol = candles[i].volume || 0;
    if (i > 0) {
      const delta = candles[i].close - candles[i - 1].close;
      if (delta > 0) total += vol;
      else if (delta < 0) total -= vol;
    }
    out[i] = total;
  }
  return out;
}

/** Money Flow Index. */
export function mfi(candles, period = 14) {
  const tp = candles.map((c) => (c.high + c.low + c.close) / 3);
  const flow = candles.map((c, i) => tp[i] * Math.max(0, c.volume || 0));
  const out = new Array(candles.length).fill(null);
  for (let i = period; i < candles.length; i += 1) {
    let pos = 0;
    let neg = 0;
    for (let j = i - period + 1; j <= i; j += 1) {
      if (tp[j] > tp[j - 1]) pos += flow[j];
      else if (tp[j] < tp[j - 1]) neg += flow[j];
    }
    if (pos + neg === 0) out[i] = 50;
    else if (neg === 0) out[i] = 100;
    else out[i] = 100 - 100 / (1 + pos / neg);
  }
  return out;
}

/* --------------------------------------------------------------- channel tools */

/** Keltner channel: EMA basis with a Wilder ATR band. */
export function keltner(candles, period = 20, atrPeriod = 10, mult = 2) {
  const closes = candles.map((c) => c.close);
  const basis = ema(closes, period);
  const range = atrWilder(candles, atrPeriod);
  return {
    mid: basis,
    upper: basis.map((v, i) => (v == null || range[i] == null ? null : v + mult * range[i])),
    lower: basis.map((v, i) => (v == null || range[i] == null ? null : v - mult * range[i])),
  };
}

/** Donchian channel: rolling highest high / lowest low. */
export function donchian(candles, period = 20) {
  const upper = rollingExtreme(candles.map((c) => c.high), period, 'max');
  const lower = rollingExtreme(candles.map((c) => c.low), period, 'min');
  return {
    upper,
    lower,
    mid: upper.map((v, i) => (v == null || lower[i] == null ? null : (v + lower[i]) / 2)),
  };
}

/* ------------------------------------------------------------- session levels */

/**
 * Classic floor-trader pivots, computed from the previous ET session and held
 * flat through the current one. Values are null until one full session exists.
 */
export function pivots(candles) {
  const n = candles.length;
  const keys = ['p', 'r1', 's1', 'r2', 's2', 'r3', 's3'];
  const out = Object.fromEntries(keys.map((k) => [k, new Array(n).fill(null)]));

  let day = null;
  let prev = null; // { high, low, close } of the completed session
  let current = null;
  let levels = null;

  for (let i = 0; i < n; i += 1) {
    const c = candles[i];
    const d = new Date(c.ts).toLocaleDateString('en-US', { timeZone: 'America/New_York' });
    if (d !== day) {
      if (current) prev = current;
      current = { high: c.high, low: c.low, close: c.close };
      day = d;
      levels = null;
      if (prev) {
        const { high, low, close } = prev;
        const p = (high + low + close) / 3;
        levels = {
          p,
          r1: 2 * p - low,
          s1: 2 * p - high,
          r2: p + (high - low),
          s2: p - (high - low),
          r3: high + 2 * (p - low),
          s3: low - 2 * (high - p),
        };
      }
    } else {
      current.high = Math.max(current.high, c.high);
      current.low = Math.min(current.low, c.low);
      current.close = c.close;
    }
    if (levels) for (const k of keys) out[k][i] = levels[k];
  }
  return out;
}

