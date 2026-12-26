// @vitest-environment jsdom
import { describe, expect, it, onTestFinished, vi } from 'vitest';

import {
  detailRow,
  detailText,
  flushAsync,
  flushSync,
  follows,
  openDisclosures,
  setupChatTimelineSuite,
  stubClipboard,
  timelineSession,
} from './ChatTimeline.support.js';
// After the support module, which points `svelte/store` at its client build.
import { fromStore, writable } from 'svelte/store';
import { assistantRun, toolItem } from './timelineItems.support.js';
import { toolRowMedia } from '../../lib/chatToolDetails.js';
import { t } from '../../lib/i18n.js';
import {
  FLOATING_HOVER_CLOSE_DELAY_MS,
  INTENTIONAL_HOVER_SHOW_DELAY_MS,
} from '../../lib/tooltip.js';

function sessionWithTool(events) {
  const sessionState = timelineSession();
  sessionState.timelineItems = [assistantRun('run-tool', events)];
  return sessionState;
}

function summaryLine() {
  return document.querySelector('.tool-event-line');
}

function structuredDisplay({ primary = [], facts = [], ...display } = {}) {
  return { version: 1, hidden_argument_keys: [], primary, facts, ...display };
}

const noData = () => t('chat.toolNoData');

describe('ChatTimeline Tools', () => {
  const timeline = setupChatTimelineSuite();

  it.each(['normal', 'compact'])(
    'retains an open call when its program arrives and folds it in %s mode',
    (chatWorkingMode) => {
      const child = toolItem({
        id: 'programmatic-read',
        name: 'read',
        arguments: { path: 'notes.md' },
        programmatic: true,
        parentToolCallId: 'execute-code',
        result: { ok: true, data: { content: 'Nested contents' } },
      });
      const state = sessionWithTool([child]);
      const session = fromStore(writable(state));
      timeline.mount({
        get sessionState() {
          return session.current;
        },
        chatWorkingMode,
      });
      const nested = () => document.querySelector('.programmatic-tool');
      expect(nested().dataset.parentToolCallId).toBe('execute-code');
      openDisclosures('.programmatic-tool .tool-event');
      expect(nested().textContent).toContain('Nested contents');

      // The server resolves an early child to its parent's position. The
      // update keeps the child's ordinary disclosure and its full result.
      const parent = toolItem({ id: 'execute-code', name: 'execute_code' });
      session.current = {
        ...state,
        timelineItems: [assistantRun('run-tool', [parent, child])],
      };
      flushSync();
      // One program needs no additional Working disclosure around it.
      expect(document.querySelector('.working-block')).toBeNull();
      expect(nested()).toBeNull();
      expect(document.querySelector('.te-code-calls').textContent).toBe(
        t('chat.working.toolCallOne'),
      );
      openDisclosures('.tool-event');
      openDisclosures('.tool-code-calls');
      expect(
        [...document.querySelectorAll('.tool-event-line .te-fn')].map(
          (name) => name.textContent,
        ),
      ).toEqual(['execute_code', 'read']);
      expect(document.querySelectorAll('.programmatic-tool')).toHaveLength(1);
      expect(document.querySelectorAll('.msg.assistant')).toHaveLength(1);
      expect(nested().querySelector('.tool-event').open).toBe(true);
      expect(nested().textContent).toContain('Nested contents');
    },
  );

  it.each(['normal', 'compact'])(
    'folds calls between code and output without hiding failures in %s mode',
    (chatWorkingMode) => {
      const program = toolItem({
        id: 'program-row',
        toolCallId: 'program',
        name: 'code_mode',
        proxied: true,
        programmatic: true,
        parentToolCallId: 'proxy',
        result: { ok: true },
        display: structuredDisplay({
          details: [
            { type: 'text', label: 'input', text: 'print(report)' },
            { type: 'text', label: 'output', text: 'Report ready' },
          ],
        }),
      });
      const call = (id, status) =>
        toolItem({
          id,
          name: 'cron',
          parentToolCallId: 'program',
          programmatic: true,
          status,
          result: { ok: status === 'success' },
        });
      const sibling = toolItem({ id: 'sibling', name: 'bash' });
      timeline.render(
        sessionWithTool([
          program,
          call('first', 'success'),
          call('second', 'failed'),
          call('third', 'success'),
          sibling,
        ]),
        { chatWorkingMode },
      );
      if (chatWorkingMode === 'compact') {
        expect(
          document.querySelector('.working-block__count').textContent,
        ).toContain(t('chat.working.toolCallCount', { count: 2 }));
        expect(document.querySelector('.working-block__note')).toBeNull();
        document.querySelector('.working-block__summary').focus();
        flushSync();
        const tooltip = document.querySelector('#app-tooltip').textContent;
        expect(tooltip).toContain('code_mode, bash');
        expect(tooltip).not.toContain('cron');
        openDisclosures('.working-block');
      }
      const names = () =>
        Array.from(document.querySelectorAll('.te-fn'), (el) => el.textContent);
      expect(names()).toEqual(['code_mode', 'bash']);
      const label = document.querySelector('.te-code-calls').textContent;
      expect(label).toContain(t('chat.working.toolCallCount', { count: 3 }));
      expect(label).toContain(t('chat.working.failedCount', { count: 1 }));
      openDisclosures('.tool-event:first-of-type');
      const list = document.querySelector('.tool-code-calls');
      expect(list.open).toBe(false);
      expect(names()).toEqual(['code_mode', 'bash']);
      expect(follows(detailRow('chat.toolDetailLabel.input'), list)).toBe(true);
      expect(follows(list, detailRow('chat.toolDetailLabel.output'))).toBe(
        true,
      );
      openDisclosures('.tool-code-calls');
      expect(names()).toEqual(['code_mode', 'cron', 'cron', 'cron', 'bash']);
      expect(list.querySelector('.te-time.failed')).not.toBeNull();
    },
  );

  it('shows a proxied call as a plain row of its target', () => {
    timeline.render(
      sessionWithTool([
        toolItem({
          id: 'proxied-read',
          name: 'read',
          arguments: { path: 'notes.md' },
          programmatic: true,
          proxied: true,
          parentToolCallId: 'proxy',
          result: { ok: true, data: { content: 'Nested contents' } },
        }),
      ]),
    );
    expect(document.querySelector('.tool-event')).not.toBeNull();
    expect(document.querySelector('.programmatic-tool')).toBeNull();
  });

  describe('summary line', () => {
    // Each case: Tool name, arguments, started payload, and the texts the
    // summary line `shows` and `hides`; `args` checks the Args detail.
    it.each([
      [
        'a read path',
        'read',
        { path: 'MEMORY.md' },
        {},
        { shows: ['MEMORY.md'], hides: ['{'] },
      ],
      [
        'an edit path without its replacement strings',
        'edit',
        { old_string: 'before', new_string: 'after', path: 'notes/plan.md' },
        {},
        { shows: ['notes/plan.md'], hides: ['before', 'old_string', '{'] },
      ],
      [
        'a write path without its content',
        'write',
        { content: 'draft content', path: 'drafts/output.md' },
        {},
        { shows: ['drafts/output.md'], hides: ['content'] },
      ],
      [
        'a bash command and ignores an unsupported description',
        'bash',
        { command: 'git status', description: 'checking repo status' },
        {},
        {
          shows: ['git status'],
          hides: ['checking repo status'],
          args: { hides: ['description'] },
        },
      ],
      [
        'the backend display summary instead of the command',
        'bash',
        { command: 'git status' },
        {
          display: {
            summary: 'checking repo status',
            hidden_argument_keys: [],
          },
        },
        {
          shows: ['checking repo status'],
          hides: ['git status'],
          args: { shows: ['git status'] },
        },
      ],
      [
        'the per-Tool argument after an empty backend summary',
        'read',
        { path: 'config.yaml' },
        { display: { summary: '   ', hidden_argument_keys: [] } },
        { shows: ['config.yaml'], hides: ['{'] },
      ],

      [
        'no empty object arguments',
        'status',
        {},
        { display: { summary: '', hidden_argument_keys: [] } },
        { hides: ['{'] },
      ],
      [
        'a glob pattern without its path or description',
        'glob',
        { pattern: '**/*.md', path: 'docs', description: 'model glob label' },
        {},
        { shows: ['**/*.md'], hides: ['model glob label', 'docs'] },
      ],
      [
        'a grep pattern with its path',
        'grep',
        { pattern: 'TODO', path: 'src', description: 'model grep label' },
        {},
        { shows: ['TODO · src'], hides: ['model grep label'] },
      ],
      [
        'no argument summary for an unknown Tool',
        'compute',
        { target: 'build', count: 5, active: true },
        {},
        {
          hides: ['build', 'count'],
          args: { shows: ['target: build', 'count: 5'] },
        },
      ],
    ])(
      'shows %s',
      (
        _case,
        name,
        args,
        payload,
        { shows = [], hides = [], args: detail },
      ) => {
        timeline.render(
          sessionWithTool([
            toolItem({ id: 'call', name: name, arguments: args, ...payload }),
          ]),
        );

        const line = summaryLine();
        expect(line.querySelector('.te-fn').textContent).toBe(name);
        const lineText = line.textContent;
        for (const text of shows) expect(lineText).toContain(text);
        for (const text of hides) expect(lineText).not.toContain(text);
        if (detail) openDisclosures('.tool-event');
        const argsText = detailText('chat.toolArgs');
        for (const text of detail?.shows ?? [])
          expect(argsText).toContain(text);
        for (const text of detail?.hides ?? []) {
          expect(argsText).not.toContain(text);
        }
      },
    );

    it('keeps long bash command truncation separate from timing', () => {
      const command =
        'powershell -Command "Get-Item C:\\Users\\Viro\\.vbot\\workspace-main\\todo-v2\\* | Select-Object FullName,Length,LastWriteTime"';
      timeline.render(
        sessionWithTool([
          toolItem({
            id: 'call-long',
            name: 'bash',
            arguments: { command },
            result: { ok: true, data: { content: 'listed files' } },
            ...{ timing: { duration_ms: 1234 } },
          }),
        ]),
      );

      const argumentValue = summaryLine().querySelector('.te-arg-value');
      expect(argumentValue.textContent).toBe(`${command.slice(0, 63)}…`);
      expect(summaryLine().querySelector('.te-arg-mark')).toBeNull();
      expect(summaryLine().querySelector('.te-time').textContent).toContain(
        '1.2s',
      );
    });
  });

  describe('details', () => {
    it.each([
      [
        'a plain object as fields',
        { path: 'file.txt', count: 3 },
        'path: file.txt\ncount: 3',
      ],
      [
        'scalar values without String wrappers',
        {
          stringFalse: 'false',
          booleanFalse: false,
          stringNumber: '3',
          number: 3,
        },
        'stringFalse: false\nbooleanFalse: false\nstringNumber: 3\nnumber: 3',
      ],
      ['a plain string as-is', 'just a string', 'just a string'],
      ['an array as one value per line', [1, 2, 3], '- 1\n- 2\n- 3'],
      ['missing arguments as no data', undefined, null],
      ['an empty object as no data', {}, null],
    ])('renders Args %s', (_case, args, expected) => {
      timeline.render(
        sessionWithTool([
          toolItem({ id: 'call', name: 'probe', arguments: args }),
        ]),
      );
      openDisclosures('.tool-event');

      expect(detailText('chat.toolArgs')).toBe(expected ?? noData());
    });

    it.each([
      ['a missing Result as no data', 'probe', null, null],
      [
        'payload data as fields without internal artifacts',
        'probe',
        {
          ok: true,
          data: { content: 'hello', lines: 2 },
          artifacts: { stdout_path: '/tmp/internal.json' },
        },
        'content: hello\nlines: 2',
      ],
      [
        'content-only read data directly',
        'read',
        { ok: true, data: { content: 'file content here' } },
        'file content here',
      ],
      [
        'persisted read data without its path',
        'read',
        { ok: true, data: { path: 'MEMORY.md', content: 'persisted content' } },
        'persisted content',
      ],
      [
        'multi-line glob content directly',
        'glob',
        { ok: true, data: { content: 'README.md\nplans/current.md' } },
        'README.md\nplans/current.md',
      ],
      [
        'an error field',
        'probe',
        { error: 'something went wrong' },
        'something went wrong',
      ],
    ])('renders the Result of %s', (_case, name, result, expected) => {
      timeline.render(
        sessionWithTool([
          toolItem({ id: 'call', name: name, arguments: {}, result: result }),
        ]),
      );

      openDisclosures('.tool-event');
      expect(detailText('chat.toolResultLabel')).toBe(expected ?? noData());
    });

    it('marks a failed Result envelope as an error', () => {
      timeline.render(
        sessionWithTool([
          toolItem({
            id: 'call-grep',
            name: 'grep',
            arguments: { pattern: 'TODO', path: 'src' },
            status: 'failed',
            result: {
              ok: false,
              error: {
                code: 'invalid_regex',
                message: 'Invalid regular expression',
              },
            },
          }),
        ]),
      );

      const status = summaryLine().querySelector('.te-time.failed');
      expect(status.textContent).toContain(t('chat.toolFailed'));
      openDisclosures('.tool-event');
      const resultCode = document.querySelector('.teb-code.error');
      expect(resultCode.textContent).toContain('invalid_regex');
      expect(resultCode.textContent).toContain('Invalid regular expression');
    });

    it.each([
      ['bash', 'stopped', 'cancelled'],
      ['code_mode', 'stopped', 'cancelled'],
      ['code_mode', 'failed', 'failed'],
      ['code_mode', 'timed_out', 'failed'],
      ['execute_code', 'stopped', 'cancelled'],
      ['execute_code', 'timed_out', 'failed'],
      ['terminal', 'stopped', null],
    ])(
      'shows the outcome of a standalone %s event with status %s',
      (name, status, outcome) => {
        const sessionState = timelineSession();
        sessionState.timelineItems = [
          {
            id: 'standalone',
            type: 'event',
            event: {
              type: 'tool_call_result',
              payload: {
                tool_call: { id: 'call', name },
                result: { ok: true, data: { status } },
              },
            },
          },
        ];
        timeline.render(sessionState);
        expect(
          summaryLine().querySelector('.te-time')?.dataset.status ?? null,
        ).toBe(outcome);
      },
    );

    it("shows a Tool's detail blocks and keeps its raw call behind a disclosure", () => {
      const display = structuredDisplay({
        hidden_argument_keys: ['patch'],
        details: [
          {
            type: 'file_changes',
            files: [
              {
                path: 'src/app.py',
                change: 'updated',
                added: 1,
                removed: 1,
                hunks: [
                  {
                    old_start: 4,
                    new_start: 4,
                    lines: [' a', '-b', '+B', ' c'],
                  },
                  { old_start: 20, new_start: 20, lines: ['+tail'] },
                ],
                omitted_lines: 7,
              },
              {
                path: 'logo.png',
                change: 'moved',
                destination: 'img/logo.png',
                added: 0,
                removed: 0,
                hunks: [],
                binary: true,
              },
            ],
          },
          {
            type: 'notice',
            level: 'warning',
            text: 'Syntax error at line 5.',
            subject: 'src/app.py',
          },
          { type: 'notice', level: 'error', text: 'Text not found.' },
          { type: 'notice', level: 'unknown', text: 'Dropped.' },
        ],
      });
      timeline.render(
        sessionWithTool([
          toolItem({
            id: 'call',
            name: 'apply_patch',
            arguments: { patch: '*** Begin Patch', description: 'Fix typo' },
            result: {
              ok: true,
              error: null,
              data: { content: 'Updated.', applied: 1 },
              artifacts: [],
            },
            ...{ display },
          }),
        ]),
      );

      openDisclosures('.tool-event');
      const files =
        detailRow('chat.toolChanges').querySelectorAll('.tool-diff-file');
      expect(files[0].querySelector('.tool-diff-file__path').textContent).toBe(
        'src/app.py',
      );
      const rows = Array.from(
        files[0].querySelectorAll('.tool-diff-line'),
        (row) => [
          row.className.replace('tool-diff-line tool-diff-line--', ''),
          row.querySelector('.tool-diff-line__number').textContent,
          row.querySelector('.tool-diff-line__text').textContent,
        ],
      );
      expect(rows).toEqual([
        ['context', '4', 'a'],
        ['removed', '5', 'b'],
        ['added', '5', 'B'],
        ['context', '6', 'c'],
        ['gap', '', '⋯'],
        ['added', '20', 'tail'],
      ]);
      expect(files[0].textContent).toContain(
        t('chat.fileChange.omitted', { count: 7 }),
      );
      expect(files[1].textContent).toContain('logo.png → img/logo.png');
      expect(files[1].textContent).toContain(t('chat.fileChange.binary'));
      expect(
        Array.from(document.querySelectorAll('.tool-notice'), (notice) => [
          notice.className.replace(/.*tool-notice--/, ''),
          notice.textContent.replace(/\s+/g, ' ').trim(),
        ]),
      ).toEqual([
        [
          'warning',
          `${t('chat.toolNotice.warning')} src/app.py Syntax error at line 5.`,
        ],
        ['error', `${t('chat.toolNotice.error')} Text not found.`],
      ]);

      const rawCall = document.querySelector('.tool-raw-call');
      expect(rawCall.open).toBe(false);
      expect(rawCall.querySelector('summary').textContent.trim()).toBe(
        t('chat.toolRawCall'),
      );
      expect(rawCall.querySelector('.tool-raw-call__body')).toBeNull();
      openDisclosures('.tool-raw-call');
      // The raw call keeps every argument and result field.
      expect(detailText('chat.toolArgs')).toBe(
        'patch: *** Begin Patch\ndescription: Fix typo',
      );
      expect(detailText('chat.toolResultLabel')).toBe(
        'content: Updated.\napplied: 1',
      );
      expect(rawCall.contains(detailRow('chat.toolResultLabel'))).toBe(true);
    });

    // A row carries previews of a long call; the whole call loads once a
    // section that shows it opens, behind the raw disclosure or directly. A
    // failed read shows its error and waits until the section opens again.
    it.each([
      ['detail blocks', true],
      ['no detail blocks', false],
    ])(
      'loads a previewed call when it is first shown, with %s',
      async (_case, withBlocks) => {
        const output = 'line\n'.repeat(3);
        const loadToolCall = vi.fn(async () => ({
          arguments: { command: 'cat big.log' },
          result: { ok: true, error: null, data: { output: 'whole' } },
        }));
        loadToolCall.mockRejectedValueOnce(new Error('read failed'));
        const callSection = withBlocks ? '.tool-raw-call' : '.tool-event';
        timeline.render(
          sessionWithTool([
            toolItem({
              id: 'call',
              name: withBlocks ? 'bash' : 'custom_tool',
              arguments: { command: 'cat big.log' },
              result: { ok: true, error: null, data: { output: 'who…' } },
              rawTruncated: true,
              display: withBlocks
                ? structuredDisplay({
                    details: [
                      {
                        type: 'text',
                        label: 'output',
                        text: output,
                        truncated: true,
                      },
                    ],
                  })
                : null,
            }),
          ]),
          { onLoadToolCall: loadToolCall },
        );

        openDisclosures('.tool-event');
        if (withBlocks) {
          expect(document.body.textContent).toContain(
            t('chat.toolDetailTruncated'),
          );
          expect(loadToolCall).not.toHaveBeenCalled();
          openDisclosures('.tool-raw-call');
        }
        expect(loadToolCall).toHaveBeenCalledWith({
          runId: 'run-tool',
          toolId: 'call',
        });
        expect(document.body.textContent).toContain(t('chat.toolRawLoading'));
        await flushAsync();
        expect(document.body.textContent).toContain(
          t('chat.toolRawUnavailable', { error: 'read failed' }),
        );
        expect(loadToolCall).toHaveBeenCalledTimes(1);

        const section = document.querySelector(callSection);
        section.open = false;
        section.dispatchEvent(new Event('toggle'));
        flushSync();
        openDisclosures(callSection);
        expect(loadToolCall).toHaveBeenCalledTimes(2);
        await flushAsync();
        expect(detailText('chat.toolResultLabel')).toContain('whole');
        expect(loadToolCall).toHaveBeenCalledTimes(2);
      },
    );

    it('lists the matches of a results block with their local time', () => {
      const display = structuredDisplay({
        details: [
          {
            type: 'results',
            items: [
              {
                title: 'Release planning',
                meta: 'User',
                time: '2026-09-30T12:00:00Z',
                text: 'Ship on Monday.',
              },
              { title: '' },
              { title: 'Untitled conversation' },
              {
                title: 'Example Domain',
                url: 'https://example.com/',
                meta: 'example.com',
              },
              { title: 'Not a link', url: 'javascript:alert(1)' },
            ],
          },
          { type: 'results', items: [{ meta: 'no title' }] },
        ],
      });
      timeline.render(
        sessionWithTool([
          toolItem({
            id: 'call',
            name: 'session_search',
            arguments: { query: 'ship' },
            result: '{"ok": true}',
            ...{ display },
          }),
        ]),
      );

      openDisclosures('.tool-event');
      const lists = document.querySelectorAll('.tool-results');
      expect(lists).toHaveLength(1);
      const items = Array.from(
        lists[0].querySelectorAll('.tool-results__item'),
        (item) => item.textContent.replace(/\s+/g, ' ').trim(),
      );
      expect(items).toHaveLength(4);
      expect(items[0]).toContain('Release planning User');
      expect(items[0]).toContain('Ship on Monday.');
      expect(lists[0].querySelector('time')?.getAttribute('datetime')).toBe(
        '2026-09-30T12:00:00Z',
      );
      expect(items[1]).toBe('Untitled conversation');
      // Only a web address turns the title into a link that opens elsewhere.
      const links = lists[0].querySelectorAll('a.tool-results__title');
      expect(Array.from(links, (link) => link.getAttribute('href'))).toEqual([
        'https://example.com/',
      ]);
      expect(links[0].getAttribute('target')).toBe('_blank');
      expect(items[3]).toBe('Not a link');
    });

    it.each(['user', 'project'])(
      'shows changed %s Memory entries with their scope and revision',
      (scope) => {
        const display = structuredDisplay({
          details: [
            {
              type: 'memory_changes',
              scope,
              revision: 12,
              changes: [
                {
                  op: 'replaced',
                  previous: 'Works in UTC+2.',
                  text: 'Works in UTC+1.',
                },
                { op: 'added', text: 'Prefers German.' },
                { op: 'replaced', text: 'No previous text.' },
              ],
            },
            { type: 'memory_changes', scope: 'other', changes: [] },
          ],
        });
        timeline.render(
          sessionWithTool([
            toolItem({
              id: 'call',
              name: 'memory',
              arguments: { action: 'replace' },
              result: '{"ok": true}',
              ...{ display },
            }),
          ]),
        );

        openDisclosures('.tool-event');
        const sections = document.querySelectorAll('.tool-memory');
        expect(sections).toHaveLength(1);
        expect(sections[0].querySelector('.teb-label').textContent).toBe(
          scope === 'project'
            ? t('chat.memoryScope.project')
            : t('chat.memoryScope.user'),
        );
        expect(
          sections[0].querySelector('.tool-memory__revision').textContent,
        ).toBe(t('chat.memoryRevision', { revision: 12 }));
        expect(
          Array.from(
            sections[0].querySelectorAll('.tool-memory__change'),
            (row) => [
              row.className.replace(/.*tool-memory__change--/, ''),
              row.querySelector('.tool-memory__text').textContent,
            ],
          ),
        ).toEqual([
          ['removed', 'Works in UTC+2.'],
          ['added', 'Works in UTC+1.'],
          ['added', 'Prefers German.'],
        ]);
      },
    );

    it('shows a plan as a checklist of its well-formed steps', () => {
      const display = structuredDisplay({
        details: [
          {
            type: 'plan',
            steps: [
              { step: 'Read the code', status: 'completed' },
              { step: 'Fix the bug', status: 'in_progress' },
              { step: 'No status' },
              { step: 'Run the tests', status: 'pending' },
            ],
          },
        ],
      });
      timeline.render(
        sessionWithTool([
          toolItem({
            id: 'call',
            name: 'update_plan',
            arguments: { plan: [] },
            result: '{"ok": true}',
            ...{ display },
          }),
        ]),
      );

      openDisclosures('.tool-event');
      const plans = document.querySelectorAll('.tool-plan');
      expect(plans).toHaveLength(1);
      expect(
        Array.from(plans[0].querySelectorAll('.plan-steps__step'), (row) => [
          row.querySelector('.plan-steps__marker').getAttribute('aria-label'),
          row.querySelector('.plan-steps__text').textContent,
        ]),
      ).toEqual([
        [t('chat.plan.status.completed'), 'Read the code'],
        [t('chat.plan.status.in_progress'), 'Fix the bug'],
        [t('chat.plan.status.pending'), 'Run the tests'],
      ]);
    });

    it('starts a long command at two lines and opens it on request', () => {
      // jsdom has no layout: with the 20 px fallback line, 60 px of command
      // exceed two lines and 20 px of output do not matter.
      const scrollHeight = vi
        .spyOn(HTMLElement.prototype, 'scrollHeight', 'get')
        .mockImplementation(function height() {
          return this.textContent.startsWith('npm') ? 60 : 20;
        });
      try {
        timeline.render(
          sessionWithTool([
            toolItem({
              id: 'call',
              name: 'bash',
              arguments: {
                command: 'npm run build &&\nnpm test &&\nnpm run lint',
              },
              result: { ok: true, data: { output: 'done' } },
              display: structuredDisplay({
                details: [
                  {
                    type: 'text',
                    label: 'command',
                    text: 'npm run build &&\nnpm test &&\nnpm run lint',
                  },
                  { type: 'text', label: 'output', text: 'done' },
                ],
              }),
            }),
          ]),
        );
        openDisclosures('.tool-event');

        const command = detailRow('chat.toolDetailLabel.command');
        const text = command.querySelector('.teb-text');
        const toggle = command.querySelector('.teb-clamp-toggle');
        expect([...command.querySelectorAll('button')]).toEqual([
          command.querySelector('.tool-detail-copy'),
          toggle,
        ]);
        expect(text.classList.contains('teb-text--clamped')).toBe(true);
        expect(toggle.textContent.trim()).toBe('');
        expect(toggle.getAttribute('aria-label')).toBe(t('chat.expandCommand'));
        expect(toggle.getAttribute('aria-expanded')).toBe('false');
        expect(
          detailRow('chat.toolDetailLabel.output').querySelector(
            '.teb-clamp-toggle',
          ),
        ).toBeNull();
        // The row shows its Tool category, and the command and its output
        // read as one block.
        expect(
          document.querySelector('.tool-event-line .te-icon').dataset.category,
        ).toBe('run');
        expect(command.classList.contains('teb-section--command')).toBe(true);
        expect(
          detailRow('chat.toolDetailLabel.output').classList.contains(
            'teb-section--joined',
          ),
        ).toBe(true);

        toggle.click();
        flushSync();

        expect(text.classList.contains('teb-text--clamped')).toBe(false);
        expect(toggle.getAttribute('aria-label')).toBe(
          t('chat.collapseCommand'),
        );
        expect(toggle.getAttribute('aria-expanded')).toBe('true');

        toggle.click();
        flushSync();
        expect(text.classList.contains('teb-text--clamped')).toBe(true);
      } finally {
        scrollHeight.mockRestore();
      }
    });

    it('shows text blocks as given or read from the call, as literal text', () => {
      const display = structuredDisplay({
        details: [
          { type: 'text', label: 'command', text: 'npm test' },
          {
            type: 'text',
            label: 'output',
            source: { from: 'result', path: ['data', 'output'] },
          },
          {
            type: 'text',
            label: 'query',
            source: { from: 'arguments', path: ['missing'] },
          },
          { type: 'text', label: 'results', text: 'a.py:1:needle' },
          { type: 'text', label: 'page', text: '# Example Domain' },
          { type: 'text', label: 'input', text: 'y <enter>' },
          { type: 'text', label: 'scrollback', text: 'line-0' },
          { type: 'text', label: 'screen', text: 'ready> ' },
          { type: 'text', label: 'task', text: 'Check links' },
          { type: 'text', label: 'content', text: '# Debugging' },
          { type: 'text', label: 'response', text: 'All links work.' },
        ],
      });
      timeline.render(
        sessionWithTool([
          toolItem({
            id: 'call',
            name: 'bash',
            arguments: { command: 'npm test' },
            result: JSON.stringify({
              ok: true,
              data: { output: '{"passed": 3}' },
            }),
            ...{ display },
          }),
        ]),
      );

      openDisclosures('.tool-event');
      expect(detailText('chat.toolDetailLabel.command')).toBe('npm test');
      expect(
        detailRow('chat.toolDetailLabel.command').querySelector(
          '.teb-clamp-toggle',
        ),
      ).toBeNull();
      expect(detailText('chat.toolDetailLabel.output')).toBe('{"passed": 3}');
      expect(detailRow('chat.toolDetailLabel.query')).toBeNull();
      expect(detailText('chat.toolDetailLabel.results')).toBe('a.py:1:needle');
      expect(detailText('chat.toolDetailLabel.page')).toBe('# Example Domain');
      expect(detailText('chat.toolDetailLabel.input')).toBe('y <enter>');
      expect(detailText('chat.toolDetailLabel.scrollback')).toBe('line-0');
      expect(detailText('chat.toolDetailLabel.screen')).toBe('ready> ');
      expect(detailText('chat.toolDetailLabel.task')).toBe('Check links');
      expect(detailText('chat.toolDetailLabel.content')).toBe('# Debugging');
      expect(detailText('chat.toolDetailLabel.response')).toBe(
        'All links work.',
      );
      expect(document.querySelector('.tool-raw-call')).not.toBeNull();
    });

    it.each([
      [
        'write content',
        'write',
        (large) => ({ content: large, path: 'todo-app/style.css' }),
        { shows: ['path: todo-app/style.css'], hides: ['content'] },
      ],
      [
        'write content without a path',
        'write',
        (large) => JSON.stringify({ content: large }),
        { shows: [noData()], hides: ['content'] },
      ],
      [
        'edit replacement strings',
        'edit',
        (large) => ({
          new_string: `new ${large}`,
          old_string: `old ${large}`,
          path: 'todo-app/app.js',
          replace_all: true,
        }),
        {
          shows: ['path: todo-app/app.js', 'replace_all: true'],
          hides: ['old_string', 'new_string'],
        },
      ],
    ])('omits large %s from the Tool row', (_case, name, createArgs, args) => {
      const large = '<main>large generated document</main>\n'.repeat(2000);
      timeline.render(
        sessionWithTool([
          toolItem({ id: 'call', name: name, arguments: createArgs(large) }),
        ]),
      );

      openDisclosures('.tool-event');
      const argsText = detailText('chat.toolArgs');
      for (const text of args.shows) expect(argsText).toContain(text);
      for (const text of args.hides) expect(argsText).not.toContain(text);
      expect(summaryLine().textContent).not.toContain('<main>');
      expect(document.body.textContent).not.toContain('large generated');
    });
  });

  describe('structured display', () => {
    const describedGrep = (facts) =>
      structuredDisplay({
        summary: 'search for all version variables',
        primary: [
          {
            kind: 'description',
            value: 'search for all version variables',
            full_value: 'search for all version variables',
            truncate: 'end',
            tooltip: 'truncated',
            max_characters: 64,
            quote: true,
          },
        ],
        facts,
      });

    it('renders structured values without JSON punctuation', () => {
      timeline.render(
        sessionWithTool([
          toolItem({
            id: 'call-grep',
            name: 'grep',
            arguments: { pattern: 'VERSION_[A-Z_]+', path: 'src' },
            ...{ display: describedGrep([]) },
            result: { ok: true, data: { content: 'src/version.py:1' } },
            ...{
              display: describedGrep([
                { kind: 'count', value: 10, unit: 'matches', at_least: false },
              ]),
            },
          }),
        ]),
      );

      const line = summaryLine();
      expect(line.querySelector('.te-primary-value').textContent).toBe(
        'search for all version variables',
      );
      expect(line.querySelector('.te-arg-mark, .te-primary-quote')).toBeNull();
      expect(line.querySelector('.te-fact').textContent).toBe(
        t('chat.toolFact.matches', { count: 10 }),
      );
      expect(line.textContent).not.toContain('VERSION_[A-Z_]+');
      expect(line.textContent).not.toContain('src');
    });

    it.each([
      [
        'an explicit read line range as a neutral fact',
        [{ kind: 'line_range', start: 170, end: 280 }],
        [
          [
            t('chat.toolFact.lines', {
              start: 170,
              end: 280,
            }),
            null,
          ],
        ],
      ],
      [
        'edit line changes with semantic colors',
        [
          { kind: 'line_change', change: 'added', value: 3 },
          { kind: 'line_change', change: 'removed', value: 2 },
        ],
        [
          ['+3', 'added'],
          ['-2', 'removed'],
        ],
      ],
    ])('renders %s', (_case, facts, expected) => {
      timeline.render(
        sessionWithTool([
          toolItem({
            id: 'call',
            name: 'read',
            arguments: { path: 'notes.txt' },
            ...{ display: structuredDisplay({ summary: 'notes.txt', facts }) },
          }),
        ]),
      );

      expect(
        Array.from(summaryLine().querySelectorAll('.te-fact')).map((fact) => [
          fact.textContent,
          ['added', 'removed'].find((variant) =>
            fact.classList.contains(`te-fact--${variant}`),
          ) ?? null,
        ]),
      ).toEqual(expected);
    });

    it('loads the final structured presentation snapshot from History', () => {
      const sessionState = timelineSession();
      sessionState.timelineItems = [
        assistantRun(
          'history',
          [
            toolItem({
              id: 'call-grep',
              name: 'grep',
              arguments: { pattern: 'VERSION', path: 'src' },
              result: { ok: true, data: { content: 'src/a.py:1' } },
              display: structuredDisplay({
                summary: 'version variables',
                primary: [
                  {
                    kind: 'description',
                    value: 'version variables',
                    full_value: 'version variables',
                    truncate: 'end',
                    max_characters: 64,
                    quote: true,
                  },
                ],
                facts: [
                  { kind: 'count', value: 3, unit: 'matches', at_least: true },
                ],
              }),
            }),
            toolItem({
              id: 'call-write',
              name: 'write',
              arguments: { path: 'new.txt', content: 'one\ntwo\n' },
              result: { ok: true, data: { message: 'written' } },
              display: structuredDisplay({
                summary: 'new.txt',
                hidden_argument_keys: ['content'],
                facts: [
                  { kind: 'line_change', change: 'added', value: 2 },
                  { kind: 'line_change', change: 'removed', value: 0 },
                ],
              }),
            }),
          ],
          { source: 'history', status: 'completed' },
        ),
      ];
      timeline.render(sessionState);

      const [grepLine, writeLine] =
        document.querySelectorAll('.tool-event-line');
      expect(grepLine.textContent).toContain('version variables');
      expect(grepLine.textContent).toContain('3+ matches');
      expect(grepLine.textContent).not.toContain('VERSION');
      expect(writeLine.querySelector('.te-fact--added').textContent).toBe('+2');
      expect(writeLine.querySelector('.te-fact--removed').textContent).toBe(
        '-0',
      );
    });

    it.each(['run row', 'standalone event'])(
      'copies the complete shell command from a %s with a shortened display',
      async (source) => {
        const words = ['program', ...Array(18).fill('x'.repeat(950))];
        const command = words.join(' ');
        const writeText = stubClipboard();
        const loadToolCall = vi
          .fn()
          .mockResolvedValue({ shell_command: command });
        const display = structuredDisplay({
          primary: [
            {
              kind: 'description',
              value: 'Run program',
              detail_kind: 'command',
              detail: command.slice(0, 8191) + '…',
              copyable: true,
            },
          ],
          details: [
            {
              type: 'text',
              label: 'command',
              text: command.slice(0, 16383) + '…',
              truncated: true,
            },
          ],
        });
        const call = { id: 'call-shell', name: 'bash' };
        const state = sessionWithTool([
          toolItem({ ...call, arguments: { argv: words }, display }),
        ]);
        if (source === 'standalone event') {
          state.timelineItems = [
            {
              type: 'event',
              id: 'standalone',
              event: {
                type: 'tool_call_started',
                payload: {
                  tool_call: { ...call, arguments: { command } },
                  display,
                },
              },
            },
          ];
        }
        timeline.render(state, { onLoadToolCall: loadToolCall });
        expect(loadToolCall).not.toHaveBeenCalled();
        document.querySelector('.te-primary-value').focus();
        await flushAsync();
        if (source === 'run row') {
          expect(loadToolCall).toHaveBeenCalledWith({
            runId: 'run-tool',
            toolId: 'call-shell',
          });
        } else {
          expect(loadToolCall).not.toHaveBeenCalled();
        }
        document.querySelector('.copyable-value-card button').click();
        await flushAsync();
        expect(writeText).toHaveBeenCalledWith(command);
      },
    );

    it('compacts a structured read path and exposes a delayed-hover/focus/touch copy card', async () => {
      vi.useFakeTimers();
      const writeText = stubClipboard();
      const fullPath =
        'C:/Development/projects/vBot/webui/src/components/chat/ChatAssistantRun.svelte';
      timeline.render(
        sessionWithTool([
          toolItem({
            id: 'call-read',
            name: 'read',
            arguments: { path: fullPath },
            ...{
              display: structuredDisplay({
                summary: fullPath,
                primary: [
                  {
                    kind: 'path',
                    value: fullPath,
                    full_value: fullPath,
                    truncate: 'start',
                    tooltip: 'always',
                    max_characters: 64,
                    copyable: true,
                  },
                ],
              }),
            },
          }),
        ]),
      );

      const value = document.querySelector('.te-primary-value');
      expect(value.textContent).toBe(
        '…/components/chat/ChatAssistantRun.svelte',
      );
      expect(value.getAttribute('tabindex')).toBe('0');
      expect(value.hasAttribute('title')).toBe(false);
      const card = document.querySelector('.copyable-value-card');
      value.dispatchEvent(new Event('pointerenter'));
      await vi.advanceTimersByTimeAsync(INTENTIONAL_HOVER_SHOW_DELAY_MS - 1);
      expect(card.dataset.floatingOpen).toBe('false');
      await vi.advanceTimersByTimeAsync(1);
      expect(card.dataset.floatingOpen).toBe('true');

      value.dispatchEvent(new Event('pointerleave'));
      await vi.advanceTimersByTimeAsync(FLOATING_HOVER_CLOSE_DELAY_MS);
      expect(card.dataset.floatingOpen).toBe('false');

      value.focus();
      expect(card.dataset.floatingOpen).toBe('true');
      expect(card.textContent).toContain(fullPath);
      const copyButton = card.querySelector('button');
      expect(copyButton.getAttribute('aria-label')).toBe(t('chat.copyPath'));
      copyButton.click();
      await Promise.resolve();
      expect(writeText).toHaveBeenCalledWith(fullPath);

      value.blur();
      await vi.advanceTimersByTimeAsync(FLOATING_HOVER_CLOSE_DELAY_MS);
      const touch = () => {
        const event = new Event('pointerdown', { bubbles: true });
        Object.defineProperty(event, 'pointerType', { value: 'touch' });
        value.dispatchEvent(event);
      };
      touch();
      expect(card.dataset.floatingOpen).toBe('true');
      touch();
      expect(card.dataset.floatingOpen).toBe('false');
    });
  });

  describe('media', () => {
    it('opens a mixed gallery from the closed row, with results before sources', () => {
      const display = structuredDisplay({
        details: [],
        media: [
          {
            url: '/api/files/frame.token',
            filename: 'frame.png',
            kind: 'image',
            role: 'source',
          },
          { url: '/api/files/clip.token', filename: 'clip.mp4', kind: 'video' },
          { url: '/api/files/cat.token', filename: 'cat.png', kind: 'image' },
          {
            url: 'https://example.com/x.png',
            filename: 'remote.png',
            kind: 'image',
          },
          {
            url: '/api/files/doc.token',
            filename: 'doc.pdf',
            kind: 'document',
          },
        ],
      });
      const result = {
        ok: true,
        data: {},
        artifacts: [
          {
            kind: 'read_media',
            attachment_id: 'att_0123456789ab',
            filename: 'song.mp3',
            media_type: 'audio/mpeg',
          },
        ],
      };
      // jsdom has no media playback.
      const playback = ['pause', 'load'].map((method) =>
        vi
          .spyOn(HTMLMediaElement.prototype, method)
          .mockImplementation(() => {}),
      );
      onTestFinished(() => playback.forEach((spy) => spy.mockRestore()));
      timeline.render(
        sessionWithTool([
          toolItem({
            id: 'call',
            name: 'generate_video',
            arguments: { prompt: 'a cat' },
            result,
            display,
          }),
        ]),
      );

      const preview = document.querySelector('.tool-media-preview');
      const row = preview.closest('details');
      expect(row.open).toBe(false);
      expect(preview.getAttribute('href')).toBe('/api/files/clip.token');
      const previews = [...row.querySelectorAll('summary .tool-media-preview')];
      expect(previews.map((link) => link.getAttribute('href'))).toEqual([
        '/api/files/clip.token',
        '/api/files/cat.token',
        '/api/attachments/att_0123456789ab',
      ]);
      const more = row.querySelector('.tool-media-more');
      expect(more.textContent.trim()).toBe('+1');
      expect(row.querySelector('video[controls], .audio-player')).toBeNull();
      preview.focus();
      preview.click();
      flushSync();
      const viewer = document.querySelector('[role="dialog"]');
      const next = viewer.querySelector(`[aria-label="${t('common.next')}"]`);
      const current = () =>
        viewer.querySelector('.media-lightbox__caption a').getAttribute('href');
      expect(row.open).toBe(false);
      const video = viewer.querySelector('video[controls]');
      expect(video.getAttribute('src')).toBe('/api/files/clip.token');
      next.click();
      flushSync();
      expect(current()).toBe('/api/files/cat.token');
      expect(viewer.querySelector('video')).toBeNull();
      expect(video.hasAttribute('src')).toBe(false);
      for (const method of playback)
        expect(method.mock.instances).toContain(video);
      const cat = viewer.querySelector('img');
      next.click();
      flushSync();
      expect(current()).toBe('/api/attachments/att_0123456789ab');
      expect(viewer.querySelector('.audio-player')).toBeTruthy();
      next.click();
      flushSync();
      expect(current()).toBe('/api/files/frame.token');
      // A delayed error from the previous image must leave this one alone.
      cat.dispatchEvent(new Event('error'));
      flushSync();
      expect(viewer.querySelector('img')?.getAttribute('src')).toBe(current());
      expect(
        viewer.querySelector('.media-lightbox__caption').textContent,
      ).toContain(t('chat.toolMedia.source'));
      expect(viewer.querySelector('.audio-player')).toBeNull();
      next.dispatchEvent(
        new KeyboardEvent('keydown', { key: 'ArrowRight', bubbles: true }),
      );
      flushSync();
      expect(current()).toBe('/api/files/clip.token');
      viewer.querySelector('.image-lightbox__close').click();
      flushSync();
      expect(document.activeElement).toBe(preview);
      for (const [link, url] of [
        [previews[1], '/api/files/cat.token'],
        [previews[2], '/api/attachments/att_0123456789ab'],
        [more, '/api/files/frame.token'],
      ]) {
        link.click();
        flushSync();
        const dialog = document.querySelector('[role="dialog"]');
        expect(
          dialog
            .querySelector('.media-lightbox__caption a')
            .getAttribute('href'),
        ).toBe(url);
        dialog.querySelector('.image-lightbox__close').click();
        flushSync();
        expect(row.open).toBe(false);
      }
      openDisclosures('.tool-event');
      expect(row.querySelector('summary .tool-media-preview')).toBe(preview);
      expect(
        row.querySelector(
          '.tool-event-body .tool-media-preview, .tool-event-body video, .tool-event-body .audio-player',
        ),
      ).toBeNull();
      expect(document.body.textContent).not.toContain('remote.png');
      expect(document.body.textContent).not.toContain('doc.pdf');
    });

    it.each(['read', 'analyze_image', 'web_fetch'])(
      'shows %s image previews live and after History reload',
      async (name) => {
        const images = [
          {
            attachment_id: 'att_0123456789ab',
            filename: 'first.png',
            media_type: 'image/png',
          },
          {
            attachment_id: 'att_bcdefghjkmnp',
            filename: 'second.png',
            media_type: 'image/png',
          },
        ];
        const toolCall = {
          id: 'image-call',
          name,
          arguments:
            name === 'read'
              ? { path: 'first.png' }
              : { prompt: 'Compare', images: ['first.png', 'second.png'] },
        };
        const result = {
          ok: true,
          error: null,
          data: { content: 'test result' },
          artifacts:
            name === 'web_fetch' ? [{ ...images[0], kind: 'read_media' }] : [],
        };
        const display = {
          version: 1,
          media:
            name !== 'web_fetch'
              ? images
                  .slice(0, name === 'read' ? 1 : 2)
                  .map((image, index) => ({
                    filename: image.filename,
                    url: `/api/files/original${index}.signature`,
                    kind: 'image',
                  }))
              : [],
        };
        const live = timelineSession(`preview-${name}`);
        live.timelineItems = [
          assistantRun('image-run', [
            toolItem({ ...toolCall, result, display }),
          ]),
        ];
        const reloaded = timelineSession(`reloaded-${name}`);
        reloaded.timelineItems = [
          assistantRun(
            'image-run',
            [toolItem({ ...toolCall, result, display })],
            { source: 'history', status: 'completed' },
          ),
        ];
        const expectedSource =
          name === 'web_fetch'
            ? `/api/attachments/${images[0].attachment_id}`
            : '/api/files/original0.signature';
        const previewSource = (width) =>
          `${expectedSource}?w=${width}${name === 'web_fetch' ? '&fallback=false' : ''}`;
        const pressEscape = () => {
          document.dispatchEvent(
            new KeyboardEvent('keydown', { key: 'Escape', bubbles: true }),
          );
          flushSync();
          expect(document.querySelector('.image-lightbox')).toBeNull();
        };

        for (const sessionState of [live, reloaded]) {
          await timeline.unmount();
          document.body.innerHTML = '';
          const session = fromStore(
            writable(
              sessionState === live
                ? {
                    ...live,
                    timelineItems: [
                      assistantRun('image-run', [
                        toolItem({ ...toolCall, finished: false }),
                      ]),
                    ],
                  }
                : sessionState,
            ),
          );
          timeline.mount({
            get sessionState() {
              return session.current;
            },
            agentName: 'Alpha',
          });
          if (sessionState === live) {
            expect(document.querySelector('.tool-media-preview')).toBeNull();
            session.current = live;
            flushSync();
          }
          const preview = document.querySelector('.tool-media-preview');
          const disclosure = preview.closest('details');
          expect(disclosure.open).toBe(false);
          expect(
            disclosure.querySelectorAll('.tool-media-preview'),
          ).toHaveLength(name === 'analyze_image' ? 2 : 1);
          expect(disclosure.querySelector('.tool-media-more')).toBeNull();
          const thumbnail = preview.querySelector('img');
          expect(thumbnail.getAttribute('src')).toBe(previewSource(320));
          expect(document.querySelector('.attachment-hover-image')).toBeNull();
          preview.focus();
          flushSync();
          const largeImage = document.querySelector('.attachment-hover-image');
          expect(largeImage.getAttribute('src')).toBe(previewSource(640));
          thumbnail.dispatchEvent(new Event('error'));
          largeImage.dispatchEvent(new Event('error'));
          flushSync();
          expect(thumbnail.hidden).toBe(true);
          expect(thumbnail.nextElementSibling.getAttribute('aria-label')).toBe(
            t('chat.image.previewUnavailable'),
          );
          const card = document.querySelector('.attachment-hover-preview');
          expect(card.textContent.trim()).toBe(
            t('chat.image.previewUnavailable'),
          );
          expect(card.querySelector('img')).toBeNull();
          preview.click(); // Keyboard activation targets the link.
          flushSync();
          expect(
            document
              .querySelector('.image-lightbox__image')
              .getAttribute('src'),
          ).toBe(expectedSource);
          pressEscape();

          expect(disclosure.open).toBe(false);
          openDisclosures('.tool-event');
          preview.click();
          flushSync();
          document
            .querySelector('.image-lightbox__image')
            .dispatchEvent(new Event('error'));
          flushSync();
          expect(document.querySelector('.image-lightbox__image')).toBeNull();
          expect(
            document.querySelector(
              '.image-lightbox .image-unavailable[role="img"]',
            ),
          ).toBeTruthy();
          pressEscape();
        }
      },
    );

    it('replaces an unavailable thumbnail when History supplies the current file revision', () => {
      const state = timelineSession('revisions');
      const result = {
        id: 'read-result',
        role: 'tool',
        name: 'read',
        tool_call_id: 'read-call',
        timestamp: '2026-09-05T10:00:01Z',
        content: JSON.stringify({
          ok: true,
          data: { content: 'loaded' },
          artifacts: [],
        }),
        tool_display: {
          version: 1,
          media: [
            {
              filename: 'front.png',
              url: '/api/files/first.signature',
              kind: 'image',
            },
          ],
        },
      };
      const row = (display) =>
        assistantRun(
          'image',
          [
            toolItem({
              id: 'read-call',
              name: 'read',
              arguments: { path: 'front.png' },
              result: JSON.parse(result.content),
              display,
            }),
          ],
          { source: 'history', status: 'completed' },
        );
      state.timelineItems = [row(result.tool_display)];
      const session = fromStore(writable(state));
      timeline.mount({
        get sessionState() {
          return session.current;
        },
        agentName: 'Alpha',
      });
      openDisclosures('.tool-event');
      const original = document.querySelector('.tool-media-preview img');
      original.dispatchEvent(new Event('error'));
      expect(original.hidden).toBe(true);

      session.current = {
        ...state,
        timelineItems: [
          row({
            version: 1,
            media: [
              {
                filename: 'front.png',
                url: '/api/files/second.signature',
                kind: 'image',
              },
            ],
          }),
        ],
      };
      flushSync();

      const updated = document.querySelector('.tool-media-preview img');
      expect(updated).not.toBe(original);
      expect(updated.hidden).toBe(false);
      expect(updated.getAttribute('src')).toBe(
        '/api/files/second.signature?w=320',
      );
      updated.closest('a').click();
      flushSync();
      expect(
        document.querySelector('.image-lightbox__image').getAttribute('src'),
      ).toContain('/api/files/second.signature');
    });

    it.each([
      ['att_0123456789ab', true],
      ['a1234567-1234-4234-8234-123456789abc', true],
      ['../private', false],
      ['https://example.com/image', false],
      ['att_valid?x=1', false],
      ['att_valid#x', false],
      ['att_valid/other', false],
      ['x'.repeat(129), false],
    ])('accepts only an opaque Attachment identity: %s', (id, accepted) => {
      expect(
        toolRowMedia(null, {
          artifacts: [
            {
              kind: 'read_media',
              attachment_id: id,
              media_type: 'image/png',
            },
          ],
        }),
      ).toEqual(
        accepted
          ? [
              {
                kind: 'image',
                src: `/api/attachments/${id}`,
                filename: t('chat.attachment.preview'),
                source: false,
              },
            ]
          : [],
      );
    });

    it('rejects path, remote URL, and non-image candidates and leaves text read results plain', () => {
      timeline.render(
        sessionWithTool([
          toolItem({
            id: 'invalid-image-call',
            name: 'read',
            result: {
              ok: true,
              data: { content: 'ordinary text' },
              artifacts: [
                {
                  kind: 'read_media',
                  attachment_id: '../../secret.png',
                  media_type: 'image/png',
                },
                {
                  kind: 'read_media',
                  attachment_id: 'https://example.com/pixel',
                  media_type: 'image/png',
                },
                {
                  kind: 'read_media',
                  attachment_id: 'a1234567-1234-4234-8234-123456789abc',
                  media_type: 'text/plain',
                },
              ],
            },
          }),
        ]),
      );

      openDisclosures('.tool-event');
      expect(document.querySelector('.tool-media-preview')).toBeNull();
      expect(document.body.textContent).toContain('ordinary text');
    });
  });
});
