/**
 * Multi-chart layout helpers.
 *
 * Pure functions only — no DOM, no chart instances — so the layout contract is
 * testable on its own. `app.js` owns the wiring; this file owns the rules.
 *
 * A pane is `{ symbol, tf, chartType }`. The persisted `state.panes` array is
 * the source of truth for what each cell shows; the active pane's fields are
 * mirrored into `state.symbol` / `state.tf` / `state.chartType` so every
 * existing single-chart code path keeps working.
 */

export const LAYOUTS = ['1', '2', '4'];

export const LAYOUT_LABELS = { 1: '1 chart', 2: '2 charts', 4: '4 charts' };

const SYMBOL_RE = /^[A-Z0-9.\-^]{1,12}$/;

/** Number of cells a layout renders. */
export function cellCount(layout) {
  if (layout === '4') return 4;
  if (layout === '2') return 2;
  return 1;
}

/** Coerce any input to a supported layout id. */
export function normalizeLayout(layout) {
  return LAYOUTS.includes(String(layout)) ? String(layout) : '1';
}

/** Clamp an active-pane index into the range the layout actually renders. */
export function clampActive(index, layout) {
  const n = cellCount(normalizeLayout(layout));
  if (!Number.isInteger(index) || index < 0) return 0;
  return Math.min(index, n - 1);
}

function cleanPane(pane, fallback) {
  const symbol = typeof pane?.symbol === 'string' && SYMBOL_RE.test(pane.symbol)
    ? pane.symbol
    : fallback.symbol;
  const tf = typeof pane?.tf === 'string' && pane.tf ? pane.tf : fallback.tf;
  const chartType = typeof pane?.chartType === 'string' && pane.chartType
    ? pane.chartType
    : fallback.chartType;
  return { symbol, tf, chartType };
}

/**
 * Fit a saved pane list to a layout.
 *
 * Missing panes inherit `fallback` — the pane the user was looking at — which
 * is what splitting a chart should feel like: you keep your symbol and gain a
 * copy of it. Shrinking keeps the surviving panes in order, so growing again
 * restores what you had.
 */
export function normalizePanes(layout, savedPanes, fallback) {
  const n = cellCount(normalizeLayout(layout));
  const saved = Array.isArray(savedPanes) ? savedPanes : [];
  const out = [];
  for (let i = 0; i < n; i += 1) out.push(cleanPane(saved[i] ?? fallback, fallback));
  return out;
}

/**
 * Shrink a pane list while keeping the focused pane visible.
 *
 * Dropping the pane the user is looking at is surprising, so when the focused
 * pane would fall outside the new layout it moves to the front and becomes the
 * active one. Growing is handled by `normalizePanes`, which fills the rest.
 */
export function shrinkKeepingActive(panes, layout, active) {
  const list = Array.isArray(panes) ? panes.slice() : [];
  const n = cellCount(normalizeLayout(layout));
  if (active >= n && active < list.length) {
    const focused = list[active];
    const rest = list.filter((_, i) => i !== active);
    return { panes: [focused, ...rest].slice(0, n), active: 0 };
  }
  return { panes: list.slice(0, n), active: clampActive(active, layout) };
}

/** Write one pane's fields back into a pane list, returning a new list. */
export function updatePane(panes, index, patch) {
  const next = Array.isArray(panes) ? panes.slice() : [];
  if (index < 0 || index >= next.length) return next;
  next[index] = { ...next[index], ...patch };
  return next;
}

/** True when a layout change needs new cells built. */
export function layoutChanged(previous, next) {
  return cellCount(previous) !== cellCount(next);
}
