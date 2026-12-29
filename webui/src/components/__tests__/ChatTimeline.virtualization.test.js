// @vitest-environment jsdom
import { afterEach, describe, expect, it, vi } from 'vitest';

import {
  flushSync,
  setupChatTimelineSuite,
  timelineSession,
} from './ChatTimeline.support.js';
import {
  installFakeLayout,
  mountedRow,
  mountedRowIds,
} from './ChatTimeline.layout.support.js';
import { reactiveProps } from './reactiveProps.support.svelte.js';
import { createChatState } from '../../lib/chatState.js';
import { t } from '../../lib/i18n.js';
import {
  assistantRun,
  messageItem,
  outputItem,
  toolItem,
  reportedMultiStepItems,
} from './timelineItems.support.js';
import { applyTimelineEvent } from '../../lib/chatTimeline.js';

const VIEWPORT_HEIGHT = 500;

// Row heights that differ from the layout model's per-kind estimates and
// from each other, so no estimate is ever exact.
function rowHeight(element) {
  const id = element.dataset.timelineItemId;
  const number = Number.parseInt(id.match(/\d+$/)?.[0] ?? '0', 10);
  if (id.startsWith('assistant-run-')) {
    return 80 + element.textContent.length;
  }
  if (id.startsWith('history-run-')) {
    return 180 + (number % 7) * 45;
  }
  return 40 + (number % 5) * 25;
}

// `turns` History turns: a user message and an answering Run each.
function historyTurns(turns, prefix = '') {
  return Array.from({ length: turns }, (_, index) => [
    messageItem({
      id: `${prefix}user-${index}`,
      role: 'user',
      content: `Question ${index}`,
      timestamp: '2026-05-10T09:00:00',
    }),
    assistantRun(`${prefix}run-${index}`, [outputItem(`Answer ${index}`)], {
      id: `history-run-${prefix}answer-${index}`,
      source: 'history',
      status: 'completed',
      timestamp: '2026-05-10T09:00:30',
    }),
  ]).flat();
}

function sessionWithHistory(sessionId, messages, chatState) {
  const sessionState = timelineSession(sessionId, chatState);
  sessionState.timelineItems = messages;
  return sessionState;
}

function expectSameTop(top, expected) {
  expect(top).not.toBeNull();
  expect(Math.abs(top - expected)).toBeLessThanOrEqual(1);
}

function spacers() {
  return Array.from(document.querySelectorAll('[data-timeline-spacer]'));
}

describe('ChatTimeline virtualization', () => {
  const timeline = setupChatTimelineSuite();
  let layout = null;

  afterEach(() => {
    layout?.uninstall();
    layout = null;
    vi.restoreAllMocks();
  });

  async function mountWithLayout(props, options = {}) {
    layout = installFakeLayout({
      viewportHeight: VIEWPORT_HEIGHT,
      rowHeight,
      ...options,
    });
    const bag = reactiveProps({ agentName: 'Alpha', ...props });
    timeline.mount(bag);
    await layout.settle();
    return bag;
  }

  // Scrolls as the user in `step` px moves until `done()`, checking after
  // every move that the row the user saw at the viewport top stays there
  // once the window has caught up. Corrections skip sub-pixel shifts, and at
  // the very top nothing can stay above the first row, so a position clamped
  // there is exempt.
  async function scrollInSteps(step, done) {
    for (let moves = 0; moves < 100 && !done(); moves += 1) {
      layout.scrollTo(layout.scrollTop() + step);
      const anchorId = layout.firstVisibleRowId();
      const anchorTop = anchorId === null ? null : layout.rowTop(anchorId);
      await layout.settle(2);
      if (anchorId !== null && layout.scrollTop() > 0) {
        expectSameTop(layout.rowTop(anchorId), anchorTop);
      }
    }
    expect(done()).toBe(true);
  }

  it('mounts every row while the timeline has no layout', () => {
    timeline.render(sessionWithHistory('session-flat', historyTurns(20)));

    expect(mountedRowIds()).toHaveLength(40);
    expect(spacers()).toHaveLength(0);
  });

  it('mounts only the rows around the viewport and follows the streaming tail', async () => {
    const props = await mountWithLayout({
      sessionState: sessionWithHistory('session-long', historyTurns(50)),
    });
    // Mutations through the props bag reach the projection.
    const { sessionState } = props;

    const mounted = mountedRowIds();
    expect(mounted.length).toBeGreaterThan(3);
    expect(mounted.length).toBeLessThan(30);
    expect(mounted.at(-1)).toBe('history-run-answer-49');
    expect(mountedRow('user-0')).toBeNull();
    expect(spacers().length).toBeGreaterThan(0);
    expect(
      spacers().every(
        (spacer) => !spacer.hasAttribute('data-timeline-item-id'),
      ),
    ).toBe(true);
    expect(layout.scrollTop()).toBe(layout.maxScrollTop());

    applyTimelineEvent(sessionState, 'timeline_snapshot', {
      run_id: 'run-live',
      sequence: 1,
      items: [
        messageItem(
          { id: 'user-live', role: 'user', content: 'Stream please' },
          { runId: 'run-live' },
        ),
        assistantRun('run-live', [outputItem('', { streaming: true })]),
      ],
    });
    for (let delta = 0; delta < 5; delta += 1) {
      applyTimelineEvent(sessionState, 'timeline_update', {
        run_id: 'run-live',
        sequence: 2 + delta,
        base_sequence: 1 + delta,
        run: { id: 'assistant-run-run-live' },
        child_updates: [
          {
            id: 'output-one',
            append: { content: 'streamed text '.repeat(20) },
          },
        ],
      });
      flushSync();
      await layout.settle(2);
      expect(layout.scrollTop()).toBe(layout.maxScrollTop());
    }
    expect(mountedRowIds().at(-1)).toMatch(/^assistant-run-/);
    expect(mountedRowIds().length).toBeLessThan(30);
  });

  it('fills a tall viewport to the top when the initial rows are shorter than estimated', async () => {
    let lastHeight = 80;
    const props = await mountWithLayout(
      { sessionState: sessionWithHistory('empty', []) },
      {
        viewportHeight: 1100,
        rowHeight: (row) =>
          row.dataset.timelineItemId === 'history-run-answer-39'
            ? lastHeight
            : row.dataset.timelineItemId.startsWith('user-')
              ? 60
              : 80,
      },
    );

    props.sessionState = sessionWithHistory('short-rows', historyTurns(40));
    await layout.settle();
    expect(layout.scrollTop()).toBe(layout.maxScrollTop());
    expect(layout.rowTop(layout.firstVisibleRowId())).toBeLessThanOrEqual(0);
    // Jump past all mounted rows into a spacer. New height estimates must
    // carry the destination through the same row instead of clamping to
    // the end. Jump to latest must then reach the actual last row.
    layout.scrollTo(layout.maxScrollTop() * 0.4);
    await layout.settle();
    expect(layout.firstVisibleRowId()).toBeTruthy();
    expect(layout.scrollTop()).toBeGreaterThan(0);
    expect(layout.scrollTop()).toBeLessThan(layout.maxScrollTop());
    document.querySelector('.chat-timeline__jump-latest').click();
    await layout.settle();
    expect(layout.scrollTop()).toBe(layout.maxScrollTop());
    expect(mountedRowIds().at(-1)).toBe('history-run-answer-39');

    // A scrollbar drag can reach a spacer before the scroll event.
    // Apply an update with unchanged row ids in between. Taller rows at
    // the end must not strand the reader above the real bottom.
    const scroller = document.querySelector('.messages');
    scroller.scrollTop = 200;
    props.sessionState.timelineItems = [...props.sessionState.timelineItems];
    flushSync();
    expect(mountedRowIds().length).toBeLessThan(60);
    await layout.settle();
    expect(layout.scrollTop()).toBeLessThan(layout.maxScrollTop());
    lastHeight = 1400;
    layout.resizeWidth(300);
    await layout.settle();
    scroller.scrollTop = layout.maxScrollTop();
    props.sessionState.timelineItems = [...props.sessionState.timelineItems];
    flushSync();
    await layout.settle();
    expect(layout.scrollTop()).toBe(layout.maxScrollTop());
    expect(mountedRowIds().at(-1)).toBe('history-run-answer-39');
  });

  it('keeps the thumb range fixed until release and transfers the visible position to measured rows', async () => {
    let extra = 0;
    let tailGrowth = 0;
    const onLoadOlder = vi.fn(async () => {
      props.hasOlderHistory = false;
      props.sessionState.timelineItems = [
        ...historyTurns(10, 'older-'),
        ...props.sessionState.timelineItems,
      ];
      return true;
    });
    const props = await mountWithLayout(
      {
        sessionState: sessionWithHistory('drag', historyTurns(40)),
        onLoadOlder,
      },
      {
        rowHeight: (row) =>
          rowHeight(row) +
          extra +
          (row.dataset.timelineItemId === 'history-run-answer-39'
            ? tailGrowth
            : 0),
      },
    );
    const scroller = document.querySelector('.messages');
    Object.defineProperties(scroller, {
      clientWidth: { value: 590 },
      offsetWidth: { value: 600 },
    });
    function press(clientY) {
      scroller.dispatchEvent(
        new MouseEvent('pointerdown', { clientX: 595, clientY }),
      );
      return layout.maxScrollTop();
    }
    function release(clientY) {
      window.dispatchEvent(
        new MouseEvent('pointerup', { clientX: 595, clientY }),
      );
    }
    const travel = press(480);
    layout.scrollTo(travel * 0.4, { upward: false });
    extra = 60;
    await layout.settle();
    expect(layout.maxScrollTop()).toBe(travel);
    expect(layout.scrollTop()).toBe(travel * 0.4);
    const anchor = layout.firstVisibleRowId();
    const top = layout.rowTop(anchor);
    release(200);
    await layout.settle();
    expect(layout.maxScrollTop()).not.toBe(travel);
    expectSameTop(layout.rowTop(anchor), top);

    // Near the old bottom is not near the measured bottom after growth.
    const oldRange = press(200);
    layout.scrollTo(oldRange - 40, { upward: false });
    await layout.settle();
    tailGrowth = oldRange;
    await layout.settle();
    const lastTop = layout.rowTop('history-run-answer-39');
    release(480);
    await layout.settle();
    expect(layout.maxScrollTop() - layout.scrollTop()).toBeGreaterThan(56);
    expectSameTop(layout.rowTop('history-run-answer-39'), lastTop);
    tailGrowth = 0;
    await layout.settle();

    // Pointerup can precede the final native movement. It still belongs to
    // the same track, even if rows measured during this drag have grown.
    const next = press(200);
    extra += 120;
    await layout.settle();
    release(480);
    layout.scrollTo(next, { upward: false });
    scroller.dispatchEvent(new Event('scrollend'));
    await layout.settle();
    expect(layout.maxScrollTop()).toBeGreaterThan(next);
    expect(layout.scrollTop()).toBe(layout.maxScrollTop());
    expect(mountedRowIds().at(-1)).toBe('history-run-answer-39');

    // A fast drag can also lose its last step altogether. Both ends are
    // still reachable, and a release in the middle must not snap to one.
    press(480);
    layout.scrollTo(next / 3, { upward: false });
    release(0);
    await layout.settle();
    expect(layout.scrollTop()).toBe(0);
    press(20);
    layout.scrollTo(next / 2);
    release(VIEWPORT_HEIGHT);
    await layout.settle();
    expect(layout.scrollTop()).toBe(layout.maxScrollTop());

    // Prepending older History waits until the user lets go at the top.
    props.hasOlderHistory = true;
    flushSync();
    press(480);
    layout.scrollTo(0, { upward: false });
    await layout.settle();
    expect(onLoadOlder).not.toHaveBeenCalled();
    release(0);
    await layout.settle();
    expect(onLoadOlder).toHaveBeenCalledTimes(1);
    expectSameTop(layout.rowTop('user-0'), 0);
  });

  it('keeps the reading position while rows with unexpected heights mount above and below it', async () => {
    await mountWithLayout({
      sessionState: sessionWithHistory('session-read', historyTurns(20)),
    });

    await scrollInSteps(-440, () => layout.scrollTop() === 0);
    expect(mountedRow('user-0')).not.toBeNull();
    expect(mountedRow('history-run-answer-19')).toBeNull();

    await scrollInSteps(
      440,
      () => layout.scrollTop() === layout.maxScrollTop(),
    );
    expect(mountedRow('history-run-answer-19')).not.toBeNull();
    expect(mountedRow('user-0')).toBeNull();
  });

  it('keeps reading the same paragraph when a late step moves it into the next Run part', async () => {
    const steps = Array.from({ length: 40 }, (_, n) =>
      outputItem(`Step ${n}`, { id: `step-${n}` }),
    );
    // Give each paragraph a block box so the reading point can follow
    // its Markdown scope across a remount.
    const paragraphs = (row) =>
      Array.from(row.querySelectorAll('.msg-markdown p'));
    const props = await mountWithLayout(
      {
        sessionState: sessionWithHistory('parts', [
          assistantRun('long', steps),
        ]),
      },
      { rowHeight: (row) => paragraphs(row).length * 100 },
    );
    vi.spyOn(
      HTMLParagraphElement.prototype,
      'getBoundingClientRect',
    ).mockImplementation(function () {
      const row = this.closest('[data-timeline-item-id]');
      const top =
        row.getBoundingClientRect().top + paragraphs(row).indexOf(this) * 100;
      return { top, bottom: top + 100, height: 100 };
    });
    const readingTop = () =>
      document
        .querySelector('[data-timeline-content-id="step-29"] p')
        .getBoundingClientRect().top;
    layout.scrollTo(2920);
    await layout.settle();
    expect(readingTop()).toBe(-20);

    props.sessionState.timelineItems = [
      assistantRun('long', [
        ...steps.slice(0, 29),
        outputItem('Late insertion', { id: 'late' }),
        ...steps.slice(29),
      ]),
    ];
    await layout.settle();
    expect(readingTop()).toBe(-20);
  });

  it('keeps one expanded row out of the height estimates of unmeasured rows', async () => {
    const rowCount = 80;
    let tallHeight = 6000;
    layout = installFakeLayout({
      viewportHeight: VIEWPORT_HEIGHT,
      rowHeight: (element) =>
        element.dataset.timelineItemId === 'history-run-answer-39'
          ? tallHeight
          : 100,
    });
    timeline.mount({
      agentName: 'Alpha',
      sessionState: sessionWithHistory('session-tall', historyTurns(40)),
    });
    await layout.settle();

    // Only the tall Run is mounted at the new width. As it grows, the
    // scroller must grow by the same amount, even before another sample.
    layout.resizeWidth(400);
    await layout.settle();
    const before = layout.maxScrollTop();
    tallHeight += 100;
    await layout.settle();
    expect(layout.maxScrollTop()).toBe(before + 100);

    // Scrolling moves the window, which adopts new estimates.
    await scrollInSteps(
      -440,
      () => mountedRow('history-run-answer-39') === null,
    );

    const contentHeight = (rowCount - 1) * 100 + tallHeight;
    expect(mountedRow('user-0')).toBeNull();
    expect(
      Math.abs(layout.maxScrollTop() + VIEWPORT_HEIGHT - contentHeight),
    ).toBeLessThanOrEqual(1);
  });

  it('invalidates offscreen heights on width changes while preserving the reading anchor', async () => {
    let width = 600;
    layout = installFakeLayout({
      viewportHeight: VIEWPORT_HEIGHT,
      rowHeight: () => (width === 600 ? 100 : 200),
    });
    timeline.mount({
      agentName: 'Alpha',
      sessionState: sessionWithHistory('resized', historyTurns(40)),
    });
    await layout.settle();
    // Measure the entire history at its original width, then read its middle.
    await scrollInSteps(-400, () => layout.scrollTop() === 0);
    layout.scrollTo(3000);
    await layout.settle();
    const anchor = layout.firstVisibleRowId();
    const top = layout.rowTop(anchor);
    width = 300;
    layout.resizeWidth(width);
    await layout.settle();
    expectSameTop(layout.rowTop(anchor), top);
    // Every offscreen row now uses estimates from the new width, not its old
    // measured 100px height. All rows have the same real height in this case.
    expect(layout.maxScrollTop()).toBe(80 * 200 - VIEWPORT_HEIGHT);
    expect(mountedRowIds().length).toBeLessThan(30);
    await scrollInSteps(-400, () => layout.scrollTop() === 0);
  });

  it.each(['load', 'error'])(
    'keeps a remounted image row at its measured height until image %s',
    async (outcome) => {
      let loaded = true;
      let failed = false;
      vi.spyOn(
        HTMLImageElement.prototype,
        'complete',
        'get',
      ).mockImplementation(() => loaded);
      const items = historyTurns(30);
      items[35] = assistantRun(
        'run-17',
        [
          outputItem('![Screenshot](/api/files/scroll-image.sig)', {
            file_links: [
              {
                url: '/api/files/scroll-image.sig',
                filename: 'scroll.png',
                kind: 'image',
              },
            ],
          }),
        ],
        { id: 'history-run-answer-17', source: 'history', status: 'completed' },
      );
      layout = installFakeLayout({
        viewportHeight: VIEWPORT_HEIGHT,
        rowHeight: (element) =>
          element.dataset.timelineItemId === 'history-run-answer-17'
            ? loaded && !failed
              ? 2000
              : 80
            : 100,
      });
      timeline.mount({
        agentName: 'Alpha',
        sessionState: sessionWithHistory('image-history', items),
      });
      await layout.settle();
      // Measure the image once, then scroll it out of the mounted window.
      await scrollInSteps(
        -400,
        () => mountedRow('history-run-answer-17') !== null,
      );
      expect(mountedRow('history-run-answer-17').offsetHeight).toBe(2000);
      layout.scrollTo(layout.maxScrollTop());
      await layout.settle();
      expect(mountedRow('history-run-answer-17')).toBeNull();
      const total = layout.maxScrollTop();

      loaded = false;
      layout.scrollTo(5600);
      await layout.settle();
      const row = mountedRow('history-run-answer-17');
      expect(row).not.toBeNull();
      expect(layout.maxScrollTop()).toBe(total);
      expectSameTop(layout.scrollTop(), 5600);

      loaded = true;
      failed = outcome === 'error';
      row.querySelector('img').dispatchEvent(new Event(outcome));
      await layout.settle();
      expect(row.style.minHeight).toBe('');
      const shrink = failed ? 1920 : 0;
      expect(layout.maxScrollTop()).toBe(total - shrink);
      expectSameTop(layout.scrollTop(), 5600 - shrink);
    },
  );

  it.each([
    { resize: false, tallRun: false },
    { resize: true, tallRun: false },
    { resize: true, tallRun: true },
  ])(
    'restores a reading position after a Session switch (resize=$resize, tall Run=$tallRun)',
    async ({ resize, tallRun }) => {
      const chatState = createChatState();
      const first = sessionWithHistory(
        'session-first',
        historyTurns(100),
        chatState,
      );
      const second = sessionWithHistory(
        'session-second',
        historyTurns(40, 'other-'),
        chatState,
      );
      const props = await mountWithLayout(
        { sessionState: first },
        {
          rowHeight: (row) =>
            tallRun && row.dataset.timelineItemId === 'history-run-answer-0'
              ? 5000
              : rowHeight(row),
        },
      );
      if (tallRun) {
        // Measure the first Run, then read several viewports into it.
        layout.scrollTo(0);
        await layout.settle();
      }
      layout.scrollTo(tallRun ? 3200 : Math.round(layout.maxScrollTop() / 2));
      await layout.settle();
      const anchorId = layout.firstVisibleRowId();
      if (tallRun) expect(anchorId).toBe('history-run-answer-0');
      const anchorTop = layout.rowTop(anchorId);

      props.sessionState = second;
      await layout.settle();
      expect(mountedRow(anchorId)).toBeNull();
      if (resize) {
        layout.resizeWidth(400);
        await layout.settle();
      }

      props.sessionState = first;
      await layout.settle();
      expectSameTop(layout.rowTop(anchorId), anchorTop);
    },
  );

  it.each([
    { top: 0, travel: 0 },
    { top: 20, travel: 0 },
    { top: 30, travel: 30 },
  ])(
    'keeps the reading position on prepend with $travel px of motion pending at $top px',
    async ({ top, travel }) => {
      let props = null;
      const onLoadOlder = vi.fn(async () => {
        props.sessionState.timelineItems = [
          ...historyTurns(30, 'older-'),
          ...props.sessionState.timelineItems,
        ];
        return true;
      });
      props = await mountWithLayout({
        sessionState: sessionWithHistory(
          'session-older',
          historyTurns(30, 'recent-'),
        ),
        onLoadOlder,
      });
      layout.scrollTo(0);
      await layout.settle();
      layout.scrollTo(top);
      await layout.settle();
      const anchorId = layout.firstVisibleRowId();
      const anchorTop = layout.rowTop(anchorId);

      props.hasOlderHistory = true;
      flushSync();
      layout.scrollTo(top, { upward: true });
      if (travel) {
        // The prepend commits between wheel and scroll. The browser then
        // moves relative to the corrected position, in the same frame.
        flushSync();
        expectSameTop(layout.rowTop(anchorId), anchorTop);
        layout.scrollTo(layout.scrollTop() - travel, { upward: false });
      }
      await layout.settle();

      expect(onLoadOlder).toHaveBeenCalledTimes(1);
      expect(anchorId).toBe('recent-user-0');
      expectSameTop(layout.rowTop(anchorId), anchorTop + travel);
      expect(layout.scrollTop()).toBeGreaterThan(0);
    },
  );

  it.each(['following', 'reading'])(
    'skips intervening rows when a reconnect appends many turns while %s',
    async (mode) => {
      const measured = new Set();
      const props = await mountWithLayout(
        { sessionState: sessionWithHistory('reconnect', historyTurns(10)) },
        {
          rowHeight(element) {
            measured.add(element.dataset.timelineItemId);
            return 100;
          },
        },
      );
      if (mode === 'reading') {
        layout.scrollTo(layout.maxScrollTop() - 150);
        await layout.settle();
      }
      const anchor = layout.firstVisibleRowId();
      const top = layout.rowTop(anchor);
      props.sessionState.timelineItems = [
        ...props.sessionState.timelineItems,
        ...historyTurns(50, 'new-'),
      ];
      await layout.settle();

      // The first new plan must already be bounded. Trimming all the
      // intervening turns after mounting them still stalls the viewport.
      expect(measured.has('new-user-25')).toBe(false);
      if (mode === 'reading') {
        expectSameTop(layout.rowTop(anchor), top);
      } else {
        expect(mountedRow('history-run-new-answer-49')).not.toBeNull();
        expect(layout.scrollTop()).toBe(layout.maxScrollTop());
      }
    },
  );

  it('keeps an expanded Tool row expanded after it leaves the window and returns', async () => {
    await mountWithLayout({
      sessionState: sessionWithHistory('session-disclosure', [
        ...reportedMultiStepItems(),
        ...historyTurns(20),
      ]),
    });
    layout.scrollTo(0);
    await layout.settle();
    const toolRow = () =>
      mountedRow('history-run-assistant-glob')?.querySelector(
        '.run-tool-event',
      );
    toolRow().open = true;
    toolRow().dispatchEvent(new Event('toggle'));
    flushSync();

    layout.scrollTo(layout.maxScrollTop());
    await layout.settle();
    expect(toolRow()).toBeUndefined();
    layout.scrollTo(0);
    await layout.settle();

    expect(toolRow().open).toBe(true);
  });

  describe('rows with ongoing interaction', () => {
    const speechUrl = '/api/speech/artifacts/aud_virtual';
    const speechMessages = [
      messageItem({
        id: 'speech-user',
        role: 'user',
        content: 'Read it aloud',
      }),
      assistantRun(
        'speech',
        [
          toolItem({
            id: 'call-speech',
            name: 'generate_speech',
            arguments: { text: 'test-owned speech' },
            result: {
              ok: true,
              error: null,
              data: {
                artifact: { id: 'aud_virtual', kind: 'speech', url: speechUrl },
              },
              artifacts: [],
            },
          }),
          outputItem('Spoken.'),
        ],
        {
          id: 'history-run-speech-call',
          source: 'history',
          status: 'completed',
        },
      ),
    ];

    function editableHistory() {
      return [
        messageItem({
          id: 'edit-user',
          role: 'user',
          content: 'Original question',
          editable: true,
        }),
        ...speechMessages,
        ...historyTurns(20),
      ];
    }

    function mockPlayback() {
      vi.spyOn(HTMLMediaElement.prototype, 'play').mockImplementation(
        function play() {
          Object.defineProperty(this, 'paused', {
            configurable: true,
            value: false,
          });
          this.dispatchEvent(new Event('play'));
          return Promise.resolve();
        },
      );
      vi.spyOn(HTMLMediaElement.prototype, 'pause').mockImplementation(
        function pause() {
          Object.defineProperty(this, 'paused', {
            configurable: true,
            value: true,
          });
          this.dispatchEvent(new Event('pause'));
        },
      );
      vi.spyOn(HTMLMediaElement.prototype, 'load').mockImplementation(() => {});
    }

    function control(row, key) {
      return row.querySelector(`[aria-label="${t(key)}"]`);
    }

    it.each([
      [
        'an inline edit',
        'edit-user',
        (row) => {
          control(row, 'chat.editMessage').click();
          flushSync();
          document.activeElement?.blur();
          return () => {
            Array.from(row.querySelectorAll('button'))
              .find(
                (button) => button.textContent.trim() === t('common.cancel'),
              )
              .click();
          };
        },
      ],
      [
        'keyboard focus',
        'edit-user',
        (row) => {
          control(row, 'chat.editMessage').focus();
          return () => control(row, 'chat.editMessage').blur();
        },
      ],
      [
        'keyboard focus on a removed control',
        'edit-user',
        (row) => {
          const focused = control(row, 'chat.editMessage');
          focused.focus();
          return () => {
            // DOM removal can move focus to body without a focusout event.
            focused.remove();
            expect(document.activeElement).toBe(document.body);
          };
        },
      ],
      [
        'a playing speech result',
        'history-run-speech-call',
        (row) => {
          mockPlayback();
          control(row, 'audio.play').click();
          return () => control(row, 'audio.pause').click();
        },
      ],
    ])(
      'keeps a row with %s mounted outside the window until it ends',
      async (_case, rowId, begin) => {
        await mountWithLayout({
          sessionState: sessionWithHistory('session-held', editableHistory()),
        });
        layout.scrollTo(0);
        await layout.settle();
        const row = mountedRow(rowId);
        const end = begin(row);
        flushSync();

        layout.scrollTo(layout.maxScrollTop());
        await layout.settle();
        expect(mountedRow(rowId)).toBe(row);
        expect(mountedRow('user-0')).toBeNull();

        end();
        await layout.settle();
        expect(mountedRow(rowId)).toBeNull();
      },
    );
  });
});
