import { afterEach, describe, expect, it, vi } from 'vitest';

import {
  createAppController,
  createAppControllerState,
} from '../appController.js';
import {
  CONNECTION_STATUS_CONNECTED,
  CONNECTION_STATUS_DISCONNECTED,
} from '../connectionState.js';
import { modelFavoriteFields } from '../modelFavorites.svelte.js';
import { providerUsage } from '../providerUsage.svelte.js';
import { MAX_SESSION_INVALIDATIONS } from '../sessionInvalidation.js';

const favorites = vi.hoisted(() => ({
  load: vi.fn().mockResolvedValue({ models: [] }),
  save: vi.fn().mockResolvedValue({ models: [] }),
}));

vi.mock('../api.js', async (importOriginal) => ({
  ...(await importOriginal()),
  listModelFavorites: favorites.load,
  setModelFavorite: favorites.save,
}));

function setup(overrides = {}) {
  const state = createAppControllerState();
  const actions = {
    onAppError: vi.fn(),
    onLoadProjects: vi.fn(),
    onReloadAgents: vi.fn(),
    onComputersChanged: vi.fn(),
    onPublicResourceChange: vi.fn(),
    readDataStoreStatus: vi.fn().mockResolvedValue({ incidents: [] }),
    readBackgroundActivity: vi.fn().mockResolvedValue({ activities: [] }),
    readApplicationUpdate: vi.fn().mockResolvedValue({ installed: false }),
  };
  const controller = createAppController({
    state,
    unavailableNoticeDelayMs: 10,
    restoredNoticeDurationMs: 10,
    ...actions,
    ...overrides,
  });
  return { actions, controller, state };
}

// Every refresh token of the App projection, e.g. { models: 0, cron: 1 }.
function refreshTokens(state) {
  return Object.fromEntries(
    Object.entries(state)
      .filter(([key]) => key.endsWith('RefreshToken'))
      .map(([key, value]) => [key.replace(/RefreshToken$/, ''), value]),
  );
}

const tokensBumped = (state, bumped) =>
  Object.fromEntries(
    Object.keys(refreshTokens(state)).map((name) => [
      name,
      bumped.includes(name) ? 1 : 0,
    ]),
  );

const resourceChanged = (kind, scope) => ({
  type: 'resource_changed',
  payload: scope === undefined ? { kind } : { kind, scope },
});

afterEach(() => {
  vi.useRealTimers();
});

describe('App controller', () => {
  it('uses the hello approval snapshot and ignores older replay across reconnects', async () => {
    const onExtensionChange = vi.fn();
    const { controller, state } = setup({ onExtensionChange });
    const request = { id: 'one' };
    await controller.handleServerEvent({
      type: 'connection_ready',
      permissions_approvals: { revision: 3, requests: [null] },
    });
    await controller.handleServerEvent({
      type: 'permissions_approvals',
      payload: { revision: 2, requests: [request] },
    });
    expect(state.permissionApprovals.requests).toEqual([]);
    expect(onExtensionChange).not.toHaveBeenCalled();
    await controller.handleServerEvent({
      type: 'permissions_approvals',
      payload: {
        revision: 4,
        requests: [request, { id: 'broken', ancestors: [null] }],
      },
    });
    expect(state.permissionApprovals.requests).toEqual([request]);
    expect(onExtensionChange).toHaveBeenCalledExactlyOnceWith({
      owner: null,
      resource: 'permissions_approvals',
      ids: [],
      revision: 4,
    });
    await controller.handleServerEvent({
      type: 'connection_ready',
      permissions_approvals: { revision: 0, requests: [] },
    });
    expect(state.permissionApprovals).toEqual({ revision: 0, requests: [] });
  });

  it('updates passive Provider observations after the hello snapshot and skips its replay', async () => {
    const { controller, state } = setup();
    const snapshot = {
      connection: 'openrouter:api-key',
      account: 'work',
      windows: [],
      credits: { enabled: true, balance: 0 },
    };
    const other = { ...snapshot, account: 'default' };
    providerUsage.report = { providers: [snapshot] };
    await controller.handleServerEvent({
      type: 'connection_ready',
      last_sequence: 8,
      provider_usage: [
        null,
        snapshot,
        { connection: 'broken', windows: [null] },
        other,
      ],
    });
    expect(providerUsage.report).toBeNull();
    const report = { providers: [other] };
    providerUsage.report = report;
    await controller.handleServerEvent({
      ...resourceChanged('providers'),
      sequence: 8,
    });
    expect(providerUsage.report).toEqual(report);
    await controller.handleServerEvent({
      ...resourceChanged('providers'),
      sequence: 9,
    });
    expect(providerUsage.report).toBeNull();
    await controller.handleServerEvent({
      type: 'provider_usage_observed',
      sequence: 9,
      payload: { windows: null },
    });
    const empty = { ...snapshot, credits: null };
    for (const sequence of [7, 9]) {
      await controller.handleServerEvent({
        type: 'provider_usage_observed',
        sequence,
        payload: empty,
      });
      expect(state.providerObservations).toEqual(
        sequence === 7 ? [snapshot, other] : [other],
      );
    }
    const depleted = {
      ...snapshot,
      credits: { enabled: false, balance: 0, unit: 'USD' },
    };
    await controller.handleServerEvent({
      type: 'provider_usage_observed',
      sequence: 10,
      payload: depleted,
    });
    expect(state.providerObservations).toEqual([other, depleted]);
  });

  it('projects server events into run state and scoped invalidations', async () => {
    const onSpeechEvent = vi.fn();
    const { actions, controller, state } = setup({ onSpeechEvent });
    const listed = { run_id: 'run-listed', agent_id: 'alpha' };
    const hello = {
      type: 'connection_ready',
      replay_status: 'fresh',
      active_runs: [listed],
    };
    const started = { type: 'run_started', payload: { run_id: 'run-one' } };

    await controller.handleServerEvent(hello);
    await controller.handleServerEvent(started);
    await controller.handleServerEvent(
      resourceChanged('queue', {
        agent_id: 'alpha',
        session_id: 'session-one',
      }),
    );

    expect(state.connectionSnapshot).toBe(hello);
    expect(state.clientsRefreshToken).toBe(1);
    // Run events go to the feed, not into reactive App state.
    expect(controller.runEvents.read(0).events).toEqual([started]);
    expect(controller.runEvents.activeRuns.map((run) => run.run_id)).toEqual([
      'run-listed',
      'run-one',
    ]);
    expect(state).not.toHaveProperty('runServerEvents');
    expect(onSpeechEvent.mock.calls).toEqual([[hello], [started]]);
    expect(actions.onComputersChanged).toHaveBeenCalledExactlyOnceWith({
      replacePending: true,
    });
    expect(state.commandStatuses).toEqual({});
    expect(state.queueInvalidation).toEqual({
      agentId: 'alpha',
      projectId: null,
      sessionId: 'session-one',
    });
    await controller.handleServerEvent(resourceChanged('statistics'));
    expect(state.statisticsRefreshToken).toBe(1);
  });

  it('keeps the active Run on resume while delivering missed completions and later starts', async () => {
    const { controller } = setup();
    const run = {
      agent_id: 'alpha',
      session_id: 'one',
      run_id: 'current',
      controls: { stop: true },
    };
    await controller.handleServerEvent({
      type: 'connection_ready',
      active_runs: [run],
      replay_status: 'resumed',
      last_sequence: 13,
    });
    const previous = { ...run, run_id: 'previous' };
    const done = { type: 'run_completed', sequence: 12, payload: previous };
    const next = {
      type: 'run_started',
      sequence: 14,
      payload: { ...run, session_id: 'two', run_id: 'next' },
    };
    await controller.handleServerEvent({
      type: 'run_started',
      sequence: 11,
      payload: previous,
    });
    expect(controller.runEvents.activeRuns).toEqual([run]);
    await controller.handleServerEvent(done);
    await controller.handleServerEvent({
      type: 'run_started',
      sequence: 13,
      payload: run,
    });
    await controller.handleServerEvent(next);
    expect(controller.runEvents.read(0).events).toEqual([
      expect.objectContaining({ sequence: 11, snapshotReplay: true }),
      { ...done, snapshotReplay: true },
      expect.objectContaining({ sequence: 13, snapshotReplay: true }),
      next,
    ]);
    expect(controller.runEvents.runStarts).toBe(1);
    expect(controller.runEvents.lifecycle).toBe(2);
    expect(controller.runEvents.activeRuns.map((item) => item.run_id)).toEqual([
      'current',
      'next',
    ]);
  });

  it('records each sessions invalidation scope without a full refresh', async () => {
    const { controller, state } = setup();
    const sessionsEvent = (scope) => resourceChanged('sessions', scope);
    const terminalScope = {
      project_id: null,
      agent_id: 'alpha',
      session_id: 'session-one',
      run_id: 'run-one',
    };

    await controller.handleServerEvent(sessionsEvent(terminalScope));
    await controller.handleServerEvent(resourceChanged('sessions'));

    expect(state.sessionsRefreshToken).toBe(0);
    expect(state.sessionInvalidations).toEqual([
      { id: 1, scope: terminalScope },
      { id: 2, scope: null },
    ]);

    for (let index = 0; index < MAX_SESSION_INVALIDATIONS; index += 1) {
      await controller.handleServerEvent(sessionsEvent(terminalScope));
    }
    expect(state.sessionInvalidations).toHaveLength(MAX_SESSION_INVALIDATIONS);
    expect(state.sessionInvalidations[0].id).toBe(3);
    expect(state.sessionInvalidations.at(-1).id).toBe(
      MAX_SESSION_INVALIDATIONS + 2,
    );
  });

  it('turns a sessions deletion event into a Session deletion for Chat', async () => {
    const { controller, state } = setup();
    const deletionEvent = (scope) => resourceChanged('sessions', scope);

    // A plain list change (create/rename) names no deleted Session.
    await controller.handleServerEvent(
      deletionEvent({ agent_id: 'alpha', session_id: 'session-zero' }),
    );
    expect(state.sessionInvalidations).toHaveLength(1);
    expect(state.sessionDeletion).toBeNull();

    await controller.handleServerEvent(
      deletionEvent({
        agent_id: 'builder',
        project_id: 'vbot',
        deleted_session_id: 'session-one',
        next_session_id: 'session-two',
      }),
    );
    expect(state.sessionInvalidations).toHaveLength(2);
    expect(state.sessionDeletion).toEqual({
      agentAddress: 'builder@vbot',
      deletedSessionId: 'session-one',
      nextSessionId: 'session-two',
    });

    // Each event is a fresh deletion, even for the same identity Session. A
    // deletion without a landing leaves the Agent without a Session.
    const identityScope = {
      agent_id: 'alpha',
      project_id: null,
      deleted_session_id: 'session-three',
      next_session_id: null,
    };
    await controller.handleServerEvent(deletionEvent(identityScope));
    const first = state.sessionDeletion;
    await controller.handleServerEvent(deletionEvent(identityScope));
    expect(first).toEqual({
      agentAddress: 'alpha',
      deletedSessionId: 'session-three',
      nextSessionId: '',
    });
    expect(state.sessionDeletion).not.toBe(first);
  });

  it('keeps the latest state per command in a bounded map until a reconnect may have missed an end', async () => {
    const { controller, state } = setup();
    const statusChanged = (commandId, status, extra = {}) =>
      controller.handleServerEvent({
        type: 'command_status_changed',
        payload: {
          command_id: commandId,
          session_id: 'session-one',
          status,
          still_running: false,
          ...extra,
        },
      });
    const connectionReady = (replayStatus) =>
      controller.handleServerEvent({
        type: 'connection_ready',
        replay_status: replayStatus,
        active_runs: [],
      });

    await statusChanged('cmd_first', 'running');
    for (let index = 0; index < 205; index += 1) {
      await statusChanged(`cmd_${index}`, 'running');
    }
    await statusChanged('cmd_204', 'completed', {
      still_running: true,
      processes: ['node (pid 7)'],
      processes_observed_at: 2,
    });
    // A status without its Session cannot be shown in the right one.
    await statusChanged('cmd_unowned', 'running', { session_id: undefined });

    const commandIds = Object.keys(state.commandStatuses);
    expect(commandIds).toHaveLength(200);
    expect(state.commandStatuses.cmd_first).toBeUndefined();
    expect(commandIds[0]).toBe('cmd_5');
    expect(commandIds.at(-1)).toBe('cmd_204');
    expect(state.commandStatuses.cmd_204).toEqual({
      status: 'completed',
      stillRunning: true,
      processes: ['node (pid 7)'],
      processesObservedAt: 2,
      sessionId: 'session-one',
    });

    await connectionReady('resumed');
    expect(Object.keys(state.commandStatuses)).toHaveLength(200);
    for (const replayStatus of ['gap', 'epoch_changed']) {
      await statusChanged('cmd_204', 'running');
      await connectionReady(replayStatus);
      expect(state.commandStatuses).toEqual({});
    }
  });

  it('keeps the non-idle Session activity of each hello and applies its changes by Session key', async () => {
    const { controller, state } = setup();
    const row = (agentId, projectId, sessionId, activity, extra = {}) => ({
      project_id: projectId,
      agent_id: agentId,
      session_id: sessionId,
      state: activity,
      work_started_at: activity === 'idle' ? null : '2026-10-21T10:00:00+00:00',
      waiting_for: { subagents: 0, commands: 0, results: 0 },
      ...extra,
    });
    const hello = (rows, lastSequence) =>
      controller.handleServerEvent({
        type: 'connection_ready',
        active_runs: [],
        session_activity: rows,
        last_sequence: lastSequence,
      });
    const changed = (payload, sequence) =>
      controller.handleServerEvent({
        type: 'session_activity_changed',
        payload,
        sequence,
      });

    expect(state.sessionActivity).toBeNull();
    await hello([
      row('alpha', null, 'one', 'working', {
        work_span_id: 'span_a',
        contributes_to_agent_activity: false,
      }),
      row('builder', 'web', 'two', 'waiting', {
        waiting_for: { subagents: 2, commands: 1, results: 0 },
      }),
    ]);
    expect(state.sessionActivity).toEqual({
      'alpha::one': {
        agentAddress: 'alpha',
        sessionId: 'one',
        state: 'working',
        workSpanId: 'span_a',
        workStartedAt: '2026-10-21T10:00:00+00:00',
        waitingFor: { subagents: 0, commands: 0, results: 0 },
        contributesToAgentActivity: false,
      },
      'builder@web::two': {
        agentAddress: 'builder@web',
        sessionId: 'two',
        state: 'waiting',
        workSpanId: null,
        workStartedAt: '2026-10-21T10:00:00+00:00',
        waitingFor: { subagents: 2, commands: 1, results: 0 },
        contributesToAgentActivity: true,
      },
    });

    await changed(row('builder', 'web', 'two', 'working'));
    expect(state.sessionActivity['builder@web::two'].state).toBe('working');
    await changed({
      ...row('alpha', null, 'one', 'idle'),
      finished_work: { duration_ms: 1000 },
    });
    expect(Object.keys(state.sessionActivity)).toEqual(['builder@web::two']);

    // Every hello replaces what the previous connection reported.
    await hello([row('gamma', null, 'three', 'waiting')], 20);
    await changed(row('gamma', null, 'three', 'idle'), 20);
    await changed(row('alpha', null, 'one', 'working'), 19);
    expect(Object.keys(state.sessionActivity)).toEqual(['gamma::three']);
    await changed(row('gamma', null, 'three', 'working'), 21);
    expect(state.sessionActivity['gamma::three'].state).toBe('working');
    await hello(undefined);
    expect(state.sessionActivity).toEqual({});
  });

  it('keeps the latest pushed Recall index status', async () => {
    const { controller, state } = setup();
    expect(state.recallIndexStatus).toBeNull();

    for (const indexed of [10, 20]) {
      await controller.handleServerEvent({
        type: 'recall_index_status',
        payload: { state: 'indexing', indexed, waiting: 5 },
      });
    }

    expect(state.recallIndexStatus).toEqual({
      state: 'indexing',
      indexed: 20,
      waiting: 5,
    });
  });

  it('loads background activity on every connection and applies its pushes', async () => {
    const initial = [{ id: 'setup', state: 'running' }];
    const readBackgroundActivity = vi
      .fn()
      .mockResolvedValue({ activities: initial });
    const { controller, state } = setup({ readBackgroundActivity });
    expect(state.backgroundActivity).toEqual([]);

    for (const replayStatus of ['resumed', 'epoch_changed']) {
      await controller.handleServerEvent({
        type: 'connection_ready',
        replay_status: replayStatus,
        active_runs: [],
      });
    }
    expect(readBackgroundActivity).toHaveBeenCalledTimes(2);
    expect(state.backgroundActivity).toEqual(initial);

    await controller.handleServerEvent({
      type: 'connection_ready',
      last_sequence: 12,
      app: { activities: [] },
    });
    expect(readBackgroundActivity).toHaveBeenCalledTimes(2);
    await controller.handleServerEvent({
      type: 'activity_status',
      sequence: 11,
      payload: { activities: initial },
    });
    expect(state.backgroundActivity).toEqual([]);

    const oldRead = Promise.withResolvers();
    readBackgroundActivity.mockReturnValueOnce(oldRead.promise);
    const reconnect = controller.handleServerEvent({
      type: 'connection_ready',
    });
    await Promise.resolve();

    const activities = [{ id: 'recall_index', state: 'running' }];
    await controller.handleServerEvent({
      type: 'activity_status',
      payload: { activities },
    });
    expect(state.backgroundActivity).toEqual(activities);
    oldRead.resolve({ activities: initial });
    await reconnect;
    expect(state.backgroundActivity).toEqual(activities);
    await controller.handleServerEvent({
      type: 'activity_status',
      payload: {},
    });
    expect(state.backgroundActivity).toEqual([]);
  });

  it('reloads the data-store projection on connect and invalidation', async () => {
    const status = {
      incidents: [{ incident_id: 'recovery-one' }],
      secrets: { available: true },
    };
    const readDataStoreStatus = vi.fn().mockResolvedValue(status);
    const { controller, state } = setup({ readDataStoreStatus });
    expect(state).toMatchObject({ dataStoreIncident: null });

    await controller.handleServerEvent({
      type: 'connection_ready',
      replay_status: 'resumed',
      active_runs: [],
    });
    await controller.handleServerEvent(resourceChanged('data_store'));

    expect(readDataStoreStatus).toHaveBeenCalledTimes(2);
    expect(state.dataStoreIncident).toEqual(status.incidents[0]);
    expect(state.secretStore).toEqual(status.secrets);

    readDataStoreStatus.mockResolvedValueOnce({
      secrets: { available: false },
    });
    await controller.handleServerEvent(resourceChanged('data_store'));
    expect(state.dataStoreIncident).toEqual(status.incidents[0]);
    expect(state.secretStore).toEqual({ available: false });

    readDataStoreStatus.mockResolvedValueOnce({ incidents: [] });
    await controller.handleServerEvent(resourceChanged('data_store'));
    expect(state.dataStoreIncident).toBeNull();
    expect(state.secretStore).toEqual({ available: false });
  });

  it('reads the update check on connect and when the application changes', async () => {
    const available = {
      version_id: 'rel_new',
      version: '0.4.36',
      label: '0.4.36',
    };
    const readApplicationUpdate = vi
      .fn()
      .mockResolvedValueOnce({ installed: true, available: null })
      .mockResolvedValueOnce({ installed: true, available });
    const { controller, state } = setup({ readApplicationUpdate });

    await controller.handleServerEvent({ type: 'connection_ready' });
    expect(state.applicationUpdate).toEqual({
      installed: true,
      available: null,
    });
    await controller.handleServerEvent(resourceChanged('application'));

    expect(readApplicationUpdate).toHaveBeenCalledTimes(2);
    expect(state.applicationUpdate).toEqual({ installed: true, available });
  });

  it('reads the favorite Models on connect and when they change, and reports a failed save', async () => {
    const { actions, controller } = setup();
    const favorite = () => modelFavoriteFields('a/b').favorite;

    favorites.load.mockResolvedValueOnce({ models: ['a/b'] });
    await controller.handleServerEvent({ type: 'connection_ready' });
    await vi.waitFor(() => expect(favorite().active).toBe(true));

    favorites.load.mockResolvedValueOnce({ models: [] });
    await controller.handleServerEvent(resourceChanged('model_favorites'));
    expect(favorite().active).toBe(false);

    favorites.save.mockRejectedValueOnce(new Error('offline'));
    await favorite().toggle();
    expect(actions.onAppError).toHaveBeenCalledOnce();
  });

  it.each(['activity', 'data store'])(
    'keeps only the newest %s read and preserves it through failure and teardown',
    async (projection) => {
      const activity = projection === 'activity';
      const read = vi.fn();
      const { controller, state } = setup({
        [activity ? 'readBackgroundActivity' : 'readDataStoreStatus']: read,
      });
      const snapshot = (id) =>
        activity
          ? { activities: [{ id }] }
          : { incidents: [{ incident_id: id }], secrets: { id } };
      const refresh = () =>
        controller.handleServerEvent(
          activity
            ? { type: 'connection_ready' }
            : resourceChanged('data_store'),
        );
      const shown = () =>
        activity
          ? state.backgroundActivity
          : [state.dataStoreIncident, state.secretStore];
      const expected = activity
        ? [{ id: 'new' }]
        : [{ incident_id: 'new' }, { id: 'new' }];
      const oldRead = Promise.withResolvers();
      const newRead = Promise.withResolvers();
      read
        .mockReturnValueOnce(oldRead.promise)
        .mockReturnValueOnce(newRead.promise);
      const oldRefresh = refresh();
      const newRefresh = refresh();
      await Promise.resolve();
      newRead.resolve(snapshot('new'));
      await newRefresh;
      oldRead.resolve(snapshot('old'));
      await oldRefresh;
      expect(shown()).toEqual(expected);

      read.mockRejectedValueOnce(new Error('offline'));
      await refresh();
      expect(shown()).toEqual(expected);

      const teardownRead = Promise.withResolvers();
      read.mockReturnValueOnce(teardownRead.promise);
      const teardownRefresh = refresh();
      await Promise.resolve();
      controller.destroy();
      teardownRead.resolve(snapshot('after-destroy'));
      await teardownRefresh;
      expect(shown()).toEqual(expected);
    },
  );

  it('orders data-store reads around an acknowledgement without repeating its mutation', async () => {
    const oldRead = Promise.withResolvers();
    const afterWriteRead = Promise.withResolvers();
    const acknowledgement = Promise.withResolvers();
    const readDataStoreStatus = vi
      .fn()
      .mockReturnValueOnce(oldRead.promise)
      .mockReturnValueOnce(afterWriteRead.promise);
    const acknowledgeIncident = vi.fn(() => acknowledgement.promise);
    const { controller, state } = setup({
      readDataStoreStatus,
      acknowledgeIncident,
    });
    state.dataStoreIncident = { incident_id: 'recovery-one' };
    const oldRefresh = controller.handleServerEvent(
      resourceChanged('data_store'),
    );
    const ack = controller.acknowledgeDataStoreRecovery();
    expect(controller.acknowledgeDataStoreRecovery()).toBe(ack);
    const invalidation = controller.handleServerEvent(
      resourceChanged('data_store'),
    );
    await Promise.resolve();
    expect(acknowledgeIncident).toHaveBeenCalledExactlyOnceWith('recovery-one');
    expect(readDataStoreStatus).toHaveBeenCalledOnce();

    const next = {
      incidents: [{ incident_id: 'recovery-two' }],
      secrets: { available: true },
    };
    acknowledgement.resolve(next);
    await ack;
    expect(state.dataStoreIncident).toEqual(next.incidents[0]);
    expect(state.secretStore).toEqual(next.secrets);

    oldRead.resolve({ incidents: [{ incident_id: 'recovery-one' }] });
    await oldRefresh;
    expect(state.dataStoreIncident).toEqual(next.incidents[0]);
    expect(state.secretStore).toEqual(next.secrets);
    expect(readDataStoreStatus).toHaveBeenCalledTimes(2);

    afterWriteRead.resolve({ incidents: [], secrets: { available: false } });
    await invalidation;
    expect(state.dataStoreIncident).toBeNull();
    expect(state.secretStore).toEqual({ available: false });
  });

  it('keeps a failed acknowledgement visible and lets a waiting status read proceed', async () => {
    const acknowledgement = Promise.withResolvers();
    const incident = { incident_id: 'recovery-one' };
    const failure = new Error('acknowledgement refused');
    const readDataStoreStatus = vi
      .fn()
      .mockResolvedValue({ incidents: [incident] });
    const { controller, state } = setup({
      readDataStoreStatus,
      acknowledgeIncident: () => acknowledgement.promise,
    });
    state.dataStoreIncident = incident;
    const ack = controller.acknowledgeDataStoreRecovery();
    const rejected = expect(ack).rejects.toBe(failure);
    const refresh = controller.handleServerEvent(resourceChanged('data_store'));
    acknowledgement.reject(failure);
    await rejected;
    await refresh;
    expect(state.dataStoreIncident).toEqual(incident);
    expect(readDataStoreStatus).toHaveBeenCalledOnce();
  });

  it('refreshes Extension page descriptors on each bounded reconnect without replaying mutations', async () => {
    const onReloadExtensionPages = vi.fn().mockResolvedValue(undefined);
    const { controller } = setup({ onReloadExtensionPages });

    await controller.handleServerEvent({
      type: 'connection_ready',
      replay_status: 'resumed',
      active_runs: [],
    });

    expect(onReloadExtensionPages).toHaveBeenCalledOnce();
  });

  it('starts independent replay-gap recovery without waiting for optional projections', async () => {
    let finishStatus;
    let finishPages;
    const readDataStoreStatus = vi.fn(
      () =>
        new Promise((resolve) => {
          finishStatus = resolve;
        }),
    );
    const onReloadExtensionPages = vi.fn(
      () =>
        new Promise((resolve) => {
          finishPages = resolve;
        }),
    );
    const { actions, controller, state } = setup({
      readDataStoreStatus,
      onReloadExtensionPages,
    });

    const recovery = controller.handleServerEvent({
      type: 'connection_ready',
      replay_status: 'gap',
      active_runs: [],
      queues: [],
    });
    await Promise.resolve();

    expect(state.modelsRefreshToken).toBe(1);
    expect(state.sessionsRefreshToken).toBe(1);
    expect(actions.onLoadProjects).toHaveBeenCalledOnce();
    expect(actions.onReloadAgents).toHaveBeenCalledOnce();
    expect(readDataStoreStatus).toHaveBeenCalledOnce();
    expect(onReloadExtensionPages).toHaveBeenCalledOnce();
    controller.destroy();
    finishStatus();
    finishPages();
    await recovery;
    expect(state.modelsRefreshToken).toBe(1);
    expect(actions.onReloadAgents).toHaveBeenCalledOnce();
  });

  it('starts every recovery owner even when another owner fails synchronously', async () => {
    const failure = new Error('optional projection failed');
    const onReloadExtensionPages = vi.fn(() => {
      throw failure;
    });
    const readDataStoreStatus = vi.fn();
    const onCheckWebuiBuild = vi.fn();
    const { actions, controller, state } = setup({
      readDataStoreStatus,
      onReloadExtensionPages,
      onCheckWebuiBuild,
    });
    await expect(
      controller.handleServerEvent({
        type: 'connection_ready',
        replay_status: 'epoch_changed',
      }),
    ).rejects.toBe(failure);

    expect(state.modelsRefreshToken).toBe(1);
    expect(actions.onLoadProjects).toHaveBeenCalledOnce();
    expect(actions.onReloadAgents).toHaveBeenCalledOnce();
    expect(onReloadExtensionPages).toHaveBeenCalledOnce();
    expect(onCheckWebuiBuild).toHaveBeenCalledOnce();
  });

  it('hands an owner-scoped Extension change to its owner without reloading page descriptors', async () => {
    const onReloadExtensionPages = vi.fn().mockResolvedValue(undefined);
    const onExtensionChange = vi.fn();
    const onExtensionResourceChange = vi.fn();
    const { actions, controller } = setup({
      onReloadExtensionPages,
      onExtensionChange,
      onExtensionResourceChange,
    });
    const scope = {
      owner: 'swarm',
      resource: 'board',
      ids: ['swarm-one'],
      revision: 7,
    };

    await controller.handleServerEvent(resourceChanged('extensions', scope));

    expect(onExtensionChange).toHaveBeenCalledExactlyOnceWith(scope);
    expect(onReloadExtensionPages).not.toHaveBeenCalled();

    const publication = {
      owner: 'provider',
      epoch: 'epoch-a',
      resource: 'extension:provider:items',
      local_resource: 'items',
      revision: 8,
      services: ['extension:provider:read'],
    };
    actions.onPublicResourceChange.mockClear();
    await controller.handleServerEvent({
      type: 'extension_resource_changed',
      payload: publication,
    });
    expect(onExtensionResourceChange).toHaveBeenCalledExactlyOnceWith(
      publication,
    );
    expect(onReloadExtensionPages).not.toHaveBeenCalled();
    expect(onExtensionChange).toHaveBeenCalledOnce();
    expect(actions.onPublicResourceChange).not.toHaveBeenCalled();

    // An Extension reload carries no scope: its page descriptors may differ.
    await controller.handleServerEvent(resourceChanged('extensions'));

    expect(onReloadExtensionPages).toHaveBeenCalledOnce();
    expect(onExtensionChange).toHaveBeenCalledOnce();
  });

  it('applies an Agent rename mapping before reloading', async () => {
    const onAgentIdChanged = vi.fn();
    const onConnectionReady = vi.fn();
    const { actions, controller, state } = setup({
      onAgentIdChanged,
      onConnectionReady,
    });
    await controller.handleServerEvent({
      type: 'connection_ready',
      active_runs: [],
      last_sequence: 9,
      session_activity: [
        { agent_id: 'alpha', session_id: 'one', state: 'working' },
      ],
    });

    await controller.handleServerEvent(
      resourceChanged('agents', {
        old_agent_id: 'alpha',
        new_agent_id: 'researcher',
      }),
    );
    await controller.handleServerEvent(
      resourceChanged('agents', {
        old_agent_id: 'researcher',
        new_agent_id: 'analyst',
      }),
    );

    // The renamed Agent's working Session moves to its new address.
    expect(Object.keys(state.sessionActivity)).toEqual(['analyst::one']);
    expect(state.sessionActivity['analyst::one'].agentAddress).toBe('analyst');
    expect(onConnectionReady).toHaveBeenCalledBefore(onAgentIdChanged);
    expect(onAgentIdChanged).toHaveBeenNthCalledWith(
      1,
      'alpha',
      'researcher',
      undefined,
    );
    expect(onAgentIdChanged).toHaveBeenNthCalledWith(
      2,
      'researcher',
      'analyst',
      undefined,
    );
    expect(actions.onReloadAgents).toHaveBeenCalledTimes(2);
    // The local rename still applies, but the hello already describes
    // the Agent now using the same id.
    await controller.handleServerEvent({
      ...resourceChanged('agents', {
        old_agent_id: 'analyst',
        new_agent_id: 'other',
      }),
      sequence: 9,
    });
    expect(onAgentIdChanged).toHaveBeenLastCalledWith('analyst', 'other', []);
    expect(Object.keys(state.sessionActivity)).toEqual(['analyst::one']);
  });

  it.each([
    ['gap', 1],
    ['epoch_changed', 1],
    ['resumed', 0],
  ])(
    'after replay status %s refreshes every resource-backed projection %i time(s)',
    async (replayStatus, times) => {
      const { actions, controller, state } = setup();

      await controller.handleServerEvent({
        type: 'connection_ready',
        replay_status: replayStatus,
        active_runs: [],
        queues: [],
      });

      for (const token of Object.values(refreshTokens(state))) {
        expect(token).toBe(times);
      }
      expect(actions.onLoadProjects).toHaveBeenCalledTimes(times);
      expect(actions.onReloadAgents).toHaveBeenCalledTimes(times);
    },
  );

  // resource_changed names a kind of shared state; the controller bumps the
  // refresh tokens its views watch or reloads the owning roster.
  it.each([
    ['models', ['models']],
    ['providers', ['models', 'credentials']],
    ['memories', ['memories']],
    ['projects', ['projects']],
    ['clients', ['clients']],
    ['devices', ['devices']],
    ['channels', ['channels']],
    ['debug_traces', ['debugTraces']],
    ['cron', ['cron']],
    ['bootstrap', []],
    ['calendar', ['calendar']],
    ['commands', ['commands']],
    ['terminals', ['terminals']],
    ['skills', ['skills', 'commands']],
    ['archive', ['archive']],
    ['agents', []],
    ['new_tools', ['newTools']],
    ['queue', []],
    ['data_store', ['credentials']],
    ['agent_secrets', ['agentSecrets']],
    ['mystery', []],
  ])('routes resource_changed(%s) to the tokens %j', async (kind, bumped) => {
    const { actions, controller, state } = setup();

    await controller.handleServerEvent(resourceChanged(kind));

    expect(refreshTokens(state)).toEqual(tokensBumped(state, bumped));
    expect(actions.onPublicResourceChange).toHaveBeenCalledExactlyOnceWith(
      kind,
    );
    expect(actions.onLoadProjects).toHaveBeenCalledTimes(
      kind === 'projects' ? 1 : 0,
    );
    expect(actions.onReloadAgents).toHaveBeenCalledTimes(
      kind === 'agents' ? 1 : 0,
    );
    expect(actions.onComputersChanged).not.toHaveBeenCalled();
  });

  it('refreshes Terminal availability even while the changed Computer catalog is still loading', async () => {
    const { actions, controller, state } = setup();
    const catalog = Promise.withResolvers();
    actions.onComputersChanged.mockReturnValue(catalog.promise);
    const handling = controller.handleServerEvent(resourceChanged('computers'));
    expect(refreshTokens(state)).toEqual(tokensBumped(state, ['terminals']));
    expect(actions.onComputersChanged).toHaveBeenCalledOnce();
    catalog.resolve();
    await handling;
  });

  it('keeps the Project of each Queue invalidation', async () => {
    const { controller, state } = setup();
    await controller.handleServerEvent(
      resourceChanged('queue', {
        agent_id: 'builder',
        project_id: 'working-project',
        session_id: 'scope-one',
      }),
    );
    expect(state.queueInvalidation).toEqual({
      agentId: 'builder',
      projectId: 'working-project',
      sessionId: 'scope-one',
    });
  });

  it('owns delayed offline and restored connection notices', async () => {
    vi.useFakeTimers();
    const { controller, state } = setup();

    state.connectionState.status = CONNECTION_STATUS_DISCONNECTED;
    controller.handleConnectionStatusChange();
    await vi.advanceTimersByTimeAsync(10);
    expect(state.serverNoticeState).toBe('offline');

    state.connectionState.status = CONNECTION_STATUS_CONNECTED;
    controller.handleConnectionStatusChange();
    expect(state.serverNoticeState).toBe('restored');
    expect(state.serverRecoveryGeneration).toBe(1);
    await vi.advanceTimersByTimeAsync(10);
    expect(state.serverNoticeState).toBe('');
  });
});
