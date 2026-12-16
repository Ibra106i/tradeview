/* Typed-ish client for the Tradeview API. */

const TIMEOUT = 20000;

async function request(path, { params, method = 'GET', body, signal, timeout = TIMEOUT } = {}) {
  const url = new URL(path, window.location.origin);
  if (params) {
    for (const [key, value] of Object.entries(params)) {
      if (value === undefined || value === null || value === '') continue;
      if (Array.isArray(value)) url.searchParams.set(key, value.join(','));
      else url.searchParams.set(key, String(value));
    }
  }
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), timeout);
  const abort = () => controller.abort();
  if (signal) signal.addEventListener('abort', abort, { once: true });
  let res;
  try {
    res = await fetch(url, {
      method,
      signal: controller.signal,
      headers: body ? { 'Content-Type': 'application/json' } : undefined,
      body: body ? JSON.stringify(body) : undefined,
    });
  } finally {
    clearTimeout(timer);
    signal?.removeEventListener('abort', abort);
  }
  if (!res.ok) {
    let detail = `${res.status} ${res.statusText}`;
    try {
      const payload = await res.json();
      const d = payload.detail ?? payload.error;
      if (typeof d === 'string') detail = d;
      else if (d && typeof d === 'object') detail = d.message || detail;
    } catch { /* ignore */ }
    const error = new Error(detail);
    error.status = res.status;
    throw error;
  }
  if (res.status === 204) return null;
  return res.json();
}

export const api = {
  history(symbol, tf, { start, end, adjusted = true, signal } = {}) {
    return request('/history', {
      params: { symbol, tf, start, end, adjusted: adjusted ? 'true' : 'false' },
      signal,
    });
  },
  quotes(symbols) {
    return request('/quotes', { params: { symbols: symbols.join(',') } });
  },
  quote(symbol) {
    return request('/quote', { params: { symbol } });
  },
  status(market) {
    return request('/market/status', { params: market ? { market } : {} });
  },
  movers() {
    return request('/market/movers');
  },
  sectors() {
    return request('/market/sectors');
  },
  symbols(type) {
    return request('/symbols', { params: { type } });
  },
  markets() {
    return request('/symbols/markets');
  },
  directory(market, { type, q, limit = 10000, offset } = {}) {
    return request('/symbols', { params: { market, type, q, limit, offset } });
  },
  search(q, limit = 12) {
    return request('/symbols/search', { params: { q, limit } });
  },
  info(symbol) {
    return request(`/symbols/${encodeURIComponent(symbol)}`);
  },
  profile(symbol) {
    return request(`/profile/${encodeURIComponent(symbol)}`);
  },
  news(symbol) {
    return request('/news', { params: symbol ? { symbol } : undefined });
  },
  watchlists() {
    return request('/watchlists');
  },
  createWatchlist(name) {
    return request('/watchlists', { method: 'POST', body: { name } });
  },
  renameWatchlist(id, name) {
    return request(`/watchlists/${id}`, { method: 'PATCH', body: { name } });
  },
  deleteWatchlist(id) {
    return request(`/watchlists/${id}`, { method: 'DELETE' });
  },
  addItem(id, symbol) {
    return request(`/watchlists/${id}/items`, { method: 'POST', body: { symbol } });
  },
  removeItem(id, symbol) {
    return request(`/watchlists/${id}/items/${encodeURIComponent(symbol)}`, { method: 'DELETE' });
  },

  // server-side price alerts (evaluated by the FastAPI process, in-app delivery)
  alerts({ symbol, active } = {}) {
    return request('/alerts', { params: { symbol, active } });
  },
  createAlert(body) {
    return request('/alerts', { method: 'POST', body });
  },
  deleteAlerts(alertIds) {
    return request('/alerts', { method: 'DELETE', body: { alert_ids: alertIds } });
  },
  stopAlerts(alertIds) {
    return request('/alerts/stop', { method: 'POST', body: { alert_ids: alertIds } });
  },
  restartAlerts(alertIds) {
    return request('/alerts/restart', { method: 'POST', body: { alert_ids: alertIds } });
  },
  alertsLog(days = 7) {
    return request('/alerts/log', { params: { days } });
  },
  previewAlert(body) {
    return request('/alerts/preview', { method: 'POST', body });
  },
  alertChannels() {
    return request('/alerts/channels');
  },
  alertDeliveries(days = 7) {
    return request('/alerts/deliveries', { params: { days } });
  },
  retryAlertDeliveries(eventIds) {
    return request('/alerts/deliveries/retry', {
      method: 'POST',
      body: eventIds ? { event_ids: eventIds } : {},
    });
  },
  testAlertDelivery(alertId) {
    return request(`/alerts/${encodeURIComponent(alertId)}/test`, { method: 'POST' });
  },

  // per-profile chart drawings (localStorage stays the offline cache)
  drawings(symbol, adjust = 'adj') {
    return request(`/drawings/${encodeURIComponent(symbol)}`, { params: { adjust } });
  },
  putDrawings(symbol, adjust, drawings) {
    return request(`/drawings/${encodeURIComponent(symbol)}`, {
      method: 'PUT', params: { adjust }, body: { drawings },
    });
  },

  // strategy tester (research over cached, delayed history; nothing executes)
  backtest(body) {
    // A cold 730-day fetch is slower than a quote; research calls get 60s.
    return request('/backtest', { method: 'POST', body, timeout: 60000 });
  },

  // expression screener (bounded live list, or a cached-only bulk scan)
  screen(body) {
    // Bulk cached scans and cold live lists can exceed the 20s default.
    return request('/screen', { method: 'POST', body, timeout: 120000 });
  },

  // paper trading (simulation over delayed quotes; no real orders)
  paperAccount() {
    return request('/paper/account');
  },
  createPaperAccount(startingCash) {
    return request('/paper/account', { method: 'POST', body: { starting_cash: startingCash } });
  },
  resetPaperAccount(startingCash) {
    return request('/paper/account/reset', {
      method: 'POST',
      body: { confirm: true, starting_cash: startingCash },
    });
  },
  paperOrders(status) {
    return request('/paper/orders', { params: status ? { status } : undefined });
  },
  paperOrder(id) {
    return request(`/paper/orders/${id}`);
  },
  submitPaperOrder(order) {
    return request('/paper/orders', { method: 'POST', body: order });
  },
  cancelPaperOrder(id) {
    return request(`/paper/orders/${id}`, { method: 'DELETE' });
  },
  paperPerformance(window = 'all') {
    return request('/paper/performance', { params: { window } });
  },
  paperFills(symbol) {
    return request('/paper/fills', { params: symbol ? { symbol } : undefined });
  },
  paperFunds(amount, note) {
    return request('/paper/account/funds', { method: 'POST', body: { amount, note } });
  },
  paperCashFlows() {
    return request('/paper/account/funds');
  },
  closePaperPosition(symbol) {
    return request(`/paper/positions/${encodeURIComponent(symbol)}/close`, { method: 'POST' });
  },
};

export default api;
