/* Secondary pages: Markets, Screener, News, Alerts, Settings. */

import {
  $, $$, esc, icon, fmtQuote, fmtPct, fmtCompact, fmtVolume, fmtDateTime, timeAgo,
  signedClass, downloadBlob, storage, saveStorage,
} from './util.js';
import { toast, confirmDialog, promptDialog, openPopover, closePopover } from './ui.js';
import { ALERT_PRESETS, alertCondition, alertKindLabel, prettifyExpression } from './alerts.js';
import { ruleError } from './expr.js';
import { attachRuleInput, openExpressionHelp } from './expr-ui.js';
import { openScriptEditor } from './script-editor.js';
import { FILTER_EXAMPLES, matchesFilter, parseFilter } from './screener-filter.js';
import {
  DEFAULT_COLUMNS, SCREENER_COLUMNS, normalizeColumns, parseScreens, removeScreen,
  saveScreen, screenFromControls,
} from './screener-screens.js';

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
const SCREENER_COLUMNS_STORE = 'tv.screener.columns';
const SCREENER_SCREENS_STORE = 'tv.screener.saved';
const SCREENER_COLUMN_MAP = new Map(SCREENER_COLUMNS.map((column) => [column.key, column]));
// A screen loaded from another market waits here until that market's rows render.
let pendingScreen = null;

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
  const savedMarket = storage(SCREENER_STORE);
  const active = tabs.some((m) => m.market === state.screenerMarket)
    ? state.screenerMarket
    : (tabs.some((m) => m.market === savedMarket) ? savedMarket : tabs[0].market);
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

  // Column set and saved screens are per-browser state, not per-market state.
  let columns = normalizeColumns(storage(SCREENER_COLUMNS_STORE, DEFAULT_COLUMNS));
  let savedScreens = parseScreens(storage(SCREENER_SCREENS_STORE, []));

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
          <div class="rule-field sc-filter-field">
            <input class="field mono" id="scFilter" maxlength="300" spellcheck="false"
              placeholder="Filter: sector:Technology mktcap>100b" aria-label="Filter expression" aria-describedby="scFilterNote">
            <button type="button" class="btn btn-sm btn-ghost" id="scFilterHelp" aria-label="Filter syntax">${icon('help')}</button>
          </div>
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
          <select class="field" id="scSort" style="max-width:150px" aria-label="Sort">
            <option value="market_cap">Market cap</option>
            <option value="symbol">Symbol</option>
            <option value="name">Name</option>
            <option value="change_percent">Change %</option>
          </select>
          <button class="btn btn-sm" id="scColumns" aria-haspopup="dialog">${icon('grid')} Columns</button>
          <button class="btn btn-sm" id="scScreens" aria-haspopup="dialog">${icon('star')} Screens</button>
          <span class="muted" style="font-size:10px" id="scMeta"></span>
        </div>
        <div class="form-note" id="scFilterNote" aria-live="polite"></div>
        <div class="sc-rule">
          <div class="rule-field">
            <input class="field mono" id="scRule" maxlength="2000" spellcheck="false" placeholder="Rule over daily bars: close > sma(close, 50) and rsi(close, 14) < 70">
            <button type="button" class="btn btn-sm btn-ghost" id="scRuleEditor" aria-label="Open script editor" title="Open script editor">${icon('expand')}</button>
            <button type="button" class="btn btn-sm btn-ghost" id="scRuleHelp" aria-label="Rule syntax">${icon('help')}</button>
          </div>
          <button class="btn btn-sm btn-gold" id="scApplyRule">${icon('filter')} Apply rule</button>
          <button class="btn btn-sm" id="scClearRule" hidden>${icon('x')} Clear</button>
          <div class="form-note" id="scRuleNote" aria-live="polite">The rule runs on the server over completed daily bars for every row left by the filters. Lists over 50 symbols use cached bars only.</div>
        </div>
      </div>
    </div>
    <div class="tbl-wrap">
      <table class="tbl" id="scTable">
        <thead id="scHead"></thead>
        <tbody></tbody>
      </table>
    </div>`;

  const quotes = new Map();
  const controls = { filter: '', type: '', sector: '', currency: '', sort: 'market_cap' };
  let rule = { expression: '', matches: null, evaluated: 0, requested: 0 };
  const ruleInput = $('#scRule');
  const localRule = attachRuleInput(ruleInput, $('#scRuleNote'), {
    hint: 'The rule runs on the server over completed daily bars for every row left by the filters. Lists over 50 symbols use cached bars only.',
  });

  const parsedFilter = () => parseFilter(controls.filter);
  // Terms that do not depend on a quote batch, used to decide which symbols to
  // fetch when a filter asks for price/volume/change.
  const staticTerms = (parsed) => parsed.terms.filter(
    (term) => !(term.kind === 'number' && term.field !== 'market_cap'),
  );

  const baseRows = () => {
    const parsed = parsedFilter();
    const terms = parsed.error ? [] : staticTerms(parsed);
    return rows.filter((row) => {
      if (controls.type && row.type !== controls.type) return false;
      if (controls.sector && row.sector !== controls.sector) return false;
      if (controls.currency && row.currency !== controls.currency) return false;
      return matchesFilter(row, { terms }, null);
    });
  };

  const sortRows = (list) => {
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

  const filtered = () => {
    const parsed = parsedFilter();
    if (parsed.error) return [];
    return sortRows(baseRows().filter((row) => matchesFilter(row, parsed, quotes.get(row.symbol))));
  };

  // The rule narrows whatever the filters left, so both can be combined.
  const visible = () => {
    const base = filtered();
    return rule.matches ? base.filter((row) => rule.matches.has(row.symbol)) : base;
  };

  const paintHead = () => {
    $('#scHead').innerHTML = `<tr>${columns.map((key) => {
      const column = SCREENER_COLUMN_MAP.get(key);
      if (!column) return '';
      const cls = [column.numeric ? 'num' : '', column.className || ''].filter(Boolean).join(' ');
      return `<th${cls ? ` class="${cls}"` : ''}>${esc(column.label)}</th>`;
    }).join('')}</tr>`;
  };

  const cellHTML = (key, row, quote) => {
    switch (key) {
      case 'symbol':
        return `<td class="sym">${esc(row.symbol)} ${row.type === 'etf' ? '<span class="tag">ETF</span>' : ''}</td>`;
      case 'name':
        return `<td><span class="nm">${esc(row.name)}</span></td>`;
      case 'sector': {
        const label = row.sector || (row.type === 'etf' ? row.category || 'ETF' : '—');
        return `<td><span class="nm">${esc(label)}</span></td>`;
      }
      case 'currency':
        return `<td class="mono" style="font-size:11px;color:var(--dim)">${esc(row.currency || '—')}</td>`;
      case 'market_cap':
        return `<td class="num mono">${fmtCompact(row.market_cap)}</td>`;
      case 'price':
        return `<td class="num mono">${quote ? fmtQuote(quote.price, quote.currency) : '—'}</td>`;
      case 'change':
        return `<td class="num mono ${quote ? signedClass(quote.change_percent) : 'flat'}">${quote ? fmtPct(quote.change_percent) : '—'}</td>`;
      case 'volume':
        return `<td class="num mono">${quote ? fmtVolume(quote.volume) : '—'}</td>`;
      default:
        return '<td>—</td>';
    }
  };

  const paint = () => {
    const parsed = parsedFilter();
    const list = visible();
    const filterInput = $('#scFilter');
    const filterNote = $('#scFilterNote');
    if (parsed.error) {
      filterInput.setAttribute('aria-invalid', 'true');
      filterNote.textContent = parsed.error;
      filterNote.classList.add('is-error');
    } else {
      filterInput.removeAttribute('aria-invalid');
      filterNote.classList.remove('is-error');
      filterNote.textContent = parsed.needsQuotes && !quotes.size
        ? 'price, change and volume need quotes — press Load quotes.'
        : '';
    }

    const parts = [`${list.length} match${list.length === 1 ? '' : 'es'}`];
    if (rule.matches) parts.push(`rule ${rule.matches.size}/${rule.evaluated}`);
    if (list.length > 400) parts.push('showing first 400');
    if (quotes.size) parts.push(`quotes: ${quotes.size}`);
    $('#scMeta').textContent = parts.join(' · ');

    const tbody = $('#scTable tbody');
    const emptyText = parsed.error
      ? 'Fix the filter to see rows.'
      : (rule.matches ? 'No symbols match that rule.' : 'No symbols match those filters.');
    tbody.innerHTML = list.slice(0, 400).map((row) => {
      const quote = quotes.get(row.symbol);
      return `<tr data-symbol="${esc(row.symbol)}">${columns.map((key) => cellHTML(key, row, quote)).join('')}</tr>`;
    }).join('') || `<tr><td colspan="${Math.max(columns.length, 1)}"><div class="empty">${emptyText}</div></td></tr>`;
    tbody.querySelectorAll('tr[data-symbol]').forEach((tr) => {
      tr.addEventListener('click', () => ctx.openSymbol(tr.dataset.symbol));
    });
  };

  const loadQuotes = async () => {
    // Quote-dependent filters would hide every row before quotes arrive, so the
    // batch is taken from the static part of the filter, not from `visible()`.
    const symbols = baseRows().slice(0, 98).map((row) => row.symbol);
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

  const syncControls = () => {
    $('#scFilter').value = controls.filter;
    $('#scType').value = controls.type;
    const sector = $('#scSector');
    sector.value = controls.sector;
    if (sector.value !== controls.sector) { sector.value = ''; controls.sector = ''; }
    const currency = $('#scCurrency');
    currency.value = controls.currency;
    if (currency.value !== controls.currency) { currency.value = ''; controls.currency = ''; }
    $('#scSort').value = controls.sort;
  };

  const applyScreen = (screen) => {
    if (screen.market && screen.market !== active) {
      // The rows for that venue are not loaded on this page; render it, then
      // this same screen is applied from `pendingScreen` at the end of render.
      pendingScreen = screen;
      state.screenerMarket = screen.market;
      saveStorage(SCREENER_STORE, screen.market);
      renderScreener(el, ctx);
      return;
    }
    controls.filter = screen.filter || '';
    controls.type = screen.type || '';
    controls.sector = screen.sector || '';
    controls.currency = screen.currency || '';
    controls.sort = screen.sort || 'market_cap';
    if (screen.columns?.length) {
      columns = normalizeColumns(screen.columns);
      saveStorage(SCREENER_COLUMNS_STORE, columns);
    }
    ruleInput.value = screen.rule || '';
    rule = { expression: '', matches: null, evaluated: 0, requested: 0 };
    $('#scClearRule').hidden = true;
    localRule.check(false);
    syncControls();
    paintHead();
    paint();
    if (screen.rule) applyRule();
  };

  async function saveCurrent() {
    const name = await promptDialog({
      title: 'Save screen',
      label: 'Name',
      value: '',
      placeholder: 'Tech leaders',
      confirmLabel: 'Save',
    });
    if (!name) return;
    const screen = screenFromControls({
      name,
      market: active,
      controls,
      rule: ruleInput.value.trim(),
      columns,
    });
    savedScreens = saveScreen(savedScreens, screen);
    saveStorage(SCREENER_SCREENS_STORE, savedScreens);
    toast({ title: 'Screen saved', message: `${screen.name} · ${screen.market}`, type: 'success' });
  }

  const openColumns = (anchor) => {
    openPopover(anchor, `
      <div class="popover-title">Columns</div>
      ${SCREENER_COLUMNS.map((column) => `
        <label class="pop-check">
          <input type="checkbox" data-column="${column.key}" ${columns.includes(column.key) ? 'checked' : ''} ${column.key === 'symbol' ? 'disabled' : ''}>
          ${esc(column.label)}
        </label>`).join('')}
    `, { width: 200, onMount(pop) {
      pop.addEventListener('change', (e) => {
        const input = e.target.closest('[data-column]');
        if (!input || input.dataset.column === 'symbol') return;
        const next = new Set(columns);
        if (input.checked) next.add(input.dataset.column);
        else next.delete(input.dataset.column);
        columns = normalizeColumns([...next]);
        saveStorage(SCREENER_COLUMNS_STORE, columns);
        paintHead();
        paint();
        pop.querySelectorAll('[data-column]').forEach((box) => {
          box.checked = columns.includes(box.dataset.column);
        });
      });
    }});
  };

  const openScreens = (anchor) => {
    const items = savedScreens.length
      ? savedScreens.map((screen) => `
        <div class="screen-item">
          <button class="pop-item" data-load="${esc(screen.id)}" title="Load ${esc(screen.name)}">
            <span class="screen-name">${esc(screen.name)}</span>
            <small>${esc(screen.market)}${screen.rule ? ' · rule' : ''}</small>
          </button>
          <button class="pop-item pop-icon" data-delete="${esc(screen.id)}" aria-label="Delete ${esc(screen.name)}">${icon('trash')}</button>
        </div>`).join('')
      : '<div class="pop-note">No saved screens yet. Filter the list, then save the view.</div>';
    openPopover(anchor, `
      <div class="popover-title">Saved screens</div>
      ${items}
      <div class="pop-sep"></div>
      <button class="pop-item" data-save>${icon('plus')} Save current view…</button>
    `, { width: 270, onMount(pop) {
      pop.addEventListener('click', async (e) => {
        const load = e.target.closest('[data-load]');
        if (load) {
          const screen = savedScreens.find((item) => item.id === load.dataset.load);
          closePopover();
          if (screen) applyScreen(screen);
          return;
        }
        const del = e.target.closest('[data-delete]');
        if (del) {
          const screen = savedScreens.find((item) => item.id === del.dataset.delete);
          if (!screen) return;
          closePopover();
          const ok = await confirmDialog({
            title: 'Delete screen',
            message: `Delete “${screen.name}”?`,
            confirmLabel: 'Delete',
            danger: true,
          });
          if (!ok) return;
          savedScreens = removeScreen(savedScreens, screen.id);
          saveStorage(SCREENER_SCREENS_STORE, savedScreens);
          toast({ title: 'Screen deleted', message: screen.name, type: 'info' });
          return;
        }
        if (e.target.closest('[data-save]')) {
          closePopover();
          await saveCurrent();
        }
      });
    }});
  };

  $('#scMarkets').addEventListener('click', (e) => {
    const btn = e.target.closest('[data-market]');
    if (!btn || btn.dataset.market === active) return;
    state.screenerMarket = btn.dataset.market;
    saveStorage(SCREENER_STORE, state.screenerMarket);
    renderScreener(el, ctx);
  });

  let filterTimer = null;
  $('#scFilter').addEventListener('input', (e) => {
    controls.filter = e.target.value;
    clearTimeout(filterTimer);
    filterTimer = setTimeout(paint, 120);
  });
  $('#scType').addEventListener('change', (e) => { controls.type = e.target.value; paint(); });
  $('#scSector').addEventListener('change', (e) => { controls.sector = e.target.value; paint(); });
  $('#scCurrency').addEventListener('change', (e) => { controls.currency = e.target.value; paint(); });
  $('#scSort').addEventListener('change', (e) => { controls.sort = e.target.value; paint(); });
  $('#scQuotes').addEventListener('click', loadQuotes);
  $('#scColumns').addEventListener('click', (e) => openColumns(e.currentTarget));
  $('#scScreens').addEventListener('click', (e) => openScreens(e.currentTarget));

  $('#scFilterHelp').addEventListener('click', (event) => {
    openPopover(event.currentTarget, `
      <div class="popover-title">Filter syntax</div>
      <div class="pop-note">Words search symbol, name and sector. <code>field:value</code> is a contains, <code>field=value</code> exact. Numbers take k/m/b/t and %. Terms are ANDed.</div>
      ${FILTER_EXAMPLES.map((example) => `<button class="pop-item mono" data-example="${esc(example)}">${esc(example)}</button>`).join('')}
    `, { width: 300, onMount(pop) {
      pop.addEventListener('click', (e) => {
        const pick = e.target.closest('[data-example]');
        if (!pick) return;
        controls.filter = pick.dataset.example;
        $('#scFilter').value = controls.filter;
        closePopover();
        paint();
        $('#scFilter').focus();
      });
    }});
  });

  $('#scExport').addEventListener('click', () => {
    const list = visible();
    const header = 'symbol,name,type,exchange,market,sector,currency,market_cap\n';
    const body = list.map((r) => [r.symbol, `"${(r.name || '').replace(/"/g, '""')}"`, r.type, r.exchange, r.market || '', `"${r.sector || ''}"`, r.currency || '', r.market_cap ?? ''].join(',')).join('\n');
    downloadBlob(new Blob([header + body], { type: 'text/csv' }), `tradeview-screener-${active.toLowerCase()}.csv`);
    toast({ title: 'CSV exported', message: `${list.length} symbols`, type: 'success' });
  });

  $('#scRuleHelp').addEventListener('click', (event) => {
    openExpressionHelp(event.currentTarget, {
      onPick(example) {
        ruleInput.value = example;
        localRule.check(false);
        ruleInput.focus();
      },
    });
  });
  $('#scRuleEditor').addEventListener('click', () => {
    openScriptEditor({
      title: 'Screener rule',
      value: ruleInput.value,
      onApply(text) {
        ruleInput.value = text;
        ruleInput.dispatchEvent(new Event('input'));
        localRule.check(false);
        ruleInput.focus();
      },
    });
  });

  ruleInput.addEventListener('input', () => {
    // Do not clobber a syntax error with this hint; the note is shared.
    if (rule.matches && !ruleError(ruleInput.value.trim())) {
      $('#scRuleNote').textContent = 'Rule changed — press Apply rule to re-screen.';
    }
  });

  async function applyRule() {
    const error = localRule.check(true);
    if (error) {
      toast({ title: 'Fix the rule', message: error, type: 'error' });
      return;
    }
    const expression = ruleInput.value.trim();
    const candidates = filtered().map((row) => row.symbol);
    if (!candidates.length) {
      toast({ title: 'Nothing to screen', message: 'The filters left no rows.', type: 'error' });
      return;
    }
    const cachedOnly = candidates.length > 50;
    const body = { expression, timeframe: '1d', cached_only: cachedOnly };
    // An unfiltered venue asks the server to walk its directory directly.
    if (cachedOnly && candidates.length === rows.length) body.market = active;
    else body.symbols = candidates;
    const button = $('#scApplyRule');
    button.disabled = true;
    button.setAttribute('aria-busy', 'true');
    button.innerHTML = '<span class="spinner" style="width:13px;height:13px"></span> Screening';
    try {
      const result = await ctx.api.screen(body);
      rule = {
        expression: result.expression,
        matches: new Set(result.matched),
        evaluated: result.evaluated,
        requested: result.requested,
      };
      $('#scClearRule').hidden = false;
      const skipped = result.requested - result.evaluated;
      const notCached = result.errors?.not_cached || 0;
      const skipText = notCached && notCached === skipped
        ? `${skipped} skipped (no cached history)`
        : (skipped ? `${skipped} skipped (no history or provider error)` : '');
      $('#scRuleNote').textContent = `${result.matched.length} of ${result.evaluated} evaluated rows match`
        + (skipText ? ` · ${skipText}` : '')
        + (result.cached_only ? ' · cached daily bars' : ' · daily, completed bars');
      paint();
      toast({
        title: `${result.matched.length} match${result.matched.length === 1 ? '' : 'es'}`,
        message: expression,
        type: result.matched.length ? 'success' : 'info',
        timeout: 3000,
      });
    } catch (err) {
      $('#scRuleNote').textContent = `Rule failed: ${err.message}`;
      toast({ title: 'Screening failed', message: err.message, type: 'error' });
    } finally {
      if (el.isConnected) {
        button.disabled = false;
        button.removeAttribute('aria-busy');
        button.innerHTML = `${icon('filter')} Apply rule`;
      }
    }
  }

  $('#scApplyRule').addEventListener('click', applyRule);

  $('#scClearRule').addEventListener('click', () => {
    rule = { expression: '', matches: null, evaluated: 0, requested: 0 };
    ruleInput.value = '';
    $('#scClearRule').hidden = true;
    localRule.check(false);
    paint();
  });

  // A screen loaded from another market re-rendered the page; apply it here.
  if (pendingScreen && pendingScreen.market === active) {
    const screen = pendingScreen;
    pendingScreen = null;
    applyScreen(screen);
  } else {
    paintHead();
    paint();
  }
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
        <div class="page-sub">Levels and indicator conditions · evaluated on the server · in-app, email or webhook delivery · survives a closed tab</div>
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
            <label>Alert type
              <select class="field" id="alKind">
                <option value="price">Price level</option>
                <option value="indicator">Indicator condition</option>
              </select>
            </label>
            <div id="alPriceFields" style="display:contents">
              <label>Condition
                <select class="field" id="alCond">
                  <option value="above">Price rises above</option>
                  <option value="below">Price falls below</option>
                </select>
              </label>
              <label>Target price
                <input class="field mono" id="alTarget" type="number" step="0.01" min="0" value="${quote?.price ? Number(quote.price).toFixed(2) : ''}">
              </label>
            </div>
            <div id="alExprFields" style="display:none">
              <label>Preset
                <select class="field" id="alPreset">
                  <option value="">Custom expression…</option>
                  ${ALERT_PRESETS.map((preset) => `<option value="${esc(preset.id)}">${esc(preset.label)}</option>`).join('')}
                </select>
              </label>
              <label>Expression
                <div class="rule-field">
                  <input class="field mono" id="alExpr" spellcheck="false" maxlength="2000" placeholder="rsi(close, 14) < 30">
                  <button type="button" class="btn btn-sm btn-ghost" id="alExprEditor" aria-label="Open script editor" title="Open script editor">${icon('expand')}</button>
                  <button type="button" class="btn btn-sm btn-ghost" id="alExprHelp" aria-label="Rule syntax">${icon('help')}</button>
                </div>
              </label>
              <div class="form-note rule-note" id="alExprLocal" aria-live="polite">e.g. rsi(close, 14) &lt; 30</div>
              <div class="form-note" id="alExprStatus">Pick a preset or type an expression. The server validates it before saving.</div>
              <label>Timeframe
                <select class="field" id="alResolution">
                  <option value="1m">1 minute</option>
                  <option value="5m">5 minutes</option>
                  <option value="15m">15 minutes</option>
                  <option value="30m">30 minutes</option>
                  <option value="1h">1 hour</option>
                  <option value="1d" selected>1 day</option>
                </select>
              </label>
              <label>Cooldown between fires (seconds)
                <input class="field mono" id="alCooldown" type="number" min="0" max="86400" step="60" value="0">
              </label>
            </div>
            <div style="grid-column:1/-1">
              <div class="form-note" style="margin-bottom:4px">Delivery channels</div>
              <div style="display:flex;flex-wrap:wrap;gap:12px;font-size:11px">
                <label style="display:flex;align-items:center;gap:5px"><input type="checkbox" id="alChanInApp" checked> In-app</label>
                <label style="display:flex;align-items:center;gap:5px"><input type="checkbox" id="alChanEmail"> Email <span class="muted" id="alEmailNote" style="font-size:10px"></span></label>
                <label style="display:flex;align-items:center;gap:5px"><input type="checkbox" id="alChanWebhook"> Webhook</label>
              </div>
              <label id="alWebhookWrap" style="display:none;margin-top:6px">Webhook URL
                <input class="field mono" id="alWebhookUrl" type="url" placeholder="https://example.com/hook" maxlength="500" spellcheck="false">
              </label>
            </div>
            <label>Note (optional, also the list label)
              <input class="field" id="alNote" maxlength="80" placeholder="e.g. breakout retest">
            </label>
            <button class="btn btn-gold" type="submit">${icon('bell')} Create alert</button>
            <div class="form-note">Indicator alerts read cached history and judge the last <b>closed</b> bar, so they fire on the bar after the condition becomes true. Email needs SMTP settings on the server; webhook sends a JSON POST to your URL with retries.</div>
          </form>
        </div>
      </div>
      <div class="card">
        <div class="card-head"><div class="card-title">Your alerts</div><span class="muted" style="font-size:10px" id="alCount"></span></div>
        <div class="card-body" id="alList"></div>
      </div>
      <div class="card" style="grid-column:1/-1">
        <div class="card-head"><div class="card-title">Delivery log</div><button class="btn btn-sm btn-ghost" id="alRetryFailed" type="button">Retry failed</button></div>
        <div class="card-body" id="alDeliveries"><div class="muted" style="font-size:11px">Loading delivery log…</div></div>
      </div>
    </div>`;

  const kindSelect = $('#alKind');
  const priceFields = $('#alPriceFields');
  const exprFields = $('#alExprFields');
  const exprInput = $('#alExpr');
  const presetSelect = $('#alPreset');
  const resolutionSelect = $('#alResolution');
  const status = $('#alExprStatus');
  let previewSeq = 0;
  let previewTimer = 0;

  const expressionKind = () => kindSelect.value === 'indicator';
  const toggleKind = () => {
    priceFields.style.display = expressionKind() ? 'none' : 'contents';
    exprFields.style.display = expressionKind() ? 'contents' : 'none';
  };

  const chanInApp = $('#alChanInApp');
  const chanEmail = $('#alChanEmail');
  const chanWebhook = $('#alChanWebhook');
  const webhookWrap = $('#alWebhookWrap');
  const webhookInput = $('#alWebhookUrl');
  const syncChannels = () => {
    webhookWrap.style.display = chanWebhook.checked ? '' : 'none';
    if (!chanInApp.checked && !chanEmail.checked && !chanWebhook.checked) chanInApp.checked = true;
  };
  [chanInApp, chanEmail, chanWebhook].forEach((box) => box.addEventListener('change', syncChannels));
  const selectedChannels = () => [
    chanInApp.checked ? 'in_app' : null,
    chanEmail.checked ? 'email' : null,
    chanWebhook.checked ? 'webhook' : null,
  ].filter(Boolean);
  const deliveryFields = () => {
    const channels = selectedChannels();
    if (channels.includes('webhook')) {
      const url = webhookInput.value.trim();
      if (!/^https?:\/\//i.test(url)) {
        toast({ title: 'Enter a webhook URL', message: 'It must start with http:// or https://', type: 'error' });
        return null;
      }
      return { channels, webhookUrl: url };
    }
    return { channels };
  };
  (async () => {
    try {
      const info = await ctx.api.alertChannels();
      const email = (info.channels || []).find((item) => item.channel === 'email');
      if (email && !email.available) {
        chanEmail.disabled = true;
        $('#alEmailNote').textContent = '(not configured on server)';
      } else {
        $('#alEmailNote').textContent = '(server SMTP)';
      }
    } catch { /* the form still works with in-app and webhook */ }
  })();
  syncChannels();

  const localRule = attachRuleInput(exprInput, $('#alExprLocal'), {
    hint: 'Functions: sma, ema, wma, rsi, atr, highest, lowest, stdev, sum, change, roc, bb_upper, bb_lower, if, nz, cross_above, cross_below — or a multi-line script',
  });
  $('#alExprHelp').addEventListener('click', (event) => {
    openExpressionHelp(event.currentTarget, {
      onPick(example) {
        exprInput.value = example;
        exprInput.focus();
        exprInput.dispatchEvent(new Event('input'));
      },
    });
  });
  $('#alExprEditor').addEventListener('click', () => {
    openScriptEditor({
      title: 'Alert condition',
      value: exprInput.value,
      onApply(text) {
        exprInput.value = text;
        exprInput.dispatchEvent(new Event('input'));
        localRule.check(false);
        exprInput.focus();
      },
    });
  });

  const runPreview = async () => {
    if (!expressionKind()) return;
    const expression = exprInput.value.trim();
    if (!expression) { status.textContent = 'Pick a preset or type an expression.'; return; }
    const symbol = $('#alSymbol').value.trim().toUpperCase();
    const seq = ++previewSeq;
    status.textContent = 'Checking against history…';
    try {
      const result = await ctx.previewAlert({ symbol, expression, resolution: resolutionSelect.value });
      if (seq !== previewSeq) return;
      const value = result.value == null ? '—' : Number(result.value).toFixed(2);
      const closed = result.bar_at ? new Date(result.bar_at).toLocaleString() : 'no closed bar yet';
      status.textContent = `${result.fires ? 'True now' : 'False now'} · value ${value} · ${result.bars} closed bars · last ${closed}`;
      status.dataset.ok = '1';
    } catch (err) {
      if (seq !== previewSeq) return;
      status.textContent = `Not valid: ${err.message}`;
      delete status.dataset.ok;
    }
  };

  const schedulePreview = () => {
    window.clearTimeout(previewTimer);
    if (!expressionKind()) return;
    const raw = exprInput.value.trim();
    // A syntax error cannot be previewed; say so locally instead of spending a
    // round trip on a rule the server would reject with the same words.
    if (raw && ruleError(raw)) {
      status.textContent = 'Fix the rule above, then it will be checked against history.';
      delete status.dataset.ok;
      return;
    }
    previewTimer = window.setTimeout(runPreview, 450);
  };

  kindSelect.addEventListener('change', () => {
    toggleKind();
    if (expressionKind()) { presetSelect.value = ''; schedulePreview(); }
  });
  presetSelect.addEventListener('change', () => {
    const preset = ALERT_PRESETS.find((item) => item.id === presetSelect.value);
    if (preset) {
      exprInput.value = preset.expression;
      localRule.check(false);
      status.textContent = preset.hint;
    }
    schedulePreview();
  });
  exprInput.addEventListener('input', schedulePreview);
  resolutionSelect.addEventListener('change', schedulePreview);
  toggleKind();

  const paint = () => {
    const list = $('#alList');
    const alerts = ctx.state.alerts;
    $('#alCount').textContent = `${alerts.length} saved`;
    if (!alerts.length) {
      list.innerHTML = `<div class="empty">${icon('bell')}<span>No alerts yet. Create a level or an indicator condition.</span></div>`;
      return;
    }
    list.innerHTML = alerts.map((a) => {
      const ccy = ctx.quotes?.get(a.symbol)?.currency;
      const kind = alertKindLabel(a);
      const fired = a.triggeredAt
        ? `fired ${timeAgo(a.triggeredAt)} at ${fmtQuote(a.triggerPrice, ccy)}`
        : '';
      const channels = (a.channels || ['in_app']).map((name) => name.replace('_', '-')).join(' + ');
      const detail = kind === 'indicator'
        ? `${esc(a.resolution)} bars · ${a.cooldownSeconds ? `cooldown ${a.cooldownSeconds}s` : 'every edge'}${fired ? ` · ${fired}` : ''} · via ${esc(channels)}`
        : `${fired || (a.expiresAt ? `expires ${fmtDateTime(a.expiresAt)}` : 'waiting for the level')} · via ${esc(channels)}`;
      return `
      <div class="alert-row ${a.triggeredAt ? 'triggered' : ''}">
        <div class="alert-main">
          <div class="alert-sym">${esc(a.symbol)} <span class="tag ${kind === 'indicator' ? 'green' : ''}">${kind}</span></div>
          <div class="alert-cond">${esc(alertCondition(a, (value) => fmtQuote(value, ccy)))}</div>
          <div class="muted" style="font-size:10px">${detail}</div>
        </div>
        <div style="display:flex;gap:4px">
          <button class="alert-del" data-test="${esc(a.id)}" title="Send a test notification" aria-label="Test alert">${icon('bell')}</button>
          <button class="alert-del" data-del="${esc(a.id)}" aria-label="Delete alert">${icon('trash')}</button>
        </div>
      </div>`;
    }).join('');
    list.querySelectorAll('[data-del]').forEach((b) => b.addEventListener('click', async () => {
      await ctx.removeAlert(b.dataset.del);
      paint();
    }));
    list.querySelectorAll('[data-test]').forEach((b) => b.addEventListener('click', async () => {
      try {
        const result = await ctx.api.testAlertDelivery(b.dataset.test);
        const parts = (result.results || []).map((item) => `${item.channel}: ${item.status}${item.error ? ` (${item.error})` : ''}`);
        toast({
          title: result.delivered ? 'Test notification sent' : 'Test notification failed',
          message: parts.join(' · ') || 'No channels',
          type: result.delivered ? 'success' : 'error',
        });
      } catch (err) {
        toast({ title: 'Test failed', message: err.message, type: 'error' });
      }
    }));
  };

  const paintDeliveries = async () => {
    const box = $('#alDeliveries');
    if (!box) return;
    try {
      const res = await ctx.api.alertDeliveries(7);
      const rows = res.deliveries || [];
      if (!rows.length) {
        box.innerHTML = `<div class="empty" style="padding:14px 0">${icon('bell')}<span>No deliveries yet. Each fired alert lists its channels and send result here.</span></div>`;
        return;
      }
      box.innerHTML = `<div class="alert-list">${rows.slice(0, 60).map((row) => {
        const tone = row.status === 'delivered' ? 'green' : row.status === 'pending' ? 'gold' : '';
        const detail = row.last_error ? ` · ${esc(row.last_error)}` : (row.target ? ` · ${esc(row.target)}` : '');
        return `<div class="alert-row">
          <div class="alert-main">
            <div class="alert-sym">${esc(row.symbol || '')} <span class="tag ${tone}">${esc(row.channel)}</span> <span class="tag ${tone}">${esc(row.status)}</span></div>
            <div class="alert-cond">${timeAgo(row.fired_at)} · price ${esc(row.price)} · attempts ${esc(row.attempts)}${detail}</div>
          </div>
        </div>`;
      }).join('')}</div>`;
    } catch (err) {
      box.innerHTML = `<div class="muted" style="font-size:11px">Delivery log unavailable: ${esc(err.message)}</div>`;
    }
  };
  $('#alRetryFailed')?.addEventListener('click', async () => {
    try {
      const res = await ctx.api.retryAlertDeliveries();
      toast({ title: 'Retry requested', message: `${res.retried || 0} failed deliveries queued`, type: 'success' });
      await paintDeliveries();
    } catch (err) {
      toast({ title: 'Retry failed', message: err.message, type: 'error' });
    }
  });

  $('#alForm').addEventListener('submit', async (e) => {
    e.preventDefault();
    const symbol = $('#alSymbol').value.trim().toUpperCase();
    if (!/^[A-Z0-9.\-^]{1,12}$/.test(symbol)) { toast({ title: 'Invalid symbol', type: 'error' }); return; }
    const note = $('#alNote').value.trim();
    if (expressionKind()) {
      const expression = exprInput.value.trim();
      const localError = localRule.check(true);
      if (localError) {
        toast({ title: 'Fix the expression', message: localError, type: 'error' });
        return;
      }
      const preset = ALERT_PRESETS.find((item) => item.expression === expression);
      const delivery = deliveryFields();
      if (!delivery) return;
      const created = await ctx.addAlert({
        symbol,
        kind: 'indicator',
        expression,
        resolution: resolutionSelect.value,
        cooldownSeconds: Number($('#alCooldown').value || 0),
        note: note || preset?.label || '',
        autoDeactivate: false,
        ...delivery,
      });
      if (!created) return;
      toast({ title: 'Indicator alert created', message: `${symbol} · ${prettifyExpression(expression)}`, type: 'success' });
    } else {
      const target = Number($('#alTarget').value);
      if (!target || target <= 0) { toast({ title: 'Enter a target price', type: 'error' }); return; }
      const delivery = deliveryFields();
      if (!delivery) return;
      const created = await ctx.addAlert({ symbol, kind: 'price', condition: $('#alCond').value, target, note, ...delivery });
      if (!created) return;
      toast({ title: 'Alert created', message: `${symbol} ${$('#alCond').value} ${fmtQuote(target, ctx.quotes?.get(symbol)?.currency)}`, type: 'success' });
    }
    paint();
    paintDeliveries();
  });
  paint();
  paintDeliveries();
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
            <div><div class="setting-label">Quote refresh</div><div class="setting-hint">How often header and market quotes update.</div></div>
            <select class="field" id="setRefresh" style="width:110px">
              ${[15, 20, 30, 60].map((s) => `<option value="${s}" ${settings.refreshSeconds === s ? 'selected' : ''}>${s} seconds</option>`).join('')}
            </select>
          </div>
          <div class="setting-row">
            <div><div class="setting-label">Adjust for splits &amp; dividends</div><div class="setting-hint">Historical prices adjusted at read time. You can toggle ADJ on the chart too.</div></div>
            <button class="switch ${ctx.state.adjust ? 'is-on' : ''}" id="setAdjust" role="switch" aria-checked="${ctx.state.adjust}" aria-label="Adjust prices"></button>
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
            <div><div class="setting-label">Paper account</div><div class="setting-hint">Each profile keeps its own ledger on this server.</div></div>
            <button class="btn btn-sm" id="setGoPaper">${icon('wallet')} Open</button>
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
            Tradeview is a free, open-data US equities and ETFs terminal: pro charts, a screener,
            paper trading, market breadth, news and price alerts. Built on a FastAPI data spine with a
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
  $('#setGoPaper').addEventListener('click', () => ctx.goto('paper'));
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
