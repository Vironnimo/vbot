// Single owner of the Chat timeline's scroll behavior. One instance wraps one
// scroll container and manages per-Session viewports with two rules only:
//
// 1. PINNED (stick to bottom): every content growth snaps to the bottom.
// 2. READING: the viewport owns a position; content appended below never moves
//    it, and growth above it (image loads, prepended history, collapsed rows)
//    is corrected once through a content anchor.
//
// Acknowledge each offset once, either on our own write or by observing
// native motion. Sample before every correction as well as on scroll.
// Wheel and key input can precede a scroll or never fire (scrollbar drag,
// keyboard focus, assistive technology). Neither is required to recognize
// motion. Browser clamping is a layout change.
//
// The controller also decides which rows are mounted. Once the timeline has
// shown real layout, only the rows in and around the viewport (the window)
// plus held rows are mounted; spacers sized from a per-Session layout model
// of measured and estimated row heights stand in for the rest. The renderer
// asks `renderPlan()` for the rows and spacers to mount and calls
// `rendered()` after every update. Rows mounted above the reading position
// correct it once through the same content anchor, before the browser paints.
// Without layout (hidden, or a DOM without layout) every row stays mounted.
//
// A Run loaded only with its latest steps marks the omitted steps with a
// history gap element (`data-history-gap` = Run id, `data-history-gap-before`
// = cursor). The controller loads them, without any user action, once the gap
// comes within one viewport height of the visible area; the loaded steps grow
// above the reading position like older History.

import { trackInteractionHolds } from './chatScroll/interactionHolds.js';
import { createLayoutModel } from './chatScroll/layoutModel.js';
import { createTimelineWindow } from './chatScroll/timelineWindow.js';
import { startScrollbarDrag } from './chatScroll/scrollbarDrag.js';
import {
  captureReadingAnchor,
  readingAnchorTop,
} from './chatScroll/readingAnchor.js';

const STICK_TO_BOTTOM_THRESHOLD_PX = 56;
const LOAD_OLDER_THRESHOLD_PX = 48;
const PROGRAMMATIC_ECHO_TOLERANCE_PX = 1;
const MAX_TRACKED_SESSIONS = 100;
const MAX_TRACKED_LAYOUTS = 20;
// Window updates that mount more rows run synchronously after an update so
// the browser never paints a gap; this bounds them per frame, further ones
// wait for the next frame.
const MAX_SYNC_WINDOW_UPDATES_PER_FRAME = 8;

function requestFrame(callback) {
  if (typeof requestAnimationFrame === 'function') {
    return requestAnimationFrame(callback);
  }
  return setTimeout(callback, 16);
}

function cancelFrame(frame) {
  if (typeof cancelAnimationFrame === 'function') {
    cancelAnimationFrame(frame);
  } else {
    clearTimeout(frame);
  }
}

export function createChatScrollController(
  container,
  {
    // The element whose children are the rendered rows and spacers.
    content = null,
    onViewChanged = () => {},
    // The rows to mount changed: the renderer must ask `renderPlan()` again.
    onWindowChanged = () => {},
    shouldLoadOlder = () => false,
    hasOlderHistoryError = () => false,
    requestLoadOlder = async () => false,
    // Loads the earlier steps of one Run: `{ runId, before }` from its history
    // gap; resolves true once they were merged.
    requestLoadRunHistory = async () => false,
  } = {},
) {
  // sessionId -> { pinned, anchorId, anchorDelta, fallbackTop,
  //                fallbackScrollHeight }
  const viewports = new Map();
  let currentSessionId = '';
  let restorePending = false;
  let acknowledgedTop = 0;
  // Give a gesture one frame before following new output. Corrections
  // above the reader still belong to the DOM change that caused them.
  let inputFrame = null;
  let scrollbarDrag = null;
  // Each Session owns its pending page; a slow request must not block a
  // different Session after navigation.
  const loadingOlderSessions = new Set();
  // A rejected request waits for user input. The History owner separately
  // guards its reported errors and can invalidate an in-flight request.
  let olderHistoryFailed = false;
  // Run history gaps of the current Session requested so far, by Run id and
  // cursor: 'pending', 'loaded' until the merged steps rendered, or
  // 'failed' until real user motion, so a failing load does not retry on
  // every render. A gap that shows again after it loaded (a reset History)
  // loads again.
  let runGapLoads = new Map();
  let contentSyncQueued = false;
  let contentSyncFrame = null;

  // sessionId -> { model, window }, least recently displayed first. Row ids
  // repeat across Sessions, so each Session has its own layout.
  const layouts = new Map();
  let layout = layoutFor('');
  // Set once the content column has shown real layout; stays set, so a
  // timeline that loses its layout (hidden) keeps its last window.
  let virtualActive = false;
  // layoutKey of the latest plan, and of the plan the last correction ran
  // against.
  let plannedLayoutKey = null;
  let correctedLayoutKey = null;
  // Planning runs in a derived value. Defer loads and UI notifications
  // for movement found there to the renderer's post-update effect.
  let motionBeforeRender = null;
  // Render entries by key from the latest plan, reused while unchanged so
  // the keyed list does not update rows whose item did not change.
  let planEntries = new Map();
  // Mounted row element -> { id, model }.
  const observedRows = new Map();
  // A remounted image row can briefly lose its intrinsic image sizes even
  // from the browser cache. Keep its known height until those images settle.
  const reservedRows = new Set();
  let syncWindowUpdates = 0;
  let publishQueued = false;
  let destroyed = false;

  let contentWidth = content?.getBoundingClientRect().width;
  const resizeObserver =
    typeof ResizeObserver === 'function'
      ? new ResizeObserver(handleResize)
      : null;
  resizeObserver?.observe(container);
  if (content) {
    resizeObserver?.observe(content);
    content.addEventListener('load', handleImageSettled, true);
    content.addEventListener('error', handleImageSettled, true);
  }
  const interactionHolds = content
    ? trackInteractionHolds(container, content, hold)
    : null;

  container.addEventListener('scroll', handleContainerScroll);
  // A timeline created visible plans its first rows as a window already.
  virtualActive = hasLayout() && contentHasLayout();

  function createViewport() {
    return {
      pinned: true,
      anchorId: '',
      anchorDelta: 0,
      readingAnchor: null,
      estimated: false,
      fallbackTop: 0,
      fallbackScrollHeight: 0,
    };
  }

  function viewportFor(sessionId) {
    if (!sessionId) {
      return createViewport();
    }
    let viewport = viewports.get(sessionId);
    if (!viewport) {
      viewport = createViewport();
      viewports.set(sessionId, viewport);
      trimViewports();
    }
    return viewport;
  }

  function trimViewports() {
    while (viewports.size > MAX_TRACKED_SESSIONS) {
      const oldestId = viewports.keys().next().value;
      viewports.delete(oldestId);
    }
  }

  function layoutFor(sessionId) {
    let entry = layouts.get(sessionId);
    if (entry) {
      layouts.delete(sessionId);
    } else {
      const model = createLayoutModel();
      entry = { model, window: createTimelineWindow(model) };
    }
    layouts.set(sessionId, entry);
    while (layouts.size > MAX_TRACKED_LAYOUTS) {
      layouts.delete(layouts.keys().next().value);
    }
    return entry;
  }

  function hasLayout() {
    return container.clientHeight > 0;
  }

  function isNearBottom(top = container.scrollTop) {
    return (
      container.offsetHeight + top >
      container.scrollHeight - STICK_TO_BOTTOM_THRESHOLD_PX
    );
  }

  // Use the threshold only on the way back down. Even a small upward
  // step on a trackpad must let the reader leave a streaming tail.
  function followsTail(viewport, top, inputTop = top) {
    if (top + container.offsetHeight >= container.scrollHeight) return true;
    if (inputTop === acknowledgedTop)
      return viewport.pinned && isNearBottom(top);
    return inputTop > acknowledgedTop && isNearBottom(top);
  }

  function finishInput() {
    if (inputFrame !== null) cancelFrame(inputFrame);
    inputFrame = null;
  }

  // The only programmatic writer. Record what the browser actually accepted,
  // so a delayed scroll event is idempotent, even across another resize.
  function writeScroll(top) {
    container.scrollTop = top;
    acknowledgedTop = container.scrollTop;
  }

  function writeBottom() {
    const height = container.offsetHeight;
    if (!height) return;
    const extent = container.scrollHeight;
    writeScroll(extent > height ? extent : 0);
  }

  function handleContainerScroll() {
    if (!container.offsetHeight || restorePending) return;
    observeMotion({ fromScrollEvent: true });
    if (virtualActive) queueFrame();
  }

  // A render or resize callback can run before the native scroll event.
  // Compare positions regardless of which device moved the viewport.
  // A shrinking extent can clamp the browser to its new limit. In that
  // case retain the reading point so it can return as space changes.
  function observeMotion({ fromScrollEvent = false, planning = false } = {}) {
    const actual = container.scrollTop;
    if (actual === acknowledgedTop) return;
    const limit = Math.max(0, container.scrollHeight - container.offsetHeight);
    if (
      actual < 0 ||
      (!fromScrollEvent && actual > limit + PROGRAMMATIC_ECHO_TOLERANCE_PX)
    )
      return;
    if (
      acknowledgedTop > limit &&
      Math.abs(actual - limit) <= PROGRAMMATIC_ECHO_TOLERANCE_PX
    ) {
      acknowledgedTop = actual;
      return;
    }
    acceptMotion(actual, planning);
  }

  function acceptMotion(actual, planning = false) {
    finishInput();
    const movingDown = actual > acknowledgedTop;
    const viewport = viewportFor(currentSessionId);
    viewport.pinned = followsTail(viewport, actual);
    acknowledgedTop = actual;
    if (viewport.pinned) {
      viewport.anchorId = '';
    } else {
      captureAnchor(viewport);
    }
    forgetRunGapLoads('failed');
    const loadOlder = !movingDown && !viewport.pinned;
    if (planning) {
      motionBeforeRender = { loadOlder };
      return;
    }
    if (loadOlder) maybeRequestLoadOlder();
    maybeLoadRunGaps();
    onViewChanged();
  }

  function maybeRequestLoadOlder({ automatic = false, explicit = false } = {}) {
    if (
      destroyed ||
      (scrollbarDrag && !explicit) ||
      restorePending ||
      (automatic &&
        (!hasLayout() || olderHistoryFailed || hasOlderHistoryError())) ||
      loadingOlderSessions.has(currentSessionId) ||
      (!explicit && container.scrollTop > LOAD_OLDER_THRESHOLD_PX) ||
      !shouldLoadOlder()
    ) {
      return;
    }
    const requestedSessionId = currentSessionId;
    const previousScrollHeight = container.scrollHeight;
    olderHistoryFailed = false;
    loadingOlderSessions.add(requestedSessionId);
    Promise.resolve(requestLoadOlder())
      .catch(() => {
        if (!destroyed && currentSessionId === requestedSessionId)
          olderHistoryFailed = true;
        return false;
      })
      .then((loaded) => {
        loadingOlderSessions.delete(requestedSessionId);
        if (!loaded || destroyed || currentSessionId !== requestedSessionId) {
          return;
        }
        // Prepended history grew the content above the reading position.
        // The anchor correction handles this when an anchor exists; without
        // one (layout-less or replaced content), shift the held pixel
        // position by the exact growth so the reading position survives.
        // With a window, the prepended rows enter as a spacer above the
        // mounted anchor, which the correction after rendering covers.
        const growth = container.scrollHeight - previousScrollHeight;
        if (growth > 0 && !virtualActive) {
          const viewport = viewportFor(currentSessionId);
          if (!viewport.pinned) {
            viewport.fallbackTop += growth;
            viewport.fallbackScrollHeight = container.scrollHeight;
          }
        }
        queueContentChanged();
      });
  }

  function maybeLoadRunGaps() {
    if (destroyed || scrollbarDrag || restorePending || !hasLayout()) {
      return;
    }
    const elements = Array.from(
      container.querySelectorAll('[data-history-gap]') ?? [],
    );
    if (elements.length === 0) {
      return;
    }
    const containerRect = container.getBoundingClientRect();
    const reach = container.clientHeight;
    const top = containerRect.top - reach;
    const bottom =
      (containerRect.bottom ?? containerRect.top + container.offsetHeight) +
      reach;
    for (const element of elements) {
      const runId = element.dataset?.historyGap;
      const before = element.dataset?.historyGapBefore ?? '';
      const key = `${runId}\n${before}`;
      if (!runId || runGapLoads.has(key) || !elementHasLayout(element)) {
        continue;
      }
      const rect = element.getBoundingClientRect();
      if (rect.bottom < top || rect.top > bottom) {
        continue;
      }
      loadGap(runId, before);
    }
  }

  async function loadGap(runId, before) {
    const loads = runGapLoads;
    const key = `${runId}\n${before}`;
    if (destroyed || loads.get(key) === 'pending') return;
    loads.set(key, 'pending');
    let loaded = false;
    try {
      loaded = await requestLoadRunHistory({ runId, before });
    } catch {
      // An unavailable page waits for Retry or a new gesture.
    }
    if (destroyed || loads !== runGapLoads) return;
    loads.set(key, loaded ? 'loaded' : 'failed');
    queueContentChanged();
  }

  function forgetRunGapLoads(outcome) {
    for (const [key, state] of runGapLoads) {
      if (state === outcome) {
        runGapLoads.delete(key);
      }
    }
  }

  function timelineItemElements() {
    return Array.from(
      container.querySelectorAll('[data-timeline-item-id]') ?? [],
    );
  }

  function elementHasLayout(element) {
    return (
      element.getBoundingClientRect().height > 0 || element.offsetHeight > 0
    );
  }

  // Record which content element sits at the current reading position, as an
  // offset the correction below can re-apply after content above it resizes.
  // A jump into a spacer temporarily uses the row at the estimated offset.
  function captureAnchor(viewport) {
    viewport.fallbackTop = container.scrollTop;
    viewport.fallbackScrollHeight = container.scrollHeight;
    const containerRect = container.getBoundingClientRect();
    const containerBottom = containerRect.top + container.offsetHeight;
    const visible = timelineItemElements().filter((element) => {
      if (!elementHasLayout(element)) {
        return false;
      }
      const rect = element.getBoundingClientRect();
      return rect.bottom > containerRect.top && rect.top < containerBottom;
    });
    // A row holding a Run history gap is where that Run's earlier steps
    // arrive; anchoring to it would push the content being read down.
    const anchor =
      visible.find(
        (element) => !element.querySelector?.('[data-history-gap]'),
      ) ?? visible[0];
    viewport.estimated = false;
    if (!anchor) {
      viewport.anchorId = '';
      viewport.anchorDelta = 0;
      viewport.readingAnchor = null;
      const origin = virtualActive ? listOrigin() : null;
      if (origin !== null && layout.model.size()) {
        // The next measurement can change thousands of estimates above
        // us. Carry the location through the same row as the window.
        const top = container.scrollTop - origin;
        const index = layout.model.indexAt(top);
        viewport.anchorId = layout.model.idAt(index);
        viewport.anchorDelta = layout.model.offsetOf(index) - top;
        viewport.estimated = true;
      }
      return;
    }
    viewport.anchorId = anchor.dataset.timelineItemId ?? '';
    viewport.anchorDelta = anchor.offsetTop - container.scrollTop;
    viewport.readingAnchor = captureReadingAnchor(anchor, {
      ...containerRect,
      top: containerRect.top,
      bottom: containerBottom,
    });
    const point = viewport.readingAnchor;
    const row = planEntries.get(viewport.anchorId)?.item;
    if (
      point?.scopeId &&
      row?.type === 'assistant_run' &&
      row.items.some((child) => child.id === point.scopeId)
    ) {
      point.sourceItemId = row.sourceItemId ?? row.id;
    }
  }

  // Reading-mode stabilization: derive the position the viewport should hold
  // after the latest content change. The content anchor wins when it still
  // exists; otherwise the last known-good pixel position is held.
  function findAnchorTop(viewport) {
    if (!viewport.anchorId) {
      return null;
    }
    const anchor = timelineItemElements().find(
      (element) =>
        element.dataset.timelineItemId === viewport.anchorId &&
        elementHasLayout(element),
    );
    if (!anchor) {
      return null;
    }
    const readingTop = readingAnchorTop(anchor, viewport.readingAnchor);
    if (readingTop !== null) {
      const top = Math.max(
        0,
        container.scrollTop +
          readingTop -
          container.getBoundingClientRect().top,
      );
      // Keep window aiming and the row fallback aligned with corrections
      // inside the row, including when that paragraph later disappears.
      viewport.anchorDelta = anchor.offsetTop - top;
      return top;
    }
    return Math.max(0, anchor.offsetTop - viewport.anchorDelta);
  }

  // Called (coalesced) after any content growth: streaming deltas, image
  // loads, history pages, session swaps.
  function contentChanged() {
    settlePosition();
    syncWindow();
    maybeRequestLoadOlder({ automatic: true });
    maybeLoadRunGaps();
  }

  // Re-applies the viewport's mode to the current content: a pending restore,
  // following the bottom, or holding the reading anchor.
  function settlePosition() {
    // Retained Chat views still receive content updates while display:none.
    // Zero geometry must neither consume a restore nor replace an anchor.
    if (!container.offsetHeight || scrollbarDrag) return;
    if (restorePending) {
      applyRestore();
      return;
    }
    const viewport = viewportFor(currentSessionId);
    observeMotion();
    if (viewport.pinned) {
      if (inputFrame !== null) return;
      writeBottom();
    } else {
      // A prepend changes the origin of the reader's next movement. Move
      // with the anchor now, before the gesture can land inside a spacer.
      const anchorTop = findAnchorTop(viewport);
      if (inputFrame !== null && anchorTop === null) return;
      const desired = anchorTop ?? viewport.fallbackTop;
      const delta = desired - container.scrollTop;
      if (
        delta > PROGRAMMATIC_ECHO_TOLERANCE_PX &&
        container.scrollTop <= LOAD_OLDER_THRESHOLD_PX &&
        hasOlderHistoryError()
      ) {
        // Holding the first row here would push a newly inserted error
        // and its Retry button above the viewport.
        writeScroll(0);
        captureAnchor(viewport);
      } else if (
        Math.abs(delta) > PROGRAMMATIC_ECHO_TOLERANCE_PX &&
        (delta < 0 ||
          container.scrollTop + container.offsetHeight < container.scrollHeight)
      ) {
        writeScroll(desired);
      }
      if (
        anchorTop !== null &&
        Math.abs(container.scrollTop - anchorTop) <=
          PROGRAMMATIC_ECHO_TOLERANCE_PX
      ) {
        viewport.fallbackTop = container.scrollTop;
        viewport.fallbackScrollHeight = container.scrollHeight;
      }
    }
    // Growing the composer or collapsing a row can move the bottom without
    // a scroll event. Jump to latest follows the resulting distance.
    if (hasLayout()) onViewChanged();
  }

  function queueContentChanged() {
    contentSyncQueued = true;
    queueFrame();
  }

  // Scroll and resize share a frame. After a prepend the old pixel offset
  // is invalid until the mounted reading point has been restored.
  function queueFrame() {
    if (destroyed || contentSyncFrame !== null) return;
    if (typeof requestAnimationFrame !== 'function') flushFrame();
    else contentSyncFrame = requestAnimationFrame(flushFrame);
  }

  function flushFrame() {
    contentSyncFrame = null;
    if (contentSyncQueued) {
      contentSyncQueued = false;
      contentChanged();
    } else syncWindow();
  }

  // Save the outgoing session's viewport, then prepare the incoming one. Must
  // run before the DOM swap so anchors are captured against the old content.
  function sessionChanged(sessionId) {
    finishScrollbarDrag();
    saveViewport(currentSessionId);
    releaseReservedRows();
    currentSessionId = sessionId || '';
    layout = layoutFor(currentSessionId);
    interactionHolds?.releaseAll();
    const viewport = viewportFor(currentSessionId);
    runGapLoads = new Map();
    olderHistoryFailed = false;
    restorePending = true;
    motionBeforeRender = null;
    finishInput();
    aimWindow(viewport);
    onViewChanged();
  }

  // Points the window at the viewport's saved position: the tail when
  // pinned, otherwise the rows around the saved anchor. The restore then
  // takes its final position from the mounted anchor.
  function aimWindow(viewport) {
    if (viewport.pinned) {
      layout.window.showTail();
    } else if (viewport.anchorId) {
      layout.window.showAround(viewport.anchorId, viewport.anchorDelta);
    } else {
      layout.window.showOffset(viewport.fallbackTop);
    }
    correctedLayoutKey = null;
    if (virtualActive) {
      publish();
    }
  }

  function saveViewport(sessionId) {
    if (!sessionId || restorePending || !container.offsetHeight) {
      return;
    }
    const viewport = viewportFor(sessionId);
    viewport.pinned = followsTail(viewport, container.scrollTop);
    if (viewport.pinned) {
      viewport.anchorId = '';
      return;
    }
    captureAnchor(viewport);
  }

  function applyRestore() {
    restorePending = false;
    const viewport = viewportFor(currentSessionId);
    if (viewport.pinned) {
      writeBottom();
      onViewChanged();
      return;
    }
    const anchorTop = findAnchorTop(viewport);
    if (anchorTop !== null) {
      writeScroll(anchorTop);
      viewport.fallbackTop = container.scrollTop;
      viewport.fallbackScrollHeight = container.scrollHeight;
      onViewChanged();
      return;
    }
    if (
      viewport.fallbackScrollHeight > 0 &&
      container.scrollHeight === viewport.fallbackScrollHeight
    ) {
      // Same content height since capture: the absolute pixel position is
      // still safe (layout-less environments, stable content).
      writeScroll(viewport.fallbackTop);
      onViewChanged();
      return;
    }
    // The anchor is gone and the height changed: the bottom is the only safe,
    // non-surprising landing. Resume following from there.
    viewport.pinned = true;
    if (virtualActive) {
      aimWindow(viewport);
    }
    writeBottom();
    onViewChanged();
  }

  // Explicit follow requests: jump-to-latest click, submitted turn, sub-agent
  // live tail.
  function pinToBottom() {
    forceFollowOnNextRestore();
    if (container.offsetHeight) applyRestore();
  }

  function forceFollowOnNextRestore() {
    finishScrollbarDrag();
    finishInput();
    const viewport = viewportFor(currentSessionId);
    viewport.pinned = true;
    viewport.anchorId = '';
    viewport.readingAnchor = null;
    restorePending = true;
    aimWindow(viewport);
  }

  function finishScrollbarDrag() {
    if (!scrollbarDrag) return;
    const viewport = viewportFor(currentSessionId);
    const { endpoint } = scrollbarDrag;
    // Direction belongs to the fixed track; distance from the tail belongs
    // to the mapped reading point on the restored range.
    const inputTop = container.scrollTop;
    const top = hasLayout() ? scrollbarDrag.align() : null;
    scrollbarDrag.clear();
    scrollbarDrag = null;
    if (top === null) return;
    viewport.pinned = endpoint
      ? endpoint === 'bottom'
      : followsTail(viewport, top, inputTop);
    // Transfer the last displayed point to the real range before paint.
    // Only now may the next prepend or resize correct through an anchor.
    if (viewport.pinned) {
      viewport.anchorId = '';
      writeBottom();
    } else {
      writeScroll(endpoint === 'top' ? 0 : top);
      captureAnchor(viewport);
    }
    queueContentChanged();
  }

  function noteUserInput({
    upward = null,
    disclosure = false,
    pointer = null,
  } = {}) {
    finishScrollbarDrag();
    if (destroyed || !container.offsetHeight) return;
    if (restorePending || disclosure) {
      restorePending = false;
      acceptMotion(container.scrollTop);
    }
    if (pointer && virtualActive) {
      scrollbarDrag = startScrollbarDrag(
        container,
        content,
        pointer,
        finishScrollbarDrag,
      );
      if (scrollbarDrag) finishInput();
    }
    if (upward === null) return;
    if (upward && container.scrollTop <= 0) {
      // No scroll event at the top, including on a short page.
      acceptMotion(container.scrollTop);
      if (isNearBottom()) maybeRequestLoadOlder();
      return;
    }
    if (!upward && viewportFor(currentSessionId).pinned) return;
    if (inputFrame === null) {
      inputFrame = requestFrame(() => {
        inputFrame = null;
        queueContentChanged();
      });
    }
    if (upward) maybeRequestLoadOlder();
  }

  // --- Window ---------------------------------------------------------------

  function publish() {
    if (!destroyed) {
      onWindowChanged();
    }
  }

  // Holds change from component effects; the renderer re-plans after them.
  function queuePublish() {
    if (!virtualActive || publishQueued) {
      return;
    }
    publishQueued = true;
    queueMicrotask(() => {
      publishQueued = false;
      publish();
    });
  }

  // A late step can push an existing answer across a part boundary without
  // changing either part's id. Follow the saved text within the same Run.
  function rebindReadingPoint(viewport, items, model) {
    const point = viewport.readingAnchor;
    if (viewport.pinned || !point?.sourceItemId) return false;
    const ownsPoint = (row) =>
      row?.type === 'assistant_run' &&
      (row.sourceItemId ?? row.id) === point.sourceItemId &&
      row.items.some((child) => child.id === point.scopeId);
    if (ownsPoint(items[model.indexOf(viewport.anchorId)])) return false;
    const target = items.find(ownsPoint);
    if (!target) return false;
    viewport.anchorId = target.id;
    viewport.anchorDelta = 0;
    return true;
  }

  // The rows and spacers to mount for `items` of the Session `sessionId`, as
  // keyed entries: rows `{ key, item }`, spacers `{ key, spacer, height }`.
  // Before the timeline has shown layout, every row.
  function renderPlan(items, sessionId = currentSessionId) {
    // Sample against the old rows and extent. The browser can clamp while
    // swapping rows or reflowing spacers, before the scroll event arrives.
    if (sessionId === currentSessionId && !restorePending && hasLayout())
      observeMotion({ planning: true });
    const { model, window: rowWindow } = layoutFor(sessionId || '');
    const rowsChanged = model.sync(items);
    if (!resizeObserver) contentWidth = content?.getBoundingClientRect().width;
    const widthChanged = model.setWidth(contentWidth);
    if (widthChanged) {
      releaseReservedRows();
      measureMountedRows(model);
    }
    // A reconnect can insert many rows at once. Re-aim before mounting
    // them, preserving the reading point or going directly to the new tail.
    const viewport = viewportFor(sessionId);
    const pointMoved = rebindReadingPoint(viewport, items, model);
    if (rowsChanged || widthChanged || pointMoved) {
      if (viewport.pinned) rowWindow.showTail();
      else if (model.indexOf(viewport.anchorId) !== undefined)
        rowWindow.showAround(viewport.anchorId, viewport.anchorDelta);
      else rowWindow.showOffset(viewport.fallbackTop);
      correctedLayoutKey = null;
    }
    if (!virtualActive) {
      plannedLayoutKey = null;
      return stableEntries(
        items.map((item, index) => ({ key: item.id, item, index })),
      );
    }
    const { entries, layoutKey } = rowWindow.plan(items);
    plannedLayoutKey = `${sessionId}\n${layoutKey}`;
    return stableEntries(entries);
  }

  function stableEntries(entries) {
    const nextEntries = new Map();
    const stable = entries.map((entry) => {
      const previous = planEntries.get(entry.key);
      const unchanged = entry.spacer
        ? previous?.spacer && previous.height === entry.height
        : previous?.item === entry.item && previous.index === entry.index;
      const result = unchanged ? previous : entry;
      nextEntries.set(entry.key, result);
      return result;
    });
    planEntries = nextEntries;
    return stable;
  }

  // The renderer applied the latest plan. Measures rows that just mounted,
  // corrects the position before the browser paints when mounted rows or
  // spacers changed, and extends the window if the viewport is not covered.
  // Then loads Run history gaps that came near the settled position.
  function rendered() {
    applyRenderedLayout();
    if (motionBeforeRender) {
      const { loadOlder } = motionBeforeRender;
      motionBeforeRender = null;
      if (loadOlder) maybeRequestLoadOlder();
      onViewChanged();
    }
    forgetRunGapLoads('loaded');
    maybeRequestLoadOlder({ automatic: true });
    maybeLoadRunGaps();
  }

  function applyRenderedLayout() {
    const layoutReady = hasLayout();
    observeRows(layoutReady);
    if (!virtualActive) {
      if (layoutReady && contentHasLayout()) {
        activate();
      }
      return;
    }
    if (!layoutReady) {
      return;
    }
    if (plannedLayoutKey !== correctedLayoutKey) {
      correctedLayoutKey = plannedLayoutKey;
      // The browser may clamp while old rows are removed, before their
      // replacement spacer exists. Nothing scrolled between these reads.
      acknowledgedTop = container.scrollTop;
      settlePosition();
      captureMissingAnchor();
    } else if (inputFrame !== null) {
      // Filling a gap inside a mounted Run can keep all row ids unchanged.
      settlePosition();
    }
    if (syncWindowUpdates >= MAX_SYNC_WINDOW_UPDATES_PER_FRAME) {
      queueFrame();
      return;
    }
    if (syncWindow()) {
      if (syncWindowUpdates === 0) {
        requestFrame(() => {
          syncWindowUpdates = 0;
        });
      }
      syncWindowUpdates += 1;
    }
  }

  function contentHasLayout() {
    return Boolean(content && content.getBoundingClientRect().height > 0);
  }

  // All rows are mounted and measured at this point, so the window collapses
  // around the current position without moving it.
  function activate() {
    virtualActive = true;
    const viewport = viewportFor(currentSessionId);
    if (!restorePending && !viewport.pinned) {
      captureAnchor(viewport);
    }
    aimWindow(viewport);
  }

  // Replace the estimated jump destination with a measured reading point.
  function captureMissingAnchor() {
    const viewport = viewportFor(currentSessionId);
    if (
      !restorePending &&
      inputFrame === null &&
      !viewport.pinned &&
      (viewport.estimated ||
        !viewport.anchorId ||
        layout.model.indexOf(viewport.anchorId) === undefined)
    ) {
      captureAnchor(viewport);
    }
  }

  // Observes rows that mounted since the last update and measures them at
  // once, so the window decision after this update already knows them.
  function observeRows(layoutReady) {
    if (!content) {
      return;
    }
    for (const element of observedRows.keys()) {
      if (!element.isConnected) {
        resizeObserver?.unobserve(element);
        observedRows.delete(element);
        reservedRows.delete(element);
      }
    }
    const { model } = layout;
    for (const element of content.children) {
      const id = element.dataset?.timelineItemId;
      if (id === undefined) {
        continue;
      }
      const observed = observedRows.get(element);
      if (observed?.id === id && observed.model === model) {
        continue;
      }
      if (!observed) {
        resizeObserver?.observe(element);
      }
      observedRows.set(element, { id, model });
      if (layoutReady) {
        const height = model.measuredHeight(id);
        if (height > 0 && hasPendingImages(element)) {
          element.style.minHeight = `${height}px`;
          reservedRows.add(element);
        }
        model.setMeasured(id, element.getBoundingClientRect().height);
      }
    }
  }

  function handleResize(entries) {
    const layoutReady = hasLayout();
    if (entries.some((entry) => entry.target === container))
      finishScrollbarDrag();
    const column = entries.find((entry) => entry.target === content);
    if (column) {
      contentWidth =
        column.borderBoxSize?.[0]?.inlineSize ??
        content.getBoundingClientRect().width;
    }
    const widthChanged = layoutReady && layout.model.setWidth(contentWidth);
    if (widthChanged) {
      releaseReservedRows();
      // ResizeObserver need not include every row in this delivery. Seed the
      // new width from all mounted rows and discard every offscreen height.
      measureMountedRows(layout.model);
      // Keep the row/text anchor while spacer estimates change. The normal
      // post-render correction applies against the new layout before paint.
      aimWindow(viewportFor(currentSessionId));
    }
    for (const entry of entries) {
      const row = observedRows.get(entry.target);
      if (!row || !layoutReady) {
        continue;
      }
      row.model.setMeasured(
        row.id,
        entry.borderBoxSize?.[0]?.blockSize ??
          entry.target.getBoundingClientRect().height,
      );
    }
    if (!virtualActive && layoutReady && contentHasLayout()) {
      activate();
    }
    queueContentChanged();
  }

  function measureMountedRows(model) {
    for (const [element, row] of observedRows) {
      if (row.model === model && element.isConnected) {
        model.setMeasured(row.id, element.getBoundingClientRect().height);
      }
    }
    model.refreshEstimates();
  }

  function hasPendingImages(element) {
    return Array.from(element.querySelectorAll('img')).some(
      (image) => !image.complete,
    );
  }

  function handleImageSettled(event) {
    if (event.target?.tagName !== 'IMG') return;
    const row = event.target.closest('[data-timeline-item-id]');
    const observed = observedRows.get(row);
    if (!observed || !row.isConnected) return;
    if (reservedRows.has(row) && !hasPendingImages(row)) {
      row.style.minHeight = '';
      reservedRows.delete(row);
    }
    // Learn the loaded size before a queued window update can unmount this
    // row using its pre-load height; ResizeObserver may deliver afterward.
    observed.model.setMeasured(observed.id, row.getBoundingClientRect().height);
    queueContentChanged();
  }

  function releaseReservedRows() {
    for (const row of reservedRows) row.style.minHeight = '';
    reservedRows.clear();
  }

  // Content y of the top spacer, which starts the row list.
  function listOrigin() {
    for (const element of content?.children ?? []) {
      if (element.dataset?.timelineSpacer !== undefined) {
        return (
          element.getBoundingClientRect().top -
          container.getBoundingClientRect().top +
          container.scrollTop
        );
      }
    }
    return null;
  }

  // Moves the window to cover the viewport; returns whether it changed.
  function syncWindow() {
    // A width or Session change has already aimed at an anchor in the
    // new model. The old DOM still has the old spacers until rendered().
    if (
      !virtualActive ||
      restorePending ||
      correctedLayoutKey === null ||
      !hasLayout()
    ) {
      return false;
    }
    observeMotion();
    // While a gesture may still move, keep the window around the saved
    // anchor. A prepend can put the old numeric offset many pages away.
    if (inputFrame !== null) return false;
    scrollbarDrag?.align();
    const origin = listOrigin();
    if (origin === null) {
      return false;
    }
    const viewport = viewportFor(currentSessionId);
    const changed = layout.window.update(
      container.scrollTop - origin,
      container.clientHeight,
      { followTail: viewport.pinned },
    );
    if (changed) {
      publish();
    }
    return changed;
  }

  // Keeps row `id` of the displayed Session mounted outside the window until
  // the returned release runs.
  function hold(id) {
    const release = layout.window.hold(id);
    queuePublish();
    return () => {
      if (release()) {
        queuePublish();
      }
    };
  }

  function destroy() {
    destroyed = true;
    scrollbarDrag?.clear();
    scrollbarDrag = null;
    container.removeEventListener('scroll', handleContainerScroll);
    if (contentSyncFrame !== null) {
      cancelFrame(contentSyncFrame);
    }
    finishInput();
    contentSyncFrame = null;
    contentSyncQueued = false;
    resizeObserver?.disconnect();
    content?.removeEventListener('load', handleImageSettled, true);
    content?.removeEventListener('error', handleImageSettled, true);
    releaseReservedRows();
    interactionHolds?.destroy();
    observedRows.clear();
    loadingOlderSessions.clear();
    runGapLoads.clear();
    viewports.clear();
    layouts.clear();
  }

  return {
    retryOlderHistory: () => maybeRequestLoadOlder({ explicit: true }),
    retryRunHistory: (gap) => loadGap(gap.run_id, gap.before),
    contentChanged: queueContentChanged,
    sessionChanged,
    // Mount a viewport row in reading mode, then align the rendered match,
    // which may be deep inside a tall Markdown row.
    revealRow(id) {
      finishScrollbarDrag();
      const viewport = viewportFor(currentSessionId);
      restorePending = false;
      finishInput();
      viewport.pinned = false;
      viewport.anchorId = id;
      viewport.estimated = false;
      viewport.anchorDelta = 0;
      viewport.readingAnchor = null;
      aimWindow(viewport);
      onViewChanged();
    },
    alignSearchMatch(element, range) {
      const rect = range?.getBoundingClientRect?.();
      const top = rect?.height ? rect.top : element.getBoundingClientRect().top;
      writeScroll(
        container.scrollTop +
          top -
          container.getBoundingClientRect().top -
          container.offsetHeight * 0.25,
      );
      const viewport = viewportFor(currentSessionId);
      viewport.pinned = false;
      captureAnchor(viewport);
      syncWindow();
      onViewChanged();
    },
    pinToBottom,
    forceFollowOnNextRestore,
    noteUserInput,
    isNearBottom,
    isRestorePending: () => restorePending,
    renderPlan,
    rendered,
    hold,
    destroy,
  };
}
