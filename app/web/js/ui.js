/* Toasts, modals, dialogs and anchored popovers. */

import { $, icon, esc, positionPopover } from './util.js';

let popoverCloser = null;

export function toast({ title, message = '', type = 'info', timeout = 4200 } = {}) {
  const root = $('#toasts');
  if (!root) return;
  const node = document.createElement('div');
  node.className = `toast ${type}`;
  const glyph = type === 'success' ? 'check' : type === 'error' ? 'x' : type === 'alert' ? 'bell' : 'info';
  node.innerHTML = `
    ${icon(glyph)}
    <div><div class="toast-title">${esc(title)}</div>${message ? `<div class="toast-msg">${esc(message)}</div>` : ''}</div>`;
  root.appendChild(node);
  const kill = () => {
    node.classList.add('out');
    setTimeout(() => node.remove(), 220);
  };
  node.addEventListener('click', kill);
  setTimeout(kill, timeout);
  return node;
}

export function openModal(html, { className = '', onMount, onClose } = {}) {
  const backdrop = document.createElement('div');
  backdrop.className = 'modal-backdrop';
  backdrop.innerHTML = `<div class="modal glass-strong ${className}" role="dialog" aria-modal="true">${html}</div>`;
  document.body.appendChild(backdrop);
  const modal = backdrop.firstElementChild;
  const previous = document.activeElement;
  let closed = false;
  const close = () => {
    if (closed) return;
    closed = true;
    backdrop.remove();
    document.removeEventListener('keydown', onKey);
    previous?.focus?.({ preventScroll: true });
    onClose?.();
  };
  const onKey = (e) => { if (e.key === 'Escape') { e.stopPropagation(); close(); } };
  document.addEventListener('keydown', onKey);
  backdrop.addEventListener('mousedown', (e) => { if (e.target === backdrop) close(); });
  modal.querySelectorAll('[data-close]').forEach((btn) => btn.addEventListener('click', close));
  const focusable = modal.querySelector('input, select, textarea, button.btn-gold, button');
  setTimeout(() => focusable?.focus?.({ preventScroll: true }), 30);
  onMount?.(modal, close);
  return { modal, close };
}

export function confirmDialog({
  title = 'Are you sure?',
  message = '',
  confirmLabel = 'Confirm',
  cancelLabel = 'Cancel',
  danger = false,
} = {}) {
  return new Promise((resolve) => {
    let settled = false;
    const done = (value) => { if (settled) return; settled = true; resolve(value); };
    const { modal, close } = openModal(`
      <div class="modal-head">
        <div><div class="modal-title">${esc(title)}</div>${message ? `<div class="modal-sub">${esc(message)}</div>` : ''}</div>
        <button class="icon-btn sm" data-close aria-label="Close">${icon('x')}</button>
      </div>
      <div class="modal-foot">
        <button class="btn btn-ghost" data-cancel>${esc(cancelLabel)}</button>
        <button class="btn ${danger ? 'btn-danger' : 'btn-gold'}" data-ok>${esc(confirmLabel)}</button>
      </div>`,
    { onClose: () => done(false) });
    modal.querySelector('[data-ok]').addEventListener('click', () => { done(true); close(); });
    modal.querySelector('[data-cancel]').addEventListener('click', () => { done(false); close(); });
  });
}

export function promptDialog({
  title = 'Enter a value',
  label = 'Name',
  value = '',
  placeholder = '',
  confirmLabel = 'Save',
} = {}) {
  return new Promise((resolve) => {
    let settled = false;
    const done = (v) => { if (settled) return; settled = true; resolve(v); };
    const { modal, close } = openModal(`
      <div class="modal-head">
        <div class="modal-title">${esc(title)}</div>
        <button class="icon-btn sm" data-close aria-label="Close">${icon('x')}</button>
      </div>
      <form class="form-grid" data-form>
        <label>${esc(label)}
          <input class="field" name="value" value="${esc(value)}" placeholder="${esc(placeholder)}" autocomplete="off">
        </label>
        <div class="modal-foot" style="margin-top:4px">
          <button type="button" class="btn btn-ghost" data-cancel>Cancel</button>
          <button type="submit" class="btn btn-gold">${esc(confirmLabel)}</button>
        </div>
      </form>`,
    { onClose: () => done(null) });
    const form = modal.querySelector('[data-form]');
    const input = modal.querySelector('input[name=value]');
    modal.querySelector('[data-cancel]').addEventListener('click', () => { done(null); close(); });
    form.addEventListener('submit', (e) => {
      e.preventDefault();
      const v = input.value.trim();
      if (!v) { input.focus(); return; }
      done(v);
      close();
    });
    setTimeout(() => { input.focus(); input.select(); }, 40);
  });
}

export function openPopover(anchor, html, { align = 'start', onMount, onClose, width } = {}) {
  closePopover();
  const pop = document.createElement('div');
  pop.className = 'popover glass-strong';
  if (width) pop.style.width = `${width}px`;
  pop.innerHTML = html;
  $('#popoverRoot').appendChild(pop);
  positionPopover(pop, anchor, { align });

  const onDoc = (e) => {
    if (pop.contains(e.target) || anchor.contains(e.target)) return;
    closePopover();
  };
  const onKey = (e) => { if (e.key === 'Escape') { e.stopPropagation(); closePopover(); } };
  setTimeout(() => document.addEventListener('mousedown', onDoc), 0);
  document.addEventListener('keydown', onKey, true);

  popoverCloser = () => {
    pop.remove();
    document.removeEventListener('mousedown', onDoc);
    document.removeEventListener('keydown', onKey, true);
    onClose?.();
  };
  pop.addEventListener('click', (e) => {
    if (e.target.closest('[data-pop-close]')) closePopover();
  });
  onMount?.(pop, closePopover);
  return pop;
}

export function closePopover() {
  if (popoverCloser) { const fn = popoverCloser; popoverCloser = null; fn(); }
}

export function menuHTML(items) {
  return items.map((item) => {
    if (item.sep) return '<div class="pop-sep"></div>';
    if (item.title) return `<div class="popover-title">${esc(item.title)}</div>`;
    return `<button class="pop-item ${item.active ? 'is-active' : ''}" data-menu="${esc(item.id)}">
      ${item.icon ? icon(item.icon) : ''}<span>${esc(item.label)}</span>
      ${item.hint ? `<kbd>${esc(item.hint)}</kbd>` : ''}
      ${item.active ? icon('check', 'ic check') : ''}
    </button>`;
  }).join('');
}
