/* TradingView-style trading surface: chart-header Buy/Sell, a docked panel with
   Positions / Orders / History, and position price lines on the chart.

   Everything here talks to the same simulated paper account as the Paper page.
   No order ever reaches a broker. */

import { $, $$, esc, icon, fmtPct, fmtDateTime, signedClass } from './util.js';
import { toast, openModal, confirmDialog } from './ui.js';

const state = {
  ctx: null,
  account: null,
  positions: [],
  orders: [],
  fills: [],
  tab: 'positions',
  collapsed: false,
  busy: false,
  poll: null,
};

const WORKING = ['new', 'accepted', 'partially_filled'];

const money = (value, digits = 2) => {
  if (value == null || Number.isNaN(Number(value))) return '—';
  return Number(value).toLocaleString('en-US', {
    style: 'currency',
    currency: 'USD',
    minimumFractionDigits: digits,
    maximumFractionDigits: digits,
  });
};

const signedMoney = (value) => (value == null ? '—' : `${Number(value) > 0 ? '+' : ''}${money(value)}`);
const qty = (value) => (value == null ? '—' : Number(value).toLocaleString('en-US', { maximumFractionDigits: 6 }));

function statusLabel(status) {
  if (status === 'accepted' || status === 'new') return 'working';
  if (status === 'partially_filled') return 'partial';
  return status;
}

function statusClass(status) {
  if (status === 'filled') return 'up';
  if (status === 'rejected') return 'down';
  if (status === 'canceled' || status === 'expired') return 'muted';
  return 'gold';
}

/* ---------------------------------------------------------------------- mount */
export function initTradePanel(ctx) {
  state.ctx = ctx;
  const dock = $('#tradeDock');
  if (!dock) return;

  $$('#tradeDock .td-tab').forEach((tab) => {
    tab.addEventListener('click', () => {
      state.tab = tab.dataset.tab;
      paintTabs();
      paintBody();
    });
  });

  $('#tdCollapse')?.addEventListener('click', () => {
    state.collapsed = !state.collapsed;
    dock.classList.toggle('is-collapsed', state.collapsed);
    $('#tdCollapse').setAttribute('aria-label', state.collapsed ? 'Expand panel' : 'Collapse panel');
    ctx.getChart?.()?.resize?.();
  });

  document.addEventListener('keydown', (event) => {
    const typing = /INPUT|TEXTAREA|SELECT/.test(document.activeElement?.tagName || '');
    if (typing) return;
    if (event.shiftKey && event.key.toLowerCase() === 'b') openTicket('buy');
    if (event.shiftKey && event.key.toLowerCase() === 's') openTicket('sell');
    if (event.key.toLowerCase() === 'p' && !event.metaKey && !event.ctrlKey) {
      if ($('#tradeDock') && !$('#tradeDock').classList.contains('is-hidden')) {
        state.collapsed = !state.collapsed;
        $('#tradeDock').classList.toggle('is-collapsed', state.collapsed);
        ctx.getChart?.()?.resize?.();
      }
    }
  });

  refreshTradePanel();
  state.poll = setInterval(() => {
    if (!$('#page-chart')?.classList.contains('is-active')) return;
    if (document.hidden) return;
    refreshTradePanel({ quiet: true });
  }, 15000);
}

/* -------------------------------------------------------------------- refresh */
export async function refreshTradePanel({ quiet = false } = {}) {
  const ctx = state.ctx;
  if (!ctx) return;

  let account;
  try {
    account = await ctx.api.paperAccount();
  } catch (error) {
    if (error.status === 404) {
      state.account = null;
      paintNoAccount();
      ctx.getChart?.()?.setPosition?.(null);
      return;
    }
    if (!quiet) console.warn('paper account unavailable', error.message);
    return;
  }

  const [orders, fills] = await Promise.all([
    ctx.api.paperOrders().catch(() => ({ orders: [] })),
    ctx.api.paperFills().catch(() => ({ fills: [] })),
  ]);

  state.account = account;
  state.positions = account.positions || [];
  state.orders = orders.orders || [];
  state.fills = fills.fills || [];

  paintTabs();
  paintSummary();
  paintActions();
  paintBody();
  applyChartPosition();
}

export function applyChartPosition(symbol = state.ctx?.state?.symbol) {
  const chart = state.ctx?.getChart?.();
  if (!chart) return;
  const position = state.positions.find((row) => row.symbol === symbol);
  chart.setPosition?.(
    position
      ? {
        qty: position.qty,
        avgCost: position.avg_cost,
        takeProfit: position.take_profit,
        stopLoss: position.stop_loss,
      }
      : null,
  );
}

/* --------------------------------------------------------------------- paint */
function paintTabs() {
  $$('#tradeDock .td-tab').forEach((tab) => {
    const active = tab.dataset.tab === state.tab;
    tab.classList.toggle('is-active', active);
    tab.setAttribute('aria-selected', String(active));
  });
  const counts = {
    positions: state.positions.length,
    orders: state.orders.filter((row) => WORKING.includes(row.status)).length,
    history: state.fills.length,
  };
  $$('#tradeDock .td-tab').forEach((tab) => {
    const badge = tab.querySelector('.td-count');
    const value = counts[tab.dataset.tab] || 0;
    if (badge) badge.textContent = value ? String(value) : '';
  });
}

function paintSummary() {
  const box = $('#tdSummary');
  if (!box || !state.account) return;
  const a = state.account;
  box.innerHTML = `
    <span class="td-metric"><span>Equity</span><b>${money(a.equity)}</b></span>
    <span class="td-metric"><span>Cash</span><b>${money(a.cash)}</b></span>
    <span class="td-metric"><span>Day</span><b class="${signedClass(a.day_pnl)}">${signedMoney(a.day_pnl)} ${fmtPct(a.day_pnl_pct)}</b></span>
    <span class="td-metric"><span>Unrealized</span><b class="${signedClass(a.unrealized_pnl)}">${signedMoney(a.unrealized_pnl)}</b></span>`;
}

function paintActions() {
  const box = $('#tdActions');
  if (!box || !state.account) return;
  box.innerHTML = `
    <button class="btn btn-sm btn-ghost" id="tdDeposit">${icon('plus')} Add funds</button>
    <button class="btn btn-sm btn-ghost" id="tdWithdraw">Withdraw</button>
    <button class="btn btn-sm btn-ghost" id="tdDashboard">${icon('wallet')} Dashboard</button>`;
  $('#tdDeposit')?.addEventListener('click', () => openFunds('deposit'));
  $('#tdWithdraw')?.addEventListener('click', () => openFunds('withdraw'));
  $('#tdDashboard')?.addEventListener('click', () => state.ctx?.goto?.('paper'));
}

function paintNoAccount() {
  const summary = $('#tdSummary');
  const actions = $('#tdActions');
  const body = $('#tdBody');
  if (summary) summary.innerHTML = '<span class="td-metric"><span>Paper trading</span><b>Not set up</b></span>';
  if (actions) actions.innerHTML = '';
  if (body) {
    body.innerHTML = `
      <div class="td-empty">
        <span>Start a simulated account to trade from this chart. Fills use delayed quotes — no broker, no real money.</span>
        <button class="btn btn-sm btn-gold" id="tdCreate">Start with $100,000</button>
      </div>`;
    $('#tdCreate')?.addEventListener('click', async (event) => {
      event.currentTarget.disabled = true;
      try {
        await state.ctx.api.createPaperAccount(100000);
        toast({ title: 'Paper account created', message: '$100,000 virtual cash', type: 'success' });
        await refreshTradePanel();
      } catch (error) {
        event.currentTarget.disabled = false;
        toast({ title: 'Could not create account', message: error.message, type: 'error' });
      }
    });
  }
}

function paintBody() {
  const body = $('#tdBody');
  if (!body) return;
  if (!state.account) return;
  if (state.tab === 'positions') return paintPositions(body);
  if (state.tab === 'orders') return paintOrders(body);
  return paintHistory(body);
}

function paintPositions(body) {
  if (!state.positions.length) {
    body.innerHTML = `<div class="td-empty">
      <span>No open positions on this account.</span>
      <button class="btn btn-sm btn-buy" id="tdQuickBuy">Buy ${esc(state.ctx.state.symbol || 'a symbol')}</button>
    </div>`;
    $('#tdQuickBuy')?.addEventListener('click', () => openTicket('buy'));
    return;
  }
  body.innerHTML = `
    <table class="tbl td-table">
      <thead><tr>
        <th>Symbol</th><th class="num">Qty</th><th class="num">Avg</th><th class="num">Last</th>
        <th class="num">Value</th><th class="num">Day</th><th class="num">Unrealized</th>
        <th class="num">TP / SL</th><th></th>
      </tr></thead>
      <tbody>
        ${state.positions.map((row) => `
          <tr>
            <td><button class="td-link" data-open="${esc(row.symbol)}">${esc(row.symbol)}</button>
              ${row.stale ? '<span class="stale-note">delayed</span>' : ''}</td>
            <td class="num mono">${qty(row.qty)}</td>
            <td class="num mono">${money(row.avg_cost)}</td>
            <td class="num mono">${money(row.price)}</td>
            <td class="num mono">${money(row.market_value)}</td>
            <td class="num mono ${signedClass(row.day_change)}">${signedMoney(row.day_change)}</td>
            <td class="num mono ${signedClass(row.unrealized_pnl)}">${signedMoney(row.unrealized_pnl)}
              <span class="td-sub">${fmtPct(row.unrealized_pct)}</span></td>
            <td class="num mono td-bracket">
              <span class="up">${row.take_profit ? money(row.take_profit) : '—'}</span>
              <span class="down">${row.stop_loss ? money(row.stop_loss) : '—'}</span>
            </td>
            <td class="num"><button class="btn btn-sm btn-ghost" data-close="${esc(row.symbol)}">Close</button></td>
          </tr>`).join('')}
      </tbody>
    </table>`;

  $$('[data-open]', body).forEach((btn) => {
    btn.addEventListener('click', () => state.ctx.openSymbol(btn.dataset.open));
  });
  $$('[data-close]', body).forEach((btn) => {
    btn.addEventListener('click', async () => {
      const symbol = btn.dataset.close;
      const ok = await confirmDialog({
        title: `Close ${symbol}?`,
        message: 'A market sell for the whole position is submitted at the delayed quote plus modelled slippage. Working take-profit and stop-loss exits are cancelled first.',
        confirmLabel: 'Close position',
        danger: true,
      });
      if (!ok) return;
      btn.disabled = true;
      try {
        const order = await state.ctx.api.closePaperPosition(symbol);
        toast({
          title: order.status === 'filled' ? `Closed ${symbol}` : `Close working for ${symbol}`,
          message: order.status === 'filled' ? `simulated at ${money(order.avg_fill_price)}` : 'fills while the venue is open',
          type: 'success',
        });
        await refreshTradePanel();
      } catch (error) {
        btn.disabled = false;
        toast({ title: 'Close failed', message: error.message, type: 'error' });
      }
    });
  });
}

function paintOrders(body) {
  if (!state.orders.length) {
    body.innerHTML = '<div class="td-empty"><span>No paper orders yet. Buy or sell from the chart header.</span></div>';
    return;
  }
  body.innerHTML = `
    <table class="tbl td-table">
      <thead><tr>
        <th>Time</th><th>Symbol</th><th>Side</th><th>Type</th><th class="num">Qty</th>
        <th class="num">Price</th><th>Status</th><th></th>
      </tr></thead>
      <tbody>
        ${state.orders.slice(0, 40).map((row) => {
    const working = WORKING.includes(row.status);
    return `<tr>
            <td class="mono muted">${esc(fmtDateTime(row.created_at, { month: 'short', day: 'numeric', hour: '2-digit', minute: '2-digit' }))}</td>
            <td><button class="td-link" data-open="${esc(row.symbol)}">${esc(row.symbol)}</button></td>
            <td class="${row.side === 'buy' ? 'up' : 'down'}">${esc(row.side)}</td>
            <td class="muted">${esc(String(row.order_type).replace('_', ' '))}</td>
            <td class="num mono">${qty(row.qty)}</td>
            <td class="num mono">${row.avg_fill_price != null ? money(row.avg_fill_price)
    : row.limit_price != null ? money(row.limit_price)
      : row.stop_price != null ? money(row.stop_price) : '—'}</td>
            <td class="${statusClass(row.status)}" title="${esc(row.reject_reason || '')}">${esc(statusLabel(row.status))}</td>
            <td class="num">${working ? `<button class="btn btn-sm btn-ghost" data-cancel="${row.id}">Cancel</button>` : ''}</td>
          </tr>`;
  }).join('')}
      </tbody>
    </table>`;

  $$('[data-open]', body).forEach((btn) => btn.addEventListener('click', () => state.ctx.openSymbol(btn.dataset.open)));
  $$('[data-cancel]', body).forEach((btn) => {
    btn.addEventListener('click', async () => {
      btn.disabled = true;
      try {
        await state.ctx.api.cancelPaperOrder(Number(btn.dataset.cancel));
        await refreshTradePanel();
      } catch (error) {
        btn.disabled = false;
        toast({ title: 'Cancel failed', message: error.message, type: 'error' });
      }
    });
  });
}

function paintHistory(body) {
  if (!state.fills.length) {
    body.innerHTML = '<div class="td-empty"><span>No fills yet. History appears here once an order executes.</span></div>';
    return;
  }
  body.innerHTML = `
    <table class="tbl td-table">
      <thead><tr>
        <th>Filled</th><th>Symbol</th><th>Side</th><th class="num">Qty</th>
        <th class="num">Price</th><th class="num">Slippage</th><th>Source</th>
      </tr></thead>
      <tbody>
        ${state.fills.slice(0, 60).map((row) => `
          <tr>
            <td class="mono muted">${esc(fmtDateTime(row.filled_at, { month: 'short', day: 'numeric', hour: '2-digit', minute: '2-digit' }))}</td>
            <td><button class="td-link" data-open="${esc(row.symbol)}">${esc(row.symbol)}</button></td>
            <td class="${row.side === 'buy' ? 'up' : 'down'}">${esc(row.side)}</td>
            <td class="num mono">${qty(row.qty)}</td>
            <td class="num mono">${money(row.price)}</td>
            <td class="num mono muted">${row.slippage_bps != null ? `${Number(row.slippage_bps).toFixed(1)} bps` : '—'}</td>
            <td class="muted">${esc(row.quote_source || 'delayed')}</td>
          </tr>`).join('')}
      </tbody>
    </table>`;

  $$('[data-open]', body).forEach((btn) => btn.addEventListener('click', () => state.ctx.openSymbol(btn.dataset.open)));
}

/* --------------------------------------------------------------------- ticket */
export function openTicket(side = 'buy', symbol = state.ctx?.state?.symbol) {
  const ctx = state.ctx;
  if (!ctx) return;
  if (!state.account) {
    toast({ title: 'Paper trading is not set up', message: 'Create the account from the panel below the chart.', type: 'info' });
    return;
  }
  const clean = String(symbol || '').trim().toUpperCase();
  let currentSide = side;
  let quote = ctx.quotes?.get?.(clean)?.price ?? null;
  // During replay the fill must happen at the bar on the chart, not at the
  // delayed quote. The cursor bar is the last one the clock allows.
  const replay = ctx.getReplay?.() || null;
  const replayBar = replay?.active ? ctx.getChart?.()?.data?.at(-1) : null;
  const replayPrice = Number.isFinite(replayBar?.close) ? replayBar.close : null;
  const inReplay = replayPrice != null;

  const { modal, close } = openModal(`
    <div class="modal-head">
      <div>
        <div class="modal-title">Paper <span class="td-side-label">${currentSide}</span> · ${esc(clean)}</div>
        <div class="modal-sub">${inReplay
          ? `Replay fill at ${money(replayPrice)} (the bar under the cursor) · nothing is sent to a broker`
          : 'Simulated fill at the delayed quote ± 5 bps · nothing is sent to a broker'}</div>
      </div>
      <button class="icon-btn sm" data-close aria-label="Close">${icon('x')}</button>
    </div>
    <div class="ticket-grid">
      <div class="seg seg-full" id="tkSide" role="group" aria-label="Side">
        <button data-side="buy" class="${currentSide === 'buy' ? 'is-active' : ''}">Buy</button>
        <button data-side="sell" class="${currentSide === 'sell' ? 'is-active' : ''}">Sell</button>
      </div>
      <div class="ticket-row">
        <div>
          <label class="paper-label" for="tkQty">Quantity</label>
          <input class="field" id="tkQty" type="number" min="0" step="any" placeholder="10" inputmode="decimal">
        </div>
        <div>
          <label class="paper-label" for="tkType">Order type</label>
          <select class="field" id="tkType" ${inReplay ? 'disabled' : ''}>
            <option value="market">Market</option>
            ${inReplay ? '' : `<option value="limit">Limit</option>
            <option value="stop">Stop</option>
            <option value="stop_limit">Stop limit</option>`}
          </select>
        </div>
      </div>
      <div class="ticket-row">
        <div>
          <label class="paper-label" for="tkLimit">Limit price</label>
          <input class="field" id="tkLimit" type="number" min="0" step="0.01" inputmode="decimal" disabled>
        </div>
        <div>
          <label class="paper-label" for="tkStop">Stop price</label>
          <input class="field" id="tkStop" type="number" min="0" step="0.01" inputmode="decimal" disabled>
        </div>
      </div>
      <div class="ticket-row">
        <div>
          <label class="paper-label" for="tkTp">Take profit</label>
          <input class="field" id="tkTp" type="number" min="0" step="0.01" placeholder="${inReplay ? 'live quotes only' : 'optional'}" inputmode="decimal" ${inReplay ? 'disabled' : ''}>
        </div>
        <div>
          <label class="paper-label" for="tkSl">Stop loss</label>
          <input class="field" id="tkSl" type="number" min="0" step="0.01" placeholder="${inReplay ? 'live quotes only' : 'optional'}" inputmode="decimal" ${inReplay ? 'disabled' : ''}>
        </div>
      </div>
      <div class="ticket-row">
        <div>
          <label class="paper-label" for="tkTif">Time in force</label>
          <select class="field" id="tkTif">
            <option value="day">Day</option>
            <option value="gtc">GTC</option>
          </select>
        </div>
        <div class="ticket-avail">
          <span>Cash</span><b>${money(state.account.cash)}</b>
          <span>Position</span><b>${qty(state.positions.find((p) => p.symbol === clean)?.qty || 0)}</b>
        </div>
      </div>
      <div class="paper-estimate" id="tkEstimate">${inReplay
        ? `${esc(clean)} · replay ${money(replayPrice)}`
        : quote ? `${esc(clean)} · last ${money(quote)} (delayed)` : 'Quote loading…'}</div>
      <button class="btn ${currentSide === 'sell' ? 'btn-sell' : 'btn-buy'} btn-block" id="tkSubmit">Submit paper ${currentSide}</button>
      <div class="paper-foot">${inReplay
        ? 'Replay orders are market-only and skip brackets: exits would be judged against the live quote.'
        : 'Brackets attach after the entry fills and share one OCO group — when one exits, the other is cancelled.'}</div>
    </div>`);

  const qtyInput = modal.querySelector('#tkQty');
  const typeInput = modal.querySelector('#tkType');
  const limitInput = modal.querySelector('#tkLimit');
  const stopInput = modal.querySelector('#tkStop');
  const tpInput = modal.querySelector('#tkTp');
  const slInput = modal.querySelector('#tkSl');
  const tifInput = modal.querySelector('#tkTif');
  const submit = modal.querySelector('#tkSubmit');
  const estimate = modal.querySelector('#tkEstimate');
  const sideLabel = modal.querySelector('.td-side-label');

  const syncType = () => {
    const type = typeInput.value;
    limitInput.disabled = !['limit', 'stop_limit'].includes(type);
    stopInput.disabled = !['stop', 'stop_limit'].includes(type);
    paintEstimate();
  };

  const paintEstimate = () => {
    if (inReplay) {
      const size = Number(qtyInput.value || 0);
      const value = size * replayPrice;
      estimate.innerHTML = `${esc(clean)} · replay ${money(replayPrice)}${size
        ? ` · est. ${currentSide === 'buy' ? 'cost' : 'proceeds'} <b>${money(value)}</b>` : ''}`;
      return;
    }
    if (quote == null) return;
    const reference = Number(limitInput.value || stopInput.value || quote);
    const size = Number(qtyInput.value || 0);
    if (!size) {
      estimate.textContent = `${clean} · last ${money(quote)} (delayed)`;
      return;
    }
    const slip = 1 + (currentSide === 'buy' ? 1 : -1) * 0.0005;
    const value = size * reference * slip;
    estimate.innerHTML = `${clean} · last ${money(quote)} (delayed) · est. ${currentSide === 'buy' ? 'cost' : 'proceeds'} <b>${money(value)}</b>`;
  };

  modal.querySelectorAll('#tkSide button').forEach((btn) => {
    btn.addEventListener('click', () => {
      currentSide = btn.dataset.side;
      modal.querySelectorAll('#tkSide button').forEach((other) => other.classList.toggle('is-active', other === btn));
      sideLabel.textContent = currentSide;
      submit.textContent = `Submit paper ${currentSide}`;
      submit.classList.toggle('btn-sell', currentSide === 'sell');
      submit.classList.toggle('btn-buy', currentSide !== 'sell');
      paintEstimate();
    });
  });

  typeInput.addEventListener('change', syncType);
  [qtyInput, limitInput, stopInput].forEach((input) => input.addEventListener('input', paintEstimate));
  syncType();

  if (inReplay && quote == null) {
    // Replay does not need a live quote; the fill price is on the chart.
  } else if (quote == null) {
    // Fill the last price asynchronously; the ticket still works without it.
    ctx.api.quote(clean)
      .then((fresh) => { quote = Number(fresh.price); paintEstimate(); })
      .catch(() => { estimate.textContent = 'No delayed quote for this symbol yet.'; });
  }

  submit.addEventListener('click', async () => {
    const size = Number(qtyInput.value);
    if (!Number.isFinite(size) || size <= 0) {
      toast({ title: 'Enter a quantity', type: 'error' });
      return;
    }
    const payload = { symbol: clean, side: currentSide, order_type: typeInput.value, qty: size, tif: tifInput.value };
    if (['limit', 'stop_limit'].includes(typeInput.value)) payload.limit_price = Number(limitInput.value);
    if (['stop', 'stop_limit'].includes(typeInput.value)) payload.stop_price = Number(stopInput.value);
    if (tpInput.value) payload.take_profit = Number(tpInput.value);
    if (slInput.value) payload.stop_loss = Number(slInput.value);
    if (inReplay) payload.replay_price = replayPrice;

    submit.disabled = true;
    try {
      const order = await ctx.api.submitPaperOrder(payload);
      if (order.status === 'rejected') {
        toast({ title: 'Order rejected', message: order.reject_reason || 'not tradable', type: 'error', timeout: 6500 });
        submit.disabled = false;
        return;
      }
      toast({
        title: order.status === 'filled'
          ? `Filled ${order.side} ${qty(order.filled_qty)} ${order.symbol}`
          : 'Order working',
        message: order.status === 'filled'
          ? `${inReplay ? 'replay fill' : 'simulated'} at ${money(order.avg_fill_price)}`
          : 'fills while the venue is open or in post-market',
        type: 'success',
      });
      close();
      state.tab = 'positions';
      await refreshTradePanel();
    } catch (error) {
      submit.disabled = false;
      toast({ title: 'Order failed', message: error.message, type: 'error' });
    }
  });
}

/* ---------------------------------------------------------------------- funds */
export function openFunds(mode = 'deposit') {
  const ctx = state.ctx;
  if (!ctx || !state.account) return;
  let current = mode;

  const { modal, close } = openModal(`
    <div class="modal-head">
      <div>
        <div class="modal-title">Manage <span id="fdMode">${current}</span></div>
        <div class="modal-sub">Virtual cash only. Withdrawals are capped at settled cash.</div>
      </div>
      <button class="icon-btn sm" data-close aria-label="Close">${icon('x')}</button>
    </div>
    <div class="ticket-grid">
      <div class="seg seg-full" id="fdSide" role="group" aria-label="Funds action">
        <button data-mode="deposit" class="${current === 'deposit' ? 'is-active' : ''}">Deposit</button>
        <button data-mode="withdraw" class="${current === 'withdraw' ? 'is-active' : ''}">Withdraw</button>
      </div>
      <div>
        <label class="paper-label" for="fdAmount">Amount (USD)</label>
        <input class="field" id="fdAmount" type="number" min="0" step="100" value="1000" inputmode="decimal">
      </div>
      <div>
        <label class="paper-label" for="fdNote">Note (optional)</label>
        <input class="field" id="fdNote" maxlength="120" placeholder="monthly top-up">
      </div>
      <div class="ticket-avail">
        <span>Cash</span><b>${money(state.account.cash)}</b>
        <span>Contributed</span><b>${money(state.account.account.starting_cash)}</b>
      </div>
      <button class="btn btn-gold btn-block" id="fdSubmit">Deposit funds</button>
      <div class="paper-foot">Deposits raise contributed capital, so total P&amp;L keeps measuring trading profit rather than the size of the account.</div>
    </div>`);

  const amount = modal.querySelector('#fdAmount');
  const note = modal.querySelector('#fdNote');
  const submit = modal.querySelector('#fdSubmit');
  const label = modal.querySelector('#fdMode');

  modal.querySelectorAll('#fdSide button').forEach((btn) => {
    btn.addEventListener('click', () => {
      current = btn.dataset.mode;
      modal.querySelectorAll('#fdSide button').forEach((other) => other.classList.toggle('is-active', other === btn));
      label.textContent = current;
      submit.textContent = current === 'deposit' ? 'Deposit funds' : 'Withdraw funds';
      submit.classList.toggle('btn-danger', current === 'withdraw');
      submit.classList.toggle('btn-gold', current !== 'withdraw');
    });
  });

  submit.addEventListener('click', async () => {
    const value = Number(amount.value);
    if (!Number.isFinite(value) || value <= 0) {
      toast({ title: 'Enter a positive amount', type: 'error' });
      return;
    }
    submit.disabled = true;
    try {
      await ctx.api.paperFunds(current === 'withdraw' ? -value : value, note.value || undefined);
      toast({ title: current === 'withdraw' ? 'Funds withdrawn' : 'Funds added', message: money(value), type: 'success' });
      close();
      await refreshTradePanel();
    } catch (error) {
      submit.disabled = false;
      toast({ title: 'Funds update failed', message: error.message, type: 'error' });
    }
  });
}
