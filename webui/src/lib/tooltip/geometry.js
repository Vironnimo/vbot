// Floating-layer geometry: placement against an anchor and the pointer
// corridor that lets the pointer travel between an anchor and its layer.

export const ANCHOR_OFFSET = 6;
const EDGE_PADDING = 8;
// Half the side of the square around the exit point that seeds a corridor,
// so a pointer leaving at a steep angle still counts as travelling across.
const CORRIDOR_EXIT_PADDING = 4;

const PLACEMENTS = new Set(['top', 'right', 'bottom', 'left']);
const OPPOSITE = { top: 'bottom', bottom: 'top', left: 'right', right: 'left' };

/** Valid placements are top (default), right, bottom and left. */
export function normalizePlacement(value) {
  return PLACEMENTS.has(value) ? value : 'top';
}

function clamp(value, min, max) {
  return Math.min(Math.max(min, value), Math.max(min, max));
}

// `rect` is the anchor; `beside` the box whose left and right edges a side
// placement keeps clear (the anchor itself, or the sidebar holding it).
function fits(side, rect, beside, width, height) {
  switch (side) {
    case 'top':
      return rect.top - ANCHOR_OFFSET - height >= EDGE_PADDING;
    case 'bottom':
      return (
        rect.bottom + ANCHOR_OFFSET + height <=
        window.innerHeight - EDGE_PADDING
      );
    case 'right':
      return (
        beside.right + ANCHOR_OFFSET + width <= window.innerWidth - EDGE_PADDING
      );
    default:
      return beside.left - ANCHOR_OFFSET - width >= EDGE_PADDING;
  }
}

// The preferred side, its opposite, then above and below; an anchor too tall
// for either (a full-height separator) still gets a side before clamping.
function chooseSide(preferred, rect, beside, width, height) {
  const candidates = new Set([
    preferred,
    OPPOSITE[preferred],
    'top',
    'bottom',
    'right',
    'left',
  ]);
  const side = [...candidates].find((candidate) =>
    fits(candidate, rect, beside, width, height),
  );
  if (side) {
    return side;
  }
  // Nothing fits: take the roomier vertical side and clamp to the viewport.
  return rect.top >= window.innerHeight - rect.bottom ? 'top' : 'bottom';
}

// A sidebar (any ancestor marked `data-floating-beside`, such as a Secondary
// pane or the Session list) keeps side placements of its rows outside it, so
// a row's details never cover the list itself.
function besideBox(anchor, rect) {
  const sidebar = anchor.closest?.('[data-floating-beside]');
  return sidebar ? sidebar.getBoundingClientRect() : rect;
}

/**
 * Position `element` (position: fixed, already measurable) against `anchor`
 * on the preferred side, flipping to the opposite side and then above/below
 * when it does not fit, always clamped to the viewport. Top and bottom
 * placements center horizontally on the anchor, side placements vertically;
 * inside a `data-floating-beside` sidebar a side placement starts beyond the
 * sidebar's edge instead of the anchor's. The chosen side is exposed as
 * `data-floating-side` so the entry motion starts from the anchor.
 */
export function positionFloating(anchor, element, placement) {
  const rect = anchor.getBoundingClientRect();
  const beside = besideBox(anchor, rect);
  const width = element.offsetWidth;
  const height = element.offsetHeight;
  const side = chooseSide(
    normalizePlacement(placement),
    rect,
    beside,
    width,
    height,
  );

  let left;
  let top;
  if (side === 'left' || side === 'right') {
    left =
      side === 'right'
        ? beside.right + ANCHOR_OFFSET
        : beside.left - ANCHOR_OFFSET - width;
    top = clamp(
      rect.top + rect.height / 2 - height / 2,
      EDGE_PADDING,
      window.innerHeight - height - EDGE_PADDING,
    );
  } else {
    left = clamp(
      rect.left + rect.width / 2 - width / 2,
      EDGE_PADDING,
      window.innerWidth - width - EDGE_PADDING,
    );
    top =
      side === 'top'
        ? Math.max(EDGE_PADDING, rect.top - ANCHOR_OFFSET - height)
        : clamp(
            rect.bottom + ANCHOR_OFFSET,
            EDGE_PADDING,
            window.innerHeight - height - EDGE_PADDING,
          );
  }

  element.style.left = `${left}px`;
  element.style.top = `${top}px`;
  element.dataset.floatingSide = side;
}

// How far below the pointer's hotspot a bubble starts, so the cursor image
// does not cover its first line, and the gap kept above the hotspot when the
// bubble flips up.
const POINTER_CLEARANCE = 20;
const POINTER_GAP = 8;

/**
 * Position `element` at the pointer `point` ({x, y} in viewport pixels):
 * below the cursor and starting at its hotspot, above it when there is no
 * room below, always clamped to the viewport. Sets `data-floating-side` like
 * `positionFloating`.
 */
export function positionAtPoint(point, element) {
  const width = element.offsetWidth;
  const height = element.offsetHeight;
  const below = point.y + POINTER_CLEARANCE;
  const side =
    below + height <= window.innerHeight - EDGE_PADDING ? 'bottom' : 'top';
  const top =
    side === 'bottom'
      ? below
      : Math.max(EDGE_PADDING, point.y - POINTER_GAP - height);
  const left = clamp(
    point.x,
    EDGE_PADDING,
    window.innerWidth - width - EDGE_PADDING,
  );
  element.style.left = `${left}px`;
  element.style.top = `${top}px`;
  element.dataset.floatingSide = side;
}

function cross(origin, a, b) {
  return (
    (a.x - origin.x) * (b.y - origin.y) - (a.y - origin.y) * (b.x - origin.x)
  );
}

// Andrew's monotone chain; returns the hull counter-clockwise.
function convexHull(points) {
  const sorted = [...points].sort((a, b) => a.x - b.x || a.y - b.y);
  const lower = [];
  for (const point of sorted) {
    while (lower.length >= 2 && cross(lower.at(-2), lower.at(-1), point) <= 0) {
      lower.pop();
    }
    lower.push(point);
  }
  const upper = [];
  for (const point of sorted.reverse()) {
    while (upper.length >= 2 && cross(upper.at(-2), upper.at(-1), point) <= 0) {
      upper.pop();
    }
    upper.push(point);
  }
  lower.pop();
  upper.pop();
  return lower.concat(upper);
}

/**
 * The region the pointer may cross after leaving one hover region at `exit`
 * on its way to `targetRect`: the convex hull of a small square around the
 * exit point and the target's corners, so it covers the gap and the
 * target itself.
 */
export function pointerCorridor(exit, targetRect) {
  const pad = CORRIDOR_EXIT_PADDING;
  return convexHull([
    { x: exit.x - pad, y: exit.y - pad },
    { x: exit.x + pad, y: exit.y - pad },
    { x: exit.x - pad, y: exit.y + pad },
    { x: exit.x + pad, y: exit.y + pad },
    { x: targetRect.left, y: targetRect.top },
    { x: targetRect.right, y: targetRect.top },
    { x: targetRect.left, y: targetRect.bottom },
    { x: targetRect.right, y: targetRect.bottom },
  ]);
}

/** True when `point` lies inside or on the edge of the convex `polygon`. */
export function pointInCorridor(point, polygon) {
  if (polygon.length < 3) {
    return false;
  }
  for (let index = 0; index < polygon.length; index += 1) {
    const next = polygon[(index + 1) % polygon.length];
    if (cross(polygon[index], next, point) < 0) {
      return false;
    }
  }
  return true;
}

/**
 * True while `node`, or an element inside it (a tab's name label), clips its
 * text. Overflow layers repeat or complete text their anchor already shows,
 * so they only appear then. An anchor without any measurable box (inline
 * elements, no layout) counts as clipping, so its layer stays available.
 */
export function clipsContent(node) {
  let measurable = false;
  for (const element of [node, ...node.querySelectorAll('*')]) {
    const { clientWidth, clientHeight } = element;
    if (!clientWidth && !clientHeight) {
      continue;
    }
    measurable = true;
    if (
      element.scrollWidth > clientWidth + 1 ||
      element.scrollHeight > clientHeight + 2
    ) {
      return true;
    }
  }
  return !measurable;
}
