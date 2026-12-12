/* Paper trading — a simulated account over delayed quotes, own dashboard. */

import { $, $$, esc, icon, fmtPct, fmtDateTime, signedClass } from './util.js';
import { toast, confirmDialog, openModal } from './ui.js';

const WINDOWS = [
  ['1m', '1M'],
  ['3m', '3M'],
  ['1y', '1Y'],
  ['all', 'All'],
];

const STATUS_LABEL = {
  new: 'accepted',
  accepted: 'working',
  partially_filled: 'partial',
  filled: 'filled',
  canceled: 'canceled',
  rejected: 'rejected',
  expired: 'expired',
};

const state = {
  window: '1m',
  account: null,
  orders: [],
  fills: [],
  flows: [],
  performance: null,
  quote: null,
  poll: null,
};

const money = (value, digits = 2) => {
  if (value == null || Number.isNaN(Number(value))) return '—';
  return Number(value).toLocaleString('en-US', {
    style: 'currency',
    currency: 'USD',
    minimumFractionDigits: digits,
    maximumFractionDigits: digits,
  });
};

const qty = (value) => {
  if (value == null) return '—';
  const n = Number(value);
  return n.toLocaleString('en-US', { maximumFractionDigits: 6 });
};

const signedMoney = (value) => `${Number(value) > 0 ? '+' : ''}${money(value)}`;

function stopPolling() {
  if (state.poll) {
    clearInterval(state.poll);
    state.poll = null;
  }
}

function statusClass(status) {
  if (status === 'filled') return 'up';
  if (status === 'rejected') return 'down';
  if (status === 'canceled' || status === 'expired') return 'muted';
  return 'gold';
}

/* ---------------------------------------------------------------- onboarding */
function renderOnboarding(el, ctx) {
  el.innerHTML = `
    <div class="page-head">
      <div>
        <div class="page-title">Paper <span>trading</span></div>
        <div class="page-sub">Simulated fills on delayed quotes · no brokerage, no real orders</div>
      </div>
    </div>
    <div class="card" style="max-width:560px">
      <div class="card-head"><div class="card-title">Create your account</div></div>
      <div class="card-body">
        <p class="muted" style="font-size:12px;line-height:1.6;margin:0 0 14px">
          The account lives in your local <span class="mono">data/state.db</span> next to your
          watchlists. Starting cash is virtual; resetting the account never touches watchlists.
        </p>
        <label class="paper-label" for="pcCash">Starting cash (USD)</label>
        <div style="display:flex;gap:8px;margin-bottom:14px">
          <input class="field" id="pcCash" type="number" min="100" step="100" value="100000" inputmode="decimal">
          <button class="btn btn-sm" data-cash="10000">10k</button>
          <button class="btn btn-sm" data-cash="100000">100k</button>
          <button class="btn btn-sm" data-cash="1000000">1M</button>
        </div>
        <button class="btn btn-gold" id="pcCreate">${icon('plus')} Create paper account</button>
      </div>
    </div>`;

  $$('[data-cash]', el).forEach((btn) => {
    btn.addEventListener('click', () => { $('#pcCash', el).value = btn.dataset.cash; });
  });
  $('#pcCreate', el).addEventListener('click', async (event) => {
    const button = event.currentTarget;
    const cash = Number($('#pcCash', el).value);
    if (!Number.isFinite(cash) || cash <= 0) {
      toast({ title: 'Starting cash must be positive', type: 'error' });
      return;
    }
    button.disabled = true;
    try {
      await ctx.api.createPaperAccount(cash);
      toast({ title: 'Paper account created', message: `${money(cash)} virtual cash`, type: 'success' });
      renderPaper(el, ctx);
    } catch (err) {
      button.disabled = false;
      toast({ title: 'Could not create account', message: err.message, type: 'error' });
    }
  });
}

/* ------------------------------------------------------------------- dashboard */
export async function renderPaper(el, ctx) {
  stopPolling();
  state.quote = null;
  el.innerHTML = `<div class="empty"><span class="spinner"></span><span>Loading paper account…</span></div>`;

  try {
    state.account = await ctx.api.paperAccount();
  } catch (err) {
    if (!el.isConnected) return;
    if (err.status === 404) {
      renderOnboarding(el, ctx);
      return;
    }
    el.innerHTML = `<div class="empty">${icon('info')}<span>${esc(err.message)}</span>
      <button class="btn btn-sm" id="ppRetry">Retry</button></div>`;
    $('#ppRetry', el)?.addEventListener('click', () => renderPaper(el, ctx));
    return;
  }
  if (!el.isConnected) return;

  const [orders, includes, performance, funds] = await Promise.all([
    ctx.api.paperOrders().catch(() => ({ orders: [] })),
    ctx.api.paperFills().catch(() => ({ fills: [] })),
    ctx.api.paperPerformance(state.window).catch(() => null),
    ctx.api.paperCashFlows().catch(() => ({ flows: [] })),
  ]);
  if (!el.isConnected) return;
  state.orders = orders.orders || [];
  state.fills = includes.fills || [];
  state.flows = funds.flows || [];
  state.performance = performance;

  el.innerHTML = `
    <div class="page-head">
      <div>
        <div class="page-title">Paper <span>trading</span></div>
        <div class="page-sub">
          <span class="badge-sim">SIMULATED</span>
          fills use delayed quotes + modelled slippage · account started
          ${esc(fmtDateTime(state.account.account.created_at))}
        </div>
      </div>
      <div class="page-actions">
        <button class="btn btn-sm" id="ppRefresh">${icon('refresh')} Refresh</button>
        <button class="btn btn-sm btn-danger" id="ppReset">Reset</button>
      </div>
    </div>
    <div class="paper-stats" id="ppStats">${statsMarkup(state.account)}</div>
    <div class="paper-grid">
      <div class="paper-stack">
        <div class="card">
          <div class="card-head">
            <div class="card-title">Equity</div>
            <div class="seg" id="ppWindows" role="tablist" aria-label="Performance range">
              ${WINDOWS.map(([value, label]) => `<button role="tab" data-window="${value}" class="${value === state.window ? 'is-active' : ''}" aria-selected="${value === state.window}">${label}</button>`).join('')}
            </div>
          </div>
          <div class="card-body">
            <canvas class="paper-curve" id="ppCurve" aria-label="Equity curve"></canvas>
          </div>
        </div>
        <div class="card">
          <div class="card-head"><div class="card-title">Positions</div><div class="muted" id="ppPosMeta"></div></div>
          <div class="card-body" style="padding:0 8px 8px"><div id="ppPositions"></div></div>
        </div>
        <div class="card">
          <div class="card-head"><div class="card-title">Orders</div><div class="muted" id="ppOrderMeta"></div></div>
          <div class="card-body" style="padding:0 8px 8px"><div id="ppOrders"></div></div>
        </div>
        <div class="card">
          <div class="card-head"><div class="card-title">History</div><div class="muted" id="ppFillMeta"></div></div>
          <div class="card-body" style="padding:0 8px 8px"><div id="ppFills"></div></div>
        </div>
      </div>
      <div class="paper-stack">
        <div class="card">
          <div class="card-head"><div class="card-title">Order ticket</div></div>
          <div class="card-body">
            <div class="paper-ticket">
              <div class="paper-row2">
                <div>
                  <label class="paper-label" for="ptSymbol">Symbol</label>
                  <input class="field" id="ptSymbol" placeholder="AAPL" autocomplete="off" spellcheck="false">
                </div>
                <div>
                  <label class="paper-label" for="ptQty">Quantity</label>
                  <input class="field" id="ptQty" type="number" min="0" step="any" placeholder="10" inputmode="decimal">
                </div>
              </div>
              <div class="seg seg-full" id="ptSide" role="group" aria-label="Side">
                <button data-side="buy" class="is-active">Buy</button>
                <button data-side="sell">Sell</button>
              </div>
              <div class="paper-row2">
                <div>
                  <label class="paper-label" for="ptType">Order type</label>
                  <select class="field" id="ptType">
                    <option value="market">Market</option>
                    <option value="limit">Limit</option>
                    <option value="stop">Stop</option>
                    <option value="stop_limit">Stop limit</option>
                  </select>
                </div>
                <div>
                  <label class="paper-label" for="ptTif">Time in force</label>
                  <select class="field" id="ptTif">
                    <option value="day">Day</option>
                    <option value="gtc">GTC</option>
                  </select>
                </div>
              </div>
              <div class="paper-row2">
                <div id="ptLimitWrap" hidden>
                  <label class="paper-label" for="ptLimit">Limit price</label>
                  <input class="field" id="ptLimit" type="number" min="0" step="0.01" inputmode="decimal">
                </div>
                <div id="ptStopWrap" hidden>
                  <label class="paper-label" for="ptStop">Stop price</label>
                  <input class="field" id="ptStop" type="number" min="0" step="0.01" inputmode="decimal">
                </div>
              </div>
              <div id="ptNotionalWrap">
                <label class="paper-label" for="ptNotional">or notional (USD, market buys)</label>
                <input class="field" id="ptNotional" type="number" min="0" step="1" placeholder="optional" inputmode="decimal">
              </div>
              <div class="paper-row2" id="ptBracketWrap">
                <div>
                  <label class="paper-label" for="ptTp">Take profit</label>
                  <input class="field" id="ptTp" type="number" min="0" step="0.01" placeholder="optional" inputmode="decimal">
                </div>
                <div>
                  <label class="paper-label" for="ptSl">Stop loss</label>
                  <input class="field" id="ptSl" type="number" min="0" step="0.01" placeholder="optional" inputmode="decimal">
                </div>
              </div>
              <div class="paper-estimate" id="ptEstimate">Enter a symbol to see the last price.</div>
              <button class="btn btn-gold" id="ptSubmit">Submit paper order</button>
              <div class="paper-foot">Fills are simulated at the delayed quote ± 5 bps, and only while the venue is open or in post-market. Nothing is sent to a broker.</div>
            </div>
          </div>
        </div>
        <div class="card">
          <div class="card-head"><div class="card-title">Funds</div>
            <div style="display:flex;gap:6px">
              <button class="btn btn-sm btn-ghost" id="ppDeposit">${icon('plus')} Deposit</button>
              <button class="btn btn-sm btn-ghost" id="ppWithdraw">Withdraw</button>
            </div>
          </div>
          <div class="card-body" id="ppFunds"></div>
        </div>
        <div class="card">
          <div class="card-head"><div class="card-title">Statistics</div></div>
          <div class="card-body" id="ppStatsBlock"></div>
        </div>
      </div>
    </div>`;

  $('#ppStats', el).innerHTML = statsMarkup(state.account);
  paintPositions(el, ctx);
  paintOrders(el, ctx);
  paintHistory(el);
  paintFunds(el);
  paintPerformance(el);
  drawCurve($('#ppCurve', el), state.performance);

  $('#ppDeposit', el).addEventListener('click', () => openFundsDialog(el, ctx, 'deposit'));
  $('#ppWithdraw', el).addEventListener('click', () => openFundsDialog(el, ctx, 'withdraw'));
  $('#ppRefresh', el).addEventListener('click', () => refresh(el, ctx));
  $('#ppReset', el).addEventListener('click', async () => {
    const ok = await confirmDialog({
      title: 'Reset paper account?',
      message: 'This deletes every paper order, fill and snapshot. Watchlists and charts are untouched.',
      confirmLabel: 'Reset account',
      danger: true,
    });
    if (!ok) return;
    try {
      await ctx.api.resetPaperAccount();
      toast({ title: 'Paper account reset', type: 'success' });
      renderPaper(el, ctx);
    } catch (err) {
      toast({ title: 'Reset failed', message: err.message, type: 'error' });
    }
  });

  $$('#ppWindows button', el).forEach((btn) => {
    btn.addEventListener('click', async () => {
      state.window = btn.dataset.window;
      $$('#ppWindows button', el).forEach((other) => {
        other.classList.toggle('is-active', other === btn);
        other.setAttribute('aria-selected', String(other === btn));
      });
      state.performance = await ctx.api
        .paperPerformance(state.window)
        .catch(() => state.performance);
      if (!el.isConnected) return;
      paintPerformance(el);
      drawCurve($('#ppCurve', el), state.performance);
    });
  });

  bindTicket(el, ctx);
  window.addEventListener('resize', () => drawCurve($('#ppCurve', el), state.performance), { once: true });

  // Fills reconcile on read, so a slow poll is enough to keep the account fresh.
  state.poll = setInterval(() => {
    if (!el.isConnected) { stopPolling(); return; }
    refresh(el, ctx);
  }, 12000);
}

async function refresh(el, ctx) {
  try {
    const [account, orders, fills, performance, funds] = await Promise.all([
      ctx.api.paperAccount(),
      ctx.api.paperOrders(),
      ctx.api.paperFills(),
      ctx.api.paperPerformance(state.window),
      ctx.api.paperCashFlows(),
    ]);
    if (!el.isConnected) return;
    state.account = account;
    state.orders = orders.orders || [];
    state.fills = fills.fills || [];
    state.flows = funds.flows || [];
    state.performance = performance;
    $('#ppStats', el).innerHTML = statsMarkup(account);
    paintPositions(el, ctx);
    paintOrders(el, ctx);
    paintHistory(el);
    paintFunds(el);
    paintPerformance(el);
    drawCurve($('#ppCurve', el), performance);
  } catch {
    // A transient quote failure should not wipe the dashboard.
  }
}

/* --------------------------------------------------------------------- pieces */
function statsMarkup(account) {
  const day = account.day_pnl;
  const total = account.total_pnl;
  return `
    ${statCard('Equity', money(account.equity), `${signedMoney(total)} total`, signedClass(total))}
    ${statCard('Cash', money(account.cash), 'available to trade')}
    ${statCard('Buying power', money(account.buying_power), 'no margin, ever')}
    ${statCard('Day P&L', signedMoney(day), fmtPct(account.day_pnl_pct), signedClass(day))}
    ${statCard('Unrealized', signedMoney(account.unrealized_pnl), 'open positions', signedClass(account.unrealized_pnl))}
    ${statCard('Realized', signedMoney(account.realized_pnl), 'closed trades', signedClass(account.realized_pnl))}`;
}

function statCard(label, value, sub, cls = 'muted') {
  return `<div class="stat-card">
    <div class="stat-label">${esc(label)}</div>
    <div class="stat-value">${esc(value)}</div>
    <div class="stat-sub ${cls}">${esc(sub)}</div>
  </div>`;
}

function paintPositions(el, ctx) {
  const box = $('#ppPositions', el);
  const rows = state.account.positions || [];
  $('#ppPosMeta', el).textContent = rows.length
    ? `${rows.length} open · marked with delayed quotes`
    : '';
  if (!rows.length) {
    box.innerHTML = `<div class="empty" style="padding:22px 10px">${icon('info')}<span>No open positions. Buy something from the ticket on the right, or start from the screener.</span></div>`;
    return;
  }
  box.innerHTML = `
    <div class="tbl-wrap" style="max-height:none">
      <table class="tbl">
        <thead><tr><th>Symbol</th><th class="num">Qty</th><th class="num">Avg</th><th class="num">Last</th><th class="num">Value</th><th class="num">Day</th><th class="num">Unreal.</th><th class="num">TP / SL</th><th class="num" title="Portfolio weight">Wt</th><th></th></tr></thead>
        <tbody>
          ${rows.map((row) => `
            <tr data-symbol="${esc(row.symbol)}">
              <td><span class="sym">${esc(row.symbol)}</span>${row.stale ? '<span class="stale-note"> delayed</span>' : ''}</td>
              <td class="num mono">${qty(row.qty)}</td>
              <td class="num mono">${money(row.avg_cost, 2)}</td>
              <td class="num mono">${money(row.price, 2)}</td>
              <td class="num mono">${money(row.market_value)}</td>
              <td class="num mono ${signedClass(row.day_change)}">${signedMoney(row.day_change)}</td>
              <td class="num mono ${signedClass(row.unrealized_pnl)}">${signedMoney(row.unrealized_pnl)}</td>
              <td class="num mono td-bracket">
                <span class="up">${row.take_profit ? money(row.take_profit) : '—'}</span>
                <span class="down">${row.stop_loss ? money(row.stop_loss) : '—'}</span>
              </td>
              <td class="num mono muted">${row.weight.toFixed(1)}%</td>
              <td class="num"><button class="btn btn-sm btn-ghost" data-close-pos="${esc(row.symbol)}">Close</button></td>
            </tr>`).join('')}
        </tbody>
      </table>
    </div>`;
  $$('tr[data-symbol]', box).forEach((tr) => {
    tr.addEventListener('click', (event) => {
      if (event.target.closest('[data-close-pos]')) return;
      const input = $('#ptSymbol', el);
      input.value = tr.dataset.symbol;
      input.dispatchEvent(new Event('input'));
      input.focus();
    });
  });
  $$('[data-close-pos]', box).forEach((btn) => {
    btn.addEventListener('click', async (event) => {
      event.stopPropagation();
      const symbol = btn.dataset.closePos;
      const ok = await confirmDialog({
        title: `Close ${symbol}?`,
        message: 'A market sell for the whole position is submitted at the delayed quote. Working take-profit and stop-loss exits are cancelled first.',
        confirmLabel: 'Close position',
        danger: true,
      });
      if (!ok) return;
      btn.disabled = true;
      try {
        const order = await ctx.api.closePaperPosition(symbol);
        toast({
          title: order.status === 'filled' ? `Closed ${symbol}` : `Close working for ${symbol}`,
          message: order.status === 'filled' ? `simulated at ${money(order.avg_fill_price)}` : 'fills while the venue is open',
          type: 'success',
        });
        await refresh(el, ctx);
      } catch (err) {
        btn.disabled = false;
        toast({ title: 'Close failed', message: err.message, type: 'error' });
      }
    });
  });
}

function paintHistory(el) {
  const box = $('#ppFills', el);
  const rows = state.fills || [];
  $('#ppFillMeta', el).textContent = rows.length ? `${rows.length} fill${rows.length === 1 ? '' : 's'}` : '';
  if (!rows.length) {
    box.innerHTML = `<div class="empty" style="padding:22px 10px">${icon('info')}<span>No fills yet. Executed orders appear here with their price and slippage.</span></div>`;
    return;
  }
  box.innerHTML = `
    <div class="tbl-wrap" style="max-height:none">
      <table class="tbl">
        <thead><tr><th>Filled</th><th>Symbol</th><th>Side</th><th class="num">Qty</th><th class="num">Price</th><th class="num">Slip</th><th>Source</th></tr></thead>
        <tbody>
          ${rows.slice(0, 40).map((row) => `
            <tr>
              <td class="mono muted">${esc(fmtDateTime(row.filled_at, { month: 'short', day: 'numeric', hour: '2-digit', minute: '2-digit' }))}</td>
              <td><span class="sym">${esc(row.symbol)}</span></td>
              <td class="${row.side === 'buy' ? 'up' : 'down'}">${esc(row.side)}</td>
              <td class="num mono">${qty(row.qty)}</td>
              <td class="num mono">${money(row.price)}</td>
              <td class="num mono muted">${row.slippage_bps != null ? `${Number(row.slippage_bps).toFixed(1)} bps` : '—'}</td>
              <td class="muted">${esc(row.quote_source || 'delayed')}</td>
            </tr>`).join('')}
        </tbody>
      </table>
    </div>`;
}

function paintFunds(el) {
  const box = $('#ppFunds', el);
  if (!box) return;
  const account = state.account;
  const flows = state.flows || [];
  box.innerHTML = `
    <div class="paper-kv" style="margin-bottom:10px">
      <div><span>Cash</span><b>${money(account.cash)}</b></div>
      <div><span>Contributed</span><b>${money(account.account.starting_cash)}</b></div>
      <div><span>Total P&amp;L</span><b class="${signedClass(account.total_pnl)}">${signedMoney(account.total_pnl)}</b></div>
      <div><span>Return</span><b class="${signedClass(account.total_return_pct)}">${fmtPct(account.total_return_pct)}</b></div>
    </div>
    ${flows.length ? `<div class="paper-flows">${flows.slice(0, 6).map((flow) => `
      <div><span>${esc(fmtDateTime(flow.at, { month: 'short', day: 'numeric' }))}</span>
        <b class="${flow.amount > 0 ? 'up' : 'down'}">${signedMoney(flow.amount)}</b>
        <em>${esc(flow.note || (flow.amount > 0 ? 'deposit' : 'withdrawal'))}</em></div>`).join('')}</div>`
    : '<div class="paper-foot">No deposits or withdrawals yet. Contributed capital is what total P&amp;L is measured against.</div>'}`;
}

function openFundsDialog(el, ctx, mode = 'deposit') {
  let current = mode;
  const { modal, close } = openModal(`
    <div class="modal-head">
      <div>
        <div class="modal-title">Manage <span id="pfMode">${esc(current)}</span></div>
        <div class="modal-sub">Virtual cash only. Withdrawals are capped at settled cash.</div>
      </div>
      <button class="icon-btn sm" data-close aria-label="Close">${icon('x')}</button>
    </div>
    <div class="ticket-grid">
      <div class="seg seg-full" id="pfSide" role="group" aria-label="Funds action">
        <button data-mode="deposit" class="${current === 'deposit' ? 'is-active' : ''}">Deposit</button>
        <button data-mode="withdraw" class="${current === 'withdraw' ? 'is-active' : ''}">Withdraw</button>
      </div>
      <div>
        <label class="paper-label" for="pfAmount">Amount (USD)</label>
        <input class="field" id="pfAmount" type="number" min="0" step="100" value="1000" inputmode="decimal">
      </div>
      <div>
        <label class="paper-label" for="pfNote">Note (optional)</label>
        <input class="field" id="pfNote" maxlength="120" placeholder="monthly top-up">
      </div>
      <div class="ticket-avail">
        <span>Cash</span><b>${money(state.account.cash)}</b>
        <span>Contributed</span><b>${money(state.account.account.starting_cash)}</b>
      </div>
      <button class="btn btn-gold btn-block" id="pfSubmit">Deposit funds</button>
    </div>`);

  const amount = modal.querySelector('#pfAmount');
  const note = modal.querySelector('#pfNote');
  const submit = modal.querySelector('#pfSubmit');
  const label = modal.querySelector('#pfMode');

  modal.querySelectorAll('#pfSide button').forEach((btn) => {
    btn.addEventListener('click', () => {
      current = btn.dataset.mode;
      modal.querySelectorAll('#pfSide button').forEach((other) => other.classList.toggle('is-active', other === btn));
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
      close();
      toast({ title: current === 'withdraw' ? 'Funds withdrawn' : 'Funds added', message: money(value), type: 'success' });
      await refresh(el, ctx);
    } catch (err) {
      submit.disabled = false;
      toast({ title: 'Funds update failed', message: err.message, type: 'error' });
    }
  });
}

function paintOrders(el, ctx) {
  const box = $('#ppOrders', el);
  const rows = state.orders || [];
  const working = rows.filter((row) => ['new', 'accepted', 'partially_filled'].includes(row.status));
  $('#ppOrderMeta', el).textContent = working.length ? `${working.length} working` : '';
  if (!rows.length) {
    box.innerHTML = `<div class="empty" style="padding:22px 10px">${icon('info')}<span>No orders yet.</span></div>`;
    return;
  }
  box.innerHTML = `
    <div class="tbl-wrap" style="max-height:none">
      <table class="tbl">
        <thead><tr><th>Time</th><th>Symbol</th><th>Side</th><th>Type</th><th class="num">Qty</th><th class="num">Price</th><th>Status</th><th></th></tr></thead>
        <tbody>
          ${rows.slice(0, 25).map((row) => {
            const isWorking = ['new', 'accepted', 'partially_filled'].includes(row.status);
            const label = STATUS_LABEL[row.status] || row.status;
            return `<tr data-order="${row.id}">
              <td class="mono muted">${esc(fmtDateTime(row.created_at, { month: 'short', day: 'numeric', hour: '2-digit', minute: '2-digit' }))}</td>
              <td><span class="sym">${esc(row.symbol)}</span></td>
              <td class="${row.side === 'buy' ? 'up' : 'down'}">${esc(row.side)}</td>
              <td class="muted">${esc(String(row.order_type).replace('_', ' '))}</td>
              <td class="num mono">${qty(row.qty)}</td>
              <td class="num mono">${row.avg_fill_price != null ? money(row.avg_fill_price) : (row.limit_price != null ? money(row.limit_price) : '—')}</td>
              <td class="${statusClass(row.status)}">${esc(label)}${row.reject_reason ? `<span class="nm" title="${esc(row.reject_reason)}">${esc(row.reject_reason)}</span>` : ''}</td>
              <td class="num">${isWorking ? `<button class="btn btn-sm btn-ghost" data-cancel="${row.id}">Cancel</button>` : ''}</td>
            </tr>`;
          }).join('')}
        </tbody>
      </table>
    </div>`;
  $$('[data-cancel]', box).forEach((btn) => {
    btn.addEventListener('click', async (event) => {
      event.stopPropagation();
      btn.disabled = true;
      try {
        await ctx.api.cancelPaperOrder(Number(btn.dataset.cancel));
        await refresh(el, ctx);
      } catch (err) {
        btn.disabled = false;
        toast({ title: 'Cancel failed', message: err.message, type: 'error' });
      }
    });
  });
}

function paintPerformance(el) {
  const box = $('#ppStatsBlock', el);
  const payload = state.performance;
  if (!payload) {
    box.innerHTML = '<div class="muted" style="font-size:12px">No performance data yet.</div>';
    return;
  }
  const stats = payload.stats;
  const rows = [
    ['Closed trades', String(stats.closed_trades)],
    ['Win rate', stats.win_rate == null ? '—' : `${stats.win_rate}%`],
    ['Profit factor', stats.profit_factor == null ? '—' : stats.profit_factor.toFixed(2)],
    ['Avg win', money(stats.avg_win)],
    ['Avg loss', money(stats.avg_loss)],
    ['Max drawdown', `${stats.max_drawdown_pct}%`],
    ['Best trade', signedMoney(stats.best_trade)],
    ['Worst trade', signedMoney(stats.worst_trade)],
  ];
  box.innerHTML = `
    <div class="paper-kv">${rows.map(([label, value]) => `<div><span>${esc(label)}</span><b>${esc(value)}</b></div>`).join('')}</div>
    ${stats.enough_history ? '' : `<div class="paper-foot">Statistics need at least 10 closed trades before they mean anything.</div>`}`;
}

/* ---------------------------------------------------------------------- chart */
function drawCurve(canvas, payload) {
  if (!canvas || !canvas.isConnected) return;
  const points = payload?.points || [];
  const rect = canvas.getBoundingClientRect();
  const dpr = window.devicePixelRatio || 1;
  const width = Math.max(240, Math.floor(rect.width));
  const height = Math.max(120, Math.floor(rect.height || 180));
  canvas.width = width * dpr;
  canvas.height = height * dpr;
  const ctx = canvas.getContext('2d');
  ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
  ctx.clearRect(0, 0, width, height);

  const pad = { left: 54, right: 10, top: 12, bottom: 20 };
  const plotW = width - pad.left - pad.right;
  const plotH = height - pad.top - pad.bottom;

  ctx.font = '10px ui-monospace, monospace';
  ctx.fillStyle = 'rgba(141,153,143,0.75)';

  if (!points.length) {
    ctx.textAlign = 'center';
    ctx.fillText('No equity history yet — place a trade or refresh tomorrow.', width / 2, height / 2);
    return;
  }

  const values = points.map((point) => point.equity);
  let min = Math.min(...values);
  let max = Math.max(...values);
  const starting = payload?.stats?.starting_cash;
  if (starting) {
    min = Math.min(min, starting);
    max = Math.max(max, starting);
  }
  if (max - min < Math.max(1, max * 0.001)) {
    min -= 1;
    max += 1;
  }
  const span = max - min;
  const x = (index) => pad.left + (points.length === 1 ? plotW / 2 : (index / (points.length - 1)) * plotW);
  const y = (value) => pad.top + (1 - (value - min) / span) * plotH;

  // Grid + axis labels.
  ctx.textAlign = 'right';
  for (let step = 0; step <= 3; step += 1) {
    const value = min + (span * step) / 3;
    const gy = y(value);
    ctx.strokeStyle = 'rgba(255,255,255,0.05)';
    ctx.beginPath();
    ctx.moveTo(pad.left, gy);
    ctx.lineTo(width - pad.right, gy);
    ctx.stroke();
    ctx.fillStyle = 'rgba(141,153,143,0.75)';
    ctx.fillText(money(value, 0), pad.left - 6, gy + 3);
  }

  if (starting) {
    ctx.strokeStyle = 'rgba(216,178,90,0.28)';
    ctx.setLineDash([3, 4]);
    ctx.beginPath();
    ctx.moveTo(pad.left, y(starting));
    ctx.lineTo(width - pad.right, y(starting));
    ctx.stroke();
    ctx.setLineDash([]);
  }

  const gain = values[values.length - 1] >= (starting ?? values[0]);
  const stroke = gain ? '#4ec38a' : '#e2695f';

  if (points.length > 1) {
    const gradient = ctx.createLinearGradient(0, pad.top, 0, pad.top + plotH);
    gradient.addColorStop(0, gain ? 'rgba(78,195,138,0.22)' : 'rgba(226,105,95,0.22)');
    gradient.addColorStop(1, 'rgba(0,0,0,0)');
    ctx.beginPath();
    points.forEach((point, index) => {
      const px = x(index);
      const py = y(point.equity);
      if (index === 0) ctx.moveTo(px, py);
      else ctx.lineTo(px, py);
    });
    ctx.lineTo(width - pad.right, pad.top + plotH);
    ctx.lineTo(pad.left, pad.top + plotH);
    ctx.closePath();
    ctx.fillStyle = gradient;
    ctx.fill();
  }

  ctx.beginPath();
  points.forEach((point, index) => {
    const px = x(index);
    const py = y(point.equity);
    if (index === 0) ctx.moveTo(px, py);
    else ctx.lineTo(px, py);
  });
  ctx.strokeStyle = stroke;
  ctx.lineWidth = 1.6;
  ctx.stroke();

  const lastX = x(points.length - 1);
  const lastY = y(values[values.length - 1]);
  ctx.beginPath();
  ctx.arc(lastX, lastY, 3, 0, Math.PI * 2);
  ctx.fillStyle = stroke;
  ctx.fill();

  ctx.textAlign = 'left';
  ctx.fillStyle = 'rgba(141,153,143,0.75)';
  ctx.fillText(points[0].date, pad.left, height - 5);
  ctx.textAlign = 'right';
  ctx.fillText(points[points.length - 1].date, width - pad.right, height - 5);
}

/* -------------------------------------------------------------------- ticket */
function bindTicket(el, ctx) {
  const symbolInput = $('#ptSymbol', el);
  const qtyInput = $('#ptQty', el);
  const notionalInput = $('#ptNotional', el);
  const typeInput = $('#ptType', el);
  const tifInput = $('#ptTif', el);
  const limitInput = $('#ptLimit', el);
  const stopInput = $('#ptStop', el);
  const tpInput = $('#ptTp', el);
  const slInput = $('#ptSl', el);
  const submit = $('#ptSubmit', el);
  let side = 'buy';
  let quoteTimer = null;

  const syncFields = () => {
    const type = typeInput.value;
    $('#ptLimitWrap', el).hidden = !['limit', 'stop_limit'].includes(type);
    $('#ptStopWrap', el).hidden = !['stop', 'stop_limit'].includes(type);
    $('#ptNotionalWrap', el).hidden = !(side === 'buy' && type === 'market');
    if (side === 'buy' && type === 'market') $('#ptNotionalWrap', el).hidden = false;
    $('#ptBracketWrap', el).hidden = side !== 'buy';
    submit.classList.toggle('btn-danger', side === 'sell');
    submit.classList.toggle('btn-gold', side !== 'sell');
    paintEstimate();
  };

  const paintEstimate = () => {
    const price = state.quote;
    const box = $('#ptEstimate', el);
    if (!price) {
      box.textContent = 'Enter a symbol to see the last price.';
      return;
    }
    const reference = Number(limitInput.value || stopInput.value || price);
    const size = Number(qtyInput.value || (notionalInput.value ? Number(notionalInput.value) / price : 0));
    if (!size) {
      box.innerHTML = `${esc(symbolInput.value.toUpperCase())} · last ${money(price)} (delayed)`;
      return;
    }
    const slip = 1 + (side === 'buy' ? 1 : -1) * 0.0005;
    const value = size * reference * slip;
    box.innerHTML = `${esc(symbolInput.value.toUpperCase())} · last ${money(price)} (delayed) · est. ${side === 'buy' ? 'cost' : 'proceeds'} ${money(value)}`;
  };

  const loadQuote = () => {
    clearTimeout(quoteTimer);
    const symbol = symbolInput.value.trim().toUpperCase();
    state.quote = null;
    if (!symbol) { paintEstimate(); return; }
    quoteTimer = setTimeout(async () => {
      try {
        const quote = await ctx.api.quote(symbol);
        if (symbolInput.value.trim().toUpperCase() !== symbol) return;
        state.quote = Number(quote.price);
      } catch {
        state.quote = null;
      }
      paintEstimate();
    }, 320);
  };

  symbolInput.addEventListener('input', loadQuote);
  qtyInput.addEventListener('input', paintEstimate);
  notionalInput.addEventListener('input', paintEstimate);
  limitInput.addEventListener('input', paintEstimate);
  stopInput.addEventListener('input', paintEstimate);
  typeInput.addEventListener('change', syncFields);
  tifInput.addEventListener('change', syncFields);

  $$('#ptSide button', el).forEach((btn) => {
    btn.addEventListener('click', () => {
      side = btn.dataset.side;
      $$('#ptSide button', el).forEach((other) => other.classList.toggle('is-active', other === btn));
      syncFields();
    });
  });

  submit.addEventListener('click', async () => {
    const symbol = symbolInput.value.trim().toUpperCase();
    if (!symbol) {
      toast({ title: 'Pick a symbol first', type: 'error' });
      return;
    }
    const payload = {
      symbol,
      side,
      order_type: typeInput.value,
      tif: tifInput.value,
    };
    const size = Number(qtyInput.value);
    const notional = Number(notionalInput.value);
    if (qtyInput.value && Number.isFinite(size) && size > 0) payload.qty = size;
    else if (side === 'buy' && typeInput.value === 'market' && Number.isFinite(notional) && notional > 0) payload.notional = notional;
    if (['limit', 'stop_limit'].includes(typeInput.value)) payload.limit_price = Number(limitInput.value);
    if (['stop', 'stop_limit'].includes(typeInput.value)) payload.stop_price = Number(stopInput.value);
    if (side === 'buy' && tpInput.value) payload.take_profit = Number(tpInput.value);
    if (side === 'buy' && slInput.value) payload.stop_loss = Number(slInput.value);

    if (!payload.qty && !payload.notional) {
      toast({ title: 'Enter a quantity or notional', type: 'error' });
      return;
    }

    submit.disabled = true;
    try {
      const order = await ctx.api.submitPaperOrder(payload);
      if (order.status === 'rejected') {
        toast({ title: 'Order rejected', message: order.reject_reason || 'not tradable', type: 'error', timeout: 6000 });
      } else if (order.status === 'filled') {
        toast({
          title: `Filled ${order.side} ${qty(order.filled_qty)} ${order.symbol}`,
          message: `simulated at ${money(order.avg_fill_price)}`,
          type: 'success',
        });
        qtyInput.value = '';
        notionalInput.value = '';
        tpInput.value = '';
        slInput.value = '';
      } else {
        toast({
          title: 'Order working',
          message: `${order.side} ${qty(order.qty)} ${order.symbol} · fills when the venue is open`,
          type: 'info',
        });
        qtyInput.value = '';
        notionalInput.value = '';
        tpInput.value = '';
        slInput.value = '';
      }
      await refresh(el, ctx);
    } catch (err) {
      toast({ title: 'Order failed', message: err.message, type: 'error' });
    } finally {
      submit.disabled = false;
    }
  });

  syncFields();
}
