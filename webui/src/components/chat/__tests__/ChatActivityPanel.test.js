// @vitest-environment jsdom
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { flushSync, mount, unmount } from 'svelte';

import { reflectionTaskRows } from '../../../lib/chatTimelinePresentation.js';
import { init, t } from '../../../lib/i18n.js';
import {
  formatAbsoluteTime,
  formatRelativeTime,
} from '../../../lib/timeText.js';
import { TOOLTIP_SHOW_DELAY_MS } from '../../../lib/tooltip.js';
import { reactiveProps } from '../../__tests__/reactiveProps.support.svelte.js';

vi.mock('svelte', async () => {
  return import('../../../../node_modules/svelte/src/index-client.js');
});

const { default: ChatActivityPanel } =
  await import('../ChatActivityPanel.svelte');

function subAgentTask({
  id,
  agentId,
  content = 'Review',
  description = '',
  status,
}) {
  const data = {
    id: `sub-${id}`,
    agent_id: agentId,
    session_id: `session-${id}`,
    status,
  };
  return {
    type: 'tool_call',
    id,
    name: 'subagent',
    status: 'success',
    arguments: {
      action: 'run',
      agent_id: agentId,
      content,
      ...(description ? { description } : {}),
    },
    subAgentSession: { ...data, run_id: `run-${id}` },
    result: { ok: true, error: null, data, artifacts: [] },
  };
}

// A `bash` call whose command `cmd_<id>` went on running in the background.
function backgroundCommandTask({ id, command, ...fields }) {
  return {
    type: 'tool_call',
    id,
    name: 'bash',
    status: 'success',
    finished: true,
    arguments: { command },
    result: {
      ok: true,
      error: null,
      data: {
        status: 'running',
        command_id: `cmd_${id}`,
        output: '',
        next: 'The result arrives as a new message.',
      },
      artifacts: [],
    },
    ...fields,
  };
}

// The state of a background command as the Chat holds it.
const commandState = (status, stillRunning = false) => ({
  status,
  stillRunning,
});

function runItem(items, id = 'assistant-run') {
  return { id, type: 'assistant_run', items };
}

function panel() {
  return document.querySelector('.chat-activity');
}

function cardToggle(key) {
  return document.querySelector(
    `[data-card="${key}"] .chat-activity__card-toggle`,
  );
}

function cardSummary(key) {
  return document
    .querySelector(`[data-card="${key}"] .chat-activity__card-summary`)
    .textContent.replace(/\s+/g, ' ')
    .trim();
}

function taskRows() {
  return [...document.querySelectorAll('.chat-activity__task-row')];
}

function rowContaining(text) {
  return taskRows().find((row) => row.textContent.includes(text));
}

function tooltipRows() {
  return Array.from(document.querySelectorAll('#app-tooltip dt'), (term) => [
    term.textContent,
    term.nextElementSibling.textContent,
  ]);
}

const status = (key) => t(`chat.activity.status.${key}`);

// Panel rows of finished reviews, as Chat projects them from its Session
// state: tracking entries with their outcome, and per-review details.
function reviewRows(reviews) {
  const reflectionTasks = {};
  const reflectionDetails = {};
  for (const [index, review] of reviews.entries()) {
    reflectionTasks[review.runId] = {
      sessionId: `fork-${review.runId}`,
      runKind: 'reflection',
      status: review.status ?? 'completed',
      startedAt: `2026-10-02T10:0${index}:00.000Z`,
      ...(review.outcome ? { outcome: review.outcome } : {}),
    };
    if (review.details) {
      reflectionDetails[review.runId] = review.details;
    }
  }
  return reflectionTaskRows({ reflectionTasks, reflectionDetails });
}

function outcomeToggle(row) {
  return [...document.querySelectorAll('.chat-activity__outcome-toggle')].find(
    (button) => button.id.endsWith(`-${row.runId}-outcome`),
  );
}

function reviewChanges(row) {
  return document.getElementById(
    outcomeToggle(row).getAttribute('aria-controls'),
  );
}

const SAVED_CHANGES = [
  {
    store: 'memory',
    kind: 'added',
    revisions: [4],
    undone: false,
    scope: 'user',
    text: 'Prefers short answers.',
  },
  {
    store: 'skill',
    kind: 'created',
    revisions: [7, 8],
    undone: false,
    skill: 'deploy',
    files: ['SKILL.md', 'references/hosts.md'],
  },
  {
    store: 'skill',
    kind: 'changed',
    revisions: [3, 4],
    undone: false,
    skill: 'deploy',
    skill_owner_id: 'release',
    files: ['references/hosts.md', 'references/obsolete.md'],
    removed_files: ['references/obsolete.md'],
  },
  {
    store: 'skill',
    kind: 'archived',
    revisions: [9],
    undone: true,
    skill: 'old-deploy',
    files: [],
    absorbed_into: 'deploy',
    followed: [{ kind: 'calendar', id: 'act-1', name: 'Weekly review' }],
  },
];

describe('ChatActivityPanel', () => {
  let mountedComponent;

  beforeEach(() => {
    document.body.innerHTML = '';
    localStorage.clear();
    init('en');
    mountedComponent = null;
  });

  afterEach(async () => {
    if (mountedComponent) {
      await unmount(mountedComponent);
      mountedComponent = null;
    }
    document.body.innerHTML = '';
    vi.useRealTimers();
  });

  function mountPanel(props = {}) {
    mountedComponent = mount(ChatActivityPanel, {
      target: document.body,
      props,
    });
    flushSync();
  }

  // Opens the panel with its finished work unfolded.
  function openPanel(props) {
    mountPanel({ open: true, ...props });
    document.querySelector('.chat-activity__finished-toggle')?.click();
    flushSync();
  }

  // Sub-Agent Runs in every state (the running one listed last), a message to
  // one of them, and three background commands (one failed through its
  // tracked status, one the server no longer reports).
  function sessionTasks() {
    const tasks = {
      completed: subAgentTask({
        id: 'completed',
        agentId: 'reviewer',
        status: 'completed',
      }),
      cancelled: subAgentTask({
        id: 'cancelled',
        agentId: 'writer',
        status: 'cancelled',
      }),
      failed: subAgentTask({
        id: 'failed',
        agentId: 'tester',
        status: 'failed',
      }),
      message: {
        type: 'tool_call',
        id: 'message',
        name: 'subagent',
        status: 'success',
        arguments: {
          action: 'send',
          id: 'sub-completed',
          content: 'Also check the docs',
        },
        result: {
          ok: true,
          error: null,
          data: {
            id: 'sub-completed',
            agent_id: 'reviewer',
            session_id: 'session-completed',
            status: 'queued',
          },
          artifacts: [],
        },
      },
      running: subAgentTask({
        id: 'running',
        agentId: 'builder',
        content: 'Implement the sidebar',
        description: 'Sidebar work',
        status: 'running',
      }),
      endedBash: backgroundCommandTask({
        id: 'bash-ended',
        command: 'npm run lint',
      }),
      failedBash: backgroundCommandTask({
        id: 'bash-failed',
        arguments: {
          action: { type: 'exec', command: ['npm', 'test'] },
          title: 'Run the tests',
        },
        display: {
          primary: [
            {
              kind: 'description',
              value: 'Run the tests',
              detail: 'npm test',
              detail_kind: 'command',
            },
          ],
        },
      }),
      runningBash: backgroundCommandTask({
        id: 'bash-running',
        command: 'npm run dev',
      }),
    };
    return {
      tasks,
      props: {
        timelineItems: [runItem(Object.values(tasks))],
        backgroundCommandStatuses: {
          'cmd_bash-failed': commandState('failed'),
          'cmd_bash-running': commandState('running'),
        },
      },
    };
  }

  it('lists running work above finished work, each row naming its kind and state', () => {
    const { props } = sessionTasks();
    mountPanel(props);
    expect(panel()).toBeNull();
    openPanel(props);

    expect(cardSummary('tasks')).toBe(
      `${t('chat.activity.runningCount', { count: 2 })} · ${t('chat.activity.finishedCount', { count: 5 })}`,
    );
    const running = document.querySelector('.chat-activity__group--running');
    const finished = document.querySelector('.chat-activity__group--finished');
    expect([...document.querySelectorAll('.chat-activity__group')]).toEqual([
      running,
      finished,
    ]);
    const sectionRows = (section) =>
      [...section.querySelectorAll('.chat-activity__task-row')].map((row) => [
        row.querySelector('.chat-activity__task-title').textContent.trim(),
        row.querySelector('.chat-activity__task-kind').textContent,
        row.querySelector('[data-status]').dataset.status,
      ]);
    const subagent = t('chat.activity.kind.subagent');
    const bash = t('chat.activity.kind.command');
    // Work started later comes first; kinds mix within a section.
    expect(sectionRows(running)).toEqual([
      ['npm run dev', bash, 'running'],
      ['Sidebar work', subagent, 'running'],
    ]);
    expect(sectionRows(finished)).toEqual([
      // A description stands in for its command.
      ['Run the tests', bash, 'failed'],
      // A command without a reported status has ended, never runs.
      ['npm run lint', bash, 'ended'],
      ['tester', subagent, 'failed'],
      ['writer', subagent, 'cancelled'],
      ['reviewer', subagent, 'success'],
    ]);

    // A message to a Sub-Agent stays in the timeline only.
    expect(document.body.textContent).not.toContain('Also check the docs');
    for (const [agent, statusKey] of [
      ['builder', 'running'],
      ['reviewer', 'completed'],
      ['writer', 'cancelled'],
      ['tester', 'failed'],
    ]) {
      expect(
        rowContaining(agent)
          .querySelector('.chat-activity__task-link')
          .getAttribute('aria-label'),
      ).toBe(t('chat.activity.taskAria', { agent, status: status(statusKey) }));
    }
    // A Sub-Agent shows its title, never its task; its Agent moves to the
    // second line.
    const builder = rowContaining('Sidebar work');
    expect(
      builder.querySelector('.chat-activity__task-description').textContent,
    ).toBe('Sidebar work');
    expect(builder.querySelector('.chat-activity__task-name').textContent).toBe(
      'builder',
    );
    expect(
      rowContaining('reviewer').querySelector(
        '.chat-activity__task-description',
      ),
    ).toBeNull();
    expect(document.body.textContent).not.toContain('Implement the sidebar');
    // Each complete command sits in a copy card, headed by its description.
    const cards = Object.fromEntries(
      [...document.querySelectorAll('.copyable-value-card')].map((card) => [
        card.querySelector('.copyable-value-card__value').textContent,
        [
          card.querySelector('.copyable-value-card__title')?.textContent ?? '',
          card.querySelector('button').getAttribute('aria-label'),
        ],
      ]),
    );
    expect(cards).toMatchObject({
      'npm run dev': ['', t('chat.copyCommand')],
      'npm test': ['Run the tests', t('chat.copyCommand')],
      'npm run lint': ['', t('chat.copyCommand')],
    });

    // Bash rows are plain rows that show their command and kind.
    for (const [command, statusKey] of [
      ['npm run dev', 'running'],
      ['Run the tests', 'failed'],
      ['npm run lint', 'ended'],
    ]) {
      const row = rowContaining(command);
      expect(row.tagName).toBe('DIV');
      expect(row.getAttribute('aria-label')).toBe(
        t('chat.activity.commandTaskAria', {
          command,
          status: status(statusKey),
        }),
      );
    }
  });

  it('loads a shortened command on focus before enabling Copy', async () => {
    const command = 'program ' + 'x'.repeat(17500) + '\nlast line\n';
    const preview = command.slice(0, 16383) + '…';
    const tool = backgroundCommandTask({
      id: 'call-one',
      arguments: { argv: ['program', 'x'.repeat(999)] },
      rawTruncated: false,
      display: {
        primary: [
          {
            kind: 'description',
            value: 'Start the service',
            detail: command.slice(0, 8191) + '…',
          },
        ],
        details: [
          { type: 'text', label: 'command', text: preview, truncated: true },
        ],
      },
    });
    const raw = Promise.withResolvers();
    const onLoadToolCall = vi.fn(() => raw.promise);
    const writeText = vi.fn().mockResolvedValue(undefined);
    Object.defineProperty(navigator, 'clipboard', {
      value: { writeText },
      configurable: true,
    });
    openPanel({
      timelineItems: [{ ...runItem([tool]), runId: 'run-one' }],
      onLoadToolCall,
    });
    const copy = document.querySelector('.copyable-value-card__copy');
    expect(copy.disabled).toBe(true);
    expect(onLoadToolCall).not.toHaveBeenCalled();
    rowContaining('Start the service').querySelector('[tabindex="0"]').focus();
    expect(onLoadToolCall).toHaveBeenCalledWith({
      runId: 'run-one',
      toolId: 'call-one',
    });
    raw.resolve({ shell_command: command });
    await vi.waitFor(() => expect(copy.disabled).toBe(false));
    expect(
      document.querySelector('.copyable-value-card__value').textContent,
    ).toBe(command);
    copy.click();
    expect(writeText).toHaveBeenCalledWith(command);
  });

  it('closes on Escape and hands focus from inside to its toggle', () => {
    const toggle = document.createElement('button');
    toggle.id = 'info-toggle';
    document.body.append(toggle);
    openPanel({ id: 'info', toggleId: 'info-toggle' });
    expect(panel().id).toBe('info');
    expect(panel().getAttribute('aria-label')).toBe(t('chat.activity.label'));

    cardToggle('session').focus();
    document.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape' }));
    flushSync();
    expect(panel()).toBeNull();
    expect(document.activeElement).toBe(toggle);
  });

  it.each(['handled', 'composing', 'inactive'])(
    'keeps the Activity panel open on %s Escape',
    (state) => {
      openPanel({ keyboardActive: state !== 'inactive' });
      const escape = new KeyboardEvent('keydown', {
        key: 'Escape',
        bubbles: true,
        cancelable: true,
        isComposing: state === 'composing',
      });
      if (state === 'handled') escape.preventDefault();
      panel().dispatchEvent(escape);
      flushSync();
      expect(panel()).not.toBeNull();
    },
  );

  it('cancels only active work and navigates only from Sub-Agent links', async () => {
    const { tasks, props } = sessionTasks();
    const onNavigateToSubAgent = vi.fn();
    const onCancelSubAgent = vi.fn();
    const onStopBackgroundCommand = vi.fn();
    openPanel({
      ...props,
      onNavigateToSubAgent,
      onCancelSubAgent,
      onStopBackgroundCommand,
    });

    const subAgentCancel = document.querySelector(
      '[data-cancel-kind="subagent"]',
    );
    const bashCancel = document.querySelector('[data-cancel-kind="command"]');
    expect(document.querySelectorAll('.chat-activity__cancel')).toHaveLength(2);
    expect(subAgentCancel.closest('.chat-activity__task-row')).toBe(
      rowContaining('builder'),
    );
    expect(subAgentCancel.getAttribute('aria-label')).toBe(
      t('chat.activity.cancelSubAgentAria', { agent: 'builder' }),
    );
    expect(bashCancel.getAttribute('aria-label')).toBe(
      t('chat.activity.cancelCommandAria', { command: 'npm run dev' }),
    );

    rowContaining('npm run dev').click();
    expect(onNavigateToSubAgent).not.toHaveBeenCalled();
    rowContaining('builder').querySelector('.chat-activity__task-link').click();
    expect(onNavigateToSubAgent).toHaveBeenCalledWith({
      agentId: 'builder',
      sessionId: 'session-running',
    });

    subAgentCancel.click();
    bashCancel.click();
    await Promise.resolve();
    expect(onCancelSubAgent).toHaveBeenCalledWith({ tool: tasks.running });
    expect(onStopBackgroundCommand).toHaveBeenCalledWith({
      commandId: 'cmd_bash-running',
    });
    expect(onNavigateToSubAgent).toHaveBeenCalledTimes(1);
  });

  it('shows calm empty states when the Session has no work or changes', () => {
    openPanel({
      timelineItems: [],
      reflectionTasks: [],
      sessionStats: null,
      usage: { total: { calls: 0, cost_usd: 0 }, subAgentCount: 0 },
    });

    expect(document.querySelector('[data-card="usage"]')).toBeNull();
    expect(cardSummary('tasks')).toBe(t('chat.activity.empty'));
    expect(cardSummary('changes')).toBe(t('chat.activity.overview.noChanges'));
    // Cards without details have nothing to unfold.
    for (const key of ['tasks', 'changes']) {
      expect(cardToggle(key).disabled).toBe(true);
      expect(cardToggle(key).hasAttribute('aria-expanded')).toBe(false);
    }
    expect(
      document.querySelector(
        '.chat-activity__group, .chat-activity__parent-link',
      ),
    ).toBeNull();
  });

  it.each([
    ['running', 'running'],
    ['completed', 'success'],
  ])(
    'lists overlapping History and live background work once in %s state',
    (commandStatus, dot) => {
      const bash = backgroundCommandTask({
        id: 'overlap',
        command: 'npm run build',
      });
      openPanel({
        timelineItems: [
          runItem([bash], 'history-run'),
          runItem([{ ...bash, id: 'live-tool' }], 'live-run'),
        ],
        backgroundCommandStatuses: {
          cmd_overlap: commandState(commandStatus),
        },
      });

      expect(taskRows()).toHaveLength(1);
      expect(document.querySelector(`[data-status="${dot}"]`)).not.toBeNull();
      expect(
        document.querySelectorAll('[data-cancel-kind="command"]'),
      ).toHaveLength(commandStatus === 'running' ? 1 : 0);
    },
  );

  it.each([
    ['subagent', 'chat.returnToParentSession'],
    ['reflection', 'chat.returnToMainSession'],
    ['fork', 'chat.returnToSourceSession'],
  ])(
    'shows the resolved %s parent as a row of its own above the cards',
    async (relation, actionKey) => {
      const onNavigateToParentSession = vi.fn();
      const target = {
        agentAddress: 'alpha',
        sessionId: 'source-session',
        isSubAgentSession: false,
      };
      openPanel({
        timelineItems: [],
        parentSession: { displayName: 'Original research', relation, target },
        onNavigateToParentSession,
      });

      const parentLink = document.querySelector('.chat-activity__parent-link');
      expect(parentLink.parentElement.firstElementChild).toBe(parentLink);
      expect(
        parentLink.querySelector('.chat-activity__parent-action').textContent,
      ).toContain(t(actionKey));
      expect(
        parentLink.querySelector('.chat-activity__parent-name').textContent,
      ).toContain('Original research');

      // Folding the Session card keeps the way back.
      document.querySelector('[data-card="session"] button').click();
      flushSync();
      expect(document.querySelector('.chat-activity__parent-link')).toBe(
        parentLink,
      );

      parentLink.click();
      await Promise.resolve();
      expect(onNavigateToParentSession).toHaveBeenCalledWith(target);
    },
  );

  it('asks for the Session change stats while open and shows them', () => {
    const onSessionStatsWanted = vi.fn();
    mountPanel({ onSessionStatsWanted });
    expect(onSessionStatsWanted).toHaveBeenLastCalledWith(false, true);
    unmount(mountedComponent);

    openPanel({ onSessionStatsWanted });
    expect(onSessionStatsWanted).toHaveBeenLastCalledWith(true, true);
    // Until the first read answers, the panel claims neither changes nor none.
    expect(document.querySelector('[data-card="changes"]')).toBeNull();
    document.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape' }));
    flushSync();
    expect(onSessionStatsWanted).toHaveBeenLastCalledWith(false, true);
  });

  it('sums up the Session, its usage and changes in cards above the tasks', () => {
    openPanel({
      session: {
        displayName: 'Release notes',
        createdAt: '2026-10-01T08:00:00.000Z',
        lastActiveAt: '2026-10-02T09:30:00.000Z',
      },
      usage: {
        session: { input_tokens: 100000, output_tokens: 3000 },
        subAgents: { input_tokens: 20000, output_tokens: 400 },
        total: {
          input_tokens: 120000,
          output_tokens: 3400,
          cache_read_tokens: 117360,
          cost_usd: 1.25,
          allowance_usd: 0.08,
        },
        subAgentCount: 2,
      },
      sessionStats: {
        files: 2,
        added: 8,
        removed: 2,
        fileStats: [
          { path: 'a.txt', added: 3, removed: 2 },
          { path: 'b.txt', added: 5, removed: 0 },
        ],
      },
    });

    expect(
      [...document.querySelectorAll('.chat-activity__card')].map(
        (card) => card.dataset.card,
      ),
    ).toEqual(['session', 'usage', 'changes', 'tasks']);
    expect(
      document.querySelector('.chat-activity__session-name').textContent.trim(),
    ).toBe('Release notes');
    // The start is a quiet line under the name; the last activity stays in
    // the header.
    expect(
      document
        .querySelector('.chat-activity__session-started')
        .textContent.trim(),
    ).toBe(
      t('chat.activity.overview.startedAt', {
        time: formatAbsoluteTime('2026-10-01T08:00:00.000Z'),
      }),
    );
    expect(cardSummary('session')).toBe(
      formatRelativeTime('2026-10-02T09:30:00.000Z'),
    );
    expect(cardSummary('usage')).toBe('$1.25');
    expect(cardSummary('changes')).toBe('+8 -2');
    const facts = Object.fromEntries(
      [...document.querySelectorAll('.chat-activity__fact')].map((fact) => [
        fact.querySelector('dt').textContent.trim(),
        fact.querySelector('dd'),
      ]),
    );
    expect(Object.keys(facts)).toEqual([
      t('chat.activity.overview.tokens'),
      t('chat.activity.overview.cache'),
      t('chat.activity.overview.cost'),
      t('statistics.cost.allowance'),
    ]);
    // Usage and changes cover the Session and its Sub-Agents.
    expect(
      document.querySelector('.chat-activity__scope').textContent.trim(),
    ).toBe(t('chat.activity.overview.withSubAgentsMany', { count: 2 }));
    expect(facts[t('chat.activity.overview.tokens')].textContent).toContain(
      '120K',
    );
    expect(facts[t('chat.activity.overview.cache')].textContent).toBe('97.8%');
    expect(facts[t('chat.activity.overview.cost')].textContent).toBe('$1.25');
    expect(facts[t('statistics.cost.allowance')].textContent).toBe('$0.08');
    // The changed files show in the card itself.
    expect(
      [
        ...document.querySelectorAll(
          '[data-card="changes"] .changed-files-card__name',
        ),
      ].map((name) => name.textContent),
    ).toEqual(['a.txt', 'b.txt']);
  });

  it('folds a card from its header and remembers it in this browser', async () => {
    openPanel({
      usage: {
        session: { input_tokens: 1000, output_tokens: 20 },
        subAgents: {},
        total: { input_tokens: 1000, output_tokens: 20 },
        subAgentCount: 0,
      },
    });
    // Without a cost, the header sums up the tokens.
    expect(cardSummary('usage')).toBe(
      t('chat.activity.usage.tokensTotal', { count: '1K' }),
    );
    expect(cardToggle('usage').getAttribute('aria-expanded')).toBe('true');

    cardToggle('usage').click();
    flushSync();
    expect(cardToggle('usage').getAttribute('aria-expanded')).toBe('false');
    expect(
      document.querySelector('[data-card="usage"] .chat-activity__card-body'),
    ).toBeNull();

    await unmount(mountedComponent);
    openPanel({
      usage: {
        total: { input_tokens: 1000, output_tokens: 20 },
        subAgentCount: 0,
      },
    });
    expect(cardToggle('usage').getAttribute('aria-expanded')).toBe('false');
    expect(cardToggle('session').getAttribute('aria-expanded')).toBe('true');
  });

  it.each([true, false])(
    'opens the complete Sub-Agent tree (spawn loaded: %s)',
    (spawnLoaded) => {
      const onNavigateToSubAgent = vi.fn();
      const tree = [
        {
          id: 'sub-lead',
          title: 'Lead',
          agent_id: 'builder',
          session_id: 'session-lead',
          parent_id: null,
          status: 'working',
        },
        {
          id: 'sub-check',
          title: 'Check',
          agent_id: 'helper@vbot',
          session_id: 'session-check',
          parent_id: 'sub-lead',
          status: 'working',
        },
        {
          id: 'sub-deep',
          title: 'Deep',
          agent_id: 'helper@vbot',
          session_id: 'session-deep',
          parent_id: 'sub-check',
          status: 'idle',
        },
      ];
      openPanel({
        timelineItems: spawnLoaded
          ? [
              runItem([
                subAgentTask({
                  id: 'lead',
                  agentId: 'builder',
                  description: 'Lead',
                  status: 'running',
                }),
              ]),
            ]
          : [],
        subAgentTree: tree,
        onNavigateToSubAgent,
      });

      const toggle = rowContaining('Lead').querySelector(
        '.chat-activity__nested-toggle',
      );
      expect(toggle.textContent.trim()).toBe('1');
      expect(toggle.getAttribute('aria-expanded')).toBe('false');
      expect(rowContaining('Check')).toBeUndefined();

      toggle.click();
      flushSync();
      const nested = rowContaining('Check');
      expect(nested.textContent).toContain(status('running'));
      nested.querySelector('.chat-activity__nested-toggle').click();
      flushSync();
      expect(rowContaining('Deep').textContent).toContain(status('idle'));
      expect(
        rowContaining('Deep').querySelector('.chat-activity__nested-toggle'),
      ).toBeNull();

      nested.querySelector('.chat-activity__task-link').click();
      expect(onNavigateToSubAgent).toHaveBeenCalledWith({
        agentId: 'helper@vbot',
        sessionId: 'session-check',
      });
    },
  );

  it('keeps every Session Sub-Agent across History windows and follows reused Sessions once', async () => {
    vi.useFakeTimers();
    vi.setSystemTime(new Date('2026-11-03T10:00:30Z'));
    const tool = subAgentTask({
      id: 'old',
      agentId: 'helper@other',
      description: 'Old task',
      status: 'running',
    });
    const onNavigateToSubAgent = vi.fn();
    const onCancelSubAgent = vi.fn();
    const onSubAgentWorkWanted = vi.fn();
    const props = reactiveProps({
      open: true,
      timelineItems: [],
      subAgentTree: [
        {
          id: 'sub-old',
          title: 'Old task',
          agent_id: 'helper@other',
          session_id: 'session-old',
          parent_id: null,
          status: 'idle',
          last_run_status: 'failed',
          last_run_id: 'failed-run',
          duration_ms: 24000,
        },
        {
          id: 'sub-active',
          title: 'Active task',
          agent_id: 'worker',
          session_id: 'session-active',
          parent_id: null,
          status: 'working',
          started_at: '2026-11-03T10:00:00Z',
          run_id: 'active-run',
          tool_name: 'read',
        },
      ],
      subAgentStatuses: {
        'sessionRun:worker::session-active': 'active-run',
        'sessionTool:worker::session-active': '',
      },
      subAgentWork: {
        'sub-active': { runId: 'active-run', model: 'test/worker' },
      },
      onNavigateToSubAgent,
      onCancelSubAgent,
      onSubAgentWorkWanted,
    });
    mountPanel(props);
    document.querySelector('.chat-activity__finished-toggle').click();
    flushSync();
    expect(taskRows()).toHaveLength(2);
    expect(
      rowContaining('Old task').querySelector('[data-status="failed"]'),
    ).not.toBeNull();

    expect(rowContaining('Old task').textContent).toContain('24s');
    const active = rowContaining('Active task');
    expect(active.textContent).toContain('30s');
    document.dispatchEvent(new KeyboardEvent('keydown', { key: 'Tab' }));
    active.querySelector('.chat-activity__task-link').focus();
    const details = tooltipRows();
    expect(details).toContainEqual([t('chat.details.model'), 'test/worker']);
    expect(details).toContainEqual([t('chat.details.latestTool'), 'read']);
    // The live cache is bounded. The row and open tooltip still have the
    // same Run in the refreshed Session tree when older entries age out.
    props.subAgentStatuses = {};
    props.subAgentTree = props.subAgentTree.map((entry) => ({ ...entry }));
    flushSync();
    expect(tooltipRows()).toEqual(details);
    await vi.advanceTimersByTimeAsync(1000);
    flushSync();
    expect(active.textContent).toContain('31s');
    props.subAgentStatuses = {
      'session:worker::session-active': 'running',
      'sessionRun:worker::session-active': 'successor',
    };
    flushSync();
    expect(tooltipRows()).toEqual([[t('chat.details.agent'), 'worker']]);
    expect(active.querySelector('.chat-activity__task-time')).toBeNull();

    // Paging the spawn into view does not duplicate or resurrect its initial Run.
    props.timelineItems = [runItem([tool])];
    flushSync();
    expect(taskRows()).toHaveLength(2);
    expect(
      rowContaining('Old task').querySelector('[data-status="failed"]'),
    ).not.toBeNull();

    // A replacement page or child window, including a Compaction separator,
    // contains neither spawn. Membership and navigation stay Session-wide.
    props.timelineItems = [
      runItem([{ type: 'compaction_separator', id: 'compact' }]),
    ];
    props.subAgentStatuses = { 'session:helper@other::session-old': 'running' };
    flushSync();
    expect(taskRows()).toHaveLength(2);
    const row = rowContaining('Old task');
    row.querySelector('.chat-activity__task-link').click();
    row.querySelector('[data-cancel-kind="subagent"]').click();
    await Promise.resolve();
    const target = { agentId: 'helper@other', sessionId: 'session-old' };
    expect(onNavigateToSubAgent).toHaveBeenCalledWith(target);
    expect(onCancelSubAgent).toHaveBeenCalledWith({
      target,
      subAgentId: 'sub-old',
    });
    row.dispatchEvent(new Event('pointerenter'));
    expect(onSubAgentWorkWanted).toHaveBeenCalledWith({
      target,
      subAgentId: 'sub-old',
    });
  });

  it('inspects a nested Sub-Agent on focus and updates its open card only for the selected Run', () => {
    const onSubAgentWorkWanted = vi.fn();
    const props = reactiveProps({
      open: true,
      onSubAgentWorkWanted,
      subAgentTree: [
        {
          id: 'outer',
          title: 'Lead',
          agent_id: 'lead',
          session_id: 'a',
          status: 'working',
        },
        {
          id: 'inner',
          title: 'Check',
          agent_id: 'helper@vbot',
          session_id: 'b',
          parent_id: 'outer',
          status: 'idle',
        },
      ],
      subAgentStatuses: {},
      subAgentWork: {},
    });
    mountPanel(props);
    rowContaining('Lead')
      .querySelector('.chat-activity__nested-toggle')
      .click();
    flushSync();
    document.dispatchEvent(new KeyboardEvent('keydown', { key: 'Tab' }));
    rowContaining('Check').querySelector('.chat-activity__task-link').focus();
    expect(onSubAgentWorkWanted).toHaveBeenCalledWith({
      target: { agentId: 'helper@vbot', sessionId: 'b' },
      subAgentId: 'inner',
    });
    expect(tooltipRows()).toEqual([[t('chat.details.agent'), 'helper@vbot']]);

    props.subAgentStatuses = {
      'session:helper@vbot::b': 'completed',
      'sessionRun:helper@vbot::b': 'last',
    };
    props.subAgentWork = {
      inner: {
        runId: 'last',
        model: 'test/fallback',
        thinkingEffort: '',
        repliesToUser: true,
        running: [],
      },
    };
    flushSync();
    expect(tooltipRows()).toEqual([
      [t('chat.details.agent'), 'helper@vbot'],
      [t('chat.details.model'), 'test/fallback'],
      [t('chat.details.thinkingEffort'), t('chat.details.providerDefault')],
      [t('chat.details.replyTarget'), t('chat.role.user')],
    ]);
    props.subAgentStatuses = {
      'session:helper@vbot::b': 'running',
      'sessionRun:helper@vbot::b': 'next',
    };
    flushSync();
    expect(tooltipRows()).toEqual([[t('chat.details.agent'), 'helper@vbot']]);
  });

  it('folds finished work until asked and then shows its newest entries', () => {
    const finished = Array.from({ length: 7 }, (_, index) =>
      backgroundCommandTask({
        id: `done-${index}`,
        command: `step ${index}`,
      }),
    );
    mountPanel({ open: true, timelineItems: [runItem(finished)] });

    const toggle = document.querySelector('.chat-activity__finished-toggle');
    expect(toggle.getAttribute('aria-expanded')).toBe('false');
    expect(toggle.textContent).toContain('7');
    expect(taskRows()).toHaveLength(0);

    toggle.click();
    flushSync();
    const more = document.querySelector('.chat-activity__more');
    expect(taskRows()).toHaveLength(5);
    expect(more.getAttribute('aria-expanded')).toBe('false');
    expect(more.textContent.trim()).toBe(
      t('chat.activity.showAll', { count: 7 }),
    );

    more.click();
    flushSync();
    expect(taskRows()).toHaveLength(7);
    expect(more.getAttribute('aria-expanded')).toBe('true');
  });

  it('lists reflection reviews with navigation and no cancel control', async () => {
    const onOpenReflection = vi.fn();
    const onNavigateToSubAgent = vi.fn();
    const runningReview = {
      runId: 'run-refl-running',
      sessionId: 'session-fork-running',
      runKind: 'memory_reflection',
      scope: 'memory',
      status: 'running',
      startedAt: new Date(Date.now() - 30_000).toISOString(),
    };
    const finishedReview = {
      runId: 'run-refl-done',
      sessionId: 'session-fork-done',
      runKind: 'skill_reflection',
      scope: 'skill',
      status: 'completed',
      startedAt: '2026-08-24T10:00:00.000Z',
    };
    openPanel({
      timelineItems: [],
      reflectionTasks: [finishedReview, runningReview],
      onOpenReflection,
      onNavigateToSubAgent,
    });

    expect(taskRows()).toHaveLength(2);
    expect(
      document
        .querySelector('.chat-activity__group--running')
        .querySelector('[data-status]').dataset.status,
    ).toBe('running');
    const memoryScope = t('chat.activity.reflectionScope.memory');
    const runningRow = rowContaining(memoryScope);
    const runningLink = runningRow.querySelector('.chat-activity__task-link');
    expect(runningLink.getAttribute('aria-label')).toBe(
      t('chat.activity.reflectionOpenAria', {
        scope: memoryScope,
        status: status('running'),
      }),
    );
    expect(runningRow.querySelector('[data-status="running"]')).not.toBeNull();
    // Running reviews show coarse elapsed time from their start timestamp.
    expect(runningRow.textContent).toMatch(/\d+s/);
    const finishedRow = rowContaining(t('chat.activity.reflectionScope.skill'));
    expect(finishedRow.textContent).not.toMatch(/\d+s/);
    expect(finishedRow.querySelector('[data-status="success"]')).not.toBeNull();
    // Reviews are server-owned background Runs: navigation, but no cancel.
    expect(document.querySelector('.chat-activity__cancel')).toBeNull();

    runningLink.click();
    await Promise.resolve();
    expect(onOpenReflection).toHaveBeenCalledWith(runningReview);
    expect(onNavigateToSubAgent).not.toHaveBeenCalled();
    finishedRow.querySelector('.chat-activity__task-link').click();
    await Promise.resolve();
    expect(onOpenReflection).toHaveBeenCalledWith(finishedReview);
  });

  it('summarizes what each finished review changed in one quiet line', () => {
    openPanel({
      timelineItems: [],
      reflectionTasks: reviewRows([
        { runId: 'running', status: 'running' },
        { runId: 'nothing', outcome: { memory: 0, skills: 0, undone: false } },
        { runId: 'saved', outcome: { memory: 2, skills: 1, undone: false } },
        { runId: 'skills', outcome: { memory: 0, skills: 1, undone: false } },
        { runId: 'undone', outcome: { memory: 1, skills: 0, undone: true } },
        { runId: 'unknown' },
      ]),
    });

    const lines = [...document.querySelectorAll('.chat-activity__outcome')];
    // Newest first; a running review and one without a reported outcome
    // show no summary.
    expect(lines.map((line) => line.textContent.trim())).toEqual([
      t('chat.activity.outcome.undone'),
      '1 Skill changed',
      '2 Memory entries, 1 Skill changed',
      t('chat.activity.outcome.nothing'),
    ]);
    // A review that saved nothing has nothing to open or undo.
    expect(lines.at(-1).tagName).toBe('SPAN');
    expect(
      lines.slice(0, -1).map((line) => line.getAttribute('aria-expanded')),
    ).toEqual(['false', 'false', 'false']);
    expect(document.querySelector('.chat-activity__changes')).toBeNull();
  });

  it('opens a review to its changes and undoes it after a confirmation', async () => {
    const onLoadReflectionChanges = vi.fn();
    const onUndoReflection = vi.fn().mockResolvedValue(true);
    const rows = reviewRows([
      {
        runId: 'saved',
        outcome: { memory: 1, skills: 3, undone: false },
        details: { changes: SAVED_CHANGES },
      },
      {
        runId: 'undone',
        outcome: { memory: 1, skills: 3, undone: true },
        details: { changes: SAVED_CHANGES },
      },
      {
        runId: 'blocked',
        outcome: { memory: 1, skills: 0, undone: false },
        details: {
          changes: SAVED_CHANGES.slice(0, 1),
          undoError: {
            conflict: {
              store: 'memory',
              revision: 4,
              scope: 'user',
              text: 'Prefers short answers.',
              later: { revision: 6, at: '2026-10-02T10:30:00Z', actor: 'rpc' },
            },
            message: 'Nothing was undone.',
          },
        },
      },
    ]);
    const [saved, undone, blocked] = ['saved', 'undone', 'blocked'].map(
      (runId) => rows.find((row) => row.runId === runId),
    );
    openPanel({
      timelineItems: [],
      reflectionTasks: rows,
      onLoadReflectionChanges,
      onUndoReflection,
    });

    outcomeToggle(saved).click();
    flushSync();

    expect(outcomeToggle(saved).getAttribute('aria-expanded')).toBe('true');
    expect(onLoadReflectionChanges).toHaveBeenCalledExactlyOnceWith(saved);
    const changes = reviewChanges(saved);
    expect(
      [...changes.querySelectorAll('.chat-activity__change')].map((item) =>
        item.textContent.replace(/\s+/g, ' ').trim(),
      ),
    ).toEqual([
      'Added User Memory Prefers short answers.',
      'Created deploy SKILL.md, references/hosts.md',
      `${t('chat.activity.change.fileWritten')} deploy (release) references/hosts.md`,
      `${t('chat.activity.change.fileRemoved')} deploy (release) references/obsolete.md`,
      'Archived old-deploy Undone Merged into deploy · Planned moves: calendar event “Weekly review”. Individual moves can fail.',
    ]);

    // The undo asks first; Keep returns to the summary without undoing.
    const undoButton = () => changes.querySelector('.chat-activity__undo');
    undoButton().click();
    flushSync();
    expect(undoButton()).toBeNull();
    const confirmation = changes.querySelector('.chat-activity__undo-confirm');
    expect(confirmation.getAttribute('aria-label')).toBe(
      t('chat.activity.undoConfirm'),
    );
    const [, keep] = confirmation.querySelectorAll('button');
    keep.click();
    await vi.waitFor(() =>
      expect(document.activeElement).toBe(outcomeToggle(saved)),
    );
    expect(onUndoReflection).not.toHaveBeenCalled();

    undoButton().click();
    flushSync();
    changes.querySelector('.chat-activity__undo-confirm button').click();
    await vi.waitFor(() =>
      expect(changes.querySelector('.chat-activity__undo-confirm')).toBeNull(),
    );
    expect(onUndoReflection).toHaveBeenCalledExactlyOnceWith(saved);

    // An undone review lists what it took back and offers no second undo.
    outcomeToggle(undone).click();
    flushSync();
    expect(
      reviewChanges(undone).querySelector('.chat-activity__undo'),
    ).toBeNull();

    // A refused undo says which later change blocks it, in place.
    outcomeToggle(blocked).click();
    flushSync();
    const refusal = reviewChanges(blocked).querySelector('[role="alert"]');
    expect(refusal.textContent).toContain(
      'Nothing was undone: the User Memory entry “Prefers short answers.” was changed again later by you (',
    );
  });

  it("shows a Sub-Agent's full title, status details and remaining work when hovering anywhere on its row", async () => {
    const onSubAgentWorkWanted = vi.fn();
    openPanel({
      onSubAgentWorkWanted,
      subAgentWork: {
        'sub-a': {
          runId: 'run-a',
          model: 'test/reviewer',
          thinkingEffort: 'high',
          repliesToUser: false,
          running: [
            { kind: 'subagent', id: 'sub_inner', label: 'Inner worker' },
          ],
        },
      },
      timelineItems: [
        runItem([
          subAgentTask({
            id: 'a',
            agentId: 'alba',
            description: 'Module check',
            status: 'running',
          }),
        ]),
      ],
      subAgentStatuses: {
        'runTool:run-a': 'bash',
        'sessionRun:alba::session-a': 'run-a',
      },
    });

    vi.useFakeTimers();
    const row = rowContaining('alba');
    const entered = [row.querySelector('.chat-activity__task-description')];
    // Browsers send a separate non-bubbling pointerenter to every crossed
    // element, from the row down to the text under the pointer.
    while (entered[0] !== row) entered.unshift(entered[0].parentElement);
    for (const element of entered)
      element.dispatchEvent(new Event('pointerenter'));
    await vi.advanceTimersByTimeAsync(TOOLTIP_SHOW_DELAY_MS);

    const tooltipElement = document.getElementById('app-tooltip');
    expect(
      tooltipElement.querySelector('.app-tooltip__title')?.textContent,
    ).toBe(t('chat.toolState.running'));
    // The one-line title shows in full on hover.
    expect(
      tooltipElement.querySelector('.app-tooltip__text')?.textContent,
    ).toBe('Module check');
    const rows = tooltipRows();
    expect(rows.slice(0, 3)).toEqual([
      [t('chat.details.agent'), 'alba'],
      [t('chat.details.model'), 'test/reviewer'],
      [t('chat.details.thinkingEffort'), 'high'],
    ]);
    expect(rows.map(([label]) => label)).not.toContain(
      t('chat.details.replyTarget'),
    );
    expect(rows).toContainEqual([t('chat.details.latestTool'), 'bash']);
    expect(rows).toContainEqual([
      t('chat.details.runningSubAgent'),
      'Inner worker',
    ]);
    // Looking at the row asks for its current work.
    expect(onSubAgentWorkWanted).toHaveBeenCalledWith({
      tool: expect.objectContaining({ id: 'a' }),
    });
  });

  it('keeps a Sub-Agent whose Run ended running while commands below it run, and stops them from its row', async () => {
    const finished = subAgentTask({
      id: 'a',
      agentId: 'alba',
      status: 'completed',
    });
    const onStopSubAgentWork = vi.fn();
    const onCancelSubAgent = vi.fn();
    const devServer = { kind: 'command', id: 'cmd_dev', label: 'npm run dev' };
    openPanel({
      timelineItems: [runItem([finished])],
      subAgentCommands: { 'sub-a': [devServer] },
      // Its last inspection found the same command and a terminal.
      subAgentWork: {
        'sub-a': {
          running: [
            devServer,
            { kind: 'terminal', id: 'term_1', label: 'bash' },
          ],
        },
      },
      onStopSubAgentWork,
      onCancelSubAgent,
    });

    const row = rowContaining('alba');
    expect(row.closest('.chat-activity__group--running')).not.toBeNull();
    expect(row.querySelector('[data-status="running"]')).not.toBeNull();
    expect(row.querySelector('.chat-activity__task-time').textContent).toBe(
      `· ${t('chat.subAgentCommandsRunning')}`,
    );
    expect(
      row.querySelector('.chat-activity__task-link').getAttribute('aria-label'),
    ).toBe(
      t('chat.activity.taskAria', {
        agent: 'alba',
        status: status('commandsRunning'),
      }),
    );

    vi.useFakeTimers();
    row.dispatchEvent(new Event('pointerenter'));
    await vi.advanceTimersByTimeAsync(TOOLTIP_SHOW_DELAY_MS);
    const tooltipElement = document.getElementById('app-tooltip');
    expect(
      tooltipElement.querySelector('.app-tooltip__title')?.textContent,
    ).toBe(status('commandsRunning'));
    const details = tooltipRows();
    expect(details).toContainEqual([t('chat.details.openTerminal'), 'bash']);
    // The command its inspection found too shows once.
    expect(
      details.filter(([label]) => label === t('chat.details.runningCommand')),
    ).toEqual([[t('chat.details.runningCommand'), 'npm run dev']]);
    vi.useRealTimers();

    const stop = row.querySelector('[data-cancel-kind="subagent"]');
    expect(stop.getAttribute('aria-label')).toBe(
      t('chat.activity.stopSubAgentWorkAria', { agent: 'alba' }),
    );
    stop.click();
    await Promise.resolve();
    expect(onStopSubAgentWork).toHaveBeenCalledWith({ tool: finished });
    expect(onCancelSubAgent).not.toHaveBeenCalled();
  });

  it('shows the further of the live and durable command states, times and stop controls on panel rows', () => {
    const timing = {
      started_at: '2026-09-04T12:00:00+00:00',
      completed_at: '2026-09-04T12:00:01+00:00',
      duration_ms: 1000,
    };
    const onStopBackgroundCommand = vi.fn();
    openPanel({
      timelineItems: [
        runItem([
          backgroundCommandTask({
            id: 'stopped',
            command: 'npm run build',
            timing,
          }),
          backgroundCommandTask({
            id: 'ticking',
            command: 'npm run dev',
            timing,
          }),
          backgroundCommandTask({
            id: 'settled',
            command: 'npm run lint',
            timing,
          }),
          // The shell exited while a process it started still runs.
          backgroundCommandTask({
            id: 'lingering',
            command: 'npm run serve &',
            timing,
            result: {
              ok: true,
              error: null,
              data: {
                status: 'exited',
                exit_code: 0,
                command_id: 'cmd_lingering',
                still_running: ['node (PID 4242)'],
                output: '',
              },
              artifacts: [],
            },
          }),
        ]),
      ],
      backgroundCommandStatuses: {
        cmd_stopped: commandState('running'),
        cmd_ticking: commandState('running'),
        cmd_settled: commandState('completed'),
        cmd_lingering: commandState('completed', true),
      },
      // An end beats a running, whichever of the two reports it.
      commandStatuses: {
        cmd_stopped: commandState('stopped'),
        cmd_settled: commandState('running'),
      },
      reflectionTasks: [],
      onStopBackgroundCommand,
    });

    const stoppedRow = rowContaining('npm run build');
    expect(
      stoppedRow.querySelector('[data-status="cancelled"]'),
    ).not.toBeNull();
    expect(
      stoppedRow.querySelector('.chat-activity__task-time').textContent,
    ).toContain(t('chat.toolCancelled'));
    expect(
      rowContaining('npm run lint').querySelector('[data-status="success"]'),
    ).not.toBeNull();
    // The running row ticks from the panel's own clock, so only its presence
    // is asserted.
    const runningRow = rowContaining('npm run dev');
    expect(runningRow.querySelector('[data-status="running"]')).not.toBeNull();
    expect(
      runningRow.querySelector('.chat-activity__task-time'),
    ).not.toBeNull();
    // Processes left running count as running work and can be stopped.
    const lingeringRow = rowContaining('npm run serve &');
    expect(
      lingeringRow.closest('.chat-activity__group--running'),
    ).not.toBeNull();
    expect(lingeringRow.getAttribute('aria-label')).toBe(
      t('chat.activity.commandTaskAria', {
        command: 'npm run serve &',
        status: status('stillRunning'),
      }),
    );
    expect(
      lingeringRow.querySelector('.chat-activity__task-time').textContent,
    ).toBe(
      `· ${t('chat.commandWithProcesses', { outcome: t('chat.commandOutcomeWithCode', { status: t('chat.toolState.success'), code: 0 }), processes: t('chat.toolStillRunning') })}`,
    );
    expect(
      [...document.querySelectorAll('[data-cancel-kind="command"]')].map(
        (button) => button.closest('.chat-activity__task-row'),
      ),
    ).toEqual(expect.arrayContaining([runningRow, lingeringRow]));
    expect(
      document.querySelectorAll('[data-cancel-kind="command"]'),
    ).toHaveLength(2);
    lingeringRow.querySelector('[data-cancel-kind="command"]').click();
    expect(onStopBackgroundCommand).toHaveBeenCalledWith({
      commandId: 'cmd_lingering',
    });
  });

  describe('command output', () => {
    const REFRESH_MS = 2000;
    const runningCommand = (props = {}) => ({
      timelineItems: [
        runItem([backgroundCommandTask({ id: 'dev', command: 'npm run dev' })]),
      ],
      backgroundCommandStatuses: { cmd_dev: commandState('running') },
      ...props,
    });
    const outputToggle = () =>
      [...document.querySelectorAll('button')].find(
        (button) =>
          button.getAttribute('aria-label') ===
          t('chat.activity.commandOutput.aria', { command: 'npm run dev' }),
      );
    const outputView = () => {
      const id = outputToggle().getAttribute('aria-controls');
      return id ? document.getElementById(id) : null;
    };
    const shownOutput = () =>
      outputView()?.querySelector('pre')?.textContent ?? null;
    const settle = async (ms = 0) => {
      await vi.advanceTimersByTimeAsync(ms);
      flushSync();
    };

    beforeEach(() => {
      vi.useFakeTimers();
    });

    it('reads the output when opened and every 2 seconds while the command runs, until closed or unmounted', async () => {
      const load = vi.fn(async () => ({
        ok: true,
        status: 'running',
        output: `line ${load.mock.calls.length}`,
      }));
      openPanel(runningCommand({ onLoadCommandOutput: load }));

      expect(outputToggle().getAttribute('aria-expanded')).toBe('false');
      expect(outputView()).toBeNull();
      outputToggle().click();
      await settle();

      expect(outputToggle().getAttribute('aria-expanded')).toBe('true');
      expect(load).toHaveBeenCalledWith('cmd_dev');
      expect(shownOutput()).toBe('line 1');
      await settle(REFRESH_MS);
      expect(load).toHaveBeenCalledTimes(2);
      expect(shownOutput()).toBe('line 2');

      outputToggle().click();
      await settle(REFRESH_MS * 3);
      expect(outputView()).toBeNull();
      expect(load).toHaveBeenCalledTimes(2);

      outputToggle().click();
      await settle();
      expect(load).toHaveBeenCalledTimes(3);
      await unmount(mountedComponent);
      mountedComponent = null;
      await vi.advanceTimersByTimeAsync(REFRESH_MS * 3);
      expect(load).toHaveBeenCalledTimes(3);
    });

    it('stops reading once nothing of the command runs and keeps its final output', async () => {
      const load = vi
        .fn()
        .mockResolvedValueOnce({ ok: true, status: 'running', output: '' })
        .mockResolvedValueOnce({
          ok: true,
          status: 'completed',
          stillRunning: true,
          output: 'serving',
        })
        .mockResolvedValue({ ok: true, status: 'completed', output: 'done' });
      openPanel(runningCommand({ onLoadCommandOutput: load }));

      outputToggle().click();
      await settle();
      expect(outputView().textContent).toContain(
        t('chat.activity.commandOutput.empty'),
      );
      await settle(REFRESH_MS);
      expect(shownOutput()).toBe('serving');
      await settle(REFRESH_MS);
      await settle(REFRESH_MS * 3);

      expect(load).toHaveBeenCalledTimes(3);
      expect(shownOutput()).toBe('done');
    });

    it('shows a failed read in place and stops for a command the server no longer knows', async () => {
      const load = vi
        .fn()
        .mockResolvedValueOnce({ ok: false, error: 'Offline', gone: false })
        .mockResolvedValue({ ok: false, error: 'Unknown', gone: true });
      openPanel(runningCommand({ onLoadCommandOutput: load }));

      outputToggle().click();
      await settle();
      expect(outputView().querySelector('[role="alert"]').textContent).toBe(
        t('chat.activity.commandOutput.loadError', { message: 'Offline' }),
      );

      // While the command runs, the next read tries again.
      await settle(REFRESH_MS);
      await settle(REFRESH_MS * 3);
      expect(load).toHaveBeenCalledTimes(2);
      expect(outputView().querySelector('[role="alert"]')).toBeNull();
      expect(outputView().textContent).toContain(
        t('chat.activity.commandOutput.gone'),
      );
    });
  });
});
