/* Drawing objects: types, normalization, timeframe scoping and merging.
 *
 * Pure functions only. The chart renders; storage persists; this module decides
 * what a valid drawing is, which drawings a timeframe may show, and how an
 * edited view is folded back into the per-symbol store without touching
 * drawings that belong to another timeframe.
 */

export const DRAWING_TYPES = [
  { id: 'trend', label: 'Trend line', points: 2 },
  { id: 'hline', label: 'Horizontal line', points: 1 },
  { id: 'rect', label: 'Rectangle', points: 2 },
  { id: 'fib', label: 'Fibonacci', points: 2 },
  { id: 'channel', label: 'Parallel channel', points: 3 },
  { id: 'pitchfork', label: 'Pitchfork', points: 3 },
  { id: 'brush', label: 'Brush', points: -1 },
  { id: 'text', label: 'Text', points: 1 },
];

export const TYPE_MAP = new Map(DRAWING_TYPES.map((type) => [type.id, type]));

const NUMERIC = ['p', 'p1', 'p2', 'p3'];
const STAMPS = ['t', 't1', 't2', 't3'];

let counter = 0;

export function newDrawingId() {
  counter += 1;
  return `d${Date.now().toString(36)}${counter.toString(36)}`;
}

function stamp(value) {
  if (value == null) return null;
  const text = String(value);
  return Number.isNaN(Date.parse(text)) ? null : text;
}

function number(value) {
  if (value == null || value === '') return null;
  const n = Number(value);
  return Number.isFinite(n) ? n : null;
}

/** Whitelist one stored drawing. Returns null when it cannot be rendered. */
export function normalizeDrawing(raw) {
  if (!raw || typeof raw !== 'object') return null;
  const type = String(raw.type || '').trim();
  if (!TYPE_MAP.has(type)) return null;

  const out = { type };
  out.id = typeof raw.id === 'string' && raw.id.length <= 64 && raw.id
    ? raw.id
    : newDrawingId();
  out.tf = String(raw.tf || '').slice(0, 8);
  out.scope = raw.scope === 'all' ? 'all' : 'tf';
  out.visible = raw.visible !== false;

  for (const key of STAMPS) {
    const value = stamp(raw[key]);
    if (value != null) out[key] = value;
  }
  for (const key of NUMERIC) {
    const value = number(raw[key]);
    if (value != null) out[key] = value;
  }

  if (type === 'brush') {
    const points = Array.isArray(raw.points) ? raw.points : [];
    out.points = points
      .map((point) => {
        const t = stamp(point?.t);
        const p = number(point?.p);
        return t != null && p != null ? { t, p } : null;
      })
      .filter(Boolean)
      .slice(0, 2000);
    if (out.points.length < 2) return null;
    return out;
  }

  if (type === 'hline') {
    if (out.p == null) return null;
    return out;
  }

  if (type === 'text') {
    out.text = String(raw.text || '').slice(0, 160);
    if (out.t == null || out.p == null) return null;
    return out;
  }

  if (type === 'trend' || type === 'rect' || type === 'fib') {
    if (out.t1 == null || out.p1 == null || out.t2 == null || out.p2 == null) return null;
    return out;
  }

  // channel / pitchfork need all three anchors.
  if (out.t1 == null || out.p1 == null || out.t2 == null || out.p2 == null
    || out.t3 == null || out.p3 == null) return null;
  return out;
}

/** Normalize a list, dropping junk and giving duplicate ids a fresh one. */
export function normalizeDrawingList(list) {
  if (!Array.isArray(list)) return [];
  const out = [];
  const seen = new Set();
  for (const raw of list) {
    const drawing = normalizeDrawing(raw);
    if (!drawing) continue;
    if (seen.has(drawing.id)) drawing.id = newDrawingId();
    seen.add(drawing.id);
    out.push(drawing);
  }
  return out;
}

/** May this drawing be shown on `tf`? */
export function visibleOnTf(drawing, tf) {
  return drawing.scope === 'all' || drawing.tf === tf;
}

/** The view of a per-symbol list for one timeframe, including shared drawings. */
export function scopedDrawings(list, tf) {
  return (Array.isArray(list) ? list : []).filter((drawing) => visibleOnTf(drawing, tf));
}

/**
 * Fold an edited chart view back into the full per-symbol list.
 *
 * - drawings present in both are replaced (edits, visibility, scope);
 * - drawings visible on this timeframe but missing from the view were deleted;
 * - drawings that belong only to another timeframe are left untouched;
 * - drawings new to the view are appended with this timeframe as their home.
 */
export function mergeDrawingView(stored, view, tf) {
  const base = normalizeDrawingList(stored);
  const incoming = normalizeDrawingList(view);
  const byId = new Map(incoming.map((drawing) => [drawing.id, drawing]));
  const storedIds = new Set(base.map((drawing) => drawing.id));
  const next = [];

  for (const drawing of base) {
    const edited = byId.get(drawing.id);
    if (edited) {
      next.push({ ...edited, tf: edited.tf || drawing.tf });
      continue;
    }
    if (visibleOnTf(drawing, tf)) continue; // deleted on this timeframe
    next.push(drawing);
  }
  for (const drawing of incoming) {
    if (storedIds.has(drawing.id)) continue;
    next.push({ ...drawing, tf: drawing.tf || tf });
  }
  return next;
}

/** Convert the old `symbol|tf|adj -> list` store into `symbol|adj -> list`. */
export function migrateLegacyDrawings(legacy) {
  const out = {};
  if (!legacy || typeof legacy !== 'object') return out;
  for (const [key, value] of Object.entries(legacy)) {
    if (!Array.isArray(value)) continue;
    const [symbol, tf, adj] = String(key).split('|');
    if (!symbol || !tf) continue;
    const series = `${symbol}|${adj || 'raw'}`;
    const list = normalizeDrawingList(
      value.map((raw) => ({ ...raw, tf, scope: raw?.scope === 'all' ? 'all' : 'tf' })),
    );
    if (!list.length) continue;
    out[series] = [...(out[series] || []), ...list];
  }
  // Two legacy keys can map to one series (adj/raw suffix drift); collapse
  // duplicate ids before anything renders or saves.
  for (const key of Object.keys(out)) out[key] = normalizeDrawingList(out[key]);
  return out;
}

function priceText(value) {
  const n = Number(value);
  if (!Number.isFinite(n)) return '—';
  return String(Number(n.toFixed(2)));
}

/** One-line description for the object tree. */
export function drawingLabel(drawing) {
  const meta = TYPE_MAP.get(drawing?.type);
  if (!meta) return 'Drawing';
  if (drawing.type === 'text') return `Text “${drawing.text || '…'}”`;
  if (drawing.type === 'hline') return `${meta.label} ${priceText(drawing.p)}`;
  if (drawing.type === 'brush') return `${meta.label} (${drawing.points?.length || 0} pts)`;
  return `${meta.label} ${priceText(drawing.p1)} → ${priceText(drawing.p2)}`;
}

/** Draggable anchor slots of a drawing, in handle order.
 *
 * Each slot names the timestamp/price keys it writes, or a brush point index.
 * Horizontal lines have no time handle; they move up and down as a whole. */
export function drawingSlots(drawing) {
  if (!drawing) return [];
  if (drawing.type === 'hline') return [{ pKey: 'p' }];
  if (drawing.type === 'text') return [{ tKey: 't', pKey: 'p' }];
  if (drawing.type === 'brush') {
    const points = drawing.points || [];
    if (points.length < 2) return [];
    return [{ point: 0 }, { point: points.length - 1 }];
  }
  const out = [];
  for (const n of [1, 2, 3]) {
    if (drawing[`t${n}`] != null && drawing[`p${n}`] != null) {
      out.push({ tKey: `t${n}`, pKey: `p${n}` });
    }
  }
  return out;
}

/** Move a whole drawing: times go through `remapTime`, prices add `deltaPrice`. */
export function moveDrawing(drawing, remapTime, deltaPrice = 0) {
  const next = { ...drawing };
  const shift = (t) => (t == null ? t : remapTime(t));
  if (drawing.type === 'hline') {
    next.p = drawing.p + deltaPrice;
    if (drawing.t != null) next.t = shift(drawing.t);
    return next;
  }
  if (drawing.type === 'text') {
    next.t = shift(drawing.t);
    next.p = drawing.p + deltaPrice;
    return next;
  }
  if (drawing.type === 'brush') {
    next.points = (drawing.points || []).map((point) => ({
      t: shift(point.t), p: point.p + deltaPrice,
    }));
    return next;
  }
  for (const n of [1, 2, 3]) {
    if (drawing[`t${n}`] != null) next[`t${n}`] = shift(drawing[`t${n}`]);
    if (drawing[`p${n}`] != null) next[`p${n}`] = drawing[`p${n}`] + deltaPrice;
  }
  return next;
}

/** Move one anchor handle to a new time and/or price. Returns a new drawing. */
export function setDrawingAnchor(drawing, slot, t, p) {
  const next = { ...drawing };
  if (slot?.point != null) {
    const points = (drawing.points || []).map((point) => ({ ...point }));
    if (!points[slot.point]) return drawing;
    if (t != null) points[slot.point].t = t;
    if (p != null) points[slot.point].p = p;
    next.points = points;
    return next;
  }
  if (slot?.tKey && t != null) next[slot.tKey] = t;
  if (slot?.pKey && p != null) next[slot.pKey] = p;
  return next;
}

export default {
  DRAWING_TYPES,
  TYPE_MAP,
  newDrawingId,
  normalizeDrawing,
  normalizeDrawingList,
  visibleOnTf,
  scopedDrawings,
  mergeDrawingView,
  migrateLegacyDrawings,
  drawingLabel,
  drawingSlots,
  moveDrawing,
  setDrawingAnchor,
};
