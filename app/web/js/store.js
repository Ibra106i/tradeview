/* App state: a tiny observable store persisted to localStorage. */

import { storage, saveStorage } from './util.js';
import { api } from './api.js';

const PERSIST_KEYS = ['symbol', 'tf', 'chartType', 'indicators', 'adjust', 'log', 'settings', 'compare'];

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
function drawingKey(symbol = state.symbol, tf = state.tf) {
  return `${symbol}|${tf}|${state.adjust ? 'adj' : 'raw'}`;
}

export function getDrawings(symbol = state.symbol, tf = state.tf) {
  const all = storage('drawings', {});
  return all[drawingKey(symbol, tf)] || [];
}

export function saveDrawings(list, symbol = state.symbol, tf = state.tf) {
  const all = storage('drawings', {});
  if (!list || list.length === 0) delete all[drawingKey(symbol, tf)];
  else all[drawingKey(symbol, tf)] = list;
  saveStorage('drawings', all);
}

export function clearAllDrawings() {
  saveStorage('drawings', {});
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
    note: row.name || row.message || '',
    triggeredAt: row.fired_at,
    triggerPrice: row.last_price,
    active: !!row.active,
    autoDeactivate: !!row.auto_deactivate,
    expiresAt: row.expires_at,
  };
}

export async function loadAlerts(params = {}) {
  const res = await api.alerts(params);
  state.alerts = (res.alerts || []).map(mapAlert);
  return state.alerts;
}

export async function addAlert(alert) {
  const condition = alert.condition === 'below' ? 'less' : 'greater';
  const body = {
    symbol: alert.symbol,
    price: Number(alert.target),
    condition,
    name: alert.note || undefined,
    expiration: alert.expiration || undefined,
  };
  const created = await api.createAlert(body);
  await loadAlerts();
  return mapAlert(created);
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
