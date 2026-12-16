/* Indicator alert presets and labels.
 *
 * The server is the only evaluator (`app/services/expr.py`). This module keeps
 * the manager UI and the stored expression string in sync: a preset is just a
 * labelled expression, so a user can pick one and then edit the text.
 *
 * Grammar (see app/services/expr.py):
 *   series:  open high low close volume hl2 hlc3 ohlc4
 *   funcs:   sma ema wma rsi atr highest lowest stdev sum change roc bb_upper bb_lower abs min max cross_above cross_below
 *   ops:     + - * /  > < >= <= == !=  and or not
 */

export const ALERT_PRESETS = [
  {
    id: 'rsi-30',
    label: 'RSI(14) below 30',
    expression: 'rsi(close, 14) < 30',
    hint: 'Oversold; fires the first bar RSI drops under 30.',
  },
  {
    id: 'rsi-70',
    label: 'RSI(14) above 70',
    expression: 'rsi(close, 14) > 70',
    hint: 'Overbought; fires the first bar RSI rises over 70.',
  },
  {
    id: 'sma-50-up',
    label: 'Price crosses above SMA(50)',
    expression: 'cross_above(close, sma(close, 50))',
    hint: 'Medium-term trend change.',
  },
  {
    id: 'sma-50-down',
    label: 'Price crosses below SMA(50)',
    expression: 'cross_below(close, sma(close, 50))',
    hint: 'Medium-term trend break.',
  },
  {
    id: 'ema-200-up',
    label: 'Price crosses above EMA(200)',
    expression: 'cross_above(close, ema(close, 200))',
    hint: 'Long-term trend reclaim; needs 200 bars of history.',
  },
  {
    id: 'ema-200-down',
    label: 'Price crosses below EMA(200)',
    expression: 'cross_below(close, ema(close, 200))',
    hint: 'Long-term trend loss.',
  },
  {
    id: 'macd-up',
    label: 'MACD crosses above its signal line',
    expression:
      'cross_above(ema(close, 12) - ema(close, 26), ema(ema(close, 12) - ema(close, 26), 9))',
    hint: 'Momentum turning up.',
  },
  {
    id: 'volume-spike',
    label: 'Volume above 2× SMA(20)',
    expression: 'volume > sma(volume, 20) * 2',
    hint: 'Unusual participation on the latest bar.',
  },
  {
    id: 'atr-expansion',
    label: 'ATR(14) above 2% of price',
    expression: 'atr(14) > close * 0.02',
    hint: 'Volatility expanding relative to price.',
  },
  {
    id: 'bb-upper-break',
    label: 'Price crosses above upper Bollinger band (20, 2)',
    expression: 'cross_above(close, bb_upper(close, 20, 2))',
    hint: 'Close pushes above the upper band; a volatility breakout.',
  },
  {
    id: 'bb-lower-reclaim',
    label: 'Price crosses back above lower Bollinger band (20, 2)',
    expression: 'cross_above(close, bb_lower(close, 20, 2))',
    hint: 'Close recovers from below the lower band.',
  },
  {
    id: 'roc-surge',
    label: '10-bar rate of change above 5%',
    expression: 'roc(close, 10) > 5',
    hint: 'Price gained more than 5% over the last 10 bars.',
  },
  {
    id: 'wma-cross',
    label: 'WMA(20) rises above WMA(50)',
    expression: 'cross_above(wma(close, 20), wma(close, 50))',
    hint: 'Short-term weighted average crosses above the longer one.',
  },
];

export function presetById(id) {
  return ALERT_PRESETS.find((preset) => preset.id === id) || null;
}

const SERIES_LABEL = {
  close: 'Price', open: 'Open', high: 'High', low: 'Low',
  volume: 'Volume', hl2: 'HL/2', hlc3: 'HLC/3', ohlc4: 'OHLC/4',
};

/** Turn a stored expression into something a person can scan. */
export function prettifyExpression(expression) {
  const raw = String(expression || '').trim();
  if (!raw) return '';
  return raw
    .replace(/\bcross_above\(/gi, 'crosses above (')
    .replace(/\bcross_below\(/gi, 'crosses below (')
    .replace(/\b(sma|ema|wma|rsi|atr|highest|lowest|stdev|sum|change|roc)\(close,\s*(\d+)\)/gi, (_, fn, period) => `${fn.toUpperCase()}(${period})`)
    .replace(/\b(sma|ema|wma|rsi|atr|highest|lowest|stdev|sum|change|roc|bb_upper|bb_lower)\(/gi, (_, fn) => `${fn.toUpperCase()}(`)
    .replace(/\b(close|open|high|low|volume|hl2|hlc3|ohlc4)\b/gi, (token) => SERIES_LABEL[token.toLowerCase()] || token)
    .replace(/\s+/g, ' ')
    .trim();
}

/** One line for the alert list and the notification toast. */
export function alertCondition(alert, formatPrice = (value) => String(value)) {
  const kind = alert.kind || 'price';
  if (kind === 'indicator' || kind === 'expression') {
    return alert.note || prettifyExpression(alert.expression);
  }
  const level = formatPrice(alert.target);
  const crossed = alert.serverCondition && alert.serverCondition.startsWith('cross');
  if (alert.condition === 'below') return crossed ? `Crosses below ${level}` : `Falls below ${level}`;
  return crossed ? `Crosses above ${level}` : `Rises above ${level}`;
}

export function alertKindLabel(alert) {
  const kind = alert.kind || 'price';
  if (kind === 'indicator') return 'indicator';
  if (kind === 'expression') return 'expression';
  if (kind === 'drawing') return 'drawing';
  return 'price';
}
