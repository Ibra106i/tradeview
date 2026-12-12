/**
 * Phase 9 screener depth: filter DSL, column set and saved-screen round-trip.
 * Run: node --test scripts/test-screener.mjs
 */

import test from 'node:test';
import assert from 'node:assert/strict';

import {
  FilterError,
  FILTER_EXAMPLES,
  filterRows,
  matchesFilter,
  parseFilter,
} from '../app/web/js/screener-filter.js';
import {
  DEFAULT_COLUMNS,
  normalizeColumns,
  normalizeScreen,
  parseScreens,
  removeScreen,
  saveScreen,
  screenFromControls,
} from '../app/web/js/screener-screens.js';

const ROWS = [
  {
    symbol: 'AAPL', name: 'Apple Inc.', type: 'stock', sector: 'Technology',
    industry: 'Consumer Electronics', currency: 'USD', exchange: 'NASDAQ', market_cap: 4.94e12,
  },
  {
    symbol: '0700.HK', name: 'Tencent Holdings Limited', type: 'stock', sector: 'Communication Services',
    industry: 'Internet Content', currency: 'HKD', exchange: 'HKEX', market_cap: 3.4e12,
  },
  {
    symbol: 'NITGETF.KA', name: 'NBP Getf', type: 'etf', sector: 'Etf', currency: 'PKR',
    exchange: 'PSX', market_cap: null,
  },
  {
    symbol: '2330.TW', name: 'Taiwan Semiconductor Manufacturing', type: 'stock', sector: 'Technology',
    industry: 'Semiconductors', currency: 'TWD', exchange: 'TWSE', market_cap: 5.5e12,
  },
];

const QUOTES = new Map([
  ['AAPL', { price: 338.65, change_percent: -0.62, volume: 42_430_000 }],
  ['0700.HK', { price: 347.2, change_percent: 1.34, volume: 18_900_000 }],
  ['2330.TW', { price: 2010, change_percent: 2.4, volume: 31_000_000 }],
]);

const symbols = (rows) => rows.map((row) => row.symbol);

test('a bare word searches symbol, name and sector', () => {
  assert.deepEqual(symbols(filterRows(ROWS, 'apple', QUOTES).rows), ['AAPL']);
  assert.deepEqual(symbols(filterRows(ROWS, 'Technology', QUOTES).rows), ['AAPL', '2330.TW']);
  assert.deepEqual(symbols(filterRows(ROWS, 'HK', QUOTES).rows), ['0700.HK']);
});

test('field:value is a case-insensitive contains on that column', () => {
  assert.deepEqual(symbols(filterRows(ROWS, 'sector:tech', QUOTES).rows), ['AAPL', '2330.TW']);
  assert.deepEqual(symbols(filterRows(ROWS, 'type:etf', QUOTES).rows), ['NITGETF.KA']);
  assert.deepEqual(symbols(filterRows(ROWS, 'currency:hkd', QUOTES).rows), ['0700.HK']);
});

test('quoted values keep spaces together', () => {
  const parsed = parseFilter('name:"Taiwan Semiconductor"');
  assert.equal(parsed.error, null);
  assert.deepEqual(symbols(filterRows(ROWS, 'name:"Taiwan Semiconductor"', QUOTES).rows), ['2330.TW']);
  assert.equal(matchesFilter(ROWS[0], parseFilter('name:"apple inc"')), true);
});

test('numeric comparisons accept k/m/b/t suffixes, percentages and negatives', () => {
  assert.deepEqual(symbols(filterRows(ROWS, 'mktcap>4t', QUOTES).rows), ['AAPL', '2330.TW']);
  assert.deepEqual(symbols(filterRows(ROWS, 'cap>=3.4t', QUOTES).rows), ['AAPL', '0700.HK', '2330.TW']);
  assert.deepEqual(symbols(filterRows(ROWS, 'price>300', QUOTES).rows), ['AAPL', '0700.HK', '2330.TW']);
  assert.deepEqual(symbols(filterRows(ROWS, 'change>2%', QUOTES).rows), ['2330.TW']);
  assert.deepEqual(symbols(filterRows(ROWS, 'change<-0.5', QUOTES).rows), ['AAPL']);
  assert.deepEqual(symbols(filterRows(ROWS, 'volume>=30m', QUOTES).rows), ['AAPL', '2330.TW']);
});

test('quote fields need a quote and report that they do', () => {
  const parsed = parseFilter('price>100');
  assert.equal(parsed.needsQuotes, true);
  assert.equal(matchesFilter(ROWS[0], parsed, undefined), false);
  assert.equal(matchesFilter(ROWS[0], parsed, QUOTES.get('AAPL')), true);

  const offline = parseFilter('mktcap>1b sector:technology');
  assert.equal(offline.needsQuotes, false);
  assert.equal(matchesFilter(ROWS[0], offline), true);
});

test('terms combine with AND and no terms means everything', () => {
  assert.deepEqual(symbols(filterRows(ROWS, 'sector:technology currency:TWD', QUOTES).rows), ['2330.TW']);
  assert.equal(filterRows(ROWS, '', QUOTES).rows.length, ROWS.length);
});

test('bad filters say what is wrong instead of matching everything', () => {
  assert.match(parseFilter('pe>20').error, /unknown field/);
  assert.match(parseFilter('mktcap:100b').error, /needs a comparison/);
  assert.match(parseFilter('name>apple').error, /needs ":" or "="/);
  assert.match(parseFilter('mktcap>lots').error, /not a number/);
  assert.match(parseFilter('name:"Apple').error, /unclosed quote/);
  assert.match(parseFilter('>100').error, /missing field/);
  assert.equal(filterRows(ROWS, 'pe>20', QUOTES).rows.length, 0);
  assert.ok(FILTER_EXAMPLES.every((example) => parseFilter(example).error === null));
  assert.throws(() => {
    throw new FilterError('x');
  }, /x/);
});

test('columns are deduped, validated and kept in canonical order', () => {
  assert.deepEqual(DEFAULT_COLUMNS, ['symbol', 'name', 'sector', 'currency', 'market_cap', 'price', 'change', 'volume']);
  assert.deepEqual(normalizeColumns(['volume', 'bogus', 'symbol', 'volume']), ['symbol', 'volume']);
  assert.deepEqual(normalizeColumns([]), ['symbol']);
  assert.deepEqual(normalizeColumns(null), ['symbol']);
  assert.deepEqual(normalizeColumns(DEFAULT_COLUMNS), DEFAULT_COLUMNS);
});

test('a saved screen is whitelisted and clamped', () => {
  const screen = normalizeScreen({
    name: '  Tech leaders  ',
    market: 'tw',
    filter: 'x'.repeat(400),
    type: 'ETF',
    sector: 'Technology',
    currency: 'twd',
    sort: 'nonsense',
    rule: 'close > 1',
    columns: ['volume', 'nope', 'symbol'],
    savedAt: '2026-12-12T00:00:00Z',
    extra: 'ignored',
  });
  assert.equal(screen.name, 'Tech leaders');
  assert.equal(screen.market, 'TW');
  assert.equal(screen.type, 'etf');
  assert.equal(screen.currency, 'TWD');
  assert.equal(screen.sort, 'market_cap');
  assert.equal(screen.filter.length, 300);
  assert.deepEqual(screen.columns, ['symbol', 'volume']);
  assert.equal(screen.savedAt, '2026-12-12T00:00:00Z');
  assert.equal('extra' in screen, false);
  assert.throws(() => normalizeScreen({ name: '   ' }), /needs a name/);
});

test('saving the same name replaces one entry, not appends a duplicate', () => {
  let list = [];
  list = saveScreen(list, { name: 'Tech', market: 'US', filter: 'sector:Technology' });
  list = saveScreen(list, { name: 'Banks', market: 'US', filter: 'sector:Financials' });
  assert.deepEqual(list.map((s) => s.name), ['Banks', 'Tech']);
  const firstId = list.find((s) => s.name === 'Tech').id;
  list = saveScreen(list, { name: 'tech', market: 'TW', filter: 'sector:Technology', columns: ['symbol', 'price'] });
  assert.equal(list.length, 2);
  const tech = list.find((s) => s.name.toLowerCase() === 'tech');
  assert.equal(tech.market, 'TW');
  assert.equal(tech.id, firstId, 'identity survives an update');
  assert.deepEqual(tech.columns, ['symbol', 'price']);
});

test('removing a screen leaves the rest untouched', () => {
  let list = saveScreen([], { name: 'A', market: 'US' });
  list = saveScreen(list, { name: 'B', market: 'DE' });
  const id = list.find((s) => s.name === 'A').id;
  assert.deepEqual(removeScreen(list, id).map((s) => s.name), ['B']);
  assert.deepEqual(removeScreen(list, 'missing').map((s) => s.name), ['B', 'A']);
  assert.deepEqual(removeScreen(null, 'x'), []);
});

test('read is tolerant of junk and keeps the first of duplicate names', () => {
  const raw = JSON.stringify([
    { name: 'Tech', market: 'US', sort: 'name' },
    { name: 'tech', market: 'TW' },
    { market: 'US' },
    'nope',
    null,
  ]);
  assert.deepEqual(parseScreens(raw).map((s) => s.market), ['US']);
  assert.deepEqual(parseScreens('not json'), []);
  assert.deepEqual(parseScreens({}), []);
});

test('a screen survives a JSON round-trip, including after reload', () => {
  const controls = {
    filter: 'sector:technology mktcap>100b',
    type: 'stock',
    sector: 'Technology',
    currency: 'USD',
    sort: 'change_percent',
  };
  const saved = screenFromControls({
    name: 'Big tech',
    market: 'US',
    controls,
    rule: 'close > sma(close, 50)',
    columns: ['symbol', 'price', 'change'],
  });
  const reloaded = parseScreens(JSON.stringify([saved]))[0];
  assert.equal(reloaded.name, 'Big tech');
  assert.equal(reloaded.filter, controls.filter);
  assert.equal(reloaded.sort, 'change_percent');
  assert.equal(reloaded.rule, 'close > sma(close, 50)');
  assert.deepEqual(reloaded.columns, ['symbol', 'price', 'change']);
  assert.equal(reloaded.market, 'US');
});
