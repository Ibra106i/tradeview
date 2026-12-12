/* Undo/redo for a pane's drawing list.
 *
 * History keeps *previous* snapshots, so an undo hands back the list as it was
 * before the mutation. Snapshots are immutable arrays produced by the chart;
 * this module never edits them.
 */

export function createHistory(limit = 40) {
  return { past: [], future: [], limit };
}

export function record(history, snapshot) {
  if (!history) return;
  history.past.push(snapshot);
  if (history.past.length > history.limit) history.past.shift();
  history.future = [];
}

export function canUndo(history) {
  return !!history && history.past.length > 0;
}

export function canRedo(history) {
  return !!history && history.future.length > 0;
}

/** Returns the previous snapshot, or null when there is nothing to undo. */
export function undo(history, current) {
  if (!canUndo(history)) return null;
  history.future.push(current);
  return history.past.pop();
}

/** Returns the next snapshot, or null when there is nothing to redo. */
export function redo(history, current) {
  if (!canRedo(history)) return null;
  history.past.push(current);
  return history.future.pop();
}

export default { createHistory, record, canUndo, canRedo, undo, redo };
