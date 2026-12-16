/* Tradeview chart engine — dependency-free canvas rendering.
   Candles / hollow / bars / line / area / Heikin Ashi, volume, SMA, EMA,
   Bollinger, VWAP, RSI, MACD, compare overlay, drawings, crosshair, zoom/pan. */

import { clamp, fmtQuote, fmtSigned, fmtPct, fmtVolume } from './util.js';
import { heikinAshi } from './indicators.js';
import { layoutPanes } from './studies/layout.js';
import { buildBars, isNonTime } from './chart-types.js';
import { visibleBars } from './replay.js';
import { paneStudies, overlayStudies, computeCache, seriesOf } from './studies/registry.js';
import {
  newDrawingId, drawingSlots, moveDrawing, setDrawingAnchor,
} from './drawing-model.js';

const C = {
  bg0: '#070b08',
  bg1: '#0a100c',
  grid: 'rgba(255,255,255,0.045)',
  gridStrong: 'rgba(216,178,90,0.10)',
  axis: '#5f6b62',
  axisText: '#8d998f',
  up: '#4ec38a',
  down: '#e2695f',
  upFill: 'rgba(78,195,138,0.16)',
  downFill: 'rgba(226,105,95,0.14)',
  gold: '#d8b25a',
  goldBright: '#f3dfa4',
  forest: '#63c795',
  white: '#f2f5ef',
  muted: '#5f6b62',
  sma20: '#d8b25a',
  sma50: '#63c795',
  ema21: '#cfd8cd',
  bb: 'rgba(216,178,90,0.5)',
  bbFill: 'rgba(216,178,90,0.055)',
  vwap: '#f3dfa4',
  rsi: '#d8b25a',
  macdLine: '#63c795',
  macdSignal: '#d8b25a',
  compare: '#7fd0f5',
  compare2: '#c79bff',
  draw: '#e7c777',
  crosshair: 'rgba(242,245,239,0.32)',
  channel: '#63c795',
  channelFill: 'rgba(99,199,149,0.045)',
  cloudFill: 'rgba(127,208,245,0.055)',
  ichimokuA: '#7fd0f5',
  ichimokuB: '#e2695f',
  psar: '#d8b25a',
  stochK: '#7fd0f5',
  stochD: '#e2a03f',
  adx: '#c79bff',
  cci: '#c79bff',
  wpr: '#d8b25a',
  obv: '#7fd0f5',
  mfi: '#63c795',
};

const TF_FMT = {
  '1m': { time: true },
  '5m': { time: true },
  '15m': { time: true },
  '30m': { time: true },
  '1h': { time: true },
  '1d': { time: false },
  '1w': { time: false },
  '1M': { time: false },
};

/* Daily bars are stamped at ET midnight (05:00Z in winter), so dates must be
   rendered in New York time or a US user west of ET sees the previous day. */
const ET_TZ = 'America/New_York';
const etFmt = (opts) => new Intl.DateTimeFormat('en-US', { timeZone: ET_TZ, ...opts });
const ET_MONTH = etFmt({ month: 'short' });
const ET_DAY = etFmt({ day: 'numeric' });
const ET_YEAR2 = etFmt({ year: '2-digit' });
const ET_MONTH_YEAR = etFmt({ month: 'short', year: '2-digit' });
const ET_MONTH_DAY = etFmt({ month: 'short', day: 'numeric' });
const ET_DATE = etFmt({ month: 'short', day: 'numeric', year: 'numeric' });
const ET_DATE_TIME = etFmt({ month: 'short', day: 'numeric', year: 'numeric', hour: '2-digit', minute: '2-digit' });
const ET_TOOLTIP = etFmt({ weekday: 'short', month: 'short', day: 'numeric', year: 'numeric' });
const ET_TOOLTIP_TIME = etFmt({ weekday: 'short', month: 'short', day: 'numeric', year: 'numeric', hour: '2-digit', minute: '2-digit' });

function hexA(hex, alpha) {
  if (hex.startsWith('rgba') || hex.startsWith('rgb')) return hex;
  const n = parseInt(hex.slice(1), 16);
  const r = (n >> 16) & 255;
  const g = (n >> 8) & 255;
  const b = n & 255;
  return `rgba(${r},${g},${b},${alpha})`;
}

function niceStep(range, target) {
  const raw = range / target;
  const pow = 10 ** Math.floor(Math.log10(raw || 1));
  const frac = raw / pow;
  let mult = 1;
  if (frac >= 7.5) mult = 10;
  else if (frac >= 3.5) mult = 5;
  else if (frac >= 1.5) mult = 2;
  return mult * pow;
}

export class Chart {
  constructor(canvas, wrap, legendEl, tipEl, opts = {}) {
    this.canvas = canvas;
    this.wrap = wrap;
    this.legendEl = legendEl;
    this.tipEl = tipEl;
    this.opts = opts;
    this.ctx = canvas.getContext('2d');
    this.source = []; // time series as fetched; `data` is the active bar space
    this.data = []; // bars the engine draws: source, or synthetic for non-time types
    this.chartParams = {}; // optional overrides for renko/range/pf sizing
    this.meta = { symbol: '', tf: '1d', adjusted: true, stale: false };
    this.type = 'candles';
    this.indicators = {};
    this.log = false;
    this.compare = null; // {symbol, series:[{ts, close}]}
    this.compare2 = null;
    this.tool = 'cursor';
    this.drawings = [];
    this.magnet = false;
    this.selectedId = null;
    this._pending = null; // staged multi-click drawing (channel, pitchfork)
    this._drawDrag = null; // active drag of a selected drawing or its anchor
    this.printDrawings = [];
    this.position = null; // {qty, avgCost, takeProfit, stopLoss, marketValue, pnl}
    this.draft = null;
    this.measure = null;
    this.hoverIndex = null;
    this.replay = null; // active replay clock, or null; see setReplay
    this.pointer = null;
    this.drag = null;
    this.pointers = new Map();
    this.visible = 140;
    this.offset = 0;
    this.intro = null;
    this.raf = 0;
    this.dirty = true;
    this.onDrawingsChange = opts.onDrawingsChange || (() => {});
    this.onToolChange = opts.onToolChange || (() => {});
    this.onStatus = opts.onStatus || (() => {});
    this.onReplaySeek = opts.onReplaySeek || null;
    this.onDrawingPick = opts.onDrawingPick || null;
    this._labelBoxes = [];
    this.indicatorCache = null;
    this._bind();
    this._observe();
    this._loop();
  }

  /* --------------------------------------------------------------- public API */
  setMeta(meta) { this.meta = { ...this.meta, ...meta }; }

  // Prices on this chart are in the quote currency; London is in pence.
  _fmtPrice(value, digits = 2) { return fmtQuote(value, this.meta.currency, digits); }

  setData(candles, meta = {}, { fit = true } = {}) {
    this.source = Array.isArray(candles) ? candles : [];
    this._rebuild();
    this.meta = { ...this.meta, ...meta };
    this.indicatorCache = null;
    this._ephemeral = null;
    this.draft = null;
    this.hoverIndex = null;
    if (fit) this.fit();
    this.dirty = true;
  }

  /**
   * Arm, update or clear replay.
   *
   * The full series stays in `source`; `data` is rebuilt from the bars up to
   * the cursor, so indicators, the price scale, drawings and the legend can
   * only ever see the past. The viewport stays anchored to the replay head and
   * keeps the current zoom level.
   */
  setReplay(state) {
    this.replay = state?.active ? { ...state } : null;
    this._rebuild();
    this.offset = 0;
    // The zoom level is deliberately untouched: at the start of a replay the
    // head sits at the left edge and the chart fills in as it advances.
    this.visible = Math.max(15, this.visible);
    this.hoverIndex = null;
    this.dirty = true;
  }

  setCompare(series, symbol = '') {
    this.compare = series && series.length ? { symbol, series } : null;
    this.indicatorCache = null;
    this.dirty = true;
  }

  setCompare2(series, symbol = '') {
    this.compare2 = series && series.length ? { symbol, series } : null;
    this.dirty = true;
  }

  clearCompare() { this.compare = null; this.compare2 = null; this.dirty = true; }

  /**
   * Switch chart type. Non-time types rebuild the bar space from the source
   * series, so the number of drawable bars changes and the view refits.
   */
  setType(type) {
    this.type = type;
    this._rebuild();
    this.fit();
    this.dirty = true;
  }

  /** Sizing overrides for synthetic chart types, e.g. { renko: 2 }. */
  setChartParams(params) {
    this.chartParams = { ...this.chartParams, ...params };
    this._rebuild();
    this.fit();
    this.dirty = true;
  }

  /** Rebuild the drawable bar space; invalidates every computed study. */
  _rebuild() {
    // Replay slices here rather than at the renderer, so every downstream
    // consumer (studies, axis, drawings) inherits the same cutoff.
    this.data = buildBars(this.type, visibleBars(this.source, this.replay), this.chartParams);
    this.indicatorCache = null;
    this._ephemeral = null;
  }

  setIndicators(indicators) { this.indicators = { ...indicators }; this.indicatorCache = null; this.dirty = true; }

  setLog(on) { this.log = !!on; this.dirty = true; }

  setDrawings(list) {
    this.drawings = Array.isArray(list) ? list.slice() : [];
    if (this.selectedId && !this.drawings.some((d) => d.id === this.selectedId)) {
      this.selectedId = null;
    }
    this.dirty = true;
  }

  /** Snap new anchors to the nearest open/high/low/close of the hovered bar. */
  setMagnet(on) { this.magnet = !!on; this.dirty = true; }

  selectDrawing(id) { this.selectedId = id || null; this.dirty = true; }

  updateDrawing(id, patch) {
    const previous = this.drawings;
    const next = previous.map((drawing) => (
      drawing.id === id ? { ...drawing, ...patch } : drawing
    ));
    this.drawings = next;
    this.onDrawingsChange(next, previous);
    this.dirty = true;
  }

  removeDrawing(id) {
    const previous = this.drawings;
    const next = previous.filter((drawing) => drawing.id !== id);
    if (next.length === previous.length) return;
    this.drawings = next;
    this.onDrawingsChange(next, previous);
    this.dirty = true;
  }

  // Paper position overlay: entry, take-profit and stop-loss price lines.
  setPosition(position) {
    this.position = position && position.qty ? position : null;
    this.dirty = true;
  }

  setTool(tool) {
    this.tool = tool;
    this.draft = null;
    this.measure = null;
    this._pending = null;
    this.canvas.style.cursor = tool === 'cursor' ? 'crosshair' : 'crosshair';
    this.onToolChange(tool);
    this.dirty = true;
  }

  fit() {
    const len = this.data.length;
    if (!len) { this.visible = 1; this.offset = 0; return; }
    // Synthetic bar spaces have no time meaning, so a time-based bar count is
    // arbitrary. Fewer bars keep bricks and Kagi lines wide enough to read;
    // range bars are price-uniform and look right at a normal density.
    const prefer = isNonTime(this.type)
      ? (this.type === 'range' ? 150 : 80)
      : (['1d', '1w', '1M'].includes(this.meta.tf) ? 180 : 120);
    this.visible = Math.min(len, prefer);
    this.offset = 0;
    this.dirty = true;
  }

  zoom(factor, anchorRatio = 0.5) {
    if (!this.data.length) return;
    const maxVisible = Math.max(20, this.data.length + 20);
    const before = this.visible;
    const next = clamp(this.visible * factor, 15, maxVisible);
    if (next === before) return;
    // keep the bar under the anchor ratio fixed
    const end = this.data.length - this.offset;
    const start = end - before;
    const anchorIndex = start + before * anchorRatio;
    const newStart = anchorIndex - next * anchorRatio;
    this.visible = next;
    this.offset = clamp(this.data.length - (newStart + next), 0, Math.max(0, this.data.length - Math.min(next, this.data.length)));
    this.dirty = true;
  }

  panBars(bars) {
    if (!this.data.length) return;
    const maxOffset = Math.max(0, this.data.length - Math.min(this.visible, this.data.length));
    this.offset = clamp(this.offset + bars, 0, maxOffset);
    this.dirty = true;
  }

  scrollToEnd() { this.offset = 0; this.dirty = true; }

  async snapshot() {
    this._draw(true);
    const out = document.createElement('canvas');
    const ratio = 2;
    out.width = this.cssW * ratio;
    out.height = this.cssH * ratio;
    const ctx = out.getContext('2d');
    ctx.fillStyle = C.bg0;
    ctx.fillRect(0, 0, out.width, out.height);
    ctx.drawImage(this.canvas, 0, 0, out.width, out.height);
    ctx.fillStyle = 'rgba(243,223,164,0.92)';
    ctx.font = '600 15px Inter, sans-serif';
    ctx.fillText(`${this.meta.symbol} · ${this.meta.tf} · Tradeview`, 24, 30);
    const stamp = new Date().toLocaleString('en-US');
    ctx.fillStyle = 'rgba(141,153,143,0.9)';
    ctx.font = '11px Inter, sans-serif';
    ctx.fillText(stamp, 24, 48);
    return new Promise((resolve) => out.toBlob(resolve, 'image/png'));
  }

  destroy() {
    cancelAnimationFrame(this.raf);
    this.resizeObserver?.disconnect();
  }

  /* --------------------------------------------------------------- internals */
  _bind() {
    this.canvas.addEventListener('pointerdown', (e) => this._down(e));
    this.canvas.addEventListener('pointermove', (e) => this._move(e));
    this.canvas.addEventListener('pointerup', (e) => this._up(e));
    this.canvas.addEventListener('pointercancel', (e) => this._up(e));
    this.canvas.addEventListener('pointerleave', () => this._leave());
    this.canvas.addEventListener('wheel', (e) => this._wheel(e), { passive: false });
    this.canvas.addEventListener('dblclick', () => this.fit());
    this.canvas.addEventListener('keydown', (e) => this._key(e));
    this.canvas.addEventListener('contextmenu', (e) => e.preventDefault());
    window.addEventListener('resize', () => this.resize());
  }

  _observe() {
    this.resizeObserver = new ResizeObserver(() => this.resize());
    this.resizeObserver.observe(this.wrap);
    this.resize();
  }

  _loop() {
    const tick = () => {
      if (this.dirty) {
        this.dirty = false;
        this._draw();
      }
      this.raf = requestAnimationFrame(tick);
    };
    this.raf = requestAnimationFrame(tick);
  }

  resize() {
    if (!this.wrap) return;
    const rect = this.wrap.getBoundingClientRect();
    if (!rect.width || !rect.height) return;
    this.cssW = Math.floor(rect.width);
    this.cssH = Math.floor(rect.height);
    const dpr = Math.min(window.devicePixelRatio || 1, 2.5);
    this.dpr = dpr;
    this.canvas.width = Math.floor(this.cssW * dpr);
    this.canvas.height = Math.floor(this.cssH * dpr);
    this.canvas.style.width = `${this.cssW}px`;
    this.canvas.style.height = `${this.cssH}px`;
    this.dirty = true;
  }

  /* ------------------------------------------------------------------- layout */
  _layout() {
    const W = this.cssW || 600;
    const H = this.cssH || 400;
    const L = layoutPanes({ width: W, height: H, panes: paneStudies(this.indicators) });
    // Active pane descriptors, reused by the draw loop and the legend.
    this.panes = paneStudies(this.indicators);
    return L;
  }

  _visibleSlice() {
    const len = this.data.length;
    if (!len) return { start: 0, end: 0, count: 0 };
    const endF = Math.max(0, len - this.offset);
    let startF = endF - this.visible;
    if (startF < 0) startF = 0;
    let end = Math.min(len, Math.ceil(endF));
    if (end - startF < 1) end = Math.min(len, startF + 1);
    return { start: Math.floor(startF), end, count: this.visible };
  }

  _prepare() {
    // Heikin Ashi is a bar transform, not a chart type: it stays on the source
    // series. Non-time bars are already synthetic and must not be smoothed.
    const candles = this.type === 'heikin' && !isNonTime(this.type) ? heikinAshi(this.data) : this.data;
    const closes = candles.map((c) => c.close);
    if (!this.indicatorCache) {
      this.indicatorCache = computeCache(this.indicators, { candles, closes });
    }
    return { candles, cache: this.indicatorCache };
  }

  /* --------------------------------------------------------------------- draw */
  _draw(snapshot = false) {
    const ctx = this.ctx;
    if (!ctx || !this.cssW) return;
    ctx.setTransform(this.dpr, 0, 0, this.dpr, 0, 0);
    const L = this._layout();
    this.layout = L;
    const W = L.W; const H = L.H;

    // background
    const bg = ctx.createLinearGradient(0, 0, 0, H);
    bg.addColorStop(0, C.bg0);
    bg.addColorStop(1, C.bg1);
    ctx.fillStyle = bg;
    ctx.fillRect(0, 0, W, H);

    if (!this.data.length) {
      ctx.fillStyle = C.axisText;
      ctx.font = '12px Inter, sans-serif';
      ctx.textAlign = 'center';
      ctx.fillText('No data', W / 2, H / 2);
      return;
    }

    const { start, end } = this._visibleSlice();
    const { candles, cache } = this._prepare();
    const visible = candles.slice(start, end);
    if (!visible.length) return;

    let lo = Infinity; let hi = -Infinity;
    for (const c of visible) {
      if (c.low < lo) lo = c.low;
      if (c.high > hi) hi = c.high;
    }
    const overlays = [
      cache.sma20, cache.sma50, cache.ema21,
      cache.bb?.upper, cache.bb?.lower, cache.vwap,
      cache.compareEq, cache.compare2Eq,
    ];
    for (const arr of overlays) {
      if (!arr) continue;
      for (let i = start; i < end; i += 1) {
        const v = arr[i];
        if (v == null || !Number.isFinite(v)) continue;
        if (v < lo) lo = v;
        if (v > hi) hi = v;
      }
    }
    if (!Number.isFinite(lo) || !Number.isFinite(hi)) { lo = 0; hi = 1; }
    if (hi === lo) { hi *= 1.01; lo *= 0.99; }
    const pad = (hi - lo) * 0.07;
    lo -= pad; hi += pad;
    if (lo <= 0) lo = Math.min(hi * 0.01, 0.01);
    this.priceRange = { lo, hi };

    const barW = L.plotW / Math.max(1, end - start);
    const x = (i) => L.left + (i - start + 0.5) * barW;
    const y = (p) => {
      if (this.log) {
        const lhi = Math.log(hi); const llo = Math.log(lo);
        return L.main.top + ((lhi - Math.log(p)) / (lhi - llo)) * (L.main.bottom - L.main.top);
      }
      return L.main.top + ((hi - p) / (hi - lo)) * (L.main.bottom - L.main.top);
    };
    this.scale = { x, y, barW, start, end };

    this._grid(ctx, L, lo, hi, start, end, y, x);

    // volume pane (drawn under the series, as before)
    if (L.panes.volume) this._volume(ctx, L.panes.volume, candles, start, end, x, barW);

    // price series
    this._series(ctx, L.main, candles, start, end, x, y, barW);

    // registry overlays, in declaration order
    for (const study of overlayStudies(this.indicators)) {
      const value = cache[study.id];
      if (value == null) continue;
      if (study.band) {
        this._band(ctx, value[study.band[0]], value[study.band[1]], start, end, x, y, C[study.bandColor ?? 'bbFill']);
      }
      for (const { values, color, alpha, width, dash, style } of seriesOf(study, value)) {
        if (!values) continue;
        const stroke = alpha ? hexA(C[color], alpha) : C[color];
        if (style === 'dots') this._dots(ctx, values, start, end, x, y, stroke);
        else this._line(ctx, values, start, end, x, y, stroke, width, dash);
      }
    }

    // compare overlays
    if (this.compare) this._compareLine(ctx, this.compare, candles, start, end, x, y, C.compare);
    if (this.compare2) this._compareLine(ctx, this.compare2, candles, start, end, x, y, C.compare2);

    // remaining study panes (RSI, MACD, and anything registered later)
    for (const study of this.panes) {
      if (study.id === 'volume') continue;
      const rect = L.panes[study.id];
      if (!rect) continue;
      this._studyPane(ctx, L, rect, study, cache[study.id], start, end, x, barW);
    }

    // last price marker
    const last = candles[candles.length - 1];
    const prevClose = this.meta.previousClose ?? candles[candles.length - 2]?.close;
    const up = prevClose == null ? true : last.close >= prevClose;
    this._priceMarker(ctx, L, y, last.close, up, prevClose);

    // paper position (entry / TP / SL)
    if (this.position) this._positionOverlay(ctx, L, y, last.close);

    // drawings
    this._drawings(ctx, L, x, y, start, end, candles);

    // replay head: a dashed edge where the known history stops
    if (this.replay?.active) this._replayCursor(ctx, L, x);

    // crosshair + tooltip
    if (this.pointer && !this.drag && this.hoverIndex != null) {
      this._crosshair(ctx, L, candles, start, end, x, y, lo, hi);
    }

    // legend
    this._legend(candles, cache, start, end);
  }

  _grid(ctx, L, lo, hi, start, end, y, x) {
    ctx.save();
    ctx.font = '10px "SF Mono", ui-monospace, monospace';
    ctx.textBaseline = 'middle';
    ctx.textAlign = 'left';
    const steps = 5;
    for (let i = 0; i <= steps; i += 1) {
      const p = lo + ((hi - lo) * i) / steps;
      const py = Math.round(y(p)) + 0.5;
      if (py < L.main.top || py > L.main.bottom) continue;
      ctx.strokeStyle = C.grid;
      ctx.beginPath();
      ctx.moveTo(L.left, py);
      ctx.lineTo(L.right, py);
      ctx.stroke();
      ctx.fillStyle = C.axis;
      ctx.fillText(this._fmtPrice(p, p >= 100 ? 0 : 2), L.right + 6, py);
    }
    // vertical time grid
    const count = Math.max(2, Math.min(7, Math.floor(L.plotW / 130)));
    ctx.textAlign = 'center';
    ctx.textBaseline = 'top';
    // The floating drawing rail (.draw-rail) overlays the left edge of the
    // plot, so the first tick, which is left-aligned at the plot edge, would be
    // painted underneath it. Push it clear of the rail.
    const RAIL_INSET = 48;
    let lastLabelX = -Infinity;
    for (let i = 0; i <= count; i += 1) {
      const idx = start + Math.round(((end - start - 1) * i) / count);
      if (idx >= this.data.length) continue;
      const px = Math.round(x(idx)) + 0.5;
      ctx.strokeStyle = C.grid;
      ctx.beginPath();
      ctx.moveTo(px, L.main.top);
      ctx.lineTo(px, L.panes.volume ? L.panes.volume.bottom : L.main.bottom);
      ctx.stroke();
      const stamp = this._fmtAxis(this.data[idx].ts);
      const first = i === 0;
      const labelX = first ? Math.max(L.left + 2, RAIL_INSET) : px;
      // The first tick sits on the plot edge; centre-aligning it clips the text.
      ctx.textAlign = first ? 'left' : 'center';
      ctx.fillStyle = C.axis;
      if (labelX - lastLabelX < 24) continue;
      lastLabelX = labelX;
      ctx.fillText(stamp, labelX, (L.panes.volume ? L.panes.volume.bottom : L.main.bottom) + 7);
    }
    // pane borders
    ctx.strokeStyle = C.grid;
    ctx.textAlign = 'left';
    if (L.panes.volume) {
      ctx.strokeStyle = 'rgba(255,255,255,0.055)';
      ctx.beginPath(); ctx.moveTo(L.left, L.panes.volume.top - 4); ctx.lineTo(L.right, L.panes.volume.top - 4); ctx.stroke();
      ctx.fillStyle = C.axis;
      ctx.font = '9px Inter, sans-serif';
      ctx.fillText('Volume', L.left + 2, L.panes.volume.top + 8);
    }
    if (L.panes.rsi) {
      ctx.strokeStyle = 'rgba(255,255,255,0.055)';
      ctx.beginPath(); ctx.moveTo(L.left, L.panes.rsi.top - 4); ctx.lineTo(L.right, L.panes.rsi.top - 4); ctx.stroke();
    }
    ctx.restore();
  }

  _fmtAxis(ts) {
    const d = new Date(ts);
    const tf = this.meta.tf;
    if (TF_FMT[tf]?.time) {
      return d.toLocaleTimeString('en-US', { hour: '2-digit', minute: '2-digit', timeZone: ET_TZ });
    }
    // Aggregated bars span years, so spell the year out instead of repeating months.
    if (tf === '1M') {
      return `${ET_MONTH.format(d)} '${ET_YEAR2.format(d)}`;
    }
    if (tf === '1w') {
      return `${ET_MONTH.format(d)} ${ET_DAY.format(d)} '${ET_YEAR2.format(d)}`;
    }
    if (this.visible > 700 && ET_MONTH.format(d) === 'Jan') {
      return ET_MONTH_YEAR.format(d);
    }
    // Synthetic bar spaces (Renko, Kagi, P&F) compress years onto one screen,
    // where a bare month/day looks like it is going backwards. Same for any
    // window wide enough to cross New Year.
    if (isNonTime(this.type) || this._axisYearSpan() > 1) {
      return `${ET_MONTH_DAY.format(d)} '${ET_YEAR2.format(d)}`;
    }
    return ET_MONTH_DAY.format(d);
  }

  /** Number of calendar years the visible bars touch; 1 when unknown. */
  _axisYearSpan() {
    const { start, end } = this._visibleSlice();
    const first = this.data[start];
    const last = this.data[Math.max(start, end - 1)];
    if (!first || !last) return 1;
    return new Date(last.ts).getFullYear() - new Date(first.ts).getFullYear() + 1;
  }

  _volume(ctx, pane, candles, start, end, x, barW) {
    let max = 0;
    for (let i = start; i < end; i += 1) max = Math.max(max, this.data[i]?.volume || 0);
    if (!max) return;
    const bw = Math.max(1, Math.min(barW * 0.68, 14));
    for (let i = start; i < end; i += 1) {
      const c = this.data[i];
      if (!c) continue;
      const v = c.volume || 0;
      const h = (v / max) * (pane.bottom - pane.top - 8);
      const up = c.close >= c.open;
      ctx.fillStyle = up ? 'rgba(78,195,138,0.4)' : 'rgba(226,105,95,0.38)';
      const px = x(i) - bw / 2;
      ctx.fillRect(px, pane.bottom - h, bw, h);
    }
  }

  _series(ctx, pane, candles, start, end, x, y, barW) {
    const type = this.type;
    if (type === 'renko') return this._renko(ctx, candles, start, end, x, y, barW);
    if (type === 'linebreak') return this._lineBreak(ctx, candles, start, end, x, y, barW);
    if (type === 'kagi') return this._kagi(ctx, candles, start, end, x, y, barW);
    if (type === 'pf') return this._pointFigure(ctx, candles, start, end, x, y, barW);
    if (type === 'line') {
      this._line(ctx, candles.map((c) => c.close), start, end, x, y, C.gold, 1.6);
      return;
    }
    if (type === 'area') {
      const closes = candles.map((c) => c.close);
      ctx.beginPath();
      let started = false;
      for (let i = start; i < end; i += 1) {
        const px = x(i); const py = y(closes[i]);
        if (!started) { ctx.moveTo(px, py); started = true; } else ctx.lineTo(px, py);
      }
      ctx.lineTo(x(end - 1), pane.bottom);
      ctx.lineTo(x(start), pane.bottom);
      ctx.closePath();
      const g = ctx.createLinearGradient(0, pane.top, 0, pane.bottom);
      g.addColorStop(0, 'rgba(216,178,90,0.28)');
      g.addColorStop(1, 'rgba(63,157,114,0.015)');
      ctx.fillStyle = g;
      ctx.fill();
      this._line(ctx, closes, start, end, x, y, C.goldBright, 1.6);
      return;
    }
    if (type === 'bars') {
      const bw = Math.max(1, barW * 0.6);
      for (let i = start; i < end; i += 1) {
        const c = candles[i];
        const up = c.close >= c.open;
        ctx.strokeStyle = up ? C.up : C.down;
        ctx.lineWidth = Math.max(1, Math.min(1.4, barW * 0.12));
        const cx = Math.round(x(i)) + 0.5;
        ctx.beginPath();
        ctx.moveTo(cx, y(c.high));
        ctx.lineTo(cx, y(c.low));
        ctx.stroke();
        ctx.beginPath();
        ctx.moveTo(cx - bw / 2, y(c.open));
        ctx.lineTo(cx, y(c.open));
        ctx.lineTo(cx, y(c.close));
        ctx.lineTo(cx + bw / 2, y(c.close));
        ctx.stroke();
      }
      return;
    }
    const bw = Math.max(1, Math.min(barW * 0.66, 18));
    for (let i = start; i < end; i += 1) {
      const c = candles[i];
      const up = c.close >= c.open;
      const cx = x(i);
      ctx.strokeStyle = up ? C.up : C.down;
      ctx.lineWidth = Math.max(1, Math.min(1.2, barW * 0.1));
      const wickX = Math.round(cx) + 0.5;
      ctx.beginPath();
      ctx.moveTo(wickX, y(c.high));
      ctx.lineTo(wickX, y(c.low));
      ctx.stroke();
      const bodyTop = y(Math.max(c.open, c.close));
      const bodyBottom = y(Math.min(c.open, c.close));
      const h = Math.max(1, bodyBottom - bodyTop);
      if (type === 'hollow' && up) {
        ctx.strokeStyle = C.up;
        ctx.lineWidth = 1;
        ctx.strokeRect(Math.round(cx - bw / 2) + 0.5, Math.round(bodyTop) + 0.5, Math.max(1, bw - 1), Math.max(1, h - 1));
      } else {
        ctx.fillStyle = up ? C.up : C.down;
        ctx.fillRect(cx - bw / 2, bodyTop, bw, h);
      }
    }
  }

  _line(ctx, values, start, end, x, y, color, width = 1.4, dash = null) {
    if (!values) return;
    ctx.save();
    ctx.beginPath();
    ctx.strokeStyle = color;
    ctx.lineWidth = width;
    ctx.lineJoin = 'round';
    if (dash) ctx.setLineDash(dash);
    let started = false;
    for (let i = start; i < end; i += 1) {
      const v = values[i];
      if (v == null || !Number.isFinite(v)) { started = false; continue; }
      const px = x(i); const py = y(v);
      if (!started) { ctx.moveTo(px, py); started = true; } else ctx.lineTo(px, py);
    }
    ctx.stroke();
    ctx.restore();
  }

  _band(ctx, upper, lower, start, end, x, y, fill = C.bbFill) {
    ctx.save();
    ctx.beginPath();
    let started = false;
    for (let i = start; i < end; i += 1) {
      if (upper[i] == null) continue;
      const px = x(i); const py = y(upper[i]);
      if (!started) { ctx.moveTo(px, py); started = true; } else ctx.lineTo(px, py);
    }
    for (let i = end - 1; i >= start; i -= 1) {
      if (lower[i] == null) continue;
      ctx.lineTo(x(i), y(lower[i]));
    }
    ctx.closePath();
    ctx.fillStyle = fill;
    ctx.fill();
    ctx.restore();
  }

  /** Scatter plot, used by Parabolic SAR and future point studies. */
  _dots(ctx, values, start, end, x, y, color, radius = 1.8) {
    if (!values) return;
    ctx.save();
    ctx.fillStyle = color;
    for (let i = start; i < end; i += 1) {
      const v = values[i];
      if (v == null || !Number.isFinite(v)) continue;
      ctx.beginPath();
      ctx.arc(x(i), y(v), radius, 0, Math.PI * 2);
      ctx.fill();
    }
    ctx.restore();
  }

  /* ------------------------------------------------- non-time chart renderers */

  /** Renko bricks: body only, no wick, outline plus a faint fill. */
  _renko(ctx, candles, start, end, x, y, barW) {
    const bw = Math.max(1, Math.min(barW * 0.9, 26));
    for (let i = start; i < end; i += 1) {
      const c = candles[i];
      if (!c) continue;
      const up = c.close >= c.open;
      const top = y(Math.max(c.open, c.close));
      const bottom = y(Math.min(c.open, c.close));
      const h = Math.max(1, bottom - top);
      const left = x(i) - bw / 2;
      ctx.fillStyle = up ? 'rgba(78,195,138,0.10)' : 'rgba(226,105,95,0.10)';
      ctx.fillRect(left, top, bw, h);
      ctx.strokeStyle = up ? C.up : C.down;
      ctx.lineWidth = 1;
      ctx.strokeRect(left + 0.5, top + 0.5, Math.max(1, bw - 1), Math.max(1, h - 1));
    }
  }

  /** N-line break: one thick vertical column per swing, with an open tick. */
  _lineBreak(ctx, candles, start, end, x, y, barW) {
    const bw = Math.max(1, barW * 0.5);
    for (let i = start; i < end; i += 1) {
      const c = candles[i];
      if (!c) continue;
      const up = c.dir > 0;
      const cx = x(i);
      ctx.strokeStyle = up ? C.up : C.down;
      ctx.lineWidth = Math.max(1.6, Math.min(3, barW * 0.22));
      ctx.beginPath();
      ctx.moveTo(cx, y(c.high));
      ctx.lineTo(cx, y(c.low));
      ctx.stroke();
      // Opening tick points back toward the previous column.
      ctx.lineWidth = 1.2;
      ctx.beginPath();
      ctx.moveTo(cx, y(c.open));
      ctx.lineTo(cx - bw, y(c.open));
      ctx.stroke();
    }
  }

  /** Kagi: alternating thick/thin vertical lines joined at the turning price. */
  _kagi(ctx, candles, start, end, x, y, barW) {
    ctx.save();
    ctx.lineCap = 'butt';
    for (let i = start; i < end; i += 1) {
      const c = candles[i];
      if (!c) continue;
      const up = c.dir > 0;
      ctx.strokeStyle = up ? C.up : C.down;
      ctx.lineWidth = up ? 2.2 : 1.1;
      ctx.beginPath();
      ctx.moveTo(x(i), y(c.open));
      ctx.lineTo(x(i), y(c.close));
      ctx.stroke();
      // Horizontal join to the previous line at the turning price.
      if (i > start) {
        const prev = candles[i - 1];
        ctx.lineWidth = 1.1;
        ctx.beginPath();
        ctx.moveTo(x(i - 1), y(prev.close));
        ctx.lineTo(x(i), y(c.open));
        ctx.stroke();
      }
    }
    ctx.restore();
  }

  /** Point & figure: X columns for rising, O columns for falling. */
  _pointFigure(ctx, candles, start, end, x, y, barW) {
    const bw = Math.max(2, Math.min(barW * 0.78, 20));
    for (let i = start; i < end; i += 1) {
      const c = candles[i];
      if (!c) continue;
      const box = c.box || 1;
      const col = x(i);
      const from = Math.min(c.from, c.to);
      const to = Math.max(c.from, c.to);
      ctx.strokeStyle = c.dir > 0 ? C.up : C.down;
      ctx.lineWidth = 1.2;
      for (let k = from; k <= to; k += 1) {
        const top = y((k + 1) * box);
        const bottom = y(k * box);
        const midY = (top + bottom) / 2;
        const halfX = bw / 2;
        const halfY = Math.max(1, (bottom - top) / 2 - 1);
        ctx.beginPath();
        if (c.dir > 0) {
          ctx.moveTo(col - halfX, midY - halfY);
          ctx.lineTo(col + halfX, midY + halfY);
          ctx.moveTo(col + halfX, midY - halfY);
          ctx.lineTo(col - halfX, midY + halfY);
        } else {
          ctx.ellipse(col, midY, halfX, halfY, 0, 0, Math.PI * 2);
        }
        ctx.stroke();
      }
    }
  }

  /** Dashed edge plus a REPLAY tag at the last known bar. */
  _replayCursor(ctx, L, x) {
    const last = this.data.length - 1;
    if (last < 0) return;
    const px = Math.round(x(last)) + 0.5;
    ctx.save();
    ctx.strokeStyle = 'rgba(216,178,90,0.55)';
    ctx.setLineDash([3, 3]);
    ctx.beginPath();
    ctx.moveTo(px, L.main.top);
    ctx.lineTo(px, L.main.bottom);
    ctx.stroke();
    ctx.setLineDash([]);
    const label = 'REPLAY';
    ctx.font = '9px "SF Mono", ui-monospace, monospace';
    const w = Math.round(ctx.measureText(label).width) + 10;
    // Bottom of the price pane and left of the cursor: the top-right corner is
    // already claimed by the last-price marker, and the legend owns top-left.
    const bx = Math.max(L.left + 3, px - w - 6);
    const by = L.main.bottom - 19;
    ctx.fillStyle = 'rgba(216,178,90,0.92)';
    ctx.fillRect(bx, by, w, 15);
    ctx.fillStyle = '#070b08';
    ctx.textAlign = 'center';
    ctx.textBaseline = 'middle';
    ctx.fillText(label, bx + w / 2, by + 7.5);
    ctx.restore();
  }

  _compareLine(ctx, cmp, candles, start, end, x, y, color) {
    const byTs = new Map(cmp.series.map((row) => [new Date(row.ts).getTime(), row.close]));
    const first = candles[start]?.close;
    const base = cmp.series[0]?.close ?? 1;
    const points = [];
    for (let i = start; i < end; i += 1) {
      const price = byTs.get(new Date(candles[i].ts).getTime());
      if (price == null) { points.push(null); continue; }
      points.push(first * (price / base));
    }
    this._line(ctx, points, start, end, x, y, color, 1.3, [4, 3]);
  }

  /** Dispatch a pane study to its renderer. */
  _studyPane(ctx, L, rect, study, value, start, end, x, barW) {
    if (value == null) return;
    switch (study.paint) {
      case 'rsi':
        this._rsiPane(ctx, L, rect, value, start, end, x, barW, study);
        break;
      case 'macd':
        this._macdPane(ctx, L, rect, value, start, end, x, barW, study);
        break;
      case 'line':
      default:
        this._linePane(ctx, L, rect, study, value, start, end, x, barW);
        break;
    }
  }

  /**
   * Generic pane renderer: plots, levels, optional zero line and histogram.
   * New separate-pane studies use this so they need no draw code.
   */
  _linePane(ctx, L, rect, study, value, start, end, x, barW) {
    const series = seriesOf(study, value);
    let lo = Infinity;
    let hi = -Infinity;
    for (const { values } of series) {
      if (!values) continue;
      for (let i = start; i < end; i += 1) {
        const v = values[i];
        if (v == null) continue;
        if (v < lo) lo = v;
        if (v > hi) hi = v;
      }
    }
    for (const level of study.levels ?? []) {
      if (level < lo) lo = level;
      if (level > hi) hi = level;
    }
    if (!Number.isFinite(lo) || !Number.isFinite(hi)) return;
    if (lo === hi) { lo -= 1; hi += 1; }
    const pad = (hi - lo) * 0.06;
    lo -= pad; hi += pad;

    const py = (v) => rect.top + ((hi - v) / (hi - lo)) * (rect.bottom - rect.top - 6) + 3;
    ctx.save();

    for (const level of study.levels ?? []) {
      ctx.strokeStyle = 'rgba(255,255,255,0.08)';
      ctx.setLineDash([2, 4]);
      ctx.beginPath();
      ctx.moveTo(L.left, py(level));
      ctx.lineTo(L.right, py(level));
      ctx.stroke();
    }
    ctx.setLineDash([]);

    if (study.histogram) {
      const key = study.histogram;
      const values = series.find((s) => s.key === key)?.values ?? value?.[key];
      const zero = py(0);
      const bw = Math.max(1, Math.min(barW * 0.5, 8));
      if (values) {
        for (let i = start; i < end; i += 1) {
          const v = values[i];
          if (v == null) continue;
          ctx.fillStyle = v >= 0 ? 'rgba(78,195,138,0.45)' : 'rgba(226,105,95,0.42)';
          const top = Math.min(py(v), zero);
          ctx.fillRect(x(i) - bw / 2, top, bw, Math.max(1, Math.abs(py(v) - zero)));
        }
      }
    }

    for (const { values, color, alpha, width, dash } of series) {
      if (!values) continue;
      this._line(ctx, values, start, end, x, py, alpha ? hexA(C[color], alpha) : C[color], width, dash);
    }

    ctx.fillStyle = C.axis;
    ctx.font = '9px Inter, sans-serif';
    ctx.textAlign = 'left';
    ctx.fillText(study.label ?? study.id, L.left + 2, rect.top + 8);
    ctx.restore();
  }

  _rsiPane(ctx, L, pane, values, start, end, x, barW, study = {}) {
    const py = (v) => pane.top + ((100 - v) / 100) * (pane.bottom - pane.top - 6) + 2;
    ctx.save();
    ctx.fillStyle = 'rgba(216,178,90,0.05)';
    ctx.fillRect(L.left, py(70), L.right - L.left, py(30) - py(70));
    [[70, C.axis], [30, C.axis], [50, 'rgba(255,255,255,0.08)']].forEach(([level, color]) => {
      ctx.strokeStyle = color;
      ctx.setLineDash(level === 50 ? [2, 4] : [4, 4]);
      ctx.beginPath();
      ctx.moveTo(L.left, py(level));
      ctx.lineTo(L.right, py(level));
      ctx.stroke();
    });
    ctx.setLineDash([]);
    ctx.beginPath();
    ctx.strokeStyle = C.rsi;
    ctx.lineWidth = 1.3;
    let started = false;
    for (let i = start; i < end; i += 1) {
      if (values[i] == null) { started = false; continue; }
      const px = x(i); const yy = py(values[i]);
      if (!started) { ctx.moveTo(px, yy); started = true; } else ctx.lineTo(px, yy);
    }
    ctx.stroke();
    ctx.fillStyle = C.axis;
    ctx.font = '9px Inter, sans-serif';
    ctx.textAlign = 'left';
    ctx.fillText(study.label ?? 'RSI 14', L.left + 2, pane.top + 8);
    ctx.fillStyle = C.muted;
    ctx.textAlign = 'left';
    ctx.font = '9px "SF Mono", monospace';
    ctx.fillText('70', L.right + 6, py(70));
    ctx.fillText('30', L.right + 6, py(30));
    ctx.restore();
  }

  _macdPane(ctx, L, pane, data, start, end, x, barW, study = {}) {
    let lo = 0; let hi = 0;
    for (let i = start; i < end; i += 1) {
      for (const key of ['macd', 'signal', 'hist']) {
        const v = data[key][i];
        if (v == null) continue;
        if (v < lo) lo = v; if (v > hi) hi = v;
      }
    }
    if (lo === hi) { lo -= 1; hi += 1; }
    const py = (v) => pane.top + ((hi - v) / (hi - lo)) * (pane.bottom - pane.top - 6) + 3;
    const zero = py(0);
    ctx.save();
    ctx.strokeStyle = 'rgba(255,255,255,0.08)';
    ctx.beginPath(); ctx.moveTo(L.left, zero); ctx.lineTo(L.right, zero); ctx.stroke();
    const bw = Math.max(1, Math.min(barW * 0.5, 8));
    for (let i = start; i < end; i += 1) {
      const v = data.hist[i];
      if (v == null) continue;
      ctx.fillStyle = v >= 0 ? 'rgba(78,195,138,0.45)' : 'rgba(226,105,95,0.42)';
      const top = Math.min(py(v), zero);
      ctx.fillRect(x(i) - bw / 2, top, bw, Math.max(1, Math.abs(py(v) - zero)));
    }
    this._line(ctx, data.macd, start, end, x, py, C.macdLine, 1.2);
    this._line(ctx, data.signal, start, end, x, py, C.macdSignal, 1.1);
    ctx.fillStyle = C.axis;
    ctx.font = '9px Inter, sans-serif';
    ctx.textAlign = 'left';
    ctx.fillText(study.label ?? 'MACD 12 26 9', L.left + 2, pane.top + 8);
    ctx.restore();
  }

  _priceMarker(ctx, L, y, price, up, prevClose) {
    const py = clamp(y(price), L.main.top, L.main.bottom);
    const color = prevClose == null ? C.gold : (price >= prevClose ? C.up : C.down);
    ctx.save();
    ctx.strokeStyle = hexA(color, 0.4);
    ctx.setLineDash([3, 4]);
    ctx.beginPath();
    ctx.moveTo(L.left, py);
    ctx.lineTo(L.right, py);
    ctx.stroke();
    ctx.setLineDash([]);
    const text = this._fmtPrice(price);
    ctx.font = '600 10px "SF Mono", monospace';
    const w = ctx.measureText(text).width + 12;
    const bx = L.right + 2;
    const by = clamp(py - 9, L.main.top, L.main.bottom - 18);
    ctx.fillStyle = color;
    roundRect(ctx, bx, by, w, 18, 3);
    ctx.fill();
    ctx.fillStyle = '#06110b';
    ctx.textAlign = 'center';
    ctx.textBaseline = 'middle';
    ctx.fillText(text, bx + w / 2, by + 9.5);
    ctx.restore();
  }

  _crosshair(ctx, L, candles, start, end, x, y, lo, hi) {
    const i = this.hoverIndex;
    if (i == null || i < start || i >= end) return;
    const c = candles[i];
    if (!c) return;
    const px = Math.round(x(i)) + 0.5;
    const py = clamp(this.pointer.y, L.main.top, L.main.bottom);
    ctx.save();
    ctx.strokeStyle = C.crosshair;
    ctx.setLineDash([3, 4]);
    ctx.beginPath();
    ctx.moveTo(px, L.main.top);
    ctx.lineTo(px, L.panes.volume ? L.panes.volume.bottom : L.main.bottom);
    ctx.moveTo(L.left, py);
    ctx.lineTo(L.right, py);
    ctx.stroke();
    ctx.setLineDash([]);

    // time label
    const stamp = this._fmtCrossTime(c.ts);
    ctx.font = '9.5px "SF Mono", monospace';
    const tw = ctx.measureText(stamp).width + 12;
    ctx.fillStyle = 'rgba(20,26,21,0.95)';
    roundRect(ctx, px - tw / 2, (L.panes.volume ? L.panes.volume.bottom : L.main.bottom) + 3, tw, 15, 3);
    ctx.fill();
    ctx.strokeStyle = 'rgba(216,178,90,0.3)';
    ctx.stroke();
    ctx.fillStyle = C.goldBright;
    ctx.textAlign = 'center';
    ctx.textBaseline = 'middle';
    ctx.fillText(stamp, px, (L.panes.volume ? L.panes.volume.bottom : L.main.bottom) + 11);

    // price label
    const price = this._priceFromY(py, lo, hi);
    const label = this._fmtPrice(price);
    ctx.font = '9.5px "SF Mono", monospace';
    const pw = ctx.measureText(label).width + 12;
    ctx.fillStyle = 'rgba(20,26,21,0.95)';
    roundRect(ctx, L.right + 2, py - 8, Math.max(pw, 54), 16, 3);
    ctx.fill();
    ctx.strokeStyle = 'rgba(216,178,90,0.3)';
    ctx.stroke();
    ctx.fillStyle = C.goldBright;
    ctx.fillText(label, L.right + 2 + Math.max(pw, 54) / 2, py);
    ctx.restore();

    const vol = this.data[i]?.volume;
    const change = c.open ? ((c.close - c.open) / c.open) * 100 : 0;
    if (this.tipEl) {
      this.tipEl.innerHTML = `
        <div class="tt-date">${(TF_FMT[this.meta.tf]?.time ? ET_TOOLTIP_TIME : ET_TOOLTIP).format(new Date(c.ts))}</div>
        <div class="tt-row"><span>O</span><b>${this._fmtPrice(c.open)}</b></div>
        <div class="tt-row"><span>H</span><b>${this._fmtPrice(c.high)}</b></div>
        <div class="tt-row"><span>L</span><b>${this._fmtPrice(c.low)}</b></div>
        <div class="tt-row"><span>C</span><b class="${change >= 0 ? 'up' : 'down'}">${this._fmtPrice(c.close)}</b></div>
        <div class="tt-row"><span>Chg</span><b class="${change >= 0 ? 'up' : 'down'}">${fmtPct(change)}</b></div>
        ${vol != null ? `<div class="tt-row"><span>Vol</span><b>${fmtVolume(vol)}</b></div>` : ''}`;
      const wrapRect = this.wrap.getBoundingClientRect();
      let left = px + 16;
      let top = py + 16;
      if (left + 150 > this.cssW) left = px - 160;
      if (top + 130 > this.cssH) top = py - 130;
      this.tipEl.style.left = `${Math.max(8, left)}px`;
      this.tipEl.style.top = `${Math.max(8, top)}px`;
      this.tipEl.style.display = 'block';
    }
  }

  _priceFromY(py, lo, hi) {
    const frac = (py - this.layout.main.top) / (this.layout.main.bottom - this.layout.main.top);
    if (this.log) {
      const lhi = Math.log(hi); const llo = Math.log(lo);
      return Math.exp(lhi - frac * (lhi - llo));
    }
    return hi - frac * (hi - lo);
  }

  _fmtCrossTime(ts) {
    const d = new Date(ts);
    if (TF_FMT[this.meta.tf]?.time) {
      return ET_DATE_TIME.format(d);
    }
    return ET_DATE.format(d);
  }

  _legend(candles, cache, start, end) {
    if (!this.legendEl) return;
    const i = clamp(this.hoverIndex ?? candles.length - 1, start, end - 1);
    const c = this.data[i] || this.data[this.data.length - 1];
    if (!c) { this.legendEl.innerHTML = ''; return; }
    const prev = this.data[i - 1]?.close;
    const chg = prev ? ((c.close - prev) / prev) * 100 : null;
    const parts = [];
    parts.push(`<span class="lg-sym">${this.meta.symbol || ''}</span>`);
    parts.push(`<span>${this.meta.tf || ''}${this.meta.adjusted ? ' · adj' : ' · raw'}</span>`);
    const ohlc = TF_FMT[this.meta.tf]?.time
      ? `O ${this._fmtPrice(c.open)} H ${this._fmtPrice(c.high)} L ${this._fmtPrice(c.low)} C ${this._fmtPrice(c.close)}`
      : `O ${this._fmtPrice(c.open)} H ${this._fmtPrice(c.high)} L ${this._fmtPrice(c.low)} C ${this._fmtPrice(c.close)}`;
    parts.push(`<span>${ohlc}</span>`);
    if (chg != null) parts.push(`<span class="${chg >= 0 ? 'up' : 'down'}">${fmtPct(chg)}</span>`);
    if (this.indicators.sma20 && cache.sma20?.[i] != null) {
      parts.push(`<span class="lg-item"><i class="lg-dot" style="background:${C.sma20}"></i>SMA20 <b>${this._fmtPrice(cache.sma20[i])}</b></span>`);
    }
    if (this.indicators.sma50 && cache.sma50?.[i] != null) {
      parts.push(`<span class="lg-item"><i class="lg-dot" style="background:${C.sma50}"></i>SMA50 <b>${this._fmtPrice(cache.sma50[i])}</b></span>`);
    }
    if (this.indicators.ema21 && cache.ema21?.[i] != null) {
      parts.push(`<span class="lg-item"><i class="lg-dot" style="background:${C.ema21}"></i>EMA21 <b>${this._fmtPrice(cache.ema21[i])}</b></span>`);
    }
    if (this.indicators.vwap && cache.vwap?.[i] != null) {
      parts.push(`<span class="lg-item"><i class="lg-dot" style="background:${C.vwap}"></i>VWAP <b>${this._fmtPrice(cache.vwap[i])}</b></span>`);
    }
    if (this.compare) parts.push(`<span class="lg-item"><i class="lg-dot" style="background:${C.compare}"></i>${this.compare.symbol}</span>`);
    if (this.compare2) parts.push(`<span class="lg-item"><i class="lg-dot" style="background:${C.compare2}"></i>${this.compare2.symbol}</span>`);
    this.legendEl.innerHTML = parts.join('');
    if (this.onStatus) {
      this.onStatus({
        index: i,
        candles: this.data.length,
        start,
        end,
        last: c,
      });
    }
  }

  /* ---------------------------------------------------------- paper position */
  _positionOverlay(ctx, L, y, lastClose) {
    const pos = this.position;
    if (!pos || !pos.avgCost) return;
    const rows = [
      { price: pos.avgCost, color: C.gold, label: 'Entry', dash: [5, 4] },
    ];
    if (pos.takeProfit) {
      rows.push({ price: pos.takeProfit, color: C.up, label: 'TP', dash: [2, 3] });
    }
    if (pos.stopLoss) {
      rows.push({ price: pos.stopLoss, color: C.down, label: 'SL', dash: [2, 3] });
    }

    ctx.save();
    ctx.font = '10px "SF Mono", ui-monospace, monospace';
    ctx.textBaseline = 'middle';
    ctx.textAlign = 'left';

    for (const row of rows) {
      const py = clamp(y(row.price), L.main.top, L.main.bottom);
      ctx.strokeStyle = hexA(row.color, 0.55);
      ctx.lineWidth = 1;
      ctx.setLineDash(row.dash);
      ctx.beginPath();
      ctx.moveTo(L.left, py);
      ctx.lineTo(L.right, py);
      ctx.stroke();
      ctx.setLineDash([]);

      const text = `${row.label} ${this._fmtPrice(row.price)}`;
      const width = ctx.measureText(text).width + 10;
      ctx.fillStyle = hexA(row.color, 0.16);
      ctx.fillRect(L.right + 2, py - 8, width, 15);
      ctx.fillStyle = row.color;
      ctx.fillText(text, L.right + 7, py);
    }

    // P&L badge on the entry line, TradingView-style.
    if (lastClose != null) {
      const pnl = (lastClose - pos.avgCost) * pos.qty;
      const pct = ((lastClose - pos.avgCost) / pos.avgCost) * 100;
      const color = pnl >= 0 ? C.up : C.down;
      const text = `${pos.qty} share${pos.qty === 1 ? '' : 's'} · ${pnl >= 0 ? '+' : '−'}$${Math.abs(pnl).toFixed(2)} (${pct >= 0 ? '+' : '−'}${Math.abs(pct).toFixed(2)}%)`;
      const py = clamp(y(pos.avgCost), L.main.top, L.main.bottom);
      const width = ctx.measureText(text).width + 12;
      ctx.fillStyle = hexA(color, 0.14);
      ctx.fillRect(L.left + 8, py - 9, width, 17);
      ctx.fillStyle = color;
      ctx.fillText(text, L.left + 14, py);
    }
    ctx.restore();
  }

  /* ---------------------------------------------------------------- drawings */
  _drawings(ctx, L, x, y, start, end, candles) {
    this._labelBoxes = [];
    const all = [...this.drawings];
    if (this.draft) all.push(this.draft);
    if (this.measure) all.push(this.measure);
    if (this._ephemeral) all.push(this._ephemeral);
    for (const d of all) {
      if (d && d.visible === false) continue;
      this._drawOne(ctx, L, d, x, y, candles);
    }
    if (this._pending) this._drawPending(ctx, L, x, y, candles);
  }

  _tIndex(ts, candles = this.data) {
    const target = new Date(ts).getTime();
    let best = 0; let bestDiff = Infinity;
    for (let i = 0; i < candles.length; i += 1) {
      const diff = Math.abs(new Date(candles[i].ts).getTime() - target);
      if (diff < bestDiff) { bestDiff = diff; best = i; }
    }
    return best;
  }

  _drawOne(ctx, L, d, x, y, candles) {
    if (!d) return;
    const selected = !!d.id && d.id === this.selectedId;
    const color = selected ? C.goldBright : C.draw;
    ctx.save();
    ctx.strokeStyle = color;
    ctx.fillStyle = hexA(color, selected ? 0.14 : 0.08);
    ctx.lineWidth = selected ? 1.8 : 1.2;
    ctx.setLineDash([]);
    // Geometry stays inside the plot; without this, long channels run over the axes.
    ctx.beginPath();
    ctx.rect(L.left, L.main.top, L.right - L.left, L.main.bottom - L.main.top);
    ctx.clip();

    if (d.type === 'hline') {
      const py = clamp(y(d.p), L.main.top, L.main.bottom);
      ctx.beginPath();
      ctx.moveTo(L.left, py);
      ctx.lineTo(L.right, py);
      ctx.stroke();
      this._drawLabel(ctx, L, d.p, py, this._fmtPrice(d.p), d);
    } else if (d.type === 'trend') {
      const i1 = this._tIndex(d.t1, candles); const i2 = this._tIndex(d.t2, candles);
      ctx.beginPath();
      ctx.moveTo(x(i1), y(d.p1));
      ctx.lineTo(x(i2), y(d.p2));
      ctx.stroke();
    } else if (d.type === 'rect') {
      const i1 = this._tIndex(d.t1, candles); const i2 = this._tIndex(d.t2, candles);
      const px1 = x(Math.min(i1, i2)); const px2 = x(Math.max(i1, i2));
      const py1 = y(Math.max(d.p1, d.p2)); const py2 = y(Math.min(d.p1, d.p2));
      ctx.fillRect(px1, py1, px2 - px1, py2 - py1);
      ctx.strokeRect(px1, py1, px2 - px1, py2 - py1);
      const chg = ((d.p2 - d.p1) / d.p1) * 100;
      ctx.fillStyle = color;
      ctx.font = '10px "SF Mono", monospace';
      ctx.fillText(`${fmtPct(chg)}`, px1 + 5, py1 + 13);
    } else if (d.type === 'fib') {
      const i1 = this._tIndex(d.t1, candles); const i2 = this._tIndex(d.t2, candles);
      const px1 = Math.min(x(i1), x(i2)); const px2 = Math.max(x(i1), x(i2));
      const levels = [0, 0.236, 0.382, 0.5, 0.618, 0.786, 1];
      const top = Math.max(d.p1, d.p2); const bottom = Math.min(d.p1, d.p2);
      ctx.font = '9px "SF Mono", monospace';
      for (const lv of levels) {
        const price = top - (top - bottom) * lv;
        const py = y(price);
        if (py < L.main.top || py > L.main.bottom) continue;
        ctx.strokeStyle = lv === 0 || lv === 1 ? color : hexA(color, 0.5);
        ctx.setLineDash(lv === 0.5 ? [] : [3, 3]);
        ctx.beginPath();
        ctx.moveTo(px1, py);
        ctx.lineTo(px2, py);
        ctx.stroke();
        ctx.setLineDash([]);
        ctx.fillStyle = hexA(color, 0.9);
        ctx.fillText(`${(lv * 100).toFixed(1)}%  ${this._fmtPrice(price)}`, px1 + 4, py - 3);
      }
    } else if (d.type === 'channel') {
      const i1 = this._tIndex(d.t1, candles);
      const i2 = this._tIndex(d.t2, candles);
      const i3 = this._tIndex(d.t3, candles);
      const span = (i2 - i1) || 1;
      const baseAt = (i) => d.p1 + (d.p2 - d.p1) * ((i - i1) / span);
      const offset = d.p3 - baseAt(i3);
      const px1 = x(i1); const px2 = x(i2);
      const a1 = y(d.p1); const a2 = y(d.p2);
      const b1 = y(d.p1 + offset); const b2 = y(d.p2 + offset);
      ctx.fillStyle = hexA(color, selected ? 0.12 : 0.06);
      ctx.beginPath();
      ctx.moveTo(px1, a1); ctx.lineTo(px2, a2); ctx.lineTo(px2, b2); ctx.lineTo(px1, b1);
      ctx.closePath();
      ctx.fill();
      ctx.strokeStyle = color;
      ctx.beginPath(); ctx.moveTo(px1, a1); ctx.lineTo(px2, a2); ctx.stroke();
      ctx.beginPath(); ctx.moveTo(px1, b1); ctx.lineTo(px2, b2); ctx.stroke();
      ctx.setLineDash([3, 3]);
      ctx.strokeStyle = hexA(color, 0.6);
      ctx.beginPath(); ctx.moveTo(px2, a2); ctx.lineTo(px2, b2); ctx.stroke();
      ctx.setLineDash([]);
    } else if (d.type === 'pitchfork') {
      const i1 = this._tIndex(d.t1, candles);
      const i2 = this._tIndex(d.t2, candles);
      const i3 = this._tIndex(d.t3, candles);
      const im = (i2 + i3) / 2;
      const pm = (d.p2 + d.p3) / 2;
      const slope = (pm - d.p1) / ((im - i1) || 1);
      const iEnd = Math.max(i1, i2, i3) + Math.max(2, Math.round(Math.abs(i2 - i3) * 0.6));
      const line = (fromIndex, fromPrice) => ({
        x1: x(fromIndex), y1: y(fromPrice),
        x2: x(iEnd), y2: y(fromPrice + slope * (iEnd - fromIndex)),
      });
      const median = line(i1, d.p1);
      ctx.strokeStyle = color;
      ctx.beginPath(); ctx.moveTo(median.x1, median.y1); ctx.lineTo(median.x2, median.y2); ctx.stroke();
      ctx.setLineDash([4, 3]);
      ctx.strokeStyle = hexA(color, 0.65);
      for (const [index, price] of [[i2, d.p2], [i3, d.p3]]) {
        const edge = line(index, price);
        ctx.beginPath(); ctx.moveTo(edge.x1, edge.y1); ctx.lineTo(edge.x2, edge.y2); ctx.stroke();
      }
      ctx.setLineDash([]);
    } else if (d.type === 'brush') {
      const points = d.points || [];
      if (points.length >= 2) {
        ctx.strokeStyle = color;
        ctx.lineWidth = selected ? 2 : 1.5;
        ctx.lineJoin = 'round';
        ctx.lineCap = 'round';
        ctx.beginPath();
        points.forEach((point, index) => {
          const px = x(this._tIndex(point.t, candles));
          const py = y(point.p);
          if (index === 0) ctx.moveTo(px, py);
          else ctx.lineTo(px, py);
        });
        ctx.stroke();
      }
    } else if (d.type === 'text') {
      const px = x(this._tIndex(d.t, candles));
      const py = y(d.p);
      const label = d.text || 'Text…';
      ctx.font = '600 10px "SF Mono", monospace';
      const w = ctx.measureText(label).width + 12;
      const bx = clamp(px, L.left + 2, L.right - w - 2);
      const by = clamp(py - 10, L.main.top + 2, L.main.bottom - 18);
      this._labelBoxes.push({ x: bx, y: by, w, h: 16, price: d.p, drawing: d });
      roundRect(ctx, bx, by, w, 16, 3);
      ctx.fillStyle = selected ? 'rgba(216,178,90,0.9)' : 'rgba(216,178,90,0.16)';
      ctx.fill();
      ctx.strokeStyle = hexA(C.gold, 0.5);
      ctx.stroke();
      ctx.fillStyle = selected ? '#06110b' : C.goldBright;
      ctx.textAlign = 'left';
      ctx.textBaseline = 'middle';
      ctx.fillText(label, bx + 6, by + 8);
    } else if (d.type === 'measure') {
      const i1 = this._tIndex(d.t1, candles); const i2 = this._tIndex(d.t2, candles);
      const px1 = x(i1); const px2 = x(i2);
      const py1 = y(d.p1); const py2 = y(d.p2);
      const gain = d.p2 >= d.p1;
      ctx.strokeStyle = gain ? C.up : C.down;
      ctx.fillStyle = gain ? 'rgba(78,195,138,0.13)' : 'rgba(226,105,95,0.13)';
      ctx.fillRect(px1, py1, px2 - px1, py2 - py1);
      ctx.setLineDash([4, 3]);
      ctx.strokeRect(px1, py1, px2 - px1, py2 - py1);
      ctx.setLineDash([]);
      const pct = ((d.p2 - d.p1) / d.p1) * 100;
      const bars = Math.abs(i2 - i1);
      const label = `${fmtPct(pct)} · ${bars} bars · ${fmtSigned(d.p2 - d.p1)}`;
      ctx.font = '600 10px "SF Mono", monospace';
      const tw = ctx.measureText(label).width + 12;
      const bx = clamp(px2 - tw, L.left, L.right - tw);
      const by = clamp(py2 - 22, L.main.top, L.main.bottom - 18);
      ctx.fillStyle = gain ? 'rgba(78,195,138,0.92)' : 'rgba(226,105,95,0.92)';
      roundRect(ctx, bx, by, tw, 17, 3);
      ctx.fill();
      ctx.fillStyle = '#06110b';
      ctx.textAlign = 'left';
      ctx.textBaseline = 'middle';
      ctx.fillText(label, bx + 6, by + 9);
    }

    if (selected) {
      ctx.fillStyle = C.goldBright;
      for (const anchor of drawingAnchors(d)) {
        if (anchor.t == null) continue;
        const px = x(this._tIndex(anchor.t, candles));
        const py = y(anchor.p);
        ctx.beginPath();
        ctx.arc(px, py, 3, 0, Math.PI * 2);
        ctx.fill();
      }
    }
    ctx.restore();
  }

  /** First two clicks of a three-point tool, drawn as a guide. */
  _drawPending(ctx, L, x, y, candles) {
    const points = this._pending?.points || [];
    if (!points.length) return;
    ctx.save();
    ctx.fillStyle = C.goldBright;
    ctx.strokeStyle = hexA(C.gold, 0.8);
    ctx.setLineDash([3, 3]);
    if (points.length > 1) {
      ctx.beginPath();
      ctx.moveTo(x(this._tIndex(points[0].t, candles)), y(points[0].p));
      ctx.lineTo(x(this._tIndex(points[1].t, candles)), y(points[1].p));
      ctx.stroke();
    }
    ctx.setLineDash([]);
    for (const point of points) {
      ctx.beginPath();
      ctx.arc(x(this._tIndex(point.t, candles)), y(point.p), 3, 0, Math.PI * 2);
      ctx.fill();
    }
    ctx.restore();
  }

  _drawLabel(ctx, L, price, py, text, drawing = null) {
    ctx.save();
    ctx.font = '600 9.5px "SF Mono", monospace';
    const w = ctx.measureText(text).width + 10;
    const bx = L.right - w - 4;
    const by = clamp(py - 8, L.main.top + 1, L.main.bottom - 17);
    // Remember the label for hit-testing: clicking it opens an alert.
    this._labelBoxes.push({ x: bx, y: by, w, h: 15, price, drawing });
    ctx.fillStyle = 'rgba(216,178,90,0.16)';
    roundRect(ctx, bx, by, w, 15, 3);
    ctx.fill();
    ctx.strokeStyle = hexA(C.gold, 0.4);
    ctx.stroke();
    ctx.fillStyle = C.goldBright;
    ctx.textAlign = 'center';
    ctx.textBaseline = 'middle';
    ctx.fillText(text, bx + w / 2, by + 8);
    ctx.restore();
  }

  /* --------------------------------------------------------------- pointers */
  _pos(e) {
    const rect = this.canvas.getBoundingClientRect();
    return { x: e.clientX - rect.left, y: e.clientY - rect.top };
  }

  _indexAt(px) {
    if (!this.scale) return null;
    const { start, end, barW } = this.scale;
    const i = Math.floor((px - this.layout.left) / barW) + start;
    return clamp(i, Math.max(0, start), Math.min(this.data.length - 1, end - 1));
  }

  _priceAt(py) {
    if (!this.priceRange) return null;
    return this._priceFromY(py, this.priceRange.lo, this.priceRange.hi);
  }

  /** Magnet snaps a new anchor to the nearest OHLC of the hovered bar. */
  _snapPrice(idx, price) {
    if (!this.magnet || idx == null || !this.scale) return price;
    const candle = this.data[idx];
    if (!candle) return price;
    const y = this.scale.y;
    const py = y(price);
    let best = null;
    let bestDist = 14;
    for (const value of [candle.open, candle.high, candle.low, candle.close]) {
      if (!Number.isFinite(value)) continue;
      const dist = Math.abs(y(value) - py);
      if (dist < bestDist) { bestDist = dist; best = value; }
    }
    return best == null ? price : best;
  }

  /** Pixel segments for a stored drawing, used by hit-testing and erasing. */
  _segments(d) {
    const { x, y } = this.scale;
    const px = (ts) => x(this._tIndex(ts));
    const out = [];
    if (d.type === 'hline') {
      out.push([this.layout.left, y(d.p), this.layout.right, y(d.p)]);
    } else if (d.type === 'trend') {
      out.push([px(d.t1), y(d.p1), px(d.t2), y(d.p2)]);
    } else if (d.type === 'rect') {
      const x1 = px(d.t1); const x2 = px(d.t2); const y1 = y(d.p1); const y2 = y(d.p2);
      out.push([x1, y1, x2, y1], [x2, y1, x2, y2], [x2, y2, x1, y2], [x1, y2, x1, y1]);
    } else if (d.type === 'fib') {
      const x1 = Math.min(px(d.t1), px(d.t2));
      const x2 = Math.max(px(d.t1), px(d.t2));
      const top = Math.max(d.p1, d.p2);
      const bottom = Math.min(d.p1, d.p2);
      for (const lv of [0, 0.236, 0.382, 0.5, 0.618, 0.786, 1]) {
        const py = y(top - (top - bottom) * lv);
        out.push([x1, py, x2, py]);
      }
    } else if (d.type === 'channel') {
      const i1 = this._tIndex(d.t1);
      const i2 = this._tIndex(d.t2);
      const i3 = this._tIndex(d.t3);
      const span = (i2 - i1) || 1;
      const baseAt = (i) => d.p1 + (d.p2 - d.p1) * ((i - i1) / span);
      const offset = d.p3 - baseAt(i3);
      out.push(
        [x(i1), y(d.p1), x(i2), y(d.p2)],
        [x(i1), y(d.p1 + offset), x(i2), y(d.p2 + offset)],
      );
    } else if (d.type === 'pitchfork') {
      const i1 = this._tIndex(d.t1);
      const i2 = this._tIndex(d.t2);
      const i3 = this._tIndex(d.t3);
      const im = (i2 + i3) / 2;
      const pm = (d.p2 + d.p3) / 2;
      const slope = (pm - d.p1) / ((im - i1) || 1);
      const iEnd = Math.max(i1, i2, i3) + Math.max(2, Math.round(Math.abs(i2 - i3) * 0.6));
      const line = (fromIndex, fromPrice) => [
        x(fromIndex), y(fromPrice),
        x(iEnd), y(fromPrice + slope * (iEnd - fromIndex)),
      ];
      out.push(line(i1, d.p1), line(i2, d.p2), line(i3, d.p3));
    } else if (d.type === 'brush') {
      const points = d.points || [];
      for (let i = 1; i < points.length; i += 1) {
        out.push([px(points[i - 1].t), y(points[i - 1].p), px(points[i].t), y(points[i].p)]);
      }
    }
    return out;
  }

  _distanceTo(d, p) {
    if (!this.scale || !d) return Infinity;
    // Text is only grabbable through its badge, which is a label box.
    if (d.type === 'text') return Infinity;
    const { x, y } = this.scale;
    if (d.type === 'rect') {
      const x1 = x(this._tIndex(d.t1)); const x2 = x(this._tIndex(d.t2));
      const y1 = y(d.p1); const y2 = y(d.p2);
      if (p.x >= Math.min(x1, x2) && p.x <= Math.max(x1, x2)
        && p.y >= Math.min(y1, y2) && p.y <= Math.max(y1, y2)) return 0;
    }
    let best = Infinity;
    for (const [x1, y1, x2, y2] of this._segments(d)) {
      best = Math.min(best, pointSegDist(p.x, p.y, x1, y1, x2, y2));
    }
    return best;
  }

  /** Drawing under the pointer: a label box first, then its geometry. */
  _hitTest(p, tolerance = 8) {
    if (!this.scale) return null;
    for (const box of this._labelBoxes) {
      if (p.x >= box.x && p.x <= box.x + box.w && p.y >= box.y && p.y <= box.y + box.h) {
        return box.drawing;
      }
    }
    let best = null;
    let bestDist = tolerance;
    for (const d of this.drawings) {
      if (!d || d.visible === false) continue;
      const dist = this._distanceTo(d, p);
      if (dist < bestDist) { bestDist = dist; best = d; }
    }
    return best;
  }

  _drawingAt(p) {
    return this._hitTest(p);
  }

  /** Anchor handle of the selected drawing under the pointer, or null. */
  _handleAt(p, tolerance = 9) {
    if (!this.selectedId || !this.scale) return null;
    const drawing = this.drawings.find((d) => d.id === this.selectedId);
    if (!drawing || drawing.visible === false) return null;
    const { x, y } = this.scale;
    for (const slot of drawingSlots(drawing)) {
      let px; let price;
      if (slot.point != null) {
        const point = drawing.points?.[slot.point];
        if (!point) continue;
        px = x(this._tIndex(point.t)); price = point.p;
      } else {
        if (!slot.tKey) continue; // hline: no time handle, drag its body
        px = x(this._tIndex(drawing[slot.tKey])); price = drawing[slot.pKey];
      }
      const py = y(price);
      if (Math.hypot(p.x - px, p.y - py) <= tolerance) return { drawing, slot, x: px, y: py };
    }
    return null;
  }

  _moveDrawDrag(p) {
    const dd = this._drawDrag;
    const drawing = this.drawings.find((d) => d.id === dd.id);
    const index = this._indexAt(p.x);
    const price = this._priceAt(p.y);
    if (!drawing || index == null || price == null) { this.dirty = true; return; }
    let next;
    if (dd.mode === 'handle') {
      const ts = this.data[index]?.ts ?? null;
      if (ts == null) { this.dirty = true; return; }
      next = setDrawingAnchor(drawing, dd.slot, ts, this._snapPrice(index, price));
    } else {
      if (dd.startIndex == null || dd.startPrice == null) { this.dirty = true; return; }
      const len = this.data.length;
      const deltaBars = index - dd.startIndex;
      const remapTime = (ts) => this.data[clamp(this._tIndex(ts) + deltaBars, 0, len - 1)].ts;
      // A small threshold stops a click from counting as a one-pixel drag.
      if (!dd.moved && Math.abs(p.x - dd.startX) < 2 && Math.abs(p.y - dd.startY) < 2) {
        this.dirty = true;
        return;
      }
      next = moveDrawing(drawing, remapTime, price - dd.startPrice);
    }
    if (JSON.stringify(next) !== JSON.stringify(drawing)) {
      dd.moved = true;
      this.drawings = this.drawings.map((d) => (d.id === dd.id ? next : d));
    }
    this.dirty = true;
  }

  cancelPending() {
    this._pending = null;
    this.draft = null;
    this.measure = null;
    this.dirty = true;
  }

  _down(e) {
    this.canvas.focus({ preventScroll: true });
    const p = this._pos(e);
    this.pointers.set(e.pointerId, p);
    if (this.pointers.size === 2) {
      const pts = [...this.pointers.values()];
      this.pinch = { dist: Math.hypot(pts[0].x - pts[1].x, pts[0].y - pts[1].y), visible: this.visible };
      this.drag = null;
      return;
    }
    this.canvas.setPointerCapture(e.pointerId);
    this.drag = { startX: p.x, startY: p.y, offset: this.offset, button: e.button };
    // A click without movement seeks the replay cursor; a drag still pans.
    this._tap = this.replay?.active && e.button === 0 ? { x: p.x, y: p.y } : null;

    if (e.button === 0 && this.tool === 'cursor') {
      // A handle of the selected drawing wins over everything else.
      const handle = this._handleAt(p);
      if (handle) {
        this._drawDrag = {
          mode: 'handle', id: handle.drawing.id, slot: handle.slot,
          previous: this.drawings, moved: false, startX: p.x, startY: p.y,
        };
        this.drag = null;
        this._tap = null;
        this.dirty = true;
        return;
      }
      const onLabel = this._labelBoxes.some((box) => (
        p.x >= box.x && p.x <= box.x + box.w && p.y >= box.y && p.y <= box.y + box.h
      ));
      const picked = this._hitTest(p);
      if (picked) {
        this.selectDrawing(picked.id);
        // A price label keeps its old meaning: offer an alert at that level.
        if (onLabel && this.onDrawingPick) {
          this.onDrawingPick(picked);
          this.drag = null;
          this._tap = null;
          this.dirty = true;
          return;
        }
        // Body drag: the drawing follows the pointer until release.
        this._drawDrag = {
          mode: 'move', id: picked.id, previous: this.drawings, moved: false,
          startX: p.x, startY: p.y,
          startIndex: this._indexAt(p.x), startPrice: this._priceAt(p.y),
        };
        this.drag = null;
        this._tap = null;
        this.dirty = true;
        return;
      }
      if (this.selectedId) { this.selectedId = null; this.dirty = true; }
      return;
    }

    if (this.tool !== 'cursor' && e.button === 0) {
      const idx = this._indexAt(p.x);
      const raw = this._priceAt(p.y);
      if (idx == null || raw == null) return;
      const ts = this.data[idx].ts;
      const price = this._snapPrice(idx, raw);
      const anchor = { t: ts, p: price };

      if (this.tool === 'hline') {
        this._commitDrawing({ type: 'hline', p: price, t: ts });
        this.drag = null;
      } else if (this.tool === 'erase') {
        this._eraseAt(p);
        this.drag = null;
      } else if (this.tool === 'measure') {
        this.measure = { type: 'measure', t1: ts, p1: price, t2: ts, p2: price };
      } else if (this.tool === 'brush') {
        this.draft = { type: 'brush', points: [anchor] };
      } else if (this.tool === 'text') {
        this.drag = null;
        const place = (text) => {
          if (text) this._commitDrawing({ type: 'text', t: ts, p: price, text: String(text).slice(0, 160) });
        };
        if (typeof this.opts.onTextRequest === 'function') this.opts.onTextRequest(anchor, place);
        else place('Text');
      } else if (this.tool === 'channel' || this.tool === 'pitchfork') {
        this.drag = null;
        const pending = this._pending && this._pending.type === this.tool
          ? this._pending
          : { type: this.tool, points: [] };
        pending.points.push(anchor);
        if (pending.points.length >= 3) {
          const [a, b, c] = pending.points;
          this._pending = null;
          this._commitDrawing({
            type: this.tool,
            t1: a.t, p1: a.p,
            t2: b.t, p2: b.p,
            t3: c.t, p3: c.p,
          });
        } else {
          this._pending = pending;
        }
      } else {
        this.draft = { type: this.tool, t1: ts, p1: price, t2: ts, p2: price };
      }
    }
    this.dirty = true;
  }

  _move(e) {
    const p = this._pos(e);
    this.pointer = p;
    if (this.pointers.has(e.pointerId)) this.pointers.set(e.pointerId, p);
    if (this.pointers.size === 2 && this.pinch) {
      const pts = [...this.pointers.values()];
      const dist = Math.hypot(pts[0].x - pts[1].x, pts[0].y - pts[1].y);
      if (this.pinch.dist > 0) {
        const maxVisible = Math.max(20, this.data.length + 20);
        this.visible = clamp(this.pinch.visible * (this.pinch.dist / Math.max(dist, 1)), 15, maxVisible);
        this.dirty = true;
      }
      return;
    }
    this.hoverIndex = this._indexAt(p.x);
    if (this._drawDrag) {
      this._moveDrawDrag(p);
      return;
    }
    if (this.tool === 'cursor') {
      const overHandle = this._handleAt(p);
      this.canvas.style.cursor = overHandle ? 'crosshair' : (this._hitTest(p) ? 'move' : '');
    }
    if (this.drag && this.tool === 'cursor' && this.pointers.size === 1) {
      const { barW } = this.scale;
      const deltaBars = (this.drag.startX - p.x) / barW;
      const maxOffset = Math.max(0, this.data.length - Math.min(this.visible, this.data.length));
      this.offset = clamp(this.drag.offset + deltaBars, 0, maxOffset);
    } else if (this.draft && this.draft.type === 'brush') {
      const idx = this._indexAt(p.x);
      const price = this._priceAt(p.y);
      if (idx == null || price == null) { this.dirty = true; return; }
      const points = this.draft.points;
      const last = points[points.length - 1];
      const snapped = this._snapPrice(idx, price);
      const moved = Math.abs(this.scale.y(snapped) - this.scale.y(last.p)) >= 3
        || this._tIndex(last.t) !== idx;
      if (moved) {
        points.push({ t: this.data[idx].ts, p: snapped });
        if (points.length > 2000) points.shift();
      }
    } else if (this.draft) {
      const idx = this._indexAt(p.x);
      const price = this._priceAt(p.y);
      if (idx != null && price != null) {
        this.draft.t2 = this.data[idx].ts;
        this.draft.p2 = this._snapPrice(idx, price);
      }
    } else if (this.measure) {
      const idx = this._indexAt(p.x);
      const price = this._priceAt(p.y);
      if (idx != null && price != null) {
        this.measure.t2 = this.data[idx].ts;
        this.measure.p2 = price;
      }
    }
    this.dirty = true;
  }

  _up(e) {
    this.pointers.delete(e.pointerId);
    if (this.pointers.size < 2) this.pinch = null;
    if (this._drawDrag) {
      const dd = this._drawDrag;
      this._drawDrag = null;
      // One change event on release keeps undo and saving to one step per drag.
      if (dd.moved) this.onDrawingsChange(this.drawings, dd.previous);
    }
    if (this.draft) {
      const draft = this.draft;
      this.draft = null;
      if (draft.type === 'brush') {
        if ((draft.points || []).length >= 2) this._commitDrawing(draft);
      } else if (draft.t1 !== draft.t2 || draft.p1 !== draft.p2) {
        this._commitDrawing(draft);
      }
    }
    if (this.measure) {
      const kept = { ...this.measure };
      this.measure = null;
      if (kept.t1 !== kept.t2 || kept.p1 !== kept.p2) {
        this._ephemeral = kept;
        window.setTimeout(() => {
          if (this._ephemeral === kept) this._ephemeral = null;
          this.dirty = true;
        }, 2800);
      }
    }
    const tap = this._tap;
    this._tap = null;
    if (tap && this.replay?.active && this.onReplaySeek) {
      const p = this._pos(e);
      if (Math.abs(p.x - tap.x) < 4 && Math.abs(p.y - tap.y) < 4) {
        const idx = this._indexAt(p.x);
        if (idx != null) this.onReplaySeek(idx);
      }
    }
    this.drag = null;
    this.dirty = true;
  }

  _leave() {
    this.pointer = null;
    this.hoverIndex = null;
    if (this.tipEl) this.tipEl.style.display = 'none';
    this.dirty = true;
  }

  _commitDrawing(drawing) {
    const previous = this.drawings;
    const committed = {
      id: newDrawingId(),
      tf: this.meta?.tf || '',
      scope: 'tf',
      visible: true,
      ...drawing,
    };
    const next = [...previous, committed];
    this.drawings = next;
    this.selectedId = committed.id;
    this.onDrawingsChange(next, previous);
    this.dirty = true;
    return committed;
  }

  _eraseAt(p) {
    const hit = this._hitTest(p, 16);
    if (!hit) return;
    this.removeDrawing(hit.id);
  }

  _wheel(e) {
    e.preventDefault();
    if (e.shiftKey || Math.abs(e.deltaX) > Math.abs(e.deltaY)) {
      this.panBars(e.deltaX ? e.deltaX / 30 : e.deltaY / 40);
      return;
    }
    const rect = this.canvas.getBoundingClientRect();
    const ratio = clamp((e.clientX - rect.left - this.layout.left) / this.layout.plotW, 0, 1);
    this.zoom(e.deltaY > 0 ? 1.13 : 0.885, ratio);
  }

  _key(e) {
    if (e.key === 'ArrowLeft') { e.preventDefault(); this.panBars(this.visible * 0.08); }
    else if (e.key === 'ArrowRight') { e.preventDefault(); this.panBars(-this.visible * 0.08); }
    else if (e.key === '+' || e.key === '=') { e.preventDefault(); this.zoom(0.85); }
    else if (e.key === '-') { e.preventDefault(); this.zoom(1.18); }
    else if (e.key === 'Home' || e.key === '0') { e.preventDefault(); this.fit(); }
    else if (e.key === 'Escape') {
      if (this._drawDrag) {
        this.drawings = this._drawDrag.previous;
        this._drawDrag = null;
      } else if (this._pending || this.draft) this.cancelPending();
      else this.setTool('cursor');
    }
    else return;
    this.dirty = true;
  }
}

function roundRect(ctx, x, y, w, h, r) {
  if (typeof ctx.roundRect === 'function') {
    ctx.beginPath();
    ctx.roundRect(x, y, w, h, r);
    return;
  }
  ctx.beginPath();
  ctx.moveTo(x + r, y);
  ctx.lineTo(x + w - r, y);
  ctx.quadraticCurveTo(x + w, y, x + w, y + r);
  ctx.lineTo(x + w, y + h - r);
  ctx.quadraticCurveTo(x + w, y + h, x + w - r, y + h);
  ctx.lineTo(x + r, y + h);
  ctx.quadraticCurveTo(x, y + h, x, y + h - r);
  ctx.lineTo(x, y + r);
  ctx.quadraticCurveTo(x, y, x + r, y);
  ctx.closePath();
}

/** Points a selected drawing shows handles at. Hlines have none on the time axis. */
function drawingAnchors(d) {
  if (!d) return [];
  if (d.type === 'hline') return [{ t: null, p: d.p }];
  if (d.type === 'brush') {
    const points = d.points || [];
    return points.length ? [points[0], points[points.length - 1]] : [];
  }
  const out = [];
  for (const n of [1, 2, 3]) {
    if (d[`t${n}`] != null && d[`p${n}`] != null) out.push({ t: d[`t${n}`], p: d[`p${n}`] });
  }
  return out;
}

function pointSegDist(px, py, x1, y1, x2, y2) {
  const dx = x2 - x1; const dy = y2 - y1;
  if (dx === 0 && dy === 0) return Math.hypot(px - x1, py - y1);
  const t = clamp(((px - x1) * dx + (py - y1) * dy) / (dx * dx + dy * dy), 0, 1);
  return Math.hypot(px - (x1 + t * dx), py - (y1 + t * dy));
}
