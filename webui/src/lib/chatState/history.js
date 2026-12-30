import { reconcilePreviews } from './pendingMessages.js';
import { loadTimelineItems, truncateTimelineForEdit } from '../chatTimeline.js';
import {
  CHAT_STATUS_IDLE,
  applyRunOutputMeasurements,
  isRecord,
  isRunActive,
  nextContextUsage,
  resetSessionCompletionActivity,
  retireSessionActions,
  TERMINAL_RUN_STATUSES,
} from './sessionState.js';

export function loadHistory(sessionState, messages, options = {}) {
  const incomingMessages = Array.isArray(messages)
    ? messages.filter(isVisibleHistoryMessage)
    : [];
  const changedGeneration = Boolean(
    sessionState.historyGeneration &&
    options.generation &&
    options.generation !== sessionState.historyGeneration,
  );
  if (changedGeneration) {
    if (sessionState.notificationGeneration === sessionState.historyGeneration)
      resetSessionCompletionActivity(sessionState, options.generation);
    sessionState.workProjection = null;
    sessionState.subAgentBackgroundCommands = [];
    sessionState.compactionSubmitting = false;
    sessionState.reflectionTasks = {};
    sessionState.reflectionDetails = {};
    sessionState.queue = [];
    sessionState.queueSyncError = '';
    sessionState.steeringRequests = [];
    sessionState.generationEpoch++;
  }
  if (changedGeneration || options.reset) {
    retireSessionActions(sessionState, options.activeRunId);
  }
  const incremental =
    options.incremental === true && !changedGeneration && !options.reset;
  const visibleMessages = incremental
    ? mergeHistoryRecords(sessionState.messages, incomingMessages)
    : incomingMessages;
  const runs = incremental ? { ...sessionState.historyRuns } : {};
  for (const run of options.runs ?? []) runs[run.run_id] = run;
  sessionState.historyRuns = runs;
  const retainedRunEvents = changedGeneration
    ? []
    : sessionState.runEvents.filter(
        (event) =>
          (!options.reset || event.run_id === options.activeRunId) &&
          (event.run_id === options.activeRunId ||
            !runs[event.run_id]?.complete),
      );
  const retainLiveRunProjection =
    !changedGeneration &&
    (isRunActive(sessionState) ||
      (sessionState.currentRun &&
        !runs[sessionState.currentRun.runId]?.complete &&
        sessionState.timelineItems.some(
          (item) => item.runId === sessionState.currentRun.runId,
        )));
  loadTimelineItems(sessionState, options.items, {
    ...options,
    historyMessages: incomingMessages,
    incremental,
    reset: changedGeneration || options.reset,
    // The Run can settle on the stream before its Run Summary is durable.
    // Until then even a full History read may have only provisional rows.
    retainedRunId:
      !options.reset &&
      !changedGeneration &&
      !options.activeRunId &&
      hasRetainedTerminalRunProjection(sessionState)
        ? sessionState.currentRun.runId
        : undefined,
  });
  reconcilePreviews(sessionState);
  sessionState.messages = visibleMessages;
  if (
    changedGeneration ||
    (options.reset && sessionState.currentRun?.runId !== options.activeRunId)
  ) {
    sessionState.currentRun = null;
    sessionState.outputMeasurementCursor = null;
    sessionState.status = CHAT_STATUS_IDLE;
  }
  sessionState.historyGeneration =
    options.generation ?? sessionState.historyGeneration;
  sessionState.retryRunId = options.retryRunId ?? null;
  if (options.ownedInput !== undefined || !incremental)
    sessionState.ownedInput = options.ownedInput ?? null;
  sessionState.historyAfter = options.nextAfter ?? '';
  sessionState.historySnapshotVersion =
    (sessionState.historySnapshotVersion ?? 0) + 1;
  sessionState.historyLoaded = true;
  if (!incremental) {
    sessionState.olderHistoryError = '';
    sessionState.hasOlderHistory = options.hasMore === true;
    sessionState.historyBefore =
      options.hasMore === true && typeof options.nextBefore === 'string'
        ? options.nextBefore
        : '';
  }
  sessionState.runEvents = retainedRunEvents;
  sessionState.error = null;
  if (!retainLiveRunProjection) {
    sessionState.status = CHAT_STATUS_IDLE;
    sessionState.streamError = '';
  }
  // A newer live Model step owns the last-turn projection.
  if (!options.preserveUsage || changedGeneration) {
    if (Object.hasOwn(options, 'lastUsage')) {
      sessionState.usage = options.lastUsage;
    } else {
      const lastUsage = findLastUsage(sessionState.messages);
      if (lastUsage) sessionState.usage = lastUsage;
    }
  }
  if (
    (!options.preserveRunUsage || changedGeneration) &&
    (options.runUsage !== undefined || !incremental)
  ) {
    sessionState.runUsage = options.runUsage ?? null;
  }
  if (
    options.activeRunId &&
    Number.isInteger(options.timelineSequence) &&
    (!sessionState.currentRun ||
      sessionState.currentRun.runId === options.activeRunId)
  ) {
    // History and live events for the same Run share a sequence, even when
    // initial History arrives before the WebUI attaches to that Run.
    applyRunOutputMeasurements(
      sessionState,
      options.activeRunId,
      options.timelineSequence,
      options,
    );
  } else {
    // Idle History that completes or discards the held Run supersedes any
    // delayed measurements its stream delivered during the read.
    const settledRun =
      !options.activeRunId &&
      (options.reset ||
        runs[sessionState.currentRun?.runId]?.complete === true);
    if (!options.preserveOutputSpeed || changedGeneration || settledRun) {
      if (Object.hasOwn(options, 'output_speed'))
        sessionState.outputSpeed = options.output_speed;
      else if (!incremental) sessionState.outputSpeed = null;
    }
    if (!options.preserveOutputLatency || changedGeneration || settledRun) {
      if (Object.hasOwn(options, 'output_latency'))
        sessionState.outputLatency = options.output_latency;
      else if (!incremental) sessionState.outputLatency = null;
    }
  }
  // Whole-session totals come from the server (the loaded page may be a
  // slice); terminal run events refresh them between history loads.
  if (
    options.sessionUsage &&
    (!options.preserveSessionUsage || changedGeneration)
  ) {
    sessionState.sessionUsage = options.sessionUsage;
  }
  if (
    Object.hasOwn(options, 'contextUsage') &&
    (!options.preserveContextUsage || changedGeneration)
  ) {
    sessionState.contextUsage = nextContextUsage(
      sessionState.contextUsage,
      options.contextUsage,
    );
  }
  if (options.sessionModel !== undefined)
    sessionState.sessionModel = options.sessionModel;
  if (options.agentName !== undefined) {
    sessionState.agentName = options.agentName;
  }
  if (isRecord(options.compactionPolicy)) {
    sessionState.compactionPolicy = options.compactionPolicy;
  }
  sessionState.backgroundCommandStatuses = nextBackgroundCommandStatuses(
    incremental ? sessionState.backgroundCommandStatuses : {},
    options,
  );
  // Complete in every response that carries it.
  if (
    (changedGeneration || !options.preserveSubAgentCommands) &&
    Array.isArray(options.subAgentBackgroundCommands)
  ) {
    sessionState.subAgentBackgroundCommands =
      options.subAgentBackgroundCommands.flatMap(subAgentBackgroundCommand);
  }
  return sessionState;
}

function subAgentBackgroundCommand(entry) {
  const text = (value) => (typeof value === 'string' ? value.trim() : '');
  const command = {
    subAgentId: text(entry?.subagent_id),
    sessionId: text(entry?.session_id),
    commandId: text(entry?.command_id),
    label: text(entry?.label),
  };
  return command.subAgentId && command.sessionId && command.commandId
    ? [command]
    : [];
}

// An incremental response reports the statuses of its appended records and
// of every live command of the Session (none when absent); any other
// response reports them all. A `running` it does not report has therefore
// ended, its end unknown, as after a server restart. The commands whose
// processes still run after their shell exited are listed in full whenever
// the response reports statuses.
function nextBackgroundCommandStatuses(known, options) {
  const entries = { ...known };
  if (isRecord(options.backgroundCommandStatuses)) {
    const statuses = options.backgroundCommandStatuses;
    for (const [commandId, entry] of Object.entries(entries)) {
      if (entry?.status === 'running' && !Object.hasOwn(statuses, commandId)) {
        entries[commandId] = { status: 'ended', stillRunning: false };
      }
    }
    for (const [commandId, status] of Object.entries(statuses)) {
      entries[commandId] = { status, stillRunning: false };
    }
  }
  if (Array.isArray(options.backgroundCommandsStillRunning)) {
    const stillRunning = new Set(options.backgroundCommandsStillRunning);
    for (const [commandId, entry] of Object.entries(entries)) {
      entries[commandId] = {
        ...entry,
        stillRunning: stillRunning.has(commandId),
      };
    }
  }
  if (isRecord(options.backgroundCommandProcesses)) {
    for (const [commandId, entry] of Object.entries(entries)) {
      entries[commandId] = {
        ...entry,
        processes:
          options.backgroundCommandProcesses[commandId]?.processes ?? [],
        processesObservedAt:
          options.backgroundCommandProcesses[commandId]?.observed_at,
      };
    }
  }
  return entries;
}

function mergeHistoryRecords(existing, incoming) {
  const records = new Map(
    (existing ?? []).map((message) => [recordKey(message), message]),
  );
  for (const message of incoming) records.set(recordKey(message), message);
  return [...records.values()];
}

function recordKey(message) {
  return Number.isInteger(message.history_sequence)
    ? message.history_sequence
    : message.id;
}

export function hasRetainedTerminalRunProjection(sessionState) {
  const runId = sessionState?.currentRun?.runId;
  const runStatus = sessionState?.currentRun?.status ?? sessionState?.status;
  if (
    !runId ||
    !TERMINAL_RUN_STATUSES.has(runStatus) ||
    sessionState.historyRuns?.[runId]?.complete === true
  ) {
    return false;
  }
  return (sessionState.timelineItems ?? []).some(
    (item) => item.runId === runId,
  );
}

export function attachableHistoryRun(sessionState, activeRun) {
  if (!activeRun?.run_id) {
    return null;
  }
  const currentRun = sessionState?.currentRun;
  if (
    currentRun?.runId === activeRun.run_id &&
    (currentRun.status === CHAT_STATUS_IDLE ||
      TERMINAL_RUN_STATUSES.has(currentRun.status))
  ) {
    return null;
  }
  return activeRun;
}

export function prependHistory(sessionState, messages, options = {}) {
  loadTimelineItems(sessionState, options.items, { ...options, prepend: true });
  if (options.runs?.length) {
    const runs = { ...sessionState.historyRuns };
    for (const run of options.runs) runs[run.run_id] ??= run;
    sessionState.historyRuns = runs;
  }
  const existingIds = new Set((sessionState.messages ?? []).map(recordKey));
  const olderMessages = Array.isArray(messages)
    ? messages
        .filter(isVisibleHistoryMessage)
        .filter((message) => !existingIds.has(recordKey(message)))
    : [];

  sessionState.messages = [...olderMessages, ...(sessionState.messages ?? [])];
  sessionState.hasOlderHistory = options.hasMore === true;
  sessionState.historyBefore =
    options.hasMore === true && typeof options.nextBefore === 'string'
      ? options.nextBefore
      : '';
  return sessionState;
}

function findLastUsage(messages) {
  for (let i = (messages ?? []).length - 1; i >= 0; i--) {
    if (messages[i]?.role === 'assistant' && messages[i]?.usage) {
      return messages[i].usage;
    }
  }
  return null;
}

export function truncateSessionForEdit(sessionState, messageId, acceptedRunId) {
  const isTarget = (message) =>
    message?.role === 'user' && message.id === messageId;
  const target = truncateTimelineForEdit(sessionState, isTarget, acceptedRunId);
  if (!target) return false;
  retireSessionActions(sessionState, acceptedRunId);
  // A durable Run snapshot can expose an editable Steer before the next
  // History read. Its sequence protects an older User with the same id.
  const messages = sessionState.messages;
  let targetIndex = Number.isInteger(target.history_sequence)
    ? messages.findIndex(
        (record) => record.history_sequence >= target.history_sequence,
      )
    : messages.findLastIndex(isTarget);
  if (targetIndex < 0) targetIndex = messages.length;
  sessionState.messages = messages.slice(0, targetIndex);
  sessionState.historyAfter = '';
  // At the first loaded User the older-page cursor may name the record
  // being replaced. Resume paging from the post-commit History response.
  if (targetIndex === 0) {
    sessionState.historyBefore = '';
    sessionState.hasOlderHistory = false;
    sessionState.olderHistoryError = '';
  }
  sessionState.historyEditVersion = (sessionState.historyEditVersion ?? 0) + 1;
  sessionState.historySnapshotVersion =
    (sessionState.historySnapshotVersion ?? 0) + 1;
  sessionState.runEvents = sessionState.runEvents.filter(
    (event) => acceptedRunId && event.run_id === acceptedRunId,
  );
  sessionState.usage = findLastUsage(sessionState.messages);
  sessionState.runUsage = null;
  sessionState.outputSpeed = null;
  sessionState.outputLatency = null;
  sessionState.outputMeasurementCursor = null;
  sessionState.contextUsage = null;
  return true;
}

function isVisibleHistoryMessage(message) {
  return [
    'user',
    'assistant',
    'tool',
    'error',
    'compaction_checkpoint',
    'agent_takeover',
    'run_summary',
    'model_fallback',
    'goal_event',
    'subagent_message',
    'widget_state',
  ].includes(message?.role);
}
