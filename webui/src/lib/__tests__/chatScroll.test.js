import { describe, expect, it, vi } from 'vitest';

import { createChatScrollController } from '../chatScroll.js';

// A controllable fake of the browser scroll container: assignments to
// scrollTop are stored verbatim (like the real property before clamping),
// geometry fields are plain writable values, and element rects are
// viewport-relative like real getBoundingClientRect results.
function createFakeContainer() {
  const container = {
    scrollHeight: 2000,
    offsetHeight: 500,
    scrollTop: 0,
    scrollTo: vi.fn(),
    listeners: {},
    addEventListener(type, handler) {
      this.listeners[type] = handler;
    },
    removeEventListener(type) {
      delete this.listeners[type];
    },
    dispatchScroll() {
      this.listeners.scroll?.();
    },
    querySelectorAll: vi.fn(() => []),
    getBoundingClientRect: () => ({ top: 0 }),
  };
  return container;
}

function createClampedContainer() {
  const container = createFakeContainer();
  let top = 0;
  Object.defineProperty(container, 'scrollTop', {
    get: () => top,
    set(value) {
      top = Math.max(
        0,
        Math.min(value, container.scrollHeight - container.offsetHeight),
      );
    },
  });
  return container;
}

function createElement(id, offsetTop, container) {
  return {
    dataset: { timelineItemId: id },
    offsetTop,
    offsetHeight: 40,
    getBoundingClientRect: () => ({
      top: offsetTop - container.scrollTop,
      height: 40,
      bottom: offsetTop - container.scrollTop + 40,
    }),
  };
}

function createController(container, overrides = {}) {
  return createChatScrollController(container, {
    onViewChanged: vi.fn(),
    shouldLoadOlder: () => false,
    requestLoadOlder: async () => false,
    ...overrides,
  });
}

describe('createChatScrollController', () => {
  it('treats a scroll event matching the last written position as its own echo', () => {
    const container = createFakeContainer();
    const onViewChanged = vi.fn();
    const controller = createController(container, { onViewChanged });

    controller.sessionChanged('session-a');
    // Apply the pending follow restore.
    controller.contentChanged();
    expect(container.scrollTop).toBe(2000);
    onViewChanged.mockClear();

    // The browser echoes the write back; it must not reclassify anything.
    container.dispatchScroll();
    expect(onViewChanged).not.toHaveBeenCalled();
    controller.destroy();
  });

  it('classifies a diverging scroll event as user motion and pins at the bottom', () => {
    const container = createFakeContainer();
    const onViewChanged = vi.fn();
    const controller = createController(container, { onViewChanged });
    controller.sessionChanged('session-a');
    controller.contentChanged();
    onViewChanged.mockClear();

    container.scrollTop = 1980;
    container.dispatchScroll();

    expect(onViewChanged).toHaveBeenCalled();
    expect(controller.isNearBottom()).toBe(true);
    // Pinned viewport follows subsequent growth.
    container.scrollHeight = 2400;
    controller.contentChanged();
    expect(container.scrollTop).toBe(2400);
    controller.destroy();
  });

  it.each(['pinned', 'reading'])(
    'preserves upward motion from %s before its scroll event arrives',
    (mode) => {
      const container = createClampedContainer();
      const controller = createController(container);
      let earlierTop = 650;
      container.querySelectorAll = vi.fn(() => [
        createElement('earlier', earlierTop, container),
        createElement('later', 1000, container),
      ]);
      controller.sessionChanged('session-a');
      controller.contentChanged();
      if (mode === 'reading') {
        container.scrollTop = 900;
        container.dispatchScroll();
      }
      const before = container.scrollTop;
      controller.noteUserInput({ upward: true });
      // A queued echo from the preceding correction is not this gesture.
      container.dispatchScroll();
      container.scrollHeight = 2400;
      controller.contentChanged();
      expect(container.scrollTop).toBe(before);

      // The browser has moved, but a queued content/resize update runs
      // before the scroll listener. It must not undo the reader's movement.
      container.scrollTop = 600;
      // Fast wheel input can arrive again before the first scroll event.
      controller.noteUserInput({ upward: true });
      container.scrollHeight = 2600;
      controller.contentChanged();
      expect(container.scrollTop).toBe(600);

      // Accept that new reading anchor immediately: a further reflow above
      // it still needs compensation before the delayed scroll event.
      earlierTop += 120;
      container.scrollHeight += 120;
      controller.contentChanged();
      expect(container.scrollTop).toBe(720);
      container.dispatchScroll();
      controller.contentChanged();
      expect(container.scrollTop).toBe(720);
      controller.destroy();
    },
  );

  it('lets small upward steps leave the live tail until scrolling back down', () => {
    const container = createClampedContainer();
    const controller = createController(container);
    controller.sessionChanged('session-a');
    controller.contentChanged();
    container.scrollTop -= 14;
    container.dispatchScroll();
    container.scrollHeight += 20;
    controller.contentChanged();
    expect(container.scrollTop).toBe(1486);
    controller.sessionChanged('session-b');
    controller.contentChanged();
    controller.sessionChanged('session-a');
    controller.contentChanged();
    expect(container.scrollTop).toBe(1486);
    container.scrollTop += 12;
    container.dispatchScroll();
    container.scrollHeight += 20;
    controller.contentChanged();
    expect(container.scrollTop).toBe(1540);
    controller.destroy();
  });

  it('keeps following after upward input that cannot move a short timeline', () => {
    const container = createClampedContainer();
    container.scrollHeight = 500;
    const controller = createController(container);
    controller.sessionChanged('session-a');
    controller.contentChanged();

    // The browser sends no scroll event: the gesture cannot move above zero.
    controller.noteUserInput({ upward: true });
    container.scrollHeight = 800;
    controller.contentChanged();
    expect(container.scrollTop).toBe(300);
    expect(controller.isNearBottom()).toBe(true);

    container.scrollHeight = 1100;
    controller.contentChanged();
    expect(container.scrollTop).toBe(600);
    controller.destroy();
  });

  it('resumes following if the composer grows during an ineffective gesture', async () => {
    vi.useFakeTimers();
    try {
      const container = createClampedContainer();
      const controller = createController(container);
      controller.sessionChanged('session-a');
      controller.contentChanged();
      controller.noteUserInput({ upward: true });
      container.offsetHeight -= 200;
      controller.contentChanged();
      await vi.runOnlyPendingTimersAsync();
      expect(container.scrollTop).toBe(1700);
      controller.destroy();
    } finally {
      vi.useRealTimers();
    }
  });

  it('accepts motion to the end before its scroll event, even without wheel input', () => {
    const container = createClampedContainer();
    const controller = createController(container);
    controller.sessionChanged('session-a');
    controller.contentChanged();
    container.scrollTop = 1335;
    container.dispatchScroll();
    // The browser applies a drag after layout but before the queued correction.
    container.offsetHeight += 28;
    container.scrollTop = container.scrollHeight;
    controller.contentChanged();
    expect(container.scrollTop).toBe(1472);
    container.dispatchScroll();
    container.offsetHeight -= 128;
    controller.contentChanged();
    expect(container.scrollTop).toBe(1600);
    controller.destroy();
  });

  it('holds a reading position stable while content grows below', () => {
    const container = createFakeContainer();
    const controller = createController(container);
    controller.sessionChanged('session-a');
    controller.contentChanged();

    container.scrollTop = 600;
    container.dispatchScroll();
    container.scrollHeight = 2400;
    controller.contentChanged();

    expect(container.scrollTop).toBe(600);
    // A brief resize can clamp the reading point without relinquishing it.
    container.offsetHeight = 2000;
    container.scrollTop = 400;
    container.dispatchScroll();
    container.offsetHeight = 500;
    controller.contentChanged();
    expect(container.scrollTop).toBe(600);
    controller.destroy();
  });

  it.each(['no input', 'ineffective upward input'])(
    'corrects growth above the reading anchor after %s',
    async (input) => {
      vi.useFakeTimers();
      try {
        const container = createFakeContainer();
        const items = [
          createElement('item-1', 100, container),
          createElement('item-2', 700, container),
        ];
        container.querySelectorAll = vi.fn(() => items);
        const controller = createController(container);
        controller.sessionChanged('session-a');
        controller.contentChanged();

        // User reads at a position where item-2 sits 120px below the top edge.
        container.scrollTop = 580;
        container.dispatchScroll();
        expect(items[1].offsetTop - container.scrollTop).toBe(120);

        if (input === 'ineffective upward input') {
          controller.noteUserInput({ upward: true });
        }

        // Content above the anchor grows by 90px; the anchor must stay put.
        items[0].offsetTop = 190;
        items[1].offsetTop = 790;
        controller.contentChanged();
        await vi.runOnlyPendingTimersAsync();
        expect(container.scrollTop).toBe(670);
        expect(items[1].offsetTop - container.scrollTop).toBe(120);
        // An edit can remove the row after the successful correction.
        items.pop();
        controller.contentChanged();
        expect(container.scrollTop).toBe(670);
        controller.destroy();
      } finally {
        vi.useRealTimers();
      }
    },
  );

  it.each(['render', 'content change', 'restore'])(
    'loads older History near the top after %s and stops automatic retries on failure',
    async (trigger) => {
      const container = createClampedContainer();
      container.clientHeight = 500;
      let hasOlder = false;
      const pages = [];
      const requestLoadOlder = vi.fn(
        () => new Promise((resolve, reject) => pages.push({ resolve, reject })),
      );
      const controller = createController(container, {
        shouldLoadOlder: () => hasOlder,
        requestLoadOlder,
      });
      const settle = () => new Promise((resolve) => setTimeout(resolve, 0));
      controller.sessionChanged('session-a');
      controller.contentChanged();
      container.scrollTop = 30;
      container.dispatchScroll();
      if (trigger === 'restore') {
        controller.sessionChanged('session-b');
        controller.contentChanged();
        controller.sessionChanged('session-a');
      }
      hasOlder = true;
      if (trigger === 'render') controller.rendered();
      else controller.contentChanged();
      expect(requestLoadOlder).toHaveBeenCalledTimes(1);

      // A page too small to move us out of reach needs another read without
      // another wheel/keyboard gesture.
      pages[0].resolve(true);
      await settle();
      expect(requestLoadOlder).toHaveBeenCalledTimes(2);
      pages[1].reject(new Error('offline'));
      await settle();
      // A render sees movement away from the failure before the scroll
      // event. It must not interpret that movement as an upward retry.
      container.scrollTop = 40;
      controller.renderPlan([]);
      controller.rendered();
      controller.contentChanged();
      expect(requestLoadOlder).toHaveBeenCalledTimes(2);

      controller.noteUserInput({ upward: true });
      expect(requestLoadOlder).toHaveBeenCalledTimes(3);
      hasOlder = false;
      pages[2].resolve(true);
      await settle();
      controller.destroy();
    },
  );

  it('lets scrollbar input take over before a passive restore completes', () => {
    const container = createClampedContainer();
    const controller = createController(container);
    controller.sessionChanged('session-a');
    controller.noteUserInput();
    container.scrollTop = 200;
    container.dispatchScroll();
    controller.contentChanged();
    expect(container.scrollTop).toBe(200);
    expect(controller.isRestorePending()).toBe(false);
    controller.destroy();
  });

  it('requests older history once when a user scroll reaches the top', async () => {
    const container = createFakeContainer();
    const requestLoadOlder = vi.fn(async () => true);
    const controller = createController(container, {
      shouldLoadOlder: () => true,
      requestLoadOlder,
    });
    controller.sessionChanged('session-a');
    controller.contentChanged();

    container.scrollTop = 10;
    container.dispatchScroll();
    await Promise.resolve();

    expect(requestLoadOlder).toHaveBeenCalledTimes(1);

    // Prepended history grew content above; the held pixel position shifts
    // by the exact growth so the reading position survives the prepend.
    container.scrollHeight = 2600;
    await Promise.resolve();
    await new Promise((resolve) => setTimeout(resolve, 0));
    controller.contentChanged();
    expect(container.scrollTop).toBe(610);
    controller.destroy();
  });

  it.each(['other-session', 'returned-session', 'destroyed'])(
    'keeps older page requests independent with %s completion',
    async (completion) => {
      const container = createClampedContainer();
      const pending = [];
      const onViewChanged = vi.fn();
      const requestLoadOlder = vi.fn(
        () =>
          new Promise((resolve) => {
            pending.push(resolve);
          }),
      );
      const controller = createController(container, {
        onViewChanged,
        shouldLoadOlder: () => true,
        requestLoadOlder,
      });
      const reachTop = () => {
        container.scrollTop = 0;
        container.dispatchScroll();
      };
      const settlePage = async (index) => {
        pending[index](true);
        await Promise.resolve();
        await Promise.resolve();
      };

      controller.sessionChanged('session-a');
      controller.contentChanged();
      reachTop();
      controller.noteUserInput({ upward: true });
      expect(requestLoadOlder).toHaveBeenCalledTimes(1);

      controller.sessionChanged('session-b');
      controller.contentChanged();
      reachTop();
      expect(requestLoadOlder).toHaveBeenCalledTimes(2);

      if (completion === 'returned-session') {
        controller.sessionChanged('session-a');
        controller.contentChanged();
        controller.noteUserInput({ upward: true });
        expect(requestLoadOlder).toHaveBeenCalledTimes(2);
      } else if (completion === 'destroyed') {
        controller.destroy();
      }

      onViewChanged.mockClear();
      container.scrollHeight += 400;
      await settlePage(0);
      expect(container.scrollTop).toBe(
        completion === 'returned-session' ? 400 : 0,
      );
      expect(onViewChanged).not.toHaveBeenCalled();

      // B owns its own request until it settles, even after A completes.
      if (completion === 'other-session') {
        controller.noteUserInput({ upward: true });
        expect(requestLoadOlder).toHaveBeenCalledTimes(2);
        onViewChanged.mockClear();
      }
      const topBeforeSecondCompletion = container.scrollTop;
      await settlePage(1);
      expect(container.scrollTop).toBe(
        completion === 'other-session' ? 400 : topBeforeSecondCompletion,
      );
      expect(onViewChanged).not.toHaveBeenCalled();
      controller.destroy();
    },
  );

  it('retries older History on upward input without leaving the top', async () => {
    const container = createClampedContainer();
    let errorHeight = 0;
    container.querySelectorAll = vi.fn(() => [
      createElement('oldest', errorHeight, container),
    ]);
    const requestLoadOlder = vi.fn().mockRejectedValue(new Error('offline'));
    const controller = createController(container, {
      shouldLoadOlder: () => true,
      hasOlderHistoryError: () => errorHeight > 0,
      requestLoadOlder,
    });
    controller.sessionChanged('session-a');
    controller.contentChanged();
    container.scrollTop = 0;
    container.dispatchScroll();
    await Promise.resolve();
    await Promise.resolve();

    // The error above the oldest row must remain readable.
    errorHeight = 54;
    controller.contentChanged();
    expect(container.scrollTop).toBe(0);
    expect(requestLoadOlder).toHaveBeenCalledTimes(1);
    // Still at zero, so the browser has no new scroll event to dispatch.
    controller.noteUserInput({ upward: true });
    expect(requestLoadOlder).toHaveBeenCalledTimes(2);
    await Promise.resolve();
    await Promise.resolve();
    // A small movement away from the error must not cause a retry or snap.
    container.scrollTop = 12;
    container.dispatchScroll();
    controller.contentChanged();
    expect(requestLoadOlder).toHaveBeenCalledTimes(2);
    expect(container.scrollTop).toBe(12);
    controller.destroy();
  });

  it('loads a Run history gap near the viewport below the reading anchor', async () => {
    const container = createFakeContainer();
    container.clientHeight = 500;
    container.getBoundingClientRect = () => ({ top: 0, bottom: 500 });
    const gapRow = createElement('run:part:-1', 100, container);
    const stepsRow = createElement('run:part:0', 140, container);
    const gap = createElement('gap', 120, container);
    gap.dataset = { historyGap: 'run', historyGapBefore: 'step-100' };
    gapRow.querySelector = () => gap;
    stepsRow.querySelector = () => null;
    container.querySelectorAll = vi.fn((selector) =>
      selector === '[data-history-gap]' ? [gap] : [gapRow, stepsRow],
    );
    const pages = [];
    const requestLoadRunHistory = vi.fn(
      () => new Promise((resolve, reject) => pages.push({ resolve, reject })),
    );
    const controller = createController(container, { requestLoadRunHistory });
    const settle = () => new Promise((resolve) => setTimeout(resolve, 0));
    const scrollTo = (top) => {
      container.scrollTop = top;
      container.dispatchScroll();
    };
    controller.sessionChanged('session-a');
    controller.contentChanged();
    // Pinned far below: the gap is out of reach.
    expect(requestLoadRunHistory).not.toHaveBeenCalled();

    scrollTo(110);
    scrollTo(105);
    expect(requestLoadRunHistory).toHaveBeenCalledExactlyOnceWith({
      runId: 'run',
      before: 'step-100',
    });

    // The earlier steps arrive between the gap row and the steps being read,
    // and the next gap is still within reach.
    stepsRow.offsetTop += 300;
    gap.dataset.historyGapBefore = 'step-0';
    pages[0].resolve(true);
    await settle();
    expect(stepsRow.offsetTop - container.scrollTop).toBe(35);
    expect(requestLoadRunHistory).toHaveBeenLastCalledWith({
      runId: 'run',
      before: 'step-0',
    });

    // A failed page waits for real user motion.
    pages[1].reject(new Error('offline'));
    await settle();
    controller.rendered();
    expect(requestLoadRunHistory).toHaveBeenCalledTimes(2);
    scrollTo(container.scrollTop - 10);
    expect(requestLoadRunHistory).toHaveBeenCalledTimes(3);

    // A short view has no scroll event to retry its remaining failed gap.
    container.scrollHeight = 500;
    scrollTo(0);
    pages[2].reject(new Error('offline'));
    await settle();
    controller.noteUserInput({ upward: true });
    expect(requestLoadRunHistory).toHaveBeenCalledTimes(4);
    controller.destroy();
  });

  it.each([false, true])(
    'restores a saved reading position after switching Sessions (hidden: %s)',
    (hidden) => {
      const container = createFakeContainer();
      const controller = createController(container);
      controller.sessionChanged('session-a');
      controller.contentChanged();

      container.scrollTop = 700;
      container.dispatchScroll();

      if (hidden) {
        container.offsetHeight = container.scrollHeight = 0;
        container.scrollTop = 0;
        container.dispatchScroll();
      }
      controller.sessionChanged('session-b');
      controller.contentChanged();
      expect(container.scrollTop).toBe(hidden ? 0 : 2000);

      controller.sessionChanged('session-a');
      controller.contentChanged();
      if (hidden) {
        expect(controller.isRestorePending()).toBe(true);
        container.offsetHeight = 500;
        container.scrollHeight = 2000;
        controller.contentChanged();
      }
      expect(container.scrollTop).toBe(700);
      controller.destroy();
    },
  );

  it('keeps a search hit in the visible area and reports a growing gap to the tail', () => {
    const container = createClampedContainer();
    container.clientHeight = 500;
    const onViewChanged = vi.fn();
    const controller = createController(container, {
      onViewChanged,
    });
    controller.sessionChanged('session-a');
    controller.contentChanged();
    controller.alignSearchMatch(createElement('hit', 850, container));
    expect(container.scrollTop).toBe(725);
    controller.alignSearchMatch(createElement('last', 1880, container));
    expect(controller.isNearBottom()).toBe(true);
    onViewChanged.mockClear();
    container.scrollHeight += 200;
    controller.contentChanged();
    expect(container.scrollTop).toBe(1500);
    expect(controller.isNearBottom()).toBe(false);
    expect(onViewChanged).toHaveBeenCalled();
    controller.destroy();
  });

  it('falls to the bottom when a saved reading anchor no longer exists', () => {
    const container = createFakeContainer();
    const controller = createController(container);
    controller.sessionChanged('session-a');
    controller.contentChanged();

    container.scrollTop = 700;
    container.dispatchScroll();
    controller.sessionChanged('session-b');
    controller.contentChanged();

    // The old content was replaced and the height changed: the stale pixel
    // fallback would land mid-text, so the bottom wins.
    container.scrollHeight = 2600;
    controller.sessionChanged('session-a');
    controller.contentChanged();
    expect(container.scrollTop).toBe(2600);
    expect(controller.isNearBottom()).toBe(true);
    controller.destroy();
  });

  it('pins an explicitly requested session to the bottom on restore', () => {
    const container = createFakeContainer();
    const controller = createController(container);
    controller.sessionChanged('session-a');
    controller.contentChanged();

    container.scrollTop = 400;
    container.dispatchScroll();
    controller.sessionChanged('session-b');
    // Explicit Sub-Agent visit forces follow mode over the saved viewport.
    controller.forceFollowOnNextRestore();
    controller.contentChanged();
    expect(container.scrollTop).toBe(2000);
    controller.destroy();
  });

  it('keeps sessions in separate viewports up to the tracking limit', () => {
    const container = createFakeContainer();
    const controller = createController(container);
    for (let index = 0; index < 105; index += 1) {
      controller.sessionChanged(`session-${index}`);
      controller.contentChanged();
    }
    // Oldest entries were trimmed without breaking the newest ones.
    controller.sessionChanged('session-104');
    controller.contentChanged();
    expect(container.scrollTop).toBe(2000);
    controller.destroy();
  });
});
