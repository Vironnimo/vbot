import { reconcilePreviews } from './chatState/pendingMessages.js';
import { isTerminalRunEvent } from './runEventTypes.js';
import { createRunActivityProjection } from './chatRunStream/activity.js';
import { runEventFromServerEvent } from './chatRunStream/serverEvents.js';
import { formatAgentAddress } from './agentAddress.js';
import { reconnectBackoffDelay } from './backoff.js';
import { applyTimelineEvent } from './chatTimeline.js';
import { isVisibleRunChild } from './chatTimelinePresentation/activity.js';
import { isAnswerAwaited, noteAnswer } from './clientMetrics.js';
import { t } from './i18n.js';
import {
  appendRunEvent,
  applyRunControls,
  ensureSessionState,
  isRunActive,
  isReleasedRun,
  releaseFinishedRunEvents,
  resetStaleRun,
  startRun,
} from './chatState.js';
import {
  applyRunContextUsage,
  applyRunOutputMeasurements,
  applyRunTokenUsage,
  CHAT_STATUS_IDLE,
  CHAT_STATUS_RUNNING,
  sessionKey,
  TERMINAL_RUN_STATUSES,
} from './chatState/sessionState.js';

const HEARTBEAT_TIMEOUT_MS = 25_000;
// The Run parts that tell the user their message is being answered.
const ANSWER_TYPES = new Set(['reasoning', 'tool_call', 'assistant_output']);

// One projection transport per displayed Session. The server resolves History,
// replay, partial output and terminal Tool state; this owner only applies keyed
// updates and recovers the connection with an authoritative snapshot.
export function createChatRunStream({
  chatState,
  subscribeRunEvents,
  refreshSessionQueue,
  reconcileRunSession = async () => false,
  isDisplayedSession,
  acceptsSession = () => true,
  updateSubAgentRunStatuses,
  onReflectionFinished = () => {},
  reportStreamDiagnostic = () => {},
  childLimit = 0,
}) {
  const activity = createRunActivityProjection({
    chatState,
    updateSubAgentRunStatuses,
    onReflectionFinished,
  });
  const connections = new Map();
  const reconciliations = new Map();
  const terminalQueues = new WeakMap();
  let activeAtSnapshot = new Set();
  let destroyed = false;

  function closeSubscriptionFor(key) {
    const connection = connections.get(key);
    if (!connection) return;
    connections.delete(key);
    noteAnswer(connection.runId);
    clearTimeout(connection.watchdog);
    clearTimeout(connection.retry);
    connection.stream?.close();
  }

  function reconcile(session, runId, { terminal = false } = {}) {
    const key = `${session.key}:${runId}`;
    const pending = reconciliations.get(key);
    if (pending) {
      pending.terminal ||= terminal;
      return pending.read;
    }

    // A reconnect read can still describe a running turn when its final
    // events arrive. Share one subsequent read of the outcome and retry id
    // between both transports, unless History already contains that outcome.
    const request = { terminal };
    async function read() {
      try {
        const result = await Promise.resolve(
          reconcileRunSession(session, runId),
        ).catch(() => false);
        if (
          !terminal &&
          request.terminal &&
          !destroyed &&
          !session.historyRuns?.[runId]?.complete
        ) {
          return await reconcileRunSession(session, runId);
        }
        return result;
      } catch {
        return false;
      } finally {
        reconciliations.delete(key);
      }
    }
    reconciliations.set(key, request);
    request.read = read();
    return request.read;
  }

  async function refreshTerminalQueue(session, runId) {
    const last = terminalQueues.get(session);
    if (last?.runId === runId) {
      if (
        (await last.read) !== false ||
        terminalQueues.get(session) !== last ||
        destroyed
      )
        return;
    }
    terminalQueues.set(session, { runId, read: refreshSessionQueue(session) });
  }

  function subscribeToRun(session, url) {
    if (destroyed || !session?.currentRun?.runId) return;
    const runId = session.currentRun.runId;
    let timelineUrl = url?.split('?')[0].endsWith('/timeline')
      ? url
      : timelineUrlForRun(runId);
    if (childLimit && !timelineUrl.includes('child_limit=')) {
      timelineUrl += `${timelineUrl.includes('?') ? '&' : '?'}child_limit=${childLimit}`;
    }
    const existing = connections.get(session.key);
    if (existing?.runId === runId && existing.url === timelineUrl) return;
    closeSubscriptionFor(session.key);
    session.currentRun.timelineUrl = timelineUrl;
    const connection = {
      runId,
      url: timelineUrl,
      stream: null,
      watchdog: null,
      retry: null,
      attempt: 0,
      generation: 0,
    };
    connections.set(session.key, connection);
    const current = (generation) =>
      !destroyed &&
      connections.get(session.key) === connection &&
      connection.generation === generation;
    const arm = (generation) => {
      clearTimeout(connection.watchdog);
      connection.watchdog = setTimeout(
        () => recover(generation),
        HEARTBEAT_TIMEOUT_MS,
      );
    };
    const recover = (generation) => {
      if (!current(generation)) return;
      connection.generation += 1;
      connection.stream?.close();
      clearTimeout(connection.watchdog);
      session.streamError = t('errors.streamClosed');
      reportStreamDiagnostic({ reason: 'timeline_reconnect', runId });
      void reconcile(session, runId);
      connection.retry = setTimeout(
        attach,
        reconnectBackoffDelay(connection.attempt++, {
          initialDelayMs: 500,
          maxDelayMs: 5000,
        }),
      );
    };
    const attach = () => {
      if (connections.get(session.key) !== connection || destroyed) return;
      const generation = ++connection.generation;
      let gotSnapshot = false;
      arm(generation);
      try {
        connection.stream = subscribeRunEvents(
          timelineUrl,
          {
            onOpen: () => {
              if (current(generation)) arm(generation);
            },
            onHeartbeat: () => {
              if (!current(generation)) return;
              arm(generation);
            },
            onError: () => recover(generation),
            onEvent: ({ type, data }) => {
              if (!current(generation) || data?.run_id !== runId) return;
              arm(generation);
              const eventType = type ?? data.type;
              if (!gotSnapshot && eventType !== 'timeline_snapshot') {
                recover(generation);
                return;
              }
              gotSnapshot ||= eventType === 'timeline_snapshot';
              if (!applyTimelineEvent(session, eventType, data)) {
                if (data.sequence > (session.timelineSequences?.[runId] ?? -1))
                  recover(generation);
                return;
              }
              // A heartbeat or a rejected first frame can arrive on every
              // failed attempt. Only a usable projection ends the backoff.
              connection.attempt = 0;
              session.streamError = '';
              reconcilePreviews(session);
              if (isAnswerAwaited(runId)) noteFirstAnswer(session, runId);
              applyState(session, data);
              if (data.terminal) {
                closeSubscriptionFor(session.key);
                void refreshTerminalQueue(session, runId);
                void reconcile(session, runId, { terminal: true });
              }
            },
          },
          {
            eventTypes: ['timeline_snapshot', 'timeline_update'],
            closeOnTerminal: false,
          },
        );
      } catch {
        recover(generation);
      }
    };
    attach();
  }

  function noteFirstAnswer(session, runId) {
    const run = session.timelineItems.findLast(
      (item) => item.type === 'assistant_run' && item.runId === runId,
    );
    const answer = run?.items.find(
      (child) => ANSWER_TYPES.has(child.type) && isVisibleRunChild(child),
    );
    if (answer) noteAnswer(runId, answer.type);
  }

  function applyState(session, data) {
    const state = data.state ?? {};
    const current = session.currentRun;
    if (current?.runId !== data.run_id) return;
    // A WebSocket completion may precede an earlier batch of timeline output.
    if (data.terminal || current.status === CHAT_STATUS_RUNNING)
      current.status = state.status ?? current.status;
    if (state.model_reference) current.modelReference = state.model_reference;
    current.startedAt = state.started_at ?? current.startedAt;
    current.iterationCount = state.iteration_count ?? current.iterationCount;
    session.status = current.status;
    applyRunControls(session, { run_id: data.run_id, ...state });
    applyRunContextUsage(session, data.run_id, data.sequence, state);
    applyRunTokenUsage(session, data.run_id, data.sequence, state);
    if (data.terminal)
      appendRunEvent(session, {
        type: `run_${state.status ?? current.status}`,
        run_id: data.run_id,
        sequence: data.sequence,
        timestamp:
          state.completed_at ??
          data.run?.endTimestamp ??
          data.items?.find((item) => item.type === 'assistant_run')
            ?.endTimestamp,
        ...(current.contributesToAgentActivity === false
          ? { contributes_to_agent_activity: false }
          : {}),
        payload: state,
      });
    // The independent semantic projections also win over terminal Usage,
    // which may repeat an earlier step after a failed or cancelled attempt.
    applyRunOutputMeasurements(session, data.run_id, data.sequence, state);
  }

  function attachRunStream(session, run) {
    if (!session || !run?.run_id) return false;
    if (session.currentRun?.runId !== run.run_id) startRun(session, run);
    else {
      if (session.currentRun.status === 'running')
        session.currentRun.status = run.status ?? 'running';
      session.currentRun.startedAt ??= run.started_at ?? null;
      applyRunControls(session, run);
    }
    subscribeToRun(session, run.timeline_url);
    return true;
  }

  function mergeRunResponse(session, run) {
    if (!session || session.currentRun?.runId !== run?.run_id) return false;
    for (const event of run.events ?? []) {
      appendRunEvent(session, event);
      trackActivity(event);
    }
    applyRunControls(session, run);
    return true;
  }

  function trackActivity(event, replayActiveIds) {
    activity.trackReflectionTask(event);
    if (
      event.contributes_to_agent_activity !== false ||
      event.type === 'subagent_status_changed'
    )
      activity.trackSubAgentRunStatus(event, replayActiveIds);
  }

  // A Run's terminal state cannot be undone. History and the timeline
  // stream can both settle it before a delayed socket hello or start.
  function alreadyFinished(session, runId) {
    return (
      session?.historyRuns?.[runId]?.complete === true ||
      isReleasedRun(session, runId) ||
      (session?.currentRun?.runId === runId &&
        TERMINAL_RUN_STATUSES.has(session.currentRun.status))
    );
  }

  function handleServerEvent(serverEvent) {
    const event = runEventFromServerEvent(serverEvent);
    if (
      !event?.agent_id ||
      !event?.session_id ||
      !acceptsSession(event.agent_id, event.session_id)
    )
      return;
    const replayActiveIds = serverEvent.snapshotReplay
      ? activeAtSnapshot
      : null;
    if (event.type === 'run_started' && replayActiveIds?.has(event.run_id))
      return;
    const session = ensureSessionState(
      chatState,
      event.agent_id,
      event.session_id,
    );
    if (event.type === 'run_started' && alreadyFinished(session, event.run_id))
      return;
    trackActivity(event, replayActiveIds);
    if (
      session.historyRuns?.[event.run_id]?.complete === true ||
      // The timeline can finish the successor before socket replay catches up.
      (event.type === 'run_started' &&
        replayActiveIds?.has(session.currentRun?.runId)) ||
      isReleasedRun(session, event.run_id)
    )
      return;
    appendRunEvent(session, event, serverEvent.snapshotReplay);
    const displayed = isDisplayedSession(event.agent_id, event.session_id);
    if (
      event.type === 'run_started' &&
      !serverEvent.snapshotReplay &&
      displayed &&
      session.currentRun?.runId === event.run_id
    ) {
      attachRunStream(session, { run_id: event.run_id, status: 'running' });
    }
    if (!isTerminalRunEvent(event.type)) return;
    void refreshTerminalQueue(session, event.run_id);
    // A WebSocket terminal may overtake the final projection batch. Never
    // close that transport until its own terminal snapshot/update arrives.
    if (displayed || session.historyLoaded) {
      void reconcile(session, event.run_id, { terminal: true }).then(
        (settled) => {
          if (
            settled &&
            session.historyRuns?.[event.run_id]?.complete &&
            connections.get(session.key)?.runId === event.run_id
          )
            closeSubscriptionFor(session.key);
        },
      );
    } else releaseFinishedRunEvents(session, event.run_id);
  }

  function applyConnectionSnapshot(snapshot) {
    if (!Array.isArray(snapshot?.active_runs)) return;
    const runs = snapshot.active_runs.filter((run) => {
      if (typeof run?.run_id !== 'string' || !run.run_id) return false;
      const address = formatAgentAddress(run.agent_id, run.project_id);
      const session = chatState.sessions[sessionKey(address, run.session_id)];
      return (
        acceptsSession(address, run.session_id) &&
        !alreadyFinished(session, run.run_id)
      );
    });
    activeAtSnapshot = new Set(runs.map((run) => run.run_id));
    for (const session of Object.values(chatState.sessions)) {
      const current = session.currentRun;
      if (
        !current ||
        activeAtSnapshot.has(current.runId) ||
        (!isRunActive(session) && current.status !== CHAT_STATUS_IDLE)
      )
        continue;
      closeSubscriptionFor(session.key);
      if (isDisplayedSession(session.agentId, session.sessionId)) {
        // The snapshot settles activity even when the final History read is
        // unavailable. Retain the projection and Run id until History arrives.
        current.status = CHAT_STATUS_IDLE;
        session.status = CHAT_STATUS_IDLE;
        session.streamStatus = CHAT_STATUS_IDLE;
        session.streamError = t('errors.streamClosed');
        void reconcile(session, current.runId);
      } else resetStaleRun(session);
    }
    activity.applySnapshot(runs);
    for (const run of runs) {
      if (!run.agent_id || !run.session_id) continue;
      const address = formatAgentAddress(run.agent_id, run.project_id);
      const session = ensureSessionState(chatState, address, run.session_id);
      if (
        session.currentRun?.runId === run.run_id &&
        session.currentRun.status === CHAT_STATUS_IDLE
      )
        resetStaleRun(session);
      if (session.currentRun?.runId !== run.run_id) startRun(session, run);
      applyRunControls(session, run);
      if (isDisplayedSession(address, run.session_id))
        attachRunStream(session, run);
    }
  }

  return {
    applyConnectionSnapshot,
    attachRunStream,
    closeSubscriptionFor,
    closeSubscriptionsExcept(key) {
      for (const other of connections.keys())
        if (other !== key) closeSubscriptionFor(other);
    },
    closeSubscriptions() {
      destroyed = true;
      for (const key of connections.keys()) closeSubscriptionFor(key);
    },
    handleServerEvent,
    mergeRunResponse,
    subscribeToRun,
  };
}

function timelineUrlForRun(runId) {
  return `/api/runs/${encodeURIComponent(String(runId))}/timeline`;
}
