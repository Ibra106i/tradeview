/**
 * Phase 8 script editor: pure helpers, diagnostics and documentation wiring.
 * Run: node --test scripts/test-script-editor.mjs
 *
 * The modal itself needs a browser; these tests cover what can be checked
 * headless — line numbering, snippet insertion, structured errors with line and
 * column, and that every function/example the editor offers is valid.
 */

import test from 'node:test';
import assert from 'node:assert/strict';

import { lineCount, insertSnippet, snippetFor } from '../app/web/js/script-editor.js';
import { EXPRESSION_DOCS, checkExpression, ruleError } from '../app/web/js/expr.js';
import { expressionHelpHTML } from '../app/web/js/expr-ui.js';

test('line numbers follow the number of lines', () => {
  assert.equal(lineCount(''), 1);
  assert.equal(lineCount('close > open'), 1);
  assert.equal(lineCount('a = close\nb = open\na > b'), 3);
  assert.equal(lineCount('a = close\n'), 2);
});

test('insertSnippet replaces the selection and reports the caret', () => {
  const inserted = insertSnippet('close > ', 'sma(close, 5)', 8, 8);
  assert.equal(inserted.text, 'close > sma(close, 5)');
  assert.equal(inserted.cursor, 21);

  const replaced = insertSnippet('abs close > 0', 'close', 0, 3);
  assert.equal(replaced.text, 'close close > 0');
  assert.equal(replaced.cursor, 5);

  const clamped = insertSnippet('abc', 'x', 99, 100);
  assert.equal(clamped.text, 'abcx');
});

test('snippetFor puts the caret inside the parentheses', () => {
  const snippet = snippetFor('sma');
  assert.equal(snippet.text, 'sma()');
  assert.equal(snippet.offset, 4);
  const inserted = insertSnippet('close > ', snippet.text, 8);
  assert.equal(inserted.text, 'close > sma()');
  const caret = 8 + snippet.offset;
  assert.equal(inserted.text.slice(caret - 1, caret + 1), '()');
});

test('checkExpression reports line and column for a script error', () => {
  const bad = 'fast = sma(close, 5)\nclose > ';
  const result = checkExpression(bad);
  assert.equal(result.ok, false);
  assert.equal(result.line, 2);
  assert.match(result.message, /line 2/);

  const catches = checkExpression('fast = sma(close, 5)\nclose > fast');
  assert.equal(catches.ok, true);
  assert.equal(catches.line, null);

  const empty = checkExpression('   ');
  assert.equal(empty.ok, false);
  assert.equal(empty.message, 'expression is empty');
});

test('every function and example the editor offers is valid', () => {
  for (const doc of EXPRESSION_DOCS.functions) {
    const name = doc.signature.slice(0, doc.signature.indexOf('('));
    assert.equal(snippetFor(name).text, `${name}()`);
  }
  for (const example of EXPRESSION_DOCS.examples) {
    assert.equal(ruleError(example), null, `example failed: ${example}`);
  }
  for (const example of EXPRESSION_DOCS.examples) {
    assert.equal(checkExpression(example).ok, true, `check failed: ${example}`);
  }
});

test('help panel documents scripts and the editor', () => {
  const html = expressionHelpHTML();
  assert.match(html, /Scripts/);
  assert.match(html, /script editor/);
});
