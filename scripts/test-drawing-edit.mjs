/**
 * Drawing edit helpers: anchor slots, move and anchor update.
 * Run: node --test scripts/test-drawing-edit.mjs
 */

import test from 'node:test';
import assert from 'node:assert/strict';

import {
  drawingSlots, moveDrawing, setDrawingAnchor, normalizeDrawing,
} from '../app/web/js/drawing-model.js';

const T1 = '2026-01-05T00:00:00.000Z';
const T2 = '2026-02-05T00:00:00.000Z';
const T3 = '2026-03-05T00:00:00.000Z';

test('anchor slots match each drawing type', () => {
  assert.deepEqual(drawingSlots({ type: 'hline', p: 10 }), [{ pKey: 'p' }]);
  assert.equal(drawingSlots({ type: 'trend', t1: T1, p1: 1, t2: T2, p2: 2 }).length, 2);
  assert.equal(
    drawingSlots({ type: 'channel', t1: T1, p1: 1, t2: T2, p2: 2, t3: T3, p3: 3 }).length,
    3,
  );
  assert.equal(
    drawingSlots({ type: 'brush', points: [{ t: T1, p: 1 }, { t: T2, p: 2 }, { t: T3, p: 3 }] }).length,
    2,
  );
});

test('move shifts every anchor time and price', () => {
  const d = { id: 'a', type: 'trend', t1: T1, p1: 100, t2: T2, p2: 120 };
  const next = moveDrawing(d, (t) => (t === T1 ? T3 : T3), 5);
  assert.equal(next.t1, T3);
  assert.equal(next.t2, T3);
  assert.equal(next.p1, 105);
  assert.equal(next.p2, 125);
  // original is untouched
  assert.equal(d.p1, 100);
});

test('move works for hline, text and brush', () => {
  assert.equal(moveDrawing({ type: 'hline', p: 10 }, (t) => t, 2.5).p, 12.5);
  const text = moveDrawing({ type: 'text', t: T1, p: 10, text: 'x' }, () => T2, 1);
  assert.equal(text.t, T2);
  assert.equal(text.p, 11);
  const brush = moveDrawing(
    { type: 'brush', points: [{ t: T1, p: 1 }, { t: T2, p: 2 }] },
    () => T3,
    10,
  );
  assert.deepEqual(brush.points, [{ t: T3, p: 11 }, { t: T3, p: 12 }]);
});

test('setDrawingAnchor moves one handle only', () => {
  const d = { id: 'a', type: 'trend', t1: T1, p1: 100, t2: T2, p2: 120 };
  const next = setDrawingAnchor(d, { tKey: 't2', pKey: 'p2' }, T3, 130);
  assert.equal(next.t1, T1);
  assert.equal(next.p1, 100);
  assert.equal(next.t2, T3);
  assert.equal(next.p2, 130);
  assert.equal(d.p2, 120);
});

test('setDrawingAnchor moves a brush endpoint', () => {
  const d = {
    type: 'brush',
    points: [{ t: T1, p: 1 }, { t: T2, p: 2 }, { t: T3, p: 3 }],
  };
  const next = setDrawingAnchor(d, { point: 2 }, T1, 9);
  assert.deepEqual(next.points[2], { t: T1, p: 9 });
  assert.deepEqual(next.points[1], { t: T2, p: 2 });
});

test('edge-dragged drawings still normalize into the same shape', () => {
  const moved = moveDrawing(
    { id: 'a', type: 'rect', tf: '1d', scope: 'tf', t1: T1, p1: 10, t2: T2, p2: 12 },
    () => T3,
    3,
  );
  const clean = normalizeDrawing(moved);
  assert.equal(clean.t1, T3);
  assert.equal(clean.p2, 15);
});
