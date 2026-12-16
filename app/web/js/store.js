/* App state: a tiny observable store persisted to localStorage. */

import { storage, saveStorage } from './util.js';
import { api } from './api.js';
import {
  mergeDrawingView, migrateLegacyDrawings, normalizeDrawingList, scopedDrawings,
} from './drawing-model.js';

const PERSIST_KEYS = ['symbol', 'tf', 'chartType', 'indicators', 'adjust', 'log', 'settings', 'compare', 'layout', 'panes', 'activePane'];

const DEFAULT_INDICATORS = {
  sma20: true,
  sma50: false,
  ema21: false,
  bb: false,
  vwap: false,
  rsi: false,
  macd: false,
};

const DEFAULT_SETTINGS = {
  defaultTf: '1d',
  refreshSeconds: 20,
  showPrePost: false,
  confirmWatchlistDelete: true,
  compactTables: false,
};

const saved = storage('state', {});

export const state = {
  symbol: saved.symbol || 'AAPL',
  name: saved.name || 'Apple Inc.',
  tf: saved.tf || saved.settings?.defaultTf || '1d',
  chartType: saved.chartType || 'candles',
  layout: saved.layout || '1',
  panes: Array.isArray(saved.panes) ? saved.panes : [],
  activePane: Number.isInteger(saved.activePane) ? saved.activePane : 0,
  indicators: { ...DEFAULT_INDICATORS, ...(saved.indicators || {}) },
  adjust: saved.adjust !== false,
  log: !!saved.log,
  compare: saved.compare || null,
  settings: { ...DEFAULT_SETTINGS, ...(saved.settings || {}) },
  view: 'chart',
  watchlists: [],
  activeListId: null,
  alerts: [],
  quote: null,
  profile: null,
  status: null,
  rightTab: 'overview',
  rightOpen: true,
};

const listeners = new Set();

export function subscribe(fn) {
  listeners.add(fn);
  return () => listeners.delete(fn);
}

export function set(patch, { silent = false } = {}) {
  Object.assign(state, patch);
  persist();
  if (!silent) for (const fn of listeners) fn(state, patch);
}

export function persist() {
  const snapshot = {};
  for (const key of PERSIST_KEYS) snapshot[key] = state[key];
  snapshot.name = state.name;
  saveStorage('state', snapshot);
}

/* ---------------------------------------------------------------- drawings */
/* One list per symbol and adjustment mode. Each drawing carries its home
   timeframe and a scope: `tf` (default) or `all`. The chart sees a filtered
   view, so a shared drawing appears on every timeframe while still being stored
   once. The first read migrates the old `symbol|tf|adj` keys in place. */
const DRAWINGS_STORE = 'drawings.v2';
const LEGACY_DRAWINGS_STORE = 'drawings';
const hydratedSeries = new Set();
const drawingsTimers = new Map();

function seriesKey(symbol = state.symbol) {
  return `${symbol}|${state.adjust ? 'adj' : 'raw'}`;
}

function adjustKey() {
  return state.adjust ? 'adj' : 'raw';
}

function readStore() {
  const current = storage(DRAWINGS_STORE, null);
  if (current && typeof current === 'object') return current;
  const migrated = migrateLegacyDrawings(storage(LEGACY_DRAWINGS_STORE, {}));
  saveStorage(DRAWINGS_STORE, migrated);
  return migrated;
}

/** The list the chart for `tf` may draw: its own timeframe plus shared ones. */
export function getDrawings(symbol = state.symbol, tf = state.tf) {
  const all = readStore();
  // Normalize on read as well as write: a hand-edited or half-written store
  // must not reach the renderer.
  return scopedDrawings(normalizeDrawingList(all[seriesKey(symbol)] || []), tf);
}

/** Fold this timeframe's edited view back into the per-symbol list. */
export function saveDrawings(list, symbol = state.symbol, tf = state.tf) {
  const all = readStore();
  const key = seriesKey(symbol);
  const next = mergeDrawingView(all[key] || [], list || [], tf);
  if (next.length === 0) delete all[key];
  else all[key] = next;
  saveStorage(DRAWINGS_STORE, all);
  scheduleDrawingsSync(symbol, adjustKey());
}

function pushSeries(symbol, adjust) {
  const key = `${symbol}|${adjust}`;
  const all = readStore();
  return api.putDrawings(symbol, adjust, normalizeDrawingList(all[key] || []));
}

/** Coalesce a burst of edits into one PUT per symbol. */
function scheduleDrawingsSync(symbol, adjust) {
  const key = `${symbol}|${adjust}`;
  clearTimeout(drawingsTimers.get(key));
  drawingsTimers.set(key, setTimeout(() => {
    drawingsTimers.delete(key);
    pushSeries(symbol, adjust).catch(() => { /* localStorage stays the fallback */ });
  }, 600));
}

/** Push the local list for one symbol now (used after Clear all). */
export function pushDrawings(symbol = state.symbol) {
  const adjust = adjustKey();
  clearTimeout(drawingsTimers.get(`${symbol}|${adjust}`));
  drawingsTimers.delete(`${symbol}|${adjust}`);
  return pushSeries(symbol, adjust);
}

/** Load the profile copy once per symbol and adjust mode.
 *
 * First contact: the server has no set yet, so the local list is uploaded.
 * Later contacts: the server list replaces the local one and the chart view
 * for `tf` is returned so the caller can repaint. Errors leave the local copy
 * in place and allow a retry on the next chart load. */
export async function hydrateDrawings(symbol = state.symbol, tf = state.tf) {
  const key = seriesKey(symbol);
  if (hydratedSeries.has(key)) return null;
  hydratedSeries.add(key);
  const adjust = adjustKey();
  try {
    const res = await api.drawings(symbol, adjust);
    const all = readStore();
    if (res.initialized) {
      const list = normalizeDrawingList(res.drawings || []);
      if (list.length) all[key] = list;
      else delete all[key];
      saveStorage(DRAWINGS_STORE, all);
      return scopedDrawings(list, tf);
    }
    await pushSeries(symbol, adjust);
    return null;
  } catch {
    hydratedSeries.delete(key);
    return null;
  }
}

function flushPendingDrawings() {
  for (const [key, timer] of drawingsTimers) {
    clearTimeout(timer);
    const [symbol, adjust] = key.split('|');
    pushSeries(symbol, adjust).catch(() => {});
  }
  drawingsTimers.clear();
}

if (typeof window !== 'undefined') {
  window.addEventListener('pagehide', flushPendingDrawings);
}

/** Every drawing for a symbol, across timeframes. */
export function allDrawings(symbol = state.symbol) {
  return normalizeDrawingList(readStore()[seriesKey(symbol)] || []);
}

export function clearAllDrawings() {
  saveStorage(DRAWINGS_STORE, {});
  saveStorage(LEGACY_DRAWINGS_STORE, {});
}

/* ------------------------------------------------------------------ alerts */
/* Server-side alerts. The browser only renders them; evaluation and delivery
   happen in the FastAPI process, so alerts survive a closed tab. */

export function mapAlert(row) {
  const below = row.condition === 'less' || row.condition === 'cross_down';
  return {
    id: row.id,
    symbol: row.symbol,
    target: row.price,
    condition: below ? 'below' : 'above',
    serverCondition: row.condition,
    kind: row.kind || 'price',
    expression: row.expression || '',
    resolution: row.resolution || '1m',
    cooldownSeconds: Number(row.cooldown_seconds || 0),
    note: row.name || row.message || '',
    triggeredAt: row.fired_at,
    lastFiredAt: row.last_fired_at || null,
    triggerPrice: row.last_price,
    active: !!row.active,
    autoDeactivate: !!row.auto_deactivate,
    expiresAt: row.expires_at,
    channels: Array.isArray(row.channels) && row.channels.length ? row.channels : ['in_app'],
    webhookUrl: row.webhook_url || '',
  };
}

export async function loadAlerts(params = {}) {
  const res = await api.alerts(params);
  state.alerts = (res.alerts || []).map(mapAlert);
  return state.alerts;
}

export async function addAlert(alert) {
  const kind = alert.kind || 'price';
  const expressionKind = kind === 'indicator' || kind === 'expression';
  const body = {
    symbol: alert.symbol,
    kind,
    condition: expressionKind ? 'cross' : (alert.condition === 'below' ? 'less' : 'greater'),
    resolution: alert.resolution || '1m',
    cooldown_seconds: Number(alert.cooldownSeconds || 0),
    name: alert.note || undefined,
    expiration: alert.expiration || undefined,
  };
  if (Array.isArray(alert.channels) && alert.channels.length) body.channels = alert.channels;
  if (alert.webhookUrl) body.webhook_url = alert.webhookUrl;
  if (expressionKind) body.expression = String(alert.expression || '').trim();
  else body.price = Number(alert.target);
  if (alert.autoDeactivate !== undefined) body.auto_deactivate = alert.autoDeactivate;
  const created = await api.createAlert(body);
  await loadAlerts();
  return mapAlert(created);
}

export async function previewAlert(alert) {
  return api.previewAlert({
    symbol: alert.symbol,
    expression: alert.expression,
    resolution: alert.resolution || '1m',
  });
}

export async function removeAlert(id) {
  await api.deleteAlerts([Number(id)]);
  await loadAlerts();
}

export async function clearAlerts() {
  const ids = state.alerts.map((a) => Number(a.id)).filter((id) => Number.isFinite(id));
  if (ids.length) await api.deleteAlerts(ids);
  await loadAlerts();
}

export async function migrateLocalAlerts() {
  if (storage('alertsMigrated', false)) return 0;
  const legacy = storage('alerts', []);
  let moved = 0;
  if (Array.isArray(legacy)) {
    for (const alert of legacy) {
      if (!alert || alert.triggeredAt || !alert.symbol || !alert.target) continue;
      try {
        await api.createAlert({
          symbol: alert.symbol,
          price: Number(alert.target),
          condition: alert.condition === 'below' ? 'less' : 'greater',
          name: alert.note || undefined,
        });
        moved += 1;
      } catch { /* keep migrating the rest */ }
    }
  }
  saveStorage('alerts', []);
  saveStorage('alertsMigrated', true);
  return moved;
}

export function alertsFor(symbol) {
  return state.alerts.filter((a) => a.symbol === symbol);
}

/* --------------------------------------------------------------- watchlists */
export function cacheWatchlists(lists) {
  saveStorage('watchlists', lists);
}

export function cachedWatchlists() {
  return storage('watchlists', null);
}

export function allSymbols() {
  const seen = new Set();
  const out = [];
  for (const list of state.watchlists) {
    for (const symbol of list.items) {
      if (!seen.has(symbol)) { seen.add(symbol); out.push(symbol); }
    }
  }
  return out;
}
