/**
 * Phase 10 drawing depth: normalization, timeframe scope, merge-on-save and undo.
 * Run: node --test scripts/test-drawings.mjs
 */

import test from 'node:test';
import assert from 'node:assert/strict';

import {
  DRAWING_TYPES,
  drawingLabel,
  mergeDrawingView,
  migrateLegacyDrawings,
  normalizeDrawing,
  normalizeDrawingList,
  scopedDrawings,
  visibleOnTf,
} from '../app/web/js/drawing-model.js';
import { canRedo, canUndo, createHistory, record, redo, undo } from '../app/web/js/drawing-history.js';

const T1 = '2026-01-05T00:00:00.000Z';
const T2 = '2026-02-05T00:00:00.000Z';
const T3 = '2026-03-05T00:00:00.000Z';

const trend = (id = 'a', tf = '1d', scope = 'tf') => ({
  id, type: 'trend', tf, scope, t1: T1, p1: 100, t2: T2, p2: 120,
});

test('every advertised type normalizes from its own minimal shape', () => {
  const samples = {
    trend: { t1: T1, p1: 10, t2: T2, p2: 12 },
    hline: { p: 42 },
    rect: { t1: T1, p1: 10, t2: T2, p2: 12 },
    fib: { t1: T1, p1: 10, t2: T2, p2: 12 },
    channel: { t1: T1, p1: 10, t2: T2, p2: 12, t3: T3, p3: 14 },
    pitchfork: { t1: T1, p1: 10, t2: T2, p2: 12, t3: T3, p3: 14 },
    brush: { points: [{ t: T1, p: 10 }, { t: T2, p: 12 }] },
    text: { t: T1, p: 10, text: 'Earnings gap' },
  };
  for (const type of DRAWING_TYPES.map((entry) => entry.id)) {
    const drawing = normalizeDrawing({ type, ...samples[type] });
    assert.ok(drawing, `${type} should normalize`);
    assert.equal(drawing.type, type);
    assert.equal(drawing.scope, 'tf');
    assert.equal(drawing.visible, true);
    assert.ok(drawing.id);
  }
});

test('unrenderable shapes are dropped rather than half-drawn', () => {
  assert.equal(normalizeDrawing(null), null);
  assert.equal(normalizeDrawing({ type: 'nope', t1: T1, p1: 1 }), null);
  assert.equal(normalizeDrawing({ type: 'trend', t1: T1, p1: 1 }), null);
  assert.equal(normalizeDrawing({ type: 'hline' }), null);
  assert.equal(normalizeDrawing({ type: 'text', t: T1 }), null);
  assert.equal(normalizeDrawing({ type: 'channel', t1: T1, p1: 1, t2: T2, p2: 2 }), null);
  assert.equal(normalizeDrawing({ type: 'brush', points: [{ t: T1, p: 1 }] }), null);
});

test('unknown keys and out-of-range values are not persisted', () => {
  const drawing = normalizeDrawing({
    type: 'hline', p: 42, secret: 'nope', id: 'x'.repeat(120), tf: 'a'.repeat(40), scope: 'sideways',
  });
  assert.equal(drawing.secret, undefined);
  assert.ok(drawing.id.length <= 64);
  assert.equal(drawing.tf.length, 8);
  assert.equal(drawing.scope, 'tf');
  assert.equal(normalizeDrawing({ type: 'hline', p: 'abc' }), null);
  assert.equal(normalizeDrawing({ type: 'hline', p: 42, visible: false }).visible, false);
});

test('duplicate ids are reissued, junk rows skipped', () => {
  const list = normalizeDrawingList([
    trend('same'), trend('same'), { type: 'hline' }, trend('other'),
  ]);
  assert.equal(list.length, 3);
  assert.equal(new Set(list.map((d) => d.id)).size, 3);
  assert.deepEqual(normalizeDrawingList('nope'), []);
});

test('scope decides what a timeframe may show', () => {
  const list = [trend('a', '1d'), trend('b', '1h'), { ...trend('c', '1h'), scope: 'all' }];
  assert.equal(visibleOnTf(list[0], '1d'), true);
  assert.equal(visibleOnTf(list[0], '1h'), false);
  assert.equal(visibleOnTf(list[2], '1w'), true);
  assert.deepEqual(scopedDrawings(list, '1d').map((d) => d.id), ['a', 'c']);
  assert.deepEqual(scopedDrawings(list, '1h').map((d) => d.id), ['b', 'c']);
});

test('merge folds one view back without touching other timeframes', () => {
  const stored = [trend('day', '1d'), trend('hour', '1h'), { ...trend('shared', '1h'), scope: 'all' }];
  // On 1d the view is day + shared; edit day, delete shared, add a rectangle.
  const view = [
    { ...trend('day', '1d'), p2: 130 },
    { id: 'new', type: 'rect', t1: T1, p1: 1, t2: T2, p2: 2, tf: '1d', scope: 'tf' },
  ];
  const merged = mergeDrawingView(stored, view, '1d');
  const ids = merged.map((d) => d.id).sort();
  assert.deepEqual(ids, ['day', 'hour', 'new']);
  assert.equal(merged.find((d) => d.id === 'day').p2, 130);
  assert.equal(merged.find((d) => d.id === 'hour').tf, '1h');
});

test('deleting a shared drawing removes it everywhere', () => {
  const stored = [{ ...trend('shared', '1h'), scope: 'all' }];
  assert.deepEqual(mergeDrawingView(stored, [], '1d'), []);
});

test('a new drawing on a view inherits that timeframe', () => {
  const merged = mergeDrawingView([], [{ id: 'x', type: 'hline', p: 5 }], '4h');
  assert.equal(merged[0].tf, '4h');
  assert.equal(merged[0].scope, 'tf');
});

test('legacy symbol|tf|adj keys migrate into one series list', () => {
  const legacy = {
    'AAPL|1d|adj': [{ type: 'hline', p: 100 }],
    'AAPL|1h|adj': [{ type: 'trend', t1: T1, p1: 1, t2: T2, p2: 2, scope: 'all' }],
    'MSFT|1d|raw': [{ type: 'rect', t1: T1, p1: 1, t2: T2, p2: 2 }],
    'broken': [{ type: 'hline', p: 1 }],
    'AAPL|1d|adj2': 'nope',
  };
  const migrated = migrateLegacyDrawings(legacy);
  assert.deepEqual(Object.keys(migrated).sort(), ['AAPL|adj', 'MSFT|raw']);
  assert.equal(migrated['AAPL|adj'].length, 2);
  assert.equal(migrated['AAPL|adj'][0].tf, '1d');
  assert.equal(migrated['AAPL|adj'][1].scope, 'all');
  assert.equal(migrated['MSFT|raw'][0].tf, '1d');
});

test('history records previous states and walks both ways', () => {
  const history = createHistory(3);
  assert.equal(canUndo(history), false);
  record(history, ['a']);
  record(history, ['a', 'b']);
  assert.equal(canUndo(history), true);
  assert.deepEqual(undo(history, ['a', 'b', 'c']), ['a', 'b']);
  assert.equal(canRedo(history), true);
  assert.deepEqual(redo(history, ['a', 'b']), ['a', 'b', 'c']);
});

test('a new edit clears the redo branch and the limit drops the oldest', () => {
  const history = createHistory(2);
  record(history, ['one']);
  record(history, ['one', 'two']);
  undo(history, ['one', 'two', 'three']);
  assert.equal(canRedo(history), true);
  record(history, ['one']);
  assert.equal(canRedo(history), false);
  record(history, ['one', 'four']);
  assert.equal(history.past.length, 2);
  assert.deepEqual(history.past[0], ['one']);
  assert.deepEqual(history.past[1], ['one', 'four']);
});

test('labels describe each object for the tree', () => {
  assert.equal(drawingLabel({ type: 'hline', p: 412.5 }), 'Horizontal line 412.5');
  assert.equal(drawingLabel({ type: 'trend', p1: 1, p2: 2 }), 'Trend line 1 → 2');
  assert.equal(drawingLabel({ type: 'trend', p1: 283.0319583254909, p2: 312.5 }), 'Trend line 283.03 → 312.5');
  assert.equal(drawingLabel({ type: 'brush', points: [{}, {}, {}] }), 'Brush (3 pts)');
  assert.equal(drawingLabel({ type: 'text', text: 'Gap fill' }), 'Text “Gap fill”');
  assert.equal(drawingLabel({ type: 'unknown' }), 'Drawing');
});
