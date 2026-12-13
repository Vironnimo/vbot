// @vitest-environment jsdom
import { describe, expect, it, vi } from 'vitest';
import { fromStore, writable } from 'svelte/store';

import {
  assistantRun,
  bashChild,
  flushAsync,
  flushSync,
  outputItem,
  readChild,
  reasoningItem,
  setupChatAssistantRunSuite,
  subAgentChild,
  toolChild,
} from './ChatAssistantRun.support.js';
import { t } from '../../../lib/i18n.js';
import {
  HOVER_CARD_SHOW_DELAY_MS,
  TOOLTIP_SHOW_DELAY_MS,
} from '../../../lib/tooltip.js';

vi.mock(
  'svelte/store',
  () => import('../../../../node_modules/svelte/src/store/index-client.js'),
);

function rowCancel(kind) {
  return document.querySelector(`.row-cancel[data-cancel="${kind}"]`);
}

// A Tool row's state as its status label shows it: whether its spinner runs,
// and the outcome the label carries (null without a label).
function rowState() {
  const line = document.querySelector('.tool-event-line');
  return [
    Boolean(line.querySelector('.te-spinner')),
    line.querySelector('.te-time')?.dataset.status ?? null,
  ];
}

function setDisclosureOpen(selector, open = true) {
  const details = document.querySelector(selector);
  details.open = open;
  details.dispatchEvent(new Event('toggle'));
  flushSync();
}

function detailRow(key) {
  return Array.from(document.querySelectorAll('.teb-row')).find(
    (row) => row.querySelector('.teb-label')?.textContent === t(key),
  );
}

function stubClipboard() {
  const writeText = vi.fn().mockResolvedValue(undefined);
  Object.defineProperty(navigator, 'clipboard', {
    value: { writeText },
    configurable: true,
  });
  return writeText;
}

describe('ChatAssistantRun', () => {
  const run = setupChatAssistantRunSuite();

  it('exposes the full timestamp on keyboard focus', () => {
    run.mount({ item: assistantRun() });
    const timestamp = document.querySelector('.msg-timestamp');
    expect(timestamp.tabIndex).toBe(0);
    timestamp.focus();
    flushSync();
    expect(timestamp.getAttribute('aria-describedby')).toBe('app-tooltip');
    expect(document.querySelector('#app-tooltip').textContent).toContain(
      '2026',
    );
  });

  describe('row actions', () => {
    it.each([
      [
        'a running bash row',
        () => bashChild({ id: 'bash-2' }),
        'tool',
        'onCancelToolCall',
        'chat.cancelToolCallAria',
        (child) => ({ runId: 'run-parent', toolCallId: child.toolCallId }),
      ],
      [
        'a running sub-agent row',
        () => subAgentChild(),
        'subagent',
        'onCancelSubAgent',
        'chat.cancelSubAgentAria',
        (child) => ({ tool: child }),
      ],
    ])(
      'cancels %s through an icon button',
      (_case, createChild, kind, callback, labelKey, expectedCall) => {
        const onCancel = vi.fn();
        const child = createChild();
        run.mount({
          item: assistantRun({ items: [child] }),
          [callback]: onCancel,
        });

        const button = rowCancel(kind);
        expect(button.textContent.trim()).toBe('');
        expect(button.querySelector('svg')).toBeTruthy();
        expect(button.getAttribute('aria-label')).toBe(t(labelKey));
        button.click();
        flushSync();

        expect(onCancel).toHaveBeenCalledWith(expectedCall(child));
      },
    );

    it.each([
      [
        'a completed bash row',
        bashChild({ status: 'success', withResult: true }),
      ],
      ['a running non-bash Tool row', readChild()],
      [
        'a completed sub-agent row',
        subAgentChild({ status: 'success', runStatus: 'completed' }),
      ],
    ])('offers no cancel button on %s', (_case, child) => {
      run.mount({
        item: assistantRun({ items: [child] }),
        onCancelToolCall: vi.fn(),
        onCancelSubAgent: vi.fn(),
      });

      expect(document.querySelector('.row-cancel')).toBeNull();
    });

    it.each([
      ['running', { status: 'running' }, { status: 'running' }],
      [
        'failed with leftover processes',
        { status: 'exited', exit_code: 101 },
        {
          status: 'failed',
          stillRunning: true,
          processes: ['vctip.exe (pid 42)'],
        },
      ],
    ])(
      'stops a command that is %s by command id',
      async (_case, data, state) => {
        let finish;
        const onStopBackgroundCommand = vi.fn(
          () =>
            new Promise((resolve) => {
              finish = resolve;
            }),
        );
        const onCancelToolCall = vi.fn();
        const child = toolChild(
          'bash',
          { command: 'cargo test' },
          {
            status: 'success',
            result: {
              ok: true,
              data: { command_id: 'cmd_test', ...data },
              artifacts: [],
            },
          },
        );
        run.mount({
          item: assistantRun({ status: 'completed', items: [child] }),
          commandStatuses: { cmd_test: state },
          onStopBackgroundCommand,
          onCancelToolCall,
        });
        const button = rowCancel('command');
        const disclosure = button.closest('details');
        const wasOpen = disclosure.open;
        if (state.stillRunning) {
          expect(document.querySelector('.te-time.failed')).not.toBeNull();
          expect(document.querySelector('.te-time').textContent).toContain(
            '101',
          );
        }
        button.click();
        flushSync();
        expect(disclosure.open).toBe(wasOpen);
        expect(button.disabled).toBe(true);
        expect(button.getAttribute('aria-busy')).toBe('true');
        button.click();
        expect(onStopBackgroundCommand).toHaveBeenCalledTimes(1);
        expect(onStopBackgroundCommand).toHaveBeenCalledWith({
          commandId: 'cmd_test',
        });
        expect(onCancelToolCall).not.toHaveBeenCalled();
        finish();
        await flushAsync();
        expect(button.disabled).toBe(false);
      },
    );

    function backgroundButton() {
      return document.querySelector(
        `[aria-label="${t('chat.moveToBackground')}"]`,
      );
    }

    it('shows inherited calls as expandable results without live work or controls', () => {
      const spawn = subAgentChild({ status: 'success' });
      const shell = bashChild({
        status: 'success',
        withResult: true,
        result: {
          ok: true,
          data: { command_id: 'cmd_test', status: 'running' },
        },
      });
      run.mount({
        item: assistantRun({
          inherited: true,
          status: 'completed',
          items: [spawn, shell],
        }),
        subAgentStatuses: { 'runTool:run-child': 'read' },
        commandStatuses: { cmd_test: { status: 'running' } },
        onCancelSubAgent: vi.fn(),
        onStopBackgroundCommand: vi.fn(),
      });

      expect(document.querySelectorAll('details.run-tool-event')).toHaveLength(
        2,
      );
      expect(
        document.querySelector(
          '.te-spinner, .tool-row-action, .subagent-activity',
        ),
      ).toBeNull();
      setDisclosureOpen('details.run-tool-event');
      expect(
        document.querySelector('details.run-tool-event').textContent,
      ).toContain('Inspect');
    });

    it('offers no background action without server capability', () => {
      run.mount({
        item: assistantRun({ items: [bashChild({ id: 'bash-2' })] }),
        backgroundToolCallIds: [],
        onBackgroundToolCall: vi.fn(),
      });

      expect(backgroundButton()).toBeNull();
    });

    it('moves a capable Tool call to the background without toggling its row', () => {
      const onBackgroundToolCall = vi.fn();
      const child = bashChild({ id: 'bash-2' });
      run.mount({
        item: assistantRun({ runId: 'run-parent-1', items: [child] }),
        backgroundToolCallIds: [child.toolCallId],
        onBackgroundToolCall,
      });

      const details = backgroundButton().closest('details');
      const wasOpen = details.open;
      backgroundButton().click();
      flushSync();
      expect(details.open).toBe(wasOpen);
      expect(onBackgroundToolCall).toHaveBeenCalledWith({
        runId: 'run-parent-1',
        toolCallId: child.toolCallId,
      });
    });
  });

  it.each([
    [
      "the title and the Child Run's last Tool while running",
      subAgentChild(),
      { 'runTool:run-child': 'bash' },
      ['Module check', 'bash'],
    ],
    [
      'the title until the Child Run makes a Tool call',
      subAgentChild(),
      {},
      ['Module check', null],
    ],
    [
      'the title once the Child Run settled despite a leftover Tool entry',
      subAgentChild({ status: 'success', runStatus: 'completed' }),
      { 'runTool:run-child': 'bash' },
      ['Module check', null],
    ],
    [
      'the task of a call without a title',
      subAgentChild({ description: '' }),
      {},
      ['Inspect', null],
    ],
  ])('shows %s on a sub-agent row', (_case, child, statuses, expected) => {
    run.mount({
      item: assistantRun({ items: [child] }),
      subAgentStatuses: statuses,
    });

    expect([
      document.querySelector('.subagent-preview').textContent.trim(),
      document.querySelector('.subagent-activity')?.textContent.trim() ?? null,
    ]).toEqual(expected);
  });

  describe('Tool rows', () => {
    // A preparing row only exists from streamed deltas: it renders through
    // the `streaming` flag and carries no `tool_call_started` yet.
    function writeChild(status) {
      const preparing = status === 'preparing';
      return toolChild('write', preparing ? undefined : { path: 'f.txt' }, {
        status,
        streaming: preparing,
        previewArguments: preparing ? { path: 'f.txt' } : null,
        ...(preparing ? { started: false } : {}),
      });
    }

    it.each([
      ['a streamed (preparing) call without status', 'preparing', false, null],
      ['a dispatched call with a spinner', 'running', true, null],
      [
        'a partial multi-edit as a steady partial state',
        'partial',
        false,
        'chat.toolPartial',
      ],
    ])('renders %s', (_case, status, spinning, partialLabelKey) => {
      run.mount({ item: assistantRun({ items: [writeChild(status)] }) });

      expect(rowState()[0]).toBe(spinning);
      expect(
        document.querySelector('.te-time.partial')?.textContent ?? null,
      ).toBe(partialLabelKey && t(partialLabelKey));
    });

    it('renders a minimal primary value without wrapper punctuation', () => {
      run.mount({
        item: assistantRun({
          items: [
            toolChild(
              'write',
              { path: 'f.txt' },
              {
                display: {
                  primary: [
                    {
                      kind: 'description',
                      value: 'Update the toolbar',
                      quote: true,
                    },
                  ],
                },
              },
            ),
          ],
        }),
      });

      const summaryLine = document.querySelector('.tool-event-line');
      expect(summaryLine.querySelector('.te-primary-value').textContent).toBe(
        'Update the toolbar',
      );
      expect(
        summaryLine.querySelector('.te-arg-mark, .te-primary-quote'),
      ).toBeNull();
    });

    it('shows recognized preview arguments before the Tool call is dispatched', () => {
      const command = 'cd C:\\Development\\projects\\vBot; npm install';
      run.mount({
        item: assistantRun({
          items: [
            toolChild('bash', undefined, {
              status: 'preparing',
              streaming: true,
              previewArguments: { command },
              partialArgumentsText: JSON.stringify({ command }),
              started: false,
            }),
          ],
        }),
      });

      setDisclosureOpen('.tool-event');
      const argsRow = detailRow('chat.toolArgs');
      expect(argsRow.querySelector('.teb-field-key').textContent).toBe(
        'command',
      );
      expect(argsRow.querySelector('.teb-field-value').textContent).toBe(
        command,
      );
    });

    it('adds the Rail only inside the disclosure body', () => {
      run.mount({
        item: assistantRun({
          items: [bashChild({ status: 'success', withResult: true })],
        }),
      });

      const details = document.querySelector('.tool-event');
      const summary = details.querySelector('.tool-event-line');
      const summaryMarkup = summary.innerHTML;
      expect(details.querySelector('.tool-event-body')).toBeNull();
      setDisclosureOpen('.tool-event');
      const body = details.querySelector('.tool-event-body');
      expect(body.classList.contains('tool-event-details')).toBe(true);
      expect(body.querySelectorAll('.teb-section')).toHaveLength(2);
      expect(
        body.querySelector('.teb-section .teb-field-key').textContent,
      ).toBe('command');

      expect(details.open).toBe(true);
      expect(summary.innerHTML).toBe(summaryMarkup);
      expect(summary.textContent).not.toContain(t('chat.toolArgs'));
      expect(summary.textContent).not.toContain(t('chat.toolResultLabel'));
      setDisclosureOpen('.tool-event', false);
      expect(details.querySelector('.tool-event-body')).toBe(body);
      setDisclosureOpen('.tool-event');
      expect(details.querySelector('.tool-event-body')).toBe(body);
    });
  });

  describe('copy actions', () => {
    it('copies every Assistant Markdown section without reasoning or Tools', async () => {
      const writeText = stubClipboard();
      run.mount({
        item: assistantRun({
          items: [
            outputItem('# First section', { id: 'answer-1' }),
            reasoningItem('**Private reasoning**'),
            readChild({ status: 'success' }),
            outputItem('**Final section**', { id: 'answer-2' }),
          ],
        }),
      });

      document.querySelector('.message-copy').click();
      await flushAsync();

      expect(writeText).toHaveBeenCalledWith(
        '# First section\n\n**Final section**',
      );
    });

    it('copies Thinking through its independent action', async () => {
      const writeText = stubClipboard();
      run.mount({
        isReasoningOpen: () => true,
        item: assistantRun({
          items: [reasoningItem('**Plan**\n\n<!-- -->\n\nInspect the state.')],
        }),
      });

      document.querySelector('.reasoning-copy').click();
      await flushAsync();

      expect(writeText).toHaveBeenCalledOnce();
      const copied = writeText.mock.calls[0][0];
      expect(copied).toContain('**Plan**');
      expect(copied).toContain('Inspect the state.');
      expect(copied).not.toContain('<!--');
      expect(document.querySelector('.message-copy')).toBeNull();
    });

    it('copies the parameter strip and its result independently', async () => {
      const writeText = stubClipboard();
      run.mount({
        item: assistantRun({
          items: [
            toolChild(
              'write',
              { path: 'safe.txt', content: 'hidden file body' },
              { status: 'success', finished: true, result: 'Saved.' },
            ),
          ],
        }),
      });

      setDisclosureOpen('.tool-event');
      const args = detailRow('chat.toolArgs');
      const result = detailRow('chat.toolResultLabel');
      expect(args.querySelector('.teb-section-header')).toBeNull();
      expect(result.querySelector('.teb-section-header')).toBeNull();
      args.querySelector('.tool-detail-copy').click();
      await flushAsync();
      result.querySelector('.tool-detail-copy').click();
      await flushAsync();
      expect(writeText.mock.calls).toEqual([['path: safe.txt'], ['Saved.']]);
    });
  });

  describe('compact Working blocks', () => {
    function workingBlock() {
      return document.querySelector('.working-block');
    }

    function summaryText(selector) {
      return (
        workingBlock()
          .querySelector(`summary ${selector}`)
          ?.textContent.replace(/\s+/g, ' ')
          .trim() ?? null
      );
    }

    it('groups contiguous Thinking and Tool rows behind a completed disclosure', () => {
      run.mount({
        item: assistantRun({
          items: [
            reasoningItem('Inspect the repository.'),
            readChild({ status: 'success' }),
          ],
        }),
        chatWorkingMode: 'compact',
      });

      const block = workingBlock();
      expect(block.open).toBe(false);
      // A heading over the rows, without a status dot of its own.
      expect(summaryText('.working-block__label')).toBeNull();
      expect(block.querySelector('.working-block__icon--active')).toBeNull();
      expect(summaryText('.working-block__count')).toBe('1 Tool call');
      // Thinking beside Tool calls is counted only in the tooltip.
      expect(summaryText('.working-block__note')).toBeNull();
      expect(block.querySelector('summary .te-dot')).toBeNull();
      expect(
        block.querySelectorAll('.reasoning-block, .tool-event'),
      ).toHaveLength(0);
      setDisclosureOpen('.working-block');
      const child = block.querySelector('.tool-event');
      setDisclosureOpen('.tool-event');
      const body = child.querySelector('.tool-event-body');
      expect(block.querySelectorAll('.reasoning-block')).toHaveLength(1);
      expect(block.querySelectorAll('.tool-event')).toHaveLength(1);
      setDisclosureOpen('.working-block', false);
      setDisclosureOpen('.working-block');
      expect(block.querySelector('.tool-event')).toBe(child);
      expect(child.open).toBe(true);
      expect(child.querySelector('.tool-event-body')).toBe(body);
    });

    it('collects arriving media in its own folded Working summary', () => {
      vi.useFakeTimers();
      const source = {
        kind: 'image',
        url: '/api/files/source.sig',
        filename: 'source.png',
        role: 'source',
      };
      const image = {
        kind: 'image',
        url: '/api/files/output.sig',
        filename: 'output.png',
      };
      const video = {
        kind: 'video',
        url: '/api/files/clip.sig',
        filename: 'clip.mp4',
      };
      const call = readChild({
        id: 'first',
        display: { media: [source, image] },
      });
      const pending = toolChild('mcp_media', {}, { id: 'second' });
      const otherSpan = [
        outputItem('Next step.'),
        reasoningItem('Read text.'),
        readChild({ id: 'text' }),
      ];
      const state = fromStore(
        writable(assistantRun({ items: [call, pending, ...otherSpan] })),
      );
      run.mount({
        get item() {
          return state.current;
        },
        chatWorkingMode: 'compact',
      });
      const [block, other] = document.querySelectorAll('.working-block');
      const summary = block.querySelector('summary');
      const links = () =>
        [...summary.querySelectorAll('.tool-media-preview')].map((a) =>
          a.getAttribute('href'),
        );
      expect(links()).toEqual([image.url, source.url]);
      const thumbnail = summary.querySelector('.tool-media-preview');
      expect(thumbnail.querySelector('img').getAttribute('src')).toBe(
        `${image.url}?w=320`,
      );
      expect(document.querySelector('.attachment-hover-image')).toBeNull();
      thumbnail.dispatchEvent(new Event('pointerenter'));
      vi.advanceTimersByTime(HOVER_CARD_SHOW_DELAY_MS);
      flushSync();
      const card = document.querySelector(
        '.attachment-hover-preview[data-floating-open="true"]',
      );
      expect(card.parentElement).toBe(document.body);
      expect(card.querySelector('img').getAttribute('src')).toBe(
        `${image.url}?w=640`,
      );
      expect(block.open).toBe(false);
      document.dispatchEvent(
        new KeyboardEvent('keydown', { key: 'Escape', bubbles: true }),
      );
      summary.focus();
      expect(document.querySelector('#app-tooltip').dataset.floatingOpen).toBe(
        'true',
      );
      thumbnail.focus();
      flushSync();
      expect(card.dataset.floatingOpen).toBe('true');
      expect(document.querySelector('#app-tooltip').dataset.floatingOpen).toBe(
        'false',
      );
      thumbnail.querySelector('img').dispatchEvent(new Event('error'));
      card.querySelector('img').dispatchEvent(new Event('error'));
      flushSync();
      expect(thumbnail.querySelector('img').hidden).toBe(true);
      expect(card.textContent.trim()).toBe(t('chat.image.previewUnavailable'));
      thumbnail.click();
      flushSync();
      const viewer = document.querySelector('[role="dialog"]');
      expect(viewer.querySelector('img').getAttribute('src')).toBe(image.url);
      expect(block.open).toBe(false);
      viewer.querySelector('.image-lightbox__close').click();
      flushSync();

      const completed = {
        ...pending,
        status: 'success',
        finished: true,
        display: { media: [image, video] },
        result: {
          artifacts: [
            {
              kind: 'read_media',
              attachment_id: 'att_audio',
              media_type: 'audio/wav',
              filename: 'sound.wav',
            },
          ],
        },
      };
      state.current = assistantRun({ items: [call, completed, ...otherSpan] });
      flushSync();
      expect(links()).toEqual([
        image.url,
        video.url,
        '/api/attachments/att_audio',
      ]);
      const more = summary.querySelector('.tool-media-more');
      expect(more.textContent.trim()).toBe('+1');
      expect(other.querySelector('.tool-media-previews')).toBeNull();
      more.focus();
      more.click();
      flushSync();
      const dialog = document.querySelector('[role="dialog"]');
      expect(
        dialog.querySelector('.media-lightbox__caption a').getAttribute('href'),
      ).toBe(source.url);
      expect(block.open).toBe(false);
      expect(block.querySelector('.tool-event')).toBeNull();
      dialog.querySelector('.image-lightbox__close').click();
      flushSync();
      expect(document.activeElement).toBe(more);
      setDisclosureOpen('.working-block');
      expect(summary.querySelector('.tool-media-more')).toBe(more);
      expect(
        block.querySelectorAll('.tool-event .tool-media-previews'),
      ).toHaveLength(2);
    });

    const laterOutput = outputItem('Done.', { id: 'later-output' });
    it.each([
      [
        'its latest Tool running',
        { items: [reasoningItem('Inspect the repository.'), bashChild()] },
        'chat.working.active',
      ],
      [
        'later Thinking active',
        {
          items: [
            bashChild({ status: 'success' }),
            reasoningItem('Interpret the result.', { streaming: true }),
          ],
        },
        'chat.working.thinking',
      ],
      [
        'only Thinking',
        {
          items: [
            reasoningItem('First thought.', { id: 'first' }),
            reasoningItem('Second thought.', { id: 'second', streaming: true }),
          ],
        },
        'chat.working.thinking',
      ],
      [
        'later output',
        {
          items: [
            reasoningItem('Inspect the repository.'),
            readChild({ status: 'success' }),
            laterOutput,
          ],
        },
        null,
      ],
      [
        'a parallel Tool still running beneath separate speech output',
        {
          items: [
            readChild({
              status: 'success',
              startedAt: '2026-06-09T12:00:00Z',
              durationMs: 1000,
            }),
            bashChild({ startedAt: '2026-06-09T12:00:00Z' }),
            toolChild('generate_speech', { text: 'Progress.' }),
          ],
        },
        null,
        '5.0s',
      ],
      // One viewport part of a long Run: its last group is not the Run's
      // latest activity when a later part holds newer children.
      [
        'later children in another viewport part',
        {
          items: [
            reasoningItem('Inspect the repository.', { id: 'part-thought' }),
            readChild({ status: 'success' }),
          ],
          runItems: [
            reasoningItem('Inspect the repository.', { id: 'part-thought' }),
            readChild({ status: 'success' }),
            laterOutput,
          ],
        },
        null,
      ],
    ])(
      'labels a running Run’s group with %s as working or thinking only while it holds the latest activity',
      (_case, fields, label, elapsed) => {
        run.mount({
          item: assistantRun({ status: 'running', ...fields }),
          chatWorkingMode: 'compact',
          nowMs: Date.parse('2026-06-09T12:00:05Z'),
        });

        if (elapsed) expect(summaryText('.working-block__time')).toBe(elapsed);
        expect(summaryText('.working-block__label')).toBe(
          label ? t(label) : null,
        );
        expect(
          Boolean(workingBlock().querySelector('.working-block__icon--active')),
        ).toBe(label !== null);
        expect(workingBlock().querySelector('summary .te-dot')).toBeNull();
      },
    );

    it.each([
      [
        'a failure as a plain note beside the count',
        [
          readChild({ id: 'read-ok', status: 'success' }),
          bashChild({ status: 'failed' }),
        ],
        { tools: 'read, bash', count: '2 Tool calls', note: '1 failed' },
      ],
      [
        'the Sub-Agents it started beside the count',
        [
          readChild({ id: 'read-ok', status: 'success' }),
          subAgentChild({ status: 'success', runStatus: 'completed' }),
        ],
        {
          tools: 'read, Sub-Agent',
          count: '2 Tool calls',
          subAgents: '1 Sub-Agent',
        },
      ],
      [
        'every Tool in the tooltip, most used first, with its count',
        [
          toolChild('grep', {}, { id: 'grep', status: 'success' }),
          ...['read-1', 'read-2', 'read-3'].map((id) =>
            readChild({ id, status: 'success' }),
          ),
          ...['glob', 'bash', 'write'].map((name) =>
            toolChild(name, {}, { status: 'success' }),
          ),
          toolChild('glob', {}, { id: 'glob-2', status: 'success' }),
        ],
        {
          tools: 'read 3, glob 2, grep, bash, write',
          count: '8 Tool calls',
        },
      ],
      [
        'the span from the first Tool preview to the last parallel completion',
        [
          readChild({
            status: 'success',
            timing: {
              preview_started_at: '2026-06-09T11:59:58Z',
              started_at: '2026-06-09T12:00:00Z',
              completed_at: '2026-06-09T12:00:07Z',
            },
          }),
          bashChild({
            status: 'success',
            timing: {
              started_at: '2026-06-09T12:00:01Z',
              completed_at: '2026-06-09T12:00:05Z',
            },
          }),
        ],
        { tools: 'read, bash', count: '2 Tool calls', time: '9.0s' },
      ],
      [
        'the measured Thinking endpoints from History, including Model waits',
        [
          {
            ...reasoningItem('Plan.', { id: 'before' }),
            timestamp: '2026-06-09T12:00:02Z',
            timing: {
              started_at: '2026-06-09T12:00:00Z',
              completed_at: '2026-06-09T12:00:01.700Z',
            },
            durationMs: 1700,
          },
          readChild({
            status: 'success',
            timing: {
              started_at: '2026-06-09T12:00:02Z',
              completed_at: '2026-06-09T12:00:02.010Z',
            },
          }),
          {
            ...reasoningItem('Check.', { id: 'after' }),
            timestamp: '2026-06-09T12:00:12Z',
            timing: {
              started_at: '2026-06-09T12:00:06Z',
              completed_at: '2026-06-09T12:00:07Z',
            },
            durationMs: 1000,
          },
        ],
        {
          tools: 'read',
          count: '1 Tool call',
          time: '7.0s',
        },
      ],
      [
        'gaps on both sides of Thinking between Tool calls',
        [
          readChild({
            status: 'success',
            timing: {
              started_at: '2026-06-09T12:00:00Z',
              completed_at: '2026-06-09T12:00:02Z',
            },
          }),
          {
            ...reasoningItem('Check.'),
            timestamp: '2026-06-09T12:00:03Z',
            durationEstimateMs: 1000,
          },
          bashChild({
            status: 'success',
            timing: {
              started_at: '2026-06-09T12:00:08Z',
              completed_at: '2026-06-09T12:00:09Z',
            },
          }),
        ],
        {
          tools: 'read, bash',
          count: '2 Tool calls',
          time: '9.0s',
        },
      ],
      [
        'measured durations even without Tool timestamps',
        [
          { ...reasoningItem('Plan.'), durationMs: 1700 },
          readChild({ status: 'success', durationMs: 1000 }),
        ],
        {
          tools: 'read',
          count: '1 Tool call',
          time: '2.7s',
        },
      ],
      [
        'no duration when the rows have no measurable timing',
        [
          reasoningItem('Plan.'),
          readChild({ status: 'success', startedAt: '2026-06-09T12:00:00Z' }),
        ],
        {
          tools: 'read',
          count: '1 Tool call',
          time: null,
        },
      ],
    ])('summarizes a finished group with %s', (_case, items, expected) => {
      run.mount({ item: assistantRun({ items }), chatWorkingMode: 'compact' });

      // The line stays quiet; its tooltip names the Tools, most used first.
      workingBlock().querySelector('summary').focus();
      flushSync();
      expect(document.querySelector('#app-tooltip').textContent).toContain(
        expected.tools,
      );
      expect(summaryText('.working-block__count')).toBe(expected.count);
      expect(summaryText('.working-block__note')).toBe(expected.note ?? null);
      expect(summaryText('.working-block__subagents')).toBe(
        expected.subAgents ?? null,
      );
      expect(workingBlock().querySelector('summary .te-dot')).toBeNull();
      if ('time' in expected) {
        expect(summaryText('.working-block__time')).toBe(expected.time);
      }
    });

    it.each(['reasoning', 'tool_call'])(
      'ticks continuously from the first fragment through live %s',
      (latestType) => {
        const thought = {
          ...reasoningItem('Plan.', { streaming: latestType === 'reasoning' }),
          ...(latestType === 'reasoning'
            ? { timestamp: '2026-06-09T12:04:00Z', durationEstimateMs: 500 }
            : { timestamp: '2026-06-09T12:00:03Z', durationMs: 12000 }),
        };
        const tool = readChild({
          status: latestType === 'tool_call' ? 'running' : 'success',
          ...(latestType === 'reasoning'
            ? {
                timestamp: '2026-06-09T12:00:03Z',
                startedAt: '2026-06-09T12:00:08Z',
                durationMs: 1700,
              }
            : { startedAt: '2026-06-09T12:04:00Z' }),
        });
        run.mount({
          item: assistantRun({
            status: 'running',
            items:
              latestType === 'reasoning' ? [tool, thought] : [thought, tool],
          }),
          nowMs: Date.parse('2026-06-09T12:04:01Z'),
          chatWorkingMode: 'compact',
        });
        expect(summaryText('.working-block__time')).toBe('3m 58s');
        expect(document.querySelector('.run-footer').textContent).toContain(
          '4m 1s',
        );
      },
    );

    it('closes each open nested block from its own side line', () => {
      vi.useFakeTimers();
      run.mount({
        item: assistantRun({
          items: [
            reasoningItem('Inspect the repository.'),
            readChild({ status: 'success' }),
          ],
        }),
        chatWorkingMode: 'compact',
      });
      setDisclosureOpen('.working-block');
      setDisclosureOpen('.working-block .tool-event');
      const group = workingBlock();
      const tool = group.querySelector('.tool-event');
      const railOf = (details) =>
        Array.from(details.querySelectorAll('.collapse-rail')).find(
          (rail) => rail.closest('details') === details,
        );

      const toolRail = railOf(tool);
      toolRail.dispatchEvent(new MouseEvent('pointerenter', { clientY: 100 }));
      vi.advanceTimersByTime(TOOLTIP_SHOW_DELAY_MS);
      const hint = document.querySelector('[role="tooltip"]');
      expect(hint.textContent).toBe(t('chat.collapseBlock'));
      const initialTop = parseFloat(hint.style.top);
      toolRail.dispatchEvent(new MouseEvent('pointermove', { clientY: 140 }));
      expect(parseFloat(hint.style.top) - initialTop).toBe(40);

      toolRail.click();
      expect(tool.open).toBe(false);
      expect(group.open).toBe(true);
      railOf(group).click();
      expect(group.open).toBe(false);
    });

    it('ends a Working block at visible Assistant output and starts a new one', () => {
      run.mount({
        item: assistantRun({
          items: [
            {
              ...reasoningItem('First pass.'),
              timestamp: '2026-06-09T12:00:01Z',
              durationMs: 500,
            },
            readChild({
              id: 'read-before',
              status: 'success',
              startedAt: '2026-06-09T12:00:02Z',
              durationMs: 1000,
            }),
            outputItem('I found the responsible module.'),
            bashChild({
              id: 'after',
              status: 'success',
              withResult: true,
              startedAt: '2026-06-09T12:01:00Z',
              durationMs: 500,
            }),
            readChild({
              id: 'read-after',
              status: 'success',
              startedAt: '2026-06-09T12:01:03Z',
              durationMs: 1000,
            }),
          ],
        }),
        chatWorkingMode: 'compact',
      });

      const blocks = document.querySelectorAll('.working-block');
      const output = document.querySelector('.msg-markdown');
      expect(blocks).toHaveLength(2);
      expect(
        Array.from(blocks, (block) =>
          block.querySelector('.working-block__time').textContent.trim(),
        ),
      ).toEqual(['2.0s', '4.0s']);
      expect(output.textContent).toContain('I found the responsible module.');
      expect(blocks[0].compareDocumentPosition(output)).toBe(
        Node.DOCUMENT_POSITION_FOLLOWING,
      );
      expect(output.compareDocumentPosition(blocks[1])).toBe(
        Node.DOCUMENT_POSITION_FOLLOWING,
      );
    });

    it.each([
      ['a single Thinking row', 'compact', [reasoningItem('Inspect.')]],
      ['a single Tool row', 'compact', [readChild({ status: 'success' })]],
      [
        'normal mode',
        'normal',
        [reasoningItem('Inspect.'), readChild({ status: 'success' })],
      ],
    ])('keeps %s inline without a Working wrapper', (_case, mode, items) => {
      run.mount({ item: assistantRun({ items }), chatWorkingMode: mode });

      expect(workingBlock()).toBeNull();
      expect(
        document.querySelectorAll('.reasoning-block, .tool-event'),
      ).toHaveLength(items.length);
    });
  });

  describe('Run footer', () => {
    function footer() {
      return document.querySelector('.run-footer');
    }

    it('renders status, duration, and change stats under a completed Run', () => {
      run.mount({
        item: assistantRun({
          status: 'completed',
          durationMs: 8000,
          iterationCount: 3,
          toolCallCount: 1,
          items: [
            {
              ...outputItem('Checked.'),
              messages: [
                { model: 'test/automation-model', thinking_effort: 'low' },
              ],
            },
          ],
          changeStats: {
            files: 1,
            added: 3,
            removed: 2,
            paths: ['a.txt'],
            file_stats: [{ path: 'a.txt', added: 3, removed: 2 }],
          },
        }),
      });

      const filesChanged = `${t('chat.changeStats.filesOne')},`;
      expect(footer().getAttribute('aria-label')).toBe(
        `${t('chat.runStatus.completed')} · 8.0s · ${filesChanged} +3 -2`,
      );
      expect(
        [...footer().querySelectorAll('.run-footer__part')].map(
          (part) => part.textContent,
        ),
      ).toEqual([t('chat.runStatus.completed'), '8.0s']);
      expect(footer().querySelectorAll('.run-footer__sep')).toHaveLength(2);
      expect(
        [
          ...footer().querySelectorAll(
            '.run-footer__changes .change-stats__part',
          ),
        ].map((part) => part.textContent),
      ).toEqual([filesChanged, '+3', '-2']);
      footer().querySelector('.run-footer__summary').focus();
      flushSync();
      expect(document.querySelector('#app-tooltip').textContent).toContain(
        'test/automation-model · low',
      );
      const counts = [...document.querySelectorAll('#app-tooltip dt')].map(
        (label) => [label.textContent, label.nextElementSibling.textContent],
      );
      expect(counts).toContainEqual([t('chat.details.modelResponses'), '3']);
      expect(counts).toContainEqual([t('chat.details.toolCalls'), '1']);
    });

    it.each([
      [
        'the live duration while running',
        {
          status: 'running',
          startTimestamp: '2026-08-05T18:00:00.000Z',
        },
        Date.parse('2026-08-05T18:00:05.250Z'),
        () => `${t('chat.runStatus.working')} · 5.3s`,
      ],
      [
        'only the status without duration or changes',
        {},
        undefined,
        () => t('chat.runStatus.working'),
      ],
    ])('shows %s', (_case, fields, nowMs, label) => {
      run.mount({ item: assistantRun(fields), nowMs });

      expect(footer().getAttribute('aria-label')).toBe(label());
    });

    it('renders the Provider liveness notice on its own line below the footer', () => {
      run.mount({
        item: assistantRun({
          status: 'running',
          providerHeartbeat: { idleSeconds: 75.4 },
        }),
      });

      const notice = t('chat.providerWorking', { seconds: 75 });
      expect(document.querySelector('.run-footer__notice').textContent).toBe(
        notice,
      );
      expect(footer().textContent).not.toContain(notice);
    });

    it.each([undefined, 0.3, 13, 59.9])(
      'renders no notice line for an ordinary pause of %ss',
      (idleSeconds) => {
        run.mount({
          item: assistantRun({
            status: 'running',
            ...(idleSeconds === undefined
              ? {}
              : { providerHeartbeat: { idleSeconds } }),
          }),
        });

        expect(document.querySelector('.run-footer__notice')).toBeNull();
      },
    );

    it('uses the live clock to reveal a long request wait without heartbeats', () => {
      const startedAt = Date.parse('2026-09-16T12:00:00Z');
      run.mount({
        item: assistantRun({
          status: 'running',
          providerRequestStatus: {
            state: 'waiting',
            timestamp: new Date(startedAt).toISOString(),
          },
        }),
        nowMs: startedAt + 60_000,
      });

      expect(document.querySelector('.run-footer__notice')).not.toBeNull();
    });
  });

  describe('background commands', () => {
    // A call that handed its command off (`running`), or one whose shell
    // exited while a process it started still ran (`exited`).
    const commandBash = (data) =>
      toolChild(
        'bash',
        { command: 'npm run dev' },
        {
          id: 'bash-bg',
          status: 'success',
          timing: {
            started_at: '2026-09-04T12:00:00+00:00',
            completed_at: '2026-09-04T12:00:01+00:00',
            duration_ms: 1000,
          },
          result: {
            ok: true,
            error: null,
            data: {
              command_id: 'cmd_one',
              output: 'VITE ready in 830ms',
              ...data,
            },
            artifacts: [],
          },
        },
      );
    const handedOff = {
      status: 'running',
      next: 'The result arrives as a new message.',
    };
    const lingering = {
      status: 'exited',
      exit_code: 0,
      still_running: ['node (PID 4242)'],
    };
    const state = (status, stillRunning = false) => ({ status, stillRunning });

    it.each([
      [
        'keeps the row running and ticking while the command runs',
        handedOff,
        { backgroundCommandStatuses: { cmd_one: state('running') } },
        [true, 'running'],
        () => '30m 0s',
      ],
      [
        'follows a live end before a durable running',
        handedOff,
        {
          backgroundCommandStatuses: { cmd_one: state('running') },
          commandStatuses: { cmd_one: state('stopped') },
        },
        [false, 'cancelled'],
        () => t('chat.toolCancelled'),
      ],
      [
        'follows a durable end before a stale live running',
        handedOff,
        {
          backgroundCommandStatuses: { cmd_one: state('completed') },
          commandStatuses: { cmd_one: state('running') },
        },
        [false, null],
        () => '',
      ],
      [
        'shows a command the server no longer reports as ended',
        handedOff,
        { backgroundCommandStatuses: {}, commandStatuses: {} },
        [false, null],
        () => '',
      ],
      [
        'keeps a plain Tool row in a view that follows no commands',
        handedOff,
        {},
        [false, 'success'],
        () => '1.0s',
      ],
      [
        'shows the outcome of a call whose processes still run',
        lingering,
        { commandStatuses: { cmd_one: state('completed', true) } },
        [true, 'success'],
        () =>
          t('chat.commandWithProcesses', {
            outcome: t('chat.commandOutcomeWithCode', {
              status: t('chat.toolState.success'),
              code: 0,
            }),
            processes: t('chat.toolStillRunning'),
          }),
      ],
      [
        'settles a call once its processes ended, with its own duration',
        lingering,
        {
          backgroundCommandStatuses: { cmd_one: state('completed', true) },
          commandStatuses: { cmd_one: state('completed') },
        },
        [false, 'success'],
        () => '1.0s',
      ],
      [
        'settles a call by its own exit when nothing reports its command',
        { ...lingering, exit_code: 1 },
        { backgroundCommandStatuses: {}, commandStatuses: {} },
        [false, 'failed'],
        () => `${t('chat.toolFailed')} · 1.0s`,
      ],
    ])('%s', (_case, data, props, expectedState, time) => {
      run.mount({
        item: assistantRun({ items: [commandBash(data)] }),
        nowMs: Date.parse('2026-09-04T12:30:00Z'),
        ...props,
      });

      expect(rowState()).toEqual(expectedState);
      expect(
        document.querySelector('.tool-event-line .te-time')?.textContent ?? '',
      ).toBe(time());
      // The row keeps showing its own result; a handed-off command's final
      // one reaches the Agent as a new message.
      setDisclosureOpen('.tool-event');
      expect(detailRow('chat.toolResultLabel').textContent).toContain(
        'VITE ready in 830ms',
      );
    });
  });
});
