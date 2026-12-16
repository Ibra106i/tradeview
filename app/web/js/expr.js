/* The shared expression language, in the browser.
 *
 * This is a line-for-line port of `app/services/expr.py`, used for instant
 * validation in the alert manager, the backtest rules, the screener rule box
 * and the script editor. The **server is still the only judge** for stored
 * alerts, backtests and screen results; this module exists so a typo is caught
 * before a round trip, and a parity test (`scripts/test-expr-parity.mjs`) keeps
 * the two implementations identical bar by bar.
 *
 * Grammar:
 *   series:  open high low close volume hl2 hlc3 ohlc4
 *   funcs:   sma ema wma rsi atr highest lowest stdev sum change roc bb_upper bb_lower abs min max cross_above cross_below if nz pow sqrt floor ceil round sign
 *   ops:     + - * /  > < >= <= == !=  and or not
 *   script:  name = expression lines, then one final condition; newline or ;
 *            separates lines; // and # start a comment
 *
 * Deliberately not eval(): a hand-written tokenizer and recursive-descent parser
 * admit only the constructs above, and length/depth/statements/period are bounded.
 */

export const MAX_EXPRESSION_LENGTH = 2000;
export const MAX_DEPTH = 24;
export const MAX_PERIOD = 1000;
export const MAX_STATEMENTS = 24;
export const MAX_VARIABLES = 16;

export const SERIES_NAMES = [
  'open', 'high', 'low', 'close', 'volume', 'hl2', 'hlc3', 'ohlc4',
];

export const FUNCTIONS = [
  'sma', 'ema', 'wma', 'rsi', 'atr', 'highest', 'lowest',
  'stdev', 'sum', 'change', 'roc', 'bb_upper', 'bb_lower',
  'abs', 'min', 'max', 'cross_above', 'cross_below',
  'if', 'nz', 'pow', 'sqrt', 'floor', 'ceil', 'round', 'sign',
];

const KEYWORDS = ['and', 'or', 'not'];
const OPERATORS = ['>=', '<=', '==', '!=', '>', '<', '+', '-', '*', '/', '(', ')', ',', '='];

/* Human-facing reference, rendered by expr-ui.js. Kept next to the grammar so a
 * new function cannot be added without updating the docs (a test checks this). */
export const EXPRESSION_DOCS = {
  series: [
    { name: 'open', label: 'Open' },
    { name: 'high', label: 'High' },
    { name: 'low', label: 'Low' },
    { name: 'close', label: 'Close / price' },
    { name: 'volume', label: 'Volume' },
    { name: 'hl2', label: '(high + low) / 2' },
    { name: 'hlc3', label: '(high + low + close) / 3' },
    { name: 'ohlc4', label: '(open + high + low + close) / 4' },
  ],
  functions: [
    { signature: 'sma(series, period)', hint: 'Simple moving average.' },
    { signature: 'ema(series, period)', hint: 'Exponential moving average, seeded with the first SMA.' },
    { signature: 'wma(series, period)', hint: 'Linearly weighted moving average; newest bar has the largest weight.' },
    { signature: 'stdev(series, period)', hint: 'Population standard deviation over the period.' },
    { signature: 'sum(series, period)', hint: 'Rolling sum of the last period bars.' },
    { signature: 'change(series, period)', hint: 'Difference from the value period bars ago.' },
    { signature: 'roc(series, period)', hint: 'Rate of change in percent over period bars.' },
    { signature: 'bb_upper(series, period, mult)', hint: 'Bollinger upper band: SMA plus mult times standard deviation.' },
    { signature: 'bb_lower(series, period, mult)', hint: 'Bollinger lower band: SMA minus mult times standard deviation.' },
    { signature: 'rsi(period)  ·  rsi(series, period)', hint: 'Wilder RSI. The one-argument form uses close.' },
    { signature: 'atr(period)', hint: 'Wilder average true range of the bars.' },
    { signature: 'highest(series, period)', hint: 'Rolling maximum over the last period bars.' },
    { signature: 'lowest(series, period)', hint: 'Rolling minimum over the last period bars.' },
    { signature: 'abs(x)', hint: 'Absolute value.' },
    { signature: 'min(a, b)', hint: 'Smaller of two numbers, bar by bar.' },
    { signature: 'max(a, b)', hint: 'Larger of two numbers, bar by bar.' },
    { signature: 'cross_above(a, b)', hint: 'True on the bar a moves from at-or-below b to above b.' },
    { signature: 'cross_below(a, b)', hint: 'True on the bar a moves from at-or-above b to below b.' },
    { signature: 'if(condition, a, b)', hint: 'Chosen value: a when the comparison is true, else b.' },
    { signature: 'nz(value, fallback)', hint: 'Replaces unknown (null) values; fallback defaults to 0.' },
    { signature: 'pow(base, exponent)', hint: 'base raised to exponent, bar by bar.' },
    { signature: 'sqrt(value)', hint: 'Square root; unknown when the value is negative.' },
    { signature: 'floor(value)', hint: 'Largest whole number at or below the value.' },
    { signature: 'ceil(value)', hint: 'Smallest whole number at or above the value.' },
    { signature: 'round(value)', hint: 'Nearest whole number; halves round up.' },
    { signature: 'sign(value)', hint: '-1, 0 or 1 for the sign of the value.' },
  ],
  operators: [
    '+  -  *  /',
    '>  <  >=  <=  ==  !=',
    'and  or  not',
    'parentheses and commas group calls and arithmetic',
  ],
  scripts: [
    'A script is several lines: assign a value with name = expression, then end with one condition.',
    'Separate lines with a newline or a semicolon (;). Comments start with // or #.',
    'Variables can hold a number series or a true/false comparison; names cannot match a series or function.',
  ],
  examples: [
    'rsi(close, 14) < 30',
    'close > sma(close, 50) and volume > sma(volume, 20) * 2',
    'cross_above(close, ema(close, 200))',
    'close > sma(close, 20) + atr(14)',
    'close > bb_upper(close, 20, 2)',
    'roc(close, 10) > 5 and volume > sum(volume, 10) / 10',
    'fast = sma(close, 12)\nslow = sma(close, 26)\ncross_above(fast, slow)',
    'zone = if(close > open, high, low)\nclose >= nz(zone, close)',
  ],
};

export class ExprError extends Error {
  constructor(message, line = null, column = null) {
    super(message);
    this.name = 'ExprError';
    this.line = line;
    this.column = column;
  }
}

/* ------------------------------------------------------------------ tokenizer */
function isDigit(ch) {
  return ch >= '0' && ch <= '9';
}

function isNameStart(ch) {
  return (ch >= 'a' && ch <= 'z') || (ch >= 'A' && ch <= 'Z') || ch === '_';
}

function isNamePart(ch) {
  return isNameStart(ch) || isDigit(ch);
}

function tokenize(source) {
  const tokens = [];
  let i = 0;
  let line = 1;
  let column = 1;
  const n = source.length;
  while (i < n) {
    const ch = source[i];
    if (ch === '\n') {
      tokens.push({ kind: 'sep', value: '\n', line, column });
      i += 1;
      line += 1;
      column = 1;
      continue;
    }
    if (/\s/.test(ch)) {
      i += 1;
      column += 1;
      continue;
    }
    if (ch === '#' || (ch === '/' && i + 1 < n && source[i + 1] === '/')) {
      while (i < n && source[i] !== '\n') {
        i += 1;
        column += 1;
      }
      continue;
    }
    if (isDigit(ch) || (ch === '.' && i + 1 < n && isDigit(source[i + 1]))) {
      let j = i;
      let seenDot = false;
      while (j < n && (isDigit(source[j]) || source[j] === '.')) {
        if (source[j] === '.') {
          if (seenDot) break;
          seenDot = true;
        }
        j += 1;
      }
      const raw = source.slice(i, j);
      const value = Number(raw);
      if (!Number.isFinite(value)) {
        throw new ExprError(`bad number ${JSON.stringify(raw)} (line ${line}, column ${column})`, line, column);
      }
      tokens.push({ kind: 'num', value, line, column });
      column += j - i;
      i = j;
      continue;
    }
    if (isNameStart(ch)) {
      let j = i;
      while (j < n && isNamePart(source[j])) j += 1;
      tokens.push({ kind: 'name', value: source.slice(i, j).toLowerCase(), line, column });
      column += j - i;
      i = j;
      continue;
    }
    if (ch === ';') {
      tokens.push({ kind: 'sep', value: ';', line, column });
      i += 1;
      column += 1;
      continue;
    }
    let op = null;
    for (const candidate of OPERATORS) {
      if (source.startsWith(candidate, i)) {
        op = candidate;
        break;
      }
    }
    if (!op) {
      throw new ExprError(`unexpected character ${JSON.stringify(ch)} (line ${line}, column ${column})`, line, column);
    }
    tokens.push({ kind: 'op', value: op, line, column });
    column += op.length;
    i += op.length;
  }
  tokens.push({ kind: 'end', value: '', line, column });
  return tokens;
}

/* --------------------------------------------------------------------- parser */
class Parser {
  constructor(source) {
    if (!source || !source.trim()) throw new ExprError('expression is empty');
    if (source.length > MAX_EXPRESSION_LENGTH) {
      throw new ExprError(`expression is longer than ${MAX_EXPRESSION_LENGTH} characters`);
    }
    this.tokens = tokenize(source);
    this.pos = 0;
    this.depth = 0;
    this.names = new Set();
  }

  peek() {
    return this.tokens[this.pos];
  }

  take() {
    const token = this.tokens[this.pos];
    this.pos += 1;
    return token;
  }

  error(message) {
    const token = this.peek();
    return new ExprError(`${message} (line ${token.line}, column ${token.column})`, token.line, token.column);
  }

  acceptOp(...ops) {
    const token = this.peek();
    if (token.kind === 'op' && ops.includes(token.value)) {
      this.pos += 1;
      return token.value;
    }
    return null;
  }

  acceptName(...names) {
    const token = this.peek();
    if (token.kind === 'name' && names.includes(token.value)) {
      this.pos += 1;
      return token.value;
    }
    return null;
  }

  expectOp(op) {
    const token = this.take();
    if (token.kind !== 'op' || token.value !== op) {
      throw new ExprError(
        `expected ${JSON.stringify(op)} (line ${token.line}, column ${token.column})`,
        token.line,
        token.column,
      );
    }
  }

  enter() {
    this.depth += 1;
    if (this.depth > MAX_DEPTH) throw new ExprError('expression is nested too deeply');
  }

  leave() {
    this.depth -= 1;
  }

  parse() {
    const statements = [];
    for (;;) {
      while (this.peek().kind === 'sep') this.take();
      if (this.peek().kind === 'end') break;
      statements.push(this.parseStatement());
      const kind = this.peek().kind;
      if (kind === 'sep') {
        while (this.peek().kind === 'sep') this.take();
      } else if (kind !== 'end') {
        throw this.error(`unexpected ${JSON.stringify(this.peek().value)}`);
      }
    }
    if (!statements.length) throw new ExprError('expression is empty');
    if (statements.length > MAX_STATEMENTS) {
      throw new ExprError(`script has more than ${MAX_STATEMENTS} statements`);
    }
    for (const statement of statements.slice(0, -1)) {
      if (statement.type !== 'assign') {
        throw new ExprError(
          'only the last line can be a condition; assign earlier lines with name = expression',
        );
      }
    }
    const final = statements[statements.length - 1];
    if (final.type === 'assign') {
      throw new ExprError('script must end with a condition, not an assignment');
    }
    if (statements.length === 1) return final;
    return { type: 'program', assignments: statements.slice(0, -1), body: final };
  }

  parseStatement() {
    const token = this.peek();
    if (token.kind === 'name') {
      const next = this.tokens[this.pos + 1];
      if (next.kind === 'op' && next.value === '=') {
        this.take();
        this.take();
        const name = token.value;
        if (KEYWORDS.includes(name)) {
          throw new ExprError(
            `${JSON.stringify(name)} is a keyword, not a variable name (line ${token.line}, column ${token.column})`,
            token.line,
            token.column,
          );
        }
        if (SERIES_NAMES.includes(name)) {
          throw new ExprError(
            `${JSON.stringify(name)} is a series name, not a variable name (line ${token.line}, column ${token.column})`,
            token.line,
            token.column,
          );
        }
        if (FUNCTIONS.includes(name)) {
          throw new ExprError(
            `${JSON.stringify(name)} is a function name, not a variable name (line ${token.line}, column ${token.column})`,
            token.line,
            token.column,
          );
        }
        if (this.names.has(name)) {
          throw new ExprError(
            `variable ${JSON.stringify(name)} is already defined (line ${token.line}, column ${token.column})`,
            token.line,
            token.column,
          );
        }
        if (this.names.size >= MAX_VARIABLES) {
          throw new ExprError(`script has more than ${MAX_VARIABLES} variables`);
        }
        this.names.add(name);
        const after = this.peek();
        if (after.kind === 'end' || after.kind === 'sep') {
          throw this.error(`expected an expression after ${JSON.stringify(name)} =`);
        }
        return { type: 'assign', name, value: this.parseOr() };
      }
    }
    return this.parseOr();
  }

  parseOr() {
    let node = this.parseAnd();
    while (this.acceptName('or')) node = { type: 'or', left: node, right: this.parseAnd() };
    return node;
  }

  parseAnd() {
    let node = this.parseNot();
    while (this.acceptName('and')) node = { type: 'and', left: node, right: this.parseNot() };
    return node;
  }

  parseNot() {
    if (this.acceptName('not')) {
      this.enter();
      try {
        return { type: 'not', value: this.parseNot() };
      } finally {
        this.leave();
      }
    }
    return this.parseComparison();
  }

  parseComparison() {
    const node = this.parseAdditive();
    const op = this.acceptOp('>', '<', '>=', '<=', '==', '!=');
    if (op) return { type: 'cmp', op, left: node, right: this.parseAdditive() };
    return node;
  }

  parseAdditive() {
    let node = this.parseTerm();
    for (;;) {
      const op = this.acceptOp('+', '-');
      if (!op) return node;
      node = { type: 'bin', op, left: node, right: this.parseTerm() };
    }
  }

  parseTerm() {
    let node = this.parseUnary();
    for (;;) {
      const op = this.acceptOp('*', '/');
      if (!op) return node;
      node = { type: 'bin', op, left: node, right: this.parseUnary() };
    }
  }

  parseUnary() {
    if (this.acceptOp('-')) {
      this.enter();
      try {
        return { type: 'neg', value: this.parseUnary() };
      } finally {
        this.leave();
      }
    }
    return this.parsePrimary();
  }

  parsePrimary() {
    const token = this.take();
    if (token.kind === 'num') return { type: 'num', value: token.value };
    if (token.kind === 'op' && token.value === '(') {
      this.enter();
      let node;
      try {
        node = this.parseOr();
      } finally {
        this.leave();
      }
      this.expectOp(')');
      return node;
    }
    if (token.kind === 'name') {
      if (KEYWORDS.includes(token.value)) {
        throw new ExprError(
          `${JSON.stringify(token.value)} is a keyword, not a value (line ${token.line}, column ${token.column})`,
          token.line,
          token.column,
        );
      }
      if (this.acceptOp('(')) {
        this.enter();
        let args;
        try {
          args = [];
          if (!this.acceptOp(')')) {
            args.push(this.parseOr());
            while (this.acceptOp(',')) args.push(this.parseOr());
            this.expectOp(')');
          }
        } finally {
          this.leave();
        }
        return { type: 'call', name: token.value, args };
      }
      return { type: 'series', name: token.value };
    }
    if (token.kind === 'sep') throw this.error('unexpected end of line');
    throw new ExprError(
      `unexpected ${JSON.stringify(token.value)} (line ${token.line}, column ${token.column})`,
      token.line,
      token.column,
    );
  }
}

export function parse(source) {
  return new Parser(source).parse();
}

/* ------------------------------------------------------------------ evaluator */
function fieldValue(bar, name) {
  const raw = bar == null ? undefined : bar[name];
  if (raw == null) return 0;
  const value = Number(raw);
  return Number.isFinite(value) ? value : 0;
}

class Context {
  constructor(bars) {
    this.bars = bars;
    this.n = bars.length;
    this.cache = new Map();
    this.vars = new Map();
  }

  field(name) {
    if (this.cache.has(name)) return this.cache.get(name);
    let values;
    if (['open', 'high', 'low', 'close', 'volume'].includes(name)) {
      values = this.bars.map((bar) => fieldValue(bar, name));
    } else if (name === 'hl2') {
      values = this.bars.map((bar) => (fieldValue(bar, 'high') + fieldValue(bar, 'low')) / 2);
    } else if (name === 'hlc3') {
      values = this.bars.map(
        (bar) => (fieldValue(bar, 'high') + fieldValue(bar, 'low') + fieldValue(bar, 'close')) / 3,
      );
    } else if (name === 'ohlc4') {
      values = this.bars.map(
        (bar) => (
          fieldValue(bar, 'open') + fieldValue(bar, 'high')
          + fieldValue(bar, 'low') + fieldValue(bar, 'close')
        ) / 4,
      );
    } else {
      throw new ExprError(`unknown series ${JSON.stringify(name)}; use one of ${SERIES_NAMES.join(', ')}`);
    }
    this.cache.set(name, values);
    return values;
  }
}

function numeric(kind, values, label) {
  if (kind !== 'num') throw new ExprError(`${label} needs a numeric series, not a boolean comparison`);
  return values;
}

function periodOf(kind, values, label) {
  const series = numeric(kind, values, label);
  const known = series.filter((value) => value !== null);
  if (!known.length) throw new ExprError(`${label} needs a constant period`);
  const first = known[0];
  if (known.some((value) => Math.abs(value - first) > 1e-9)) {
    throw new ExprError(`${label} must be a constant`);
  }
  if (Math.abs(first - Math.round(first)) > 1e-9) {
    throw new ExprError(`${label} must be a whole number`);
  }
  const period = Math.round(first);
  if (!(period >= 1 && period <= MAX_PERIOD)) {
    throw new ExprError(`${label} must be between 1 and ${MAX_PERIOD}`);
  }
  return period;
}

function wma(values, period) {
  const n = values.length;
  const out = new Array(n).fill(null);
  const weightSum = (period * (period + 1)) / 2;
  for (let i = period - 1; i < n; i += 1) {
    const window = values.slice(i - period + 1, i + 1);
    if (window.some((value) => value === null)) continue;
    let total = 0;
    for (let w = 0; w < period; w += 1) total += window[w] * (w + 1);
    out[i] = total / weightSum;
  }
  return out;
}

function stdev(values, period) {
  const n = values.length;
  const out = new Array(n).fill(null);
  for (let i = period - 1; i < n; i += 1) {
    const window = values.slice(i - period + 1, i + 1);
    if (window.some((value) => value === null)) continue;
    const mean = window.reduce((sum, value) => sum + value, 0) / period;
    const variance = window.reduce((sum, value) => sum + (value - mean) ** 2, 0) / period;
    out[i] = Math.sqrt(variance);
  }
  return out;
}

function rollingSum(values, period) {
  const n = values.length;
  const out = new Array(n).fill(null);
  let total = 0;
  let count = 0;
  for (let i = 0; i < n; i += 1) {
    const value = values[i];
    if (value === null) continue;
    total += value;
    count += 1;
    if (i >= period) {
      const old = values[i - period];
      if (old !== null) {
        total -= old;
        count -= 1;
      }
    }
    if (i >= period - 1 && count === period) out[i] = total;
  }
  return out;
}

function changeSeries(values, period, pct) {
  const n = values.length;
  const out = new Array(n).fill(null);
  for (let i = period; i < n; i += 1) {
    const previous = values[i - period];
    const current = values[i];
    if (previous === null || current === null) continue;
    if (pct) {
      if (previous === 0) continue;
      out[i] = ((current - previous) / previous) * 100;
    } else {
      out[i] = current - previous;
    }
  }
  return out;
}

function constantOf(kind, values, label) {
  const series = numeric(kind, values, label);
  const known = series.filter((value) => value !== null);
  if (!known.length) throw new ExprError(`${label} needs a constant`);
  const first = known[0];
  if (known.some((value) => Math.abs(value - first) > 1e-9)) {
    throw new ExprError(`${label} must be a constant`);
  }
  return Number(first);
}

function rollingMean(values, period) {
  const n = values.length;
  const out = new Array(n).fill(null);
  let total = 0;
  let count = 0;
  for (let i = 0; i < n; i += 1) {
    const value = values[i];
    if (value === null) continue;
    total += value;
    count += 1;
    if (i >= period) {
      const old = values[i - period];
      if (old !== null) {
        total -= old;
        count -= 1;
      }
    }
    if (i >= period - 1 && count === period) out[i] = total / period;
  }
  return out;
}

function ema(values, period) {
  const n = values.length;
  const out = new Array(n).fill(null);
  const k = 2 / (period + 1);
  let prev = null;
  let seed = 0;
  let count = 0;
  for (let i = 0; i < n; i += 1) {
    const value = values[i];
    if (value === null) {
      out[i] = prev;
      continue;
    }
    if (prev === null) {
      seed += value;
      count += 1;
      if (count === period) {
        prev = seed / period;
        out[i] = prev;
      }
      continue;
    }
    prev = value * k + prev * (1 - k);
    out[i] = prev;
  }
  return out;
}

function rma(values, period) {
  const n = values.length;
  const out = new Array(n).fill(null);
  let prev = null;
  let seed = 0;
  let count = 0;
  for (let i = 0; i < n; i += 1) {
    const value = values[i];
    if (value === null) {
      out[i] = prev;
      continue;
    }
    if (prev === null) {
      seed += value;
      count += 1;
      if (count === period) {
        prev = seed / period;
        out[i] = prev;
      }
      continue;
    }
    prev = (prev * (period - 1) + value) / period;
    out[i] = prev;
  }
  return out;
}

function rsi(values, period) {
  const n = values.length;
  const out = new Array(n).fill(null);
  if (n < period + 1 || values.some((value) => value === null)) return out;
  let gain = 0;
  let loss = 0;
  for (let i = 1; i <= period; i += 1) {
    const delta = values[i] - values[i - 1];
    if (delta >= 0) gain += delta;
    else loss -= delta;
  }
  let avgGain = gain / period;
  let avgLoss = loss / period;
  out[period] = avgLoss === 0 ? 100 : 100 - 100 / (1 + avgGain / avgLoss);
  for (let i = period + 1; i < n; i += 1) {
    const delta = values[i] - values[i - 1];
    gain = delta > 0 ? delta : 0;
    loss = delta < 0 ? -delta : 0;
    avgGain = (avgGain * (period - 1) + gain) / period;
    avgLoss = (avgLoss * (period - 1) + loss) / period;
    out[i] = avgLoss === 0 ? 100 : 100 - 100 / (1 + avgGain / avgLoss);
  }
  return out;
}

function trueRange(bars) {
  const out = [];
  for (let i = 0; i < bars.length; i += 1) {
    const high = fieldValue(bars[i], 'high');
    const low = fieldValue(bars[i], 'low');
    if (i === 0) {
      out.push(high - low);
      continue;
    }
    const prevClose = fieldValue(bars[i - 1], 'close');
    out.push(Math.max(high - low, Math.abs(high - prevClose), Math.abs(low - prevClose)));
  }
  return out;
}

function atr(bars, period) {
  if (!bars.length) return [];
  return [null, ...rma(trueRange(bars).slice(1), period)];
}

function rollingExtreme(values, period, hi) {
  const n = values.length;
  const out = new Array(n).fill(null);
  for (let i = period - 1; i < n; i += 1) {
    const window = values.slice(i - period + 1, i + 1);
    if (window.some((value) => value === null)) continue;
    out[i] = hi ? Math.max(...window) : Math.min(...window);
  }
  return out;
}

function binaryNumeric(op, left, right, n) {
  const out = new Array(n).fill(null);
  for (let i = 0; i < n; i += 1) {
    const a = left[i];
    const b = right[i];
    if (a === null || b === null) continue;
    if (op === '+') out[i] = a + b;
    else if (op === '-') out[i] = a - b;
    else if (op === '*') out[i] = a * b;
    else if (op === '/') out[i] = b === 0 ? null : a / b;
  }
  return out;
}

function binaryBool(op, left, right, n) {
  const out = new Array(n).fill(null);
  for (let i = 0; i < n; i += 1) {
    const a = left[i];
    const b = right[i];
    if (a === null || b === null) continue;
    out[i] = op === 'and' ? (a && b) : (a || b);
  }
  return out;
}

const COMPARE = {
  '>': (a, b) => a > b,
  '<': (a, b) => a < b,
  '>=': (a, b) => a >= b,
  '<=': (a, b) => a <= b,
  '==': (a, b) => a === b,
  '!=': (a, b) => a !== b,
};

function compare(op, left, right, n) {
  const fn = COMPARE[op];
  const out = new Array(n).fill(null);
  for (let i = 0; i < n; i += 1) {
    const a = left[i];
    const b = right[i];
    if (a === null || b === null) continue;
    out[i] = Boolean(fn(a, b));
  }
  return out;
}

function cross(left, right, n, up) {
  const out = new Array(n).fill(null);
  for (let i = 1; i < n; i += 1) {
    const a0 = left[i - 1];
    const b0 = right[i - 1];
    const a1 = left[i];
    const b1 = right[i];
    if (a0 === null || b0 === null || a1 === null || b1 === null) continue;
    out[i] = up ? (a0 <= b0 && a1 > b1) : (a0 >= b0 && a1 < b1);
  }
  return out;
}

function evalNode(node, ctx) {
  const n = ctx.n;
  if (node.type === 'program') {
    for (const statement of node.assignments) {
      ctx.vars.set(statement.name, evalNode(statement.value, ctx));
    }
    return evalNode(node.body, ctx);
  }
  if (node.type === 'num') return { kind: 'num', values: new Array(n).fill(node.value) };
  if (node.type === 'series') {
    if (ctx.vars.has(node.name)) return ctx.vars.get(node.name);
    return { kind: 'num', values: ctx.field(node.name) };
  }
  if (node.type === 'neg') {
    const { kind, values } = evalNode(node.value, ctx);
    return {
      kind: 'num',
      values: numeric(kind, values, 'negation').map((value) => (value === null ? null : -value)),
    };
  }
  if (node.type === 'bin') {
    const left = evalNode(node.left, ctx);
    const right = evalNode(node.right, ctx);
    if (left.values.length !== n || right.values.length !== n) {
      throw new ExprError('series length mismatch');
    }
    return {
      kind: 'num',
      values: binaryNumeric(
        node.op,
        numeric(left.kind, left.values, node.op),
        numeric(right.kind, right.values, node.op),
        n,
      ),
    };
  }
  if (node.type === 'cmp') {
    const left = evalNode(node.left, ctx);
    const right = evalNode(node.right, ctx);
    return {
      kind: 'bool',
      values: compare(
        node.op,
        numeric(left.kind, left.values, node.op),
        numeric(right.kind, right.values, node.op),
        n,
      ),
    };
  }
  if (node.type === 'and' || node.type === 'or') {
    const left = evalNode(node.left, ctx);
    const right = evalNode(node.right, ctx);
    if (left.kind !== 'bool' || right.kind !== 'bool') {
      throw new ExprError(`${node.type} needs two comparisons`);
    }
    return { kind: 'bool', values: binaryBool(node.type, left.values, right.values, n) };
  }
  if (node.type === 'not') {
    const inner = evalNode(node.value, ctx);
    if (inner.kind !== 'bool') throw new ExprError('not needs a comparison');
    return {
      kind: 'bool',
      values: inner.values.map((value) => (value === null ? null : !value)),
    };
  }
  if (node.type === 'call') return evalCall(node.name, node.args, ctx);
  throw new ExprError(`unknown node ${JSON.stringify(node.type)}`);
}

function evalCall(name, argNodes, ctx) {
  if (!FUNCTIONS.includes(name)) {
    throw new ExprError(`unknown function ${JSON.stringify(name)}; use one of ${FUNCTIONS.join(', ')}`);
  }
  const n = ctx.n;
  const args = argNodes.map((arg) => evalNode(arg, ctx));

  if (['sma', 'ema', 'wma', 'highest', 'lowest', 'stdev', 'sum', 'rsi'].includes(name)) {
    let source;
    let period;
    if (name === 'rsi' && args.length === 1) {
      source = { kind: 'num', values: ctx.field('close') };
      period = periodOf(args[0].kind, args[0].values, 'rsi period');
    } else if (args.length === 2) {
      source = args[0];
      period = periodOf(args[1].kind, args[1].values, `${name} period`);
    } else {
      throw new ExprError(
        `${name} takes (series, period)${name === 'rsi' ? ' or (period)' : ''}`,
      );
    }
    const values = numeric(source.kind, source.values, name);
    if (name === 'sma') return { kind: 'num', values: rollingMean(values, period) };
    if (name === 'ema') return { kind: 'num', values: ema(values, period) };
    if (name === 'wma') return { kind: 'num', values: wma(values, period) };
    if (name === 'rsi') return { kind: 'num', values: rsi(values, period) };
    if (name === 'stdev') return { kind: 'num', values: stdev(values, period) };
    if (name === 'sum') return { kind: 'num', values: rollingSum(values, period) };
    return { kind: 'num', values: rollingExtreme(values, period, name === 'highest') };
  }

  if (name === 'change' || name === 'roc') {
    if (args.length !== 2) throw new ExprError(`${name} takes (series, period)`);
    const values = numeric(args[0].kind, args[0].values, name);
    const period = periodOf(args[1].kind, args[1].values, `${name} period`);
    return { kind: 'num', values: changeSeries(values, period, name === 'roc') };
  }

  if (name === 'bb_upper' || name === 'bb_lower') {
    if (args.length !== 3) {
      throw new ExprError(`${name} takes (series, period, multiplier)`);
    }
    const values = numeric(args[0].kind, args[0].values, name);
    const period = periodOf(args[1].kind, args[1].values, `${name} period`);
    const multiplier = constantOf(args[2].kind, args[2].values, `${name} multiplier`);
    if (multiplier <= 0) throw new ExprError(`${name} multiplier must be greater than zero`);
    const mean = rollingMean(values, period);
    const deviation = stdev(values, period);
    const out = new Array(n).fill(null);
    for (let i = 0; i < n; i += 1) {
      if (mean[i] === null || deviation[i] === null) continue;
      out[i] = name === 'bb_upper'
        ? mean[i] + multiplier * deviation[i]
        : mean[i] - multiplier * deviation[i];
    }
    return { kind: 'num', values: out };
  }

  if (name === 'atr') {
    if (args.length !== 1) throw new ExprError('atr takes (period)');
    const period = periodOf(args[0].kind, args[0].values, 'atr period');
    return { kind: 'num', values: atr(ctx.bars, period) };
  }

  if (['abs', 'min', 'max'].includes(name)) {
    const expected = name === 'abs' ? 1 : 2;
    if (args.length !== expected) {
      throw new ExprError(`${name} takes ${expected} numeric argument(s)`);
    }
    const values = args.map((arg) => numeric(arg.kind, arg.values, name));
    if (name === 'abs') {
      return {
        kind: 'num',
        values: values[0].map((value) => (value === null ? null : Math.abs(value))),
      };
    }
    const [left, right] = values;
    const out = new Array(n).fill(null);
    for (let i = 0; i < n; i += 1) {
      const a = left[i];
      const b = right[i];
      if (a === null || b === null) continue;
      out[i] = name === 'min' ? Math.min(a, b) : Math.max(a, b);
    }
    return { kind: 'num', values: out };
  }

  if (name === 'cross_above' || name === 'cross_below') {
    if (args.length !== 2) throw new ExprError(`${name} takes (series, series)`);
    const left = numeric(args[0].kind, args[0].values, name);
    const right = numeric(args[1].kind, args[1].values, name);
    return { kind: 'bool', values: cross(left, right, n, name === 'cross_above') };
  }

  if (name === 'if') {
    if (args.length !== 3) throw new ExprError('if takes (condition, when_true, when_false)');
    if (args[0].kind !== 'bool') throw new ExprError('if condition must be a comparison');
    const cond = args[0].values;
    const trueValues = numeric(args[1].kind, args[1].values, 'if');
    const falseValues = numeric(args[2].kind, args[2].values, 'if');
    const out = new Array(n).fill(null);
    for (let i = 0; i < n; i += 1) {
      if (cond[i] === null) continue;
      out[i] = cond[i] ? trueValues[i] : falseValues[i];
    }
    return { kind: 'num', values: out };
  }

  if (name === 'nz') {
    if (args.length !== 1 && args.length !== 2) {
      throw new ExprError('nz takes (value) or (value, fallback)');
    }
    const values = numeric(args[0].kind, args[0].values, 'nz');
    if (args.length === 2) {
      const fallback = numeric(args[1].kind, args[1].values, 'nz');
      return {
        kind: 'num',
        values: values.map((value, i) => (value === null ? fallback[i] : value)),
      };
    }
    return { kind: 'num', values: values.map((value) => (value === null ? 0 : value)) };
  }

  if (['sqrt', 'floor', 'ceil', 'round', 'sign'].includes(name)) {
    if (args.length !== 1) throw new ExprError(`${name} takes 1 numeric argument`);
    const values = numeric(args[0].kind, args[0].values, name);
    const out = new Array(n).fill(null);
    for (let i = 0; i < n; i += 1) {
      const value = values[i];
      if (value === null) continue;
      if (name === 'sqrt') {
        if (value < 0) continue;
        out[i] = Math.sqrt(value);
      } else if (name === 'floor') {
        out[i] = Math.floor(value);
      } else if (name === 'ceil') {
        out[i] = Math.ceil(value);
      } else if (name === 'round') {
        out[i] = Math.floor(value + 0.5);
      } else {
        out[i] = value > 0 ? 1 : (value < 0 ? -1 : 0);
      }
    }
    return { kind: 'num', values: out };
  }

  if (name === 'pow') {
    if (args.length !== 2) throw new ExprError('pow takes (base, exponent)');
    const bases = numeric(args[0].kind, args[0].values, 'pow');
    const exponents = numeric(args[1].kind, args[1].values, 'pow');
    const out = new Array(n).fill(null);
    for (let i = 0; i < n; i += 1) {
      const a = bases[i];
      const b = exponents[i];
      if (a === null || b === null) continue;
      const result = a ** b;
      if (Number.isFinite(result)) out[i] = result;
    }
    return { kind: 'num', values: out };
  }

  throw new ExprError(`unknown function ${JSON.stringify(name)}`);
}

/**
 * Typed series for any expression, numeric or boolean.
 *
 * Booleans alone cannot prove numeric parity: a small drift inside a moving
 * average survives every `>` comparison until the values happen to straddle the
 * threshold. The parity harness uses this to compare raw values bar by bar.
 */
export function evaluateRaw(expression, bars) {
  if (!bars || !bars.length) throw new ExprError('no bars to evaluate');
  return evalNode(parse(expression), new Context(bars));
}

/**
 * Evaluate a boolean expression on every bar.
 * `null` means "not known yet" and stays distinct from `false`.
 */
export function evaluateSeries(expression, bars) {
  if (!bars || !bars.length) throw new ExprError('no bars to evaluate');
  const tree = parse(expression);
  const { kind, values } = evalNode(tree, new Context(bars));
  if (kind !== 'bool') {
    throw new ExprError(
      'expression must be a comparison, cross_above/cross_below, or a combination of them',
    );
  }
  return values;
}

/** Parse and type-check exactly like `validate_expression` on the server. */
export function validateExpression(expression) {
  const bars = [0, 1, 2].map((i) => ({
    open: 100 + i,
    high: 101 + i,
    low: 99 + i,
    close: 100.5 + i,
    volume: 1000,
  }));
  evaluateSeries(expression, bars);
}

/** The first local problem with a rule, or `null` when it parses and types. */
export function ruleError(expression) {
  const text = String(expression || '').trim();
  if (!text) return 'expression is empty';
  try {
    validateExpression(text);
    return null;
  } catch (err) {
    return err instanceof Error ? err.message : String(err);
  }
}

/**
 * Structured check for the script editor: message plus 1-based line/column when
 * the parser knows the position.
 */
export function checkExpression(expression) {
  const text = String(expression || '').trim();
  if (!text) {
    return { ok: false, message: 'expression is empty', line: null, column: null };
  }
  try {
    validateExpression(text);
    return { ok: true, message: '', line: null, column: null };
  } catch (err) {
    if (err instanceof ExprError) {
      return { ok: false, message: err.message, line: err.line, column: err.column };
    }
    return { ok: false, message: err instanceof Error ? err.message : String(err), line: null, column: null };
  }
}

export default {
  MAX_EXPRESSION_LENGTH,
  MAX_DEPTH,
  MAX_PERIOD,
  MAX_STATEMENTS,
  MAX_VARIABLES,
  SERIES_NAMES,
  FUNCTIONS,
  EXPRESSION_DOCS,
  ExprError,
  parse,
  evaluateRaw,
  evaluateSeries,
  validateExpression,
  ruleError,
  checkExpression,
};
