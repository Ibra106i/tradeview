/**
 * Phase 5 acceptance: the replay clock.
 * Run: node --test scripts/test-replay.mjs
 *
 * Replay is a clock over history. These tests pin the rules that decide what a
 * user can see and when playback stops, because an off-by-one here either leaks
 * a future bar or strands the cursor one step from the end.
 */

import test from 'node:test';
import assert from 'node:assert/strict';

import {
  REPLAY_SPEEDS, clampBar, startReplay, stopReplay, step, seek, toggle,
  setSpeed, atEnd, progress, intervalMs, visibleBars,
} from '../app/web/js/replay.js';

const bars = Array.from({ length: 20 }, (_, i) => ({ ts: i, close: 100 + i }));

test('a bar index is clamped into the data range', () => {
  assert.equal(clampBar(5, 10), 5);
  assert.equal(clampBar(-3, 10), 0);
  assert.equal(clampBar(99, 10), 9);
  assert.equal(clampBar(1.7, 10), 1);
  assert.equal(clampBar(0, 0), -1);
  assert.equal(clampBar(NaN, 10), 0);
});

test('starting a replay opens paused on the requested bar', () => {
  const s = startReplay({ length: 20, index: 8 });
  assert.equal(s.active, true);
  assert.equal(s.index, 8);
  assert.equal(s.playing, false, 'arming replay must not start playback');
  assert.equal(s.length, 20);
});

test('starting with no history stays inactive', () => {
  assert.equal(startReplay({ length: 0, index: 0 }).active, false);
  assert.equal(stopReplay().active, false);
});

test('stepping forward and back moves one bar and never leaves the range', () => {
  const s = startReplay({ length: 20, index: 0 });
  assert.equal(step(s, 1).index, 1);
  assert.equal(step(s, -1).index, 0, 'cannot step before the first bar');
  assert.equal(step(s, 500).index, 19, 'cannot step past the last bar');
});

test('reaching the final bar stops playback', () => {
  const s = { ...startReplay({ length: 20, index: 18 }), playing: true };
  const ended = step(s, 1);
  assert.equal(ended.index, 19);
  assert.equal(ended.playing, false);
});

test('seeking jumps to a bar and stops at the end', () => {
  const s = { ...startReplay({ length: 20, index: 3 }), playing: true };
  assert.equal(seek(s, 12).index, 12);
  assert.equal(seek(s, 12).playing, true);
  const end = seek(s, 19);
  assert.equal(end.index, 19);
  assert.equal(end.playing, false);
});

test('toggle flips playback on an active replay only', () => {
  const s = startReplay({ length: 20, index: 2 });
  assert.equal(toggle(s).playing, true);
  assert.equal(toggle(toggle(s)).playing, false);
  assert.equal(toggle(stopReplay()).playing, false);
});

test('speeds snap to a supported step', () => {
  const s = startReplay({ length: 20, index: 2 });
  assert.equal(setSpeed(s, 2).speed, 2);
  assert.equal(setSpeed(s, 7).speed, 5, '7 is nearest 5');
  assert.equal(setSpeed(s, 100).speed, 10);
  assert.equal(setSpeed(s, 0).speed, 1);
  assert.equal(setSpeed(s, NaN).speed, 1);
  assert.deepEqual(REPLAY_SPEEDS, [1, 2, 5, 10]);
});

test('interval is the inverse of bars per second', () => {
  assert.equal(intervalMs(1), 1000);
  assert.equal(intervalMs(2), 500);
  assert.equal(intervalMs(10), 100);
  assert.equal(intervalMs(999), 100, 'unsupported speeds clamp to the fastest');
});

test('progress runs from 0 at the first bar to 1 at the last', () => {
  assert.equal(progress(startReplay({ length: 20, index: 0 })), 0);
  assert.equal(progress(startReplay({ length: 20, index: 19 })), 1);
  assert.ok(Math.abs(progress(startReplay({ length: 20, index: 9 })) - 9 / 19) < 1e-9);
  assert.equal(progress(stopReplay()), 0);
});

test('the visible slice hides every future bar', () => {
  const s = startReplay({ length: bars.length, index: 4 });
  const shown = visibleBars(bars, s);
  assert.equal(shown.length, 5);
  assert.equal(shown.at(-1).ts, 4);
  assert.equal(shown.some((b) => b.ts > 4), false);
});

test('an inactive replay passes the full series through', () => {
  assert.equal(visibleBars(bars, stopReplay()), bars);
  assert.equal(visibleBars(bars, null), bars);
});

test('the slice never mutates the source history', () => {
  const s = startReplay({ length: bars.length, index: 4 });
  visibleBars(bars, s);
  assert.equal(bars.length, 20);
});

test('atEnd is true when inactive or on the final bar', () => {
  assert.equal(atEnd(stopReplay()), true);
  assert.equal(atEnd(startReplay({ length: 20, index: 19 })), true);
  assert.equal(atEnd(startReplay({ length: 20, index: 18 })), false);
});
