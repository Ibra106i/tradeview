/* The shared expression language, in the browser.
 *
 * This is a line-for-line port of `app/services/expr.py`, used for instant
 * validation in the alert manager, the backtest rules and the screener rule box.
 * The **server is still the only judge** for stored alerts, backtests and screen
 * results; this module exists so a typo is caught before a round trip, and a
 * parity test (`scripts/test-expr-parity.mjs`) keeps the two implementations
 * identical bar by bar.
 *
 * Grammar:
 *   series:  open high low close volume hl2 hlc3 ohlc4
 *   funcs:   sma ema rsi atr highest lowest abs min max cross_above cross_below
 *   ops:     + - * /  > < >= <= == !=  and or not
 *
 * Deliberately not eval(): a hand-written tokenizer and recursive-descent parser
 * admit only the constructs above, and length/depth/period are bounded.
 */

export const MAX_EXPRESSION_LENGTH = 400;
export const MAX_DEPTH = 24;
export const MAX_PERIOD = 1000;

export const SERIES_NAMES = [
  'open', 'high', 'low', 'close', 'volume', 'hl2', 'hlc3', 'ohlc4',
];

export const FUNCTIONS = [
  'sma', 'ema', 'rsi', 'atr', 'highest', 'lowest',
  'abs', 'min', 'max', 'cross_above', 'cross_below',
];

const OPERATORS = ['>=', '<=', '==', '!=', '>', '<', '+', '-', '*', '/', '(', ')', ','];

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
    { signature: 'rsi(period)  ·  rsi(series, period)', hint: 'Wilder RSI. The one-argument form uses close.' },
    { signature: 'atr(period)', hint: 'Wilder average true range of the bars.' },
    { signature: 'highest(series, period)', hint: 'Rolling maximum over the last period bars.' },
    { signature: 'lowest(series, period)', hint: 'Rolling minimum over the last period bars.' },
    { signature: 'abs(x)', hint: 'Absolute value.' },
    { signature: 'min(a, b)', hint: 'Smaller of two numbers, bar by bar.' },
    { signature: 'max(a, b)', hint: 'Larger of two numbers, bar by bar.' },
    { signature: 'cross_above(a, b)', hint: 'True on the bar a moves from at-or-below b to above b.' },
    { signature: 'cross_below(a, b)', hint: 'True on the bar a moves from at-or-above b to below b.' },
  ],
  operators: [
    '+  -  *  /',
    '>  <  >=  <=  ==  !=',
    'and  or  not',
    'parentheses and commas group calls and arithmetic',
  ],
  examples: [
    'rsi(close, 14) < 30',
    'close > sma(close, 50) and volume > sma(volume, 20) * 2',
    'cross_above(close, ema(close, 200))',
    'close > sma(close, 20) + atr(14)',
  ],
};

export class ExprError extends Error {
  constructor(message) {
    super(message);
    this.name = 'ExprError';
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
  const n = source.length;
  while (i < n) {
    const ch = source[i];
    if (/\s/.test(ch)) {
      i += 1;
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
      if (!Number.isFinite(value)) throw new ExprError(`bad number ${JSON.stringify(raw)}`);
      tokens.push({ kind: 'num', value });
      i = j;
      continue;
    }
    if (isNameStart(ch)) {
      let j = i;
      while (j < n && isNamePart(source[j])) j += 1;
      tokens.push({ kind: 'name', value: source.slice(i, j).toLowerCase() });
      i = j;
      continue;
    }
    let op = null;
    for (const candidate of OPERATORS) {
      if (source.startsWith(candidate, i)) {
        op = candidate;
        break;
      }
    }
    if (!op) throw new ExprError(`unexpected character ${JSON.stringify(ch)}`);
    tokens.push({ kind: 'op', value: op });
    i += op.length;
  }
  tokens.push({ kind: 'end', value: '' });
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
  }

  peek() {
    return this.tokens[this.pos];
  }

  take() {
    const token = this.tokens[this.pos];
    this.pos += 1;
    return token;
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
      throw new ExprError(`expected ${JSON.stringify(op)}`);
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
    const node = this.parseOr();
    const token = this.peek();
    if (token.kind !== 'end') {
      throw new ExprError(`unexpected ${JSON.stringify(token.value)}`);
    }
    return node;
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
      if (['and', 'or', 'not'].includes(token.value)) {
        throw new ExprError(`${JSON.stringify(token.value)} is a keyword, not a value`);
      }
      if (this.acceptOp('(')) {
        const args = [];
        if (!this.acceptOp(')')) {
          args.push(this.parseOr());
          while (this.acceptOp(',')) args.push(this.parseOr());
          this.expectOp(')');
        }
        return { type: 'call', name: token.value, args };
      }
      return { type: 'series', name: token.value };
    }
    throw new ExprError(`unexpected ${JSON.stringify(token.value)}`);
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
  if (node.type === 'num') return { kind: 'num', values: new Array(n).fill(node.value) };
  if (node.type === 'series') return { kind: 'num', values: ctx.field(node.name) };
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

  if (['sma', 'ema', 'highest', 'lowest', 'rsi'].includes(name)) {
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
    if (name === 'rsi') return { kind: 'num', values: rsi(values, period) };
    return { kind: 'num', values: rollingExtreme(values, period, name === 'highest') };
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

export default {
  MAX_EXPRESSION_LENGTH,
  MAX_DEPTH,
  MAX_PERIOD,
  SERIES_NAMES,
  FUNCTIONS,
  EXPRESSION_DOCS,
  ExprError,
  parse,
  evaluateRaw,
  evaluateSeries,
  validateExpression,
  ruleError,
};
