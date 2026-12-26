import { elementHasLayout } from './rowMeasurements.js';

const LOAD_OLDER_THRESHOLD_PX = 48;

// The controller decides when motion and restoration allow a read. Keep
// outstanding History pages across Session changes, but retire Run gaps
// with the rows that requested them.
export function createHistoryPaging(
  container,
  {
    canLoad,
    hasLayout,
    shouldLoadOlder,
    hasOlderHistoryError,
    requestLoadOlder,
    requestLoadRunHistory,
    onPrepend,
    queueContentChanged,
  },
) {
  let currentSessionId = '';
  let destroyed = false;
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

  function sessionChanged(sessionId) {
    currentSessionId = sessionId;
    runGapLoads = new Map();
    olderHistoryFailed = false;
  }

  function maybeRequestLoadOlder({ automatic = false, explicit = false } = {}) {
    if (
      destroyed ||
      !canLoad(explicit) ||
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
        onPrepend(container.scrollHeight - previousScrollHeight);
        queueContentChanged();
      });
  }

  function maybeLoadRunGaps() {
    if (destroyed || !canLoad(false) || !hasLayout()) {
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

  function destroy() {
    destroyed = true;
    loadingOlderSessions.clear();
    runGapLoads.clear();
  }

  return {
    sessionChanged,
    maybeRequestLoadOlder,
    maybeLoadRunGaps,
    forgetRunGapLoads,
    shouldKeepRetryVisible: () =>
      container.scrollTop <= LOAD_OLDER_THRESHOLD_PX && hasOlderHistoryError(),
    retryRunHistory: (gap) => loadGap(gap.run_id, gap.before),
    destroy,
  };
}
