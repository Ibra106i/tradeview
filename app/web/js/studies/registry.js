/**
 * Study registry.
 *
 * A study is data, not code paths in chart.js: what it computes, which series
 * it plots, and whether it lives on the price axis or its own pane. chart.js
 * owns pixels; this file owns meaning.
 *
 * Adding an indicator should mean adding one descriptor here. If a study needs
 * a new visual primitive (histogram, levels, band), add it to the shared
 * painters rather than special-casing it in the draw loop.
 *
 * `paint` selects the renderer:
 *   'line'   generic plots/levels/histogram renderer (new studies use this)
 *   'rsi'    bespoke RSI pane: fixed 0-100 scale, 30/70 bands, 50 dashed
 *   'macd'   bespoke MACD pane: zero line, histogram, two lines
 *   'volume' bespoke volume pane: candle-coloured bars
 */

import {
  sma, ema, bollinger, vwap, rsi, macd,
  stochastic, adx, cci, williamsR, psar, supertrend, ichimoku,
  obv, mfi, keltner, donchian, pivots,
} from '../indicators.js';

/**
 * Bottom-up pane order. The first three preserve the pre-registry layout;
 * anything appended stacks above them, so adding a study never moves an
 * existing pane on screen.
 */
export const SEPARATE_ORDER = [
  'macd', 'rsi', 'volume',
  'stoch', 'adx', 'cci', 'wpr', 'obv', 'mfi',
];

export const STUDIES = [
  // --- overlays on the price axis -------------------------------------------
  {
    id: 'sma20',
    label: 'SMA 20',
    kind: 'overlay',
    compute: ({ closes }) => sma(closes, 20),
    plots: [{ color: 'sma20', width: 1.4 }],
  },
  {
    id: 'sma50',
    label: 'SMA 50',
    kind: 'overlay',
    compute: ({ closes }) => sma(closes, 50),
    plots: [{ color: 'sma50', width: 1.4 }],
  },
  {
    id: 'ema21',
    label: 'EMA 21',
    kind: 'overlay',
    compute: ({ closes }) => ema(closes, 21),
    plots: [{ color: 'ema21', width: 1.3 }],
  },
  {
    id: 'bb',
    label: 'BB 20 2',
    kind: 'overlay',
    compute: ({ closes }) => bollinger(closes, 20, 2),
    // Filled channel drawn before the lines.
    band: ['upper', 'lower'],
    // Draw order matches the pre-registry chart: mid, then the two edges.
    plots: [
      { key: 'mid', color: 'gold', alpha: 0.4, width: 1, dash: [3, 3] },
      { key: 'upper', color: 'bb', width: 1 },
      { key: 'lower', color: 'bb', width: 1 },
    ],
  },
  {
    id: 'vwap',
    label: 'VWAP',
    kind: 'overlay',
    compute: ({ candles }) => vwap(candles),
    plots: [{ color: 'vwap', width: 1.2, dash: [5, 4] }],
  },

  // --- channel overlays ------------------------------------------------------
  {
    id: 'keltner',
    menuLabel: 'Keltner Channels (20,2)',
    label: 'Keltner 20 2',
    kind: 'overlay',
    compute: ({ candles }) => keltner(candles),
    band: ['upper', 'lower'],
    bandColor: 'channelFill',
    plots: [
      { key: 'mid', color: 'sma20', width: 1.1, dash: [4, 3] },
      { key: 'upper', color: 'channel', width: 1 },
      { key: 'lower', color: 'channel', width: 1 },
    ],
  },
  {
    id: 'donchian',
    menuLabel: 'Donchian Channel (20)',
    label: 'Donchian 20',
    kind: 'overlay',
    compute: ({ candles }) => donchian(candles),
    plots: [
      { key: 'upper', color: 'compare2', width: 1 },
      { key: 'lower', color: 'compare2', width: 1 },
      { key: 'mid', color: 'compare2', alpha: 0.35, width: 1, dash: [2, 3] },
    ],
  },
  {
    id: 'ichimoku',
    menuLabel: 'Ichimoku Cloud (9,26,52)',
    label: 'Ichimoku',
    kind: 'overlay',
    compute: ({ candles }) => ichimoku(candles),
    band: ['senkouA', 'senkouB'],
    bandColor: 'cloudFill',
    plots: [
      { key: 'tenkan', color: 'ichimokuA', width: 1.1 },
      { key: 'kijun', color: 'ichimokuB', width: 1.1 },
      { key: 'senkouA', color: 'ichimokuA', alpha: 0.45, width: 1 },
      { key: 'senkouB', color: 'ichimokuB', alpha: 0.45, width: 1 },
      { key: 'chikou', color: 'muted', width: 1, dash: [3, 3] },
    ],
  },
  {
    id: 'supertrend',
    menuLabel: 'Supertrend (10,3)',
    label: 'Supertrend 10 3',
    kind: 'overlay',
    compute: ({ candles }) => supertrend(candles),
    plots: [
      { key: 'up', color: 'up', width: 1.6 },
      { key: 'down', color: 'down', width: 1.6 },
    ],
  },
  {
    id: 'psar',
    menuLabel: 'Parabolic SAR (0.02,0.2)',
    label: 'PSAR',
    kind: 'overlay',
    compute: ({ candles }) => psar(candles),
    plots: [{ color: 'psar', style: 'dots' }],
  },
  {
    id: 'pivots',
    menuLabel: 'Pivot Points (classic)',
    label: 'Pivots',
    kind: 'overlay',
    compute: ({ candles }) => pivots(candles),
    plots: [
      { key: 'p', color: 'sma20', width: 1 },
      { key: 'r1', color: 'down', width: 1, dash: [4, 4] },
      { key: 's1', color: 'up', width: 1, dash: [4, 4] },
      { key: 'r2', color: 'down', alpha: 0.5, width: 1, dash: [2, 4] },
      { key: 's2', color: 'up', alpha: 0.5, width: 1, dash: [2, 4] },
      { key: 'r3', color: 'down', alpha: 0.35, width: 1, dash: [1, 4] },
      { key: 's3', color: 'up', alpha: 0.35, width: 1, dash: [1, 4] },
    ],
  },

  // --- separate panes --------------------------------------------------------
  {
    id: 'macd',
    label: 'MACD 12 26 9',
    kind: 'pane',
    ratio: 0.16,
    min: 62,
    paint: 'macd',
    compute: ({ closes }) => macd(closes),
  },
  {
    id: 'rsi',
    label: 'RSI 14',
    kind: 'pane',
    ratio: 0.15,
    min: 58,
    paint: 'rsi',
    compute: ({ closes }) => rsi(closes, 14),
  },
  {
    id: 'volume',
    label: 'Volume',
    kind: 'pane',
    ratio: 0.12,
    min: 40,
    paint: 'volume',
    compute: () => null,
    // Legacy default: volume is drawn unless explicitly switched off.
    defaultOn: true,
    offValue: false,
  },
  {
    id: 'stoch',
    menuLabel: 'Stochastic (14,3,3)',
    label: 'Stoch 14 3 3',
    kind: 'pane',
    ratio: 0.12,
    min: 48,
    paint: 'line',
    compute: ({ candles }) => stochastic(candles),
    levels: [20, 80],
    plots: [
      { key: 'k', color: 'stochK', width: 1.2 },
      { key: 'd', color: 'stochD', width: 1.1, dash: [3, 2] },
    ],
  },
  {
    id: 'adx',
    menuLabel: 'ADX / DMI (14)',
    label: 'ADX 14',
    kind: 'pane',
    ratio: 0.12,
    min: 48,
    paint: 'line',
    compute: ({ candles }) => adx(candles),
    levels: [25],
    plots: [
      { key: 'adx', color: 'adx', width: 1.4 },
      { key: 'plus', color: 'up', width: 1 },
      { key: 'minus', color: 'down', width: 1 },
    ],
  },
  {
    id: 'cci',
    menuLabel: 'CCI (20)',
    label: 'CCI 20',
    kind: 'pane',
    ratio: 0.12,
    min: 48,
    paint: 'line',
    compute: ({ candles }) => ({ cci: cci(candles) }),
    levels: [-100, 0, 100],
    plots: [{ key: 'cci', color: 'cci', width: 1.3 }],
  },
  {
    id: 'wpr',
    menuLabel: 'Williams %R (14)',
    label: 'W%R 14',
    kind: 'pane',
    ratio: 0.11,
    min: 44,
    paint: 'line',
    compute: ({ candles }) => ({ wr: williamsR(candles) }),
    levels: [-80, -20],
    plots: [{ key: 'wr', color: 'wpr', width: 1.3 }],
  },
  {
    id: 'obv',
    menuLabel: 'On-Balance Volume',
    label: 'OBV',
    kind: 'pane',
    ratio: 0.12,
    min: 48,
    paint: 'line',
    compute: ({ candles }) => ({ obv: obv(candles) }),
    plots: [{ key: 'obv', color: 'obv', width: 1.3 }],
  },
  {
    id: 'mfi',
    menuLabel: 'Money Flow Index (14)',
    label: 'MFI 14',
    kind: 'pane',
    ratio: 0.11,
    min: 44,
    paint: 'line',
    compute: ({ candles }) => ({ mfi: mfi(candles) }),
    levels: [20, 80],
    plots: [{ key: 'mfi', color: 'mfi', width: 1.3 }],
  },
];

const BY_ID = new Map(STUDIES.map((study) => [study.id, study]));

export function getStudy(id) {
  return BY_ID.get(id);
}

/** Is a study switched on, honouring each study's own off convention? */
export function isEnabled(study, indicators) {
  const value = indicators[study.id];
  if (study.offValue === undefined) return Boolean(value);
  return value !== study.offValue;
}

export function activeStudies(indicators = {}) {
  return STUDIES.filter((study) => isEnabled(study, indicators));
}

/** Pane studies in stable bottom-up order. */
export function paneStudies(indicators = {}) {
  const on = activeStudies(indicators).filter((study) => study.kind === 'pane');
  return SEPARATE_ORDER.map((id) => on.find((study) => study.id === id)).filter(Boolean);
}

export function overlayStudies(indicators = {}) {
  return activeStudies(indicators).filter((study) => study.kind === 'overlay');
}

/**
 * Compute every active study once, keyed by id, so paint and legend share a
 * single result. Returns the same shape chart.js previously built by hand.
 */
export function computeCache(indicators, { candles, closes }) {
  const cache = { closes };
  for (const study of activeStudies(indicators)) {
    cache[study.id] = study.compute({ candles, closes });
  }
  return cache;
}

/**
 * Flatten a study's result into drawable series.
 * A study whose compute returns an array uses `key: null`.
 */
export function seriesOf(study, value) {
  return study.plots.map((plot) => ({
    ...plot,
    values: plot.key == null ? value : value?.[plot.key],
  }));
}
