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

