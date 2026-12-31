import { describe, expect, it, vi } from 'vitest';
import { ApiClientError } from '../api/transport.js';
import { ensureSessionState, loadHistory } from '../chatState.js';
import { createChatRunStream } from '../chatRunStream.js';
import {
  subAgentDotStatus,
  subAgentLastToolName,
  subAgentToolStatusLabel,
} from '../chatTimelinePresentation.js';
import { serverRunEvent } from './chatRunStream.support.js';
import {
  deferred,
  reflectionRun,
  setupController,
} from './chatState.support.js';

describe('Subagent rows', () => {
  it('shares a tree read with the panel and keeps every loaded spawn row settled until navigation', async () => {
    // Enough complete rows to displace each other from the live status cache.
    const rows = reloadedRows(220);
    const timeline = [{ type: 'assistant_run', items: rows }];
    const tree = rows.map(({ result }, index) => ({
      ...result.data,
      status: 'idle',
      generation_id: `generation-${index}`,
      last_run_id: `run-${index}`,
      last_run_status: 'completed',
      duration_ms: 42,
      started_at: '2026-12-01T10:00:00Z',
    }));
    const previous = deferred();
    const pending = deferred();
    const getSubAgentTree = vi
      .fn()
      .mockReturnValueOnce(previous.promise)
      .mockReturnValue(pending.promise);
    const other = deferred();
    const inspectSubAgentWork = vi.fn().mockReturnValue(other.promise);
    const { chatState, controller } = setupController({
      operationOverrides: { getSubAgentTree, inspectSubAgentWork },
    });
    const parent = { agentAddress: 'alpha', sessionId: 'parent' };
    // An unfinished lookup in another Session must not disable batching.
    controller.reconcileSubAgentRows(
      [{ type: 'assistant_run', items: [reloadedRow('other')] }],
      { ...parent, sessionId: 'other-parent' },
    );
    const session = ensureSessionState(chatState, 'alpha', 'parent');
    loadHistory(session, [], { generation: 'original' });
    controller.reconcileSubAgentRows(timeline, parent);
    // Panel and Timeline can share the new read, never the old generation's.
    loadHistory(session, [], { generation: 'replacement' });
    const panel = controller.getSubAgentTree('alpha', 'parent');
    controller.reconcileSubAgentRows(timeline, parent);
    controller.reconcileSubAgentRows(timeline, parent);
    previous.resolve({ subagents: [{ ...tree[0], last_run_id: 'obsolete' }] });
    pending.resolve({ subagents: tree });
    await panel;
    await vi.waitFor(() =>
      expect(chatState.subAgentStatuses['run:run-0']).toBe('completed'),
    );
    const settled = chatState.subAgentStatuses;
    controller.reconcileSubAgentTree(tree, settled);
    controller.reconcileSubAgentRows(timeline, parent);
    expect(chatState.subAgentStatuses).toBe(settled);
    expect(
      rows.every((row) => subAgentDotStatus(row, settled) === 'success'),
    ).toBe(true);
    expect(settled['run:obsolete']).toBeUndefined();
    expect(getSubAgentTree.mock.calls).toEqual([
      ['alpha', 'parent'],
      ['alpha', 'parent'],
    ]);
    expect(inspectSubAgentWork).toHaveBeenCalledOnce();
    controller.reconcileSubAgentRows([]);
    other.resolve({ status: 'idle' });
    expect(Object.keys(chatState.subAgentStatuses).length).toBeLessThan(
      Object.keys(settled).length,
    );
  });

  it('checks missing rows once per reconnect despite mixed failures and successful redraws', async () => {
    const timeline = [{ type: 'assistant_run', items: reloadedRows(16) }];
    const parent = { agentAddress: 'alpha', sessionId: 'parent' };
    const getSubAgentTree = vi.fn().mockResolvedValue({ subagents: [] });
    let recovered = false;
    const inspectSubAgentWork = vi.fn(async ({ id }) => {
      if (!recovered && Number(id.slice(4)) >= 8)
        throw new Error('Unavailable');
      return { status: 'completed', run_id: `run-${id}` };
    });
    const { chatState, controller } = setupController({
      operationOverrides: { getSubAgentTree, inspectSubAgentWork },
    });
    const reconcile = () => controller.reconcileSubAgentRows(timeline, parent);
    // ChatView reacts to each successful inspection by checking the rows.
    let statuses = chatState.subAgentStatuses;
    Object.defineProperty(chatState, 'subAgentStatuses', {
      get: () => statuses,
      set(value) {
        statuses = value;
        queueMicrotask(reconcile);
      },
    });
    reconcile();
    await vi.waitFor(() => expect(statuses['run:run-sub-0']).toBe('completed'));
    expect(inspectSubAgentWork).toHaveBeenCalledTimes(16);
    expect(getSubAgentTree).toHaveBeenCalledOnce();
    recovered = true;
    controller.applySubAgentStatusUpdates({}, { replaceActive: true });
    await vi.waitFor(() => expect(statuses['run:run-sub-8']).toBe('completed'));
    expect(inspectSubAgentWork).toHaveBeenCalledTimes(24);
    expect(getSubAgentTree).toHaveBeenCalledTimes(2);
  });

  it('bounds fallback inspections and drops the backlog when leaving the Timeline', async () => {
    const gate = deferred();
    const inspectSubAgentWork = vi.fn().mockReturnValue(gate.promise);
    const { chatState, controller } = setupController({
      operationOverrides: {
        getSubAgentTree: vi.fn().mockRejectedValue(new Error('Unavailable')),
        inspectSubAgentWork,
      },
    });
    const rows = reloadedRows(16);
    controller.reconcileSubAgentRows([{ type: 'assistant_run', items: rows }], {
      agentAddress: 'alpha',
      sessionId: 'parent',
    });
    await vi.waitFor(() => expect(inspectSubAgentWork).toHaveBeenCalled());
    const started = inspectSubAgentWork.mock.calls.length;
    expect(started).toBeLessThan(rows.length);
    controller.reconcileSubAgentRows([]);
    gate.resolve({ status: 'idle' });
    await vi.waitFor(() =>
      expect(chatState.subAgentStatuses['session:worker::child-15']).toBe(
        'idle',
      ),
    );
    expect(inspectSubAgentWork).toHaveBeenCalledTimes(started);
  });

  it('reconciles a persisted Subagent row through its exact durable work id', async () => {
    const inspectSubAgentWork = vi.fn().mockResolvedValue({
      id: 'sub-old-work',
      agent_id: 'worker',
      project_id: 'project-one',
      session_id: 'reused-child',
      run_id: 'old-child-run',
      status: 'completed',
      timing: { duration_ms: 4200 },
    });
    const { chatState, controller } = setupController({
      operationOverrides: { inspectSubAgentWork },
    });
    const tool = {
      type: 'tool_call',
      name: 'subagent',
      status: 'success',
      arguments: {
        action: 'run',
        agent_id: 'worker',
        content: 'Inspect the old state',
        background: true,
      },
      result: {
        ok: true,
        data: {
          id: 'sub-old-work',
          agent_id: 'worker',
          session_id: 'reused-child',
          run_id: 'old-child-run',
          status: 'running',
          delivery: 'automatic',
        },
      },
    };

    controller.reconcileSubAgentRows(
      [{ type: 'assistant_run', items: [tool] }],
      { projectId: 'project-one' },
    );
    await vi.waitFor(() =>
      expect(chatState.subAgentStatuses).toHaveProperty(
        'run:old-child-run',
        'completed',
      ),
    );

    expect(inspectSubAgentWork).toHaveBeenCalledWith({
      id: 'sub-old-work',
      agent_id: 'worker@project-one',
      session_id: 'reused-child',
    });
    expect(chatState.subAgentStatuses).toMatchObject({
      'run:old-child-run': 'completed',
      'runDuration:old-child-run': 4200,
      'workRun:sub-old-work': 'old-child-run',
    });
  });

  it('keys a run-less Project child inspection by the address the row reads', async () => {
    const inspectSubAgentWork = vi.fn().mockResolvedValue({
      id: 'sub-project-work',
      agent_id: 'worker',
      project_id: 'project-one',
      session_id: 'child-session',
      run_id: null,
      status: 'completed',
      timing: { duration_ms: 4200 },
      tool_name: 'read',
    });
    const { chatState, controller } = setupController({
      operationOverrides: { inspectSubAgentWork },
    });
    const tool = {
      type: 'tool_call',
      name: 'subagent',
      status: 'success',
      arguments: {
        action: 'run',
        agent_id: 'worker',
        content: 'Inspect the project',
        background: true,
      },
      result: {
        ok: true,
        data: {
          id: 'sub-project-work',
          agent_id: 'worker@project-one',
          project_id: 'project-one',
          session_id: 'child-session',
          status: 'running',
          delivery: 'automatic',
        },
      },
    };

    controller.reconcileSubAgentRows(
      [{ type: 'assistant_run', items: [tool] }],
      { projectId: 'project-one' },
    );
    await vi.waitFor(() =>
      expect(chatState.subAgentStatuses).toMatchObject({
        'session:worker@project-one::child-session': 'completed',
      }),
    );

    expect(inspectSubAgentWork).toHaveBeenCalledWith({
      id: 'sub-project-work',
      agent_id: 'worker@project-one',
      session_id: 'child-session',
    });
    expect(chatState.subAgentStatuses).toEqual({
      'session:worker@project-one::child-session': 'completed',
      'sessionDuration:worker@project-one::child-session': 4200,
      'sessionTool:worker@project-one::child-session': 'read',
    });
  });

  it.each(['none', 'run', 'session', 'both', 'terminal'])(
    'preserves newer Subagent updates during inspection (%s)',
    async (update) => {
      const pending = deferred();
      const inspectSubAgentWork = vi.fn().mockReturnValue(pending.promise);
      const inspection = {
        id: 'sub-live-work',
        agent_id: 'worker',
        session_id: 'child-session',
        run_id: 'child-run',
        status: 'running',
        timing: { duration_ms: 100 },
        tool_name: 'read',
      };
      const { chatState, controller } = setupController({
        operationOverrides: { inspectSubAgentWork },
      });
      const tool = reloadedRow('sub-live-work');
      const items = [{ type: 'assistant_run', items: [tool] }];

      // The next live event may name the same Tool that ran before the
      // inspection. A value comparison alone cannot see that update.
      controller.applySubAgentStatusUpdates({
        'runTool:child-run': 'write',
        'sessionTool:worker::child-session': 'write',
      });
      controller.reconcileSubAgentRows(items);
      if (update === 'terminal') {
        controller.applySubAgentStatusUpdates({
          'run:child-run': 'completed',
          'runDuration:child-run': 4200,
          'runTool:child-run': 'write',
        });
      } else {
        controller.applySubAgentStatusUpdates({
          ...(['run', 'both'].includes(update) && {
            'runTool:child-run': 'write',
          }),
          ...(['session', 'both'].includes(update) && {
            'sessionTool:worker::child-session': 'write',
          }),
        });
      }
      pending.resolve(inspection);
      await vi.waitFor(() =>
        expect(chatState.subAgentStatuses).toMatchObject({
          'run:child-run': update === 'terminal' ? 'completed' : 'running',
          'workRun:sub-live-work': 'child-run',
        }),
      );

      controller.applySubAgentStatusUpdates({ 'run:child-run': 'completed' });
      controller.reconcileSubAgentRows(items);

      expect(subAgentDotStatus(tool, chatState.subAgentStatuses)).toBe(
        'success',
      );
      expect(inspectSubAgentWork).toHaveBeenCalledOnce();
      if (update === 'terminal') {
        expect(chatState.subAgentStatuses).toMatchObject({
          'runDuration:child-run': 4200,
          'runTool:child-run': 'write',
        });
      } else {
        expect(chatState.subAgentStatuses).toMatchObject({
          'runTool:child-run': ['run', 'both'].includes(update)
            ? 'write'
            : 'read',
          'sessionTool:worker::child-session': ['session', 'both'].includes(
            update,
          )
            ? 'write'
            : 'read',
        });
      }
    },
  );

  it.each(
    [true, false].flatMap((toolLoaded) => [
      ['running', 'cancelled', 1, toolLoaded],
      ['running', 'running', 1, toolLoaded],
      ['running', 'completed', 0, toolLoaded],
      ['queued', 'queued', 1, toolLoaded],
      ['queued', 'running', 0, toolLoaded],
      ['queued', 'idle', 1, toolLoaded],
      ['completed', 'completed', 0, toolLoaded],
    ]),
  )(
    'stops selected work and reads the outcome (%s -> %s, stopped: %s, Tool loaded: %s)',
    async (status, outcome, stopped, toolLoaded) => {
      const address = {
        id: 'sub-work',
        agent_id: 'worker@project-one',
        session_id: 'child-session',
      };
      const selected =
        status === 'queued' ? { item_id: 'selected' } : { run_id: 'child-run' };
      const inspectSubAgentWork = vi
        .fn()
        .mockResolvedValueOnce({
          ...address,
          generation_id: 'generation',
          status,
          ...(status === 'running' && {
            tool_name: 'read',
            started_at: '2026-11-03T10:00:00Z',
          }),
          ...selected,
        })
        .mockResolvedValue({
          ...address,
          generation_id: 'generation',
          status: outcome,
          ...(outcome === 'queued'
            ? { item_id: 'next' }
            : outcome === 'idle'
              ? {}
              : {
                  run_id:
                    outcome === 'cancelled' || status === 'completed'
                      ? 'child-run'
                      : 'successor',
                }),
        });
      const stopSubAgent = vi.fn().mockResolvedValue({ stopped });
      const { chatState, controller } = setupController({
        operationOverrides: { stopSubAgent, inspectSubAgentWork },
      });
      if (toolLoaded && status === 'queued') {
        controller.applySubAgentStatusUpdates({
          'workRun:sub-work': 'previous',
          'run:previous': 'running',
        });
      }
      const request = {
        ...(toolLoaded
          ? { tool: reloadedRow('sub-work') }
          : {
              target: {
                agentId: address.agent_id,
                sessionId: address.session_id,
              },
              subAgentId: address.id,
            }),
        sessionState: ensureSessionState(chatState, 'parent', 'parent-session'),
        projectId: 'project-one',
      };
      if (toolLoaded && status === 'running') {
        request.tool.subAgentSession = { run_id: 'child-run' };
      }
      await controller.loadSubAgentWork(request);
      await expect(controller.cancelSubAgent(request)).resolves.toBe(
        stopped > 0,
      );
      expect(inspectSubAgentWork.mock.calls).toEqual([[address], [address]]);
      if (status === 'completed') {
        expect(stopSubAgent).not.toHaveBeenCalled();
      } else {
        expect(stopSubAgent).toHaveBeenCalledExactlyOnceWith({
          ...address,
          ...selected,
          scope: 'turn',
          expected_generation_id: 'generation',
        });
      }
      const key = `worker${toolLoaded ? '' : '@project-one'}::child-session`;
      expect(chatState.subAgentStatuses[`session:${key}`]).toBe(outcome);
      if (status === 'running' && outcome !== 'cancelled') {
        expect(chatState.subAgentStatuses[`sessionTool:${key}`]).toBe('');
        expect(chatState.subAgentStatuses[`sessionStarted:${key}`]).toBe('');
      }
      if (toolLoaded && outcome === 'idle') {
        expect(
          subAgentDotStatus(request.tool, chatState.subAgentStatuses),
        ).toBe('idle');
      }
      if (outcome === 'queued') {
        expect(chatState.subAgentStatuses['workQueue:sub-work']).toBe('next');
      } else if (toolLoaded && outcome === 'completed') {
        expect(
          subAgentDotStatus(request.tool, chatState.subAgentStatuses),
        ).toBe('success');
      } else if (outcome === 'running') {
        expect(chatState.subAgentStatuses[`sessionRun:${key}`]).toBe(
          'successor',
        );
        await controller.cancelSubAgent(request);
        expect(stopSubAgent).toHaveBeenLastCalledWith({
          ...address,
          run_id: 'successor',
          scope: 'turn',
          expected_generation_id: 'generation',
        });
      }
      expect(request.sessionState.actionError).toBe('');
    },
  );

  it('keeps late Run events separate from a confirmed Queue item and its successors', async () => {
    const pending = deferred();
    const running = { status: 'running', generation_id: 'generation' };
    const inspectSubAgentWork = vi
      .fn()
      .mockResolvedValueOnce({
        ...running,
        run_id: 'first',
        tool_name: 'read',
        timing: { started_at: '2026-11-03T10:00:00Z', duration_ms: 4200 },
      })
      .mockResolvedValueOnce({
        status: 'queued',
        generation_id: 'generation',
        item_id: 'next',
      })
      .mockResolvedValueOnce({ ...running, run_id: 'second' })
      .mockReturnValueOnce(pending.promise);
    const { chatState, controller } = setupController({
      operationOverrides: {
        inspectSubAgentWork,
        stopSubAgent: vi.fn().mockResolvedValue({ stopped: 1 }),
      },
    });
    const stream = createChatRunStream({
      chatState,
      isDisplayedSession: () => false,
      refreshSessionQueue: vi.fn(),
      updateSubAgentRunStatuses: controller.applySubAgentStatusUpdates,
    });
    const event = (type, sequence, runId, fields) =>
      stream.handleServerEvent(
        serverRunEvent(type, sequence, {
          run_id: runId,
          agent_id: 'worker',
          session_id: 'child-session',
          ...fields,
        }),
      );
    const tool = reloadedRow('sub-work');
    tool.subAgentSession = { run_id: 'first' };
    const request = {
      tool,
      sessionState: ensureSessionState(chatState, 'parent', 'parent-session'),
    };
    await controller.loadSubAgentWork(request);
    await controller.cancelSubAgent(request);
    event('run_cancelled', 4, 'first', { timing: { duration_ms: 5100 } });
    expect(chatState.subAgentStatuses).toMatchObject({
      'run:first': 'cancelled',
      'runDuration:first': 5100,
      'session:worker::child-session': 'queued',
      'workQueue:sub-work': 'next',
      'sessionRun:worker::child-session': '',
      'sessionStarted:worker::child-session': '',
      'sessionDuration:worker::child-session': null,
      'sessionTool:worker::child-session': '',
    });
    expect(subAgentDotStatus(tool, chatState.subAgentStatuses)).toBe('running');
    expect(subAgentLastToolName(tool, chatState.subAgentStatuses)).toBe('');
    expect(
      subAgentToolStatusLabel(tool, 'running', chatState.subAgentStatuses),
    ).toBe('');

    await controller.loadSubAgentWork(request);
    event('tool_call_started', 3, 'first', {
      output: { tool_call: { name: 'bash' } },
    });
    expect(
      chatState.subAgentStatuses['sessionTool:worker::child-session'],
    ).toBe('');
    const inspecting = controller.loadSubAgentWork(request);
    event('tool_call_started', 2, 'third', {
      output: { tool_call: { name: 'write' } },
    });
    pending.resolve({ ...running, run_id: 'third', tool_name: 'read' });
    await inspecting;
    event('run_completed', 3, 'second', { timing: { duration_ms: 300 } });
    expect(chatState.subAgentStatuses).toMatchObject({
      'run:second': 'completed',
      'runDuration:second': 300,
      'session:worker::child-session': 'running',
      'sessionRun:worker::child-session': 'third',
      'sessionDuration:worker::child-session': null,
      'sessionTool:worker::child-session': 'write',
    });
    expect(subAgentLastToolName(tool, chatState.subAgentStatuses)).toBe(
      'write',
    );
  });

  it('confirms the next Queue item across a delayed Run end and an older hover response', async () => {
    const hover = deferred();
    const confirmation = deferred();
    const running = {
      status: 'running',
      run_id: 'original',
      generation_id: 'generation',
      running: [{ kind: 'command', id: 'old', label: 'old' }],
    };
    const queued = {
      status: 'queued',
      item_id: 'next',
      generation_id: 'generation',
      running: [],
    };
    const inspectSubAgentWork = vi
      .fn()
      .mockResolvedValueOnce(running)
      .mockReturnValueOnce(hover.promise)
      .mockReturnValueOnce(confirmation.promise)
      .mockResolvedValue(queued);
    const stopSubAgent = vi.fn().mockResolvedValue({ stopped: 1 });
    const { chatState, controller } = setupController({
      operationOverrides: { stopSubAgent, inspectSubAgentWork },
    });
    const request = {
      tool: reloadedRow('sub-work'),
      sessionState: ensureSessionState(chatState, 'parent', 'parent-session'),
    };
    await controller.loadSubAgentWork(request);
    const hovering = controller.loadSubAgentWork(request);
    const stopping = controller.cancelSubAgent(request);
    await vi.waitFor(() =>
      expect(inspectSubAgentWork).toHaveBeenCalledTimes(3),
    );
    controller.applySubAgentStatusUpdates({
      'run:original': 'cancelled',
      'session:worker::child-session': 'cancelled',
    });
    confirmation.resolve(queued);
    await stopping;
    hover.resolve(running);
    await hovering;
    expect(inspectSubAgentWork).toHaveBeenCalledTimes(4);
    expect(stopSubAgent).toHaveBeenCalledOnce();
    expect(chatState.subAgentStatuses).toMatchObject({
      'run:original': 'cancelled',
      'session:worker::child-session': 'queued',
      'workQueue:sub-work': 'next',
      'workRun:sub-work': '',
    });
    expect(chatState.subAgentWork['sub-work']).toMatchObject({
      runId: '',
      model: '',
      running: [],
    });
  });

  it.each(['stale', 'legacy', 'legacy-run', 'unconfirmed'])(
    'never redirects a stop to another task at the same address (%s)',
    async (row) => {
      const inspectSubAgentWork = vi.fn();
      if (row === 'stale') {
        inspectSubAgentWork.mockRejectedValue(
          new ApiClientError('run_not_found', 'Missing work'),
        );
      } else {
        inspectSubAgentWork.mockResolvedValue({
          status: 'queued',
          item_id: 'new',
          generation_id: 'generation',
        });
      }
      const loadChatHistory = vi.fn().mockResolvedValue({
        active_run: { run_id: 'current' },
      });
      const cancelRun = vi.fn().mockResolvedValue({ status: 'completed' });
      const stopSubAgent = vi.fn();
      const { chatState, controller } = setupController({
        operationOverrides: {
          inspectSubAgentWork,
          loadChatHistory,
          cancelRun,
          stopSubAgent,
        },
      });
      const tool = reloadedRow('old-work');
      const legacy = row.startsWith('legacy');
      if (legacy) delete tool.result.data.id;
      if (row === 'legacy-run') tool.result.data.run_id = 'earlier';
      const sessionState = ensureSessionState(
        chatState,
        'parent',
        'parent-session',
      );
      await expect(
        controller.cancelSubAgent({ tool, sessionState }),
      ).resolves.toBe(false);
      expect(inspectSubAgentWork).toHaveBeenCalledTimes(legacy ? 0 : 1);
      expect(loadChatHistory).toHaveBeenCalledTimes(row === 'legacy' ? 1 : 0);
      expect(stopSubAgent).not.toHaveBeenCalled();
      expect(cancelRun.mock.calls).toEqual(
        row === 'legacy-run' ? [['earlier', { reason: 'user' }]] : [],
      );
      if (row === 'legacy-run')
        expect(chatState.subAgentStatuses['run:earlier']).toBe('completed');
    },
  );

  it('restores task timing from the tree without inspecting each child or replacing newer events', async () => {
    const pending = deferred();
    const inspectSubAgentWork = vi
      .fn()
      .mockReturnValueOnce(pending.promise)
      .mockResolvedValueOnce({
        run_id: 'latest',
        status: 'failed',
        generation_id: 'generation',
      });
    const { chatState, controller } = setupController({
      operationOverrides: { inspectSubAgentWork },
    });
    const entry = {
      id: 'sub-old',
      generation_id: 'generation',
      agent_id: 'worker@other',
      session_id: 'child',
      parent_id: null,
      status: 'working',
      run_id: 'original',
      started_at: '2026-11-03T10:00:00Z',
      tool_name: 'read',
    };
    const tree = [
      entry,
      {
        ...entry,
        id: 'sub-done',
        session_id: 'done',
        status: 'idle',
        run_id: null,
        last_run_id: 'finished',
        last_run_status: 'completed',
        duration_ms: 1500,
      },
    ];
    controller.reconcileSubAgentTree(tree, chatState.subAgentStatuses);
    const working = chatState.subAgentStatuses;
    controller.reconcileSubAgentTree(tree, working);
    expect(chatState.subAgentStatuses).toBe(working);
    expect(inspectSubAgentWork).not.toHaveBeenCalled();
    expect(working).not.toHaveProperty('session:worker@other::done');
    expect(working).toMatchObject({
      'session:worker@other::child': 'running',
      'sessionStarted:worker@other::child': entry.started_at,
      'sessionTool:worker@other::child': 'read',
      'workRun:sub-old': 'original',
    });

    const hover = controller.loadSubAgentWork({
      target: { agentId: entry.agent_id, sessionId: entry.session_id },
      subAgentId: entry.id,
    });
    const writing = {
      'sessionTool:worker@other::child': 'write',
      'runTool:original': 'write',
    };
    controller.applySubAgentStatusUpdates(writing);
    const beforeRepeat = chatState.subAgentStatuses;
    controller.applySubAgentStatusUpdates(writing);
    controller.reconcileSubAgentTree(tree, beforeRepeat);
    expect(chatState.subAgentStatuses['runTool:original']).toBe('write');
    expect(chatState.subAgentStatuses['sessionTool:worker@other::child']).toBe(
      'write',
    );
    controller.applySubAgentStatusUpdates({
      'session:worker@other::child': 'failed',
      'sessionRun:worker@other::child': 'latest',
      'run:latest': 'failed',
    });
    pending.resolve({ run_id: 'original', status: 'running' });
    await hover;
    expect(chatState.subAgentStatuses['workRun:sub-old']).toBe('latest');
    expect(inspectSubAgentWork).toHaveBeenCalledWith({
      id: 'sub-old',
      agent_id: 'worker@other',
      session_id: 'child',
    });

    // An older tree read must not resurrect the Session after a live end.
    controller.reconcileSubAgentTree(tree, working);
    expect(chatState.subAgentStatuses['session:worker@other::child']).toBe(
      'failed',
    );

    // A later snapshot can start and finish another Run of the same Session.
    const next = { ...entry, run_id: 'next', tool_name: null };
    controller.reconcileSubAgentTree([next], chatState.subAgentStatuses);
    expect(chatState.subAgentStatuses).toMatchObject({
      'session:worker@other::child': 'running',
      'workRun:sub-old': 'next',
      'sessionTool:worker@other::child': '',
    });
    const idle = [
      {
        ...next,
        status: 'idle',
        run_id: null,
        last_run_id: 'next',
        last_run_status: 'failed',
        duration_ms: 4200,
      },
    ];
    controller.reconcileSubAgentTree(idle, chatState.subAgentStatuses);
    const settled = chatState.subAgentStatuses;
    controller.reconcileSubAgentTree(idle, settled);
    expect(chatState.subAgentStatuses).toBe(settled);
    expect(settled).toMatchObject({
      'session:worker@other::child': 'failed',
      'sessionStarted:worker@other::child': entry.started_at,
      'sessionDuration:worker@other::child': 4200,
      'workRun:sub-old': 'next',
    });
    expect(inspectSubAgentWork).toHaveBeenCalledTimes(2);
  });
});

describe('Sub-Agent work', () => {
  it.each([true, false])(
    'reads exact Sub-Agent work (Tool row loaded: %s)',
    async (toolLoaded) => {
      const inspectSubAgentWork = vi.fn().mockResolvedValue({
        id: 'sub-work',
        agent_id: 'worker',
        project_id: 'project-one',
        session_id: 'child-session',
        run_id: 'child-run',
        status: 'completed',
        model: 'test/fallback',
        thinking_effort: 'high',
        reply_target: 'user',
        running: [
          { kind: 'subagent', id: 'sub_inner', label: 'Inner worker' },
          { kind: 'command', id: 'cmd_1', label: 'npm run dev' },
          { kind: 'unknown', id: 'x', label: 'dropped' },
        ],
      });
      const { chatState, controller } = setupController({
        operationOverrides: { inspectSubAgentWork },
      });

      await expect(
        controller.loadSubAgentWork({
          ...(toolLoaded
            ? { tool: reloadedRow('sub-work') }
            : {
                target: {
                  agentId: 'worker@project-one',
                  sessionId: 'child-session',
                },
                subAgentId: 'sub-work',
              }),
          projectId: 'project-one',
        }),
      ).resolves.toBe(true);

      expect(inspectSubAgentWork).toHaveBeenCalledWith({
        id: 'sub-work',
        agent_id: 'worker@project-one',
        session_id: 'child-session',
      });
      expect(chatState.subAgentWork).toEqual({
        'sub-work': {
          runId: 'child-run',
          agentId: 'worker@project-one',
          model: 'test/fallback',
          thinkingEffort: 'high',
          repliesToUser: true,
          running: [
            { kind: 'subagent', id: 'sub_inner', label: 'Inner worker' },
            { kind: 'command', id: 'cmd_1', label: 'npm run dev' },
          ],
        },
      });
      expect(chatState.subAgentStatuses).toMatchObject({
        'run:child-run': 'completed',
        'workRun:sub-work': 'child-run',
        [`sessionRun:${toolLoaded ? 'worker' : 'worker@project-one'}::child-session`]:
          'child-run',
      });
    },
  );

  it.each([true, false])(
    'stops all Sub-Agent work (Tool row loaded: %s)',
    async (toolLoaded) => {
      const stopSubAgent = vi.fn().mockResolvedValue({ stopped: 2 });
      const inspectSubAgentWork = vi.fn().mockResolvedValue({
        status: 'completed',
        generation_id: 'generation',
        running: [],
      });
      const { chatState, controller } = setupController({
        operationOverrides: { stopSubAgent, inspectSubAgentWork },
      });
      const parent = ensureSessionState(chatState, 'alpha', 'parent');
      loadHistory(parent, [], { generation: 'original' });
      const stop = () =>
        controller.stopSubAgentWork({
          ...(toolLoaded
            ? { tool: reloadedRow('sub-work') }
            : {
                subAgentId: 'sub-work',
                target: {
                  agentId: 'worker@project-one',
                  sessionId: 'child-session',
                },
              }),
          sessionState: parent,
          projectId: 'project-one',
        });

      await expect(stop()).resolves.toBe(true);
      expect(stopSubAgent).toHaveBeenCalledWith({
        agent_id: 'worker@project-one',
        session_id: 'child-session',
        id: 'sub-work',
        expected_generation_id: 'generation',
        scope: 'tree',
      });
      expect(inspectSubAgentWork).toHaveBeenCalledTimes(2);

      inspectSubAgentWork.mockRejectedValueOnce(new Error('Read failed'));
      await expect(stop()).resolves.toBe(true);
      expect(parent.actionError).toContain('Read failed');

      stopSubAgent.mockRejectedValueOnce(
        new ApiClientError('internal', 'Offline'),
      );
      inspectSubAgentWork.mockRejectedValueOnce(new Error('Read failed'));
      await expect(stop()).resolves.toBe(false);
      expect(parent.actionError).toContain('Offline');
      expect(parent.actionError).not.toContain('Read failed');

      const late = deferred();
      stopSubAgent.mockReturnValueOnce(late.promise);
      const stopping = stop();
      loadHistory(parent, [], { generation: 'replacement' });
      late.reject(new Error('former Parent Session'));
      await stopping;
      expect(parent.actionError).toBe('');
    },
  );

  it('leaves a row without a Sub-Agent id uninspected', async () => {
    const inspectSubAgentWork = vi.fn();
    const { chatState, controller } = setupController({
      operationOverrides: { inspectSubAgentWork },
    });
    const legacy = reloadedRow('');
    delete legacy.result.data.id;

    await expect(controller.loadSubAgentWork({ tool: legacy })).resolves.toBe(
      false,
    );

    expect(inspectSubAgentWork).not.toHaveBeenCalled();
    expect(chatState.subAgentWork).toEqual({});
  });
});

function reloadedRows(count) {
  return Array.from({ length: count }, (_, index) => {
    const tool = reloadedRow(`sub-${index}`);
    tool.result.data.session_id = `child-${index}`;
    return tool;
  });
}

// A `run` row restored from History: its result names the Sub-Agent and its
// Session, but not the child Run.
function reloadedRow(workId) {
  return {
    type: 'tool_call',
    name: 'subagent',
    status: 'success',
    arguments: {
      action: 'run',
      agent_id: 'worker',
      content: 'Run in the background',
    },
    result: {
      ok: true,
      data: {
        id: workId,
        agent_id: 'worker',
        session_id: 'child-session',
        status: 'running',
      },
    },
  };
}

const OUTCOME = { memory: 1, skills: 0, undone: false };
const REVIEW_CHANGES = [
  {
    store: 'memory',
    kind: 'added',
    revisions: [1],
    undone: false,
    scope: 'user',
    text: 'Prefers short answers.',
  },
];

// A source Session whose finished review saved one Memory entry.
function reviewedSource(chatState, agentAddress = 'alpha') {
  const source = ensureSessionState(chatState, agentAddress, 'source');
  source.reflectionTasks = {
    'review-one': {
      sessionId: 'review-session',
      runKind: 'memory_reflection',
      status: 'completed',
      startedAt: '2026-09-05T10:00:00Z',
      outcome: OUTCOME,
    },
  };
  return source;
}

const runChanges = (undone) => ({
  agent_id: 'alpha',
  run_id: 'review-one',
  summary: { ...OUTCOME, undone },
  changes: REVIEW_CHANGES.map((change) => ({ ...change, undone })),
});

describe('Reflection reviews', () => {
  it('shows fresh History before restoring completed reflections for that Session', async () => {
    const timeline = deferred();
    const reviews = deferred();
    const loadReflectionRuns = vi.fn().mockReturnValue(reviews.promise);
    const { chatState, controller } = setupController({
      operationOverrides: {
        loadChatHistory: vi.fn().mockReturnValue(timeline.promise),
        loadReflectionRuns,
      },
    });
    const other = ensureSessionState(chatState, 'alpha', 'other');
    const loading = controller.loadHistoryForSession('alpha', 'source');
    const refreshing = controller.refreshReflections(
      chatState.sessions['alpha::source'],
    );
    expect(loadReflectionRuns).not.toHaveBeenCalled();
    timeline.resolve({ messages: [], history_generation: 'g1' });
    await loading;
    expect(chatState.sessions['alpha::source'].historyLoaded).toBe(true);
    expect(loadReflectionRuns).toHaveBeenCalledExactlyOnceWith({
      agent_id: 'alpha',
      session_id: 'source',
    });
    reviews.resolve({
      history_generation: 'g1',
      reflection_runs: [
        {
          ...reflectionRun(),
          agent_id: 'original',
          project_id: null,
          outcome: OUTCOME,
        },
      ],
    });
    await Promise.all([reviews.promise, refreshing]);
    expect(
      chatState.sessions['alpha::source'].reflectionTasks['review-one'],
    ).toEqual({
      sessionId: 'review-session',
      agentId: 'original',
      runKind: 'memory_reflection',
      status: 'completed',
      startedAt: '2026-09-05T10:00:00Z',
      outcome: OUTCOME,
    });
    expect(other.reflectionTasks).toEqual({});
  });

  it.each(['rename', 'failure', 'replacement'])(
    'retries an outstanding Reflection restore on incremental History after %s',
    async (reason) => {
      const first = deferred();
      const retry = deferred();
      const loadReflectionRuns = vi
        .fn()
        .mockReturnValueOnce(first.promise)
        .mockReturnValueOnce(retry.promise);
      const page = {
        messages: [],
        history_generation: 'g1',
        next_after: 'cursor',
      };
      const loadChatHistory = vi
        .fn()
        .mockResolvedValueOnce(page)
        .mockResolvedValue({ ...page, incremental: true });
      const { chatState, controller } = setupController({
        operationOverrides: { loadChatHistory, loadReflectionRuns },
        isDisplayedSession: () => true,
      });
      await controller.loadHistoryForSession('alpha', 'source');
      const source = chatState.sessions['alpha::source'];
      if (reason === 'rename') {
        controller.renameAgent('alpha', 'renamed');
      } else if (reason === 'failure') {
        source.actionError = 'Could not stop work';
        first.reject(new Error('offline'));
        await first.promise.catch(() => {});
        expect(source.actionError).toBe('Could not stop work');
      } else {
        first.resolve({
          history_generation: 'other',
          reflection_runs: [reflectionRun()],
        });
        await first.promise;
        expect(source.reflectionTasks).toEqual({});
      }
      const owner = reason === 'rename' ? 'renamed' : 'alpha';
      await controller.loadHistoryForSession(owner, 'source');
      expect(loadChatHistory).toHaveBeenLastCalledWith(
        expect.objectContaining({ after: 'cursor' }),
      );
      expect(loadReflectionRuns).toHaveBeenLastCalledWith({
        agent_id: owner,
        session_id: 'source',
      });
      await controller.loadHistoryForSession(owner, 'source');
      expect(loadReflectionRuns).toHaveBeenCalledTimes(2);
      retry.resolve({
        history_generation: 'g1',
        reflection_runs: [reflectionRun('completed', 'current')],
      });
      await retry.promise;
      if (reason === 'rename') {
        first.resolve({
          history_generation: 'g1',
          reflection_runs: [reflectionRun()],
        });
        await first.promise;
      }
      expect(Object.keys(source.reflectionTasks)).toEqual(['current']);
      await controller.loadHistoryForSession(owner, 'source');
      expect(loadReflectionRuns).toHaveBeenCalledTimes(2);
    },
  );

  it('recovers a reflection completed while disconnected and deduplicates connection snapshots', async () => {
    const loadReflectionRuns = vi
      .fn()
      .mockResolvedValue({ reflection_runs: [reflectionRun()] });
    const { chatState, controller } = setupController({
      operationOverrides: { loadReflectionRuns },
      isDisplayedSession: (agent, session) =>
        agent === 'alpha@project' && session === 'source',
    });
    const source = ensureSessionState(chatState, 'alpha@project', 'source');
    const snapshot = { active_runs: [], queues: [] };
    controller.applyConnectionSnapshot(snapshot);
    controller.applyConnectionSnapshot(snapshot);
    await vi.waitFor(() =>
      expect(source.reflectionTasks['review-one']?.status).toBe('completed'),
    );
    expect(loadReflectionRuns).toHaveBeenCalledExactlyOnceWith({
      agent_id: 'alpha@project',
      session_id: 'source',
    });
  });

  it('keeps newer live results when a reflection restore response arrives late', async () => {
    const response = deferred();
    const { chatState, controller } = setupController({
      operationOverrides: {
        loadChatHistory: vi.fn().mockResolvedValue({ messages: [] }),
        loadReflectionRuns: vi.fn().mockReturnValue(response.promise),
      },
    });
    const source = ensureSessionState(chatState, 'alpha', 'source');
    await controller.loadHistoryForSession('alpha', 'source');
    const terminal = {
      sessionId: 'review-session',
      runKind: 'memory_reflection',
      status: 'failed',
      startedAt: '2026-09-05T10:00:00Z',
    };
    source.reflectionTasks = {
      'review-one': terminal,
      'new-review': { ...terminal, status: 'running' },
    };
    response.resolve({
      reflection_runs: [reflectionRun('running')],
    });
    await response.promise;
    expect(source.reflectionTasks['review-one']).toBe(terminal);
    expect(source.reflectionTasks['new-review'].status).toBe('running');
  });

  it('ignores an obsolete reconnect response and removes deleted review rows', async () => {
    const response = deferred();
    const { chatState, controller } = setupController({
      operationOverrides: {
        loadReflectionRuns: vi
          .fn()
          .mockReturnValueOnce(response.promise)
          .mockResolvedValue({ reflection_runs: [] }),
        loadChatHistory: vi.fn().mockResolvedValue({ messages: [] }),
      },
      isDisplayedSession: () => true,
    });
    const source = ensureSessionState(chatState, 'alpha', 'source');
    source.reflectionTasks = {
      stale: { sessionId: 'deleted', status: 'completed' },
    };
    controller.applyConnectionSnapshot({ active_runs: [] });
    await controller.loadHistoryForSession('alpha', 'source');
    response.resolve({ reflection_runs: [reflectionRun('running')] });
    await Promise.resolve();
    expect(source.reflectionTasks).toEqual({});
  });

  it.each(['load', 'recovery'])(
    'refreshes Reflections on a replacement Session during incremental %s',
    async (mode) => {
      const stale = deferred();
      const changes = deferred();
      const undo = deferred();
      const { chatState, controller } = setupController({
        operationOverrides: {
          loadChatHistory: vi.fn().mockResolvedValue({
            history_generation: 'next',
            history_reset: true,
            messages: [],
            items: [],
          }),
          loadReflectionRuns: vi
            .fn()
            .mockReturnValueOnce(stale.promise)
            .mockResolvedValue({
              history_generation: 'next',
              reflection_runs: [reflectionRun('completed', 'new-review')],
            }),
          loadLearningChanges: vi.fn().mockReturnValue(changes.promise),
          undoLearningChanges: vi.fn().mockReturnValue(undo.promise),
        },
      });
      const source = reviewedSource(chatState);
      loadHistory(source, [], { generation: 'old', nextAfter: 'cursor' });
      const pending = [
        controller.refreshReflections(source),
        controller.loadReflectionChanges(source, 'review-one'),
        controller.undoReflection(source, 'review-one'),
      ];
      if (mode === 'load')
        await controller.loadHistoryForSession(
          source.agentId,
          source.sessionId,
        );
      else await controller.reconcileRunSession(source, 'former-run');
      expect(Object.keys(source.reflectionTasks)).toEqual(['new-review']);
      stale.resolve({ reflection_runs: [reflectionRun()] });
      changes.resolve(runChanges(false));
      undo.resolve(runChanges(true));
      await Promise.all(pending);
      expect(source.reflectionDetails).toEqual({});
      expect(Object.keys(source.reflectionTasks)).toEqual(['new-review']);
    },
  );
});

describe('Review changes', () => {
  it.each([
    ['alpha', null, null],
    ['beta', 'alpha', null],
    ['beta@project', 'alpha', null],
    ['beta', 'alpha', 'renamed'],
  ])(
    'loads and undoes a review shown under %s using its owner %s',
    async (sourceAddress, owner, renamed) => {
      const loadLearningChanges = vi.fn().mockResolvedValue(runChanges(false));
      const undoLearningChanges = vi.fn().mockResolvedValue(runChanges(true));
      const { chatState, controller } = setupController({
        operationOverrides: { loadLearningChanges, undoLearningChanges },
      });
      const source = reviewedSource(chatState, sourceAddress);
      if (owner) source.reflectionTasks['review-one'].agentId = owner;
      if (renamed) controller.renameAgent(owner, renamed);

      expect(await controller.loadReflectionChanges(source, 'review-one')).toBe(
        true,
      );
      expect(loadLearningChanges).toHaveBeenCalledExactlyOnceWith(
        renamed ?? 'alpha',
        'review-one',
      );
      expect(source.reflectionDetails['review-one']).toMatchObject({
        changes: REVIEW_CHANGES,
        loading: false,
        loadError: '',
      });

      expect(await controller.undoReflection(source, 'review-one')).toBe(true);
      expect(undoLearningChanges).toHaveBeenCalledExactlyOnceWith(
        renamed ?? 'alpha',
        'review-one',
      );
      // The row now says it was undone, and its list shows what was taken back.
      expect(source.reflectionTasks['review-one'].outcome).toEqual({
        ...OUTCOME,
        undone: true,
      });
      expect(source.reflectionDetails['review-one']).toMatchObject({
        changes: [{ ...REVIEW_CHANGES[0], undone: true }],
        undoing: false,
        undoError: null,
      });

      // Only Identity Agents learn: a Project Session has no review changes.
      const project = reviewedSource(chatState, 'alpha@project');
      expect(
        await controller.loadReflectionChanges(project, 'review-one'),
      ).toBe(false);
      expect(await controller.undoReflection(project, 'review-one')).toBe(
        false,
      );
      expect(loadLearningChanges).toHaveBeenCalledOnce();
      expect(undoLearningChanges).toHaveBeenCalledOnce();
    },
  );

  it('keeps a successful undo when reads from before a rename and during undo finish late', async () => {
    const beforeRename = deferred();
    const reopened = deferred();
    const undo = deferred();
    const { chatState, controller } = setupController({
      operationOverrides: {
        loadLearningChanges: vi
          .fn()
          .mockReturnValueOnce(beforeRename.promise)
          .mockReturnValueOnce(reopened.promise),
        undoLearningChanges: vi.fn().mockReturnValue(undo.promise),
      },
    });
    const source = reviewedSource(chatState);
    const first = controller.loadReflectionChanges(source, 'review-one');
    controller.renameAgent('alpha', 'renamed');
    const undoing = controller.undoReflection(source, 'review-one');
    const second = controller.loadReflectionChanges(source, 'review-one');
    undo.resolve(runChanges(true));
    expect(await undoing).toBe(true);

    beforeRename.resolve(runChanges(false));
    reopened.resolve(runChanges(false));
    expect(await Promise.all([first, second])).toEqual([false, false]);
    expect(source.reflectionTasks['review-one'].outcome.undone).toBe(true);
    expect(source.reflectionDetails['review-one']).toMatchObject({
      changes: runChanges(true).changes,
      loading: false,
      undoing: false,
    });
  });

  it('keeps a refused undo with the later change that blocks it until the list reopens', async () => {
    const conflict = {
      store: 'memory',
      revision: 1,
      scope: 'user',
      text: 'Prefers short answers.',
      later: { revision: 2, at: '2026-09-05T10:30:00Z', actor: 'rpc' },
    };
    const refusal = new ApiClientError(
      'learning_undo_conflict',
      'Nothing was undone.',
      { details: { code: 'learning_undo_conflict', data: conflict } },
    );
    const failure = new ApiClientError(
      'domain_error',
      'The undo failed part-way. Undo again to finish.',
    );
    const pending = deferred();
    const loadLearningChanges = vi
      .fn()
      .mockReturnValueOnce(pending.promise)
      .mockResolvedValue(runChanges(true));
    const undoLearningChanges = vi
      .fn()
      .mockRejectedValueOnce(refusal)
      .mockRejectedValueOnce(failure);
    const { chatState, controller } = setupController({
      operationOverrides: { loadLearningChanges, undoLearningChanges },
    });
    const source = reviewedSource(chatState);

    const loading = controller.loadReflectionChanges(source, 'review-one');
    expect(await controller.undoReflection(source, 'review-one')).toBe(false);
    pending.resolve(runChanges(false));
    expect(await loading).toBe(true);
    expect(source.reflectionDetails['review-one']).toMatchObject({
      changes: REVIEW_CHANGES,
      loading: false,
      undoing: false,
      undoError: { conflict, message: 'Nothing was undone.' },
    });
    expect(source.reflectionTasks['review-one'].outcome).toEqual(OUTCOME);
    expect(loadLearningChanges).toHaveBeenCalledOnce();
    loadLearningChanges.mockClear();

    // A failure while writing may leave part of the review undone, so the
    // review is read again.
    expect(await controller.undoReflection(source, 'review-one')).toBe(false);
    expect(source.reflectionDetails['review-one'].undoError).toEqual({
      conflict: null,
      message: failure.message,
    });
    await vi.waitFor(() =>
      expect(source.reflectionDetails['review-one'].changes).toEqual(
        runChanges(true).changes,
      ),
    );
    expect(loadLearningChanges).toHaveBeenCalledExactlyOnceWith(
      'alpha',
      'review-one',
    );
    expect(source.reflectionDetails['review-one'].undoError).toEqual({
      conflict: null,
      message: failure.message,
    });

    // Reopening the list reads the review again; an old refusal no longer
    // describes it.
    expect(await controller.loadReflectionChanges(source, 'review-one')).toBe(
      true,
    );
    expect(source.reflectionDetails['review-one'].undoError).toBeNull();
  });
});

describe('handed-off command statuses', () => {
  const live = (status, { sessionId = 'session-one', stillRunning } = {}) => ({
    status,
    stillRunning: stillRunning === true,
    sessionId,
  });
  const state = (status, stillRunning = false) => ({ status, stillRunning });

  it('joins live command states by Session, the further state winning, until a reconnect may have missed an end', async () => {
    const stopCommand = vi
      .fn()
      .mockResolvedValue({ stopped: true, status: 'stopped' });
    // A fork holds its source's command ids; the server knows the command
    // only in the Session that started it.
    const loadCommandOutput = vi.fn((sessionId) =>
      sessionId === 'session-fork'
        ? Promise.reject(
            new ApiClientError('command_not_found', 'Unknown command'),
          )
        : Promise.resolve({ status: 'running', still_running: false }),
    );
    const { chatState, controller } = setupController({
      operationOverrides: { stopCommand, loadCommandOutput },
    });
    const sessionState = ensureSessionState(chatState, 'alpha', 'session-one');
    const forwarded = {
      cmd_one: live('running'),
      cmd_two: live('completed', { stillRunning: true }),
      cmd_source: live('running', { sessionId: 'session-source' }),
    };

    controller.applyCommandStatuses(forwarded);
    await controller.stopCommand({ sessionState, commandId: 'cmd_one' });
    // App's map still holds the `running` from before the stop's own event.
    controller.applyCommandStatuses({ ...forwarded });
    expect(chatState.commandStatuses).toEqual({
      'session-one': {
        cmd_one: state('stopped'),
        cmd_two: state('completed', true),
      },
      'session-source': { cmd_source: state('running') },
    });

    // Processes left running never start again.
    controller.applyCommandStatuses({
      ...forwarded,
      cmd_two: live('completed'),
    });
    expect(chatState.commandStatuses['session-one'].cmd_two).toEqual(
      state('completed'),
    );

    // What the fork learned stays the fork's.
    for (const sessionId of ['session-fork', 'session-source']) {
      await controller.loadCommandOutput({
        sessionState: ensureSessionState(chatState, 'alpha', sessionId),
        commandId: 'cmd_source',
      });
    }
    expect(chatState.commandStatuses['session-fork']).toEqual({
      cmd_source: state('ended'),
    });
    expect(chatState.commandStatuses['session-source']).toEqual({
      cmd_source: state('running'),
    });

    // App starts its map over after a replay gap; what the stop learned
    // goes too.
    controller.applyConnectionSnapshot({
      replay_status: 'gap',
      active_runs: [],
    });
    controller.applyCommandStatuses({});
    expect(chatState.commandStatuses).toEqual({});
  });
});
