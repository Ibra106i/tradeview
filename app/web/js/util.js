/* Small shared helpers. */

export const $ = (sel, root = document) => root.querySelector(sel);
export const $$ = (sel, root = document) => Array.from(root.querySelectorAll(sel));

export function esc(value) {
  return String(value ?? '').replace(/[&<>"']/g, (ch) => ({
    '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;',
  }[ch]));
}

export function icon(name, cls = 'ic') {
  return `<svg class="${cls}" aria-hidden="true"><use href="#i-${name}"/></svg>`;
}

export function clamp(value, min, max) {
  return Math.min(max, Math.max(min, value));
}

export function debounce(fn, wait = 180) {
  let timer;
  return (...args) => {
    clearTimeout(timer);
    timer = setTimeout(() => fn(...args), wait);
  };
}

export function throttle(fn, wait = 100) {
  let last = 0;
  let timer;
  return (...args) => {
    const now = Date.now();
    const remaining = wait - (now - last);
    if (remaining <= 0) {
      clearTimeout(timer);
      last = now;
      fn(...args);
    } else if (!timer) {
      timer = setTimeout(() => {
        last = Date.now();
        timer = null;
        fn(...args);
      }, remaining);
    }
  };
}

export function fmtPrice(value, digits = 2) {
  if (value == null || Number.isNaN(Number(value))) return '—';
  const n = Number(value);
  if (Math.abs(n) >= 10000) return n.toLocaleString('en-US', { maximumFractionDigits: 0 });
  if (Math.abs(n) < 1) return n.toFixed(4);
  return n.toLocaleString('en-US', { minimumFractionDigits: digits, maximumFractionDigits: digits });
}

// London quotes in pence (GBp). Printing "3,270" next to a £ symbol would be a
// 100x error, so pence values carry their unit explicitly.
export function isPence(currency) {
  return currency === 'GBp' || currency === 'GBX';
}

export function fmtQuote(value, currency, digits = 2) {
  const text = fmtPrice(value, digits);
  if (text === '—' || !currency) return text;
  return isPence(currency) ? `${text}p` : text;
}

// The currency a position or cash amount is actually denominated in.
export function displayCurrency(currency, fallback = 'USD') {
  if (!currency) return fallback;
  return isPence(currency) ? 'GBP' : currency;
}

export function fmtSigned(value, digits = 2) {
  if (value == null || Number.isNaN(Number(value))) return '—';
  const n = Number(value);
  return `${n > 0 ? '+' : ''}${n.toFixed(digits)}`;
}

export function fmtPct(value, digits = 2) {
  if (value == null || Number.isNaN(Number(value))) return '—';
  const n = Number(value);
  return `${n > 0 ? '+' : ''}${n.toFixed(digits)}%`;
}

export function fmtCompact(value, digits = 2) {
  if (value == null || Number.isNaN(Number(value))) return '—';
  const n = Number(value);
  const abs = Math.abs(n);
  if (abs >= 1e12) return `${(n / 1e12).toFixed(digits)}T`;
  if (abs >= 1e9) return `${(n / 1e9).toFixed(digits)}B`;
  if (abs >= 1e6) return `${(n / 1e6).toFixed(digits)}M`;
  if (abs >= 1e3) return `${(n / 1e3).toFixed(digits)}K`;
  return n.toFixed(0);
}

export function fmtVolume(value) {
  if (value == null) return '—';
  return fmtCompact(value, 1);
}

export function fmtDateTime(value, opts) {
  if (!value) return '—';
  const d = new Date(value);
  if (Number.isNaN(d.getTime())) return '—';
  return d.toLocaleString('en-US', opts || {
    month: 'short', day: 'numeric', hour: '2-digit', minute: '2-digit',
  });
}

export function fmtDate(value, opts) {
  if (!value) return '—';
  const d = new Date(value);
  if (Number.isNaN(d.getTime())) return '—';
  return d.toLocaleString('en-US', opts || { month: 'short', day: 'numeric', year: 'numeric' });
}

export function fmtTime(value, timeZone = 'America/New_York') {
  if (!value) return '—';
  const d = new Date(value);
  if (Number.isNaN(d.getTime())) return '—';
  return d.toLocaleTimeString('en-US', { hour: '2-digit', minute: '2-digit', timeZone });
}

export function fmtSessionDate(value, timeZone) {
  if (!value) return '—';
  const d = new Date(value);
  if (Number.isNaN(d.getTime())) return '—';
  const opts = { month: 'short', day: 'numeric', year: 'numeric' };
  if (timeZone) opts.timeZone = timeZone;
  return d.toLocaleDateString('en-US', opts);
}

export function timeAgo(value) {
  if (!value) return '';
  const then = new Date(value).getTime();
  if (Number.isNaN(then)) return '';
  const secs = Math.max(0, (Date.now() - then) / 1000);
  if (secs < 60) return 'just now';
  if (secs < 3600) return `${Math.floor(secs / 60)}m ago`;
  if (secs < 86400) return `${Math.floor(secs / 3600)}h ago`;
  if (secs < 604800) return `${Math.floor(secs / 86400)}d ago`;
  return new Date(value).toLocaleDateString('en-US', { month: 'short', day: 'numeric' });
}

export function signedClass(value) {
  if (value == null || Number(value) === 0) return 'flat';
  return Number(value) > 0 ? 'up' : 'down';
}

export function dirClass(value) {
  if (value == null || Number(value) === 0) return 'flat';
  return Number(value) > 0 ? 'up' : 'down';
}

export function uid(prefix = 'id') {
  return `${prefix}_${Math.random().toString(36).slice(2, 10)}`;
}

export function storage(key, fallback) {
  try {
    const raw = localStorage.getItem(`tradeview.${key}`);
    if (raw == null) return fallback;
    return JSON.parse(raw);
  } catch {
    return fallback;
  }
}

export function saveStorage(key, value) {
  try { localStorage.setItem(`tradeview.${key}`, JSON.stringify(value)); } catch { /* quota */ }
}

export function removeStorage(key) {
  try { localStorage.removeItem(`tradeview.${key}`); } catch { /* noop */ }
}

export function on(el, event, handler, opts) {
  if (el) el.addEventListener(event, handler, opts);
}

/** Position a fixed popover under (or above) an anchor. */
export function positionPopover(pop, anchor, { align = 'start', gap = 6 } = {}) {
  const rect = anchor.getBoundingClientRect();
  const popRect = pop.getBoundingClientRect();
  let left = align === 'end' ? rect.right - popRect.width : rect.left;
  left = clamp(left, 8, window.innerWidth - popRect.width - 8);
  let top = rect.bottom + gap;
  if (top + popRect.height > window.innerHeight - 8) {
    top = Math.max(8, rect.top - popRect.height - gap);
  }
  pop.style.left = `${left}px`;
  pop.style.top = `${top}px`;
}

export function downloadBlob(blob, filename) {
  const url = URL.createObjectURL(blob);
  const a = document.createElement('a');
  a.href = url;
  a.download = filename;
  document.body.appendChild(a);
  a.click();
  a.remove();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
}

export function cssVar(name) {
  return getComputedStyle(document.documentElement).getPropertyValue(name).trim();
}

export const TF_LIST = ['1m', '5m', '15m', '30m', '1h', '1d', '1w', '1M'];
export const TF_LABEL = {
  '1m': '1m', '5m': '5m', '15m': '15m', '30m': '30m',
  '1h': '1H', '1d': '1D', '1w': '1W', '1M': '1M',
};
/** Weekly/monthly bars are aggregated from daily history in the browser. */
export const TF_AGG = { '1w': 'week', '1M': 'month' };
/** Base timeframe actually requested for an aggregated timeframe. */
export const TF_BASE = (tf) => (TF_AGG[tf] ? '1d' : tf);
/** Lookback (days) requested for each timeframe. */
export const TF_LOOKBACK_DAYS = { '1w': 1825, '1M': 3650 };
