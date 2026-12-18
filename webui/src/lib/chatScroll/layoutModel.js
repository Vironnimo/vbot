// Layout model of the Chat timeline rows, internal to the scroll controller.
// It keeps the ordered row ids with one height each: the measured border-box
// height of a row that was mounted, or an estimate for a row that has not been
// measured yet (the median of measured rows of the same kind, or a per-kind
// default before any measurement). Offsets are prefix sums over those heights,
// so the unmounted parts of the timeline can be represented by spacers of
// exactly the height the model assigns them. A median, because the rows being
// estimated are usually folded: one row with an expanded Thinking block must
// not turn every unmeasured Run into a block of that size, which would inflate
// the spacers and the scrollbar with them.
//
// Estimates follow the medians only when `refreshEstimates()` runs (the
// window calls it when it moves). Measuring one row therefore never
// resizes the spacers standing in for other rows, so a streaming row or an
// image load below the reading position cannot shift the content above it.

const DEFAULT_ESTIMATES = new Map([
  ['assistant_run', 240],
  ['message:user', 90],
  ['message:assistant', 160],
  ['message:error', 90],
  ['event', 70],
  ['compaction_separator', 44],
  ['takeover_separator', 44],
  ['goal_event', 44],
  ['subagent_message', 36],
  ['widget_state', 36],
]);
const FALLBACK_ESTIMATE = 120;
// Sub-pixel noise from fractional layout must not count as a change.
const HEIGHT_EPSILON_PX = 0.5;

export function timelineItemKind(item) {
  if (item?.type === 'message') {
    return `message:${item.message?.role ?? ''}`;
  }
  return item?.type ?? '';
}

export function createLayoutModel() {
  // A retained layout may outlive the History cache of this Session.
  // Memoize the identity without retaining message bodies or Tool results.
  let sourceItems = null;
  let ids = [];
  let kinds = [];
  let indexById = new Map();
  // id -> { height, kind }; only ids present in the current list.
  const measured = new Map();
  // kind -> estimate in use for unmeasured rows; see refreshEstimates().
  const estimates = new Map();
  let offsets = new Float64Array(1);
  let validThrough = 0;
  let measuredWidth = null;

  // Heights belong to the wrapping width at which they were observed. Hidden
  // content has no width and keeps its last measurements until shown again.
  function setWidth(width) {
    if (!Number.isFinite(width) || width <= 0) return false;
    if (measuredWidth !== null && Math.abs(width - measuredWidth) < 0.5)
      return false;
    const changed = measuredWidth !== null;
    measuredWidth = width;
    if (changed) {
      measured.clear();
      estimates.clear();
      validThrough = 0;
    }
    return changed;
  }

  function estimate(kind) {
    return (
      estimates.get(kind) ?? DEFAULT_ESTIMATES.get(kind) ?? FALLBACK_ESTIMATE
    );
  }

  // Adopts the medians of the measured rows as estimates; returns whether any
  // estimate changed by a pixel or more.
  function refreshEstimates() {
    const heightsByKind = new Map();
    for (const { height, kind } of measured.values()) {
      // A hidden row occupies no space itself. It tells us nothing about
      // how tall the other rows of this kind will be when they mount.
      if (height === 0) continue;
      if (!heightsByKind.has(kind)) heightsByKind.set(kind, []);
      heightsByKind.get(kind).push(height);
    }
    let changed = false;
    for (const [kind, heights] of heightsByKind) {
      // The mounted window can consist of just one enormous streaming
      // Run. A single sample cannot establish a representative median.
      if (heights.length < 2) continue;
      heights.sort((left, right) => left - right);
      const median = heights[(heights.length - 1) >> 1];
      if (Math.abs(median - estimate(kind)) >= 1) {
        estimates.set(kind, median);
        changed = true;
      }
    }
    if (changed) {
      validThrough = 0;
    }
    return changed;
  }

  function heightAt(index) {
    return measured.get(ids[index])?.height ?? estimate(kinds[index]);
  }

  function ensureOffsets() {
    if (offsets.length !== ids.length + 1) {
      offsets = new Float64Array(ids.length + 1);
    }
    // Streaming usually resizes just the last row. Offsets up to and
    // including the top of the first resized row are still valid.
    while (validThrough < ids.length) {
      offsets[validThrough + 1] =
        offsets[validThrough] + heightAt(validThrough);
      validThrough += 1;
    }
  }

  // Returns true only when row indices changed, so a new projection can
  // reuse the mounted range for token updates but re-aim on a new order.
  function sync(items) {
    if (items === sourceItems?.deref()) {
      return false;
    }
    sourceItems = new WeakRef(items);
    let sameIds = items.length === ids.length;
    for (let index = 0; sameIds && index < items.length; index += 1) {
      sameIds = items[index].id === ids[index];
    }
    if (sameIds) {
      return false;
    }
    ids = items.map((item) => item.id);
    kinds = items.map(timelineItemKind);
    indexById = new Map(ids.map((id, index) => [id, index]));
    for (const id of measured.keys()) {
      if (!indexById.has(id)) measured.delete(id);
    }
    validThrough = 0;
    return true;
  }

  // Records a mounted row's measured height; returns whether it changed.
  function setMeasured(id, height) {
    const index = indexById.get(id);
    if (index === undefined || !Number.isFinite(height) || height < 0) {
      return false;
    }
    const kind = kinds[index];
    const previous = measured.get(id);
    if (
      previous &&
      previous.kind === kind &&
      Math.abs(previous.height - height) < HEIGHT_EPSILON_PX
    ) {
      return false;
    }
    measured.set(id, { height, kind });
    validThrough = Math.min(validThrough, index);
    return true;
  }

  // Largest row index whose top offset is at or above `y`, clamped to the
  // list.
  function indexAt(y) {
    ensureOffsets();
    if (ids.length === 0) {
      return 0;
    }
    let low = 0;
    let high = ids.length - 1;
    while (low < high) {
      const middle = (low + high + 1) >> 1;
      if (offsets[middle] <= y) {
        low = middle;
      } else {
        high = middle - 1;
      }
    }
    return low;
  }

  function offsetOf(index) {
    ensureOffsets();
    return offsets[Math.max(0, Math.min(index, ids.length))];
  }

  return {
    sync,
    setWidth,
    setMeasured,
    measuredHeight: (id) => measured.get(id)?.height,
    refreshEstimates,
    indexAt,
    offsetOf,
    // Height of rows [from, to).
    rangeHeight: (from, to) => (to > from ? offsetOf(to) - offsetOf(from) : 0),
    total: () => offsetOf(ids.length),
    idAt: (index) => ids[index],
    indexOf: (id) => indexById.get(id),
    size: () => ids.length,
  };
}
