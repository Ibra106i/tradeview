/* App state: a tiny observable store persisted to localStorage. */

import { storage, saveStorage } from './util.js';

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
  alerts: storage('alerts', []),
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
  saveStorage('alerts', state.alerts);
}

export function persistAlerts() {
  saveStorage('alerts', state.alerts);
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
export function addAlert(alert) {
  const row = {
    id: `al_${Date.now()}_${Math.random().toString(36).slice(2, 7)}`,
    createdAt: new Date().toISOString(),
    triggeredAt: null,
    active: true,
    ...alert,
  };
  state.alerts = [row, ...state.alerts];
  persistAlerts();
  return row;
}

export function removeAlert(id) {
  state.alerts = state.alerts.filter((a) => a.id !== id);
  persistAlerts();
}

export function markAlert(id, patch) {
  state.alerts = state.alerts.map((a) => (a.id === id ? { ...a, ...patch } : a));
  persistAlerts();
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
