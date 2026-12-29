import { retainDelivery } from './pendingMessages.js';
import { isTerminalRunEvent } from '../runEventTypes.js';
import {
  applySessionCompletionActivity,
  CHAT_STATUS_RUNNING,
  applyRunTokenUsage,
  applyRunOutputMeasurements,
  stepOutputMeasurements,
  CHAT_STATUS_IDLE,
  CHAT_STATUS_COMPLETED,
  CHAT_STATUS_FAILED,
  CHAT_STATUS_CANCELLED,
  CHAT_STATUS_INTERRUPTED,
  applyRunContextUsage,
  consumedQueueItemId,
  removeQueuedMessage,
} from './sessionState.js';
import { t } from '../i18n.js';
import { qualifyAgentAddress } from '../agentAddress.js';
export function startRun(sessionState, run) {
  const current = sessionState.currentRun;
  if (current?.runId === run.run_id) {
    // A start response can arrive after live output or even completion.
    // Enrich the existing projection without resetting its lifecycle or drafts.
    current.sseUrl = run.sse_url ?? current.sseUrl;
    current.startedAt = current.startedAt ?? run.started_at ?? null;
    applyRunControls(sessionState, run);
    appendRunEvents(sessionState, run.events ?? []);
    return current;
  }
  sessionState.retryRunId = null;
  sessionState.currentRun = {
    runId: run.run_id,
    controls: run.controls ?? {},
    controlsSequence: run.controls_sequence ?? 0,
    sseUrl: run.sse_url,
    status: run.status ?? CHAT_STATUS_RUNNING,
    startedAt:
      run.started_at ??
      (run.events ?? []).find((event) => event?.type === 'run_started')
        ?.timestamp ??
      null,
    iterationCount:
      Number.isInteger(run.iteration_count) && run.iteration_count >= 0
        ? run.iteration_count
        : 0,
    ...(run.contributes_to_agent_activity === false ||
    run.contributesToAgentActivity === false
      ? { contributesToAgentActivity: false }
      : {}),
  };
  sessionState.status = CHAT_STATUS_RUNNING;
  sessionState.error = null;
  sessionState.streamError = '';
  sessionState.streamStatus = CHAT_STATUS_RUNNING;
  appendRunEvents(sessionState, run.events ?? []);
  const terminal = sessionState.runEvents.find(
    (event) => event.run_id === run.run_id && isTerminalRunEvent(event.type),
  );
  if (terminal) finishRun(sessionState, terminal);
  return sessionState.currentRun;
}

export function appendRunEvent(sessionState, event, snapshotReplay = false) {
  const normalizedEvent = normalizeRunEvent(event);
  if (!normalizedEvent) {
    return null;
  }
  // Output semantics arrive through the timeline transport. App-wide events
  // retain lifecycle, activity, usage and controls only.
  if (
    [
      'assistant_output_delta',
      'reasoning_delta',
      'tool_call_delta',
      'tool_call_output',
    ].includes(normalizedEvent.type)
  )
    return normalizedEvent;
  const previousRunEvents = sessionState.runEvents;
  const retainedKeys = runEventKeyIndex(previousRunEvents);
  const eventKey = runEventKey(normalizedEvent);
  if (retainedKeys.has(eventKey)) {
    return normalizedEvent;
  }

  sessionState.runEvents = [...previousRunEvents, normalizedEvent];
  retainedKeys.add(eventKey);
  runEventKeyIndexes.delete(previousRunEvents);
  runEventKeyIndexes.set(sessionState.runEvents, retainedKeys);
  applyRunContextUsage(
    sessionState,
    normalizedEvent.run_id,
    normalizedEvent.sequence,
    normalizedEvent.payload,
  );
  if (normalizedEvent.type === 'run_started') {
    beginRunFromEvent(sessionState, normalizedEvent, snapshotReplay);
  }
  if (normalizedEvent.type === 'run_controls_changed') {
    applyRunControls(sessionState, {
      run_id: normalizedEvent.run_id,
      controls: normalizedEvent.payload,
      controls_sequence: normalizedEvent.sequence,
    });
  }
  if (
    normalizedEvent.type === 'compaction_aborted' &&
    normalizedEvent.payload?.reason !== 'cancelled' &&
    normalizedEvent.payload?.requested_by_user &&
    sessionState.currentRun?.runId === normalizedEvent.run_id
  ) {
    sessionState.actionError = t('chat.compactionNotApplied');
  }
  if (
    normalizedEvent.type === 'model_step_usage' &&
    (!sessionState.currentRun ||
      sessionState.currentRun.runId === normalizedEvent.run_id)
  ) {
    applyRunTokenUsage(
      sessionState,
      normalizedEvent.run_id,
      normalizedEvent.sequence,
      normalizedEvent.payload,
    );
    applyRunOutputMeasurements(
      sessionState,
      normalizedEvent.run_id,
      normalizedEvent.sequence,
      stepOutputMeasurements(normalizedEvent.payload),
    );
    const count = normalizedEvent.payload?.iteration_count;
    if (sessionState.currentRun && Number.isInteger(count) && count >= 0) {
      sessionState.currentRun.iterationCount = Math.max(
        sessionState.currentRun.iterationCount ?? 0,
        count,
      );
    }
  }
  const consumed = consumedQueueItemId(normalizedEvent);
  if (consumed) {
    const item = sessionState.queue.find((entry) => entry.id === consumed);
    if (item) retainDelivery(sessionState, item, normalizedEvent);
    removeQueuedMessage(sessionState, consumed);
  }
  if (isTerminalRunEvent(normalizedEvent.type)) {
    finishRun(sessionState, normalizedEvent);
  }
  return normalizedEvent;
}

// Stable events are appended once per (Run id, sequence). The key index
// belongs to one `runEvents` array: every append or prune assigns a new array,
// so an owner that replaces it (History reconciliation, edits, stale-Run
// resets) gets a correctly rebuilt index on the next append instead of having
// to maintain a second structure.
const runEventKeyIndexes = new WeakMap();

function runEventKey(event) {
  return `${event.run_id}:${event.sequence}`;
}

function runEventKeyIndex(runEvents) {
  let keys = runEventKeyIndexes.get(runEvents);
  if (!keys) {
    keys = new Set(runEvents.map(runEventKey));
    runEventKeyIndexes.set(runEvents, keys);
  }
  return keys;
}

// A released Run id only has to outlive late re-deliveries of that Run's
// lifecycle events, so a handful per Session suffices.
const MAX_RELEASED_RUN_IDS = 16;

// Drops a finished Run's retained live projection from a Session this Chat
// owner neither displays nor holds History for. Such a Session is never
// rendered from these events: opening it loads canonical History instead, so
// keeping them would only accumulate every stable event of every Run for the
// lifetime of the tab. Run status, unread completion, usage and Queue
// projections stay untouched; the remembered id keeps a late `run_started`
// from reviving the finished Run.
export function releaseFinishedRunEvents(sessionState, runId) {
  if (!sessionState || !runId) {
    return sessionState;
  }
  const releasedRunIds = sessionState.releasedRunIds ?? [];
  if (!releasedRunIds.includes(runId)) {
    sessionState.releasedRunIds = [...releasedRunIds, runId].slice(
      -MAX_RELEASED_RUN_IDS,
    );
  }
  const belongsToRun = (event) => event?.run_id === runId;
  if (sessionState.runEvents.some(belongsToRun)) {
    sessionState.runEvents = sessionState.runEvents.filter(
      (event) => !belongsToRun(event),
    );
  }
  return sessionState;
}

export function isReleasedRun(sessionState, runId) {
  return Boolean(runId) && (sessionState?.releasedRunIds ?? []).includes(runId);
}

export function applyRunControls(sessionState, run) {
  const current = sessionState?.currentRun;
  if (
    !current ||
    current.runId !== run?.run_id ||
    !run.controls ||
    (run.controls_sequence ?? 0) < (current.controlsSequence ?? 0)
  )
    return;
  current.controls = run.controls;
  current.controlsSequence = run.controls_sequence ?? 0;
}

function appendRunEvents(sessionState, events) {
  for (const event of events) {
    appendRunEvent(sessionState, event);
  }
  return sessionState.runEvents;
}

function beginRunFromEvent(sessionState, event, snapshotReplay) {
  if (
    (snapshotReplay && sessionState.status === CHAT_STATUS_RUNNING) ||
    isReleasedRun(sessionState, event.run_id) ||
    sessionState.runEvents.some(
      (existing) =>
        existing.run_id === event.run_id && isTerminalRunEvent(existing.type),
    )
  )
    return;
  const currentRun = sessionState.currentRun;
  const isSameRun = currentRun?.runId === event.run_id;
  const currentSseUrl = isSameRun ? currentRun.sseUrl : '';
  // Keep the identity for the following terminal, without advertising an
  // offline Run as active or replacing one the hello already attached.
  const status = snapshotReplay ? CHAT_STATUS_IDLE : CHAT_STATUS_RUNNING;
  sessionState.retryRunId = null;
  sessionState.currentRun = {
    runId: event.run_id,
    ...(isSameRun && currentRun.pendingMessage
      ? { pendingMessage: currentRun.pendingMessage }
      : {}),
    ...(isSameRun && currentRun.deliveries
      ? { deliveries: currentRun.deliveries }
      : {}),
    controls: isSameRun ? currentRun.controls : {},
    controlsSequence: isSameRun ? currentRun.controlsSequence : 0,
    tokenUsageSequence: isSameRun ? currentRun.tokenUsageSequence : 0,
    contextUsageSequence: isSameRun ? currentRun.contextUsageSequence : 0,
    sseUrl: currentSseUrl,
    status,
    startedAt:
      event.timestamp ?? (isSameRun ? currentRun?.startedAt : null) ?? null,
    iterationCount:
      isSameRun && Number.isInteger(currentRun?.iterationCount)
        ? currentRun.iterationCount
        : 0,
    ...(event.contributes_to_agent_activity === false
      ? { contributesToAgentActivity: false }
      : {}),
  };
  sessionState.status = status;
  sessionState.error = null;
  sessionState.streamStatus = status;
}

function finishRun(sessionState, event) {
  const type = event?.type;
  const status = event?.payload?.status;
  const completedRunId = event?.run_id ?? '';
  // Completion activity is revisioned per Session, independently of which
  // Run currently owns the controls.
  applySessionCompletionActivity(
    sessionState,
    event?.payload?.notification_activity,
  );
  if (
    sessionState.currentRun &&
    sessionState.currentRun.runId !== completedRunId
  ) {
    return sessionState;
  }
  if (sessionState.currentRun) {
    sessionState.currentRun.status = status ?? terminalStatus(type);
    if (
      Number.isInteger(event?.payload?.iteration_count) &&
      event.payload.iteration_count >= 0
    ) {
      sessionState.currentRun.iterationCount = event.payload.iteration_count;
    }
  }
  sessionState.status = status ?? terminalStatus(type);
  sessionState.streamStatus = CHAT_STATUS_IDLE;
  sessionState.streamError = '';
  if (type === 'run_failed') {
    sessionState.error = event?.payload?.error ?? 'Run failed';
  }
  applyRunTokenUsage(
    sessionState,
    completedRunId,
    event.sequence,
    event.payload,
  );
  return sessionState;
}

function normalizeRunEvent(event) {
  if (!event || typeof event !== 'object') {
    return null;
  }
  if (event.data && typeof event.data === 'object') {
    return normalizeRunEvent(event.data);
  }
  if (!event.type) {
    return null;
  }
  return {
    sequence: event.sequence,
    run_id: event.run_id,
    // SSE and retained Run events carry the bare agent id beside
    // `project_id`; WebSocket events arrive already addressed
    // (`runEventFromServerEvent`). Rebuilding the outside `agent@project`
    // address here gives every client-side Run event the same address,
    // whichever transport delivered it; an identity id stays bare.
    agent_id:
      typeof event.agent_id === 'string'
        ? qualifyAgentAddress(event.agent_id, event.project_id)
        : event.agent_id,
    session_id: event.session_id,
    ...(event.run_kind ? { run_kind: event.run_kind } : {}),
    ...(event.contributes_to_agent_activity === false
      ? { contributes_to_agent_activity: false }
      : {}),
    type: event.type,
    payload: event.payload ?? {},
    timestamp: event.timestamp,
  };
}

function terminalStatus(eventType) {
  if (eventType === 'run_failed') {
    return CHAT_STATUS_FAILED;
  }
  if (eventType === 'run_cancelled') {
    return CHAT_STATUS_CANCELLED;
  }
  if (eventType === 'run_interrupted') {
    return CHAT_STATUS_INTERRUPTED;
  }
  return CHAT_STATUS_COMPLETED;
}
