import { formatAgentAddress, qualifyAgentAddress } from '../agentAddress.js';
import {
  ensureSessionState,
  isRunActive,
  sessionKey,
  TERMINAL_RUN_STATUSES,
} from '../chatState/sessionState.js';
import { isReflectionRunKind } from '../chatTimelinePresentation.js';
import { isPlainObject } from '../values.js';

const REFLECTION_TERMINAL_STATUSES = {
  run_completed: 'completed',
  run_failed: 'failed',
  run_cancelled: 'cancelled',
  run_interrupted: 'interrupted',
};
// Session-scoped Sub-Agent status keys (`session:`, `sessionStarted:`,
// `sessionDuration:`, `sessionTool:`) name the child by its outside address:
// `agent@project` for a Project child, the bare id for an Identity child. That
// is the address Sub-Agent rows read (`subAgentTargetAddress`) and session
// state is keyed by. Every writer — Run events, connection snapshots, explicit
// status changes, and inspection (`chatState/childTasks.js`) — uses it.
export function createRunActivityProjection({
  chatState,
  updateSubAgentRunStatuses,
  onReflectionFinished = () => {},
}) {
  function hasOtherSelection(address, sessionId, runId, replayActiveIds) {
    const key = sessionKey(address, sessionId);
    // A Sub-Agent need never have been opened as a Chat. Its confirmed
    // selection can also be newer than that Chat's last streamed Run.
    const statuses = chatState.subAgentStatuses;
    const selected = statuses[`sessionRun:${key}`];
    if (runId && statuses[`session:${key}`] && selected != null) {
      return selected !== runId;
    }
    const session = chatState.sessions[key];
    const currentId = session?.currentRun?.runId;
    return (
      currentId &&
      currentId !== runId &&
      (isRunActive(session) || replayActiveIds?.has(currentId))
    );
  }

  function trackSubAgentRunStatus(event, replayActiveIds) {
    const updates = {};
    trackExplicitSubAgentStatus(event, updates, replayActiveIds);
    // A successor can already be queued, running or finished when the
    // previous Run's last Tool and terminal arrive. A live start advances
    // the selection. Older facts stay on the Run they name.
    const address =
      typeof event.agent_id === 'string' ? event.agent_id.trim() : '';
    const statusAddress =
      (replayActiveIds || event.type !== 'run_started') &&
      hasOtherSelection(
        address,
        event.session_id,
        event.run_id,
        replayActiveIds,
      )
        ? ''
        : address;

    // The most recent tool call a run made, so a running sub-agent row can
    // show live activity instead of its frozen prompt preview. Recorded for
    // every run (like the `run:` status keys); only sub-agent rows read it,
    // run-scoped first with the session key as the run-id-less fallback.
    const toolName = toolNameFromRunEvent(event);
    if (toolName) {
      if (event.run_id) {
        updates[`runTool:${event.run_id}`] = toolName;
      }
      if (statusAddress && event.session_id) {
        updates[`sessionTool:${statusAddress}::${event.session_id}`] = toolName;
      }
    }

    const status = statusFromRunEvent(event);
    if (status) {
      if (event.run_id) {
        updates[`run:${event.run_id}`] = status;
      }
      if (statusAddress && event.session_id) {
        updates[`session:${statusAddress}::${event.session_id}`] = status;
        if (event.run_id)
          updates[`sessionRun:${statusAddress}::${event.session_id}`] =
            event.run_id;
      }

      // A reused child session must not surface the previous run's last tool
      // on run-id-less rows, so a fresh run clears the session-scoped name.
      if (
        event.type === 'run_started' &&
        !replayActiveIds &&
        statusAddress &&
        event.session_id
      ) {
        updates[`sessionTool:${statusAddress}::${event.session_id}`] = '';
      }
      if (event.type === 'run_started' && event.timestamp) {
        if (event.run_id) {
          updates[`runStarted:${event.run_id}`] = event.timestamp;
        }
        if (statusAddress && event.session_id) {
          updates[`sessionStarted:${statusAddress}::${event.session_id}`] =
            event.timestamp;
        }
      }

      // Terminal events carry the run's real wall-clock duration. A
      // background sub-agent spawn returns immediately, so the parent's
      // spawn tool call has a ~0s duration; the child run's duration is the
      // meaningful runtime to show.
      const durationMs = runEventDurationMs(event);
      if (durationMs !== null) {
        if (event.run_id) {
          updates[`runDuration:${event.run_id}`] = durationMs;
        }
        if (statusAddress && event.session_id) {
          updates[`sessionDuration:${statusAddress}::${event.session_id}`] =
            durationMs;
        }
      }
    }

    if (Object.keys(updates).length > 0) {
      updateSubAgentRunStatuses(updates);
    }
  }

  function trackExplicitSubAgentStatus(event, updates, replayActiveIds) {
    if (event.type !== 'subagent_status_changed') {
      return;
    }
    const data = event.payload?.data;
    // The event names the child by its bare id beside `project_id`.
    const childAddress = qualifyAgentAddress(data?.agent_id, data?.project_id);
    const childSessionId =
      typeof data?.session_id === 'string' ? data.session_id.trim() : '';
    const childStatus =
      typeof data?.status === 'string' ? data.status.trim() : '';
    if (!childAddress || !childSessionId || !childStatus) {
      return;
    }

    const childRunId =
      typeof data?.run_id === 'string' ? data.run_id.trim() : '';
    const updateSession = !(
      (replayActiveIds || childRunId) &&
      hasOtherSelection(
        childAddress,
        childSessionId,
        childRunId,
        replayActiveIds,
      )
    );
    if (updateSession)
      updates[`session:${childAddress}::${childSessionId}`] = childStatus;
    if (childRunId) {
      updates[`run:${childRunId}`] = childStatus;
    }
    const childStartedAt =
      typeof data?.started_at === 'string' ? data.started_at.trim() : '';
    if (childStartedAt) {
      if (childRunId) {
        updates[`runStarted:${childRunId}`] = childStartedAt;
      }
      if (updateSession)
        updates[`sessionStarted:${childAddress}::${childSessionId}`] =
          childStartedAt;
    }
  }

  function toolNameFromRunEvent(event) {
    if (event.type !== 'tool_call_started') {
      return '';
    }
    const name = event.payload?.tool_call?.name;
    return typeof name === 'string' ? name.trim() : '';
  }

  function runEventDurationMs(event) {
    const durationMs = event?.payload?.timing?.duration_ms;
    return Number.isFinite(durationMs) && durationMs >= 0 ? durationMs : null;
  }

  function statusFromRunEvent(event) {
    if (event.type === 'run_started') {
      return 'running';
    }
    if (event.type === 'run_completed') {
      return 'completed';
    }
    if (event.type === 'run_failed') {
      return 'failed';
    }
    if (event.type === 'run_cancelled') {
      return 'cancelled';
    }
    if (event.type === 'run_interrupted') {
      return 'interrupted';
    }
    return '';
  }

  // Reflection reviews are background Runs in a fork session; the server marks
  // their lifecycle payloads with the reviewed source session so this tracking
  // can project them onto that source's Activity panel without any extra RPC.
  // Terminal events settle the entry in place; finished entries survive until
  // the source session state is discarded. A review that just finished is
  // reported once, so its owner can read what it changed.
  function trackReflectionTask(event) {
    if (!isReflectionRunKind(event.run_kind) || !event.source_session_id) {
      return;
    }
    const sourceState = ensureSessionState(
      chatState,
      event.agent_id,
      event.source_session_id,
    );
    const existing = sourceState.reflectionTasks[event.run_id] ?? {};
    const terminalStatus = REFLECTION_TERMINAL_STATUSES[event.type];
    // History may already have delivered the outcome before socket replay.
    // Ordinary progress neither restarts the clock nor revives a finished row.
    if (TERMINAL_RUN_STATUSES.has(existing.status)) return;
    if (existing.startedAt && !terminalStatus && event.type !== 'run_started')
      return;
    sourceState.reflectionTasks = {
      ...sourceState.reflectionTasks,
      [event.run_id]: {
        sessionId: event.session_id,
        agentId: event.agent_id,
        runKind: event.run_kind,
        status: terminalStatus ?? 'running',
        // The start timestamp stays the Run's first-seen time; a terminal
        // event must not rewrite it into the completion moment.
        startedAt: terminalStatus
          ? existing.startedAt || event.timestamp || ''
          : event.timestamp || existing.startedAt || '',
        ...(terminalStatus && existing.outcome
          ? { outcome: existing.outcome }
          : {}),
      },
    };
    if (terminalStatus) {
      onReflectionFinished(sourceState);
    }
  }

  function applySnapshot(activeRuns) {
    const subAgentUpdates = {};
    for (const activeRun of activeRuns) {
      if (
        !activeRun?.run_id ||
        activeRun.contributes_to_agent_activity === false
      ) {
        continue;
      }
      subAgentUpdates[`run:${activeRun.run_id}`] = 'running';
      if (activeRun.started_at) {
        subAgentUpdates[`runStarted:${activeRun.run_id}`] =
          activeRun.started_at;
      }
      // The snapshot names the Run's Agent by its bare id beside `project_id`.
      const address = qualifyAgentAddress(
        activeRun.agent_id,
        activeRun.project_id,
      );
      if (address && activeRun.session_id) {
        const key = sessionKey(address, activeRun.session_id);
        if (chatState.sessions[key]?.currentRun?.runId !== activeRun.run_id)
          subAgentUpdates[`sessionTool:${key}`] = '';
        subAgentUpdates[`session:${address}::${activeRun.session_id}`] =
          'running';
        subAgentUpdates[`sessionRun:${address}::${activeRun.session_id}`] =
          activeRun.run_id;
        if (activeRun.started_at) {
          subAgentUpdates[
            `sessionStarted:${address}::${activeRun.session_id}`
          ] = activeRun.started_at;
        }
      }
    }
    updateSubAgentRunStatuses(subAgentUpdates, { replaceActive: true });

    // Rebuild running reflection tracking from the authoritative snapshot.
    // Finished entries survive so a review's outcome stays visible until its
    // source session state is discarded; a running entry absent from the
    // snapshot finished while this client was disconnected and is dropped.
    const activeReflectionRuns = new Map();
    for (const activeRun of activeRuns) {
      if (
        !activeRun?.run_id ||
        !isReflectionRunKind(activeRun.run_kind) ||
        typeof activeRun.source_session_id !== 'string' ||
        !activeRun.source_session_id
      ) {
        continue;
      }
      activeReflectionRuns.set(activeRun.run_id, activeRun);
    }
    for (const sessionState of Object.values(chatState.sessions)) {
      const entries = sessionState.reflectionTasks;
      if (!isPlainObject(entries)) {
        continue;
      }
      let changed = false;
      for (const [runId, entry] of Object.entries(entries)) {
        if (entry?.status === 'running' && !activeReflectionRuns.has(runId)) {
          delete entries[runId];
          changed = true;
        }
      }
      if (changed) {
        sessionState.reflectionTasks = { ...entries };
      }
    }
    for (const [runId, activeRun] of activeReflectionRuns) {
      const agentAddress = formatAgentAddress(
        activeRun.agent_id,
        activeRun.project_id,
      );
      const sourceState = ensureSessionState(
        chatState,
        agentAddress,
        activeRun.source_session_id,
      );
      if (TERMINAL_RUN_STATUSES.has(sourceState.reflectionTasks[runId]?.status))
        continue;
      sourceState.reflectionTasks = {
        ...sourceState.reflectionTasks,
        [runId]: {
          sessionId: activeRun.session_id,
          agentId: agentAddress,
          runKind: activeRun.run_kind,
          status: 'running',
          startedAt: activeRun.started_at ?? '',
        },
      };
    }
  }
  return { trackSubAgentRunStatus, trackReflectionTask, applySnapshot };
}
