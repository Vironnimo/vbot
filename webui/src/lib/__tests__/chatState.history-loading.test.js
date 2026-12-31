import { describe, expect, it, vi } from 'vitest';
import { applyRunOutputMeasurements } from '../chatState/sessionState.js';
import { applyTimelineEvent } from '../chatTimeline.js';
import { createRunEventFeed } from '../runEventFeed.svelte.js';
import {
  assistantRun,
  messageItem,
  outputItem,
  toolItem,
} from '../../components/__tests__/timelineItems.support.js';
import {
  appendRunEvent,
  setAgents,
  selectAgent,
  ensureSessionState,
  startRun,
  visibleTimelineItemsForRender,
} from '../chatState.js';
import {
  applyOutputSnapshot,
  countTimelineTextOccurrences,
  deferred,
  reflectionRun,
  runServerEvent,
  setupController,
} from './chatState.support.js';

describe('History reads', () => {
  it.each(['linked', 'other'])(
    'adopts a prepared page only while its Session is current after a change to %s',
    async (changedSession) => {
      const loadChatHistory = vi
        .fn()
        .mockResolvedValueOnce({
          messages: [{ id: 'early', role: 'assistant', content: 'Early' }],
        })
        .mockResolvedValueOnce({
          messages: [{ id: 'current', role: 'assistant', content: 'Current' }],
        });
      const { chatState, controller } = setupController({
        operationOverrides: { loadChatHistory },
      });
      controller.applySessionInvalidations([]);
      controller.prepareLinkedHistory({
        agentId: 'alpha',
        sessionId: 'linked',
        preload: true,
      });
      controller.applySessionInvalidations([
        {
          id: 1,
          scope: {
            agent_id: 'alpha',
            session_id: changedSession,
            history: 'appended',
          },
        },
      ]);
      await controller.loadHistoryForSession('alpha', 'linked');
      const [message] = ensureSessionState(
        chatState,
        'alpha',
        'linked',
      ).messages;
      expect(message.id).toBe(
        changedSession === 'linked' ? 'current' : 'early',
      );
      expect(loadChatHistory).toHaveBeenCalledTimes(
        changedSession === 'linked' ? 2 : 1,
      );
      controller.destroy();
    },
  );

  it('search jumps page contiguously and only reveal the latest target', async () => {
    const page = deferred();
    const hit = (id) => ({
      message_id: id,
      role: 'user',
      sequence: id === 'near' ? 3 : 1,
    });
    const row = (id) => messageItem({ id, role: 'user', content: id });
    const loadChatHistory = vi
      .fn()
      .mockResolvedValueOnce({
        items: [row('last')],
        next_before: 'c2',
        has_more: true,
      })
      .mockReturnValueOnce(page.promise)
      .mockResolvedValueOnce({ items: [row('old')], has_more: false });
    const { chatState, controller } = setupController({
      operationOverrides: { loadChatHistory },
    });
    await controller.loadHistoryForSession('alpha', 'one');
    const session = ensureSessionState(chatState, 'alpha', 'one');
    const reveal = vi.fn().mockResolvedValue(true);
    controller.search.open(session);
    const stale = controller.search.select(hit('near'), reveal);
    const latest = controller.search.select(hit('old'), reveal);
    page.resolve({ items: [row('near')], has_more: true, next_before: 'c1' });
    expect(await stale).toBe(false);
    expect(await latest).toBe(true);
    expect(
      loadChatHistory.mock.calls
        .slice(1)
        .map(([{ before, limit }]) => [before, limit]),
    ).toEqual([
      ['c2', 500],
      ['c1', 500],
    ]);
    expect(reveal).toHaveBeenCalledTimes(1);
    expect(reveal.mock.calls[0][0].hit).toEqual(hit('old'));
    expect(session.timelineItems.map((row) => row.id)).toEqual([
      'old',
      'near',
      'last',
    ]);
  });

  const gap = {
    type: 'history_gap',
    id: 'gap',
    run_id: 'one',
    before: 'fresh',
  };
  const fresh = outputItem('Fresh', { id: 'fresh', position: 5 });
  const windowed = {
    history_generation: 'g',
    items: [assistantRun('one', [gap, fresh])],
  };
  const children = {
    run_id: 'one',
    history_generation: 'g',
    before: 'fresh',
    items: [outputItem('Old', { id: 'old', position: 4, messageId: 'old' })],
  };
  const childHit = {
    run_id: 'one',
    message_id: 'old',
    role: 'assistant',
    sequence: 4,
  };

  it.each(['unique', 'repeated'])(
    'reconciles a live prefix with a %s Steer id and pages repeated answers only on search',
    async (steerId) => {
      const answer = (id, position) =>
        outputItem(id, {
          id,
          position,
          messageId: 'same',
        });
      const first = answer('first', 0);
      const steer = {
        type: 'user_message',
        id: 'steer',
        position: 1,
        message: { role: 'user', id: steerId, content: 'Steer' },
      };
      const second = answer('second', 2);
      const tool = toolItem({ id: 'tool', position: 3, result: { ok: true } });
      const last = answer('last', 4);
      const stored = {
        ...steer.message,
        history_run_id: 'one',
        history_sequence: 11,
        editable: true,
      };
      const storedAnswer = (child, history_sequence) => ({
        ...child,
        messages: [{ id: 'same', role: 'assistant', history_sequence }],
      });
      const loadTimelineChildren = vi.fn().mockResolvedValue({
        ...children,
        before: 'tool',
        items: [
          storedAnswer(first, 10),
          { ...steer, message: stored },
          storedAnswer(second, 12),
        ],
      });
      const { chatState, controller } = setupController({
        operationOverrides: {
          loadTimelineChildren,
          loadChatHistory: vi.fn().mockResolvedValue({
            history_generation: 'g',
            messages: [
              {
                ...stored,
                history_sequence: 9,
                id: 'repeated',
                editable: false,
              },
              stored,
            ],
            items: [
              assistantRun(
                'one',
                [
                  { ...gap, before: 'last', remaining: 4, position: -1 },
                  storedAnswer(last, 14),
                ],
                { source: 'history', status: 'completed', window_start: 4 },
              ),
            ],
          }),
        },
      });
      const session = ensureSessionState(chatState, 'alpha', 'one');
      session.timelineItems = [
        assistantRun('one', [first, steer, second, tool, last]),
      ];
      await controller.loadHistoryForSession('alpha', 'one');
      expect(loadTimelineChildren).not.toHaveBeenCalled();
      const held = session.timelineItems[0].items;
      if (steerId === 'unique') {
        expect(held[0]).toBe(first);
        expect(held[1].message).toEqual(stored);
      } else {
        expect(held[0]).toMatchObject({
          type: 'history_gap',
          before: 'second',
          remaining: 2,
        });
      }
      expect(held).toContainEqual(second);
      const reveal = vi.fn().mockResolvedValue(true);
      controller.search.open(session);
      const hit = { ...childHit, sequence: 12, message_id: 'same' };
      expect(await controller.search.select(hit, reveal)).toBe(true);
      expect(loadTimelineChildren).toHaveBeenCalledTimes(1);
      expect(loadTimelineChildren.mock.calls[0][0].before).toBe('tool');
      expect(reveal.mock.calls[0][0].itemId).toBe('second');
      expect(session.timelineItems[0].items[1].message).toEqual(stored);
    },
  );

  it('shares a Run page with search and retries its own error without touching other actions', async () => {
    const loadTimelineChildren = vi
      .fn()
      .mockRejectedValueOnce(new Error('offline'))
      .mockResolvedValueOnce({
        ...children,
        items: [
          {
            ...children.items[0],
            messages: [{ id: 'old', role: 'assistant', history_sequence: 4 }],
          },
        ],
      });
    const { chatState, controller } = setupController({
      operationOverrides: {
        loadTimelineChildren,
        loadChatHistory: vi
          .fn()
          .mockResolvedValueOnce({
            ...windowed,
            items: [assistantRun('one', [gap, { ...fresh, messageId: 'old' }])],
          })
          .mockResolvedValueOnce({ ...windowed, history_reset: true }),
      },
    });
    await controller.loadHistoryForSession('alpha', 'one');
    const session = ensureSessionState(chatState, 'alpha', 'one');
    session.actionError = 'unrelated';
    controller.search.open(session);
    const reveal = vi.fn().mockResolvedValue(true);
    const reading = controller.loadRunHistory(session, gap);
    expect(await controller.search.select(childHit, reveal)).toBe(false);
    expect(await reading).toBe(false);
    expect(loadTimelineChildren).toHaveBeenCalledTimes(1);
    expect(controller.runHistoryError(session, gap)).toBe('offline');
    expect(controller.search.error).toBe('offline');
    expect(session.actionError).toBe('unrelated');

    const retry = controller.search.select(childHit, reveal);
    expect(controller.runHistoryError(session, gap)).toBe('');
    expect(await retry).toBe(true);
    expect(reveal.mock.calls[0][0].itemId).toBe('old');
    expect(controller.runHistoryError(session, gap)).toBe('');
    expect(controller.search.error).toBe('');
    expect(session.actionError).toBe('unrelated');
    expect(session.timelineItems[0].items.map((item) => item.id)).toEqual([
      'old',
      'fresh',
    ]);
    await controller.loadHistoryForSession('alpha', 'one');
    expect(session.timelineItems[0].items[0]).toEqual(gap);
    expect(controller.runHistoryError(session, gap)).toBe('');
  });

  it.each(['completion', 'reconnect', 'text patch'])(
    'uses the Run page from the current snapshot after a %s at the same cursor',
    async (change) => {
      const pending = deferred();
      const tool = { id: 'first', position: 4 };
      const loadTimelineChildren = vi
        .fn()
        .mockReturnValueOnce(pending.promise)
        .mockResolvedValueOnce({
          ...children,
          items: [toolItem({ ...tool, result: 'done' })],
        });
      const { chatState, controller } = setupController({
        operationOverrides: {
          loadTimelineChildren,
          loadChatHistory: vi
            .fn()
            .mockResolvedValueOnce({
              ...windowed,
              active_run: { run_id: 'one' },
              timeline_sequence: 1,
              next_after: 'initial',
            })
            .mockResolvedValueOnce({
              ...windowed,
              incremental: true,
              runs: [{ run_id: 'one', complete: true }],
              replace_run_ids: ['one'],
              items: [
                assistantRun('one', [{ ...gap }, fresh], {
                  status: 'completed',
                }),
              ],
            }),
        },
      });
      await controller.loadHistoryForSession('alpha', 'one');
      const session = ensureSessionState(chatState, 'alpha', 'one');
      const reading = controller.loadRunHistory(session, gap);
      const event = { run_id: 'one', history_generation: 'g', sequence: 2 };
      if (change === 'completion') {
        await controller.loadHistoryForSession('alpha', 'one');
      } else if (change === 'reconnect') {
        expect(
          applyTimelineEvent(session, 'timeline_snapshot', {
            ...event,
            items: [assistantRun('one', [{ ...gap }, fresh])],
          }),
        ).toBe(true);
      } else {
        expect(
          applyTimelineEvent(session, 'timeline_update', {
            ...event,
            base_sequence: 1,
            run: { id: session.timelineItems[0].id },
            child_updates: [{ id: fresh.id, append: { content: '!' } }],
          }),
        ).toBe(true);
      }
      pending.resolve({ ...children, items: [toolItem(tool)] });
      expect(await reading).toBe(true);
      expect(loadTimelineChildren).toHaveBeenCalledTimes(
        change === 'text patch' ? 1 : 2,
      );
      const [run] = session.timelineItems;
      expect(run.tools[0].finished).toBe(change !== 'text patch');
      if (change === 'text patch')
        expect(run.outputs[0].content).toBe('Fresh!');
    },
  );

  it('leaves a retryable Run gap if snapshots repeatedly overtake the read', async () => {
    const loadTimelineChildren = vi.fn().mockResolvedValue(children);
    const { chatState, controller } = setupController({
      operationOverrides: {
        loadChatHistory: vi.fn().mockResolvedValue(windowed),
        loadTimelineChildren,
      },
    });
    await controller.loadHistoryForSession('alpha', 'one');
    const session = ensureSessionState(chatState, 'alpha', 'one');
    for (const sequence of [1, 2, 3]) {
      loadTimelineChildren.mockImplementationOnce(async () => {
        applyTimelineEvent(session, 'timeline_snapshot', {
          run_id: 'one',
          sequence,
          items: windowed.items,
        });
        throw new Error('obsolete');
      });
    }
    expect(await controller.loadRunHistory(session, gap)).toBe(false);
    expect(controller.runHistoryError(session, gap)).toBeTruthy();
    expect(controller.runHistoryError(session, gap)).not.toContain('obsolete');
    expect(await controller.loadRunHistory(session, gap)).toBe(true);
    expect(controller.runHistoryError(session, gap)).toBe('');
  });

  it.each(['success', 'failure'])(
    'ignores a late child page %s once its Run gap is gone',
    async (outcome) => {
      const pending = deferred();
      const loadTimelineChildren = vi.fn().mockReturnValue(pending.promise);
      const { chatState, controller } = setupController({
        operationOverrides: {
          loadTimelineChildren,
          loadChatHistory: vi
            .fn()
            .mockResolvedValueOnce(windowed)
            .mockResolvedValueOnce({
              history_generation: 'g',
              items: [assistantRun('one', [{ ...fresh, messageId: 'old' }])],
            }),
        },
      });
      await controller.loadHistoryForSession('alpha', 'one');
      const session = ensureSessionState(chatState, 'alpha', 'one');
      const reading = controller.loadRunHistory(session, gap);
      controller.search.open(session);
      const jump = controller.search.select(childHit, async () => true);
      await controller.loadHistoryForSession('alpha', 'one');
      if (outcome === 'success') pending.resolve(children);
      else pending.reject(new Error('stale'));
      expect(await reading).toBe(false);
      expect(await jump).toBe(true);
      expect(await controller.loadRunHistory(session, gap)).toBe(false);
      expect(loadTimelineChildren).toHaveBeenCalledTimes(1);
      expect(controller.runHistoryError(session, gap)).toBe('');
      expect(session.actionError).toBe('');
      expect(session.timelineItems[0].items.map((item) => item.id)).toEqual([
        'fresh',
      ]);
    },
  );

  it.each([
    ['Session', 'destruction'],
    ['Run', 'destruction'],
    ['Session', 'rename'],
    ['Run', 'rename'],
  ])('ignores an older %s page after %s', async (kind, change) => {
    const pending = deferred();
    const initial = { id: 'initial', role: 'user', content: 'Initial' };
    const { chatState, controller } = setupController({
      operationOverrides: {
        loadTimelineChildren: vi.fn().mockReturnValue(pending.promise),
        loadChatHistory: vi
          .fn()
          .mockResolvedValueOnce({
            ...windowed,
            messages: [initial],
            has_more: true,
            next_before: 'before',
          })
          .mockReturnValueOnce(pending.promise),
      },
    });
    await controller.loadHistoryForSession('alpha', 'one');
    const session = ensureSessionState(chatState, 'alpha', 'one');
    const reading =
      kind === 'Session'
        ? controller.loadOlderHistory(session)
        : controller.loadRunHistory(session, gap);
    if (change === 'destruction') controller.destroy();
    else {
      controller.renameAgent('alpha', 'beta');
      controller.renameAgent('beta', 'alpha');
    }
    pending.resolve({
      ...children,
      messages: [{ id: 'old', role: 'user', content: 'Old' }],
    });

    expect(await reading).toBe(false);
    expect(session.loadingOlderHistory).toBe(false);
    expect(session.messages).toEqual([initial]);
    expect(session.timelineItems[0].items.map((item) => item.id)).toEqual([
      'gap',
      'fresh',
    ]);
  });

  it('evicts departed histories while retaining their Queue state', async () => {
    const { chatState, controller } = setupController({
      operationOverrides: {
        loadChatHistory: vi.fn().mockImplementation(async ({ session_id }) => ({
          has_more: true,
          next_before: 'before',
          messages: [{ id: session_id, role: 'user', content: 'Saved' }],
          items: [
            messageItem({ id: session_id, role: 'user', content: 'Saved' }),
          ],
        })),
      },
    });
    for (let i = 0; i < 10; i++) {
      if (i === 0) {
        const session = ensureSessionState(chatState, 'alpha', 'session-0');
        await controller.reconcileRunSession(session, 'completed');
      } else {
        await controller.loadHistoryForSession('alpha', `session-${i}`);
      }
      ensureSessionState(chatState, 'alpha', `session-${i}`).queue = [
        { id: `queued-${i}` },
      ];
    }
    const first = chatState.sessions['alpha::session-0'];
    expect(first.timelineItems).toEqual([]);
    expect(first.historyLoaded).toBe(false);
    expect(first.hasOlderHistory).toBe(false);
    expect(await controller.loadOlderHistory(first)).toBe(false);
    expect(first.queue).toEqual([{ id: 'queued-0' }]);
    expect(chatState.sessions['alpha::session-9'].timelineItems).toHaveLength(
      1,
    );
  });

  it('releases a departed History load on a draft and ignores its late completion', async () => {
    const old = deferred();
    const next = deferred();
    const queue = deferred();
    const listQueue = vi.fn().mockReturnValue(queue.promise);
    let displayed = 'alpha';
    const { chatState, controller } = setupController({
      isDisplayedSession: (agent) => agent === displayed,
      operationOverrides: {
        listQueue,
        loadChatHistory: vi
          .fn()
          .mockReturnValueOnce(old.promise)
          .mockReturnValueOnce(next.promise),
      },
    });
    setAgents(chatState, [
      { id: 'alpha', current_session_id: 'one' },
      { id: 'beta', current_session_id: '' },
    ]);
    const first = controller.loadHistoryForSession('alpha', 'one');
    expect(listQueue).toHaveBeenCalledWith('alpha', 'one');
    expect(chatState.loadingHistory).toBe(true);
    displayed = 'beta';
    selectAgent(chatState, 'beta');
    await controller.loadCurrentHistory();
    expect(chatState.loadingHistory).toBe(false);
    displayed = 'gamma';
    const second = controller.loadHistoryForSession('gamma', 'two');
    old.resolve({ messages: [] });
    await first;
    expect(chatState.loadingHistory).toBe(true);
    next.resolve({ messages: [] });
    await second;
    expect(chatState.loadingHistory).toBe(false);
    queue.resolve({ items: [] });
  });
  it('keeps Session facts and an in-flight reflection read across an unchanged incremental read', async () => {
    const policy = { enabled: true, trigger: { type: 'context_ratio' } };
    const loadChatHistory = vi
      .fn()
      .mockResolvedValueOnce({
        messages: [{ id: 'reply', role: 'assistant', content: 'Hello' }],
        history_generation: 'g1',
        next_after: 'cursor-1',
        incremental: false,
        session_usage: { input_tokens: 10 },
        last_usage: { input_tokens: 8 },
        context_usage: { used_tokens: 5 },
        compaction_policy: policy,
        background_command_statuses: { cmd_one: 'completed' },
        background_commands_still_running: ['cmd_one'],
        background_command_processes: {
          cmd_one: { processes: ['node (pid 7)'], observed_at: 2 },
        },
      })
      .mockResolvedValueOnce({
        messages: [],
        history_generation: 'g1',
        next_after: 'cursor-1',
        incremental: true,
        history_reset: false,
        runs: [],
      });
    const reflections = deferred();
    const { chatState, controller, listQueue } = setupController({
      operationOverrides: {
        loadChatHistory,
        getSessionWork: async () => ({
          background_work_running: true,
          running: [
            {
              kind: 'command',
              id: 'cmd_child',
              session_id: 'child',
              subagent_id: 'sub_child',
              direct_subagent_id: 'sub_child',
              label: 'Build',
              status: 'running',
            },
          ],
        }),
        loadReflectionRuns: vi.fn().mockReturnValue(reflections.promise),
      },
      isDisplayedSession: () => true,
    });
    await controller.loadHistoryForSession('alpha', 'source');
    const source = chatState.sessions['alpha::source'];
    controller.applyConnectionSnapshot({ active_runs: [] });

    await controller.loadHistoryForSession('alpha', 'source');
    reflections.resolve({
      history_generation: 'g1',
      reflection_runs: [reflectionRun()],
    });
    await vi.waitFor(() =>
      expect(source.reflectionTasks['review-one']?.status).toBe('completed'),
    );

    expect(loadChatHistory).toHaveBeenLastCalledWith({
      agent_id: 'alpha',
      session_id: 'source',
      limit: 500,
      child_limit: 100,
      after: 'cursor-1',
    });
    expect(source.messages.map((message) => message.id)).toEqual(['reply']);
    expect(source.sessionUsage).toEqual({ input_tokens: 10 });
    expect(source.usage).toEqual({ input_tokens: 8 });
    expect(source.contextUsage).toEqual({ used_tokens: 5 });
    expect(source.compactionPolicy).toBe(policy);
    expect(source.backgroundCommandStatuses).toEqual({
      cmd_one: {
        status: 'completed',
        stillRunning: true,
        processes: ['node (pid 7)'],
        processesObservedAt: 2,
      },
    });

    // A policy refreshed from another window while History is in flight must
    // not be overwritten by that older snapshot; its messages still apply.
    const pendingHistory = deferred();
    loadChatHistory.mockReturnValueOnce(pendingHistory.promise);
    startRun(source, { run_id: 'run-live' });
    const loading = controller.loadHistoryForSession('alpha', 'source');
    const changedPolicy = { ...policy, enabled: false };
    controller.applySessionCompactionPolicy('alpha', 'source', changedPolicy);
    controller.syncSessionWork(source);
    await vi.waitFor(() =>
      expect(source.subAgentBackgroundCommands).toHaveLength(1),
    );
    appendRunEvent(source, {
      type: 'model_step_usage',
      run_id: 'run-live',
      sequence: 1,
      payload: {
        usage: { input_tokens: 20 },
        session_usage: { input_tokens: 30 },
        run_usage: { input_tokens: 25 },
        context_usage: { used_tokens: 25, context_window: 100 },
      },
    });
    pendingHistory.resolve({
      messages: [{ id: 'next', role: 'assistant', content: 'Next' }],
      incremental: true,
      compaction_policy: policy,
      subagent_background_commands: [],
      last_usage: { input_tokens: 12 },
      run_usage: { input_tokens: 12 },
      session_usage: { input_tokens: 12 },
      context_usage: { used_tokens: 7, context_window: 100 },
      active_run: { run_id: 'run-live' },
    });
    await loading;
    expect(source.compactionPolicy).toBe(changedPolicy);
    expect(source.subAgentBackgroundCommands[0].commandId).toBe('cmd_child');
    expect(source.usage).toEqual({ input_tokens: 20 });
    expect(source.sessionUsage).toEqual({ input_tokens: 30 });
    expect(source.runUsage).toEqual({ input_tokens: 25 });
    expect(source.contextUsage).toEqual({
      used_tokens: 25,
      context_window: 100,
    });
    expect(source.messages.at(-1).id).toBe('next');

    const replacement = deferred();
    const formerQueue = deferred();
    listQueue
      .mockReturnValueOnce(formerQueue.promise)
      .mockResolvedValueOnce({ items: [{ id: 'current', content: 'New' }] });
    loadChatHistory.mockReturnValueOnce(replacement.promise);
    const replacing = controller.loadHistoryForSession('alpha', 'source');
    appendRunEvent(source, {
      type: 'model_step_usage',
      run_id: 'run-live',
      sequence: 2,
      payload: {
        usage: { input_tokens: 40 },
        session_usage: { input_tokens: 70 },
        context_usage: { used_tokens: 50 },
      },
    });
    replacement.resolve({
      messages: [],
      history_generation: 'g2',
      last_usage: null,
      session_usage: { input_tokens: 0 },
      context_usage: null,
    });
    await replacing;
    formerQueue.resolve({ items: [{ id: 'former', content: 'Stale' }] });
    await formerQueue.promise;
    expect(source.queue.map((item) => item.id)).toEqual(['current']);
    expect(source.subAgentBackgroundCommands).toEqual([]);
    expect(source.usage).toBeNull();
    expect(source.sessionUsage).toEqual({ input_tokens: 0 });
    expect(source.runUsage).toBeNull();
    expect(source.contextUsage).toBeNull();
  });

  it('folds background status deltas, the newest still-running lists and Run records across incremental pages', async () => {
    const loadChatHistory = vi
      .fn()
      .mockResolvedValueOnce({
        messages: [],
        history_generation: 'g1',
        next_after: 'cursor-1',
        incremental: false,
        context_usage: { used_tokens: 5 },
        background_command_statuses: {
          cmd_one: 'running',
          cmd_two: 'running',
        },
        background_commands_still_running: [],
        subagent_background_commands: [
          subAgentCommand('cmd_child', 'session-child'),
        ],
      })
      .mockResolvedValueOnce({
        messages: [],
        history_generation: 'g1',
        next_after: 'cursor-2',
        incremental: true,
        has_newer: true,
        session_usage: { input_tokens: 13 },
        context_usage: { used_tokens: 7 },
        last_usage: { input_tokens: 11 },
        background_command_statuses: { cmd_one: 'completed' },
        background_commands_still_running: ['cmd_one'],
        subagent_background_commands: [
          subAgentCommand('cmd_child', 'session-child'),
        ],
        runs: [{ run_id: 'run-one', status: 'completed' }],
      })
      .mockResolvedValueOnce({
        messages: [],
        history_generation: 'g1',
        next_after: 'cursor-3',
        incremental: true,
        context_usage: null,
        background_command_statuses: { cmd_two: 'failed' },
        background_commands_still_running: [],
        subagent_background_commands: [
          subAgentCommand('cmd_grandchild', 'session-grandchild'),
          { subagent_id: 'sub_child', command_id: 'cmd_without_session' },
        ],
        runs: [{ run_id: 'run-two', status: 'failed' }],
      });
    const { chatState, controller } = setupController({
      operationOverrides: { loadChatHistory },
    });
    await controller.loadHistoryForSession('alpha', 'source');
    await controller.loadHistoryForSession('alpha', 'source');

    const source = chatState.sessions['alpha::source'];
    expect(loadChatHistory).toHaveBeenCalledTimes(3);
    expect(source.historyAfter).toBe('cursor-3');
    expect(source.usage).toEqual({ input_tokens: 11 });
    expect(source.sessionUsage).toEqual({ input_tokens: 13 });
    expect(source.backgroundCommandStatuses).toEqual({
      cmd_one: { status: 'completed', stillRunning: false },
      cmd_two: { status: 'failed', stillRunning: false },
    });
    // What the Sub-Agents below still run is listed in full each time.
    expect(source.subAgentBackgroundCommands).toEqual([
      {
        subAgentId: 'sub_child',
        sessionId: 'session-grandchild',
        commandId: 'cmd_grandchild',
        label: 'npm run dev',
      },
    ]);
    expect(Object.keys(source.historyRuns).sort()).toEqual([
      'run-one',
      'run-two',
    ]);
    // A page that read the context and found none clears it.
    expect(source.contextUsage).toBeNull();
  });

  it('keeps durable Run order when a live Run settles during cursor catch-up', async () => {
    const batch = (runId, extra = {}) => ({
      next_after: runId,
      incremental: true,
      has_newer: true,
      runs: [{ run_id: runId, status: 'completed' }],
      items: [assistantRun(runId, [])],
      replace_run_ids: [runId],
      ...extra,
    });
    const loadChatHistory = vi
      .fn()
      .mockResolvedValueOnce({ items: [], next_after: 'start' })
      .mockResolvedValueOnce(
        batch('a', {
          active_run: { run_id: 'c' },
          items: [assistantRun('a', []), assistantRun('c', [])],
          replace_run_ids: ['a', 'c'],
        }),
      )
      .mockResolvedValueOnce(batch('b'))
      .mockResolvedValueOnce(batch('c', { has_newer: false }));
    const { chatState, controller } = setupController({
      operationOverrides: { loadChatHistory },
    });
    await controller.loadHistoryForSession('alpha', 'one');
    await controller.loadHistoryForSession('alpha', 'one');
    const session = ensureSessionState(chatState, 'alpha', 'one');
    expect(session.timelineItems.map((item) => item.runId)).toEqual([
      'a',
      'b',
      'c',
    ]);
    expect(session.historyAfter).toBe('c');
  });

  it.each([
    ['gap', true],
    ['epoch_changed', true],
    ['resumed', false],
  ])(
    'after a %s reconnect, reads the shown History on only when it may have missed an end',
    async (replayStatus, readOn) => {
      const loadChatHistory = vi
        .fn()
        .mockResolvedValueOnce({
          messages: [{ id: 'reply', role: 'assistant', content: 'Hello' }],
          history_generation: 'g1',
          next_after: 'cursor-1',
          next_before: 'before-1',
          has_more: true,
          incremental: false,
          background_command_statuses: {
            cmd_one: 'running',
            cmd_two: 'running',
            cmd_three: 'completed',
          },
          background_commands_still_running: [],
        })
        .mockResolvedValueOnce({
          messages: [{ id: 'older', role: 'user', content: 'Hi' }],
          has_more: false,
        })
        // vBot restarted while cmd_one ran; it reports every live command.
        .mockResolvedValueOnce({
          messages: [],
          history_generation: 'g1',
          next_after: 'cursor-1',
          incremental: true,
          history_reset: false,
          runs: [],
          background_command_statuses: { cmd_two: 'running' },
          background_commands_still_running: [],
        });
      const loadReflectionRuns = vi
        .fn()
        .mockResolvedValue({ reflection_runs: [] });
      const { chatState, controller } = setupController({
        operationOverrides: { loadChatHistory, loadReflectionRuns },
        isDisplayedSession: () => true,
      });
      await controller.loadHistoryForSession('alpha', 'shown');
      const shown = chatState.sessions['alpha::shown'];
      await controller.loadOlderHistory(shown);
      loadReflectionRuns.mockClear();

      controller.applyConnectionSnapshot({
        replay_status: replayStatus,
        active_runs: [],
      });
      // Reconnect restores Reflections independently of the incremental read.
      await vi.waitFor(() => expect(loadReflectionRuns).toHaveBeenCalled());
      if (readOn) {
        await vi.waitFor(() =>
          expect(shown.backgroundCommandStatuses.cmd_one.status).toBe('ended'),
        );
        expect(loadChatHistory).toHaveBeenLastCalledWith({
          agent_id: 'alpha',
          session_id: 'shown',
          limit: 500,
          child_limit: 100,
          after: 'cursor-1',
        });
      } else {
        expect(loadChatHistory).toHaveBeenCalledTimes(2);
      }
      expect(shown.backgroundCommandStatuses).toEqual({
        cmd_one: { status: readOn ? 'ended' : 'running', stillRunning: false },
        cmd_two: { status: 'running', stillRunning: false },
        cmd_three: { status: 'completed', stillRunning: false },
      });
      // The older pages the user loaded stay.
      expect(shown.messages.map((message) => message.id)).toEqual([
        'older',
        'reply',
      ]);
    },
  );

  it('syncs from the cursor without discarding previously loaded older pages', async () => {
    const loadChatHistory = vi
      .fn()
      .mockResolvedValueOnce({
        history_generation: 'g',
        next_after: 'after-2',
        messages: [
          { id: 'two', role: 'user', content: 'Two', history_sequence: 1 },
        ],
        has_more: true,
        next_before: 'before-1',
      })
      .mockResolvedValueOnce({
        history_generation: 'g',
        messages: [
          { id: 'one', role: 'user', content: 'One', history_sequence: 0 },
        ],
        has_more: false,
      })
      .mockResolvedValueOnce({
        history_generation: 'g',
        next_after: 'after-3',
        incremental: true,
        has_newer: true,
        messages: [
          { id: 'three', role: 'user', content: 'Three', history_sequence: 2 },
        ],
      })
      .mockResolvedValueOnce({
        history_generation: 'g',
        next_after: 'after-4',
        incremental: true,
        has_newer: false,
        messages: [
          { id: 'four', role: 'user', content: 'Four', history_sequence: 3 },
        ],
      });
    const { controller, chatState } = setupController({
      operationOverrides: { loadChatHistory },
    });
    await controller.loadHistoryForSession('alpha', 'session');
    const session = ensureSessionState(chatState, 'alpha', 'session');
    await controller.loadOlderHistory(session);
    await controller.loadHistoryForSession('alpha', 'session');
    expect(loadChatHistory.mock.calls[2][0]).toMatchObject({
      after: 'after-2',
    });
    expect(loadChatHistory.mock.calls[3][0]).toMatchObject({
      after: 'after-3',
    });
    expect(session.messages.map((message) => message.id)).toEqual([
      'one',
      'two',
      'three',
      'four',
    ]);
    expect(session.historyAfter).toBe('after-4');
    expect(session.hasOlderHistory).toBe(false);
    controller.destroy();
  });

  it('replaces a collected delta when a concurrent edit invalidates its cursor', async () => {
    const loadChatHistory = vi
      .fn()
      .mockResolvedValueOnce({
        history_generation: 'g',
        next_after: 'a',
        messages: [
          { id: 'old', role: 'user', content: 'Old', history_sequence: 0 },
        ],
      })
      .mockResolvedValueOnce({
        history_generation: 'g',
        next_after: 'b',
        incremental: true,
        has_newer: true,
        messages: [
          {
            id: 'stale',
            role: 'assistant',
            content: 'Stale',
            history_sequence: 1,
          },
        ],
      })
      .mockResolvedValueOnce({
        history_generation: 'g',
        next_after: 'c',
        history_reset: true,
        incremental: false,
        messages: [
          { id: 'new', role: 'user', content: 'New', history_sequence: 3 },
        ],
      });
    const { controller, chatState } = setupController({
      operationOverrides: { loadChatHistory },
    });
    await controller.loadHistoryForSession('alpha', 'session');
    await controller.loadHistoryForSession('alpha', 'session');
    expect(
      ensureSessionState(chatState, 'alpha', 'session').messages.map(
        (message) => message.id,
      ),
    ).toEqual(['new']);
    controller.destroy();
  });

  it.each([false, true])(
    'reloads a stale active-run snapshot without replacing a newer live Run (prepared: %s)',
    async (prepared) => {
      const older = deferred();
      const loadChatHistory = vi
        .fn()
        .mockReturnValueOnce(older.promise)
        .mockResolvedValueOnce({
          messages: [{ id: 'new-user', role: 'user', content: 'New question' }],
          items: [
            messageItem({
              id: 'new-user',
              role: 'user',
              content: 'New question',
            }),
          ],
          timeline_sequence: 0,
          active_run: { run_id: 'new-run', status: 'running' },
        });
      const { chatState, controller, runStream } = setupController({
        operationOverrides: { loadChatHistory },
        isDisplayedSession: () => true,
      });
      const session = ensureSessionState(chatState, 'alpha', 'session-one');
      startRun(session, { run_id: 'old-run' });
      if (prepared)
        controller.prepareLinkedHistory({
          agentId: 'alpha',
          sessionId: 'session-one',
          preload: true,
        });
      const startLoading = () =>
        controller.loadHistoryForSession('alpha', 'session-one');
      const loading = prepared ? null : startLoading();
      startRun(session, { run_id: 'new-run' });
      applyOutputSnapshot(session, 'new-run', 1, 'Fresh answer');
      older.resolve({
        messages: [],
        active_run: { run_id: 'old-run', status: 'running' },
      });

      await (loading ?? startLoading());

      expect(loadChatHistory).toHaveBeenCalledTimes(2);
      expect(runStream.attachRunStream).toHaveBeenCalledExactlyOnceWith(
        session,
        {
          run_id: 'new-run',
          status: 'running',
        },
      );
      expect(
        countTimelineTextOccurrences(
          visibleTimelineItemsForRender(session),
          'Fresh answer',
        ),
      ).toBe(1);
      expect(session.messages[0].id).toBe('new-user');
    },
  );

  it.each(['session-one', 'session-two'])(
    'releases the displayed load before an older request finishes (%s)',
    async (destination) => {
      const older = deferred();
      let displayed = 'session-one';
      const loadChatHistory = vi
        .fn()
        .mockReturnValueOnce(older.promise)
        .mockResolvedValueOnce({ messages: [] });
      const { chatState, controller } = setupController({
        operationOverrides: { loadChatHistory },
        isDisplayedSession: (_agent, session) => session === displayed,
      });
      const first = controller.loadHistoryForSession('alpha', 'session-one');
      displayed = destination;

      await controller.loadHistoryForSession('alpha', destination);

      expect(chatState.loadingHistory).toBe(false);
      older.resolve({ messages: [] });
      await first;
      expect(chatState.loadingHistory).toBe(false);
    },
  );

  it.each([
    ['the same Session', 'alpha'],
    // An Identity Agent rename keeps the Session; a read for its old address
    // is older than any read under the new one.
    ['a Session whose Agent was renamed meanwhile', 'gamma'],
  ])('ignores an older History response for %s', async (_case, agentId) => {
    let resolveOlderHistory;
    let resolveNewerHistory;
    const loadChatHistory = vi
      .fn()
      .mockImplementationOnce(
        () =>
          new Promise((resolve) => {
            resolveOlderHistory = resolve;
          }),
      )
      .mockImplementationOnce(
        () =>
          new Promise((resolve) => {
            resolveNewerHistory = resolve;
          }),
      );
    const { chatState, controller, runStream } = setupController({
      isDisplayedSession: () => true,
      operationOverrides: { loadChatHistory },
    });

    const olderLoad = controller.loadHistoryForSession('alpha', 'session-one');
    controller.renameAgent('alpha', agentId);
    const newerLoad = controller.loadHistoryForSession(agentId, 'session-one');
    resolveOlderHistory({
      active_run: { run_id: 'run-old', status: 'running' },
      has_more: false,
      has_newer: true,
      next_after: 'stale',
      messages: [{ id: 'user-old', role: 'user', content: 'Old snapshot' }],
    });

    expect(await olderLoad).toBe(false);
    expect(loadChatHistory).toHaveBeenCalledTimes(2);
    expect(chatState.loadingHistory).toBe(true);
    expect(runStream.attachRunStream).not.toHaveBeenCalled();

    const newerHistory = {
      active_run: { run_id: 'run-new', status: 'running' },
      has_more: false,
      messages: [{ id: 'user-new', role: 'user', content: 'New snapshot' }],
    };
    resolveNewerHistory(newerHistory);

    expect(await newerLoad).toBe(true);
    expect(chatState.loadingHistory).toBe(false);
    expect(
      ensureSessionState(chatState, agentId, 'session-one').messages,
    ).toEqual(newerHistory.messages);
    expect(Object.keys(chatState.sessions)).toEqual([
      `${agentId}::session-one`,
    ]);
    expect(runStream.attachRunStream).toHaveBeenCalledOnce();
    expect(runStream.attachRunStream).toHaveBeenCalledWith(
      ensureSessionState(chatState, agentId, 'session-one'),
      newerHistory.active_run,
    );
  });

  it('keeps history transport failures separate from Run failures', async () => {
    const loadChatHistory = vi.fn().mockRejectedValue(new Error('offline'));
    const { chatState, controller } = setupController({
      isDisplayedSession: () => true,
      operationOverrides: { loadChatHistory },
    });

    expect(await controller.loadHistoryForSession('alpha', 'session-one')).toBe(
      false,
    );

    const sessionState = ensureSessionState(chatState, 'alpha', 'session-one');
    expect(chatState.historyError).toBe('offline');
    expect(sessionState.error).toBeNull();
    expect(sessionState.status).toBe('idle');
  });
});

describe('older History pages', () => {
  it('uses the opaque server cursor when loading older History', async () => {
    const loadChatHistory = vi
      .fn()
      .mockResolvedValueOnce({
        messages: [{ id: 'duplicate', role: 'user', content: 'newer' }],
        has_more: true,
        next_before: 'vh1.opaque',
      })
      .mockRejectedValueOnce(new Error('offline'))
      .mockResolvedValueOnce({
        messages: [{ id: 'duplicate', role: 'user', content: 'older' }],
        has_more: false,
      });
    const { chatState, controller } = setupController({
      operationOverrides: { loadChatHistory },
    });

    await controller.loadHistoryForSession('alpha', 'session-one');
    const sessionState = ensureSessionState(chatState, 'alpha', 'session-one');
    expect(await controller.loadOlderHistory(sessionState)).toBe(false);
    expect(sessionState.olderHistoryError).toContain('offline');
    expect(sessionState.historyBefore).toBe('vh1.opaque');
    expect(await controller.loadOlderHistory(sessionState)).toBe(true);
    expect(sessionState.olderHistoryError).toBe('');
    expect(loadChatHistory.mock.calls[2]).toEqual(
      loadChatHistory.mock.calls[1],
    );

    expect(loadChatHistory).toHaveBeenNthCalledWith(2, {
      agent_id: 'alpha',
      session_id: 'session-one',
      limit: 50,
      child_limit: 100,
      before: 'vh1.opaque',
    });
    expect(sessionState.historyBefore).toBe('');
  });

  it.each([
    ['refresh', 'success'],
    ['recovery', 'failure'],
    ['generation change', 'success'],
  ])(
    'retries superseded older-page %s/%s results at the current boundary',
    async (replacement, outcome) => {
      const older = deferred();
      const message = (id) => ({ id, role: 'user', content: id });
      const nextBefore =
        replacement === 'generation change' ? 'cursor-middle' : 'cursor-recent';
      const loadChatHistory = vi
        .fn()
        .mockResolvedValueOnce({
          messages: [message('middle'), message('recent')],
          has_more: true,
          next_before: 'cursor-middle',
          history_generation: 'g1',
        })
        .mockReturnValueOnce(older.promise)
        .mockResolvedValueOnce({
          messages: [message('recent'), message('newest')],
          has_more: true,
          next_before: nextBefore,
          history_generation: replacement === 'generation change' ? 'g2' : 'g1',
        })
        .mockResolvedValueOnce({
          messages: [message('oldest'), message('middle')],
          has_more: false,
        });
      const { chatState, controller } = setupController({
        operationOverrides: { loadChatHistory },
      });
      await controller.loadHistoryForSession('alpha', 'session-one');
      const sessionState = ensureSessionState(
        chatState,
        'alpha',
        'session-one',
      );
      startRun(sessionState, { run_id: 'run-one', status: 'running' });

      const pendingOlder = controller.loadOlderHistory(sessionState);
      if (replacement === 'recovery') {
        await controller.reconcileRunSession(sessionState, 'run-one');
      } else {
        await controller.loadHistoryForSession('alpha', 'session-one');
      }
      sessionState.actionError = 'newer-action-error';
      if (outcome === 'failure') {
        older.reject(new Error('stale-page-error'));
      } else {
        older.resolve({
          messages: [message('oldest')],
          has_more: false,
        });
      }

      expect(await pendingOlder).toBe(true);
      expect(sessionState.loadingOlderHistory).toBe(false);
      expect(sessionState.actionError).toBe('newer-action-error');

      expect(loadChatHistory).toHaveBeenLastCalledWith({
        agent_id: 'alpha',
        session_id: 'session-one',
        limit: 50,
        child_limit: 100,
        before: nextBefore,
      });
      expect(sessionState.messages.map((item) => item.id)).toEqual([
        'oldest',
        'middle',
        'recent',
        'newest',
      ]);
      expect(sessionState.hasOlderHistory).toBe(false);
    },
  );

  it.each([
    'failed refresh',
    'other Session refresh',
    'incremental read',
    'same-boundary refresh',
  ])('keeps a pending older page usable after a %s', async (replacement) => {
    const older = deferred();
    const loadChatHistory = vi
      .fn()
      .mockResolvedValueOnce({
        messages: [{ id: 'recent', role: 'user', content: 'Recent' }],
        has_more: true,
        next_before: 'cursor-recent',
        history_generation: 'g',
        next_after: 'after-recent',
      })
      .mockReturnValueOnce(older.promise);
    const { chatState, controller } = setupController({
      operationOverrides: { loadChatHistory },
    });
    await controller.loadHistoryForSession('alpha', 'session-one');
    const sessionState = ensureSessionState(chatState, 'alpha', 'session-one');
    const pendingOlder = controller.loadOlderHistory(sessionState);
    if (replacement === 'failed refresh') {
      loadChatHistory.mockRejectedValueOnce(new Error('refresh-error'));
      await controller.loadHistoryForSession('alpha', 'session-one');
    } else if (replacement === 'other Session refresh') {
      loadChatHistory.mockResolvedValueOnce({
        messages: [],
        has_more: false,
      });
      await controller.loadHistoryForSession('alpha', 'session-two');
    } else {
      loadChatHistory.mockResolvedValueOnce({
        messages: [{ id: 'recent', role: 'user', content: 'Recent' }],
        history_generation: 'g',
        incremental: replacement === 'incremental read',
        has_more: true,
        next_before: 'cursor-recent',
      });
      await controller.loadHistoryForSession('alpha', 'session-one');
    }
    older.resolve({
      messages: [{ id: 'oldest', role: 'user', content: 'Oldest' }],
      has_more: false,
    });

    expect(await pendingOlder).toBe(true);
    expect(sessionState.messages.map((item) => item.id)).toEqual([
      'oldest',
      'recent',
    ]);
    expect(sessionState.loadingOlderHistory).toBe(false);
    expect(sessionState.hasOlderHistory).toBe(false);
    expect(loadChatHistory).toHaveBeenCalledTimes(3);
  });

  it.each(['before', 'after'])(
    'replaces the older-page boundary on an edit persisted %s admission returns',
    async (when) => {
      const runEvents = createRunEventFeed();
      const older = deferred();
      const admission = deferred();
      const replacement = {
        id: 'replacement',
        role: 'user',
        content: 'Updated',
      };
      const run = { run_id: 'run-edited', status: 'running' };
      const loadChatHistory = vi
        .fn()
        .mockResolvedValueOnce({
          messages: [{ id: 'edited', role: 'user', content: 'Original' }],
          has_more: true,
          next_before: 'cursor-edited',
        })
        .mockReturnValueOnce(older.promise)
        .mockResolvedValueOnce({
          active_run: run,
          messages: [replacement],
          has_more: true,
          next_before: 'cursor-replacement',
        })
        .mockResolvedValueOnce({
          messages: [{ id: 'oldest', role: 'user', content: 'Earlier' }],
          has_more: false,
        });
      const { chatState, controller } = setupController({
        runEvents,
        isDisplayedSession: () => true,
        operationOverrides: {
          loadChatHistory,
          editChatMessage: () => admission.promise,
        },
      });
      await controller.loadHistoryForSession('alpha', 'session-one');
      const sessionState = ensureSessionState(
        chatState,
        'alpha',
        'session-one',
      );
      const pendingOlder = controller.loadOlderHistory(sessionState);
      const editing = controller.editMessage(
        sessionState,
        'edited',
        replacement.content,
      );
      const persisted = () => {
        runEvents.append(
          runServerEvent('run_output', {
            agent_id: 'alpha',
            session_id: 'session-one',
            run_id: run.run_id,
            run_event_type: 'user_message_persisted',
            history: 'replaced',
          }),
        );
        controller.handleRunEvents();
      };
      if (when === 'before') persisted();
      admission.resolve(run);
      await editing;
      if (when === 'after') {
        expect(sessionState.historyBefore).toBe('');
        expect(sessionState.hasOlderHistory).toBe(false);
        expect(loadChatHistory).toHaveBeenCalledTimes(2);
        persisted();
      }
      expect(sessionState.loadingOlderHistory).toBe(false);
      older.resolve({
        messages: [{ id: 'stale', role: 'user', content: 'Stale' }],
        has_more: false,
      });

      expect(await pendingOlder).toBe(false);
      expect(sessionState.messages).toEqual([replacement]);
      expect(sessionState.currentRun.runId).toBe('run-edited');
      expect(sessionState.hasOlderHistory).toBe(true);
      expect(await controller.loadOlderHistory(sessionState)).toBe(true);
      expect(
        loadChatHistory.mock.calls.map(([params]) => params.before),
      ).toEqual([undefined, 'cursor-edited', undefined, 'cursor-replacement']);
      expect(sessionState.messages.map(({ id }) => id)).toEqual([
        'oldest',
        'replacement',
      ]);
      controller.destroy();
    },
  );
});

describe('Run recovery', () => {
  it('keeps the first visible History load when a newer recovery fails', async () => {
    const first = deferred();
    const loadChatHistory = vi
      .fn()
      .mockReturnValueOnce(first.promise)
      .mockRejectedValueOnce(new Error('recovery unavailable'));
    const { chatState, controller } = setupController({
      isDisplayedSession: () => true,
      operationOverrides: { loadChatHistory },
    });
    const session = ensureSessionState(chatState, 'alpha', 'session-one');
    startRun(session, { run_id: 'run-one' });
    const loading = controller.loadHistoryForSession('alpha', 'session-one');
    expect(await controller.reconcileRunSession(session, 'run-one')).toBe(
      false,
    );
    const message = { id: 'saved', role: 'assistant', content: 'Saved' };
    first.resolve({ messages: [message] });

    expect(await loading).toBe(true);
    expect(session.messages).toEqual([message]);
    expect(chatState.loadingHistory).toBe(false);
    expect(chatState.historyError).toBe('');
  });

  it('refreshes recovery against the first visible History if it loaded meanwhile', async () => {
    const first = deferred();
    const pendingRecovery = deferred();
    const initial = { id: 'initial', role: 'user', content: 'Question' };
    const final = { id: 'final', role: 'assistant', content: 'Final' };
    const loadChatHistory = vi
      .fn()
      .mockReturnValueOnce(first.promise)
      .mockReturnValueOnce(pendingRecovery.promise)
      .mockResolvedValueOnce({ incremental: true, messages: [final] });
    const { chatState, controller } = setupController({
      isDisplayedSession: () => true,
      operationOverrides: { loadChatHistory },
    });
    const session = ensureSessionState(chatState, 'alpha', 'session-one');
    startRun(session, { run_id: 'run-one' });
    const loading = controller.loadHistoryForSession('alpha', 'session-one');
    const recovery = controller.reconcileRunSession(session, 'run-one');
    first.resolve({
      messages: [initial],
      next_after: 'initial-cursor',
      active_run: { run_id: 'run-one', status: 'running' },
    });
    expect(await loading).toBe(true);
    pendingRecovery.resolve({ messages: [final] });

    expect(await recovery).toBe(true);
    expect(loadChatHistory).toHaveBeenLastCalledWith(
      expect.objectContaining({ after: 'initial-cursor' }),
    );
    expect(session.messages).toEqual([initial, final]);
  });

  it('shows recovered History while the first visible read is still pending', async () => {
    const first = deferred();
    const final = { id: 'final', role: 'assistant', content: 'Final' };
    const loadChatHistory = vi
      .fn()
      .mockReturnValueOnce(first.promise)
      .mockResolvedValueOnce({ messages: [final] });
    const { chatState, controller } = setupController({
      isDisplayedSession: () => true,
      operationOverrides: { loadChatHistory },
    });
    const session = ensureSessionState(chatState, 'alpha', 'session-one');
    startRun(session, { run_id: 'run-one' });
    const loading = controller.loadHistoryForSession('alpha', 'session-one');
    expect(await controller.reconcileRunSession(session, 'run-one')).toBe(true);
    expect(chatState.loadingHistory).toBe(false);
    first.resolve({ messages: [] });
    expect(await loading).toBe(false);
    expect(session.messages).toEqual([final]);
  });

  it('keeps terminal live output when an in-flight History request returns a pre-completion snapshot', async () => {
    let resolveStaleHistory;
    const loadChatHistory = vi
      .fn()
      .mockImplementationOnce(
        () =>
          new Promise((resolve) => {
            resolveStaleHistory = resolve;
          }),
      )
      .mockResolvedValueOnce({
        runs: [{ run_id: 'run-final', status: 'completed', complete: true }],
        active_run: null,
        items: [
          messageItem({
            id: 'user-final',
            role: 'user',
            content: 'Finish the work',
          }),
          assistantRun('run-final', [outputItem('Final answer')], {
            status: 'completed',
            source: 'history',
          }),
        ],
        has_more: false,
        messages: [
          { id: 'user-final', role: 'user', content: 'Finish the work' },
          {
            id: 'assistant-final',
            role: 'assistant',
            content: 'Final answer',
          },
          {
            id: 'summary-final',
            role: 'run_summary',
            run_id: 'run-final',
            status: 'completed',
          },
        ],
      });
    const { chatState, controller, runStream } = setupController({
      isDisplayedSession: () => true,
      operationOverrides: { loadChatHistory },
    });
    const sessionState = ensureSessionState(chatState, 'alpha', 'session-one');
    startRun(sessionState, {
      run_id: 'run-final',
      status: 'running',
      sse_url: '/api/runs/run-final/events',
    });

    const staleLoad = controller.loadHistoryForSession('alpha', 'session-one');
    await vi.waitFor(() => expect(loadChatHistory).toHaveBeenCalledOnce());
    appendRunEvent(sessionState, {
      type: 'user_message_persisted',
      run_id: 'run-final',
      sequence: 1,
      payload: {
        message: {
          id: 'user-final',
          role: 'user',
          content: 'Finish the work',
        },
      },
    });
    applyOutputSnapshot(sessionState, 'run-final', 2, 'Final answer');
    appendRunEvent(sessionState, {
      type: 'assistant_output',
      run_id: 'run-final',
      sequence: 3,
      payload: {
        message: {
          id: 'assistant-final',
          role: 'assistant',
          content: 'Final answer',
        },
      },
    });
    appendRunEvent(sessionState, {
      type: 'run_completed',
      run_id: 'run-final',
      sequence: 4,
      payload: { status: 'completed' },
    });

    resolveStaleHistory({
      items: [
        messageItem({
          id: 'user-final',
          role: 'user',
          content: 'Finish the work',
        }),
      ],
      timeline_sequence: 1,
      active_run: {
        run_id: 'run-final',
        status: 'running',
        sse_url: '/api/runs/run-final/events',
      },
      has_more: false,
      messages: [
        { id: 'user-final', role: 'user', content: 'Finish the work' },
      ],
    });
    await expect(staleLoad).resolves.toBe(true);

    const visibleOutput = () =>
      visibleTimelineItemsForRender(sessionState)
        .flatMap((item) => item.outputs ?? [])
        .map((item) => item.content);
    expect(sessionState.status).toBe('completed');
    expect(visibleOutput()).toEqual(['Final answer']);
    expect(sessionState.currentRun?.status).toBe('completed');
    expect(runStream.attachRunStream).toHaveBeenLastCalledWith(
      sessionState,
      null,
    );

    await expect(
      controller.loadHistoryForSession('alpha', 'session-one'),
    ).resolves.toBe(true);

    expect(sessionState.status).toBe('idle');
    // Complete idle History owns the Run and its measurements. Late stream
    // callbacks can no longer replace them with an older snapshot.
    expect(runStream.closeSubscriptionFor).toHaveBeenCalledWith(
      sessionState.key,
    );
    expect(sessionState.currentRun).toBeNull();
    expect(
      visibleTimelineItemsForRender(sessionState).some(
        (item) => item.source === 'live',
      ),
    ).toBe(false);
    expect(visibleOutput()).toEqual(['Final answer']);
  });

  it('reconciles a stalled Run to its durable final assistant answer without re-executing it', async () => {
    const loadChatHistory = vi.fn().mockResolvedValue({
      active_run: null,
      has_more: false,
      messages: [
        { id: 'message-user', role: 'user', content: 'Do the work' },
        {
          id: 'message-final',
          role: 'assistant',
          content: 'The work is complete.',
        },
      ],
    });
    const { chatState, controller, runStream } = setupController({
      isDisplayedSession: () => true,
      operationOverrides: { loadChatHistory },
    });
    const sessionState = ensureSessionState(chatState, 'alpha', 'session-one');
    startRun(sessionState, {
      run_id: 'run-stalled',
      status: 'running',
      sse_url: '/api/runs/run-stalled/events',
    });

    expect(
      await controller.reconcileRunSession(sessionState, 'run-stalled'),
    ).toBe(true);

    expect(loadChatHistory).toHaveBeenCalledWith({
      agent_id: 'alpha',
      session_id: 'session-one',
      limit: 100,
      child_limit: 100,
    });
    expect(sessionState.messages.at(-1)).toMatchObject({
      id: 'message-final',
      content: 'The work is complete.',
    });
    expect(sessionState.status).toBe('idle');
    expect(sessionState.currentRun).toBeNull();
    expect(runStream.closeSubscriptionFor).toHaveBeenCalledWith(
      sessionState.key,
    );
  });

  it('does not reset terminal output when stalled-Run recovery returns an older snapshot', async () => {
    let resolveHistory;
    const loadChatHistory = vi.fn(
      () =>
        new Promise((resolve) => {
          resolveHistory = resolve;
        }),
    );
    const { chatState, controller, runStream } = setupController({
      isDisplayedSession: () => true,
      operationOverrides: { loadChatHistory },
    });
    const sessionState = ensureSessionState(chatState, 'alpha', 'session-one');
    startRun(sessionState, {
      run_id: 'run-recovering',
      status: 'running',
      sse_url: '/api/runs/run-recovering/events',
    });

    const recovery = controller.reconcileRunSession(
      sessionState,
      'run-recovering',
    );
    await vi.waitFor(() => expect(loadChatHistory).toHaveBeenCalledOnce());
    applyOutputSnapshot(sessionState, 'run-recovering', 1, 'Recovered answer');
    appendRunEvent(sessionState, {
      type: 'assistant_output',
      run_id: 'run-recovering',
      sequence: 2,
      payload: {
        message: {
          id: 'assistant-recovering',
          role: 'assistant',
          content: 'Recovered answer',
        },
      },
    });
    appendRunEvent(sessionState, {
      type: 'run_completed',
      run_id: 'run-recovering',
      sequence: 3,
      payload: { status: 'completed' },
    });
    resolveHistory({ active_run: null, has_more: false, messages: [] });

    await expect(recovery).resolves.toBe(true);
    expect(sessionState.status).toBe('completed');
    expect(sessionState.currentRun?.runId).toBe('run-recovering');
    expect(
      countTimelineTextOccurrences(
        visibleTimelineItemsForRender(sessionState),
        'Recovered answer',
      ),
    ).toBe(1);
    expect(runStream.closeSubscriptionFor).not.toHaveBeenCalled();
  });

  it.each([
    ['reload', 'complete'],
    ['reconcile', 'complete'],
    ['reload', 'reset'],
    ['reconcile', 'reset'],
    ['reload', 'removed'],
    ['reconcile', 'removed'],
  ])(
    'settles delayed measurements during %s with %s History',
    async (read, result) => {
      const pending = deferred();
      const { chatState, controller, runStream } = setupController({
        operationOverrides: { loadChatHistory: () => pending.promise },
      });
      const session = ensureSessionState(chatState, 'alpha', 'session-one');
      session.historyGeneration = 'generation-one';
      startRun(session, { run_id: 'finished' });
      appendRunEvent(session, {
        type: 'run_completed',
        run_id: 'finished',
        sequence: 6,
        payload: { status: 'completed' },
      });
      const loading =
        read === 'reload'
          ? controller.loadHistoryForSession('alpha', 'session-one')
          : controller.reconcileRunSession(session, 'finished');
      const early = {
        output_speed: { message_id: 'early', output_tokens_per_second: 5 },
        output_latency: { message_id: 'early', first_token_ms: 100 },
      };
      applyRunOutputMeasurements(session, 'finished', 5, early);
      expect(session.outputSpeed).toEqual(early.output_speed);
      const removed = result === 'removed';
      const final = {
        output_speed: removed
          ? null
          : { message_id: 'final', output_tokens_per_second: 50 },
        output_latency: removed
          ? null
          : { message_id: 'final', first_token_ms: 20 },
      };
      pending.resolve({
        active_run: null,
        history_generation: 'generation-one',
        history_reset: result !== 'complete',
        runs: removed
          ? []
          : [{ run_id: 'finished', status: 'completed', complete: true }],
        ...final,
      });
      await expect(loading).resolves.toBe(true);
      expect(session.currentRun).toBeNull();
      expect(runStream.closeSubscriptionFor).toHaveBeenCalledWith(session.key);
      expect(session.outputSpeed).toEqual(final.output_speed);
      expect(session.outputLatency).toEqual(final.output_latency);
    },
  );

  it('reconciles a predecessor without replacing a successor observed during the History read', async () => {
    let resolveHistory;
    const loadChatHistory = vi.fn(
      () =>
        new Promise((resolve) => {
          resolveHistory = resolve;
        }),
    );
    const { chatState, controller, runStream } = setupController({
      isDisplayedSession: () => true,
      operationOverrides: { loadChatHistory },
    });
    const session = ensureSessionState(chatState, 'alpha', 'session-one');
    startRun(session, {
      run_id: 'predecessor',
      status: 'running',
      sse_url: '/old',
    });
    const recovery = controller.reconcileRunSession(session, 'predecessor');
    await vi.waitFor(() => expect(loadChatHistory).toHaveBeenCalledOnce());
    startRun(session, {
      run_id: 'successor',
      status: 'running',
      sse_url: '/new',
    });
    applyOutputSnapshot(session, 'successor', 1, 'New answer');
    const speed = {
      basis: 'streaming',
      output_tokens_per_second: 50,
      first_token_ms: 20,
    };
    appendRunEvent(session, {
      type: 'model_step_usage',
      run_id: 'successor',
      sequence: 2,
      payload: { usage: { speed }, message_id: 'new-answer' },
    });
    resolveHistory({
      timeline_sequence: 99,
      history_reset: true,
      output_speed: { message_id: 'old-answer', output_tokens_per_second: 5 },
      output_latency: { message_id: 'old-answer', first_token_ms: 95 },
      active_run: { run_id: 'predecessor', status: 'running' },
      runs: [{ run_id: 'predecessor', status: 'completed', complete: true }],
      items: [
        assistantRun('predecessor', [outputItem('Old final answer')], {
          status: 'completed',
          source: 'history',
        }),
      ],
      messages: [
        {
          id: 'old-answer',
          role: 'assistant',
          run_id: 'predecessor',
          content: 'Old final answer',
        },
        {
          id: 'old-summary',
          role: 'run_summary',
          run_id: 'predecessor',
          status: 'completed',
        },
      ],
    });
    await expect(recovery).resolves.toBe(true);
    expect(session.currentRun).toMatchObject({
      runId: 'successor',
      status: 'running',
      sseUrl: '/new',
    });
    expect(session.outputSpeed).toMatchObject({
      ...speed,
      message_id: 'new-answer',
    });
    expect(session.outputLatency).toMatchObject({
      ...speed,
      message_id: 'new-answer',
    });
    // A predecessor's sequence cannot order the successor's next sample.
    appendRunEvent(session, {
      type: 'model_step_usage',
      run_id: 'successor',
      sequence: 3,
      payload: { usage: { speed: { first_token_ms: 15 } }, message_id: 'next' },
    });
    expect(session.outputLatency).toMatchObject({
      first_token_ms: 15,
      message_id: 'next',
    });
    expect(session.historyRuns.predecessor).toMatchObject({ complete: true });
    const timeline = visibleTimelineItemsForRender(session);
    expect(countTimelineTextOccurrences(timeline, 'Old final answer')).toBe(1);
    expect(countTimelineTextOccurrences(timeline, 'New answer')).toBe(1);
    expect(runStream.closeSubscriptionFor).not.toHaveBeenCalled();
    expect(runStream.attachRunStream).not.toHaveBeenCalled();
  });

  it.each(['completion', 'removal', 'new generation'])(
    'accepts successor %s when a late predecessor event owns the latest read',
    async (change) => {
      const pending = deferred();
      const settled = change === 'completion';
      const ids = settled ? ['first', 'last'] : ['replacement'];
      const runs = ids.map((run_id) => ({
        run_id,
        status: 'completed',
        complete: true,
      }));
      const loadChatHistory = vi
        .fn()
        .mockReturnValueOnce(pending.promise)
        .mockResolvedValueOnce({
          incremental: settled,
          history_reset: change === 'removal',
          history_generation: change === 'new generation' ? 'new' : 'original',
          next_after: 'settled',
          runs,
          replace_run_ids: ids,
          items: runs.map(({ run_id }) =>
            assistantRun(run_id, [outputItem(run_id)], {
              status: 'completed',
              source: 'history',
            }),
          ),
        });
      const { chatState, controller, runStream } = setupController({
        isDisplayedSession: () => true,
        operationOverrides: { loadChatHistory },
      });
      const session = ensureSessionState(chatState, 'alpha', 'one');
      session.historyAfter = 'start';
      session.historyGeneration = 'original';
      startRun(session, { run_id: 'last', status: 'running' });
      applyTimelineEvent(session, 'timeline_snapshot', {
        run_id: 'last',
        sequence: 1,
        items: [
          messageItem(
            { id: 'question', role: 'user', content: 'Old question' },
            { run_id: 'last' },
          ),
          assistantRun('last', [outputItem('Provisional')]),
        ],
      });
      appendRunEvent(session, {
        type: 'run_completed',
        run_id: 'last',
        sequence: 2,
        payload: { status: 'completed' },
      });
      const superseded = controller.reconcileRunSession(session, 'last');
      expect(await controller.reconcileRunSession(session, 'first')).toBe(true);
      pending.resolve({ messages: [] });
      expect(await superseded).toBe(settled);
      expect(
        session.timelineItems.map(({ outputs }) => outputs[0].content),
      ).toEqual(ids);
      expect(session.historyAfter).toBe('settled');
      expect(session.timelineSequences.last).toBeUndefined();
      expect(session.currentRun).toBeNull();
      expect(runStream.closeSubscriptionFor).toHaveBeenCalledWith(session.key);
    },
  );

  it('drops sparse live replay after history proves every Run is finished', async () => {
    const durableMessages = [
      {
        id: 'compaction-one',
        role: 'compaction_checkpoint',
        content: 'Earlier context',
      },
      { id: 'user-one', role: 'user', content: 'First question' },
      { id: 'assistant-one', role: 'assistant', content: 'First answer' },
      {
        id: 'summary-one',
        role: 'run_summary',
        run_id: 'run-one',
        status: 'completed',
      },
      { id: 'user-two', role: 'user', content: 'Second question' },
      { id: 'assistant-two', role: 'assistant', content: 'Second answer' },
      {
        id: 'summary-two',
        role: 'run_summary',
        run_id: 'run-two',
        status: 'completed',
      },
      { id: 'user-three', role: 'user', content: 'Latest question' },
      { id: 'assistant-three', role: 'assistant', content: 'Latest answer' },
      {
        id: 'summary-three',
        role: 'run_summary',
        run_id: 'run-stalled',
        status: 'completed',
      },
    ];
    const loadChatHistory = vi.fn().mockResolvedValue({
      active_run: null,
      has_more: false,
      messages: durableMessages,
      runs: ['run-one', 'run-two', 'run-stalled'].map((run_id) => ({
        run_id,
        status: 'completed',
        complete: true,
      })),
      items: [
        {
          id: 'compaction-one',
          type: 'compaction_separator',
          status: 'completed',
        },
        messageItem(durableMessages[1]),
        assistantRun('run-one', [outputItem('First answer')], {
          status: 'completed',
          source: 'history',
        }),
        messageItem(durableMessages[4]),
        assistantRun('run-two', [outputItem('Second answer')], {
          status: 'completed',
          source: 'history',
        }),
        messageItem(durableMessages[7]),
        assistantRun('run-stalled', [outputItem('Latest answer')], {
          status: 'completed',
          source: 'history',
        }),
      ],
    });
    const { chatState, controller } = setupController({
      isDisplayedSession: () => true,
      operationOverrides: { loadChatHistory },
    });
    const sessionState = ensureSessionState(chatState, 'alpha', 'session-one');

    for (const [index, run] of [
      ['run-one', durableMessages[1]],
      ['run-two', durableMessages[4]],
      ['run-stalled', durableMessages[7]],
    ].entries()) {
      appendRunEvent(sessionState, {
        type: 'run_started',
        run_id: run[0],
        sequence: 1,
        payload: { status: 'running' },
      });
      appendRunEvent(sessionState, {
        type: 'user_message_persisted',
        run_id: run[0],
        sequence: 2,
        payload: { message: run[1] },
        timestamp: `2026-08-02T20:0${index}:00+00:00`,
      });
    }

    expect(
      await controller.reconcileRunSession(sessionState, 'run-stalled'),
    ).toBe(true);

    const timelineItems = visibleTimelineItemsForRender(sessionState);
    const visibleUserTexts = timelineItems.flatMap((item) => {
      if (item.type === 'message' && item.message?.role === 'user') {
        return [item.message.content];
      }
      if (
        item.type === 'event' &&
        item.event?.type === 'user_message_persisted'
      ) {
        return [item.event.payload?.message?.content];
      }
      return [];
    });

    expect(visibleUserTexts).toEqual([
      'First question',
      'Second question',
      'Latest question',
    ]);
    expect(
      timelineItems.filter(
        (item) => item.type === 'assistant_run' && item.source === 'live',
      ),
    ).toEqual([]);
  });

  it.each(['run-active', 'predecessor'])(
    'attaches the active Run while reconciling %s',
    async (expectedRunId) => {
      const activeRun = {
        run_id: 'run-active',
        status: 'running',
        sse_url: '/api/runs/run-active/events',
        events: [],
      };
      const loadChatHistory = vi.fn().mockResolvedValue({
        active_run: activeRun,
        runs: [{ run_id: 'predecessor', complete: true, status: 'completed' }],
        has_more: false,
        messages: [],
      });
      const { chatState, controller, runStream } = setupController({
        isDisplayedSession: () => true,
        operationOverrides: { loadChatHistory },
      });
      const sessionState = ensureSessionState(
        chatState,
        'alpha',
        'session-one',
      );
      if (expectedRunId === 'run-active') startRun(sessionState, activeRun);

      expect(
        await controller.reconcileRunSession(sessionState, expectedRunId),
      ).toBe(true);
      expect(runStream.attachRunStream).toHaveBeenCalledWith(
        sessionState,
        activeRun,
      );
      expect(runStream.closeSubscriptionFor).not.toHaveBeenCalled();
    },
  );

  it('keeps failed background reconciliation silent for the next retry', async () => {
    const loadChatHistory = vi.fn().mockRejectedValue(new Error('offline'));
    const { chatState, controller } = setupController({
      isDisplayedSession: () => true,
      operationOverrides: { loadChatHistory },
    });
    const sessionState = ensureSessionState(chatState, 'alpha', 'session-one');
    startRun(sessionState, {
      run_id: 'run-stalled',
      status: 'running',
      sse_url: '/api/runs/run-stalled/events',
    });
    chatState.historyError = 'existing visible error';

    expect(
      await controller.reconcileRunSession(sessionState, 'run-stalled'),
    ).toBe(false);
    expect(chatState.historyError).toBe('existing visible error');
    expect(sessionState.status).toBe('running');
    expect(sessionState.currentRun?.runId).toBe('run-stalled');
  });

  it.each(['refresh', 'recovery'])(
    'does not let an older recovery overwrite a newer %s',
    async (replacement) => {
      const older = deferred();
      const freshMessage = {
        id: 'fresh',
        role: 'assistant',
        content: 'Fresh saved output',
      };
      const loadChatHistory = vi
        .fn()
        .mockReturnValueOnce(older.promise)
        .mockResolvedValueOnce({
          messages: [freshMessage],
          active_run: { run_id: 'run-one', status: 'running' },
        });
      const { chatState, controller } = setupController({
        operationOverrides: { loadChatHistory },
        isDisplayedSession: () => true,
      });
      const session = ensureSessionState(chatState, 'alpha', 'session-one');
      startRun(session, { run_id: 'run-one' });
      const recovering = controller.reconcileRunSession(session, 'run-one');
      if (replacement === 'refresh') {
        await controller.loadHistoryForSession('alpha', 'session-one');
      } else {
        await controller.reconcileRunSession(session, 'run-one');
      }
      older.resolve({
        messages: [],
        active_run: { run_id: 'run-one', status: 'running' },
      });

      await recovering;

      expect(session.messages).toEqual([freshMessage]);
    },
  );
});

// A command a Sub-Agent below the Session still runs, as `chat.history` lists
// it under the Session's own Sub-Agent above it.
function subAgentCommand(commandId, sessionId) {
  return {
    subagent_id: 'sub_child',
    session_id: sessionId,
    command_id: commandId,
    label: 'npm run dev',
  };
}
