import { reconcileChatAgent } from '../agentPlacement.js';
import { identityAgentRename } from '../agentAddress.js';
import { isTerminalRunEvent } from '../runEventTypes.js';
import {
  SESSION_WAITING,
  SESSION_WORKING,
  agentSessionActivity,
} from '../sessionActivity.js';
import { retainDelivery } from './pendingMessages.js';
import { withRawHistory } from './timelineItems.svelte.js';

export const CHAT_STATUS_IDLE = 'idle';

export const CHAT_STATUS_RUNNING = 'running';

export const CHAT_STATUS_COMPLETED = 'completed';

export const CHAT_STATUS_FAILED = 'failed';

export const CHAT_STATUS_CANCELLED = 'cancelled';

export const CHAT_STATUS_INTERRUPTED = 'interrupted';

const AGENT_ACTIVITY_IDLE = 'idle';

const AGENT_ACTIVITY_RUNNING = 'running';

const AGENT_ACTIVITY_WAITING = 'waiting';

const AGENT_ACTIVITY_UNREAD = 'unread';

export const TERMINAL_RUN_STATUSES = new Set([
  CHAT_STATUS_COMPLETED,
  CHAT_STATUS_FAILED,
  CHAT_STATUS_CANCELLED,
  CHAT_STATUS_INTERRUPTED,
]);

export const isRecord = (value) =>
  value !== null && typeof value === 'object' && !Array.isArray(value);

// A Session's Context usage names the window of the Model that answered
// (`context_window`). An update that names none, such as a Compaction before
// any answer recorded one, keeps the window already known for the Session.
export function nextContextUsage(previous, next) {
  if (
    !isRecord(next) ||
    Object.hasOwn(next, 'context_window') ||
    !isRecord(previous) ||
    !Object.hasOwn(previous, 'context_window')
  ) {
    return next ?? null;
  }
  return { ...next, context_window: previous.context_window };
}

// The live timeline and the app socket can deliver the same Run out of order.
export function applyRunContextUsage(session, runId, sequence, payload) {
  if (!Object.hasOwn(payload, 'context_usage')) return;
  const current = session.currentRun;
  if (current && current.runId !== runId) return;
  if (current && Number.isInteger(sequence)) {
    if (sequence < (current.contextUsageSequence ?? 0)) return;
    current.contextUsageSequence = sequence;
  }
  session.contextUsage = nextContextUsage(
    session.contextUsage,
    payload.context_usage,
  );
}

// The timeline and app socket can repeat a measured step or deliver an older
// snapshot after it. Replace the three scopes together at their Run sequence.
export function applyRunTokenUsage(session, runId, sequence, payload) {
  if (!payload?.usage && !payload?.session_usage && !payload?.run_usage) return;
  const current = session.currentRun;
  if (current && current.runId !== runId) return;
  if (current && Number.isInteger(sequence)) {
    if (sequence < (current.tokenUsageSequence ?? 0)) return;
    current.tokenUsageSequence = sequence;
  }
  if (payload.usage) session.usage = payload.usage;
  if (payload.run_usage) session.runUsage = payload.run_usage;
  if (payload.session_usage) session.sessionUsage = payload.session_usage;
}

export function createChatState() {
  return {
    agents: [],
    agentsIncomplete: false,
    unlistedAgentSessions: [],
    selectedAgentId: '',
    sessions: {},
    loadingAgents: false,
    agentsError: null,
    loadingHistory: false,
    loadingAgentActivity: false,
    historyError: '',
    agentActivityError: '',
    actionError: '',
    commandsError: '',
    availableSkills: [],
    subAgentStatuses: {},
    // Last inspected Run settings, reply target and remaining work by
    // public Sub-Agent id (bounded, newest last).
    subAgentWork: {},
    // Live state of each background shell command, by Session id and then
    // command id (`{ status, stillRunning }`): App's `command_status_changed`
    // map joined with what this Chat's stop and output reads learned. A
    // command shows only in the Session that started it, never in a fork.
    commandStatuses: {},
    // App's server-owned Session activity (`sessionActivity.js`): working
    // and waiting Sessions by Session key; null until the server reported
    // it. Agent activity reads it, and unread results count only for idle
    // Sessions.
    sessionActivity: null,
  };
}

export function setAgents(
  state,
  agents,
  {
    preserveSessionSelection = false,
    incomplete = state.agentsIncomplete,
  } = {},
) {
  // A preserved selection keeps this Chat area's current Session per Agent,
  // including an empty one: the Agent then shows an unsaved draft.
  const previous = new Map(state.unlistedAgentSessions);
  if (preserveSessionSelection) {
    for (const agent of state.agents)
      previous.set(agent.id, agent.current_session_id ?? '');
  }
  state.agents = (Array.isArray(agents) ? agents : []).map((agent) => {
    if (!previous.has(agent.id)) return agent;
    const held = previous.get(agent.id);
    previous.delete(agent.id);
    return { ...agent, current_session_id: held };
  });
  // Keep only the area's pointers, never stale, selectable Agent rows.
  state.unlistedAgentSessions = incomplete ? [...previous] : [];
  state.agentsIncomplete = incomplete;
  state.selectedAgentId = reconcileChatAgent(
    state.agents,
    state.selectedAgentId,
    incomplete,
  );
  return state.selectedAgentId;
}

export function selectAgent(state, agentId) {
  state.selectedAgentId = agentId;
  return selectedAgent(state);
}

export function selectedAgent(state) {
  return (
    state.agents.find((agent) => agent.id === state.selectedAgentId) ?? null
  );
}

// Local state tied to one incarnation of a Session, including Widget values
// and owner-bound drafts. Keep the Agent first so renames can move the key.
export function sessionGenerationKey(key, generation) {
  return generation ? `${key}::${generation}` : key;
}

// A Run can be announced before its History or edit admission arrives.
// Keep controls submitted for that Run while its snapshot was in flight.
export function retireSessionActions(session, keepRunId) {
  if (keepRunId && session.actionRunId === keepRunId) return;
  session.actionEpoch++;
  session.actionRunId = keepRunId;
  session.actionError = '';
  session.pendingRunControls = {};
  session.cancellingRunIds = [];
  session.stoppingAll = false;
  session.retryPending = false;
}

export function beginSessionAction(session) {
  if (!session) return () => true;
  const runId = session.currentRun?.runId;
  if (runId && session.actionRunId !== runId)
    retireSessionActions(session, runId);
  const epoch = session.actionEpoch;
  session.actionError = '';
  return () => epoch === session.actionEpoch;
}

export function sessionKey(agentId, sessionId) {
  return `${agentId}::${sessionId}`;
}

// An Identity Agent rename keeps the Agent's Sessions, ids and all, under the
// new id: its roster entry (with this area's current Session), the selection
// and its held Sessions move to the new address.
export function renameAgentInState(
  state,
  oldAgentId,
  newAgentId,
  replayActiveRuns,
  { shown, roster } = {},
) {
  const rename = identityAgentRename(
    oldAgentId,
    newAgentId,
    replayActiveRuns,
    roster,
  );
  const renamed = [];
  state.unlistedAgentSessions = state.unlistedAgentSessions.map(
    ([id, session]) =>
      rename.moves(id, session) ? [newAgentId, session] : [id, session],
  );
  const oldRow = state.agents.find((agent) => agent.id === oldAgentId);
  if (rename.movesSelection(state.selectedAgentId, shown, state.agents)) {
    state.selectedAgentId = newAgentId;
  }
  if (rename.hasBoth(state.agents)) {
    // Roster adoption preserves the area's local pointer. Move a retained
    // earlier choice with its Session and restore the reused Agent's pointer.
    const fresh = roster?.find((agent) => agent.id === oldAgentId);
    const prior = oldRow.current_session_id;
    // A new Session draft is a local choice even when the newly created
    // Agent also happens to have no current Session.
    const showingDraft =
      shown?.agentId === oldAgentId && shown.sessionId === '';
    if (
      fresh &&
      (showingDraft || prior !== fresh.current_session_id) &&
      rename.moves(oldAgentId, prior)
    ) {
      state.agents = state.agents.map((agent) => {
        if (agent.id === oldAgentId) return fresh;
        if (agent.id === newAgentId && shown?.agentId !== newAgentId)
          return { ...agent, current_session_id: prior };
        return agent;
      });
    }
  } else if (oldRow && rename.moves(oldAgentId, oldRow.current_session_id)) {
    state.agents = state.agents.map((agent) =>
      agent.id === oldAgentId ? { ...agent, id: newAgentId } : agent,
    );
  }
  const sessions = {};
  for (const sessionState of Object.values(state.sessions)) {
    if (rename.moves(sessionState.agentId, sessionState.sessionId)) {
      const oldKey = sessionState.key;
      sessionState.agentId = newAgentId;
      sessionState.key = sessionKey(newAgentId, sessionState.sessionId);
      renamed.push([oldKey, sessionState.key]);
    }
    // A moved source can still show reviews owned by the renamed Agent.
    for (const [runId, review] of Object.entries(
      sessionState.reflectionTasks,
    )) {
      if (rename.moves(review.agentId, review.sessionId)) {
        sessionState.reflectionTasks[runId] = {
          ...review,
          agentId: newAgentId,
        };
      }
    }
    sessions[sessionState.key] = sessionState;
  }
  state.sessions = sessions;
  return { rename, renamed };
}

// Request versions keyed by Session key, as their latest-request guards read
// them: a renamed Session's version moves to its new key one past any version
// issued under either key, so a request in flight for the old address never
// passes for the latest one.
export function supersedeRenamedSessionKey(versions, oldKey, newKey) {
  const version = Math.max(
    versions.get(oldKey) ?? 0,
    versions.get(newKey) ?? 0,
  );
  versions.delete(oldKey);
  versions.set(newKey, version + 1);
}

export function ensureSessionState(state, agentId, sessionId) {
  const key = sessionKey(agentId, sessionId);
  if (!state.sessions[key]) {
    state.sessions[key] = withRawHistory({
      key,
      agentId,
      sessionId,
      messages: [],
      timelineItems: [],
      timelineSequences: {},
      historyLoaded: false,
      historySnapshotVersion: 0,
      historyEditVersion: 0,
      historyGeneration: '',
      generationEpoch: 0,
      retryRunId: null,
      retryPending: false,
      ownedInput: null,
      historyRuns: {},
      historyAfter: '',
      runEvents: [],
      // Finished Runs whose live events were released while the Session was
      // neither displayed nor History-loaded (bounded, newest last).
      releasedRunIds: [],
      currentRun: null,
      cancellingRunIds: [],
      // True while a Stop all request for this Session is in flight.
      stoppingAll: false,
      // Complete server work projection, independent of the loaded History.
      workProjection: null,
      queue: [],
      steeringRequests: [],
      queueSyncError: '',
      status: CHAT_STATUS_IDLE,
      error: null,
      actionEpoch: 0,
      actionRunId: undefined,
      actionError: '',
      streamError: '',
      streamStatus: CHAT_STATUS_IDLE,
      usage: null,
      // Latest valid measurements in this Session's current history.
      outputSpeed: null,
      outputLatency: null,
      outputMeasurementCursor: null,
      sessionUsage: null,
      runUsage: null,
      contextUsage: null,
      // The Session's effective Compaction Policy from `chat.history`; null
      // until History reports it.
      compactionPolicy: null,
      agentName: null,
      sessionModel: null,
      // Durable state of each background shell command, by command id
      // (`{ status, stillRunning }`), from `chat.history`'s
      // `background_command_statuses` and
      // `background_commands_still_running`. A command the server no longer
      // knows has ended: it has no entry after a full read, and `ended` after
      // an incremental read that leaves out a `running` it held.
      backgroundCommandStatuses: {},
      // The background commands the Session's Sub-Agents (at every depth)
      // still ran at the last History read, from `chat.history`'s
      // `subagent_background_commands`: `{ subAgentId, sessionId, commandId,
      // label }`, `subAgentId` naming the Session's own Sub-Agent above the
      // Session that runs it. Live statuses settle the ones that ended since.
      subAgentBackgroundCommands: [],
      reflectionTasks: {},
      // Per review Run id: its loaded change list and undo state.
      reflectionDetails: {},
      hasOlderHistory: false,
      historyBefore: '',
      loadingOlderHistory: false,
      olderHistoryError: '',
      runHistoryErrors: {},
      notificationGeneration: '',
      notificationEpoch: 0,
      notificationRevision: -1,
      notificationCount: 0,
      localUnreadCount: 0,
      latestCompletionRunId: '',
      unreadRunStatus: '',
      unreadRunAt: '',
      markReadPendingRunId: '',
      markReadFailedRunId: '',
      readThroughRunId: '',
    });
  }
  return state.sessions[key];
}

// Apply one Agent's completion activity rows. The server lists only Sessions
// with a completion, so a held Session it omits has none.
// `seenRevisions` protects completions received while the read was in flight.
export function syncAgentSessionActivity(
  state,
  agentId,
  sessions,
  seenRevisions = null,
) {
  const rows = (Array.isArray(sessions) ? sessions : []).filter(
    (session) => typeof session?.id === 'string' && session.id.length > 0,
  );
  const listedSessionIds = new Set(rows.map((session) => session.id));
  for (const sessionState of Object.values(state.sessions)) {
    if (
      sessionState.agentId !== agentId ||
      listedSessionIds.has(sessionState.sessionId)
    ) {
      continue;
    }
    const seen = seenRevisions?.get(sessionState.key);
    if (
      seenRevisions &&
      (!seen ||
        sessionState.notificationRevision !== seen.revision ||
        sessionState.notificationEpoch !== seen.epoch)
    ) {
      continue;
    }
    if (sessionState.latestCompletionRunId) {
      resetSessionCompletionActivity(sessionState);
    } else {
      clearSessionCompletionActivity(sessionState);
    }
  }
  for (const row of rows) {
    const sessionState = ensureSessionState(state, agentId, row.id);
    const seen = seenRevisions?.get(sessionState.key);
    applySessionCompletionActivity(
      sessionState,
      row,
      seen?.epoch === sessionState.notificationEpoch,
    );
  }
  return state;
}

export function applySessionCompletionActivity(
  sessionState,
  source,
  replaceGeneration = false,
) {
  if (!sessionState || !Number.isInteger(source?.notification_revision)) {
    return sessionState;
  }
  const generation = source.notification_generation_id;
  if (generation && generation !== sessionState.notificationGeneration) {
    if (!replaceGeneration && sessionState.notificationEpoch !== 0) {
      return sessionState;
    }
    resetSessionCompletionActivity(sessionState, generation);
  }
  if (source.notification_revision < sessionState.notificationRevision) {
    return sessionState;
  }
  sessionState.notificationRevision = source.notification_revision;
  sessionState.notificationCount =
    source.is_personal_chat === false ? 0 : source.notification_count;
  sessionState.notificationRunAt = source.notification_run_at ?? '';
  sessionState.notificationPolicy = source.notification_policy;
  sessionState.localUnreadCount = source.local_unread_count;
  sessionState.latestCompletionRunId = source.latest_completion_run_id ?? '';
  sessionState.unreadRunStatus = source.unread_run_status ?? '';
  sessionState.unreadRunAt = source.unread_run_at ?? '';
  return sessionState;
}

// An Agent's status from the server's Session activity, in strict priority:
// `running` while one of its Sessions works (and counts toward Agent
// activity), `waiting` while one waits, `unread` while an idle Session other
// than the displayed one holds an unread result, else `idle`.
export function agentActivityStatus(state, agentId, displayedSessionKey = '') {
  const work = agentSessionActivity(state?.sessionActivity, agentId);
  if (work?.state === SESSION_WORKING) {
    return AGENT_ACTIVITY_RUNNING;
  }
  if (work?.state === SESSION_WAITING) {
    return AGENT_ACTIVITY_WAITING;
  }
  if (
    Object.values(state?.sessions ?? {}).some(
      (sessionState) =>
        sessionState.agentId === agentId &&
        sessionState.key !== displayedSessionKey &&
        sessionState.notificationCount > 0 &&
        isSessionIdle(state, sessionState),
    )
  ) {
    return AGENT_ACTIVITY_UNREAD;
  }
  return AGENT_ACTIVITY_IDLE;
}

// A result is finished only once its Session reached idle: until then the
// Session shows its work, not the unread result.
function isSessionIdle(state, sessionState) {
  return !state?.sessionActivity?.[sessionState.key];
}

export function newestUnreadSessionForAgent(state, agentId) {
  const unreadSessions = unreadResultSessions(state, agentId);
  unreadSessions.sort(
    (left, right) =>
      unreadResultTimestamp(right) - unreadResultTimestamp(left) ||
      left.sessionId.localeCompare(right.sessionId),
  );
  return unreadSessions[0] ?? null;
}

// Counts an Agent's idle Sessions holding an unread result (the Sessions
// Agent navigation can land on) and the time of the newest one, in epoch
// milliseconds (0 when unknown). The displayed Session is excluded, like in
// agentActivityStatus, because its result is being read.
export function agentUnreadResults(state, agentId, displayedSessionKey = '') {
  const sessions = unreadResultSessions(state, agentId).filter(
    (sessionState) => sessionState.key !== displayedSessionKey,
  );
  return {
    count: sessions.reduce(
      (total, session) => total + session.notificationCount,
      0,
    ),
    latestAt: sessions.reduce(
      (latest, sessionState) =>
        Math.max(latest, unreadResultTimestamp(sessionState)),
      0,
    ),
  };
}

function unreadResultSessions(state, agentId) {
  return Object.values(state?.sessions ?? {}).filter(
    (sessionState) =>
      sessionState.agentId === agentId &&
      sessionState.notificationCount > 0 &&
      isSessionIdle(state, sessionState),
  );
}

function unreadResultTimestamp(sessionState) {
  return activityTimestamp(sessionState.notificationRunAt);
}

// History and live terminal events share the Session's canonical sequence.
export function newestDisplayedCompletion(sessionState) {
  if (
    sessionState?.historyGeneration &&
    sessionState.notificationGeneration &&
    sessionState.historyGeneration !== sessionState.notificationGeneration
  )
    return '';
  let id = '';
  let sequence = -1;
  for (const [runId, run] of Object.entries(sessionState?.historyRuns ?? {})) {
    if (run.complete && run.terminal_sequence > sequence) {
      id = runId;
      sequence = run.terminal_sequence;
    }
  }
  for (const event of sessionState?.runEvents ?? []) {
    if (
      isTerminalRunEvent(event.type) &&
      event.payload?.terminal_sequence > sequence &&
      (!sessionState.notificationGeneration ||
        event.payload?.notification_activity?.notification_generation_id ===
          sessionState.notificationGeneration) &&
      sessionState.timelineItems.some(
        (item) =>
          item.type === 'assistant_run' &&
          item.runId === event.run_id &&
          TERMINAL_RUN_STATUSES.has(item.status),
      )
    ) {
      id = event.run_id;
      sequence = event.payload.terminal_sequence;
    }
  }
  return id;
}

export function clearSessionCompletionActivity(sessionState) {
  sessionState.notificationCount = 0;
  sessionState.localUnreadCount = 0;
  sessionState.notificationRunAt = '';
  sessionState.latestCompletionRunId = '';
  sessionState.unreadRunStatus = '';
  sessionState.unreadRunAt = '';
}

export function resetSessionCompletionActivity(sessionState, generation = '') {
  clearSessionCompletionActivity(sessionState);
  sessionState.notificationGeneration = generation;
  sessionState.notificationRevision = -1;
  sessionState.notificationEpoch += 1;
  sessionState.notificationPolicy = 'all';
  sessionState.markReadPendingRunId = '';
  sessionState.markReadFailedRunId = '';
  sessionState.readThroughRunId = '';
}

function activityTimestamp(value) {
  const parsed = Date.parse(value);
  return Number.isNaN(parsed) ? 0 : parsed;
}

export function currentSessionState(state) {
  const agent = selectedAgent(state);
  if (!agent?.current_session_id) {
    return null;
  }
  return state.sessions[sessionKey(agent.id, agent.current_session_id)] ?? null;
}

// Timeline snapshots and app-wide events can arrive in either order.
export function applyRunOutputMeasurements(
  session,
  runId,
  sequence,
  projection,
) {
  const current = session.currentRun;
  if (current && current.runId !== runId) return;
  if (
    !Object.hasOwn(projection, 'output_speed') &&
    !Object.hasOwn(projection, 'output_latency')
  )
    return;
  let cursor = session.outputMeasurementCursor;
  if (Number.isInteger(sequence) && cursor?.runId !== runId) {
    cursor = session.outputMeasurementCursor = { runId };
  }
  for (const [field, target] of [
    ['output_speed', 'outputSpeed'],
    ['output_latency', 'outputLatency'],
  ]) {
    if (!Object.hasOwn(projection, field)) continue;
    if (Number.isInteger(sequence)) {
      if (sequence < (cursor[field] ?? 0)) continue;
      cursor[field] = sequence;
    }
    session[target] = projection[field];
  }
}

export function stepOutputMeasurements({ usage, model, message_id }) {
  const speed = usage?.speed;
  const measurement = speed && identifiedMeasurement(speed, model, message_id);
  const rate = speed?.output_tokens_per_second;
  const result = {};
  if (speed?.basis === 'streaming' && Number.isFinite(rate) && rate > 0)
    result.output_speed = measurement;
  if (Number.isFinite(speed?.first_token_ms) && speed.first_token_ms >= 0)
    result.output_latency = measurement;
  return result;
}

function identifiedMeasurement(speed, model, messageId) {
  return {
    ...speed,
    model: typeof model === 'string' && model ? model : null,
    message_id: typeof messageId === 'string' && messageId ? messageId : null,
  };
}

function normalizeServerQueuedItem(item) {
  return {
    id: item.id,
    content: typeof item?.content === 'string' ? item.content : '',
    editable: item?.editable === true,
    steerable: item?.steerable === true,
    steering: item?.steering === true,
    ...(item?.unavailable === true ? { unavailable: true } : {}),
    created_at: typeof item?.created_at === 'string' ? item.created_at : null,
  };
}

// An ordinary queued input leaves the Queue when its Run starts, a
// Steer when its User message is persisted. Either can overtake a list read.
export function consumedQueueItemId(event) {
  if (event.type === 'run_started' || event.type === 'user_message_persisted')
    return event.payload?.queue_item_id;
}

export function syncQueueFromServer(sessionState, serverItems) {
  const consumed = new Set(
    (sessionState.runEvents ?? []).map(consumedQueueItemId).filter(Boolean),
  );
  const normalizedItems = Array.isArray(serverItems)
    ? serverItems
        .filter(
          (item) =>
            typeof item?.id === 'string' &&
            item.id.length > 0 &&
            !consumed.has(item.id),
        )
        .map((item) => normalizeServerQueuedItem(item))
    : [];
  for (const item of sessionState.queue) {
    if (!normalizedItems.some((next) => next.id === item.id))
      retainDelivery(sessionState, item);
  }
  sessionState.queue = normalizedItems;
  return sessionState.queue;
}

export function removeQueuedMessage(sessionState, queuedMessageId) {
  const originalLength = sessionState.queue.length;
  sessionState.queue = sessionState.queue.filter(
    (message) => message.id !== queuedMessageId,
  );
  return sessionState.queue.length !== originalLength;
}

export function isSessionEmpty(sessionState) {
  return Boolean(
    sessionState?.historyLoaded &&
    !sessionState.currentRun &&
    (sessionState.messages ?? []).length === 0 &&
    (sessionState.runEvents ?? []).length === 0 &&
    (sessionState.timelineItems ?? []).length === 0 &&
    (sessionState.queue ?? []).length === 0,
  );
}

export function isRunActive(sessionState) {
  return sessionState?.status === CHAT_STATUS_RUNNING;
}

const COMPACTION_SETTLED_EVENTS = new Set([
  'compaction_completed',
  'compaction_aborted',
]);

/**
 * Compaction availability for the context ring's action, from server-owned
 * state only: `idle` while no Run is active (a manual `/compact` Run can
 * start), the running Run's advertised `controls.compaction`
 * (`idle`/`pending`/`running`), `running` while a Run without that control
 * (a manual `/compact` Run) has an unfinished Compaction, else `unavailable`.
 */
export function contextCompactionState(sessionState) {
  if (!sessionState) {
    return 'unavailable';
  }
  if (!isRunActive(sessionState)) {
    return 'idle';
  }
  const run = sessionState.currentRun;
  if (!run || run.status !== CHAT_STATUS_RUNNING) {
    return 'unavailable';
  }
  const advertised = run.controls?.compaction;
  if (['idle', 'pending', 'running'].includes(advertised)) {
    return advertised;
  }
  let compacting = false;
  for (const event of sessionState.runEvents ?? []) {
    if (event?.run_id !== run.runId) {
      continue;
    }
    if (event.type === 'compaction_started') {
      compacting = true;
    } else if (COMPACTION_SETTLED_EVENTS.has(event.type)) {
      compacting = false;
    }
  }
  return compacting ? 'running' : 'unavailable';
}

// Reset a session's live Run state when freshly loaded History has confirmed
// the Run is no longer active (e.g. the terminal event was missed, the SSE
// stream gave up, the bus buffer rolled, or the server restarted). History is
// now the complete authoritative display source, so retained Run replay must
// be discarded with the active marker. Otherwise sparse replay containing only
// user_message_persisted events is appended behind History as duplicate User
// messages and empty Assistant runs.
export function resetStaleRun(sessionState) {
  if (!sessionState) {
    return sessionState;
  }
  sessionState.status = CHAT_STATUS_IDLE;
  sessionState.streamStatus = CHAT_STATUS_IDLE;
  sessionState.streamError = '';
  sessionState.currentRun = null;
  sessionState.runEvents = [];
  return sessionState;
}
