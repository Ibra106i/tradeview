/**
 * Bar replay.
 *
 * Pure state and arithmetic only — no DOM, no timers, no chart. The clock is a
 * plain object that `app.js` advances, which keeps step/seek/speed behaviour
 * testable and makes the chart a consumer rather than the owner.
 *
 * A replay is `{ active, index, length, playing, speed }` where `index` is the
 * last source bar visible. Everything after it is hidden, which is what makes
 * replay honest: indicators, drawings and the price scale only ever see the
 * past.
 */

export const REPLAY_SPEEDS = [1, 2, 5, 10];

export const SPEED_LABELS = { 1: '1×', 2: '2×', 5: '5×', 10: '10×' };

/** Clamp a bar index into `[0, length - 1]`; -1 when there is no data. */
export function clampBar(index, length) {
  if (!Number.isFinite(length) || length <= 0) return -1;
  const n = Math.floor(length);
  if (!Number.isFinite(index)) return 0;
  return Math.max(0, Math.min(Math.floor(index), n - 1));
}

/** Coerce a speed to the nearest supported step. */
export function normalizeSpeed(speed) {
  const n = Number(speed);
  if (!Number.isFinite(n)) return 1;
  return REPLAY_SPEEDS.reduce((best, s) => (Math.abs(s - n) < Math.abs(best - n) ? s : best), REPLAY_SPEEDS[0]);
}

/**
 * Open a replay. Paused by default — arming replay should not start a race
 * against the user's first look at the chart.
 */
export function startReplay({ length, index }) {
  const n = Math.max(0, Math.floor(Number(length) || 0));
  return {
    active: n > 0,
    index: clampBar(index, n),
    length: n,
    playing: false,
    speed: 1,
  };
}

/** The inactive clock, for callers that would rather not special-case null. */
export function stopReplay() {
  return { active: false, index: -1, length: 0, playing: false, speed: 1 };
}

/** Move the cursor by `delta` bars. Stops playing when it reaches the end. */
export function step(state, delta = 1) {
  if (!state?.active) return state;
  const next = clampBar(state.index + delta, state.length);
  const atEnd = next >= state.length - 1;
  return {
    ...state,
    index: next,
    playing: atEnd ? false : state.playing,
  };
}

/** Jump the cursor to an absolute bar. */
export function seek(state, index) {
  if (!state?.active) return state;
  const next = clampBar(index, state.length);
  return { ...state, index: next, playing: next >= state.length - 1 ? false : state.playing };
}

/** Toggle play/pause. At the end, play restarts from the current bar. */
export function toggle(state) {
  if (!state?.active) return state;
  return { ...state, playing: !state.playing };
}

export function setSpeed(state, speed) {
  if (!state?.active) return state;
  return { ...state, speed: normalizeSpeed(speed) };
}

export function atEnd(state) {
  return !state?.active || state.index >= state.length - 1;
}

/** Progress through the source history, 0..1. */
export function progress(state) {
  if (!state?.active || state.length <= 1) return 0;
  return clampBar(state.index, state.length) / (state.length - 1);
}

/** Bars per second to a timer delay in milliseconds. */
export function intervalMs(speed) {
  return Math.round(1000 / normalizeSpeed(speed));
}

/**
 * The bars a replayed chart may draw: everything up to and including the
 * cursor. Returns the input untouched when replay is inactive, so callers can
 * use it unconditionally.
 */
export function visibleBars(source, state) {
  const bars = Array.isArray(source) ? source : [];
  if (!state?.active) return bars;
  const last = clampBar(state.index, bars.length);
  if (last < 0) return [];
  return bars.slice(0, last + 1);
}
