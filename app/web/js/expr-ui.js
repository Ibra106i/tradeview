/* Shared UI for the expression language: instant rule feedback + syntax help.
 *
 * `expr.js` decides whether a rule parses and types; this module only paints the
 * answer next to the field. The server re-validates everything, so a rule that
 * passes here can still be rejected there — and the UI always shows that message
 * too rather than pretending local validation was final.
 */

import { esc, icon } from './util.js';
import { openModal } from './ui.js';
import { EXPRESSION_DOCS, ruleError } from './expr.js';

export function expressionHelpHTML() {
  const { series, functions, operators, examples } = EXPRESSION_DOCS;
  const scripts = EXPRESSION_DOCS.scripts || [];
  return `
    <div class="expr-help-body">
      <div class="expr-help-sec">
        <div class="expr-help-label">Series</div>
        <div class="expr-help-pills">
          ${series.map((item) => `<code title="${esc(item.label)}">${esc(item.name)}</code>`).join('')}
        </div>
      </div>
      <div class="expr-help-sec">
        <div class="expr-help-label">Functions</div>
        ${functions.map((item) => `
          <div class="expr-help-row">
            <code>${esc(item.signature)}</code>
            <span>${esc(item.hint)}</span>
          </div>`).join('')}
      </div>
      <div class="expr-help-sec">
        <div class="expr-help-label">Operators</div>
        ${operators.map((line) => `<div class="expr-help-op">${esc(line)}</div>`).join('')}
      </div>
      ${scripts.length ? `<div class="expr-help-sec">
        <div class="expr-help-label">Scripts</div>
        ${scripts.map((line) => `<div class="expr-help-op">${esc(line)}</div>`).join('')}
      </div>` : ''}
      <div class="expr-help-sec">
        <div class="expr-help-label">Examples — click to use</div>
        <div class="expr-help-pills">
          ${examples.map((example) => `<button type="button" class="expr-help-ex" data-example="${esc(example)}">${esc(example)}</button>`).join('')}
        </div>
      </div>
      <div class="expr-help-foot">Checked here as you type; the server re-validates and is the only judge. Bars are completed ones — a forming bar is never judged. Use the expand button next to a rule for the full script editor.</div>
    </div>`;
}

export function openExpressionHelp(anchor, { onPick } = {}) {
  const { modal, close } = openModal(`
    <div class="modal-head">
      <div>
        <div class="modal-title">Rule syntax</div>
        <div class="modal-sub">One grammar shared by alerts, the strategy tester and the screener.</div>
      </div>
      <button class="icon-btn sm" data-close aria-label="Close">${icon('x')}</button>
    </div>
    ${expressionHelpHTML()}`,
  { className: 'wide expr-modal' });

  modal.querySelectorAll('[data-example]').forEach((button) => {
    button.addEventListener('click', () => {
      close();
      onPick?.(button.dataset.example);
    });
  });
  // Focus returns to the trigger when the dialog closes (openModal restores it).
  anchor?.setAttribute('aria-haspopup', 'dialog');
  return { modal, close };
}

function paint(input, note, error, hint) {
  input.classList.toggle('is-invalid', Boolean(error));
  input.setAttribute('aria-invalid', error ? 'true' : 'false');
  if (!note) return;
  note.classList.toggle('down', Boolean(error));
  note.textContent = error || hint;
}

/**
 * Validate a rule field as the user types.
 *
 * Returns `{ check, hint }`: `check(required)` reports the first problem (or
 * `null`), and `hint(text)` replaces the neutral helper line. Empty input is
 * neutral until `check(true)` is called, so an untouched form does not open with
 * a red "expression is empty".
 */
export function attachRuleInput(input, note, { hint = 'e.g. rsi(close, 14) < 30' } = {}) {
  let currentHint = hint;

  const check = (required = false) => {
    const raw = input.value.trim();
    if (!raw) {
      paint(input, note, required ? 'a rule is required here' : null, currentHint);
      return required ? 'a rule is required here' : null;
    }
    const error = ruleError(raw);
    paint(input, note, error, currentHint);
    return error;
  };

  input.addEventListener('input', () => check(false));
  check(false);

  return {
    check,
    hint(text) {
      currentHint = text || hint;
      check(false);
    },
  };
}

export default { expressionHelpHTML, openExpressionHelp, attachRuleInput };
