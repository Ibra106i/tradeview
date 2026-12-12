/* Screener filter DSL.
 *
 * A small, predictable language for narrowing the offline symbol list:
 *
 *   AAPL                      symbol/name/sector contains "AAPL"
 *   sector:Technology         sector contains "Technology"
 *   name:"Apple Inc"          quoted phrase
 *   mktcap>100b price>50      numeric comparisons
 *   change<-2 volume>=1m      negatives and k/m/b/t suffixes
 *   type:etf currency:USD     categorical fields
 *
 * Everything is ANDed. Unknown fields are errors rather than silently ignored,
 * because a filter that quietly matches everything is worse than one that says
 * what it did not understand. Quote-dependent fields (price/change/volume)
 * report `needsQuotes` so the page can ask for a quote batch first.
 */

export class FilterError extends Error {}

const NUMERIC_FIELDS = {
  mktcap: 'market_cap',
  marketcap: 'market_cap',
  market_cap: 'market_cap',
  cap: 'market_cap',
  price: 'price',
  last: 'price',
  change: 'change',
  chg: 'change',
  change_percent: 'change',
  change_pct: 'change',
  volume: 'volume',
  vol: 'volume',
};

const TEXT_FIELDS = {
  symbol: 'symbol',
  ticker: 'symbol',
  name: 'name',
  company: 'name',
  sector: 'sector',
  industry: 'industry',
  type: 'type',
  currency: 'currency',
  ccy: 'currency',
  exchange: 'exchange',
};

export const FILTER_FIELDS = {
  text: Object.keys(TEXT_FIELDS),
  numeric: Object.keys(NUMERIC_FIELDS),
};

export const FILTER_EXAMPLES = [
  'AAPL',
  'sector:Technology',
  'mktcap>100b',
  'change>2%',
  'type:etf currency:USD',
  'name:"Apple Inc"',
];

function tokenize(source) {
  const tokens = [];
  let buffer = '';
  let quoted = false;
  for (const char of source) {
    if (char === '"') {
      quoted = !quoted;
      buffer += char;
      continue;
    }
    if (!quoted && /\s/.test(char)) {
      if (buffer) tokens.push(buffer);
      buffer = '';
      continue;
    }
    buffer += char;
  }
  if (quoted) throw new FilterError('unclosed quote — add a closing "');
  if (buffer) tokens.push(buffer);
  return tokens;
}

function unquote(value) {
  if (value.length >= 2 && value.startsWith('"') && value.endsWith('"')) {
    return value.slice(1, -1);
  }
  return value;
}

function parseNumber(raw) {
  const clean = raw.replace(/[,_]/g, '').trim();
  const match = /^(-?\d+(?:\.\d+)?)([kmbt])?%?$/i.exec(clean);
  if (!match) throw new FilterError(`not a number: ${raw}`);
  const scale = { k: 1e3, m: 1e6, b: 1e9, t: 1e12 }[(match[2] || '').toLowerCase()] || 1;
  return Number(match[1]) * scale;
}

function comparator(token) {
  let quoted = false;
  for (let i = 0; i < token.length; i += 1) {
    const char = token[i];
    if (char === '"') {
      quoted = !quoted;
      continue;
    }
    if (quoted) continue;
    for (const op of ['>=', '<=', '!=', '==', '>', '<', '=', ':']) {
      if (token.startsWith(op, i)) {
        return { field: token.slice(0, i), op, value: token.slice(i + op.length) };
      }
    }
  }
  return null;
}

/**
 * Parse a filter string.
 * Returns `{ terms, error, needsQuotes }`; `error` is a human sentence or null.
 */
export function parseFilter(source) {
  const text = String(source ?? '').trim();
  if (!text) return { terms: [], error: null, needsQuotes: false };

  let tokens;
  try {
    tokens = tokenize(text);
  } catch (err) {
    return { terms: [], error: err.message, needsQuotes: false };
  }

  const terms = [];
  let needsQuotes = false;
  for (const token of tokens) {
    const split = comparator(token);
    if (!split) {
      terms.push({ kind: 'any', value: unquote(token).toLowerCase() });
      continue;
    }
    const { op } = split;
    const rawField = split.field.trim();
    const rawValue = unquote(split.value.trim());
    const field = rawField.toLowerCase();
    if (!field) {
      return { terms: [], error: `missing field before ${op}`, needsQuotes: false };
    }

    const numeric = NUMERIC_FIELDS[field];
    if (numeric) {
      if (op === ':') {
        return {
          terms: [],
          error: `${rawField} needs a comparison, e.g. ${rawField}>100b`,
          needsQuotes: false,
        };
      }
      let value;
      try {
        value = parseNumber(rawValue);
      } catch (err) {
        return { terms: [], error: `${rawField}: ${err.message}`, needsQuotes: false };
      }
      terms.push({ kind: 'number', field: numeric, op, value });
      if (numeric !== 'market_cap') needsQuotes = true;
      continue;
    }

    const name = TEXT_FIELDS[field];
    if (!name) {
      return {
        terms: [],
        error: `unknown field "${rawField}" — try ${FILTER_FIELDS.text.slice(0, 6).join(', ')}`,
        needsQuotes: false,
      };
    }
    if (op !== ':' && op !== '=' && op !== '==') {
      return {
        terms: [],
        error: `${rawField} needs ":" or "=", e.g. ${rawField}:${rawValue || 'value'}`,
        needsQuotes: false,
      };
    }
    terms.push({
      kind: 'text',
      field: name,
      value: rawValue.toLowerCase(),
      exact: op !== ':',
    });
  }
  return { terms, error: null, needsQuotes };
}

function compare(value, op, target) {
  switch (op) {
    case '>': return value > target;
    case '<': return value < target;
    case '>=': return value >= target;
    case '<=': return value <= target;
    case '!=': return value !== target;
    default: return value === target;
  }
}

function quoteValue(field, quote) {
  if (!quote) return null;
  if (field === 'price') return quote.price ?? null;
  if (field === 'change') return quote.change_percent ?? null;
  if (field === 'volume') return quote.volume ?? null;
  return null;
}

/** Does one row satisfy the parsed filter? Quote may be undefined. */
export function matchesFilter(row, parsed, quote) {
  for (const term of parsed.terms) {
    if (term.kind === 'any') {
      const haystack = `${row.symbol || ''} ${row.name || ''} ${row.sector || ''}`.toLowerCase();
      if (!haystack.includes(term.value)) return false;
      continue;
    }
    if (term.kind === 'text') {
      const value = String(row[term.field] ?? '').toLowerCase();
      if (term.exact ? value !== term.value : !value.includes(term.value)) return false;
      continue;
    }
    const value = term.field === 'market_cap' ? row.market_cap : quoteValue(term.field, quote);
    if (value == null) return false;
    if (!compare(Number(value), term.op, term.value)) return false;
  }
  return true;
}

/** Convenience wrapper used by the page. */
export function filterRows(rows, source, quotes) {
  const parsed = parseFilter(source);
  if (parsed.error) return { rows: [], ...parsed };
  return {
    ...parsed,
    rows: rows.filter((row) => matchesFilter(row, parsed, quotes?.get(row.symbol))),
  };
}

export default { parseFilter, matchesFilter, filterRows, FILTER_EXAMPLES, FILTER_FIELDS, FilterError };
