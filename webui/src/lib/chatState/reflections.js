import { parseAgentAddress, qualifyAgentAddress } from '../agentAddress.js';
import { isReflectionRunKind } from '../chatTimelinePresentation.js';
import { TERMINAL_RUN_STATUSES, isRecord } from './sessionState.js';

const RPC_ERROR_LEARNING_UNDO_CONFLICT = 'learning_undo_conflict';

const isCount = (value) => Number.isInteger(value) && value >= 0;

// What a finished review changed in Memory and Skills, as the server derives
// it from both histories by the review's Run id; null when not reported.
function reviewOutcome(value) {
  return isRecord(value) && isCount(value.memory) && isCount(value.skills)
    ? {
        memory: value.memory,
        skills: value.skills,
        undone: value.undone === true,
      }
    : null;
}

// The reflection reviews of one source Session as its Activity panel shows
// them: rows restored from `chat.reflections` with each
// finished review's outcome, plus the change list and undo of one review
// (`learning.changes`, `learning.undo`). Change lists and undo state live in
// `reflectionDetails`, apart from the rows, so a row refresh keeps an open
// list.
export function createChatReflections({
  operations,
  isDisplayedSession,
  errorMessage,
}) {
  // A fresh History can establish its cursor before these rows arrive.
  // Missing = no restore owed, null = retry on the next accepted History.
  const pending = new WeakMap();
  const detailReads = new WeakMap();

  function prepare(sessionState) {
    const baseline = { ...sessionState.reflectionTasks };
    const request = {
      started: false,
      apply(rows) {
        if (pending.get(sessionState) !== request || !Array.isArray(rows))
          return;
        const restored = {};
        for (const row of rows) {
          if (
            !row?.run_id ||
            !row.session_id ||
            !isReflectionRunKind(row.run_kind)
          )
            continue;
          if (
            row.status !== 'running' &&
            !TERMINAL_RUN_STATUSES.has(row.status)
          )
            continue;
          const outcome = reviewOutcome(row.outcome);
          restored[row.run_id] = {
            sessionId: row.session_id,
            ...(row.agent_id
              ? { agentId: qualifyAgentAddress(row.agent_id, row.project_id) }
              : {}),
            runKind: row.run_kind,
            status: row.status,
            startedAt: row.started_at ?? '',
            ...(outcome ? { outcome } : {}),
          };
        }
        // Events received during the read are newer than its snapshot. A
        // terminal result also never regresses to a stale running snapshot.
        for (const [runId, entry] of Object.entries(
          sessionState.reflectionTasks,
        )) {
          if (
            entry !== baseline[runId] ||
            (restored[runId]?.status === 'running' &&
              TERMINAL_RUN_STATUSES.has(entry.status))
          ) {
            restored[runId] = entry;
          }
        }
        sessionState.reflectionTasks = restored;
        pending.delete(sessionState);
      },
    };
    pending.set(sessionState, request);
  }

  // Reconnects and terminal events supersede an outstanding read. If the
  // first History page is still pending, let it establish the generation
  // before starting the read.
  async function refresh(sessionState) {
    const awaitingHistory = pending.get(sessionState)?.started === false;
    prepare(sessionState);
    if (awaitingHistory) return;
    return restore(sessionState, { reportError: true });
  }

  async function restore(
    sessionState,
    { changedGeneration, reportError } = {},
  ) {
    if (changedGeneration || pending.get(sessionState) === null)
      prepare(sessionState);
    const request = pending.get(sessionState);
    if (!request || request.started) return;
    request.started = true;
    try {
      const result = await operations.loadReflectionRuns({
        agent_id: sessionState.agentId,
        session_id: sessionState.sessionId,
      });
      if (
        sessionState.historyGeneration &&
        sessionState.historyGeneration !== result?.history_generation
      )
        return;
      request.apply(result?.reflection_runs);
    } catch (error) {
      if (
        reportError &&
        pending.get(sessionState) === request &&
        isDisplayedSession(sessionState.agentId, sessionState.sessionId)
      ) {
        sessionState.actionError = errorMessage(error);
      }
    } finally {
      if (pending.get(sessionState) === request)
        pending.set(sessionState, null);
    }
  }

  // A source Session can move while its old review stays with its original
  // owner. Only an Identity review has changes; legacy live entries fall
  // back to the source's owner until the durable row supplies one.
  function learningAgentId(sessionState, runId) {
    if (!isRecord(sessionState)) return '';
    const owner = sessionState.reflectionTasks?.[runId]?.agentId;
    const { agentId, projectId } = parseAgentAddress(
      owner || sessionState.agentId,
    );
    return projectId ? '' : agentId;
  }

  function updateDetails(sessionState, runId, patch) {
    const details = isRecord(sessionState.reflectionDetails)
      ? sessionState.reflectionDetails
      : {};
    sessionState.reflectionDetails = {
      ...details,
      [runId]: { ...details[runId], ...patch },
    };
  }

  // A `learning.changes` or `learning.undo` result is the review's current
  // state: its change list and the counts its row summarizes.
  function applyRunChanges(sessionState, runId, result) {
    updateDetails(sessionState, runId, {
      changes: Array.isArray(result?.changes) ? result.changes : [],
    });
    const entry = sessionState.reflectionTasks[runId];
    const outcome = reviewOutcome(result?.summary);
    if (entry && outcome) {
      sessionState.reflectionTasks = {
        ...sessionState.reflectionTasks,
        [runId]: { ...entry, outcome },
      };
    }
  }

  // Load what one review changed. Every call reads again, so reopening the
  // list shows changes made elsewhere meanwhile; an earlier undo refusal no
  // longer describes it.
  function loadChanges(sessionState, runId) {
    return readChanges(sessionState, runId, { undoError: null });
  }

  async function readChanges(sessionState, runId, reset = {}) {
    const agentId = learningAgentId(sessionState, runId);
    if (!agentId || !runId) return false;
    const epoch = sessionState.generationEpoch;
    // A rename changes the Session's key while the open list stays with
    // the same Session object. Only its latest read of this Run can settle it.
    const reads = detailReads.get(sessionState) ?? new Map();
    detailReads.set(sessionState, reads);
    const token = Symbol();
    reads.set(runId, token);
    const isLatest = () =>
      reads.get(runId) === token && sessionState.generationEpoch === epoch;
    updateDetails(sessionState, runId, {
      ...reset,
      loading: true,
      loadError: '',
    });
    try {
      const result = await operations.loadLearningChanges(agentId, runId);
      if (!isLatest()) return false;
      applyRunChanges(sessionState, runId, result);
      updateDetails(sessionState, runId, { loading: false });
      return true;
    } catch (error) {
      if (!isLatest()) return false;
      updateDetails(sessionState, runId, {
        loading: false,
        loadError: errorMessage(error),
      });
      return false;
    } finally {
      if (reads.get(runId) === token) reads.delete(runId);
    }
  }

  // Take back every change of one review. The server refuses the whole undo
  // when a later change touched one of them; the refusal names that change.
  async function undo(sessionState, runId) {
    const agentId = learningAgentId(sessionState, runId);
    if (
      !agentId ||
      !runId ||
      sessionState.reflectionDetails?.[runId]?.undoing === true
    ) {
      return false;
    }
    const epoch = sessionState.generationEpoch;
    updateDetails(sessionState, runId, { undoing: true, undoError: null });
    try {
      const result = await operations.undoLearningChanges(agentId, runId);
      if (sessionState.generationEpoch !== epoch) return true;
      // Success supersedes even a read begun while undo was pending. A
      // conflict leaves the list unchanged, so its latest read can finish.
      detailReads.get(sessionState)?.delete(runId);
      applyRunChanges(sessionState, runId, result);
      updateDetails(sessionState, runId, {
        undoing: false,
        loading: false,
        loadError: '',
      });
      return true;
    } catch (error) {
      if (sessionState.generationEpoch !== epoch) return false;
      const data = error?.details?.data;
      const conflict =
        error?.code === RPC_ERROR_LEARNING_UNDO_CONFLICT && isRecord(data)
          ? data
          : null;
      updateDetails(sessionState, runId, {
        undoing: false,
        undoError: { conflict, message: errorMessage(error) },
      });
      // A failure while writing can leave part of the review undone; the
      // re-read keeps the failure shown.
      if (!conflict) void readChanges(sessionState, runId);
      return false;
    }
  }

  // A renamed Session's reads in flight stay superseded under its new key.
  function renameSession(sessionState) {
    if (pending.has(sessionState)) pending.set(sessionState, null);
  }

  return { prepare, restore, refresh, loadChanges, undo, renameSession };
}
