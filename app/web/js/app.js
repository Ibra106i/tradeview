/* Tradeview application shell. */

import {
  $, $$, esc, icon, fmtQuote, displayCurrency, fmtSigned, fmtPct, fmtCompact, fmtVolume, fmtTime,
  fmtSessionDate, fmtDateTime, timeAgo, signedClass, debounce, clamp, storage,
  TF_LIST, TF_LABEL, TF_BASE, TF_AGG, TF_LOOKBACK_DAYS, downloadBlob,
} from './util.js';
import { api } from './api.js';
import { aggregateCandles } from './indicators.js';
import {
  state, set, persist, getDrawings, saveDrawings, clearAllDrawings,
  addAlert as storeAddAlert, removeAlert as storeRemoveAlert, alertsFor,
  loadAlerts, migrateLocalAlerts, clearAlerts as storeClearAlerts,
  previewAlert as storePreviewAlert,
  cacheWatchlists, cachedWatchlists,
} from './store.js';
import { Chart } from './chart.js';
import { alertCondition, alertKindLabel } from './alerts.js';
import { STUDIES, SEPARATE_ORDER, isEnabled } from './studies/registry.js';
import {
  LAYOUTS, LAYOUT_LABELS, cellCount, normalizeLayout, normalizePanes, clampActive, updatePane,
  shrinkKeepingActive,
} from './panes.js';
import {
  startReplay, stopReplay, step as replayStep, seek as replaySeek, toggle as replayToggle,
  setSpeed as replaySetSpeed, atEnd as replayAtEnd, intervalMs,
} from './replay.js';
import {
  toast, openModal, confirmDialog, promptDialog, openPopover, closePopover, menuHTML,
} from './ui.js';
import { renderMarkets, prefetchMarkets, renderScreener, renderNews, renderAlerts, renderSettings } from './pages.js';
import { renderBacktest } from './backtest.js';
import { drawingLabel } from './drawing-model.js';
import {
  createHistory, record, canUndo, canRedo, undo as undoHistory, redo as redoHistory,
} from './drawing-history.js';
import { renderPaper } from './paper.js';
import {
  initTradePanel, refreshTradePanel, applyChartPosition, openTicket,
} from './trade-panel.js';

/* ------------------------------------------------------------------ constants */
const CHART_TYPES = [
  ['candles', 'Candles'], ['hollow', 'Hollow candles'], ['bars', 'OHLC bars'],
  ['line', 'Line'], ['area', 'Area'], ['heikin', 'Heikin Ashi'],
  ['renko', 'Renko'], ['kagi', 'Kagi'], ['linebreak', 'Line break'],
  ['pf', 'Point & figure'], ['range', 'Range bars'],
];
const DEFAULT_LISTS = [
  { name: 'Core', items: ['AAPL', 'MSFT', 'NVDA', 'SPY', 'QQQ', 'TSLA', 'AMZN', 'META'] },
];
const POPULAR = ['AAPL', 'MSFT', 'NVDA', 'SPY', 'QQQ', 'TSLA', 'AMZN', 'META', 'GOOGL', 'AMD'];

const quoteCache = new Map();
const profileCache = new Map();
const universeBy = new Map();
let universeRows = [];
let lastCandles = [];
let chart = null; // the active pane's Chart; toolbars and shortcuts target this
const paneCharts = []; // Chart per cell, index-aligned with state.panes
const paneHistory = new Map(); // per-pane undo/redo snapshots for drawings
const paneSeq = []; // request sequence per pane, so a slow pane cannot clobber
const paneAbort = []; // AbortController per pane
const paneLoaded = []; // whether a pane holds bars for its current symbol/tf

let replay = null; // replay clock for the active pane, or null
let replayTimer = null; // playback interval; always cleared on pause/exit
let quoteTimer = null;
let statusTimer = null;
let refreshing = false;
let remoteLists = false;
let brokerInfo = null;
let alertsReady = false;
let alertSeen = new Set();

const isMobile = () => window.matchMedia('(max-width: 860px)').matches;
const isNarrowPanel = () => window.matchMedia('(max-width: 1024px)').matches;

/* ----------------------------------------------------------------------- boot */
if (document.readyState === 'loading') {
  document.addEventListener('DOMContentLoaded', init, { once: true });
} else {
  init();
}

function init() {
  initChart();
  bindChrome();
  bindReplayControls();
  bindChartControls();
  bindRightPanel();
  initPalette();
  paintTimeframe();
  paintChartTabs();
  showAlertsBadge();
  renderWatchlist();
  migrateOldState();
  loadUniverse();
  loadWatchlists().then(async () => {
    try {
      await migrateLocalAlerts();
      await loadAlerts();
    } catch { /* alerts are optional; the chart still works */ }
    alertsReady = true;
    alertSeen = new Set(state.alerts.map(alertKey));
    showAlertsBadge();
    openSymbol(state.symbol, { initial: true }).then(() => loadRestoredPanes());
    // Deep links: #paper, #screener, ... survive a reload or a shared URL.
    const deep = location.hash.replace('#', '').toLowerCase();
    if (['markets', 'screener', 'news', 'alerts', 'settings', 'paper'].includes(deep)) goto(deep);
    startPolling();
    refreshStatus();
    loadCompareData();
    setTimeout(() => prefetchMarkets(pageContext()), 1200);
  });
  document.addEventListener('visibilitychange', () => {
    if (document.visibilityState === 'visible') { refreshQuotes(); refreshStatus(); }
  });
}

function migrateOldState() {
  if (!state.settings.confirmWatchlistDelete && state.settings.confirmWatchlistDelete !== false) {
    set({ settings: { ...state.settings, confirmWatchlistDelete: true } }, { silent: true });
  }
  if (state.compare && !/^[A-Z0-9.\-^]{1,12}$/.test(state.compare)) set({ compare: null }, { silent: true });
}

/* ------------------------------------------------------------------- chart init */
function initChart() {
  state.layout = normalizeLayout(state.layout);
  state.panes = normalizePanes(state.layout, state.panes, {
    symbol: state.symbol, tf: state.tf, chartType: state.chartType,
  });
  state.activePane = clampActive(state.activePane, state.layout);
  syncStateFromPane(state.activePane);
  buildCells();
  syncCharts();
  paintLayout();
  initTradePanel({ ...pageContext(), getChart: () => chart, getReplay: () => replay });
}

/* --------------------------------------------------------------- chart panes */

/** The cell element for a pane index, in DOM order. */
function paneCell(index) {
  return document.querySelectorAll('#chartGrid .chart-cell')[index] || null;
}

function paneOverlay(index, kind) {
  const cell = paneCell(index);
  return cell ? cell.querySelector(`.chart-${kind}`) : null;
}

/** Build or trim the grid so it holds exactly `cellCount(layout)` cells. */
function buildCells() {
  const grid = $('#chartGrid');
  const n = cellCount(state.layout);
  const cells = [...grid.querySelectorAll('.chart-cell')];
  for (const cell of cells.slice(n)) cell.remove();
  for (let i = grid.querySelectorAll('.chart-cell').length; i < n; i += 1) {
    const cell = document.createElement('div');
    cell.className = 'chart-cell';
    cell.innerHTML = `
      <div class="chart-wrap">
        <canvas tabindex="0" aria-label="Price chart ${i + 1}. Use arrow keys to pan, plus and minus to zoom."></canvas>
        <div class="chart-legend"></div>
        <div class="chart-loader" hidden><span class="spinner"></span><span>Loading chart…</span></div>
        <div class="chart-empty" hidden></div>
        <div class="chart-error" hidden></div>
      </div>`;
    grid.appendChild(cell);
  }
  [...grid.querySelectorAll('.chart-cell')].forEach((cell, i) => {
    cell.dataset.pane = String(i);
    if (cell.dataset.wired) return;
    cell.dataset.wired = '1';
    // Capture phase: activating must happen before the canvas's own pointerdown
    // is handled, or the gesture would start on the previously active chart.
    cell.addEventListener('pointerdown', () => activatePane(i), true);
    cell.addEventListener('focusin', () => activatePane(i));
  });
}

/** Create the Chart for one cell and give it that pane's settings. */
function createChartFor(index) {
  const cell = paneCell(index);
  const pane = state.panes[index];
  if (!cell || !pane) return null;
  const canvas = cell.querySelector('canvas');
  const wrap = cell.querySelector('.chart-wrap');
  let tip = wrap.querySelector('.chart-tip');
  if (!tip) {
    tip = document.createElement('div');
    tip.className = 'chart-tip';
    wrap.appendChild(tip);
  }
  const instance = new Chart(canvas, wrap, cell.querySelector('.chart-legend'), tip, {
    // Save against the pane's own symbol and timeframe, not whatever is active.
    onDrawingsChange: (list, previous) => {
      const live = state.panes[index];
      if (!live) return;
      const history = historyFor(index);
      if (previous && history) record(history, previous);
      saveDrawings(list, live.symbol, live.tf);
      if (index === state.activePane) syncDrawButtons();
    },
    onStatus: () => {},
    onReplaySeek: (index) => seekReplayTo(index),
    // A price label keeps its old meaning: offer an alert at that level.
    onDrawingPick: (drawing) => openLevelAlert(drawing, state.panes[index]?.symbol || state.symbol),
    // The chart cannot prompt; the shell owns the dialog.
    onTextRequest: (anchor, place) => {
      promptDialog({
        title: 'Add text', label: 'Text', value: '', placeholder: 'Note on the chart', confirmLabel: 'Place',
      }).then((text) => place(text || ''));
    },
  });
  instance.setType(pane.chartType);
  instance.setIndicators(state.indicators);
  instance.setLog(state.log);
  instance.setMeta({
    symbol: pane.symbol,
    tf: pane.tf,
    adjusted: state.adjust,
    currency: quoteCache.get(pane.symbol)?.currency,
  });
  instance.setTool('cursor');
  canvas.addEventListener('keydown', (event) => {
    if (event.key !== 'Escape' || chart !== instance) return;
    chart.setTool('cursor');
    $$('.draw-btn').forEach((b) => b.classList.toggle('is-active', b.dataset.tool === 'cursor'));
  });
  paneCharts[index] = instance;
  paneSeq[index] = 0;
  paneAbort[index] = null;
  paneLoaded[index] = false;
  return instance;
}

/** Re-apply pane settings to an existing chart, without a needless rebuild. */
function applyPaneConfig(index) {
  const instance = paneCharts[index];
  const pane = state.panes[index];
  if (!instance || !pane) return;
  if (instance.type !== pane.chartType) instance.setType(pane.chartType);
  instance.setIndicators(state.indicators);
  instance.setLog(state.log);
  instance.setMeta({
    symbol: pane.symbol,
    tf: pane.tf,
    adjusted: state.adjust,
    currency: quoteCache.get(pane.symbol)?.currency,
  });
}

/** Ensure every visible cell has a Chart bound to its pane. */
function syncCharts() {
  const n = cellCount(state.layout);
  for (let i = 0; i < n; i += 1) {
    if (paneCharts[i]) applyPaneConfig(i);
    else createChartFor(i);
  }
  setActiveChart();
}

function setActiveChart() {
  chart = paneCharts[state.activePane] || paneCharts[0] || null;
  document.querySelectorAll('#chartGrid .chart-cell').forEach((cell, i) => {
    cell.classList.toggle('is-active', i === state.activePane);
  });
}

/** Mirror one pane into shared state so single-chart code keeps working. */
function syncStateFromPane(index) {
  const pane = state.panes[index];
  if (!pane) return;
  state.activePane = index;
  state.symbol = pane.symbol;
  state.tf = pane.tf;
  state.chartType = pane.chartType;
}

function activatePane(index) {
  if (index === state.activePane && chart === paneCharts[index]) return;
  if (!Number.isInteger(index) || index < 0 || index >= cellCount(state.layout)) return;
  const pane = state.panes[index];
  if (!pane) return;
  // Replay is bound to one pane's history; switching panes ends it rather than
  // silently retargeting the clock at a different symbol.
  stopReplayMode();
  const known = universeBy.get(pane.symbol) || profileCache.get(pane.symbol);
  set({
    activePane: index,
    symbol: pane.symbol,
    name: known?.name || pane.symbol,
    tf: pane.tf,
    chartType: pane.chartType,
    quote: quoteCache.get(pane.symbol) || null,
  });
  setActiveChart();
  paintTimeframe();
  paintChartTabs();
  updateChipStates();
  syncDrawButtons();
  syncDrawRail();
  renderChartHead();
  updateTopQuoteName();
  updateQuoteUI();
  if (!paneLoaded[index]) {
    showChartLoader(index);
    loadPane(index, { fit: true });
  }
  if (state.compare) loadCompareData();
  ensureQuote(pane.symbol);
  if (state.rightOpen && !isNarrowPanel()) renderRight(state.rightTab);
}

/**
 * Fill panes restored from a saved layout. The active pane is loaded by
 * openSymbol; every other cell would otherwise sit empty until it was clicked.
 */
function loadRestoredPanes() {
  for (let i = 0; i < cellCount(state.layout); i += 1) {
    if (i === state.activePane || paneLoaded[i]) continue;
    showChartLoader(i);
    loadPane(i, { fit: true });
  }
}

/* ----------------------------------------------------------------- bar replay */

/**
 * Replay always targets the active pane. It opens paused on the leftmost
 * visible bar — the place the user is looking — and every step rebuilds the
 * bar space from history up to the cursor, so nothing future can leak into
 * studies, the scale or drawings.
 */
function startReplayMode() {
  if (!chart || !chart.source.length) {
    toast({ title: 'Nothing to replay', message: 'Load a chart with history first.', type: 'info' });
    return;
  }
  stopReplayMode();
  const { start } = chart._visibleSlice();
  replay = startReplay({ length: chart.source.length, index: start });
  chart.setReplay(replay);
  paintReplay();
  syncReplayTimer();
}

function stopReplayMode() {
  if (replayTimer) { clearInterval(replayTimer); replayTimer = null; }
  const wasActive = !!replay?.active;
  replay = null;
  if (wasActive) {
    chart?.setReplay(stopReplay());
    chart?.scrollToEnd();
  }
  paintReplay();
}

function syncReplayTimer() {
  if (replayTimer) { clearInterval(replayTimer); replayTimer = null; }
  if (!replay?.active || !replay.playing) return;
  replayTimer = setInterval(() => {
    replay = replayStep(replay, 1);
    applyReplay();
    if (replayAtEnd(replay)) {
      replay = { ...replay, playing: false };
      syncReplayTimer();
      paintReplay();
    }
  }, intervalMs(replay.speed));
}

/** Push the clock into the chart and repaint every replay control. */
function applyReplay() {
  if (!replay?.active) return;
  chart?.setReplay(replay);
  paintReplay();
}

function seekReplayTo(index) {
  if (!replay?.active) return;
  replay = replaySeek(replay, index);
  applyReplay();
  // Seek can land on the final bar, which pauses the clock; the running
  // interval must notice that rather than keep ticking at a clamped bar.
  syncReplayTimer();
}

function paintReplay() {
  const bar = $('#replayBar');
  const on = !!replay?.active;
  $('#replayBtn')?.classList.toggle('is-on', on);
  if (!bar) return;
  bar.hidden = !on;
  if (!on) return;

  const pane = state.panes[state.activePane];
  const last = chart?.data?.[chart.data.length - 1];
  const intraday = ['1m', '5m', '15m', '30m', '1h'].includes(pane?.tf);
  const stamp = !last ? '—'
    : intraday ? fmtDateTime(last.ts) : fmtSessionDate(last.ts, 'America/New_York');
  const date = $('#replayDate');
  if (date) date.textContent = `${stamp} · ${replay.index + 1}/${replay.length}`;

  const icon = $('#replayPlayIcon');
  if (icon) icon.setAttribute('href', replay.playing ? '#i-pause' : '#i-play');
  const play = $('#replayPlay');
  if (play) play.setAttribute('aria-label', replay.playing ? 'Pause replay' : 'Play replay');
  const speed = $('#replaySpeed');
  if (speed && Number(speed.value) !== replay.speed) speed.value = String(replay.speed);
}

function bindReplayControls() {
  $('#replayBtn')?.addEventListener('click', () => {
    if (replay?.active) stopReplayMode();
    else startReplayMode();
  });
  $('#replayPlay')?.addEventListener('click', () => {
    if (!replay?.active) return;
    // Pressing play on the final bar restarts from the first visible bar.
    if (replayAtEnd(replay)) {
      const { start } = chart?._visibleSlice?.() || { start: 0 };
      replay = { ...replaySeek(replay, start), playing: true };
    } else {
      replay = replayToggle(replay);
    }
    applyReplay();
    syncReplayTimer();
  });
  $('#replayStep')?.addEventListener('click', () => {
    if (!replay?.active) return;
    replay = { ...replayStep(replay, 1), playing: false };
    applyReplay();
    syncReplayTimer();
  });
  $('#replayBack')?.addEventListener('click', () => {
    if (!replay?.active) return;
    replay = { ...replayStep(replay, -1), playing: false };
    applyReplay();
    syncReplayTimer();
  });
  $('#replayExit')?.addEventListener('click', stopReplayMode);
  $('#replaySpeed')?.addEventListener('change', (e) => {
    if (!replay?.active) return;
    replay = replaySetSpeed(replay, e.currentTarget.value);
    paintReplay();
    syncReplayTimer();
  });
  document.addEventListener('keydown', (e) => {
    if (e.metaKey || e.ctrlKey || e.altKey) return;
    const tag = e.target?.tagName;
    if (tag === 'INPUT' || tag === 'TEXTAREA' || tag === 'SELECT' || e.target?.isContentEditable) return;
    // A focused button already handles Space itself; toggling as well would
    // play and pause on the same keystroke.
    if (tag === 'BUTTON' && e.key === ' ') return;
    if (e.key === 'r' || e.key === 'R') {
      e.preventDefault();
      if (replay?.active) stopReplayMode();
      else startReplayMode();
    } else if (e.key === ' ' && replay?.active) {
      e.preventDefault();
      $('#replayPlay')?.click();
    }
  });
}

function paintLayout() {
  const grid = $('#chartGrid');
  if (grid) grid.dataset.layout = state.layout;
  const label = $('#layoutLabel');
  if (label) label.textContent = state.layout;
  $('#layoutBtn')?.classList.toggle('is-on', state.layout !== '1');
}

/** Switch between 1 / 2 / 4 charts, keeping the visible pane when shrinking. */
function setLayout(layout) {
  const next = normalizeLayout(layout);
  if (next === state.layout) return;
  stopReplayMode();
  // Materialise the visible pane first, so shrinking never loses its symbol.
  const kept = shrinkKeepingActive(state.panes, next, state.activePane);
  state.panes = normalizePanes(next, kept.panes, {
    symbol: state.symbol, tf: state.tf, chartType: state.chartType,
  });
  state.activePane = kept.active;
  const keep = cellCount(next);
  for (let i = keep; i < paneCharts.length; i += 1) {
    paneAbort[i]?.abort();
    paneCharts[i]?.destroy();
  }
  paneCharts.length = keep;
  paneSeq.length = keep;
  paneAbort.length = keep;
  paneLoaded.length = keep;
  state.layout = next;
  state.activePane = clampActive(state.activePane, next);
  syncStateFromPane(state.activePane);
  set({ layout: next, panes: state.panes, activePane: state.activePane });
  buildCells();
  syncCharts();
  paintLayout();
  paintTimeframe();
  paintChartTabs();
  updateChipStates();
  renderChartHead();
  updateTopQuoteName();
  updateQuoteUI();
  for (let i = 0; i < keep; i += 1) {
    if (paneLoaded[i]) continue;
    showChartLoader(i);
    loadPane(i, { fit: true });
  }
  if (state.compare) loadCompareData();
}

/* ---------------------------------------------------------------- market clock */
function currentVenue() {
  return quoteCache.get(state.symbol)?.market || null;
}

async function refreshStatus() {
  try {
    const status = await api.status(currentVenue());
    state.status = status;
    const dot = $('#marketDot');
    dot.className = `status-dot ${status.status}`;
    const local = status.now_local || status.now_et;
    const tz = status.timezone || 'America/New_York';
    $('#marketLabel').textContent = status.label;
    $('#marketTime').textContent = `${fmtTime(local, tz)} ${status.market && status.market !== 'US' ? status.market : ''}`.trim();
    $('#marketPill').title = `${status.market_label || 'United States'} · ${status.label} · ${fmtSessionDate(local, tz)} · next: ${status.next_event?.label || '—'}`;
  } catch {
    $('#marketLabel').textContent = 'Offline';
    $('#marketDot').className = 'status-dot';
    $('#marketTime').textContent = '';
  }
  if (statusTimer) clearTimeout(statusTimer);
  statusTimer = setTimeout(refreshStatus, 60000);
}

function showMarketDetails(anchor) {
  const s = state.status;
  const local = s?.now_local || s?.now_et;
  const tz = s?.timezone || 'America/New_York';
  const holidayNote = s?.holiday_calendar
    ? 'Regular hours follow the exchange holiday calendar.'
    : 'Holiday calendar not available for this venue, so weekends are the only closures applied.';
  const body = s ? `
    <div class="popover-title">${esc(s.market_label || 'United States')} · ${esc(tz.split('/').pop().replace(/_/g, ' '))}</div>
    <div class="rp-grid" style="padding:4px 8px 9px">
      <div class="rp-kv"><span>Status</span><b>${esc(s.label)}</b></div>
      <div class="rp-kv"><span>Session</span><b>${esc(fmtSessionDate(local, tz))}</b></div>
      <div class="rp-kv"><span>Regular open</span><b>${s.open ? esc(fmtTime(s.open, tz)) : '—'}</b></div>
      <div class="rp-kv"><span>Regular close</span><b>${s.close ? esc(fmtTime(s.close, tz)) : '—'}</b></div>
      <div class="rp-kv"><span>Next event</span><b>${s.next_event ? `${esc(s.next_event.label)} ${esc(fmtTime(s.next_event.at, tz))}` : '—'}</b></div>
      <div class="rp-kv"><span>Currency</span><b>${esc(s.currency || 'USD')}</b></div>
    </div>
    <div class="pop-sep"></div>
    <div class="form-note" style="padding:7px 9px 4px">${esc(holidayNote)} Extended hours are informational only. All prices on Tradeview are delayed free data.</div>`
    : '<div class="empty">Market clock unavailable.</div>';
  openPopover(anchor, body, { align: 'end', width: 258 });
  refreshStatus();
}

/* --------------------------------------------------------------------- polling */
function startPolling() {
  if (quoteTimer) clearInterval(quoteTimer);
  quoteTimer = setInterval(refreshQuotes, Math.max(15, state.settings.refreshSeconds) * 1000);
  refreshQuotes();
}

function activeAlerts() {
  return state.alerts.filter((a) => a.active);
}

async function refreshQuotes() {
  if (refreshing) return;
  const symbols = new Set([state.symbol]);
  for (const symbol of activeListItems()) symbols.add(symbol);
  for (const alert of activeAlerts()) symbols.add(alert.symbol);
  if (state.compare) symbols.add(state.compare);
  refreshing = true;
  try {
    await fetchQuotes([...symbols]);
    state.quote = quoteCache.get(state.symbol) || null;
    updateQuoteUI();
    refreshAlerts().catch(() => {});
    $('#sideDataNote').textContent = 'Free delayed data';
  } catch (err) {
    console.warn('quote refresh failed', err);
    $('#sideDataNote').textContent = 'Quotes reconnecting…';
  } finally {
    refreshing = false;
  }
}

async function fetchQuotes(symbols, { silent = true } = {}) {
  const unique = [...new Set(symbols.filter((s) => /^[A-Z0-9.\-^]{1,12}$/.test(s || '')))];
  if (!unique.length) return new Map();
  let failed = null;
  for (let i = 0; i < unique.length; i += 100) {
    const chunk = unique.slice(i, i + 100);
    try {
      const res = await api.quotes(chunk);
      for (const [symbol, quote] of Object.entries(res.quotes || {})) quoteCache.set(symbol, quote);
    } catch (err) {
      failed = err;
      if (!silent) toast({ title: 'Quotes unavailable', message: err.message, type: 'error' });
    }
  }
  if (failed && !silent) throw failed;
  return quoteCache;
}

function quoteFor(symbol = state.symbol) {
  return quoteCache.get(symbol) || null;
}

function updateQuoteUI() {
  const q = quoteFor();
  const name = state.name;
  $('#topSymbol').textContent = state.symbol;
  $('#topName').textContent = name || state.symbol;
  const topPrice = $('#topPrice');
  const topChange = $('#topChange');
  if (q) {
    topPrice.textContent = fmtQuote(q.price, q.currency);
    const cls = signedClass(q.change_percent);
    topChange.className = `tq-change ${cls}`;
    topChange.textContent = q.change == null
      ? fmtPct(q.change_percent)
      : `${fmtSigned(q.change)} (${fmtPct(q.change_percent)})`;
  } else {
    topPrice.textContent = '—';
    topChange.className = 'tq-change flat';
    topChange.textContent = '—';
  }
  document.title = `${state.symbol} · Tradeview`;
  updateChartHeadQuote();
  updateWatchlistQuotes();
  updateRightQuote();
}

/* --------------------------------------------------------------- symbol / chart */
async function openSymbol(symbol, { initial = false } = {}) {
  const clean = String(symbol || '').trim().toUpperCase();
  if (clean !== state.symbol) stopReplayMode();
  if (!/^[A-Z0-9.\-^]{1,12}$/.test(clean)) {
    toast({ title: 'Invalid symbol', message: 'Use up to 12 characters: letters, digits, dots or dashes.', type: 'error' });
    return;
  }
  if (clean !== state.symbol) {
    profileCache.delete(clean);
    chart?.clearCompare();
  }
  const known = universeBy.get(clean) || profileCache.get(clean);
  state.panes = updatePane(state.panes, state.activePane, { symbol: clean });
  set({ symbol: clean, name: known?.name || clean, quote: quoteCache.get(clean) || null });
  $('#palette')?.setAttribute('hidden', '');
  closePopover();
  goto('chart', { silent: true });
  setRightPanel(!isNarrowPanel());
  renderChartHead();
  updateTopQuoteName();
  updateQuoteUI();
  showChartLoader();
  await Promise.allSettled([
    loadChart({ fit: true }),
    ensureQuote(clean),
    loadProfile(clean),
  ]);
  if (!initial) loadCompareData();
  if (state.rightOpen && !isNarrowPanel()) renderRight(state.rightTab);
  refreshStatus();
  if (state.view === 'chart') {
    applyChartPosition(clean);
    refreshTradePanel({ quiet: true });
    chart?.canvas?.focus?.({ preventScroll: true });
  }
}

function updateTopQuoteName() {
  $('#topSymbol').textContent = state.symbol;
  $('#topName').textContent = state.name || state.symbol;
}

async function ensureQuote(symbol) {
  if (quoteCache.has(symbol)) { updateQuoteUI(); return; }
  await fetchQuotes([symbol]);
  state.quote = quoteCache.get(symbol) || state.quote;
  updateQuoteUI();
}

async function loadChart({ fit = true } = {}) {
  return loadPane(state.activePane, { fit });
}

/** Load one pane's history without disturbing the others. */
async function loadPane(index, { fit = true } = {}) {
  const pane = state.panes[index];
  const instance = paneCharts[index];
  if (!pane || !instance) return;
  const { symbol, tf } = pane;
  const seq = (paneSeq[index] || 0) + 1;
  paneSeq[index] = seq;
  paneAbort[index]?.abort();
  const controller = new AbortController();
  paneAbort[index] = controller;
  const active = index === state.activePane;
  if (active) showChartLoader(index);
  try {
    const baseTf = TF_BASE(tf);
    const lookback = TF_LOOKBACK_DAYS[tf];
    const start = lookback ? new Date(Date.now() - lookback * 86400000).toISOString() : undefined;
    const res = await api.history(symbol, baseTf, { adjusted: state.adjust, signal: controller.signal, start });
    if (seq !== paneSeq[index] || controller.signal.aborted) return;
    let candles = res.candles || [];
    if (TF_AGG[tf]) candles = aggregateCandles(candles, TF_AGG[tf]);
    if (!candles.length) {
      instance.setData([], { symbol, tf, adjusted: res.adjusted, stale: res.stale });
      paneLoaded[index] = false;
      if (active) showChartEmpty(index);
      return;
    }
    instance.setMeta({
      symbol,
      tf,
      adjusted: res.adjusted,
      stale: res.stale,
      previousClose: quoteCache.get(symbol)?.previous_close,
      currency: quoteCache.get(symbol)?.currency,
    });
    instance.setData(candles, { symbol, tf, adjusted: res.adjusted, stale: res.stale }, { fit });
    instance.setDrawings(getDrawings(symbol, tf));
    // A timeframe or symbol change loads a different drawing view, so the
    // history controls must reflect that view rather than the previous one.
    if (index === state.activePane) syncDrawButtons();
    paneLoaded[index] = true;
    clearPaneOverlays(index);
    if (!active) return;
    lastCandles = candles;
    const providers = (res.providers || []).join(', ') || 'cache';
    const flags = [
      `${candles.length} bars`,
      `${TF_LABEL[tf] || tf} · ${res.adjusted ? 'adjusted' : 'raw'}`,
      providers,
      res.stale ? 'cached' : 'live',
    ];
    if (TF_AGG[tf]) flags.push(`from ${baseTf}`);
    if (res.coverage_complete === false) flags.push('partial coverage');
    $('#statusLeft').textContent = flags.join(' · ');
    $('#statusRight').textContent = TF_AGG[tf]
      ? 'Aggregated from daily bars · scroll to zoom · drag to pan'
      : tf === '1d' ? 'Scroll to zoom · drag to pan · double-click to fit' : 'Delayed intraday bars · scroll to zoom';
    renderChartHead();
    if (state.compare) loadCompareData();
  } catch (err) {
    if (controller.signal.aborted || seq !== paneSeq[index]) return;
    if (active) showChartError(index, err);
  }
}

function clearPaneOverlays(index) {
  for (const kind of ['loader', 'empty', 'error']) {
    const box = paneOverlay(index, kind);
    if (box) box.hidden = true;
  }
}

function showChartLoader(index = state.activePane) {
  const loader = paneOverlay(index, 'loader');
  if (loader) {
    loader.hidden = false;
    const text = loader.querySelector('span:last-child');
    if (text) text.textContent = 'Loading chart…';
  }
  for (const kind of ['empty', 'error']) {
    const box = paneOverlay(index, kind);
    if (box) box.hidden = true;
  }
}

function showChartEmpty(index = state.activePane) {
  const box = paneOverlay(index, 'empty');
  const pane = state.panes[index] || state;
  if (!box) return;
  box.innerHTML = `${icon('chart')}<b>No bars for this range</b><span>${esc(pane.symbol)} has no ${esc(pane.tf)} candles available right now.</span><button class="btn btn-sm" data-retry>Try again</button>`;
  box.hidden = false;
  box.querySelector('[data-retry]')?.addEventListener('click', () => loadPane(index, { fit: true }));
  const loader = paneOverlay(index, 'loader');
  if (loader) loader.hidden = true;
  if (index === state.activePane) $('#statusLeft').textContent = 'No data returned for this range.';
}

function showChartError(index, err) {
  const box = paneOverlay(index, 'error');
  if (!box) return;
  box.innerHTML = `${icon('info')}<b>Could not load the chart</b><span>${esc(err.message || 'The data source did not respond.')}</span><button class="btn btn-sm" data-retry>Retry</button>`;
  box.hidden = false;
  box.querySelector('[data-retry]')?.addEventListener('click', () => loadPane(index, { fit: true }));
  const loader = paneOverlay(index, 'loader');
  if (loader) loader.hidden = true;
  if (index === state.activePane) $('#statusLeft').textContent = 'Chart request failed.';
}

function changeTimeframe(tf) {
  if (!TF_LIST.includes(tf)) return;
  stopReplayMode();
  state.panes = updatePane(state.panes, state.activePane, { tf });
  set({ tf });
  paintTimeframe();
  chart.scrollToEnd();
  showChartLoader(state.activePane);
  loadChart();
  loadCompareData();
}

function paintTimeframe() {
  const group = $('#tfGroup');
  group.innerHTML = TF_LIST.map((tf) => `<button class="tf-btn ${state.tf === tf ? 'is-active' : ''}" data-tf="${tf}" aria-pressed="${state.tf === tf}">${TF_LABEL[tf]}</button>`).join('');
  group.querySelectorAll('[data-tf]').forEach((btn) => btn.addEventListener('click', () => changeTimeframe(btn.dataset.tf)));
}

function paintChartTabs() {
  const label = CHART_TYPES.find(([id]) => id === state.chartType)?.[1];
  $('#chartTypeLabel').textContent = label || 'Candles';
  const active = Object.entries(state.indicators).some(([key, value]) => (
    ['sma20', 'sma50', 'ema21', 'bb', 'vwap', 'rsi', 'macd'].includes(key) ? value : false
  )) || state.indicators.volume === false;
  $('#indicatorBtn').classList.toggle('is-on', active);
  $('#adjustBtn').classList.toggle('is-on', state.adjust);
  $('#logBtn').classList.toggle('is-on', state.log);
  $('#compareBtn').classList.toggle('is-on', !!state.compare);
}

function renderChartHead() {
  const q = quoteFor();
  const fallback = lastCandles[lastCandles.length - 1];
  const price = q?.price ?? fallback?.close;
  const prev = q?.previous_close ?? (lastCandles.length > 1 ? lastCandles[lastCandles.length - 2].close : null);
  const change = price != null && prev != null ? price - prev : null;
  const pct = change != null && prev ? (change / prev) * 100 : null;
  const info = universeBy.get(state.symbol) || profileCache.get(state.symbol) || {};
  const type = (info.type || 'stock').toUpperCase();
  const inList = activeList()?.items?.includes(state.symbol);
  const cls = signedClass(pct);
  const open = q?.open ?? fallback?.open;
  const high = q?.high ?? fallback?.high;
  const low = q?.low ?? fallback?.low;
  const volume = q?.volume ?? fallback?.volume;
  const ccy = q?.currency || info.currency;
  const cap = info.market_cap;
  $('#chartHead').innerHTML = `
    <div class="ch-sym">
      <div class="ch-sym-line">
        <span class="ch-symbol">${esc(state.symbol)}</span>
        <span class="ch-type">${esc(type)}</span>
        ${ccy ? `<span class="ch-type" title="${esc(displayCurrency(ccy))}">${esc(displayCurrency(ccy))}</span>` : ''}
      </div>
      <div class="ch-name" title="${esc(state.name)}">${esc(state.name || state.symbol)}</div>
    </div>
    <div>
      <div class="ch-price-block">
        <span class="ch-price" id="chPrice">${price != null ? fmtQuote(price, ccy) : '—'}</span>
        <span class="ch-change ${cls}" id="chChange">${change != null ? `${fmtSigned(change)} (${fmtPct(pct)})` : '—'}</span>
      </div>
      <div class="ch-meta" id="chMeta">
        <span>O ${open != null ? fmtQuote(open, ccy) : '—'}</span><span class="dot"></span>
        <span>H ${high != null ? fmtQuote(high, ccy) : '—'}</span><span class="dot"></span>
        <span>L ${low != null ? fmtQuote(low, ccy) : '—'}</span><span class="dot"></span>
        <span>Vol ${volume != null ? fmtVolume(volume) : '—'}</span>
      </div>
    </div>
    <div class="ch-stats">
      <div class="ch-stat"><span>Prev close</span><b id="chPrev">${prev != null ? fmtQuote(prev, ccy) : '—'}</b></div>
      <div class="ch-stat"><span>Day range</span><b id="chRange">${low != null && high != null ? `${fmtQuote(low, ccy)} – ${fmtQuote(high, ccy)}` : '—'}</b></div>
      <div class="ch-stat"><span>Volume</span><b id="chVolume">${volume != null ? fmtVolume(volume) : '—'}</b></div>
      <div class="ch-stat"><span>Mkt cap</span><b id="chCap">${cap ? fmtCompact(cap) : '—'}</b></div>
    </div>
    <div class="ch-trade">
      <button class="btn btn-sm btn-buy" id="chBuy" title="Paper buy (Shift+B)">Buy</button>
      <button class="btn btn-sm btn-sell" id="chSell" title="Paper sell (Shift+S)">Sell</button>
    </div>
    <div class="ch-actions">
      <button class="icon-btn ${inList ? 'is-on' : ''}" id="chStar" title="${inList ? 'Remove from watchlist' : 'Add to watchlist'}" aria-label="Toggle watchlist">
        ${icon('star')}
      </button>
      <button class="icon-btn" id="chAlert" title="Create price alert" aria-label="Create alert">${icon('bell')}</button>
      <button class="btn btn-sm" id="chDetails">${icon('info')}<span>Details</span></button>
    </div>`;
  $('#chStar').addEventListener('click', () => toggleCurrentSymbol());
  $('#chAlert').addEventListener('click', () => { showRightPanel('alerts'); });
  $('#chDetails').addEventListener('click', () => showRightPanel('overview'));
  $('#chBuy').addEventListener('click', () => openTicket('buy'));
  $('#chSell').addEventListener('click', () => openTicket('sell'));
}

function updateChartHeadQuote() {
  if (!$('#chPrice')) return;
  const q = quoteFor();
  const fallback = lastCandles[lastCandles.length - 1];
  const price = q?.price ?? fallback?.close;
  const prev = q?.previous_close ?? (lastCandles.length > 1 ? lastCandles[lastCandles.length - 2].close : null);
  const change = price != null && prev != null ? price - prev : null;
  const pct = change != null && prev ? (change / prev) * 100 : null;
  $('#chPrice').textContent = price != null ? fmtQuote(price, q?.currency) : '—';
  const chg = $('#chChange');
  chg.className = `ch-change ${signedClass(pct)}`;
  chg.textContent = change != null ? `${fmtSigned(change)} (${fmtPct(pct)})` : '—';
  const open = q?.open ?? fallback?.open;
  const high = q?.high ?? fallback?.high;
  const low = q?.low ?? fallback?.low;
  const volume = q?.volume ?? fallback?.volume;
  const ccy = q?.currency;
  $('#chMeta').innerHTML = `<span>O ${open != null ? fmtQuote(open, ccy) : '—'}</span><span class="dot"></span>
    <span>H ${high != null ? fmtQuote(high, ccy) : '—'}</span><span class="dot"></span>
    <span>L ${low != null ? fmtQuote(low, ccy) : '—'}</span><span class="dot"></span>
    <span>Vol ${volume != null ? fmtVolume(volume) : '—'}</span>`;
  $('#chPrev').textContent = prev != null ? fmtQuote(prev, ccy) : '—';
  $('#chRange').textContent = low != null && high != null ? `${fmtQuote(low, ccy)} – ${fmtQuote(high, ccy)}` : '—';
  $('#chVolume').textContent = volume != null ? fmtVolume(volume) : '—';
  const cap = (universeBy.get(state.symbol) || profileCache.get(state.symbol))?.market_cap;
  $('#chCap').textContent = cap ? fmtCompact(cap) : '—';
}

function updateChipStates() {
  $('#adjustBtn')?.classList.toggle('is-on', state.adjust);
  $('#logBtn')?.classList.toggle('is-on', state.log);
  $('#compareBtn')?.classList.toggle('is-on', !!state.compare);
  $('#chartTypeBtn')?.classList.toggle('is-on', state.chartType !== 'candles');
}

async function toggleCurrentSymbol() {
  const list = activeList();
  if (!list) { toast({ title: 'No watchlist', type: 'error' }); return; }
  const present = list.items.includes(state.symbol);
  if (present) await removeFromList(list, state.symbol);
  else await addToList(list, state.symbol);
  renderChartHead();
}

/* -------------------------------------------------------------------- compare */
async function loadCompareData() {
  if (!state.compare) { chart.clearCompare(); paintChartTabs(); return; }
  try {
    const tf = state.tf;
    const lookback = TF_LOOKBACK_DAYS[tf];
    const start = lookback ? new Date(Date.now() - lookback * 86400000).toISOString() : undefined;
    const res = await api.history(state.compare, TF_BASE(tf), { adjusted: state.adjust, start });
    let rows = res.candles || [];
    if (TF_AGG[tf]) rows = aggregateCandles(rows, TF_AGG[tf]);
    if (!rows.length) throw new Error('no compare data');
    chart.setCompare(rows.map((c) => ({ ts: c.ts, close: c.close })), state.compare);
    paintChartTabs();
  } catch {
    toast({ title: 'Compare unavailable', message: `Could not load ${state.compare}.`, type: 'error' });
    set({ compare: null });
    chart.clearCompare();
    paintChartTabs();
  }
}

function openComparePicker(anchor) {
  let query = '';
  const { modal, close } = openModal(`
    <div class="modal-head">
      <div><div class="modal-title">Compare with another symbol</div><div class="modal-sub">Overlay normalized price performance on this chart.</div></div>
      <button class="icon-btn sm" data-close aria-label="Close">${icon('x')}</button>
    </div>
    <div class="form-grid">
      <input class="field" id="cmpInput" placeholder="Search a US stock or ETF…" autocomplete="off" spellcheck="false">
      <div id="cmpResults" style="min-height:120px;max-height:260px;overflow:auto"></div>
    </div>
    ${state.compare ? '<div class="modal-foot"><button class="btn btn-danger" id="cmpRemove">Remove compare</button></div>' : ''}`,
  { className: 'wide' });
  const input = modal.querySelector('#cmpInput');
  const results = modal.querySelector('#cmpResults');
  let list = [];
  let active = 0;

  const paint = () => {
    if (!list.length) { results.innerHTML = '<div class="empty">Type a symbol or company name.</div>'; return; }
    results.innerHTML = list.slice(0, 9).map((row, i) => `
      <button class="palette-item ${i === active ? 'is-active' : ''}" data-sym="${esc(row.symbol)}">
        <span class="pi-sym">${esc(row.symbol)}</span>
        <span class="pi-name">${esc(row.name)}</span>
        <span class="pi-tag">${esc(row.type || 'stock')}</span>
      </button>`).join('');
    results.querySelectorAll('[data-sym]').forEach((btn) => btn.addEventListener('click', () => pick(btn.dataset.sym)));
  };
  const pick = (symbol) => {
    set({ compare: symbol });
    close();
    loadCompareData();
    toast({ title: 'Comparing', message: `${state.symbol} vs ${symbol}`, type: 'success', timeout: 2200 });
  };
  const run = debounce(async () => {
    try {
      const res = await api.search(query, 9);
      list = res.results.filter((r) => r.symbol !== state.symbol);
      active = 0;
      paint();
    } catch { /* keep local */ }
  }, 160);
  input.addEventListener('input', () => {
    query = input.value.trim();
    list = localSearch(query, 9).filter((r) => r.symbol !== state.symbol);
    paint();
    if (query) run();
  });
  input.addEventListener('keydown', (e) => {
    if (e.key === 'ArrowDown') { e.preventDefault(); active = Math.min(list.length - 1, active + 1); paint(); }
    else if (e.key === 'ArrowUp') { e.preventDefault(); active = Math.max(0, active - 1); paint(); }
    else if (e.key === 'Enter' && list[active]) { e.preventDefault(); pick(list[active].symbol); }
  });
  modal.querySelector('#cmpRemove')?.addEventListener('click', () => {
    set({ compare: null });
    chart.clearCompare();
    paintChartTabs();
    close();
  });
  list = POPULAR.filter((s) => s !== state.symbol).map((s) => ({ symbol: s, name: universeBy.get(s)?.name || s, type: universeBy.get(s)?.type || 'stock' }));
  paint();
  setTimeout(() => input.focus(), 40);
}

/* ---------------------------------------------------------------- chart controls */
function bindChartControls() {
  $('#chartTypeBtn').addEventListener('click', (e) => {
    const pop = openPopover(e.currentTarget, `
      <div class="popover-title">Chart type</div>
      ${CHART_TYPES.map(([id, label]) => `<button class="pop-item ${state.chartType === id ? 'is-active' : ''}" data-type="${id}">
        <span>${label}</span><svg class="ic check"><use href="#i-check"/></svg></button>`).join('')}`,
    { onMount: (el, close) => {
      el.querySelectorAll('[data-type]').forEach((btn) => btn.addEventListener('click', () => {
        stopReplayMode();
        state.panes = updatePane(state.panes, state.activePane, { chartType: btn.dataset.type });
        set({ chartType: btn.dataset.type });
        chart.setType(state.chartType);
        paintChartTabs();
        updateChipStates();
        close();
      }));
    } });
    return pop;
  });

  $('#indicatorBtn').addEventListener('click', (e) => {
    // The menu is derived from the registry, so a new study appears here without
    // touching the shell. Panes keep the pre-registry order (volume, RSI, MACD)
    // by reading SEPARATE_ORDER backwards.
    const overlays = STUDIES.filter((s) => s.kind === 'overlay');
    const panes = SEPARATE_ORDER.map((id) => STUDIES.find((s) => s.id === id)).filter(Boolean).reverse();
    const row = (s) => `<label class="pop-check"><input type="checkbox" data-ind="${s.id}" ${isEnabled(s, state.indicators) ? 'checked' : ''}> ${s.menuLabel || s.label}</label>`;
    openPopover(e.currentTarget, `
      <div class="popover-title">Overlays</div>
      ${overlays.map(row).join('')}
      <div class="pop-sep"></div>
      <div class="popover-title">Panes</div>
      ${panes.map(row).join('')}`,
    { onMount: (el) => {
      el.querySelectorAll('[data-ind]').forEach((box) => box.addEventListener('change', () => {
        const key = box.dataset.ind;
        const next = { ...state.indicators, [key]: box.checked };
        if (key === 'volume' && box.checked) delete next.volume;
        set({ indicators: next });
        paneCharts.forEach((instance) => instance?.setIndicators(state.indicators));
        paintChartTabs();
        chart._ephemeral = null;
        chart.dirty = true;
      }));
    } });
  });

  $('#compareBtn').addEventListener('click', (e) => openComparePicker(e.currentTarget));

  $('#layoutBtn').addEventListener('click', (e) => openPopover(e.currentTarget, `
    <div class="popover-title">Chart layout</div>
    ${LAYOUTS.map((l) => `<button class="pop-item ${state.layout === l ? 'is-active' : ''}" data-layout="${l}">
      <span>${LAYOUT_LABELS[l]}</span><svg class="ic check"><use href="#i-check"/></svg></button>`).join('')}`,
  { onMount: (el, close) => {
    el.querySelectorAll('[data-layout]').forEach((btn) => btn.addEventListener('click', () => {
      setLayout(btn.dataset.layout);
      close();
    }));
  } }));

  $('#adjustBtn').addEventListener('click', () => toggleAdjust());
  $('#logBtn').addEventListener('click', () => {
    set({ log: !state.log });
    paneCharts.forEach((instance) => instance?.setLog(state.log));
    updateChipStates();
    toast({ title: `Log scale ${state.log ? 'on' : 'off'}`, timeout: 1400 });
  });
  $('#snapshotBtn').addEventListener('click', async () => {
    try {
      const blob = await chart.snapshot();
      if (!blob) throw new Error('render failed');
      downloadBlob(blob, `tradeview_${state.symbol}_${state.tf}.png`);
      toast({ title: 'Chart saved', message: `${state.symbol} ${state.tf} PNG`, type: 'success', timeout: 2400 });
    } catch (err) {
      toast({ title: 'Snapshot failed', message: err.message, type: 'error' });
    }
  });
  $('#fullscreenBtn').addEventListener('click', async () => {
    const shell = $('#chartShell');
    try {
      if (!document.fullscreenElement) await shell.requestFullscreen();
      else await document.exitFullscreen();
    } catch {
      toast({ title: 'Fullscreen blocked', message: 'Your browser did not allow fullscreen.', type: 'error' });
    }
  });

  $$('.draw-btn').forEach((btn) => btn.addEventListener('click', () => {
    if (btn.dataset.action === 'magnet') {
      const next = !chart.magnet;
      paneCharts.forEach((instance) => instance && instance.setMagnet(next));
      $$('.draw-btn[data-action="magnet"]').forEach((b) => {
        b.classList.toggle('is-active', next);
        b.setAttribute('aria-pressed', String(next));
      });
      return;
    }
    if (btn.dataset.action === 'objects') { openDrawObjects(btn); }
    if (btn.dataset.action === 'undo') { undoDrawings(state.activePane); return; }
    if (btn.dataset.action === 'redo') { redoDrawings(state.activePane); return; }
    if (!btn.dataset.tool) return;
    const tool = btn.dataset.tool;
    chart.setTool(tool);
    $$('.draw-btn').forEach((b) => b.classList.toggle('is-active', b === btn));
    if (tool === 'erase') toast({ title: 'Click a drawing to delete it', timeout: 2200 });
    if (tool === 'channel' || tool === 'pitchfork') {
      toast({ title: `${tool === 'channel' ? 'Parallel channel' : 'Pitchfork'}: click 3 anchors`, timeout: 2600 });
    }
  }));

  $('#drawUndo').addEventListener('click', () => undoDrawings(state.activePane));
  $('#drawRedo').addEventListener('click', () => redoDrawings(state.activePane));

  // Per-canvas Escape handling lives in createChartFor, so every pane gets it.

  // Per-canvas Escape handling lives in createChartFor, so every pane gets it.
}

function toggleAdjust() {
  stopReplayMode();
  set({ adjust: !state.adjust });
  updateChipStates();
  $('#setAdjust')?.classList.toggle('is-on', state.adjust);
  // Adjustment is shared by every pane, so they all reload.
  paneCharts.forEach((_, index) => {
    showChartLoader(index);
    loadPane(index, { fit: false });
  });
  loadCompareData();
}

/* --------------------------------------------------------------------- watchlist */
function activeList() {
  return state.watchlists.find((w) => String(w.id) === String(state.activeListId)) || state.watchlists[0] || null;
}

function activeListItems() {
  return activeList()?.items || [];
}

async function loadWatchlists() {
  let lists = null;
  let remoteOk = false;
  try {
    const res = await api.watchlists();
    remoteOk = true;
    lists = res.watchlists;
    if (!lists.length) {
      const created = await api.createWatchlist(DEFAULT_LISTS[0].name);
      for (const symbol of DEFAULT_LISTS[0].items) {
        try { await api.addItem(created.id, symbol); } catch { /* duplicate */ }
      }
      const fresh = await api.watchlists();
      lists = fresh.watchlists;
    }
  } catch {
    lists = cachedWatchlists();
  }
  remoteLists = remoteOk;
  if (!lists || !lists.length) {
    lists = [{ id: 'local_core', name: DEFAULT_LISTS[0].name, items: [...DEFAULT_LISTS[0].items] }];
    remoteLists = false;
  }
  state.watchlists = lists.map((w) => ({ ...w, items: [...(w.items || [])] }));
  if (!state.watchlists.some((w) => String(w.id) === String(state.activeListId))) {
    state.activeListId = state.watchlists[0].id;
  }
  cacheWatchlists(state.watchlists);
  renderWatchlist();
  renderChartHead();
}

function renderWatchlist() {
  const tabs = $('#wlTabs');
  const list = $('#wlList');
  if (!tabs || !list) return;
  const active = activeList();
  $('#wlCount').textContent = active?.items.length ?? 0;
  tabs.innerHTML = state.watchlists.map((w) => `<button class="wl-tab ${active && String(w.id) === String(active.id) ? 'is-active' : ''}" data-list="${esc(w.id)}" role="tab">${esc(w.name)} <span style="opacity:.5">${w.items.length}</span></button>`).join('');
  tabs.querySelectorAll('[data-list]').forEach((btn) => btn.addEventListener('click', () => {
    state.activeListId = btn.dataset.list;
    renderWatchlist();
    refreshQuotes();
  }));
  if (!active || !active.items.length) {
    list.innerHTML = `<div class="empty">${icon('star')}<span>This list is empty.</span><span style="font-size:10px">Search or add a symbol below.</span></div>`;
    return;
  }
  list.innerHTML = active.items.map((symbol) => {
    const info = universeBy.get(symbol) || profileCache.get(symbol) || { name: symbol };
    const q = quoteCache.get(symbol);
    const cls = q ? signedClass(q.change_percent) : 'flat';
    return `<div class="wl-row ${symbol === state.symbol ? 'is-active' : ''}" data-symbol="${esc(symbol)}" role="listitem" tabindex="0">
      <div>
        <div class="wl-sym">${esc(symbol)}</div>
        <div class="wl-name" title="${esc(info.name || symbol)}">${esc(info.name || symbol)}</div>
      </div>
      <div>
        <div class="wl-price">${q ? fmtQuote(q.price, q.currency) : '—'}</div>
        <div class="wl-chg ${cls}">${q ? fmtPct(q.change_percent) : '—'}</div>
      </div>
      <button class="wl-remove" data-remove="${esc(symbol)}" aria-label="Remove ${esc(symbol)}">${icon('x')}</button>
    </div>`;
  }).join('');
  list.querySelectorAll('.wl-row').forEach((row) => {
    row.addEventListener('click', (e) => {
      if (e.target.closest('[data-remove]')) return;
      openSymbol(row.dataset.symbol);
      if (isMobile()) closeMobileDrawers();
    });
    row.addEventListener('keydown', (e) => {
      if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); openSymbol(row.dataset.symbol); }
    });
  });
  list.querySelectorAll('[data-remove]').forEach((btn) => btn.addEventListener('click', async (e) => {
    e.stopPropagation();
    const listRef = activeList();
    if (listRef) await removeFromList(listRef, btn.dataset.remove);
    renderChartHead();
  }));
}

function updateWatchlistQuotes() {
  $$('#wlList .wl-row').forEach((row) => {
    const q = quoteCache.get(row.dataset.symbol);
    if (!q) return;
    const price = row.querySelector('.wl-price');
    const chg = row.querySelector('.wl-chg');
    if (price) price.textContent = fmtQuote(q.price, q.currency);
    if (chg) {
      chg.textContent = fmtPct(q.change_percent);
      chg.className = `wl-chg ${signedClass(q.change_percent)}`;
    }
  });
}

async function addToList(list, symbol) {
  const clean = symbol.trim().toUpperCase();
  if (!/^[A-Z0-9.\-^]{1,12}$/.test(clean)) { toast({ title: 'Invalid symbol', type: 'error' }); return false; }
  if (list.items.includes(clean)) { toast({ title: `${clean} is already in ${list.name}`, timeout: 2200 }); return false; }
  if (remoteLists) {
    try {
      const updated = await api.addItem(list.id, clean);
      Object.assign(list, updated);
    } catch (err) {
      if (err.status === 409) { toast({ title: `${clean} is already in this list`, timeout: 2200 }); return false; }
      toast({ title: 'Could not add symbol', message: err.message, type: 'error' });
      return false;
    }
  } else {
    list.items.push(clean);
  }
  cacheWatchlists(state.watchlists);
  renderWatchlist();
  ensureQuote(clean);
  refreshQuotes();
  toast({ title: `Added ${clean}`, message: list.name, type: 'success', timeout: 2200 });
  return true;
}

async function removeFromList(list, symbol) {
  if (remoteLists) {
    try {
      const updated = await api.removeItem(list.id, symbol);
      Object.assign(list, updated);
    } catch (err) {
      toast({ title: 'Could not remove symbol', message: err.message, type: 'error' });
      return;
    }
  } else {
    list.items = list.items.filter((s) => s !== symbol);
  }
  cacheWatchlists(state.watchlists);
  renderWatchlist();
  toast({ title: `Removed ${symbol}`, timeout: 1800 });
}

async function createListFlow() {
  const name = await promptDialog({ title: 'New watchlist', label: 'List name', placeholder: 'e.g. Semis', confirmLabel: 'Create' });
  if (!name) return;
  let created = null;
  if (remoteLists) {
    try { created = await api.createWatchlist(name); } catch (err) {
      toast({ title: 'Could not create list', message: err.message, type: 'error' });
      return;
    }
  } else {
    created = { id: `local_${Date.now()}`, name, items: [] };
  }
  state.watchlists.push(created);
  state.activeListId = created.id;
  cacheWatchlists(state.watchlists);
  renderWatchlist();
  refreshQuotes();
  toast({ title: 'Watchlist created', message: name, type: 'success' });
}

async function renameListFlow() {
  const list = activeList();
  if (!list) return;
  const name = await promptDialog({ title: 'Rename watchlist', label: 'List name', value: list.name, confirmLabel: 'Rename' });
  if (!name) return;
  if (remoteLists) {
    try {
      const updated = await api.renameWatchlist(list.id, name);
      Object.assign(list, updated);
    } catch (err) {
      toast({ title: 'Could not rename list', message: err.message, type: 'error' });
      return;
    }
  } else {
    list.name = name;
  }
  cacheWatchlists(state.watchlists);
  renderWatchlist();
}

async function deleteListFlow() {
  const list = activeList();
  if (!list) return;
  if (state.settings.confirmWatchlistDelete) {
    const ok = await confirmDialog({
      title: `Delete “${list.name}”?`,
      message: 'Symbols are not removed from other lists.',
      confirmLabel: 'Delete list',
      danger: true,
    });
    if (!ok) return;
  }
  if (remoteLists && !String(list.id).startsWith('local_')) {
    try { await api.deleteWatchlist(list.id); } catch (err) {
      toast({ title: 'Could not delete list', message: err.message, type: 'error' });
      return;
    }
  }
  state.watchlists = state.watchlists.filter((w) => String(w.id) !== String(list.id));
  state.activeListId = state.watchlists[0]?.id ?? null;
  if (!state.watchlists.length) {
    state.watchlists = [{ id: `local_${Date.now()}`, name: 'Watchlist', items: [] }];
    state.activeListId = state.watchlists[0].id;
  }
  cacheWatchlists(state.watchlists);
  renderWatchlist();
  refreshQuotes();
}

/* ------------------------------------------------------------------- right panel */
function showRightPanel(tab = 'overview') {
  state.rightOpen = true;
  if (isNarrowPanel()) {
    $('#rightPanel').classList.add('is-open');
    $('#backdrop').hidden = false;
    $('#backdrop').classList.add('visible');
  } else {
    $('#rightPanel').classList.remove('is-hidden');
    $('.workspace').classList.remove('rp-closed');
  }
  renderRight(tab);
}

function setRightPanel(open) {
  state.rightOpen = open;
  if (isNarrowPanel()) {
    $('#rightPanel').classList.toggle('is-open', open);
    const anyDrawer = $('#sidebar').classList.contains('is-open');
    $('#backdrop').hidden = !(open || anyDrawer);
    $('#backdrop').classList.toggle('visible', open || anyDrawer);
  } else {
    $('#rightPanel').classList.toggle('is-hidden', !open);
    $('.workspace').classList.toggle('rp-closed', !open);
  }
}

function bindRightPanel() {
  $$('#rpTabs .rp-tab').forEach((tab) => tab.addEventListener('click', () => renderRight(tab.dataset.rp)));
  $('#rpClose').addEventListener('click', () => setRightPanel(false));
  $('#backdrop').addEventListener('click', () => {
    closeMobileDrawers();
    setRightPanel(false);
    $('#backdrop').hidden = true;
    $('#backdrop').classList.remove('visible');
  });
}

function closeMobileDrawers() {
  $('#sidebar')?.classList.remove('is-open');
  $('#rightPanel')?.classList.remove('is-open');
  $('#backdrop').hidden = true;
  $('#backdrop').classList.remove('visible');
}

let rightSeq = 0;

async function renderRight(tab = state.rightTab) {
  state.rightTab = tab;
  $$('#rpTabs .rp-tab').forEach((btn) => btn.classList.toggle('is-active', btn.dataset.rp === tab));
  const body = $('#rpBody');
  if (!body) return;
  const seq = ++rightSeq;
  const symbol = state.symbol;
  const q = quoteFor(symbol);
  const cachedProfile = profileCache.get(symbol);
  if ((tab === 'overview' || tab === 'financials') && !cachedProfile) {
    body.innerHTML = `<div class="empty"><span class="spinner"></span><span>Loading ${esc(symbol)} fundamentals…</span></div>`;
    await loadProfile(symbol);
    if (seq !== rightSeq || symbol !== state.symbol) return;
  }
  if (tab === 'news') {
    body.innerHTML = `<div class="empty"><span class="spinner"></span><span>Loading headlines…</span></div>`;
    try {
      const res = await api.news(symbol);
      if (seq !== rightSeq) return;
      body.innerHTML = rightNewsHTML(res.items || []);
      body.querySelector('#rpAllNews')?.addEventListener('click', (e) => { e.preventDefault(); goto('news'); });
    } catch (err) {
      body.innerHTML = `<div class="empty">${icon('info')}<span>News unavailable.</span></div>`;
    }
    return;
  }
  if (tab === 'financials') { body.innerHTML = rightFinancialsHTML(profileCache.get(symbol), q); return; }
  if (tab === 'alerts') { body.innerHTML = rightAlertsHTML(); bindRightAlerts(); return; }
  body.innerHTML = rightOverviewHTML(profileCache.get(symbol), q);
  bindRightOverview();
}

async function loadProfile(symbol) {
  if (profileCache.has(symbol)) return profileCache.get(symbol);
  try {
    const profile = await api.profile(symbol);
    profileCache.set(symbol, profile);
    if (symbol === state.symbol) {
      if (profile.name && profile.name !== state.name) {
        set({ name: profile.name });
        updateTopQuoteName();
        renderChartHead();
      }
      if (state.rightTab === 'overview' || state.rightTab === 'financials') {
        const body = $('#rpBody');
        if (body) body.innerHTML = state.rightTab === 'financials' ? rightFinancialsHTML(profile, quoteFor(symbol)) : rightOverviewHTML(profile, quoteFor(symbol));
        if (state.rightTab === 'overview') bindRightOverview();
      }
      updateChartHeadQuote();
    }
    return profile;
  } catch {
    if (symbol === state.symbol) {
      const body = $('#rpBody');
      if (body && (state.rightTab === 'overview' || state.rightTab === 'financials')) {
        body.innerHTML = `<div class="empty">${icon('info')}<span>Fundamentals are unavailable for ${esc(symbol)} right now.</span></div>`;
      }
    }
    return null;
  }
}

function rpVal(value, kind = 'number', ccy = null) {
  if (value == null) return '—';
  if (kind === 'compact') return fmtCompact(value);
  if (kind === 'pct') return fmtPct(value * 100);
  if (kind === 'price') return fmtQuote(value, ccy);
  if (kind === 'int') return Number(value).toLocaleString('en-US');
  if (typeof value === 'number') return Number(value).toFixed(2);
  return esc(value);
}

function rightOverviewHTML(profile, q) {
  const p = profile || {};
  const price = q?.price ?? lastCandles[lastCandles.length - 1]?.close;
  const prev = q?.previous_close ?? (lastCandles.length > 1 ? lastCandles[lastCandles.length - 2].close : null);
  const pct = price != null && prev ? ((price - prev) / prev) * 100 : null;
  const lo = p.week52_low;
  const hi = p.week52_high;
  const ccy = q?.currency || p.currency;
  const inList = activeList()?.items?.includes(state.symbol);
  const markPct = lo != null && hi != null && price != null && hi > lo ? clamp(((price - lo) / (hi - lo)) * 100, 0, 100) : null;
  return `
    <div class="rp-hero">
      <div><div class="rp-sym">${esc(state.symbol)}</div><div class="rp-name">${esc(p.name || state.name)}</div></div>
      <div><div class="rp-price" id="rpPrice">${price != null ? fmtQuote(price, ccy) : '—'}</div><div class="rp-chg ${signedClass(pct)}" id="rpChg">${pct != null ? fmtPct(pct) : '—'}</div></div>
    </div>
    <div class="rp-tags">
      <span class="tag gold">${esc((p.type || 'stock').toUpperCase())}</span>
      ${p.exchange ? `<span class="tag">${esc(p.exchange)}</span>` : ''}
      ${p.sector ? `<span class="tag green">${esc(p.sector)}</span>` : ''}
      ${q?.stale ? '<span class="tag">delayed cache</span>' : ''}
    </div>
    <div style="display:flex;gap:6px">
      <button class="btn btn-sm" style="flex:1" id="rpStar">${icon('star')} ${inList ? 'In watchlist' : 'Add to list'}</button>
      <button class="btn btn-sm" style="flex:1" id="rpAlertBtn">${icon('bell')} Alert</button>
    </div>
    ${markPct != null ? `
    <div class="rp-section">
      <div class="rp-section-title"><span>52-week range</span><span>${fmtQuote(lo, ccy)} – ${fmtQuote(hi, ccy)}</span></div>
      <div class="rp-range">
        <div class="rp-range-bar"><div class="rp-range-fill" style="width:${markPct}%"></div><div class="rp-range-mark" style="left:${markPct}%"></div></div>
        <div class="rp-range-labels"><span>Low</span><span>${price != null ? fmtQuote(price, ccy) : ''}</span><span>High</span></div>
      </div>
    </div>` : ''}
    <div class="rp-section">
      <div class="rp-section-title">Key statistics</div>
      <div class="rp-grid">
        <div class="rp-kv"><span>Market cap</span><b>${rpVal(p.market_cap, 'compact')}</b></div>
        <div class="rp-kv"><span>P/E ratio</span><b>${rpVal(p.pe)}</b></div>
        <div class="rp-kv"><span>EPS (TTM)</span><b>${rpVal(p.eps)}</b></div>
        <div class="rp-kv"><span>Dividend yield</span><b>${rpVal(p.dividend_yield, 'pct')}</b></div>
        <div class="rp-kv"><span>Beta</span><b>${rpVal(p.beta)}</b></div>
        <div class="rp-kv"><span>Avg volume</span><b>${rpVal(p.avg_volume, 'compact')}</b></div>
        <div class="rp-kv"><span>Open</span><b>${q?.open != null ? fmtQuote(q.open, ccy) : '—'}</b></div>
        <div class="rp-kv"><span>Previous close</span><b>${q?.previous_close != null ? fmtQuote(q.previous_close, ccy) : '—'}</b></div>
      </div>
    </div>
    ${p.description ? `<div class="rp-section">
      <div class="rp-section-title">Business summary</div>
      <div class="rp-desc">${esc(p.description)}</div>
    </div>` : ''}
    <div class="rp-section">
      <div class="rp-section-title">Reference</div>
      <div class="rp-grid">
        <div class="rp-kv"><span>Industry</span><b>${esc(p.industry || p.category || '—')}</b></div>
        <div class="rp-kv"><span>Country</span><b>${esc(p.country || 'United States')}</b></div>
        <div class="rp-kv"><span>Employees</span><b>${rpVal(p.employees, 'int')}</b></div>
        <div class="rp-kv"><span>Currency</span><b>${esc(displayCurrency(ccy))}</b></div>
      </div>
      ${p.website ? `<div style="margin-top:9px"><a class="rp-link" href="${esc(p.website)}" target="_blank" rel="noopener noreferrer">${icon('external')} Company website</a></div>` : ''}
      ${p.partial ? '<div class="form-note" style="margin-top:9px">Fundamentals are partial for this security.</div>' : ''}
    </div>`;
}

function bindRightOverview() {
  $('#rpStar')?.addEventListener('click', async () => {
    await toggleCurrentSymbol();
    renderRight('overview');
  });
  $('#rpAlertBtn')?.addEventListener('click', () => renderRight('alerts'));
}

function rightNewsHTML(items) {
  if (!items.length) return `<div class="empty">${icon('news')}<span>No headlines for ${esc(state.symbol)} right now.</span></div>`;
  return `${items.map((item) => `
    <a class="rp-news-item" href="${esc(item.url || '#')}" target="_blank" rel="noopener noreferrer">
      <div class="rp-news-title">${esc(item.title)}</div>
      <div class="rp-news-meta"><span style="color:var(--gold-deep)">${esc(item.publisher)}</span><span>${timeAgo(item.published_at)}</span></div>
    </a>`).join('')}
    <div style="margin-top:12px"><a class="rp-link" href="#" id="rpAllNews">${icon('news')} Open news page</a></div>`;
}

function rightFinancialsHTML(profile, q) {
  const p = profile || {};
  const ccy = q?.currency || p.currency;
  return `
    <div class="rp-hero"><div><div class="rp-sym">${esc(state.symbol)}</div><div class="rp-name">Valuation &amp; fundamentals</div></div>
      <div><div class="rp-price">${q?.price != null ? fmtQuote(q.price, ccy) : '—'}</div><div class="rp-chg">${esc(displayCurrency(ccy))}</div></div></div>
    <div class="rp-section">
      <div class="rp-section-title">Valuation</div>
      <div class="rp-grid">
        <div class="rp-kv"><span>Market cap</span><b>${rpVal(p.market_cap, 'compact')}</b></div>
        <div class="rp-kv"><span>Enterprise value</span><b>${rpVal(p.enterprise_value, 'compact')}</b></div>
        <div class="rp-kv"><span>P/E (TTM)</span><b>${rpVal(p.pe)}</b></div>
        <div class="rp-kv"><span>Forward P/E</span><b>${rpVal(p.forward_pe)}</b></div>
        <div class="rp-kv"><span>PEG</span><b>${rpVal(p.peg)}</b></div>
        <div class="rp-kv"><span>Price / book</span><b>${rpVal(p.price_to_book)}</b></div>
        <div class="rp-kv"><span>Price / sales</span><b>${rpVal(p.price_to_sales)}</b></div>
        <div class="rp-kv"><span>EPS (TTM)</span><b>${rpVal(p.eps)}</b></div>
      </div>
    </div>
    <div class="rp-section">
      <div class="rp-section-title">Profitability</div>
      <div class="rp-grid">
        <div class="rp-kv"><span>Profit margin</span><b>${rpVal(p.profit_margin, 'pct')}</b></div>
        <div class="rp-kv"><span>Return on equity</span><b>${rpVal(p.return_on_equity, 'pct')}</b></div>
        <div class="rp-kv"><span>Revenue</span><b>${rpVal(p.total_revenue, 'compact')}</b></div>
        <div class="rp-kv"><span>Total assets</span><b>${rpVal(p.total_assets, 'compact')}</b></div>
      </div>
    </div>
    <div class="rp-section">
      <div class="rp-section-title">Shares &amp; dividends</div>
      <div class="rp-grid">
        <div class="rp-kv"><span>Shares outstanding</span><b>${rpVal(p.shares_outstanding, 'compact')}</b></div>
        <div class="rp-kv"><span>Dividend yield</span><b>${rpVal(p.dividend_yield, 'pct')}</b></div>
        <div class="rp-kv"><span>Ex-dividend</span><b>${p.ex_dividend_date ? esc(fmtSessionDate(p.ex_dividend_date)) : '—'}</b></div>
        <div class="rp-kv"><span>Beta</span><b>${rpVal(p.beta)}</b></div>
      </div>
    </div>
    <div class="rp-section">
      <div class="rp-section-title">Analysts</div>
      <div class="rp-grid">
        <div class="rp-kv"><span>Consensus</span><b>${esc((p.recommendation || '—').replace(/_/g, ' '))}</b></div>
        <div class="rp-kv"><span>Mean target</span><b>${rpVal(p.target_mean, 'price', ccy)}</b></div>
      </div>
    </div>
    ${p.partial ? '<div class="form-note" style="margin-top:12px">Fundamentals may be partial for ETFs or newly listed securities.</div>' : ''}`;
}

function rightAlertsHTML() {
  const rows = alertsFor(state.symbol);
  const q = quoteFor();
  const ccy = q?.currency;
  return `
    <form class="alert-form" id="rpaForm">
      <div style="display:flex;align-items:center;justify-content:space-between">
        <div class="rp-sym">${esc(state.symbol)}</div>
        <div class="rp-chg ${q ? signedClass(q.change_percent) : 'flat'}">${q ? fmtQuote(q.price, ccy) : '—'}</div>
      </div>
      <label>Condition</label>
      <select class="field" id="rpaCond"><option value="above">Rises above</option><option value="below">Falls below</option></select>
      <label>Target price</label>
      <input class="field mono" id="rpaTarget" type="number" step="0.01" min="0" value="${q?.price ? Number(q.price).toFixed(2) : ''}" required>
      <input class="field" id="rpaNote" maxlength="80" placeholder="Note (optional)">
      <button class="btn btn-gold btn-sm" type="submit">${icon('bell')} Create alert</button>
    </form>
    <div class="alert-list">
      ${rows.length ? rows.map((a) => `<div class="alert-row ${a.triggeredAt ? 'triggered' : ''}">
        <div class="alert-main"><div class="alert-sym"><span class="tag ${alertKindLabel(a) === 'indicator' ? 'green' : ''}">${alertKindLabel(a)}</span> ${esc(alertCondition(a, (v) => fmtQuote(v, ccy)))}</div>
        <div class="alert-cond">${a.triggeredAt ? `Triggered ${timeAgo(a.triggeredAt)} at ${fmtQuote(a.triggerPrice, ccy)}` : esc(a.note || 'Waiting')}</div></div>
        <button class="alert-del" data-del="${esc(a.id)}" aria-label="Delete">${icon('trash')}</button></div>`).join('') : '<div class="empty" style="padding:16px 0">No alerts for this symbol yet.</div>'}
    </div>
    <div class="form-note" style="margin-top:12px">Alerts run on the Tradeview server; delivery is in-app only and uses delayed quotes.</div>`;
}

function bindRightAlerts() {
  $('#rpaForm')?.addEventListener('submit', async (e) => {
    e.preventDefault();
    const target = Number($('#rpaTarget').value);
    if (!target || target <= 0) { toast({ title: 'Enter a target price', type: 'error' }); return; }
    const created = await createAlert({ symbol: state.symbol, condition: $('#rpaCond').value, target, note: $('#rpaNote').value.trim() });
    if (created) toast({ title: 'Alert created', message: `${state.symbol} ${$('#rpaCond').value} ${fmtQuote(target, quoteFor()?.currency)}`, type: 'success' });
    renderRight('alerts');
  });
  $$('#rpBody [data-del]').forEach((btn) => btn.addEventListener('click', async () => {
    await deleteAlert(btn.dataset.del);
    renderRight('alerts');
  }));
}

function updateRightQuote() {
  if (state.rightTab !== 'overview') return;
  const q = quoteFor();
  const price = $('#rpPrice');
  const chg = $('#rpChg');
  if (!price || !chg || !q) return;
  price.textContent = fmtQuote(q.price, q.currency);
  chg.textContent = fmtPct(q.change_percent);
  chg.className = `rp-chg ${signedClass(q.change_percent)}`;
}

/* Alert at a level picked on the chart. The drawing is a price line, so this
   is an ordinary price alert tagged `drawing` for the manager. */
function openLevelAlert(drawing, symbol) {
  const price = Number(drawing?.p);
  if (!Number.isFinite(price) || price <= 0) return;
  const clean = String(symbol || state.symbol).toUpperCase();
  const ccy = quoteCache.get(clean)?.currency;
  const { close } = openModal(`
    <div class="modal-head">
      <div>
        <div class="modal-title">Alert at <span class="td-side-label">${fmtQuote(price, ccy)}</span></div>
        <div class="modal-sub">${esc(clean)} · level from your drawing · checked by the server</div>
      </div>
      <button class="icon-btn sm" data-close aria-label="Close">${icon('x')}</button>
    </div>
    <div class="form-grid">
      <label>Condition
        <select class="field" id="lvlCond">
          <option value="above">Price rises above</option>
          <option value="below">Price falls below</option>
        </select>
      </label>
      <label>Note (optional)
        <input class="field" id="lvlNote" maxlength="80" placeholder="e.g. range high">
      </label>
      <button class="btn btn-gold btn-block" id="lvlCreate">${icon('bell')} Create alert</button>
      <div class="form-note">Price alerts are one-shot: they stop after firing unless you restart them.</div>
    </div>`);

  $('#lvlCreate').addEventListener('click', async () => {
    const condition = $('#lvlCond').value;
    const note = $('#lvlNote').value.trim();
    const created = await createAlert({
      symbol: clean, kind: 'drawing', condition, target: price, note,
    });
    if (!created) return;
    close();
    toast({
      title: 'Alert created',
      message: `${clean} ${condition === 'above' ? 'above' : 'below'} ${fmtQuote(price, ccy)}`,
      type: 'success',
    });
  });
}

/* ---------------------------------------------------------------------- alerts */
const alertKey = (alert) => `${alert.id}:${alert.triggeredAt || ''}`;

async function createAlert(data) {
  try {
    const row = await storeAddAlert(data);
    showAlertsBadge();
    if (state.view === 'alerts') renderAlerts($('#page-alerts'), pageContext());
    return row;
  } catch (err) {
    toast({ title: 'Alert not created', message: err.message, type: 'error' });
    return null;
  }
}

async function deleteAlert(id) {
  try {
    await storeRemoveAlert(id);
    showAlertsBadge();
    if (state.view === 'alerts') renderAlerts($('#page-alerts'), pageContext());
  } catch (err) {
    toast({ title: 'Alert not deleted', message: err.message, type: 'error' });
  }
}

async function clearAlerts() {
  try {
    await storeClearAlerts();
    alertSeen = new Set();
    showAlertsBadge();
  } catch (err) {
    toast({ title: 'Alerts not cleared', message: err.message, type: 'error' });
  }
}

function showAlertsBadge() {
  const badge = $('#alertBadge');
  const active = activeAlerts().length;
  if (badge) badge.hidden = active === 0;
}

async function refreshAlerts({ notify = true } = {}) {
  const before = alertSeen;
  try {
    await loadAlerts();
  } catch {
    return;
  }
  const seen = new Set(state.alerts.map(alertKey));
  const fired = state.alerts.filter((a) => a.triggeredAt && !before.has(alertKey(a)));
  alertSeen = seen;
  const shouldNotify = notify && alertsReady && fired.length > 0;
  alertsReady = true;
  if (shouldNotify) {
    for (const alert of fired) {
      const q = quoteCache.get(alert.symbol);
      toast({
        title: `${alert.symbol} alert triggered`,
        message: `${alertCondition(alert, (v) => fmtQuote(v, q?.currency))} · now ${fmtQuote(alert.triggerPrice, q?.currency)}`,
        type: 'alert',
        timeout: 9000,
      });
    }
    if (state.view === 'alerts') renderAlerts($('#page-alerts'), pageContext());
  }
  showAlertsBadge();
}

/* --------------------------------------------------------------------- palette */
let paletteItems = [];
let paletteIndex = 0;
let paletteQuery = '';
let paletteRemoteSeq = 0;

const COMMANDS = [
  { id: 'go-chart', label: 'Go to chart', icon: 'chart', hint: 'G C' },
  { id: 'go-markets', label: 'Go to markets', icon: 'compass', hint: 'G M' },
  { id: 'go-screener', label: 'Go to screener', icon: 'filter' },
  { id: 'go-paper', label: 'Go to paper trading', icon: 'wallet' },
  { id: 'go-news', label: 'Go to news', icon: 'news' },
  { id: 'go-alerts', label: 'Go to price alerts', icon: 'bell' },
  { id: 'go-settings', label: 'Go to settings', icon: 'settings' },
  { id: 'toggle-watch', label: 'Add or remove current symbol from watchlist', icon: 'star' },
  { id: 'toggle-adjust', label: 'Toggle split/dividend adjustment', icon: 'sliders' },
  { id: 'toggle-log', label: 'Toggle logarithmic scale', icon: 'activity' },
  { id: 'snapshot', label: 'Save chart image (PNG)', icon: 'camera' },
  { id: 'compare', label: 'Compare with another symbol…', icon: 'layers' },
  { id: 'shortcuts', label: 'Keyboard shortcuts', icon: 'help' },
];

function initPalette() {
  const input = $('#paletteInput');
  input.addEventListener('input', () => {
    paletteQuery = input.value.trim();
    paletteIndex = 0;
    paintPalette([...localSearch(paletteQuery, 10), ...filterCommands(paletteQuery)]);
    if (paletteQuery) {
      const seq = ++paletteRemoteSeq;
      setTimeout(async () => {
        if (seq !== paletteRemoteSeq) return;
        try {
          const res = await api.search(paletteQuery, 10);
          if (seq !== paletteRemoteSeq) return;
          const merged = new Map();
          for (const row of paletteItems.filter((x) => x.kind === 'symbol')) merged.set(row.symbol, row);
          for (const row of res.results || []) {
            if (!merged.has(row.symbol)) merged.set(row.symbol, { ...row, kind: 'symbol' });
          }
          const symbols = [...merged.values()].slice(0, 12);
          paletteItems = [...symbols, ...filterCommands(paletteQuery)];
          paletteIndex = 0;
          paintPalette();
          $('#paletteSource').textContent = '7.5k US · 2.4k Xetra · 3.4k LSE + live search';
        } catch { /* offline */ }
      }, 150);
    }
  });
  input.addEventListener('keydown', (e) => {
    if (e.key === 'ArrowDown') { e.preventDefault(); movePalette(1); }
    else if (e.key === 'ArrowUp') { e.preventDefault(); movePalette(-1); }
    else if (e.key === 'Enter') { e.preventDefault(); choosePalette(paletteItems[paletteIndex]); }
    else if (e.key === 'Escape') { e.preventDefault(); closePalette(); }
  });
  $('#palette').addEventListener('mousedown', (e) => {
    if (e.target.id === 'palette') closePalette();
  });
}

function openPalette() {
  const root = $('#palette');
  root.hidden = false;
  const input = $('#paletteInput');
  input.value = '';
  paletteQuery = '';
  paletteIndex = 0;
  $('#paletteSource').textContent = '7.5k US · 2.4k Xetra · 3.4k LSE + live search';
  paintPalette(localSearch('', 8).concat(filterCommands('')));
  setTimeout(() => input.focus(), 30);
}

function closePalette() {
  $('#palette').hidden = true;
  $('#paletteInput').blur();
}

function movePalette(delta) {
  if (!paletteItems.length) return;
  paletteIndex = (paletteIndex + delta + paletteItems.length) % paletteItems.length;
  paintPalette();
  const active = $('#paletteList .palette-item.is-active');
  active?.scrollIntoView({ block: 'nearest' });
}

function paintPalette(items = paletteItems) {
  paletteItems = items;
  const root = $('#paletteList');
  if (!paletteItems.length) {
    root.innerHTML = `<div class="palette-empty">No matches. Try a ticker like <span class="mono" style="color:var(--gold)">NVDA</span>.</div>`;
    return;
  }
  let lastGroup = '';
  root.innerHTML = paletteItems.map((item, i) => {
    const group = item.kind === 'command' ? 'Commands' : 'Symbols';
    const label = group !== lastGroup ? `<div class="palette-group-label">${group}</div>` : '';
    lastGroup = group;
    if (item.kind === 'command') {
      return `${label}<button class="palette-item ${i === paletteIndex ? 'is-active' : ''}" data-idx="${i}">
        <span class="pi-icon">${icon(item.icon || 'sparkle')}</span>
        <span class="pi-name" style="flex:1;color:var(--white)">${esc(item.label)}</span>
        ${item.hint ? `<kbd>${esc(item.hint)}</kbd>` : ''}
      </button>`;
    }
    const venue = item.market && item.market !== 'US' ? ` · ${item.market}` : '';
    return `${label}<button class="palette-item ${i === paletteIndex ? 'is-active' : ''}" data-idx="${i}">
      <span class="pi-sym">${esc(item.symbol)}</span>
      <span class="pi-name">${esc(item.name || item.symbol)}</span>
      <span class="pi-tag">${esc((item.type || 'stock') + venue)}</span>
    </button>`;
  }).join('');
  root.querySelectorAll('[data-idx]').forEach((btn) => {
    btn.addEventListener('click', () => choosePalette(paletteItems[Number(btn.dataset.idx)]));
    btn.addEventListener('mousemove', () => {
      const idx = Number(btn.dataset.idx);
      if (idx === paletteIndex) return;
      paletteIndex = idx;
      root.querySelectorAll('.palette-item').forEach((el, i) => el.classList.toggle('is-active', i === idx));
    });
  });
}

function choosePalette(item) {
  if (!item) return;
  closePalette();
  if (item.kind === 'command') runCommand(item.id);
  else openSymbol(item.symbol);
}

function filterCommands(query) {
  const q = query.trim().toLowerCase();
  const rows = COMMANDS.filter((c) => !q || c.label.toLowerCase().includes(q));
  return rows.map((c) => ({ ...c, kind: 'command' }));
}

function localSearch(query, limit = 10) {
  const q = query.trim().toUpperCase();
  if (!q) {
    return POPULAR.map((symbol) => {
      const info = universeBy.get(symbol) || {};
      return { symbol, name: info.name || symbol, type: info.type || 'stock', kind: 'symbol' };
    }).slice(0, limit);
  }
  const scored = [];
  for (const row of universeRows) {
    const symbol = row.symbol.toUpperCase();
    const name = (row.name || '').toUpperCase();
    let score = null;
    if (symbol === q) score = 0;
    else if (symbol.startsWith(q)) score = 10;
    else if (symbol.includes(q)) score = 30;
    else if (name.startsWith(q)) score = 40;
    else if (name.split(/[ .,]/).some((w) => w.startsWith(q))) score = 50;
    else if (name.includes(q)) score = 70;
    if (score != null) scored.push([score, row]);
  }
  scored.sort((a, b) => a[0] - b[0]);
  return scored.slice(0, limit).map(([, row]) => ({ ...row, kind: 'symbol' }));
}

function runCommand(id) {
  switch (id) {
    case 'go-chart': goto('chart'); break;
    case 'go-markets': goto('markets'); break;
    case 'go-screener': goto('screener'); break;
    case 'go-paper': goto('paper'); break;
    case 'go-news': goto('news'); break;
    case 'go-alerts': goto('alerts'); break;
    case 'go-settings': goto('settings'); break;
    case 'toggle-watch': toggleCurrentSymbol(); break;
    case 'toggle-adjust': toggleAdjust(); break;
    case 'toggle-log': $('#logBtn').click(); break;
    case 'snapshot': $('#snapshotBtn').click(); break;
    case 'compare': openComparePicker($('#compareBtn')); break;
    case 'shortcuts': showShortcuts(); break;
    default: break;
  }
}

/* ------------------------------------------------------------------------ pages */
function goto(view, { silent = false } = {}) {
  state.view = view;
  const wanted = view === 'chart' ? '' : `#${view}`;
  if (location.hash !== wanted) {
    history.replaceState(null, '', wanted || `${location.pathname}${location.search}`);
  }
  $$('.page').forEach((page) => page.classList.toggle('is-active', page.id === `page-${view}`));
  $$('.rail-btn').forEach((btn) => btn.classList.toggle('is-active', btn.dataset.page === view));
  $$('.mobile-nav button').forEach((btn) => btn.classList.toggle('is-active', btn.dataset.page === view));
  closePopover();
  if (isMobile()) closeMobileDrawers();
  if (silent) return;
  if (view === 'markets') renderMarkets($('#page-markets'), pageContext());
  if (view === 'screener') renderScreener($('#page-screener'), pageContext());
  if (view === 'backtest') renderBacktest($('#page-backtest'), pageContext());
  if (view === 'paper') renderPaper($('#page-paper'), pageContext());
  if (view === 'news') renderNews($('#page-news'), pageContext());
  if (view === 'alerts') renderAlerts($('#page-alerts'), pageContext());
  if (view === 'settings') renderSettings($('#page-settings'), pageContext());
  if (view === 'chart') {
    applyChartPosition();
    refreshTradePanel({ quiet: true });
  }
}

function pageContext() {
  return {
    api,
    state,
    quotes: quoteCache,
    openSymbol,
    goto,
    toast,
    addAlert: createAlert,
    removeAlert: deleteAlert,
    previewAlert: storePreviewAlert,
    refreshAlerts,
    setSetting,
    toggleAdjust,
    clearDrawings,
    countDrawings,
    clearAlerts,
    resetSettings,
    showShortcuts,
  };
}

/* ----------------------------------------------------------------------- chrome */
function bindChrome() {
  $('#brandBtn').addEventListener('click', () => { goto('chart'); chart.fit(); });
  $('#searchTrigger').addEventListener('click', openPalette);
  $('#alertsBtn').addEventListener('click', () => goto('alerts'));
  $('#helpBtn').addEventListener('click', showShortcuts);
  $('#settingsBtn').addEventListener('click', () => goto('settings'));
  $('#marketPill').addEventListener('click', (e) => showMarketDetails(e.currentTarget));

  $$('.rail-btn').forEach((btn) => btn.addEventListener('click', () => goto(btn.dataset.page)));
  $$('.mobile-nav button').forEach((btn) => btn.addEventListener('click', () => goto(btn.dataset.page)));

  $('#wlAddBtn').addEventListener('click', () => $('#wlAddInput').focus());
  $('#wlAddForm').addEventListener('submit', async (e) => {
    e.preventDefault();
    const input = $('#wlAddInput');
    const symbol = input.value.trim().toUpperCase();
    if (!symbol) return;
    const list = activeList();
    if (!list) return;
    const ok = await addToList(list, symbol);
    if (ok) input.value = '';
    input.focus();
  });
  $('#wlMenuBtn').addEventListener('click', (e) => {
    openPopover(e.currentTarget, menuHTML([
      { title: 'Watchlist' },
      { id: 'new', label: 'New list…', icon: 'plus' },
      { id: 'rename', label: 'Rename this list…', icon: 'sliders' },
      { id: 'export', label: 'Export lists (JSON)', icon: 'download' },
      { sep: true },
      { id: 'delete', label: 'Delete this list', icon: 'trash' },
    ]), {
      align: 'end',
      onMount: (el, close) => {
        el.addEventListener('click', async (ev) => {
          const btn = ev.target.closest('[data-menu]');
          if (!btn) return;
          close();
          if (btn.dataset.menu === 'new') createListFlow();
          else if (btn.dataset.menu === 'rename') renameListFlow();
          else if (btn.dataset.menu === 'delete') deleteListFlow();
          else if (btn.dataset.menu === 'export') {
            downloadBlob(new Blob([JSON.stringify(state.watchlists, null, 2)], { type: 'application/json' }), 'tradeview-watchlists.json');
            toast({ title: 'Watchlists exported', type: 'success' });
          }
        });
      },
    });
  });

  $('#mobileWlBtn')?.addEventListener('click', () => {
    const sidebar = $('#sidebar');
    const open = !sidebar.classList.contains('is-open');
    sidebar.classList.toggle('is-open', open);
    $('#backdrop').hidden = !open;
    $('#backdrop').classList.toggle('visible', open);
  });

  document.addEventListener('keydown', globalKeys);
}

function globalKeys(e) {
  const typing = /INPUT|TEXTAREA|SELECT/.test(document.activeElement?.tagName || '') || document.activeElement?.isContentEditable;
  if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === 'k') {
    e.preventDefault();
    $('#palette').hidden ? openPalette() : closePalette();
    return;
  }
  if (!typing && e.key === '/') { e.preventDefault(); openPalette(); return; }
  if (!typing && e.key === '?') { e.preventDefault(); showShortcuts(); return; }
  if (e.key === 'Escape') {
    if (!$('#palette').hidden) return;
    closePopover();
    if (isNarrowPanel()) { setRightPanel(false); closeMobileDrawers(); }
    return;
  }
  if (typing) return;
  if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === 'z') {
    e.preventDefault();
    if (e.shiftKey) redoDrawings(state.activePane);
    else undoDrawings(state.activePane);
    return;
  }
  if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === 'y') {
    e.preventDefault();
    redoDrawings(state.activePane);
    return;
  }
  const toolMap = {
    v: 'cursor', t: 'trend', h: 'hline', r: 'rect', f: 'fib', m: 'measure',
    c: 'channel', p: 'pitchfork', b: 'brush', x: 'text',
  };
  if (toolMap[e.key.toLowerCase()] && state.view === 'chart') {
    const tool = toolMap[e.key.toLowerCase()];
    chart.setTool(tool);
    $$('.draw-btn').forEach((b) => b.classList.toggle('is-active', b.dataset.tool === tool));
  }
}

function showShortcuts() {
  const rows = [
    ['Command palette', '⌘K / Ctrl K'], ['Search symbols', '/'],
    ['Cursor tool', 'V'], ['Trend line', 'T'], ['Horizontal line', 'H'],
    ['Rectangle', 'R'], ['Fibonacci', 'F'], ['Measure', 'M'],
    ['Parallel channel', 'C'], ['Pitchfork', 'P'], ['Brush', 'B'], ['Text', 'X'],
    ['Undo drawing', '⌘Z / Ctrl Z'], ['Redo drawing', '⇧⌘Z / Ctrl Y'],
    ['Zoom chart', 'Scroll'], ['Pan chart', 'Drag / Shift scroll'],
    ['Fit chart', 'Double-click / Home'], ['Close menus', 'Esc'],
    ['Shortcuts', '?'],
  ];
  openModal(`
    <div class="modal-head">
      <div><div class="modal-title">Keyboard shortcuts</div><div class="modal-sub">Works anywhere in Tradeview unless you are typing.</div></div>
      <button class="icon-btn sm" data-close aria-label="Close">${icon('x')}</button>
    </div>
    <div class="shortcut-grid">
      ${rows.map(([label, key]) => `<div class="shortcut-row"><span>${label}</span><kbd>${key}</kbd></div>`).join('')}
    </div>
    <div class="modal-foot"><button class="btn btn-gold" data-close>Got it</button></div>`);
}

/* -------------------------------------------------------------------- settings */
function setSetting(key, value) {
  const settings = { ...state.settings, [key]: value };
  set({ settings });
  if (key === 'refreshSeconds') startPolling();
}

function resetSettings() {
  set({
    settings: { defaultTf: '1d', refreshSeconds: 20, showPrePost: false, confirmWatchlistDelete: true, compactTables: false },
  });
  startPolling();
}

function clearDrawings() {
  clearAllDrawings();
  paneHistory.clear();
  chart.setDrawings([]);
  syncDrawButtons();
}

function countDrawings() {
  const all = storage('drawings.v2', {});
  return Object.values(all).reduce((sum, list) => sum + (Array.isArray(list) ? list.length : 0), 0);
}

/* --------------------------------------------------------------- drawing shell */
/* History belongs to a (pane, symbol, timeframe) view. Reusing a 1d snapshot on
   a 1h chart would treat 1h drawings as deleted, so a mismatch starts fresh. */
function historyFor(index) {
  const pane = state.panes[index];
  if (!pane) return null;
  let entry = paneHistory.get(index);
  if (!entry || entry.symbol !== pane.symbol || entry.tf !== pane.tf) {
    entry = { symbol: pane.symbol, tf: pane.tf, history: createHistory() };
    paneHistory.set(index, entry);
  }
  return entry.history;
}

function paneSnapshotHistory(index) {
  const entry = paneHistory.get(index);
  const pane = state.panes[index];
  if (!entry || !pane) return null;
  return entry.symbol === pane.symbol && entry.tf === pane.tf ? entry.history : null;
}

function syncDrawButtons() {
  const history = paneSnapshotHistory(state.activePane);
  const undoBtn = $('#drawUndo');
  const redoBtn = $('#drawRedo');
  if (undoBtn) undoBtn.disabled = !canUndo(history);
  if (redoBtn) redoBtn.disabled = !canRedo(history);
}

function syncDrawRail() {
  const magnetBtn = $('.draw-btn[data-action="magnet"]');
  if (magnetBtn) {
    magnetBtn.classList.toggle('is-active', !!chart.magnet);
    magnetBtn.setAttribute('aria-pressed', String(!!chart.magnet));
  }
  $$('.draw-btn[data-tool]').forEach((b) => b.classList.toggle('is-active', b.dataset.tool === chart.tool));
}

function undoDrawings(index) {
  const instance = paneCharts[index];
  const pane = state.panes[index];
  const history = paneSnapshotHistory(index);
  if (!instance || !pane || !history) return false;
  const snapshot = undoHistory(history, instance.drawings);
  if (!snapshot) return false;
  instance.setDrawings(snapshot);
  saveDrawings(snapshot, pane.symbol, pane.tf);
  syncDrawButtons();
  return true;
}

function redoDrawings(index) {
  const instance = paneCharts[index];
  const pane = state.panes[index];
  const history = paneSnapshotHistory(index);
  if (!instance || !pane || !history) return false;
  const snapshot = redoHistory(history, instance.drawings);
  if (!snapshot) return false;
  instance.setDrawings(snapshot);
  saveDrawings(snapshot, pane.symbol, pane.tf);
  syncDrawButtons();
  return true;
}

/** Object tree for the active pane: select, hide, share across timeframes, delete. */
function openDrawObjects(anchor) {
  const index = state.activePane;
  const instance = paneCharts[index];
  if (!instance) return;
  const history = historyFor(index) || createHistory();
  const list = instance.drawings;
  const items = list.length
    ? list.map((drawing) => {
      const selected = drawing.id === instance.selectedId;
      return `<div class="obj-row${selected ? ' is-selected' : ''}" data-id="${esc(drawing.id)}">
        <button class="obj-label" data-select title="Select on chart">${esc(drawingLabel(drawing))}</button>
        <button class="obj-icon" data-scope title="${drawing.scope === 'all' ? 'Shown on every timeframe' : 'Shown on this timeframe only'}">${drawing.scope === 'all' ? 'ALL' : 'TF'}</button>
        <button class="obj-icon" data-visible aria-label="${drawing.visible === false ? 'Show' : 'Hide'}">${icon(drawing.visible === false ? 'eye-off' : 'eye')}</button>
        <button class="obj-icon obj-del" data-del aria-label="Delete drawing">${icon('trash')}</button>
      </div>`;
    }).join('')
    : '<div class="pop-note">No drawings on this view. Pick a tool and click the chart.</div>';
  openPopover(anchor, `
    <div class="popover-title">Objects <span class="muted">${list.length}</span></div>
    <div class="obj-list">${items}</div>
    <div class="pop-sep"></div>
    <div class="obj-actions">
      <button class="pop-item" data-undo ${canUndo(history) ? '' : 'disabled'}>${icon('undo')} Undo</button>
      <button class="pop-item" data-redo ${canRedo(history) ? '' : 'disabled'}>${icon('redo')} Redo</button>
    </div>
  `, { width: 300, onMount(pop) {
    pop.addEventListener('click', (e) => {
      if (e.target.closest('[data-undo]')) { undoDrawings(index); openDrawObjects(anchor); return; }
      if (e.target.closest('[data-redo]')) { redoDrawings(index); openDrawObjects(anchor); return; }
      const row = e.target.closest('[data-id]');
      if (!row) return;
      const drawing = instance.drawings.find((d) => d.id === row.dataset.id);
      if (!drawing) return;
      if (e.target.closest('[data-select]')) {
        instance.selectDrawing(drawing.id);
        openDrawObjects(anchor);
        return;
      }
      if (e.target.closest('[data-visible]')) {
        instance.updateDrawing(drawing.id, { visible: drawing.visible === false });
      } else if (e.target.closest('[data-scope]')) {
        const shared = drawing.scope !== 'all';
        instance.updateDrawing(drawing.id, {
          scope: shared ? 'all' : 'tf',
          tf: shared ? drawing.tf : (instance.meta.tf || drawing.tf),
        });
      } else if (e.target.closest('[data-del]')) {
        instance.removeDrawing(drawing.id);
      }
      openDrawObjects(anchor);
    });
  }});
}

/* ----------------------------------------------------------------------- misc */
async function loadUniverse() {
  try {
    const res = await api.symbols();
    universeRows = res.symbols || [];
    for (const row of universeRows) universeBy.set(row.symbol, row);
    renderWatchlist();
    updateChartHeadQuote();
    if (!state.name || state.name === state.symbol) {
      const info = universeBy.get(state.symbol);
      if (info) { set({ name: info.name }); updateTopQuoteName(); renderChartHead(); }
    }
  } catch { /* search still works remotely */ }
}

window.addEventListener('resize', debounce(() => {
  if (!isNarrowPanel()) setRightPanel(state.rightOpen);
  if (!isMobile()) closeMobileDrawers();
}, 180));
