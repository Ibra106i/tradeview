/* Full script editor for the shared expression language.
 *
 * The inline rule fields are one-line inputs. This modal gives a multi-line
 * textarea with line numbers, live local validation (line/column errors from
 * `expr.js`), and click-to-insert function and example snippets. The server
 * still re-validates everything on submit, so this only shortens the loop.
 */

import { esc, icon } from './util.js';
import { openModal } from './ui.js';
import { EXPRESSION_DOCS, FUNCTIONS, checkExpression } from './expr.js';

export function lineCount(text) {
  return Math.max(1, String(text ?? '').split('\n').length);
}

/** Insert `snippet` into `source` between `start` and `end`; returns next text and caret. */
export function insertSnippet(source, snippet, start, end = start) {
  const text = String(source ?? '');
  const from = Math.max(0, Math.min(Number.isInteger(start) ? start : text.length, text.length));
  const to = Math.max(from, Math.min(Number.isInteger(end) ? end : from, text.length));
  const next = text.slice(0, from) + snippet + text.slice(to);
  return { text: next, cursor: from + snippet.length };
}

/** Function insertion stub: `name()` with the caret between the parentheses. */
export function snippetFor(name) {
  return { text: `${name}()`, offset: name.length + 1 };
}

function functionName(signature) {
  const match = /^([a-z_][a-z0-9_]*)\s*\(/.exec(signature);
  return match ? match[1] : signature;
}

export function openScriptEditor({ title = 'Script editor', value = '', onApply } = {}) {
  const functions = (EXPRESSION_DOCS.functions || []).map((doc) => ({
    name: functionName(doc.signature),
    signature: doc.signature,
    hint: doc.hint,
  }));
  const examples = EXPRESSION_DOCS.examples || [];

  const { modal, close } = openModal(`
    <div class="modal-head">
      <div>
        <div class="modal-title">${esc(title)}</div>
        <div class="modal-sub">One grammar shared by alerts, the strategy tester and the screener. Write one condition, or assign values on earlier lines.</div>
      </div>
      <button class="icon-btn sm" data-close aria-label="Close">${icon('x')}</button>
    </div>
    <div class="script-grid">
      <div class="script-editor">
        <div class="script-gutter" id="seGutter" aria-hidden="true"></div>
        <textarea class="script-area mono" id="seArea" spellcheck="false" maxlength="2000" aria-label="Script"></textarea>
      </div>
      <div class="script-side">
        <div class="expr-help-label">Functions — click to insert</div>
        <div class="script-fns">
          ${functions.map((fn) => `<button type="button" class="script-fn" data-fn="${esc(fn.name)}" title="${esc(fn.hint)}"><code>${esc(fn.signature)}</code></button>`).join('')}
        </div>
        <div class="expr-help-label" style="margin-top:10px">Examples — click to insert</div>
        <div class="script-fns">
          ${examples.map((example) => `<button type="button" class="script-ex" data-example="${esc(example)}"><code>${esc(example)}</code></button>`).join('')}
        </div>
      </div>
    </div>
    <div class="script-status" id="seStatus" aria-live="polite"></div>
    <div class="script-foot">
      <span class="muted">Ctrl+Enter applies · Tab indents</span>
      <div class="script-actions">
        <button type="button" class="btn btn-ghost" data-cancel>Cancel</button>
        <button type="button" class="btn btn-gold" data-apply>Apply</button>
      </div>
    </div>`, { className: 'wide script-modal' });

  const area = modal.querySelector('#seArea');
  const gutter = modal.querySelector('#seGutter');
  const status = modal.querySelector('#seStatus');
  const applyBtn = modal.querySelector('[data-apply]');
  area.value = value;

  const paint = () => {
    const lines = lineCount(area.value);
    gutter.innerHTML = Array.from({ length: lines }, (_, i) => `<span>${i + 1}</span>`).join('');
    gutter.scrollTop = area.scrollTop;
    const result = checkExpression(area.value);
    status.classList.toggle('down', !result.ok);
    status.classList.toggle('up', result.ok);
    status.textContent = result.ok
      ? 'Valid here. The server re-validates when you apply.'
      : result.message;
    applyBtn.disabled = !result.ok;
  };

  const insert = (snippet, caretOffset = null) => {
    const from = area.selectionStart ?? area.value.length;
    const to = area.selectionEnd ?? from;
    const inserted = insertSnippet(area.value, snippet, from, to);
    area.value = inserted.text;
    const caret = from + (caretOffset == null ? snippet.length : caretOffset);
    try {
      area.setSelectionRange(caret, caret);
    } catch { /* headless environments have no selection API */ }
    area.focus?.();
    paint();
  };

  const apply = () => {
    const result = checkExpression(area.value);
    if (!result.ok) {
      paint();
      area.focus?.();
      return;
    }
    const text = area.value.trim();
    close();
    onApply?.(text);
  };

  area.addEventListener('input', paint);
  area.addEventListener('scroll', () => { gutter.scrollTop = area.scrollTop; });
  area.addEventListener('keydown', (event) => {
    if (event.key === 'Tab') {
      event.preventDefault();
      insert('  ');
    } else if ((event.ctrlKey || event.metaKey) && event.key === 'Enter') {
      event.preventDefault();
      apply();
    }
  });

  modal.querySelectorAll('[data-fn]').forEach((button) => {
    button.addEventListener('click', () => {
      const snippet = snippetFor(button.dataset.fn);
      insert(snippet.text, snippet.offset);
    });
  });
  modal.querySelectorAll('[data-example]').forEach((button) => {
    button.addEventListener('click', () => {
      insert(button.dataset.example);
    });
  });

  modal.querySelector('[data-apply]').addEventListener('click', apply);
  modal.querySelector('[data-cancel]').addEventListener('click', close);

  paint();
  setTimeout(() => {
    area.focus?.();
    try {
      area.setSelectionRange(area.value.length, area.value.length);
    } catch { /* no selection API */ }
  }, 40);
  return { modal, close };
}

export default { lineCount, insertSnippet, snippetFor, openScriptEditor };
