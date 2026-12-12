/* Secondary pages: Markets, Screener, News, Alerts, Settings. */

import {
  $, $$, esc, icon, fmtQuote, fmtPct, fmtCompact, fmtVolume, fmtDateTime, timeAgo,
  signedClass, downloadBlob, storage, saveStorage,
} from './util.js';
import { toast, confirmDialog, promptDialog } from './ui.js';

const state = {};

/* ------------------------------------------------------------------ markets */
// Cached so a first visit paints instantly and only refreshes in the background.
const marketCache = { at: 0, sectors: null, movers: null };
const MARKET_TTL = 90_000;

export async function prefetchMarkets(ctx) {
  if (Date.now() - marketCache.at < MARKET_TTL) return;
  try {
    const [sectors, movers] = await Promise.all([ctx.api.sectors(), ctx.api.movers()]);
    marketCache.sectors = sectors;
    marketCache.movers = movers;
    marketCache.at = Date.now();
  } catch { /* page will retry on open */ }
}

export async function renderMarkets(el, ctx) {
  el.innerHTML = `
    <div class="page-head">
      <div>
        <div class="page-title">Market <span>overview</span></div>
        <div class="page-sub" id="mkSub">US equities and ETFs · free delayed data</div>
      </div>
      <div class="page-actions">
        <button class="btn btn-sm" id="mkRefresh">${icon('refresh')} Refresh</button>
      </div>
    </div>
    <div class="idx-grid" id="mkIndexes">${Array.from({ length: 6 }, () => '<div class="skeleton" style="height:84px;border-radius:11px"></div>').join('')}</div>
    <div class="card">
      <div class="card-head"><div class="card-title">Sector performance</div><span class="muted" style="font-size:10px">Tradable ETF proxies</span></div>
      <div class="card-body"><div class="heat-grid" id="mkHeat"></div></div>
    </div>
    <div class="movers-grid">
      <div class="card">
        <div class="card-head"><div class="card-title">Top gainers</div><span class="muted" style="font-size:10px">Yahoo screen</span></div>
        <div class="card-body" id="mkGainers"><div class="skeleton" style="height:160px"></div></div>
      </div>
      <div class="card">
        <div class="card-head"><div class="card-title">Top losers</div><span class="muted" style="font-size:10px">Yahoo screen</span></div>
        <div class="card-body" id="mkLosers"><div class="skeleton" style="height:160px"></div></div>
      </div>
    </div>
    <div class="card">
      <div class="card-head"><div class="card-title">Most active</div></div>
      <div class="card-body" id="mkActive"><div class="skeleton" style="height:140px"></div></div>
    </div>`;

  const load = async () => {
    $('#mkRefresh')?.classList.add('is-loading');
    try {
      const [sectors, movers] = await Promise.all([ctx.api.sectors(), ctx.api.movers()]);
      marketCache.sectors = sectors;
      marketCache.movers = movers;
      marketCache.at = Date.now();
      paint(sectors, movers);
    } catch (err) {
      toast({ title: 'Markets unavailable', message: err.message, type: 'error' });
    }
  };
  const paint = (sectors, movers) => {
    renderIndexes(sectors.indexes || [], ctx);
    renderHeat(sectors.sectors || [], ctx);
    renderMoverTable($('#mkGainers'), movers.gainers, ctx);
    renderMoverTable($('#mkLosers'), movers.losers, ctx);
    renderMoverTable($('#mkActive'), movers.active, ctx);
    const sub = $('#mkSub');
    if (sub) sub.textContent = `US equities and ETFs · updated ${new Date().toLocaleTimeString('en-US', { hour: '2-digit', minute: '2-digit' })}`;
  };
  if (marketCache.sectors && marketCache.movers) {
    paint(marketCache.sectors, marketCache.movers);
    if (Date.now() - marketCache.at > MARKET_TTL) load();
  } else {
    load();
  }
  $('#mkRefresh')?.addEventListener('click', load);
}

function renderIndexes(rows, ctx) {
  const box = $('#mkIndexes');
  if (!box) return;
  box.innerHTML = rows.map((row) => {
    const cls = signedClass(row.change_percent);
    const tint = row.change_percent == null ? 'rgba(216,178,90,.06)'
      : row.change_percent >= 0 ? 'rgba(78,195,138,.11)' : 'rgba(226,105,95,.1)';
    return `<button class="idx-card" data-symbol="${esc(row.symbol)}" style="--tint:${tint}">
      <div class="idx-top"><div><div class="idx-sym">${esc(row.symbol)}</div><div class="idx-name">${esc(row.name)}</div></div>
      ${row.stale ? '<span class="tag">stale</span>' : ''}</div>
      <div class="idx-price">${fmtQuote(row.price, row.currency)}</div>
      <div class="idx-chg ${cls}">${fmtPct(row.change_percent)}</div>
    </button>`;
  }).join('');
  box.querySelectorAll('[data-symbol]').forEach((b) => b.addEventListener('click', () => ctx.openSymbol(b.dataset.symbol)));
}

function renderHeat(rows, ctx) {
  const box = $('#mkHeat');
  if (!box) return;
  const max = Math.max(1, ...rows.map((r) => Math.abs(r.change_percent || 0)));
  box.innerHTML = rows.map((row) => {
    const pct = row.change_percent ?? 0;
    const intensity = 0.12 + Math.min(0.42, (Math.abs(pct) / max) * 0.42);
    const color = pct >= 0 ? `rgba(78,195,138,${intensity})` : `rgba(226,105,95,${intensity})`;
    const cls = signedClass(pct);
    return `<button class="heat-tile" data-symbol="${esc(row.symbol)}" style="--heat:${color}">
      <div><div class="heat-sym">${esc(row.symbol)}</div><div class="heat-name">${esc(row.name)}</div></div>
      <div class="heat-chg ${cls}" style="color:${pct >= 0 ? '#c8f5dd' : '#ffd0cb'}">${fmtPct(pct)}</div>
    </button>`;
  }).join('');
  box.querySelectorAll('[data-symbol]').forEach((b) => b.addEventListener('click', () => ctx.openSymbol(b.dataset.symbol)));
}

function moverTable(rows, ctx) {
  if (!rows?.length) return '<div class="empty">No data right now.</div>';
  return `<table class="tbl"><thead><tr><th>Symbol</th><th>Name</th><th class="num">Last</th><th class="num">Change</th></tr></thead><tbody>
    ${rows.map((row) => `<tr data-symbol="${esc(row.symbol)}">
      <td class="sym">${esc(row.symbol)}</td>
      <td><span class="nm">${esc(row.name)}</span></td>
      <td class="num mono">${fmtQuote(row.price, row.currency)}</td>
      <td class="num mono ${signedClass(row.change_percent)}">${fmtPct(row.change_percent)}</td>
    </tr>`).join('')}
  </tbody></table>`;
}

function renderMoverTable(box, rows, ctx) {
  if (!box) return;
  box.innerHTML = moverTable(rows, ctx);
  box.querySelectorAll('tr[data-symbol]').forEach((tr) => tr.addEventListener('click', () => ctx.openSymbol(tr.dataset.symbol)));
}

/* ----------------------------------------------------------------- screener */
// Directory listings are big (7.4k US, 2.4k Xetra, 3.4k LSE), so each market is
// fetched once and filtered offline afterwards. Quotes still load on demand.
const screenerCache = { markets: null, rows: new Map() };
const SCREENER_STORE = 'tv.screener.market';

async function screenerMarkets(ctx) {
  if (screenerCache.markets) return screenerCache.markets;
  try {
    const res = await ctx.api.markets();
    screenerCache.markets = res.markets || [];
  } catch {
    screenerCache.markets = [];
  }
  return screenerCache.markets;
}

async function screenerRows(ctx, market) {
  if (screenerCache.rows.has(market)) return screenerCache.rows.get(market);
  const res = await ctx.api.directory(market, { limit: 10000 });
  const rows = res.symbols || [];
  screenerCache.rows.set(market, rows);
  return rows;
}

export async function renderScreener(el, ctx) {
  el.innerHTML = `<div class="empty"><span class="spinner"></span><span>Loading exchange listings…</span></div>`;

  const markets = await screenerMarkets(ctx);
  // The fetch can outlive the page if the user navigates away mid-load.
  if (!el.isConnected) return;
  // The curated list is the fallback when the directory files were not built.
  if (!markets.length) {
    try {
      const payload = await ctx.api.symbols();
      state.universe = payload.symbols;
    } catch (err) {
      el.innerHTML = `<div class="empty">${icon('info')}<span>Could not load symbols: ${esc(err.message)}</span><button class="btn btn-sm" id="scRetry">Retry</button></div>`;
      $('#scRetry')?.addEventListener('click', () => renderScreener(el, ctx));
      return;
    }
  }

  const tabs = markets.length
    ? markets
    : [{ market: 'US', label: 'United States', count: state.universe.length }];
  const saved = storage(SCREENER_STORE);
  const active = tabs.some((m) => m.market === state.screenerMarket)
    ? state.screenerMarket
    : (tabs.some((m) => m.market === saved) ? saved : tabs[0].market);
  state.screenerMarket = active;
  saveStorage(SCREENER_STORE, active);
  const activeTab = tabs.find((m) => m.market === active) || tabs[0];

  let rows;
  try {
    rows = markets.length ? await screenerRows(ctx, active) : state.universe;
    if (!el.isConnected) return;
  } catch (err) {
    el.innerHTML = `<div class="empty">${icon('info')}<span>Could not load ${esc(activeTab.label)}: ${esc(err.message)}</span><button class="btn btn-sm" id="scRetry">Retry</button></div>`;
    $('#scRetry')?.addEventListener('click', () => renderScreener(el, ctx));
    return;
  }

  const sectors = [...new Set(rows.map((s) => s.sector).filter(Boolean))].sort();
  const currencies = [...new Set(rows.map((s) => s.currency).filter(Boolean))].sort();
  el.innerHTML = `
    <div class="page-head">
      <div>
        <div class="page-title">Stock &amp; ETF <span>screener</span></div>
        <div class="page-sub">${tabSummary(activeTab, rows)} · filter offline, quotes load on demand</div>
      </div>
      <div class="page-actions">
        <button class="btn btn-sm" id="scExport">${icon('download')} CSV</button>
        <button class="btn btn-sm btn-gold" id="scQuotes">${icon('refresh')} Load quotes</button>
      </div>
    </div>
    <div class="seg" id="scMarkets" role="tablist" style="margin-bottom:10px;flex-wrap:wrap;max-width:100%">
      ${tabs.map((m) => `<button role="tab" data-market="${esc(m.market)}" class="${m.market === active ? 'is-active' : ''}" aria-selected="${m.market === active}">${esc(m.label)} <span class="muted">${m.count ?? ''}</span></button>`).join('')}
    </div>
    <div class="card">
      <div class="card-body" style="padding-top:14px">
        <div class="screener-controls">
          <input class="field" id="scQuery" placeholder="Filter symbol or name…" style="max-width:220px" aria-label="Filter symbols">
          <select class="field" id="scType" style="max-width:120px" aria-label="Security type">
            <option value="">All types</option><option value="stock">Stocks</option><option value="etf">ETFs</option>
          </select>
          <select class="field" id="scSector" style="max-width:180px" aria-label="Sector" ${sectors.length ? '' : 'disabled'}>
            <option value="">${sectors.length ? 'All sectors' : 'No sector data'}</option>
            ${sectors.map((s) => `<option>${esc(s)}</option>`).join('')}
          </select>
          <select class="field" id="scCurrency" style="max-width:120px" aria-label="Currency" ${currencies.length > 1 ? '' : 'disabled'}>
            <option value="">${currencies.length > 1 ? 'All currencies' : (currencies[0] || 'Currency')}</option>
            ${currencies.length > 1 ? currencies.map((c) => `<option>${esc(c)}</option>`).join('') : ''}
          </select>
          <select class="field" id="scSort" style="max-width:170px" aria-label="Sort">
            <option value="market_cap">Market cap</option>
            <option value="symbol">Symbol</option>
            <option value="name">Name</option>
            <option value="change_percent">Change %</option>
          </select>
          <span class="muted" style="font-size:10px" id="scMeta"></span>
        </div>
      </div>
    </div>
    <div class="tbl-wrap">
      <table class="tbl" id="scTable">
        <thead><tr><th>Symbol</th><th>Name</th><th>Sector</th><th>Ccy</th><th class="num">Mkt cap</th><th class="num">Last</th><th class="num">Change</th><th class="num">Volume</th></tr></thead>
        <tbody></tbody>
      </table>
    </div>`;

  const quotes = new Map();
  const controls = { query: '', type: '', sector: '', currency: '', sort: 'market_cap' };

  const filtered = () => {
    const q = controls.query.trim().toUpperCase();
    let list = rows.filter((row) => {
      if (controls.type && row.type !== controls.type) return false;
      if (controls.sector && row.sector !== controls.sector) return false;
      if (controls.currency && row.currency !== controls.currency) return false;
      if (q && !row.symbol.includes(q) && !(row.name || '').toUpperCase().includes(q)) return false;
      return true;
    });
    list.sort((a, b) => {
      if (controls.sort === 'change_percent') {
        const av = quotes.get(a.symbol)?.change_percent;
        const bv = quotes.get(b.symbol)?.change_percent;
        return (bv ?? -Infinity) - (av ?? -Infinity);
      }
      if (controls.sort === 'symbol') return a.symbol.localeCompare(b.symbol);
      if (controls.sort === 'name') return (a.name || '').localeCompare(b.name || '');
      return (b.market_cap || 0) - (a.market_cap || 0);
    });
    return list;
  };

  const paint = () => {
    const list = filtered();
    const tbody = $('#scTable tbody');
    $('#scMeta').textContent = `${list.length} match${list.length === 1 ? '' : 'es'}`
      + (list.length > 400 ? ' · showing first 400' : '')
      + (quotes.size ? ` · quotes: ${quotes.size}` : '');
    tbody.innerHTML = list.slice(0, 400).map((row) => {
      const q = quotes.get(row.symbol);
      const label = row.sector || (row.type === 'etf' ? row.category || 'ETF' : '—');
      return `<tr data-symbol="${esc(row.symbol)}">
        <td class="sym">${esc(row.symbol)} ${row.type === 'etf' ? '<span class="tag">ETF</span>' : ''}</td>
        <td><span class="nm">${esc(row.name)}</span></td>
        <td><span class="nm">${esc(label)}</span></td>
        <td class="mono" style="font-size:11px;color:var(--dim)">${esc(row.currency || '—')}</td>
        <td class="num mono">${fmtCompact(row.market_cap)}</td>
        <td class="num mono">${q ? fmtQuote(q.price, q.currency) : '—'}</td>
        <td class="num mono ${q ? signedClass(q.change_percent) : 'flat'}">${q ? fmtPct(q.change_percent) : '—'}</td>
        <td class="num mono">${q ? fmtVolume(q.volume) : '—'}</td>
      </tr>`;
    }).join('') || '<tr><td colspan="8"><div class="empty">No symbols match those filters.</div></td></tr>';
    tbody.querySelectorAll('tr[data-symbol]').forEach((tr) => {
      tr.addEventListener('click', () => ctx.openSymbol(tr.dataset.symbol));
    });
  };

  const loadQuotes = async () => {
    const list = filtered();
    const symbols = list.slice(0, 98).map((r) => r.symbol);
    if (!symbols.length) return;
    const btn = $('#scQuotes');
    btn.disabled = true;
    btn.innerHTML = '<span class="spinner" style="width:13px;height:13px"></span> Loading';
    try {
      const res = await ctx.api.quotes(symbols);
      for (const [sym, q] of Object.entries(res.quotes || {})) quotes.set(sym, q);
      paint();
      toast({ title: 'Quotes loaded', message: `${Object.keys(res.quotes || {}).length} symbols · delayed`, type: 'success', timeout: 2600 });
    } catch (err) {
      toast({ title: 'Quote batch failed', message: err.message, type: 'error' });
    } finally {
      btn.disabled = false;
      btn.innerHTML = `${icon('refresh')} Load quotes`;
    }
  };

  $('#scMarkets').addEventListener('click', (e) => {
    const btn = e.target.closest('[data-market]');
    if (!btn || btn.dataset.market === active) return;
    state.screenerMarket = btn.dataset.market;
    saveStorage(SCREENER_STORE, state.screenerMarket);
    renderScreener(el, ctx);
  });
  $('#scQuery').addEventListener('input', (e) => { controls.query = e.target.value; paint(); });
  $('#scType').addEventListener('change', (e) => { controls.type = e.target.value; paint(); });
  $('#scSector').addEventListener('change', (e) => { controls.sector = e.target.value; paint(); });
  $('#scCurrency').addEventListener('change', (e) => { controls.currency = e.target.value; paint(); });
  $('#scSort').addEventListener('change', (e) => { controls.sort = e.target.value; paint(); });
  $('#scQuotes').addEventListener('click', loadQuotes);
  $('#scExport').addEventListener('click', () => {
    const list = filtered();
    const header = 'symbol,name,type,exchange,market,sector,currency,market_cap\n';
    const body = list.map((r) => [r.symbol, `"${(r.name || '').replace(/"/g, '""')}"`, r.type, r.exchange, r.market || '', `"${r.sector || ''}"`, r.currency || '', r.market_cap ?? ''].join(',')).join('\n');
    downloadBlob(new Blob([header + body], { type: 'text/csv' }), `tradeview-screener-${active.toLowerCase()}.csv`);
    toast({ title: 'CSV exported', message: `${list.length} symbols`, type: 'success' });
  });
  paint();
}

function tabSummary(tab, rows) {
  const stocks = rows.filter((r) => r.type !== 'etf').length;
  const etfs = rows.length - stocks;
  const extra = etfs ? ` (${etfs.toLocaleString()} ETF${etfs === 1 ? '' : 's'})` : '';
  return `${rows.length.toLocaleString()} ${esc(tab.label)} listings${extra}`;
}

/* --------------------------------------------------------------------- news */
export async function renderNews(el, ctx) {
  const tabs = ['Market', ctx.state.symbol];
  const active = state.newsSymbol || 'Market';
  el.innerHTML = `
    <div class="page-head">
      <div>
        <div class="page-title">Market <span>news</span></div>
        <div class="page-sub">Headlines from Yahoo Finance · opens in a new tab</div>
      </div>
      <div class="page-actions">
        <div class="seg" id="newsTabs">
          ${tabs.map((t) => `<button data-tab="${esc(t)}" class="${t === active ? 'is-active' : ''}">${esc(t)}</button>`).join('')}
        </div>
        <button class="btn btn-sm" id="newsRefresh">${icon('refresh')} Refresh</button>
      </div>
    </div>
    <div id="newsList">${Array.from({ length: 6 }, () => '<div class="skeleton" style="height:88px;border-radius:11px;margin-bottom:9px"></div>').join('')}</div>`;

  const load = async (symbol) => {
    const list = $('#newsList');
    if (!list) return;
    list.innerHTML = Array.from({ length: 5 }, () => '<div class="skeleton" style="height:88px;border-radius:11px;margin-bottom:9px"></div>').join('');
    try {
      const res = await ctx.api.news(symbol === 'Market' ? null : symbol);
      const items = res.items || [];
      if (!items.length) {
        list.innerHTML = `<div class="empty">${icon('news')}<span>No headlines available right now.</span></div>`;
        return;
      }
      list.innerHTML = `<div class="news-grid">${items.map((item) => `
        <a class="news-card" href="${esc(item.url || '#')}" target="_blank" rel="noopener noreferrer">
          ${item.thumbnail
    ? `<img class="news-thumb" src="${esc(item.thumbnail)}" alt="" loading="lazy" onerror="this.style.display='none'">`
    : `<div class="news-thumb news-thumb-ph">${icon('news')}</div>`}
          <div class="news-body">
            <div class="news-title">${esc(item.title)}</div>
            <div class="news-meta"><span class="news-pub">${esc(item.publisher)}</span><span>${timeAgo(item.published_at)}</span></div>
          </div>
        </a>`).join('')}</div>`;
    } catch (err) {
      list.innerHTML = `<div class="empty">Could not load news: ${esc(err.message)}</div>`;
    }
  };

  $$('#newsTabs button').forEach((btn) => btn.addEventListener('click', () => {
    state.newsSymbol = btn.dataset.tab;
    $$('#newsTabs button').forEach((b) => b.classList.toggle('is-active', b === btn));
    load(btn.dataset.tab);
  }));
  $('#newsRefresh').addEventListener('click', () => load(state.newsSymbol || 'Market'));
  load(active);
}

/* ------------------------------------------------------------------- alerts */
export async function renderAlerts(el, ctx) {
  const quote = ctx.quotes?.get(ctx.state.symbol);
  el.innerHTML = `
    <div class="page-head">
      <div>
        <div class="page-title">Price <span>alerts</span></div>
        <div class="page-sub">Checked by the Tradeview server · in-app delivery · survives a closed tab</div>
      </div>
    </div>
    <div class="alerts-page-grid">
      <div class="card">
        <div class="card-head"><div class="card-title">New alert</div></div>
        <div class="card-body">
          <form class="form-grid" id="alForm">
            <label>Symbol
              <input class="field mono" id="alSymbol" value="${esc(ctx.state.symbol)}" autocomplete="off" spellcheck="false" maxlength="10" style="text-transform:uppercase">
            </label>
            <label>Condition
              <select class="field" id="alCond">
                <option value="above">Price rises above</option>
                <option value="below">Price falls below</option>
              </select>
            </label>
            <label>Target price
              <input class="field mono" id="alTarget" type="number" step="0.01" min="0" value="${quote?.price ? Number(quote.price).toFixed(2) : ''}" required>
            </label>
            <label>Note (optional)
              <input class="field" id="alNote" maxlength="80" placeholder="e.g. breakout retest">
            </label>
            <button class="btn btn-gold" type="submit">${icon('bell')} Create alert</button>
            <div class="form-note">Alerts are evaluated by the server against delayed quotes, so they keep running with the tab closed. Delivery is in-app only: no email, push or webhook.</div>
          </form>
        </div>
      </div>
      <div class="card">
        <div class="card-head"><div class="card-title">Your alerts</div><span class="muted" style="font-size:10px" id="alCount"></span></div>
        <div class="card-body" id="alList"></div>
      </div>
    </div>`;

  const paint = () => {
    const list = $('#alList');
    const alerts = ctx.state.alerts;
    $('#alCount').textContent = `${alerts.length} saved`;
    if (!alerts.length) {
      list.innerHTML = `<div class="empty">${icon('bell')}<span>No alerts yet. Create one to watch a level.</span></div>`;
      return;
    }
    list.innerHTML = alerts.map((a) => {
      const ccy = ctx.quotes?.get(a.symbol)?.currency;
      return `
      <div class="alert-row ${a.triggeredAt ? 'triggered' : ''}">
        <div class="alert-main">
          <div class="alert-sym">${esc(a.symbol)} <span class="tag ${a.condition === 'above' ? 'green' : ''}">${a.condition === 'above' ? 'above' : 'below'} ${fmtQuote(a.target, ccy)}</span></div>
          <div class="alert-cond">${a.triggeredAt ? `Triggered ${timeAgo(a.triggeredAt)} · ${fmtQuote(a.triggerPrice, ccy)}` : esc(a.note || 'Waiting for price')}</div>
        </div>
        <button class="alert-del" data-del="${esc(a.id)}" aria-label="Delete alert">${icon('trash')}</button>
      </div>`;
    }).join('');
    list.querySelectorAll('[data-del]').forEach((b) => b.addEventListener('click', async () => {
      await ctx.removeAlert(b.dataset.del);
      paint();
    }));
  };

  $('#alForm').addEventListener('submit', async (e) => {
    e.preventDefault();
    const symbol = $('#alSymbol').value.trim().toUpperCase();
    const target = Number($('#alTarget').value);
    if (!/^[A-Z0-9.\-^]{1,12}$/.test(symbol)) { toast({ title: 'Invalid symbol', type: 'error' }); return; }
    if (!target || target <= 0) { toast({ title: 'Enter a target price', type: 'error' }); return; }
    const created = await ctx.addAlert({ symbol, condition: $('#alCond').value, target, note: $('#alNote').value.trim() });
    if (!created) return;
    toast({ title: 'Alert created', message: `${symbol} ${$('#alCond').value} ${fmtQuote(target, ctx.quotes?.get(symbol)?.currency)}`, type: 'success' });
    paint();
  });
  paint();
}

/* ----------------------------------------------------------------- settings */
export function renderSettings(el, ctx) {
  const settings = ctx.state.settings;
  el.innerHTML = `
    <div class="page-head">
      <div>
        <div class="page-title">Terminal <span>settings</span></div>
        <div class="page-sub">Preferences are saved in this browser</div>
      </div>
    </div>
    <div class="settings-grid">
      <div class="card">
        <div class="card-head"><div class="card-title">Chart &amp; data</div></div>
        <div class="card-body">
          <div class="setting-row">
            <div><div class="setting-label">Default timeframe</div><div class="setting-hint">Used when Tradeview opens.</div></div>
            <select class="field" id="setTf" style="width:96px">
              ${['1d', '1w', '1M', '1h', '30m', '15m', '5m', '1m'].map((tf) => `<option ${settings.defaultTf === tf ? 'selected' : ''}>${tf}</option>`).join('')}
            </select>
          </div>
          <div class="setting-row">
            <div><div class="setting-label">Quote refresh</div><div class="setting-hint">How often watchlist and header quotes update.</div></div>
            <select class="field" id="setRefresh" style="width:110px">
              ${[15, 20, 30, 60].map((s) => `<option value="${s}" ${settings.refreshSeconds === s ? 'selected' : ''}>${s} seconds</option>`).join('')}
            </select>
          </div>
          <div class="setting-row">
            <div><div class="setting-label">Adjust for splits &amp; dividends</div><div class="setting-hint">Historical prices adjusted at read time. You can toggle ADJ on the chart too.</div></div>
            <button class="switch ${ctx.state.adjust ? 'is-on' : ''}" id="setAdjust" role="switch" aria-checked="${ctx.state.adjust}" aria-label="Adjust prices"></button>
          </div>
          <div class="setting-row">
            <div><div class="setting-label">Confirm before deleting lists</div><div class="setting-hint">Ask before removing a watchlist.</div></div>
            <button class="switch ${settings.confirmWatchlistDelete ? 'is-on' : ''}" data-toggle="confirmWatchlistDelete" role="switch" aria-checked="${settings.confirmWatchlistDelete}"></button>
          </div>
        </div>
      </div>

      <div class="card">
        <div class="card-head"><div class="card-title">Data sources</div></div>
        <div class="card-body">
          <div class="setting-row">
            <div><div class="setting-label">Prices &amp; candles</div><div class="setting-hint">Yahoo Finance via yfinance. Free, delayed, no API key.</div></div>
            <span class="tag gold">yfinance</span>
          </div>
          <div class="setting-row">
            <div><div class="setting-label">Optional broker feed</div><div class="setting-hint">Alpaca activates automatically when server credentials exist.</div></div>
            <span class="tag">optional</span>
          </div>
          <div class="setting-row">
            <div><div class="setting-label">Universe</div><div class="setting-hint">Curated US stocks and ETFs, no crypto, futures or options. Unknown tickers still work through live lookup.</div></div>
            <span class="tag green">US only</span>
          </div>
          <div class="form-note" style="margin-top:10px">Tradeview is an information terminal. It does not place orders and nothing here is investment advice.</div>
        </div>
      </div>

      <div class="card">
        <div class="card-head"><div class="card-title">Storage &amp; privacy</div></div>
        <div class="card-body">
          <div class="setting-row">
            <div><div class="setting-label">Watchlists</div><div class="setting-hint">Stored on this Tradeview server and cached locally.</div></div>
            <button class="btn btn-sm" id="setExportWl">${icon('download')} Export</button>
          </div>
          <div class="setting-row">
            <div><div class="setting-label">Drawings</div><div class="setting-hint">${ctx.countDrawings()} saved drawing${ctx.countDrawings() === 1 ? '' : 's'} across symbols.</div></div>
            <button class="btn btn-sm btn-danger" id="setClearDrawings">${icon('trash')} Clear</button>
          </div>
          <div class="setting-row">
            <div><div class="setting-label">Price alerts</div><div class="setting-hint">${ctx.state.alerts.length} alert${ctx.state.alerts.length === 1 ? '' : 's'} stored on this server.</div></div>
            <button class="btn btn-sm btn-danger" id="setClearAlerts">${icon('trash')} Clear</button>
          </div>
          <div class="setting-row">
            <div><div class="setting-label">Reset preferences</div><div class="setting-hint">Restore chart, timeframe and refresh defaults.</div></div>
            <button class="btn btn-sm" id="setReset">Reset</button>
          </div>
        </div>
      </div>

      <div class="card">
        <div class="card-head"><div class="card-title">About Tradeview</div></div>
        <div class="card-body">
          <div class="form-note" style="color:var(--muted);font-size:11.5px">
            Tradeview is a free, open-data US equities and ETFs terminal: pro charts, watchlists,
            screening, market breadth, news and price alerts. Built on a FastAPI data spine with a
            dependency-free canvas chart engine.
          </div>
          <div class="setting-row" style="margin-top:10px">
            <div class="setting-label">Version</div><span class="tag gold">0.2.0</span>
          </div>
          <div class="setting-row">
            <div class="setting-label">Keyboard</div><button class="btn btn-sm" id="setShortcuts">Shortcuts</button>
          </div>
        </div>
      </div>
    </div>`;

  $('#setTf').addEventListener('change', (e) => ctx.setSetting('defaultTf', e.target.value));
  $('#setRefresh').addEventListener('change', (e) => ctx.setSetting('refreshSeconds', Number(e.target.value)));
  $('#setAdjust').addEventListener('click', () => ctx.toggleAdjust());
  el.querySelectorAll('[data-toggle]').forEach((btn) => btn.addEventListener('click', () => {
    const key = btn.dataset.toggle;
    const next = !ctx.state.settings[key];
    ctx.setSetting(key, next);
    btn.classList.toggle('is-on', next);
    btn.setAttribute('aria-checked', String(next));
  }));
  $('#setExportWl').addEventListener('click', () => {
    downloadBlob(new Blob([JSON.stringify(ctx.state.watchlists, null, 2)], { type: 'application/json' }), 'tradeview-watchlists.json');
    toast({ title: 'Watchlists exported', type: 'success' });
  });
  $('#setClearDrawings').addEventListener('click', async () => {
    if (!await confirmDialog({ title: 'Clear all drawings?', message: 'This removes trend lines, levels, boxes and Fibonacci drawings from every chart.', confirmLabel: 'Clear drawings', danger: true })) return;
    ctx.clearDrawings();
    renderSettings(el, ctx);
    toast({ title: 'Drawings cleared', type: 'success' });
  });
  $('#setClearAlerts').addEventListener('click', async () => {
    if (!await confirmDialog({ title: 'Clear all price alerts?', message: 'Alerts stored on this Tradeview server will be deleted.', confirmLabel: 'Clear alerts', danger: true })) return;
    await ctx.clearAlerts();
    renderSettings(el, ctx);
    toast({ title: 'Alerts cleared', type: 'success' });
  });
  $('#setReset').addEventListener('click', () => {
    ctx.resetSettings();
    renderSettings(el, ctx);
    toast({ title: 'Preferences reset', type: 'success' });
  });
  $('#setShortcuts').addEventListener('click', () => ctx.showShortcuts());
}
