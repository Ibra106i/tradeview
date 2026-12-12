/**
 * Pure pane geometry. Extracted from chart.js so it can be tested without a
 * canvas and so new study panes need no layout surgery.
 *
 * Panes stack upward from the bottom of the plot, in the order given. That
 * order is stable and part of the contract: changing it moves every existing
 * pane on screen, so `SEPARATE_ORDER` in registry.js owns it.
 *
 * When too many panes are on, they shrink together instead of eating the price
 * chart. With one to three panes the numbers are identical to the original
 * hand-written layout, which is the parity requirement.
 */

export const PANE_GAP = 8;
export const MIN_MAIN = 120;
const MIN_PANE = 26;

export function layoutPanes({ width, height, panes = [] }) {
  const left = 8;
  const right = width - 66;
  const top = 30;
  const bottom = height - 22;
  const gap = PANE_GAP;

  const heights = panes.map((pane) => Math.max(pane.min, Math.round((bottom - top) * pane.ratio)));

  // Space left for panes once the price chart keeps MIN_MAIN, including the
  // gap above the first pane that the main rect absorbs.
  const space = bottom - top - MIN_MAIN - 4 + gap - gap * panes.length;
  const used = heights.reduce((sum, h) => sum + h, 0);
  if (used > space && used > 0) {
    const scale = Math.max(0.2, space / used);
    for (let i = 0; i < heights.length; i += 1) {
      heights[i] = Math.max(MIN_PANE, Math.round(heights[i] * scale));
    }
  }

  let cursor = bottom;
  const rects = {};
  panes.forEach((pane, index) => {
    rects[pane.id] = { top: cursor - heights[index], bottom: cursor };
    cursor -= heights[index] + gap;
  });

  return {
    W: width,
    H: height,
    left,
    right,
    top,
    bottom,
    main: { top, bottom: cursor + gap - 4 },
    panes: rects,
    plotW: right - left,
  };
}
