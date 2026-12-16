/* Strategy tester — a long-only, bar-by-bar backtest rendered from cached OHLCV.
 *
 * The server is the only engine (`app/services/backtest.py`): this page collects
 * two boolean rules, posts them to `/backtest`, and paints the returned stats,
 * equity curve and trade list. Nothing is simulated in the browser, so the
 * numbers here cannot drift from the API.
 *
 * Grammar for the rules is shared with alerts (`app/services/expr.py`):
 *   series: open high low close volume hl2 hlc3 ohlc4
 *   funcs:  sma ema rsi atr highest lowest abs min max cross_above cross_below
 *   ops:    + - * /  > < >= <= == !=  and or not
 */

import {
  $, esc, icon, fmtPct, fmtCompact, fmtDate, fmtDateTime, fmtPrice, signedClass,
} from './util.js';
import { toast } from './ui.js';
import { TF_BASE } from './util.js';
import { ruleError } from './expr.js';
import { attachRuleInput, openExpressionHelp } from './expr-ui.js';
import { openScriptEditor } from './script-editor.js';

export const STRATEGY_PRESETS = [
  {
    id: 'sma-cross',
    label: 'SMA(50) trend',
    entry: 'cross_above(close, sma(close, 50))',
    exit: 'cross_below(close, sma(close, 50))',
    hint: 'Buy when price crosses over its 50-bar average, sell when it crosses back under.',
  },
  {
    id: 'ema-cross',
    label: 'EMA(21) trend',
    entry: 'cross_above(close, ema(close, 21))',
    exit: 'cross_below(close, ema(close, 21))',
    hint: 'Faster trend filter; more trades than the SMA version.',
  },
  {
    id: 'rsi-revert',
    label: 'RSI(14) mean reversion',
    entry: 'rsi(close, 14) < 30',
    exit: 'rsi(close, 14) > 55',
    hint: 'Buy oversold, hold until RSI recovers past 55.',
  },
  {
    id: 'breakout',
    label: 'ATR breakout',
    entry: 'close > sma(close, 20) + atr(14)',
    exit: 'close < sma(close, 20)',
    hint: 'Buy when price closes more than one ATR above its 20-bar average; exit back at the average.',
  },
  {
    id: 'macd',
    label: 'MACD signal cross',
    entry: 'cross_above(ema(close, 12) - ema(close, 26), ema(ema(close, 12) - ema(close, 26), 9))',
    exit: 'cross_below(ema(close, 12) - ema(close, 26), ema(ema(close, 12) - ema(close, 26), 9))',
    hint: 'Momentum up when MACD crosses above its 9-bar signal line.',
  },
  {
    id: 'buy-hold',
    label: 'Buy and hold (baseline)',
    entry: 'close > 0',
    exit: 'close < 0',
    hint: 'Buys the first fillable bar and never sells — compare any strategy to this.',
  },
];

const TIMEFRAMES = ['1m', '5m', '15m', '30m', '1h', '1d'];

const DEFAULTS = {
  presetId: 'sma-cross',
  lookback: 730,
  cash: 10000,
  position: 100,
  fees: 5,
  slippage: 5,
};

const state = {
  config: null,
  result: null,
  error: null,
  running: false,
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

function presetById(id) {
  return STRATEGY_PRESETS.find((preset) => preset.id === id) || null;
}

function defaultConfig(ctx) {
  const preset = presetById(DEFAULTS.presetId);
  const tf = TIMEFRAMES.includes(TF_BASE(ctx.state.tf)) ? TF_BASE(ctx.state.tf) : '1d';
  return {
    symbol: ctx.state.symbol || 'AAPL',
    timeframe: tf,
    presetId: preset.id,
    entry: preset.entry,
    exit: preset.exit,
    lookback: DEFAULTS.lookback,
    cash: DEFAULTS.cash,
    position: DEFAULTS.position,
    fees: DEFAULTS.fees,
    slippage: DEFAULTS.slippage,
  };
}

/* ------------------------------------------------------------------ results */

function statCard(label, value, sub, cls = 'muted') {
  return `<div class="stat-card">
    <div class="stat-label">${esc(label)}</div>
    <div class="stat-value">${esc(value)}</div>
    <div class="stat-sub ${cls}">${esc(sub)}</div>
  </div>`;
}

function statsMarkup(payload) {
  if (!payload) {
    return `<div class="empty" style="padding:26px 10px">${icon('activity')}
      <span>Run a strategy to see its return, drawdown, win rate and trades.</span></div>`;
  }
  const s = payload.stats;
  const netCls = signedClass(s.total_return_pct);
  const holdCls = signedClass(s.buy_hold_return_pct);
  return `
    ${statCard('Net return', fmtPct(s.total_return_pct), `${money(s.initial_cash, 0)} → ${money(s.final_equity, 0)}`, netCls)}
    ${statCard('Buy & hold', fmtPct(s.buy_hold_return_pct), 'same window, no rules', holdCls)}
    ${statCard('Max drawdown', `−${fmtPct(Math.abs(s.max_drawdown_pct || 0)).replace('+', '')}`, 'peak to trough', (s.max_drawdown_pct || 0) > 20 ? 'down' : 'muted')}
    ${statCard('Win rate', `${Number(s.win_rate_pct || 0).toFixed(1)}%`, `${s.wins}W · ${s.losses}L of ${s.trades}`, s.win_rate_pct >= 50 ? 'up' : 'muted')}
    ${statCard('Profit factor', s.profit_factor == null ? '—' : Number(s.profit_factor).toFixed(2), 'gross win / gross loss', s.profit_factor && s.profit_factor >= 1 ? 'up' : 'muted')}
    ${statCard('Sharpe', s.sharpe == null ? '—' : Number(s.sharpe).toFixed(2), 'annualised, per bar', s.sharpe && s.sharpe >= 1 ? 'up' : 'muted')}
    ${statCard('Exposure', `${Number(s.exposure_pct || 0).toFixed(1)}%`, `${s.bars_in_market} of ${s.bars} bars in market`)}
    ${statCard('Fees paid', money(s.fees_paid), `${payload.params.fees_bps} bps + ${payload.params.slippage_bps} bps slippage`)}`;
}

function drawEquity(canvas, payload) {
  if (!canvas || !canvas.isConnected) return;
  const points = payload?.equity || [];
  const rect = canvas.getBoundingClientRect();
  const dpr = window.devicePixelRatio || 1;
  const width = Math.max(260, Math.floor(rect.width));
  const height = Math.max(140, Math.floor(rect.height || 220));
  canvas.width = width * dpr;
  canvas.height = height * dpr;
  const ctx = canvas.getContext('2d');
  ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
  ctx.clearRect(0, 0, width, height);

  const pad = { left: 58, right: 14, top: 14, bottom: 22 };
  const plotW = width - pad.left - pad.right;
  const plotH = height - pad.top - pad.bottom;
  ctx.font = '10px ui-monospace, monospace';
  ctx.fillStyle = 'rgba(141,153,143,0.75)';

  if (!points.length) {
    ctx.textAlign = 'center';
    ctx.fillText('No equity yet — pick a strategy and run it.', width / 2, height / 2);
    return;
  }

  const values = points.map((point) => point.equity);
  const start = payload?.stats?.initial_cash;
  let min = Math.min(...values);
  let max = Math.max(...values);
  if (start != null) {
    min = Math.min(min, start);
    max = Math.max(max, start);
  }
  if (max - min < Math.max(1, max * 0.001)) {
    min -= 1;
    max += 1;
  }
  const padY = (max - min) * 0.08;
  min -= padY;
  max += padY;

  const x = (index) => pad.left + (index / Math.max(1, points.length - 1)) * plotW;
  const y = (value) => pad.top + ((max - value) / (max - min)) * plotH;

  // horizontal grid + price labels
  ctx.textAlign = 'right';
  for (let row = 0; row <= 4; row += 1) {
    const value = min + ((max - min) * row) / 4;
    const py = y(value);
    ctx.strokeStyle = 'rgba(255,255,255,0.055)';
    ctx.lineWidth = 1;
    ctx.beginPath();
    ctx.moveTo(pad.left, py);
    ctx.lineTo(width - pad.right, py);
    ctx.stroke();
    ctx.fillStyle = 'rgba(141,153,143,0.75)';
    ctx.fillText(fmtCompact(value, 1), pad.left - 8, py + 3);
  }

  // starting-capital reference
  if (start != null) {
    ctx.strokeStyle = 'rgba(216,178,90,0.28)';
    ctx.setLineDash([3, 4]);
    ctx.beginPath();
    ctx.moveTo(pad.left, y(start));
    ctx.lineTo(width - pad.right, y(start));
    ctx.stroke();
    ctx.setLineDash([]);
  }

  // equity line + soft fill
  const up = values[values.length - 1] >= (start ?? values[0]);
  const stroke = up ? '#3f9d72' : '#e2695f';
  const fill = up ? 'rgba(63,157,114,0.16)' : 'rgba(226,105,95,0.14)';
  ctx.beginPath();
  points.forEach((point, index) => {
    const px = x(index);
    const py = y(point.equity);
    if (index === 0) ctx.moveTo(px, py);
    else ctx.lineTo(px, py);
  });
  ctx.lineTo(x(points.length - 1), pad.top + plotH);
  ctx.lineTo(x(0), pad.top + plotH);
  ctx.closePath();
  ctx.fillStyle = fill;
  ctx.fill();

  ctx.beginPath();
  points.forEach((point, index) => {
    const px = x(index);
    const py = y(point.equity);
    if (index === 0) ctx.moveTo(px, py);
    else ctx.lineTo(px, py);
  });
  ctx.strokeStyle = stroke;
  ctx.lineWidth = 1.6;
  ctx.lineJoin = 'round';
  ctx.stroke();

  // first / last date labels
  ctx.fillStyle = 'rgba(141,153,143,0.75)';
  ctx.textAlign = 'left';
  ctx.fillText(fmtDate(points[0].ts), pad.left, height - 6);
  ctx.textAlign = 'right';
  ctx.fillText(fmtDate(points[points.length - 1].ts), width - pad.right, height - 6);
}

function tradesMarkup(payload) {
  if (!payload) return `<div class="empty" style="padding:20px 10px">${icon('activity')}<span>Closed trades will be listed here.</span></div>`;
  const trades = payload.trades || [];
  if (!trades.length) {
    return `<div class="empty" style="padding:22px 10px">${icon('info')}<span>No trades. The rules never met a fillable bar in this window.</span></div>`;
  }
  const rows = trades.map((trade, index) => `
    <tr title="${esc(fmtDateTime(trade.entry_at))} → ${esc(fmtDateTime(trade.exit_at))}">
      <td class="muted mono">${index + 1}</td>
      <td class="mono">${esc(fmtDate(trade.entry_at, { month: 'short', day: 'numeric', year: '2-digit' }))}</td>
      <td class="mono">${esc(fmtDate(trade.exit_at, { month: 'short', day: 'numeric', year: '2-digit' }))}</td>
      <td class="num mono">${fmtPrice(trade.entry_price)}</td>
      <td class="num mono">${fmtPrice(trade.exit_price)}</td>
      <td class="num mono ${signedClass(trade.pnl)}">${trade.pnl > 0 ? '+' : ''}${money(trade.pnl)}</td>
      <td class="num mono ${signedClass(trade.return_pct)}">${fmtPct(trade.return_pct)}</td>
      <td class="num mono muted">${trade.bars}</td>
      <td><span class="tag ${trade.exit_reason === 'end_of_data' ? 'gold' : ''}">${trade.exit_reason === 'end_of_data' ? 'end of data' : 'signal'}</span></td>
    </tr>`).join('');
  return `
    <div class="tbl-wrap bt-trades">
      <table class="tbl">
        <thead>
          <tr>
            <th>#</th><th>Entry</th><th>Exit</th><th class="num">In</th><th class="num">Out</th>
            <th class="num">P&amp;L</th><th class="num">Return</th><th class="num">Bars</th><th>Exit via</th>
          </tr>
        </thead>
        <tbody>${rows}</tbody>
      </table>
    </div>`;
}

function detailMarkup(payload) {
  if (!payload) {
    return `<div class="paper-foot">Long only, one position at a time, signals read at the close and filled at the next open. Fees and slippage are charged on both sides. History is delayed and cached — this is research, not an execution venue.</div>`;
  }
  const p = payload.period;
  const s = payload.stats;
  return `
    <div class="paper-kv">
      <div><span>Window</span><b>${esc(fmtDate(p.start))} → ${esc(fmtDate(p.end))}</b></div>
      <div><span>Bars</span><b>${p.bars}</b></div>
      <div><span>Avg trade</span><b class="${signedClass(s.avg_trade_pct)}">${fmtPct(s.avg_trade_pct)}</b></div>
      <div><span>Best / worst</span><b>${fmtPct(s.best_trade_pct)} / ${fmtPct(s.worst_trade_pct)}</b></div>
      <div><span>CAGR</span><b>${s.cagr_pct == null ? '—' : fmtPct(s.cagr_pct)}</b></div>
      <div><span>Final equity</span><b>${money(s.final_equity)}</b></div>
      <div><span>Data</span><b>${esc((payload.providers || []).join(', ') || 'cached')}${payload.stale ? ' · stale' : ''}</b></div>
      <div><span>Adjusted</span><b>${payload.adjusted ? 'yes' : 'no'}</b></div>
    </div>
    <div class="paper-foot" style="margin-top:9px">Signals are read at the close of a bar and filled at the next bar's open, so the result cannot look ahead. An open position at the end is closed at the last close and marked “end of data”. Delayed cached prices; no shorting, pyramiding or brackets.</div>`;
}

/* --------------------------------------------------------------------- page */

export async function renderBacktest(el, ctx) {
  if (!state.config) state.config = defaultConfig(ctx);
  const config = state.config;

  el.innerHTML = `
    <div class="page-head">
      <div>
        <div class="page-title">Strategy <span>tester</span></div>
        <div class="page-sub">
          <span class="badge-sim">SIMULATED</span>
          long-only rules over cached history · fills at the next bar's open · costs on both sides
        </div>
      </div>
      <div class="page-actions">
        <button class="btn btn-sm" id="btOpenChart">${icon('chart')} Open ${esc(config.symbol)}</button>
      </div>
    </div>

    <div class="bt-grid">
      <div class="bt-stack">
        <div class="card">
          <div class="card-head">
            <div class="card-title">Rules</div>
            <div style="display:flex;align-items:center;gap:8px;min-width:0">
              <div class="muted" id="btPresetHint"></div>
              <button class="btn btn-sm btn-ghost" id="btHelp" aria-label="Rule syntax">${icon('help')}</button>
            </div>
          </div>
          <div class="card-body">
            <form class="form-grid" id="btForm" autocomplete="off">
              <div class="bt-row2">
                <label>Symbol
                  <input class="field mono" id="btSymbol" value="${esc(config.symbol)}" spellcheck="false" maxlength="12" style="text-transform:uppercase">
                </label>
                <label>Timeframe
                  <select class="field" id="btTf">
                    ${TIMEFRAMES.map((tf) => `<option value="${tf}" ${tf === config.timeframe ? 'selected' : ''}>${tf === '1d' ? '1 day' : tf}</option>`).join('')}
                  </select>
                </label>
              </div>
              <label>Preset
                <select class="field" id="btPreset">
                  ${STRATEGY_PRESETS.map((preset) => `<option value="${preset.id}" ${preset.id === config.presetId ? 'selected' : ''}>${esc(preset.label)}</option>`).join('')}
                  <option value="custom" ${config.presetId === 'custom' ? 'selected' : ''}>Custom rules…</option>
                </select>
              </label>
              <label>Entry — buy when true
                <div class="rule-field">
                  <input class="field mono" id="btEntry" value="${esc(config.entry)}" spellcheck="false" maxlength="2000">
                  <button type="button" class="btn btn-sm btn-ghost" id="btEntryEditor" aria-label="Open script editor" title="Open script editor">${icon('expand')}</button>
                </div>
              </label>
              <div class="form-note rule-note" id="btEntryNote" aria-live="polite"></div>
              <label>Exit — sell when true
                <div class="rule-field">
                  <input class="field mono" id="btExit" value="${esc(config.exit)}" spellcheck="false" maxlength="2000">
                  <button type="button" class="btn btn-sm btn-ghost" id="btExitEditor" aria-label="Open script editor" title="Open script editor">${icon('expand')}</button>
                </div>
              </label>
              <div class="form-note rule-note" id="btExitNote" aria-live="polite"></div>
              <div class="bt-row2">
                <label>Lookback (days)
                  <input class="field mono" id="btLookback" type="number" min="5" max="3650" step="1" value="${config.lookback}">
                </label>
                <label>Starting cash (USD)
                  <input class="field mono" id="btCash" type="number" min="1" step="any" value="${config.cash}">
                </label>
              </div>
              <div class="bt-row2">
                <label>Position size (% of cash)
                  <input class="field mono" id="btPosition" type="number" min="1" max="100" step="1" value="${config.position}">
                </label>
                <label>Fees (bps per side)
                  <input class="field mono" id="btFees" type="number" min="0" max="1000" step="1" value="${config.fees}">
                </label>
              </div>
              <label>Slippage (bps per side)
                <input class="field mono" id="btSlippage" type="number" min="0" max="1000" step="1" value="${config.slippage}">
              </label>
              <button class="btn btn-gold" id="btRun" type="submit">${icon('activity')} Run backtest</button>
              <div class="form-note" id="btStatus">${esc(config.hint || presetById(config.presetId)?.hint || 'Two boolean expressions; the server validates both.')}</div>
            </form>
          </div>
        </div>
        <div class="card">
          <div class="card-head"><div class="card-title">Run details</div></div>
          <div class="card-body" id="btDetail">${detailMarkup(state.result)}</div>
        </div>
      </div>

      <div class="bt-stack">
        <div class="bt-stats" id="btStats">${statsMarkup(state.result)}</div>
        <div class="card">
          <div class="card-head">
            <div class="card-title">Equity</div>
            <div class="muted" id="btEquityMeta">${state.result ? `${state.result.stats.trades} closed trades` : 'not run yet'}</div>
          </div>
          <div class="card-body"><canvas class="bt-curve" id="btCurve" aria-label="Backtest equity curve"></canvas></div>
        </div>
        <div class="card">
          <div class="card-head">
            <div class="card-title">Trades</div>
            <div class="muted" id="btTradeMeta">${tradeMeta(state.result)}</div>
          </div>
          <div class="card-body" style="padding:0 8px 8px" id="btTrades">${tradesMarkup(state.result)}</div>
        </div>
      </div>
    </div>`;

  const $run = $('#btRun', el);
  if (state.running) {
    $run.disabled = true;
    $run.innerHTML = `<span class="spinner"></span> Running…`;
  }

  paint(state.result);
  drawEquity($('#btCurve', el), state.result);

  const entryRule = attachRuleInput($('#btEntry', el), $('#btEntryNote', el));
  const exitRule = attachRuleInput($('#btExit', el), $('#btExitNote', el));

  const openRuleEditor = (selector, title, rule) => {
    const field = $(selector, el);
    openScriptEditor({
      title,
      value: field.value,
      onApply(text) {
        field.value = text;
        field.dispatchEvent(new Event('input'));
        rule.check(false);
        field.focus();
      },
    });
  };
  $('#btEntryEditor', el).addEventListener('click', () => openRuleEditor('#btEntry', 'Entry rule', entryRule));
  $('#btExitEditor', el).addEventListener('click', () => openRuleEditor('#btExit', 'Exit rule', exitRule));

  $('#btHelp', el).addEventListener('click', (event) => {
    openExpressionHelp(event.currentTarget, {
      onPick(example) {
        $('#btEntry', el).value = example;
        entryRule.check(false);
        markCustom();
        $('#btEntry', el).focus();
      },
    });
  });

  $('#btOpenChart', el)?.addEventListener('click', () => {
    const symbol = ($('#btSymbol', el).value || state.config.symbol).trim().toUpperCase();
    if (!symbol) return;
    ctx.openSymbol(symbol);
    ctx.goto('chart');
  });

  const markCustom = () => {
    state.config.presetId = 'custom';
    $('#btPreset', el).value = 'custom';
  };

  $('#btPreset', el).addEventListener('change', (event) => {
    const preset = presetById(event.target.value);
    if (!preset) {
      state.config.presetId = 'custom';
      $('#btStatus', el).textContent = 'Custom rules; edit either expression.';
      return;
    }
    $('#btEntry', el).value = preset.entry;
    $('#btExit', el).value = preset.exit;
    entryRule.check(false);
    exitRule.check(false);
    $('#btPresetHint', el).textContent = preset.label;
    $('#btStatus', el).textContent = preset.hint;
    state.config.presetId = preset.id;
  });


  $('#btEntry', el).addEventListener('input', markCustom);
  $('#btExit', el).addEventListener('input', markCustom);

  $('#btForm', el).addEventListener('submit', async (event) => {
    event.preventDefault();
    if (state.running) return;
    const entryError = ruleError($('#btEntry', el).value.trim());
    const exitError = ruleError($('#btExit', el).value.trim());
    if (entryError || exitError) {
      entryRule.check(true);
      exitRule.check(true);
      const message = entryError ? `Entry: ${entryError}` : `Exit: ${exitError}`;
      $('#btStatus', el).innerHTML = `<span class="down">${esc(message)}</span>`;
      return;
    }
    const body = readForm(el);
    if (!body) return;
    state.config = { ...state.config, ...body, presetId: $('#btPreset', el).value };
    state.running = true;
    state.error = null;
    $run.disabled = true;
    $run.innerHTML = `<span class="spinner"></span> Running…`;
    $('#btStatus', el).textContent = 'Fetching history and simulating…';
    try {
      const payload = await ctx.api.backtest(toRequest(body));
      state.result = payload;
      paint(payload);
    } catch (err) {
      state.error = err.message;
      $('#btStatus', el).innerHTML = `<span class="down">${esc(err.message)}</span>`;
      toast({ title: 'Backtest failed', message: err.message, type: 'error' });
    } finally {
      state.running = false;
      if (el.isConnected) {
        $run.disabled = false;
        $run.innerHTML = `${icon('activity')} Run backtest`;
      }
    }
  });

  function paint(payload) {
    if (!el.isConnected) return;
    $('#btStats', el).innerHTML = statsMarkup(payload);
    $('#btTrades', el).innerHTML = tradesMarkup(payload);
    $('#btDetail', el).innerHTML = detailMarkup(payload);
    $('#btTradeMeta', el).textContent = tradeMeta(payload);
    $('#btEquityMeta', el).textContent = payload
      ? `${fmtPct(payload.stats.total_return_pct)} · ${money(payload.stats.final_equity)}`
      : 'not run yet';
    drawEquity($('#btCurve', el), payload);
    if (payload) {
      $('#btStatus', el).innerHTML = `Ran ${esc(payload.params.entry)} <span class="muted">/</span> ${esc(payload.params.exit)} over ${payload.period.bars} bars.`;
    }
  }
}

function tradeMeta(payload) {
  if (!payload) return '';
  const trades = payload.trades || [];
  if (!trades.length) return 'no trades';
  const closed = trades.filter((trade) => trade.exit_reason === 'signal').length;
  return `${trades.length} trades · ${closed} by signal · ${trades.length - closed} at end of data`;
}

function readForm(el) {
  const symbol = ($('#btSymbol', el).value || '').trim().toUpperCase();
  const entry = ($('#btEntry', el).value || '').trim();
  const exit = ($('#btExit', el).value || '').trim();
  if (!symbol) {
    $('#btStatus', el).innerHTML = '<span class="down">Enter a symbol.</span>';
    return null;
  }
  if (!entry || !exit) {
    $('#btStatus', el).innerHTML = '<span class="down">Both an entry and an exit rule are required.</span>';
    return null;
  }
  return {
    symbol,
    entry,
    exit,
    timeframe: $('#btTf', el).value,
    lookback: Number($('#btLookback', el).value) || DEFAULTS.lookback,
    cash: Number($('#btCash', el).value) || DEFAULTS.cash,
    position: Number($('#btPosition', el).value) || DEFAULTS.position,
    fees: Number.isFinite(Number($('#btFees', el).value)) ? Number($('#btFees', el).value) : DEFAULTS.fees,
    slippage: Number.isFinite(Number($('#btSlippage', el).value)) ? Number($('#btSlippage', el).value) : DEFAULTS.slippage,
  };
}

export function toRequest(body) {
  return {
    symbol: body.symbol,
    timeframe: body.timeframe,
    entry: body.entry,
    exit: body.exit,
    lookback_days: Math.round(body.lookback),
    initial_cash: body.cash,
    position_pct: body.position,
    fees_bps: body.fees,
    slippage_bps: body.slippage,
  };
}

export default renderBacktest;
