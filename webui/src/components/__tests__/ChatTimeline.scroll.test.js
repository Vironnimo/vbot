// @vitest-environment jsdom
import { describe, expect, it, vi } from 'vitest';

import {
  flushSync,
  mockScrollGeometry,
  openDisclosures,
  setupChatTimelineSuite,
  tick,
  timelineSession,
  waitForCondition,
} from './ChatTimeline.support.js';
import { reactiveProps } from './reactiveProps.support.svelte.js';
import { createChatState } from '../../lib/chatState.js';
import {
  assistantRun,
  messageItem,
  outputItem,
  toolItem,
} from './timelineItems.support.js';
import { applyTimelineEvent } from '../../lib/chatTimeline.js';
import { t } from '../../lib/i18n.js';

// A parent Session and a Sub-Agent Session from the same chat state.
function scrollMemorySessions() {
  const chatState = createChatState();
  const parentSession = timelineSession('session-parent', chatState);
  parentSession.timelineItems = [
    messageItem({
      id: 'parent-user-one',
      role: 'user',
      content: 'Parent question',
      timestamp: '2026-05-10T09:00:00',
    }),
    assistantRun('parent-assistant-one', [outputItem('Parent answer')], {
      status: 'completed',
    }),
  ];
  const childSession = timelineSession('session-child', chatState);
  childSession.timelineItems = [
    messageItem({
      id: 'child-user-one',
      role: 'user',
      content: 'Child task',
      timestamp: '2026-05-10T09:02:00',
    }),
  ];
  return { parentSession, childSession };
}

function lateMessage(id) {
  return assistantRun(id, [outputItem('Late answer')], {
    status: 'completed',
    timestamp: '2026-05-10T09:05:00',
  });
}

function scrollAsUser(
  container,
  geometry,
  scrollTop,
  event = new Event('wheel'),
) {
  container.dispatchEvent(event);
  geometry.setScrollTop(scrollTop);
  container.dispatchEvent(new Event('scroll'));
}

function jumpButton() {
  return document.querySelector(`[aria-label="${t('chat.jumpToLatest')}"]`);
}

const READING_PARAGRAPH =
  'This paragraph contains the passage being read. ' +
  'A long answer keeps its words visible while the layout changes. '.repeat(30);
const READING_IMAGE = {
  file_links: [
    { url: '/api/files/reading.png', filename: 'reading.png', kind: 'image' },
  ],
};
const READING_MARKDOWN = `![Earlier image](/api/files/reading.png)\n\n${READING_PARAGRAPH}`;

// jsdom supplies the actual Markdown DOM but no text layout or caret hit
// testing. Give this one Run fixed-width text lines: changing the image's
// height moves the paragraph; changing the line width rewraps its text.
// Geometry resolves from the current DOM so replaced nodes cannot keep a
// detached Range artificially alive.
function mockReadingLayout(view) {
  let imageHeight = 100;
  let charactersPerLine = 50;
  const viewportTop = 60;
  const lineHeight = 20;
  const paragraph = () =>
    Array.from(view.container.querySelectorAll('.msg-markdown p')).find(
      (element) => element.textContent.startsWith('This paragraph'),
    );
  const paragraphTop = () => 300 + imageHeight;
  const rect = (top, height) => ({
    top: viewportTop + top - view.geometry.currentScrollTop(),
    bottom: viewportTop + top + height - view.geometry.currentScrollTop(),
    left: 80,
    right: 580,
    width: 500,
    height,
  });
  const originalRect = Element.prototype.getBoundingClientRect;
  const elementRects = vi
    .spyOn(Element.prototype, 'getBoundingClientRect')
    .mockImplementation(function () {
      if (this === view.container) {
        return { ...rect(0, 500), top: viewportTop, bottom: viewportTop + 500 };
      }
      if (this.matches('[data-timeline-item-id]')) {
        return this.querySelector('.assistant-run')
          ? rect(100, 1800 + imageHeight)
          : rect(0, 100);
      }
      if (this === paragraph()) {
        return rect(
          paragraphTop(),
          Math.ceil(this.textContent.length / charactersPerLine) * lineHeight,
        );
      }
      if (this.matches('.msg-markdown img, .msg-markdown p:has(img)')) {
        return rect(200, imageHeight);
      }
      return originalRect.call(this);
    });

  function textPoint(offset) {
    const walker = document.createTreeWalker(paragraph(), 4 /* SHOW_TEXT */);
    for (let node = walker.nextNode(); node; node = walker.nextNode()) {
      if (offset < node.length) return { node, offset };
      offset -= node.length;
    }
    throw new Error('The requested reading point is outside the paragraph.');
  }

  const previousCaret = Object.getOwnPropertyDescriptor(
    document,
    'caretPositionFromPoint',
  );
  Object.defineProperty(document, 'caretPositionFromPoint', {
    configurable: true,
    value: (_x, y) => {
      const line = Math.max(
        0,
        Math.floor(
          (y -
            viewportTop +
            view.geometry.currentScrollTop() -
            paragraphTop()) /
            lineHeight,
        ),
      );
      const point = textPoint(
        Math.min(line * charactersPerLine, paragraph().textContent.length - 1),
      );
      return { offsetNode: point.node, offset: point.offset };
    },
  });
  const previousRangeRect = Object.getOwnPropertyDescriptor(
    Range.prototype,
    'getBoundingClientRect',
  );
  Object.defineProperty(Range.prototype, 'getBoundingClientRect', {
    configurable: true,
    value() {
      const block = paragraph();
      if (!block?.contains(this.startContainer)) return rect(0, 0);
      const prefix = document.createRange();
      prefix.selectNodeContents(block);
      prefix.setEnd(this.startContainer, this.startOffset);
      const line = Math.floor(prefix.toString().length / charactersPerLine);
      return rect(paragraphTop() + line * lineHeight, lineHeight);
    },
  });

  return {
    paragraph,
    textTop(offset) {
      const point = textPoint(offset);
      const range = document.createRange();
      range.setStart(point.node, point.offset);
      range.setEnd(point.node, point.offset + 1);
      return range.getBoundingClientRect().top;
    },
    growImage() {
      imageHeight += 300;
      view.geometry.setScrollHeight(2300);
    },
    narrowParagraph() {
      charactersPerLine = 25;
      view.geometry.setScrollHeight(3200);
    },
    restore() {
      elementRects.mockRestore();
      for (const [target, key, descriptor] of [
        [document, 'caretPositionFromPoint', previousCaret],
        [Range.prototype, 'getBoundingClientRect', previousRangeRect],
      ]) {
        if (descriptor) Object.defineProperty(target, key, descriptor);
        else delete target[key];
      }
    },
  };
}

describe('ChatTimeline scrolling', () => {
  const timeline = setupChatTimelineSuite({ observeResize: true });

  // Mounts the parent Session with switchable props and waits for the view to
  // settle at the bottom.
  async function mountSessions(props = {}, sessions = scrollMemorySessions()) {
    const bag = reactiveProps({
      sessionState: sessions.parentSession,
      agentName: 'Alpha',
      ...props,
    });
    timeline.mount(bag);
    const container = document.querySelector('.messages');
    const geometry = mockScrollGeometry(container);
    await waitForCondition(() => geometry.currentScrollTop() === 2000);
    return { ...sessions, props: bag, container, geometry };
  }

  async function switchTo(view, sessionState, scrollTop) {
    view.props.sessionState = sessionState;
    flushSync();
    await waitForCondition(
      () => view.geometry.currentScrollTop() === scrollTop,
    );
  }

  // Leaves the parent at 700, visits the child (which starts at the bottom),
  // and returns to the restored parent position.
  async function returnToParentAt700(view) {
    view.geometry.setScrollTop(700);
    await switchTo(view, view.childSession, 2000);
    await switchTo(view, view.parentSession, 700);
  }

  it('reports a scrollbar that appears after the timeline mounts', async () => {
    const onScrollbarWidthChange = vi.fn();
    timeline.render(timelineSession(), { onScrollbarWidthChange });

    const container = document.querySelector('.messages');
    Object.defineProperty(container, 'offsetWidth', {
      configurable: true,
      get: () => 1000,
    });
    Object.defineProperty(container, 'clientWidth', {
      configurable: true,
      get: () => 986,
    });
    timeline.notifyContentResize();
    await tick();

    expect(onScrollbarWidthChange).toHaveBeenLastCalledWith(14);
  });

  it.each([
    ['an existing Session', () => scrollMemorySessions().parentSession, {}],
    [
      'a submitted turn',
      () => {
        const sessionState = timelineSession();
        sessionState.timelineItems = [
          messageItem({
            id: 'user-submitted',
            role: 'user',
            content: 'Fresh turn',
          }),
        ];
        return sessionState;
      },
      { submittedTurnScrollKey: 1 },
    ],
  ])(
    'pins %s to the bottom and follows new content',
    async (_case, createSession, props) => {
      timeline.render(createSession(), props);
      const geometry = mockScrollGeometry(document.querySelector('.messages'));
      await waitForCondition(() => geometry.currentScrollTop() === 2000);

      geometry.setScrollHeight(2400);
      timeline.notifyContentResize();
      await waitForCondition(() => geometry.currentScrollTop() === 2400);
    },
  );

  it('keeps the first call in view when opening a long program at the bottom', async () => {
    const parentSession = timelineSession();
    parentSession.timelineItems = [
      assistantRun('program-run', [
        toolItem({ id: 'program', name: 'code_mode' }),
        toolItem({
          id: 'nested',
          programmatic: true,
          parentToolCallId: 'program',
        }),
      ]),
    ];
    const { container, geometry } = await mountSessions({}, { parentSession });
    openDisclosures('.tool-event');
    const list = container.querySelector('.tool-code-calls');
    list.querySelector('summary').click();
    geometry.setScrollHeight(3000);
    list.dispatchEvent(new Event('toggle'));
    await tick();
    timeline.notifyContentResize();
    await waitForCondition(() => jumpButton());
    expect(geometry.currentScrollTop()).toBe(2000);
  });

  it('loads older History at the top and preserves the scroll anchor', async () => {
    let scrollHeight = 1000;
    const onLoadOlder = vi.fn(async () => {
      scrollHeight = 1400;
      return true;
    });
    const sessionState = timelineSession();
    sessionState.timelineItems = [
      messageItem({
        id: 'message-older-boundary',
        role: 'user',
        editable: true,
        content: 'Oldest loaded message',
        timestamp: '2026-05-10T09:00:00',
      }),
    ];
    timeline.render(sessionState, {
      hasOlderHistory: true,
      onLoadOlder,
      onEditMessage: vi.fn(),
    });

    const messages = document.querySelector('.messages');
    Object.defineProperty(messages, 'scrollHeight', {
      configurable: true,
      get: () => scrollHeight,
    });
    Object.defineProperty(messages, 'offsetHeight', {
      configurable: true,
      get: () => 500,
    });
    Object.defineProperty(messages, 'scrollTop', {
      configurable: true,
      writable: true,
      value: 0,
    });
    await tick();
    document.querySelector('.message-edit').click();
    flushSync();
    const editor = document.querySelector('.message-edit-form textarea');
    for (const key of ['Home', 'ArrowUp', 'PageUp', ' ']) {
      editor.dispatchEvent(
        new KeyboardEvent('keydown', {
          key,
          bubbles: true,
          shiftKey: key === ' ',
        }),
      );
    }
    expect(onLoadOlder).not.toHaveBeenCalled();
    messages.dispatchEvent(new WheelEvent('wheel', { deltaY: -120 }));
    messages.dispatchEvent(new Event('scroll'));

    await waitForCondition(
      () => onLoadOlder.mock.calls.length === 1 && messages.scrollTop === 400,
    );
  });

  it('pages past an empty projection and waits for Retry after a failed read', async () => {
    const session = timelineSession();
    const props = reactiveProps({
      sessionState: session,
      historyLoaded: false,
      hasOlderHistory: true,
      olderHistoryError: '',
      onLoadOlder: vi.fn(async () => {
        if (props.onLoadOlder.mock.calls.length === 1) {
          props.olderHistoryError = 'Offline';
          return false;
        }
        props.olderHistoryError = '';
        props.hasOlderHistory = false;
        props.sessionState.timelineItems = [lateMessage('older')];
        return true;
      }),
    });
    timeline.mount(props);
    const geometry = mockScrollGeometry(document.querySelector('.messages'));
    geometry.setScrollHeight(500);
    await tick();
    expect(props.onLoadOlder).not.toHaveBeenCalled();
    props.historyLoaded = true;
    const retry = () => document.querySelector('[role="alert"] button');
    await waitForCondition(retry);
    timeline.notifyContentResize();
    await new Promise((resolve) => requestAnimationFrame(resolve));
    expect(props.onLoadOlder).toHaveBeenCalledTimes(1);
    retry().click();
    await waitForCondition(() =>
      document.querySelector('[data-timeline-item-id]'),
    );
    expect(props.onLoadOlder).toHaveBeenCalledTimes(2);
    expect(retry()).toBeNull();
  });

  it('returns to the bottom of a Session the user left at the bottom', async () => {
    const view = await mountSessions();

    // Near the bottom (within the 56px stick-to-bottom threshold).
    view.geometry.setScrollTop(1980);
    await switchTo(view, view.childSession, 2000);
    view.geometry.setScrollTop(300);
    await switchTo(view, view.parentSession, 2000);
    // The child Session's mid-position survived the round trip too.
    await switchTo(view, view.childSession, 300);
  });

  it('re-asserts a restored mid-History position against content turbulence', async () => {
    const view = await mountSessions();
    await returnToParentAt700(view);

    // Post-return turbulence (History reload, browser re-clamp, late content)
    // moves the view near the bottom without user input; the next content
    // change re-asserts the restored position instead of following.
    view.geometry.setScrollTop(1980);
    view.props.sessionState.timelineItems = [
      ...view.props.sessionState.timelineItems,
      lateMessage('parent-late'),
    ];
    flushSync();
    await waitForCondition(() => view.geometry.currentScrollTop() === 700);
  });

  it.each([
    ['an earlier image grows inside the same Run', 'image', 900],
    ['the same long paragraph wraps onto more lines', 'wrapping', 800],
    ['Markdown updates the paragraph with new inline nodes', 'markdown', 900],
    [
      'a Session switch remounts the Run after its layout changes',
      'session',
      900,
    ],
  ])(
    'keeps the visible text line when %s',
    async (_name, change, expectedTop) => {
      const sessions = scrollMemorySessions();
      sessions.parentSession.timelineItems = [
        messageItem({
          id: 'reading-user',
          role: 'user',
          content: 'Give a long answer.',
        }),
        assistantRun('run-reading', [
          outputItem(READING_MARKDOWN, { ...READING_IMAGE, streaming: true }),
        ]),
      ];
      const view = await mountSessions({}, sessions);
      const layout = mockReadingLayout(view);
      try {
        scrollAsUser(
          view.container,
          view.geometry,
          600,
          new WheelEvent('wheel', { deltaY: -120 }),
        );
        const before = layout.textTop(500);
        const originalParagraph = layout.paragraph();
        expect(before).toBe(60);

        if (change === 'session') {
          await switchTo(view, view.childSession, 2000);
          expect(originalParagraph.isConnected).toBe(false);
          layout.growImage();
          await switchTo(view, view.parentSession, expectedTop);
        } else {
          if (change === 'wrapping') layout.narrowParagraph();
          else layout.growImage();
          if (change === 'markdown') {
            applyTimelineEvent(view.props.sessionState, 'timeline_snapshot', {
              run_id: 'run-reading',
              sequence: 3,
              items: [
                assistantRun('run-reading', [
                  outputItem(
                    READING_MARKDOWN.replace(
                      'This paragraph',
                      '**This paragraph**',
                    ),
                    READING_IMAGE,
                  ),
                ]),
              ],
            });
            flushSync();
            expect(layout.paragraph()).toBe(originalParagraph);
            expect(layout.paragraph().querySelector('strong')).not.toBeNull();
          }
          timeline.notifyContentResize();
          await waitForCondition(
            () => view.geometry.currentScrollTop() === expectedTop,
          );
        }

        expect(layout.textTop(500)).toBe(before);
        // Further content notifications cannot apply the same correction twice.
        timeline.notifyContentResize();
        await tick();
        if (typeof requestAnimationFrame === 'function') {
          await new Promise((resolve) => requestAnimationFrame(resolve));
        }
        expect(view.geometry.currentScrollTop()).toBe(expectedTop);
      } finally {
        layout.restore();
      }
    },
  );

  it('hands scroll ownership back to stick-to-bottom once the user scrolls', async () => {
    const view = await mountSessions();
    await returnToParentAt700(view);

    // Real user scroll input releases the pin; from near the bottom the view
    // follows new content again.
    scrollAsUser(view.container, view.geometry, 1980);
    view.props.sessionState.timelineItems = [
      ...view.props.sessionState.timelineItems,
      lateMessage('parent-late'),
    ];
    flushSync();
    await waitForCondition(() => view.geometry.currentScrollTop() === 2000);
  });

  // When the saved reading anchor is gone and the content height changed, the
  // stale pixel fallback would land mid-text; the view falls to the bottom.
  it('falls to the bottom when a saved reading anchor no longer exists', async () => {
    const view = await mountSessions();
    await returnToParentAt700(view);

    view.props.sessionState.timelineItems = [
      messageItem({
        id: 'parent-user-replaced',
        role: 'user',
        content: 'Replaced question',
        timestamp: '2026-05-10T10:00:00',
      }),
    ];
    flushSync();
    await switchTo(view, view.childSession, 2000);
    view.geometry.setScrollHeight(2600);
    await switchTo(view, view.parentSession, 2600);
  });

  it('keeps the active restore when a stale Session resize arrives during a rapid switch', async () => {
    const view = await mountSessions();
    await switchTo(view, view.childSession, 2000);
    const staleChildResize = timeline.lastResizeCallback();

    scrollAsUser(
      view.container,
      view.geometry,
      400,
      new WheelEvent('wheel', { deltaY: -120 }),
    );
    view.props.sessionState = view.parentSession;
    flushSync();
    await tick();
    staleChildResize([]);

    await waitForCondition(() => view.geometry.currentScrollTop() === 2000);
  });

  it.each(['pinned', 'reading'])(
    'lets upward wheel motion from %s win over queued content growth',
    async (mode) => {
      const view = await mountSessions();
      if (mode === 'reading') {
        scrollAsUser(view.container, view.geometry, 900);
      }
      const before = view.geometry.currentScrollTop();

      // Tool output may resize between the wheel input and the browser's scroll
      // event. The upward intent must already own the viewport at that point.
      view.container.dispatchEvent(new WheelEvent('wheel', { deltaY: -120 }));
      // A prior programmatic scroll's echo is still not the new movement.
      view.container.dispatchEvent(new Event('scroll'));
      view.geometry.setScrollHeight(2400);
      timeline.notifyContentResize();
      await waitForCondition(() => view.geometry.currentScrollTop() === before);

      // A user-owned reading position stays put while content grows.
      view.geometry.setScrollTop(600);
      view.geometry.setScrollHeight(2600);
      timeline.notifyContentResize();
      // Let the resize correction run before the native scroll event arrives.
      await tick();
      await new Promise((resolve) => requestAnimationFrame(resolve));
      expect(view.geometry.currentScrollTop()).toBe(600);
      view.container.dispatchEvent(new Event('scroll'));
      view.geometry.setScrollHeight(2800);
      timeline.notifyContentResize();
      await tick();
      await new Promise((resolve) => requestAnimationFrame(resolve));
      expect(view.geometry.currentScrollTop()).toBe(600);
    },
  );

  it('keeps nested output scrolling independent of timeline following and reading', async () => {
    const view = await mountSessions();
    const box = document.createElement('div');
    box.style.overflowY = 'auto';
    let nestedHeight = 900;
    Object.defineProperty(box, 'scrollHeight', { get: () => nestedHeight });
    Object.defineProperty(box, 'clientHeight', { get: () => 300 });
    box.scrollTop = 200;
    const group = document.createElement('details');
    group.open = true;
    group.append(document.createElement('summary'), box);
    view.container.querySelector('.msg').append(group);

    box.dispatchEvent(new WheelEvent('wheel', { deltaY: -120, bubbles: true }));
    view.geometry.setScrollHeight(2400);
    timeline.notifyContentResize();
    await waitForCondition(() => view.geometry.currentScrollTop() === 2400);

    // At the box's top the wheel moves the timeline again.
    box.scrollTop = 0;
    box.dispatchEvent(new WheelEvent('wheel', { deltaY: -120, bubbles: true }));
    view.geometry.setScrollHeight(2600);
    timeline.notifyContentResize();
    await waitForCondition(() => view.geometry.currentScrollTop() === 2400);

    // Search matches contain real paragraphs inside their own scroll box.
    // While reading, an inner scroll must not become an outer correction
    // when unrelated streaming content next changes the timeline's layout.
    const list = document.createElement('ol');
    const match = document.createElement('li');
    const excerpt = document.createElement('p');
    excerpt.textContent = 'A long search match inside the Tool results.';
    match.append(excerpt);
    list.append(match);
    box.append(list);
    const row = box.closest('[data-timeline-item-id]');
    const rect = (top, height) => ({
      top: top - view.geometry.currentScrollTop(),
      bottom: top + height - view.geometry.currentScrollTop(),
      left: 0,
      right: 500,
      width: 500,
      height,
    });
    row.getBoundingClientRect = () => rect(0, 1600);
    let boxTop = 600;
    box.getBoundingClientRect = () => rect(boxTop, 300);
    for (const element of [match, excerpt]) {
      element.getBoundingClientRect = () => rect(700 - box.scrollTop, 400);
    }
    for (const alreadyOverflowing of [false, true]) {
      // Output may become scrollable only after the reading anchor was taken.
      nestedHeight = alreadyOverflowing ? 900 : 300;
      box.scrollTop = alreadyOverflowing ? 200 : 0;
      scrollAsUser(view.container, view.geometry, 590);
      scrollAsUser(view.container, view.geometry, 600);
      nestedHeight = 900;
      box.dispatchEvent(new WheelEvent('wheel', { deltaY: 80, bubbles: true }));
      box.scrollTop = 280;
      box.dispatchEvent(new Event('scroll'));
      view.geometry.setScrollHeight(2800);
      timeline.notifyContentResize();
      await tick();
      if (typeof requestAnimationFrame === 'function') {
        await new Promise((resolve) => requestAnimationFrame(resolve));
      }
      expect(view.geometry.currentScrollTop()).toBe(600);
      expect(box.scrollTop).toBe(280);
    }

    // Edge can still report a full box inside a closed Working group.
    // Its old reading point no longer moves the timeline on resize.
    group.open = false;
    boxTop -= 90;
    timeline.notifyContentResize();
    await new Promise((resolve) => requestAnimationFrame(resolve));
    expect(view.geometry.currentScrollTop()).toBe(600);

    // While continuing down, anchor to the visible text past the group
    // even if the hidden matches still overlap the viewport.
    const visible = document.createElement('p');
    group.after(visible);
    let textTop = 750;
    visible.getBoundingClientRect = () => rect(textTop, 200);
    scrollAsUser(view.container, view.geometry, 720);
    textTop += 40;
    timeline.notifyContentResize();
    await waitForCondition(() => view.geometry.currentScrollTop() === 760);
  });

  it('resumes following when the user returns to the bottom', async () => {
    const view = await mountSessions();

    scrollAsUser(view.container, view.geometry, 500);
    // End reaches the bottom before the browser delivers its scroll event.
    view.container.dispatchEvent(new KeyboardEvent('keydown', { key: 'End' }));
    view.geometry.setScrollHeight(2300);
    // 2300px of content and a 500px scrollport leave 1800px of travel.
    view.geometry.setScrollTop(1780);
    timeline.notifyContentResize();
    await new Promise((resolve) => requestAnimationFrame(resolve));
    expect(view.geometry.currentScrollTop()).toBe(2300);
    view.container.dispatchEvent(new Event('scroll'));
    view.geometry.setScrollHeight(2500);
    timeline.notifyContentResize();

    await waitForCondition(() => view.geometry.currentScrollTop() === 2500);
  });

  it('offers a floating jump control while reading and follows again after activation', async () => {
    const view = await mountSessions();
    expect(jumpButton()).toBeNull();

    scrollAsUser(
      view.container,
      view.geometry,
      600,
      new WheelEvent('wheel', { deltaY: -120 }),
    );
    flushSync();
    expect(jumpButton().classList.contains('chat-timeline__jump-latest')).toBe(
      true,
    );

    jumpButton().click();
    await waitForCondition(
      () => view.geometry.currentScrollTop() === 2000 && jumpButton() === null,
    );

    view.geometry.setScrollHeight(2400);
    timeline.notifyContentResize();
    await waitForCondition(() => view.geometry.currentScrollTop() === 2400);
  });

  it('starts every explicit Sub-Agent link visit at the bottom and follows new output', async () => {
    const sessions = scrollMemorySessions();
    const view = await mountSessions(
      {
        sessionState: sessions.childSession,
        followSessionRequest: {
          requestId: 1,
          sessionKey: sessions.childSession.key,
        },
      },
      sessions,
    );

    scrollAsUser(view.container, view.geometry, 300);
    await switchTo(view, view.parentSession, 2000);

    view.props.followSessionRequest = {
      requestId: 2,
      sessionKey: view.childSession.key,
    };
    await switchTo(view, view.childSession, 2000);

    view.geometry.setScrollHeight(2400);
    timeline.notifyContentResize();
    await waitForCondition(() => view.geometry.currentScrollTop() === 2400);
  });

  it('ignores an older-History restore after switching Sessions', async () => {
    let resolveOlder;
    const olderLoaded = new Promise((resolve) => {
      resolveOlder = resolve;
    });
    const view = await mountSessions({
      hasOlderHistory: true,
      onLoadOlder: () => olderLoaded,
    });

    scrollAsUser(view.container, view.geometry, 0);
    await switchTo(view, view.childSession, 2000);

    resolveOlder(true);
    await waitForCondition(() => view.geometry.currentScrollTop() === 2000);
  });

  // During app start the History has not arrived yet, so the timeline is no
  // taller than the viewport; a naive follow flush would collapse to the top.
  it('lands at the bottom, not the top, when content arrives after mount', async () => {
    const session = timelineSession();
    session.historyLoaded = false;
    timeline.mount(
      reactiveProps({
        sessionState: session,
        agentName: 'Alpha',
        loadingHistory: true,
      }),
    );
    const geometry = mockScrollGeometry(document.querySelector('.messages'));
    await waitForCondition(() => true);
    expect(geometry.currentScrollTop()).toBe(0);

    session.historyLoaded = true;
    session.timelineItems = [
      messageItem({
        id: 'initial-user',
        role: 'user',
        content: 'First message',
        timestamp: '2026-05-10T09:00:00',
      }),
    ];
    geometry.setScrollHeight(2000);
    flushSync();
    timeline.notifyContentResize();

    await waitForCondition(() => geometry.currentScrollTop() === 2000);
  });

  // Only genuine user scroll intent may move the view into reading mode; a
  // programmatic scroll to the top during a switch must not.
  it('does not pin reading mode when a programmatic scroll reaches the top during a switch', async () => {
    const view = await mountSessions({ hasOlderHistory: true });

    view.props.sessionState = view.childSession;
    flushSync();
    view.geometry.setScrollTop(0);
    view.container.dispatchEvent(new Event('scroll'));
    await waitForCondition(() => view.geometry.currentScrollTop() === 2000);

    view.childSession.timelineItems = [
      ...view.childSession.timelineItems,
      lateMessage('child-late'),
    ];
    view.geometry.setScrollHeight(2400);
    flushSync();
    timeline.notifyContentResize();
    await waitForCondition(() => view.geometry.currentScrollTop() === 2400);
  });
});
