/* Screener persistence: column set and saved screens.
 *
 * Pure functions so a saved screen can be tested without a browser. localStorage
 * is read/written by pages.js; this module only decides what a valid screen is
 * and how a list of them behaves.
 */

export const SCREENER_COLUMNS = [
  { key: 'symbol', label: 'Symbol', className: 'sym' },
  { key: 'name', label: 'Name' },
  { key: 'sector', label: 'Sector' },
  { key: 'currency', label: 'Ccy' },
  { key: 'market_cap', label: 'Mkt cap', numeric: true },
  { key: 'price', label: 'Last', numeric: true },
  { key: 'change', label: 'Change', numeric: true },
  { key: 'volume', label: 'Volume', numeric: true },
];

export const DEFAULT_COLUMNS = SCREENER_COLUMNS.map((column) => column.key);
export const COLUMN_KEYS = new Set(DEFAULT_COLUMNS);

export const SORT_FIELDS = ['market_cap', 'symbol', 'name', 'change_percent'];

/** Keep only known columns, in canonical order, with Symbol always present. */
export function normalizeColumns(input) {
  const wanted = new Set(Array.isArray(input) ? input : []);
  wanted.add('symbol');
  return SCREENER_COLUMNS.filter((column) => wanted.has(column.key)).map((column) => column.key);
}

function text(value, limit) {
  return String(value ?? '').trim().slice(0, limit);
}

/** Whitelist and clamp one screen record. */
export function normalizeScreen(screen) {
  const source = screen || {};
  const name = text(source.name, 60);
  if (!name) throw new Error('a screen needs a name');
  const market = text(source.market, 8).toUpperCase();
  return {
    id: text(source.id, 80) || null,
    name,
    market,
    filter: text(source.filter, 300),
    type: text(source.type, 20).toLowerCase(),
    sector: text(source.sector, 80),
    currency: text(source.currency, 8).toUpperCase(),
    sort: SORT_FIELDS.includes(source.sort) ? source.sort : 'market_cap',
    rule: text(source.rule, 400),
    columns: normalizeColumns(source.columns),
    savedAt: text(source.savedAt, 40) || new Date().toISOString(),
  };
}

function screenId(name) {
  const slug = name.toLowerCase().replace(/[^a-z0-9]+/g, '-').replace(/^-|-$/g, '') || 'screen';
  return `${slug}-${Date.now().toString(36)}`;
}

/**
 * Insert or replace a screen. Identity is the name, case-insensitive, so saving
 * "Tech leaders" twice updates one entry instead of growing duplicates.
 */
export function saveScreen(list, screen) {
  const entry = normalizeScreen(screen);
  const rows = Array.isArray(list) ? list : [];
  const existing = rows.find(
    (item) => item && (
      (entry.id && item.id === entry.id)
      || String(item.name).toLowerCase() === entry.name.toLowerCase()
    ),
  );
  entry.id = entry.id || existing?.id || screenId(entry.name);
  const kept = rows.filter(
    (item) => item && item.id !== entry.id && String(item.name).toLowerCase() !== entry.name.toLowerCase(),
  );
  return [entry, ...kept];
}

export function removeScreen(list, id) {
  return (Array.isArray(list) ? list : []).filter((item) => item && item.id !== id);
}

/** Tolerant read: bad rows are dropped, not fatal. */
export function parseScreens(raw) {
  let source = raw;
  if (typeof raw === 'string') {
    try {
      source = JSON.parse(raw);
    } catch {
      return [];
    }
  }
  if (!Array.isArray(source)) return [];
  const out = [];
  const seen = new Set();
  for (const item of source) {
    try {
      const screen = normalizeScreen(item);
      const key = screen.name.toLowerCase();
      if (seen.has(key)) continue;
      seen.add(key);
      out.push(screen);
    } catch {
      continue;
    }
  }
  return out;
}

/** What the page currently shows, in the stored shape. */
export function screenFromControls({ name, market, controls, rule, columns, id }) {
  return normalizeScreen({
    id,
    name,
    market,
    filter: controls.filter,
    type: controls.type,
    sector: controls.sector,
    currency: controls.currency,
    sort: controls.sort,
    rule,
    columns,
  });
}

export default {
  SCREENER_COLUMNS,
  DEFAULT_COLUMNS,
  SORT_FIELDS,
  normalizeColumns,
  normalizeScreen,
  saveScreen,
  removeScreen,
  parseScreens,
  screenFromControls,
};
