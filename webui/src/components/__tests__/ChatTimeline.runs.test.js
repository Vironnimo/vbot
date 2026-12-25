// @vitest-environment jsdom
import { describe, expect, it, vi } from 'vitest';
import { fileURLToPath } from 'node:url';

import { readStyleSheet } from '../../__tests__/styles.support.js';
import {
  detailRow,
  detailText,
  flushSync,
  occurrences,
  openDisclosures,
  runChildren,
  setupChatTimelineSuite,
  timelineSession,
} from './ChatTimeline.support.js';
import {
  assistantRun,
  messageItem,
  outputItem,
  reasoningItem,
  toolItem,
  reportedMultiStepItems,
} from './timelineItems.support.js';
import { applyTimelineEvent } from '../../lib/chatTimeline.js';
import { t } from '../../lib/i18n.js';
import { formatAbsoluteTime } from '../../lib/timeText.js';
import { reactiveProps } from './reactiveProps.support.svelte.js';

// A variable path keeps Vite from rewriting the URL into an asset URL.
const APP_STYLES_PATH = '../../styles/app.css';

function appendAppStyles() {
  const stylesheet = document.createElement('style');
  stylesheet.textContent = readStyleSheet(
    fileURLToPath(new URL(APP_STYLES_PATH, import.meta.url)),
  );
  document.body.append(stylesheet);
}

const REPORTED_TEXTS = [
  'I found the timeline helper; now I will read it.',
  'The timeline is in chatState.js.',
  'Find candidate files.',
  'Read the selected file.',
  'Summarize the result.',
];

describe('ChatTimeline Runs', () => {
  const timeline = setupChatTimelineSuite();

  it('keeps the fork boundary after the last inherited answer without a source link', () => {
    const session = timelineSession();
    session.timelineItems = [
      assistantRun(
        'shared',
        [outputItem('Shared answer', { finalAnswer: true })],
        {
          status: 'completed',
          inherited: true,
        },
      ),
    ];
    timeline.render(session, { presentation: 'conversation' });

    const row = document.querySelector('.timeline-item--inherited');
    expect(row.querySelector('.msg.assistant').textContent).toContain(
      'Shared answer',
    );
    const divider = row.querySelector('.fork-sep');
    expect(divider.textContent).toContain(
      t('chat.continuedFromAnotherSession'),
    );
    expect(divider.querySelector('button')).toBeNull();
  });

  it('shows human messages and settled answers in a conversation and opens all details in full', () => {
    const session = timelineSession();
    const [question, run] = reportedMultiStepItems();
    const steer = {
      id: 'steer-user',
      type: 'user_message',
      message: { id: 'steered', role: 'user', content: 'And the exact file?' },
    };
    const peer = messageItem({
      id: 'from-peer',
      role: 'user',
      content: 'Background findings.',
      sender: { kind: 'session' },
    });
    const generated = messageItem({
      id: 'extension-start',
      role: 'user',
      content: 'Prepare the internal task.',
      input_origin: 'extension',
    });
    const recovered = outputItem('Exact answer: ', {
      id: 'interrupted-segment',
      interrupted: true,
    });
    const earlier = [...run.items.slice(0, -1), steer, recovered];
    const answer = run.items.at(-1);
    session.timelineItems = [
      question,
      peer,
      generated,
      assistantRun('inspector', [...earlier, { ...answer, streaming: true }]),
    ];
    const props = reactiveProps({
      sessionState: session,
      presentation: 'conversation',
    });
    timeline.mount(props);
    const contents = () =>
      [
        ...document.querySelectorAll(
          '.msg.user .msg-user-text, .msg.assistant .msg-markdown',
        ),
      ].map((entry) => entry.textContent.trim());
    expect(contents()).toEqual([
      question.message.content,
      steer.message.content,
    ]);
    expect(document.querySelector('.run-footer').textContent).toContain(
      t('chat.working.active'),
    );
    props.sessionState.timelineItems = [
      question,
      peer,
      generated,
      assistantRun(
        'inspector',
        [...earlier, { ...answer, finalAnswer: true }],
        { status: 'completed' },
      ),
    ];
    flushSync();
    expect(contents()).toEqual([
      question.message.content,
      steer.message.content,
      recovered.content + answer.content,
    ]);
    expect(
      document.querySelector('.reasoning-block, .tool-event, .run-footer'),
    ).toBeNull();
    props.presentation = 'compact';
    flushSync();
    const work = [...document.querySelectorAll('.working-block')];
    expect(work.length).toBeGreaterThan(0);
    expect(work.every((entry) => !entry.open)).toBe(true);
    expect(document.querySelector('.tool-event')).toBeNull();
    props.presentation = 'full';
    flushSync();
    expect(document.querySelectorAll('.tool-event')).toHaveLength(2);
    expect(document.body.textContent).toContain(peer.message.content);
    expect(document.body.textContent).toContain(generated.message.content);
  });

  it('reserves editing and Run controls for interactive views, with explicit monitor Tool cancellation', () => {
    const session = timelineSession();
    session.timelineItems = [
      messageItem({
        id: 'question',
        role: 'user',
        content: 'Work here',
        editable: true,
      }),
      assistantRun('active', [toolItem({ id: 'shell', name: 'bash' })]),
    ];
    const props = reactiveProps({
      sessionState: session,
      readOnly: true,
      presentation: 'compact',
    });
    timeline.mount(props);
    expect(document.querySelector('.working-block')).toBeTruthy();
    openDisclosures('.working-block');
    expect(document.querySelector('.tool-event')).toBeTruthy();
    expect(document.querySelector('.row-cancel, .message-edit')).toBeNull();
    props.onCancelToolCall = vi.fn();
    flushSync();
    document.querySelector('.row-cancel').click();
    expect(props.onCancelToolCall).toHaveBeenCalledWith({
      runId: 'active',
      toolCallId: 'shell',
    });
    props.readOnly = false;
    flushSync();
    expect(document.querySelector('.message-edit')).toBeTruthy();
  });

  it('offers a local retry for omitted Run steps only after a failed load', () => {
    const session = timelineSession('windowed');
    session.timelineItems = [
      assistantRun('one', [
        {
          id: 'history-gap',
          type: 'history_gap',
          run_id: 'one',
          before: 'first-visible',
          position: -1,
        },
        outputItem('Latest output'),
      ]),
    ];
    const onLoadRunHistory = vi.fn();
    const props = reactiveProps({
      sessionState: session,
      onLoadRunHistory,
      runHistoryError: () => '',
    });
    timeline.mount(props);
    const marker = document.querySelector('[data-history-gap]');
    expect(marker.dataset).toMatchObject({
      historyGap: 'one',
      historyGapBefore: 'first-visible',
    });
    expect(marker.getAttribute('aria-hidden')).toBe('true');
    expect(marker.textContent).toBe('');
    props.runHistoryError = () => 'Offline';
    flushSync();
    expect(marker.hasAttribute('aria-hidden')).toBe(false);
    expect(marker.querySelector('[role="alert"]').textContent).toContain(
      'Offline',
    );
    marker.querySelector('button').click();
    expect(onLoadRunHistory).toHaveBeenCalledExactlyOnceWith({
      run_id: 'one',
      before: 'first-visible',
    });
  });

  it.each([
    [
      'Thinking before a Tool and answer',
      [
        reasoningItem('Thinking starts and keeps going'),
        toolItem({
          id: 'call-order',
          name: 'read',
          arguments: { path: 'MEMORY.md' },
        }),
        outputItem('Done'),
      ],
      [
        ['reasoning-block', 'Thinking starts and keeps going'],
        ['run-tool-event', 'read'],
        ['msg-markdown', 'Done'],
      ],
    ],
    [
      'distinct output phases around a Tool',
      [
        outputItem('First answer', { id: 'first' }),
        toolItem({
          id: 'call-output',
          name: 'read',
          arguments: { path: 'MEMORY.md' },
          result: { ok: true, data: { content: 'A' } },
        }),
        outputItem('Second answer', { id: 'second', streaming: true }),
      ],
      [
        ['msg-markdown', 'First answer'],
        ['run-tool-event', 'read'],
        ['msg-markdown', 'Second answer'],
      ],
    ],
    [
      'final reasoning before the answer',
      [
        reasoningItem('Summarize the result.'),
        outputItem('The timeline is in chatState.js.'),
      ],
      [
        ['reasoning-block', 'Summarize the result.'],
        ['msg-markdown', 'The timeline is in chatState.js.'],
      ],
    ],
  ])('renders server-ordered %s', (_case, items, expected) => {
    const sessionState = timelineSession();
    sessionState.timelineItems = [assistantRun('order', items)];
    timeline.render(sessionState);
    openDisclosures('.reasoning-block');
    expect(
      runChildren().map((child) => [
        expected.find(
          ([className]) =>
            child.classList.contains(className) ||
            child.querySelector(`:scope > .${className}`),
        )?.[0],
        child.textContent,
      ]),
    ).toEqual(
      expected.map(([className, text]) => [
        className,
        expect.stringContaining(text),
      ]),
    );
    for (const [className, text] of expected)
      if (className !== 'run-tool-event') expect(occurrences(text)).toBe(1);
  });

  it.each(['live', 'history'])(
    'renders a complete multi-step %s Run as one block',
    (source) => {
      const sessionState = timelineSession();
      sessionState.timelineItems = reportedMultiStepItems();
      sessionState.timelineItems[1].source = source;
      timeline.render(sessionState);
      openDisclosures('.reasoning-block');
      expect(document.querySelectorAll('.assistant-run')).toHaveLength(1);
      expect(document.querySelectorAll('.reasoning-block')).toHaveLength(3);
      expect(
        Array.from(
          document.querySelectorAll('.te-fn'),
          (element) => element.textContent,
        ),
      ).toEqual(['glob', 'read']);
      for (const text of REPORTED_TEXTS) expect(occurrences(text)).toBe(1);
    },
  );

  it.each(['live', 'history'])(
    'renders separate %s Runs without a divider',
    (source) => {
      const sessionState = timelineSession();
      sessionState.timelineItems = [
        assistantRun('first', [outputItem('First answer.')], {
          source,
          status: 'completed',
        }),
        assistantRun(
          'second',
          [outputItem('Second answer.', { streaming: source === 'live' })],
          { source, status: source === 'live' ? 'running' : 'completed' },
        ),
      ];
      timeline.render(sessionState);
      const runs = document.querySelectorAll('.assistant-run');
      expect(runs).toHaveLength(2);
      expect(runs[0].textContent).toContain('First answer.');
      expect(runs[1].textContent).toContain('Second answer.');
      expect(document.querySelector('.run-boundary-sep')).toBeNull();
    },
  );

  it.each(['live', 'history'])(
    'gives steered User messages the ordinary message appearance in %s',
    (source) => {
      appendAppStyles();
      const sessionState = timelineSession();
      const user = {
        id: 'original',
        role: 'user',
        content: 'Please inspect the layout.',
      };
      sessionState.timelineItems = [
        messageItem(user),
        assistantRun(
          'steering',
          [
            outputItem('Inspecting the layout.'),
            {
              id: 'steered-text',
              type: 'user_message',
              content: 'Stop the current task.',
              message: {
                ...user,
                id: 'steered-text',
                content: 'Stop the current task.',
              },
            },
            {
              id: 'steered-blocks',
              type: 'user_message',
              content: [{ type: 'text', text: 'Inspect this instead.' }],
              message: {
                ...user,
                id: 'steered-blocks',
                content: [{ type: 'text', text: 'Inspect this instead.' }],
              },
            },
          ],
          { source },
        ),
      ];
      timeline.render(sessionState);
      const [ordinary, ...steered] = document.querySelectorAll('.msg.user');
      expect(steered).toHaveLength(2);
      const appearance = (message) =>
        ['.msg-user-text', '.msg-header'].map((selector) => {
          const style = getComputedStyle(message.querySelector(selector));
          return [
            style.padding,
            style.color,
            style.backgroundColor,
            style.border,
            style.maxWidth,
            style.lineHeight,
          ];
        });
      expect(appearance(ordinary)[0][0]).toBe('8px 14px');
      for (const correction of steered) {
        expect(correction.closest('.assistant-run')).toBeTruthy();
        expect(appearance(correction)).toEqual(appearance(ordinary));
      }
    },
  );

  it.each([false, true])(
    'renders a server error once with a User anchor: %s',
    (withUser) => {
      const sessionState = timelineSession();
      const message = {
        id: 'failure',
        role: 'error',
        content: 'Test provider failure',
        error_kind: 'provider',
      };
      sessionState.timelineItems = [
        ...(withUser
          ? [
              messageItem({
                id: 'user',
                role: 'user',
                content: 'User question',
              }),
            ]
          : []),
        messageItem(message),
      ];
      timeline.render(sessionState);
      expect(
        document.querySelectorAll('[data-timeline-item-id="failure"]'),
      ).toHaveLength(1);
      expect(occurrences(message.content)).toBe(1);
    },
  );

  it('renders persisted Run and Tool durations after History load', () => {
    const sessionState = timelineSession();
    const timing = {
      started_at: '2026-05-03T14:30:01+00:00',
      completed_at: '2026-05-03T14:30:02.250+00:00',
      duration_ms: 1250,
    };
    sessionState.timelineItems = [
      assistantRun(
        'run-one',
        [
          toolItem({
            id: 'call-one',
            name: 'read',
            result: { ok: true, error: null, data: {}, artifacts: [] },
            timing,
          }),
          outputItem('Done'),
        ],
        { status: 'completed', source: 'history', timing, durationMs: 1250 },
      ),
    ];
    timeline.render(sessionState);

    expect(document.querySelector('.run-footer').textContent).toContain('1.3s');
    expect(
      document.querySelector('.run-tool-event .te-time').textContent,
    ).toContain('1.3s');
  });

  it('shows live elapsed Run and Tool time and advances from absolute timestamps', async () => {
    vi.useFakeTimers();
    vi.setSystemTime(new Date('2026-08-05T18:00:05.000Z'));
    const sessionState = timelineSession();
    sessionState.timelineItems = [
      assistantRun(
        'run-live-elapsed',
        [
          toolItem({
            id: 'call-live-elapsed',
            name: 'read',
            arguments: { path: 'README.md' },
            timestamp: '2026-08-05T18:00:02.500Z',
            startedAt: '2026-08-05T18:00:02.500Z',
          }),
        ],
        {
          startTimestamp: '2026-08-05T18:00:00.000Z',
          iterationCount: 0,
          toolCallCount: 1,
        },
      ),
    ];
    timeline.render(sessionState);

    const footer = document.querySelector('.run-footer');
    const toolTime = document.querySelector('.tool-event-line .te-time');
    expect(footer.textContent).toContain(t('chat.runStatus.working'));
    expect(footer.textContent).toContain('5.0s');
    expect(toolTime.textContent).toBe('2.5s');

    footer.querySelector('.run-footer__summary').focus();
    flushSync();
    const toolCount = () =>
      [...document.querySelectorAll('#app-tooltip dt')].find(
        (label) => label.textContent === t('chat.details.toolCalls'),
      )?.nextElementSibling.textContent;
    expect(toolCount()).toBe('1');
    sessionState.timelineItems = [
      { ...sessionState.timelineItems[0], toolCallCount: 2 },
    ];
    flushSync();
    expect(toolCount()).toBe('2');

    await vi.advanceTimersByTimeAsync(500);
    flushSync();

    expect(footer.textContent).toContain('5.5s');
    expect(toolTime.textContent).toBe('3.0s');
  });

  it('ticks a new Working block in tenths during a long Run, through Tool argument streaming', () => {
    vi.useFakeTimers();
    vi.setSystemTime(new Date('2026-08-05T18:01:02.000Z'));
    const session = timelineSession();
    const thought = reasoningItem('Next step', {
      timestamp: '2026-08-05T18:01:01.000Z',
      streaming: true,
      durationEstimateMs: 900,
    });
    const steps = [
      toolItem({
        result: { ok: true },
        startedAt: '2026-08-05T18:01:00.000Z',
        finishedAt: '2026-08-05T18:01:00.500Z',
      }),
      thought,
    ];
    const run = (items) =>
      assistantRun('long', items, {
        startTimestamp: '2026-08-05T18:00:00.000Z',
      });
    session.timelineItems = [run(steps)];
    timeline.render(session, { chatWorkingMode: 'compact' });
    openDisclosures('.working-block');
    const elapsed = () =>
      document.querySelector('.working-block__time').textContent.trim();
    const advance = () => {
      vi.advanceTimersByTime(100);
      flushSync();
    };
    expect(elapsed()).toBe('2.0s');
    advance();
    expect(elapsed()).toBe('2.1s');

    session.timelineItems = [
      run([
        ...steps,
        toolItem({
          id: 'preview',
          timestamp: new Date().toISOString(),
          status: 'preparing',
          streaming: true,
          started: false,
        }),
      ]),
    ];
    flushSync();
    advance();
    expect(elapsed()).toBe('2.2s');
    expect(document.querySelector('.reasoning-duration').textContent).toBe(
      '0.9s',
    );
    expect(document.querySelector('.run-footer').textContent).toContain(
      '1m 2s',
    );
  });

  it('shows one ticking footer for the Runs of a waiting work span', async () => {
    vi.useFakeTimers();
    vi.setSystemTime(new Date('2026-08-05T18:00:15.000Z'));
    const spanStart = '2026-08-05T18:00:00.010Z';
    const finished = (id, start, end, fileStats) =>
      assistantRun(id, [outputItem(`Answer of ${id}.`, { id: `out-${id}` })], {
        status: 'completed',
        startTimestamp: `2026-08-05T${start}Z`,
        endTimestamp: `2026-08-05T${end}Z`,
        durationMs: 2000,
        iterationCount: 2,
        toolCallCount: 3,
        timing: { work_started_at: spanStart },
        changeStats: {
          files: fileStats.length,
          added: fileStats.reduce((sum, file) => sum + file.added, 0),
          removed: fileStats.reduce((sum, file) => sum + file.removed, 0),
          paths: fileStats.map((file) => file.path),
          file_stats: fileStats,
        },
      });
    const sessionState = timelineSession();
    sessionState.timelineItems = [
      finished('run-first', '18:00:00.000', '18:00:02.000', [
        { path: 'a.txt', added: 3, removed: 1 },
      ]),
      finished('run-woken', '18:00:08.000', '18:00:10.000', [
        { path: 'a.txt', added: 2, removed: 0 },
        { path: 'b.txt', added: 1, removed: 1 },
      ]),
    ];
    timeline.render(sessionState, {
      sessionWaiting: true,
      sessionWorkStartedAt: spanStart,
    });

    // One header over the Runs, and their changes once in the footer, with
    // a file both Runs changed counted once.
    const headers = document.querySelectorAll('.assistant-run .msg-header');
    expect(headers).toHaveLength(1);
    expect(
      headers[0].closest('[data-timeline-item-id]').dataset.timelineItemId,
    ).toBe('assistant-run-run-first');
    // Its copy action takes the answers of every Run it heads.
    const writeText = vi.fn().mockResolvedValue(undefined);
    Object.defineProperty(navigator, 'clipboard', {
      value: { writeText },
      configurable: true,
    });
    headers[0].querySelector('.message-copy').click();
    await vi.advanceTimersByTimeAsync(0);
    expect(writeText).toHaveBeenCalledWith(
      'Answer of run-first.\n\nAnswer of run-woken.',
    );
    const changes = document.querySelectorAll('.run-footer__changes');
    expect(changes).toHaveLength(1);
    expect(
      [...changes[0].querySelectorAll('.change-stats__part')].map(
        (part) => part.textContent,
      ),
    ).toEqual([
      `${t('chat.changeStats.filesMany', { count: 2 })},`,
      '+6',
      '-2',
    ]);

    const footers = document.querySelectorAll('.run-footer');
    expect(footers).toHaveLength(1);
    const footer = footers[0];
    expect(
      footer.closest('[data-timeline-item-id]').dataset.timelineItemId,
    ).toBe('assistant-run-run-woken');
    expect(footer.textContent).toContain(t('chat.runStatus.waiting'));
    expect(footer.textContent).toContain('15s');
    expect(footer.getAttribute('aria-label')).toBe(
      `${t('chat.runStatus.waiting')} · 15s · ${t('chat.changeStats.filesMany', { count: 2 })}, +6 -2`,
    );
    footer.querySelector('.run-footer__summary').focus();
    flushSync();
    const tooltip = document.querySelector('#app-tooltip');
    const counts = [...tooltip.querySelectorAll('dt')].map((label) => [
      label.textContent,
      label.nextElementSibling.textContent,
    ]);
    expect(counts).toContainEqual([t('chat.details.modelResponses'), '4']);
    expect(counts).toContainEqual([t('chat.details.toolCalls'), '6']);

    await vi.advanceTimersByTimeAsync(1000);
    flushSync();

    expect(footer.textContent).toContain('16s');
    expect(footer.textContent).not.toContain(t('chat.runStatus.completed'));
  });

  it('shows no duration while a streamed Tool call is still preparing', () => {
    vi.useFakeTimers();
    vi.setSystemTime(new Date('2026-08-05T18:00:05.000Z'));
    const sessionState = timelineSession();
    sessionState.timelineItems = [
      assistantRun('run-preparing', [
        toolItem({
          id: 'call-preparing',
          name: 'read',
          status: 'preparing',
          streaming: true,
          partialArgumentsText: '{"path":"README.md"}',
          previewArguments: { path: 'README.md' },
          started: false,
        }),
      ]),
    ];
    timeline.render(sessionState);

    const toolLine = document.querySelector('.tool-event-line');
    // A call the Model is still writing shows neither a time nor a spinner.
    expect(toolLine.querySelector('.te-time')).toBeNull();
  });

  it('shows cancelled status for a Tool that was active when the Run was cancelled', () => {
    const sessionState = timelineSession();
    sessionState.timelineItems = [
      assistantRun(
        'run-cancelled-tool',
        [
          toolItem({
            id: 'call-bash',
            name: 'bash',
            arguments: { command: 'sleep 30' },
            status: 'cancelled',
          }),
        ],
        { status: 'cancelled' },
      ),
    ];
    timeline.render(sessionState);

    const toolLine = document.querySelector('.tool-event-line');
    expect(toolLine.querySelector('.te-fn').textContent).toBe('bash');
    expect(toolLine.textContent).toContain(t('chat.toolCancelled'));
    expect(toolLine.querySelector('.te-spinner')).toBeNull();
    expect(toolLine.querySelector('.te-time.cancelled')).not.toBeNull();
  });

  it.each(['live', 'history'])(
    'renders a model fallback notice once inside its Assistant Run in %s',
    (mode) => {
      const sessionState = timelineSession();
      const models = {
        from_model: 'openai/gpt-5',
        to_model: 'openrouter/anthropic/claude-sonnet-4',
      };
      sessionState.timelineItems = [
        assistantRun(
          'fallback',
          [
            {
              id: 'fallback-note',
              type: 'model_fallback',
              content: models.to_model,
              ...models,
            },
            outputItem('Recovered'),
          ],
          {
            source: mode,
            status: mode === 'history' ? 'completed' : 'running',
          },
        ),
      ];
      timeline.render(sessionState);

      const notices = document.querySelectorAll(
        '.assistant-run .run-inline-banner.banner--info',
      );
      expect(notices).toHaveLength(1);
      expect(notices[0].textContent.trim()).toBe(
        t('chat.modelFallbackFrom', {
          from: 'openai/gpt-5',
          to: 'openrouter/anthropic/claude-sonnet-4',
        }),
      );
      const run = notices[0].closest('.assistant-run');
      expect(run.textContent).toContain('Recovered');
      expect(run.textContent.includes(t('chat.runStatus.working'))).toBe(
        mode !== 'history',
      );
    },
  );

  it('names when new Runs try a cooling-down Model again', () => {
    const sessionState = timelineSession();
    const retryAt = '2026-10-19T12:15:00.000000Z';
    sessionState.timelineItems = [
      assistantRun('fallback', [
        {
          id: 'fallback-note',
          type: 'model_fallback',
          content: 'anthropic/claude-sonnet-4',
          from_model: 'openai/gpt-5',
          to_model: 'anthropic/claude-sonnet-4',
          retry_at: retryAt,
        },
        outputItem('Recovered'),
      ]),
    ];
    timeline.render(sessionState);

    const notice = document.querySelector('.assistant-run .run-inline-banner');
    expect(notice.textContent.trim()).toBe(
      t('chat.modelFallbackUntil', {
        from: 'openai/gpt-5',
        to: 'anthropic/claude-sonnet-4',
        time: formatAbsoluteTime(retryAt),
      }),
    );
  });

  it('shows a Claude quota warning with its window and reset inside the Run', () => {
    const sessionState = timelineSession();
    const resetsAt = '2026-10-19T12:15:00.000000Z';
    sessionState.timelineItems = [
      assistantRun('limited', [
        {
          id: 'notice',
          type: 'usage_limit_warning',
          provider: 'claude-agent',
          window: 'five_hour',
          resets_at: resetsAt,
        },
        outputItem('Still answering.'),
      ]),
    ];
    timeline.render(sessionState);

    const notice = document.querySelector('.assistant-run .banner--warn');
    expect(notice.textContent).toContain(
      t('chat.usageLimit.warning', {
        window: t('chat.usageLimit.window.five_hour'),
      }),
    );
    expect(notice.textContent).toContain(formatAbsoluteTime(resetsAt));
    expect(notice.closest('.assistant-run').textContent).toContain(
      'Still answering.',
    );
  });

  it('renders goal changes as status rows inside a Run and between Runs', () => {
    const sessionState = timelineSession();
    sessionState.timelineItems = [
      assistantRun(
        'goal-turn',
        [
          {
            id: 'goal-n1',
            type: 'goal_event',
            event: 'turn',
            turn: 2,
            max_turns: 30,
          },
          outputItem('Next step done'),
        ],
        { source: 'history', status: 'completed' },
      ),
      {
        id: 'goal-n2',
        type: 'goal_event',
        timestamp: '2026-10-17T10:00:00Z',
        message: {
          id: 'n2',
          role: 'goal_event',
          event: 'paused',
          reason: 'stop',
        },
      },
    ];
    timeline.render(sessionState);

    const rows = [...document.querySelectorAll('.goal-sep')];
    expect(rows.map((row) => row.textContent.trim())).toEqual([
      t('chat.goalRow.turn', { turn: 2, max: 30 }),
      t('chat.goalRow.paused.stop'),
    ]);
    expect(rows[0].closest('.assistant-run')).not.toBeNull();
    expect(rows[1].closest('.assistant-run')).toBeNull();
  });

  it('switches the open Output detail from live lines to the finished result', () => {
    const props = reactiveProps({ sessionState: timelineSession() });
    const display = {
      version: 1,
      hidden_argument_keys: [],
      primary: [],
      facts: [],
      details: [
        { type: 'text', label: 'command', text: 'printf hello' },
        {
          type: 'text',
          label: 'output',
          text: 'first line\n…\nlast line',
        },
      ],
    };
    const call = {
      id: 'call-one',
      name: 'bash',
      arguments: { command: 'printf hello' },
      output: 'latest live lines',
      display,
    };
    const rows = (result) => [
      assistantRun('run-tool-output', [toolItem({ ...call, result })]),
    ];
    props.sessionState.timelineItems = rows();
    timeline.mount(props);

    openDisclosures('.tool-event');
    expect(detailText('chat.toolDetailLabel.command')).toBe('printf hello');
    expect(detailText('chat.toolDetailLabel.output')).toBe('latest live lines');
    expect(occurrences('latest live lines')).toBe(1);
    props.sessionState.timelineItems = rows({
      ok: true,
      data: { exit_code: 0, output: 'first line\n…\nlast line' },
    });
    flushSync();
    expect(detailText('chat.toolDetailLabel.output')).toBe(
      'first line\n…\nlast line',
    );
    expect(document.body.textContent).not.toContain('latest live lines');
  });

  it('keeps interrupted Assistant output without a recovery marker', () => {
    const sessionState = timelineSession();
    sessionState.timelineItems = [
      assistantRun(
        'run-interrupted',
        [outputItem('The first half of the answer', { interrupted: true })],
        { status: 'interrupted' },
      ),
    ];
    timeline.render(sessionState);

    expect(
      document.querySelector('.run-inline-banner.banner--warn'),
    ).toBeNull();
    expect(document.body.textContent).toContain('The first half of the answer');
  });

  it('renders live Tool output literally before a Result arrives', () => {
    const sessionState = timelineSession();
    const output = '{"artifacts": ["log"], "note": null}';
    sessionState.timelineItems = [
      assistantRun('run-tool-output', [
        toolItem({
          id: 'call-one',
          name: 'bash',
          arguments: { command: 'printf hello' },
          output,
        }),
      ]),
    ];
    timeline.render(sessionState);

    openDisclosures('.tool-event');
    expect(detailText('chat.toolDetailLabel.output')).toBe(output);
  });

  it('renders the bash Result output even if the row still carries a live preview', () => {
    const sessionState = timelineSession();
    sessionState.timelineItems = [
      assistantRun('run-bash-result-output', [
        toolItem({
          id: 'call-one',
          name: 'bash',
          arguments: { command: 'printf hello' },
          output: 'latest live lines',
          result: {
            ok: true,
            data: { exit_code: 0, output: 'hello from history\n' },
          },
        }),
      ]),
    ];
    timeline.render(sessionState);
    openDisclosures('.tool-event');

    expect(detailRow('chat.toolDetailLabel.output')).toBeNull();
    expect(
      detailRow('chat.toolResultLabel').querySelector('.teb-code').textContent,
    ).toContain('hello from history');
  });

  it('updates a mounted Run through growing deltas and Tool completion while retaining earlier rows', () => {
    const props = reactiveProps({
      sessionState: timelineSession(),
      agentName: 'Alpha',
    });
    const { sessionState } = props;
    applyTimelineEvent(sessionState, 'timeline_snapshot', {
      run_id: 'run-stream',
      sequence: 3,
      items: [
        assistantRun('run-stream', [
          toolItem({
            id: 'read',
            name: 'read',
            arguments: { path: 'notes' },
            result: { ok: true, data: { content: 'saved' } },
          }),
        ]),
      ],
    });
    timeline.mount(props);
    openDisclosures('.tool-event');
    const firstTool = document.querySelector('.tool-event');
    const firstBody = firstTool.querySelector('.tool-event-body');
    applyTimelineEvent(sessionState, 'timeline_update', {
      run_id: 'run-stream',
      sequence: 4,
      base_sequence: 3,
      run: { id: 'assistant-run-run-stream' },
      children: [outputItem('First', { streaming: true })],
    });
    flushSync();
    expect(document.querySelector('.msg-markdown').textContent).toContain(
      'First',
    );
    applyTimelineEvent(sessionState, 'timeline_update', {
      run_id: 'run-stream',
      sequence: 6,
      base_sequence: 4,
      run: { id: 'assistant-run-run-stream' },
      child_updates: [{ id: 'output-one', append: { content: ' answer' } }],
      children: [
        toolItem({
          id: 'bash',
          name: 'bash',
          arguments: { command: 'echo done' },
        }),
      ],
    });
    flushSync();
    expect(document.querySelector('.msg-markdown').textContent).toContain(
      'First answer',
    );
    openDisclosures('.tool-event');
    const lastTool = document.querySelectorAll('.tool-event')[1];
    expect(lastTool.querySelector('.te-spinner')).not.toBeNull();
    const finished = toolItem({
      id: 'bash',
      name: 'bash',
      arguments: { command: 'echo done' },
      result: { ok: true, data: { output: 'finished output' } },
    });
    applyTimelineEvent(sessionState, 'timeline_update', {
      run_id: 'run-stream',
      sequence: 7,
      base_sequence: 6,
      run: { id: 'assistant-run-run-stream' },
      children: [finished],
    });
    flushSync();
    // Rows stay raw inside the reactive Chat state: identity is the change signal.
    expect(sessionState.timelineItems[0].items.at(-1)).toBe(finished);
    expect(lastTool.querySelector('.te-spinner')).toBeNull();
    expect(lastTool.textContent).toContain('finished output');
    expect(document.querySelector('.tool-event')).toBe(firstTool);
    expect(firstTool.querySelector('.tool-event-body')).toBe(firstBody);
    expect(firstTool.open).toBe(true);
  });

  it('keeps folded Working and nested Tool bodies out of layout after opening', () => {
    appendAppStyles();
    const session = timelineSession();
    session.timelineItems = [
      assistantRun('nested', [
        toolItem({ id: 'program', name: 'code_mode' }),
        toolItem({
          id: 'read',
          parentToolCallId: 'program',
          programmatic: true,
        }),
        toolItem({ id: 'next' }),
      ]),
    ];
    timeline.render(session, { chatWorkingMode: 'compact' });
    openDisclosures('.working-block');
    openDisclosures('.working-block__body > .tool-event:first-of-type');
    openDisclosures('.tool-code-calls');
    openDisclosures('.programmatic-tool .tool-event');
    const work = document.querySelector('.working-block');
    const call = work.querySelector('.programmatic-tool .tool-event');
    for (const disclosure of [call, work]) {
      const body = disclosure.querySelector(':scope > .collapse-host');
      expect(getComputedStyle(body).display).not.toBe('none');
      disclosure.open = false;
      expect(getComputedStyle(body).display).toBe('none');
    }
  });

  it('renders a stable-sized Thinking chevron and only rotates it when expanded', () => {
    appendAppStyles();
    const sessionState = timelineSession();
    sessionState.timelineItems = [
      assistantRun('run-thinking-chevron', [reasoningItem('Trace the issue')]),
    ];
    timeline.render(sessionState);

    const reasoningBlock = document.querySelector(
      '.assistant-run .reasoning-block',
    );
    const chevron = reasoningBlock.querySelector('.r-chevron');
    expect(reasoningBlock.open).toBe(false);
    expect(getComputedStyle(chevron).transform || 'none').toBe('none');

    reasoningBlock.open = true;
    reasoningBlock.dispatchEvent(new Event('toggle'));
    flushSync();

    for (const size of ['width', 'height']) {
      expect(chevron.getAttribute(size)).toBe('10');
    }
    expect(getComputedStyle(chevron).transform).toBe('rotate(180deg)');
  });
});
