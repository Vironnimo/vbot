import { t } from '../i18n.js';
import {
  findRunHistoryGap,
  mergeTimelineItems,
  mergeRunChildPage,
  runIdOf,
} from '../chatTimeline.js';
import {
  CHAT_STATUS_IDLE,
  ensureSessionState,
  isRecord,
  isRunActive,
  resetStaleRun,
} from './sessionState.js';
import {
  loadHistory,
  hasRetainedTerminalRunProjection,
  attachableHistoryRun,
  prependHistory,
} from './history.js';

const HISTORY_INITIAL_LIMIT = 100;

const HISTORY_OLDER_LIMIT = 50;

// Allow a reconnect and a durable completion to supersede one read. If
// snapshots keep changing, leave the gap available for an explicit Retry.
const RUN_PAGE_ATTEMPTS = 3;

// `chat.history` omits what an unchanged read did not recompute; an absent
// field keeps the Session's current value. `context_usage` is present (possibly
// null) whenever it was read.
function historyLoadOptions(history) {
  return {
    agentName: history?.agent_name,
    sessionModel: history?.session_model,
    items: history?.items,
    replaceRunIds: history?.replace_run_ids,
    timelineSequence: history?.timeline_sequence,
    hasMore: history?.has_more === true,
    nextBefore: history?.next_before,
    nextAfter: history?.next_after,
    generation: history?.history_generation,
    retryRunId: history?.retry_run_id,
    ownedInput: history?.owned_input,
    runs: history?.runs,
    incremental: history?.incremental,
    reset: history?.history_reset,
    activeRunId: history?.active_run?.run_id,
    sessionUsage: history?.session_usage,
    runUsage: history?.run_usage,
    ...(isRecord(history) && Object.hasOwn(history, 'last_usage')
      ? { lastUsage: history.last_usage }
      : {}),
    ...(isRecord(history) && Object.hasOwn(history, 'output_speed')
      ? { output_speed: history.output_speed }
      : {}),
    ...(isRecord(history) && Object.hasOwn(history, 'output_latency')
      ? { output_latency: history.output_latency }
      : {}),
    ...(isRecord(history) && Object.hasOwn(history, 'context_usage')
      ? { contextUsage: history.context_usage }
      : {}),
    compactionPolicy: history?.compaction_policy,
    backgroundCommandStatuses: history?.background_command_statuses,
    backgroundCommandsStillRunning: history?.background_commands_still_running,
    backgroundCommandProcesses: history?.background_command_processes,
    subAgentBackgroundCommands: history?.subagent_background_commands,
  };
}

// Each page reports the Runs of its own messages; a later record wins.
function mergeHistoryRuns(earlier, later) {
  const runs = new Map();
  for (const run of [...(earlier ?? []), ...(later ?? [])]) {
    runs.set(run.run_id, run);
  }
  return [...runs.values()];
}

// Background status deltas fold in order; a later status wins.
function mergeBackgroundStatuses(earlier, later) {
  if (!isRecord(later)) {
    return earlier;
  }
  return { ...(isRecord(earlier) ? earlier : {}), ...later };
}

// Every batch overlays the live Run, even if the cursor hasn't reached it.
// Giving it a slot ahead of the intervening History would reorder the page
// should the Run settle between reads. Only the final batch needs that tail.
function orderedBatch(page) {
  const id = page.active_run?.run_id;
  if (!page.has_newer || !id || page.runs?.some((run) => run.run_id === id))
    return page;
  return {
    ...page,
    items: page.items?.filter((item) => runIdOf(item) !== id),
    replace_run_ids: page.replace_run_ids?.filter((runId) => runId !== id),
  };
}

function appendBatch(previous, page) {
  if (!previous || !page.incremental) return page;
  const result = {
    ...page,
    incremental: previous.incremental,
    has_more: previous.has_more,
    next_before: previous.next_before,
    history_reset: previous.history_reset,
    messages: [...(previous.messages ?? []), ...(page.messages ?? [])],
    items: mergeTimelineItems(previous.items, page.items, {
      replaceRunIds: page.replace_run_ids,
    }),
    replace_run_ids: [
      ...new Set([
        ...(previous.replace_run_ids ?? []),
        ...(page.replace_run_ids ?? []),
      ]),
    ],
    runs: mergeHistoryRuns(previous.runs, page.runs),
    background_command_statuses: mergeBackgroundStatuses(
      previous.background_command_statuses,
      page.background_command_statuses,
    ),
  };
  // Whole-Session facts can be omitted on an unchanged last page. A field
  // explicitly set to null, or an empty command list, still wins.
  for (const key of [
    'session_model',
    'agent_name',
    'session_usage',
    'context_usage',
    'compaction_policy',
    'last_usage',
    'run_usage',
    'output_speed',
    'output_latency',
    'background_commands_still_running',
    'background_command_processes',
    'subagent_background_commands',
  ]) {
    if (!Object.hasOwn(page, key) && Object.hasOwn(previous, key))
      result[key] = previous[key];
  }
  return result;
}

// History requests, paging and retention share one versioned Session snapshot.
export function createChatHistory({
  chatState,
  runStream,
  operations,
  isDisplayedSession,
  reflections,
  syncSessionQueue,
  errorMessage,
}) {
  const historyCache = new Map();
  const sessionReads = new WeakMap();
  let displayedHistoryRequest = null;
  let preparedHistory = null;
  let destroyed = false;

  // A refresh supersedes previous refreshes but can leave page cursors
  // intact. An eviction, rename or local edit retires all reads, even if
  // the Session returns to the same address and cursor before they settle.
  function readsFor(session) {
    if (!sessionReads.has(session)) {
      const reads = {
        latest: 0,
        older: null,
        runs: new Map(),
        current: () => !destroyed && sessionReads.get(session) === reads,
      };
      sessionReads.set(session, reads);
    }
    return sessionReads.get(session);
  }

  function retireReads(session) {
    sessionReads.delete(session);
    if (preparedHistory?.sessionState === session) preparedHistory = null;
    if (displayedHistoryRequest?.sessionState === session)
      clearDisplayedHistoryLoad();
    session.loadingOlderHistory = false;
    session.olderHistoryError = '';
    session.runHistoryErrors = {};
  }

  // Unchanged immutable records survive page loads, so charge them at their
  // last measured size without serializing the entire transcript again.
  const recordSizes = new WeakMap();
  function arrayBytes(records) {
    let characters = 2 + Math.max(0, records.length - 1);
    for (const record of records) {
      let size = recordSizes.get(record);
      if (size === undefined) {
        size = JSON.stringify(record).length;
        recordSizes.set(record, size);
      }
      characters += size;
    }
    return 2 * characters;
  }

  function retainHistory(session) {
    for (const [runId, failure] of Object.entries(session.runHistoryErrors)) {
      if (!matchingGap(session, runId, failure))
        delete session.runHistoryErrors[runId];
    }
    historyCache.delete(session);
    historyCache.set(
      session,
      6 + arrayBytes(session.messages) + arrayBytes(session.timelineItems),
    );
    let bytes = [...historyCache.values()].reduce((sum, size) => sum + size, 0);
    for (const [cached, size] of historyCache) {
      if (historyCache.size <= 8 && bytes <= 16 * 1024 * 1024) break;
      if (
        cached === session ||
        isDisplayedSession(cached.agentId, cached.sessionId)
      )
        continue;
      runStream.closeSubscriptionFor(cached.key);
      cached.messages = [];
      cached.timelineItems = [];
      cached.timelineSequences = {};
      cached.historyRuns = {};
      cached.historyLoaded = false;
      cached.historySnapshotVersion++;
      cached.historyAfter = '';
      cached.historyBefore = '';
      cached.hasOlderHistory = false;
      retireReads(cached);
      historyCache.delete(cached);
      bytes -= size;
    }
  }

  function clearDisplayedHistoryLoad() {
    displayedHistoryRequest = null;
    chatState.loadingHistory = false;
    chatState.historyError = '';
  }

  function syncDisplayedHistoryLoad() {
    if (
      displayedHistoryRequest &&
      !displayedHistoryRequest.request.isDisplayed()
    ) {
      clearDisplayedHistoryLoad();
    }
  }

  function beginHistoryRequest(sessionState) {
    const reads = readsFor(sessionState);
    const version = ++reads.latest;
    const snapshotVersion = sessionState.historySnapshotVersion;
    const compactionPolicy = sessionState.compactionPolicy;
    const subAgentCommands = sessionState.subAgentBackgroundCommands;
    const usage = sessionState.usage;
    const sessionUsage = sessionState.sessionUsage;
    const runUsage = sessionState.runUsage;
    const contextUsage = sessionState.contextUsage;
    const outputSpeed = sessionState.outputSpeed;
    const outputLatency = sessionState.outputLatency;
    const request = {
      snapshotVersion,
      loadOptions(history) {
        const options = historyLoadOptions(history);
        // A settings read or local save accepted while History was in flight
        // supersedes its policy snapshot without discarding its new messages.
        if (sessionState.compactionPolicy !== compactionPolicy) {
          delete options.compactionPolicy;
        }
        // A live chat.work read may already have reported a command that
        // started after History decided which descendant Sessions to read.
        if (sessionState.subAgentBackgroundCommands !== subAgentCommands)
          options.preserveSubAgentCommands = true;
        // Output from the live Run may have advanced since the read began.
        if (sessionState.usage !== usage) options.preserveUsage = true;
        if (sessionState.runUsage !== runUsage) options.preserveRunUsage = true;
        if (sessionState.sessionUsage !== sessionUsage)
          options.preserveSessionUsage = true;
        if (sessionState.contextUsage !== contextUsage)
          options.preserveContextUsage = true;
        if (sessionState.outputSpeed !== outputSpeed)
          options.preserveOutputSpeed = true;
        if (sessionState.outputLatency !== outputLatency)
          options.preserveOutputLatency = true;
        return options;
      },
      isLatest: () => reads.current() && reads.latest === version,
      isDisplayed: () =>
        isDisplayedSession(sessionState.agentId, sessionState.sessionId),
      // Starting recovery must not leave a freshly opened Session empty if
      // recovery is slow or fails. A newer applied read or edit still wins.
      canApply: () =>
        reads.current() &&
        sessionState.historySnapshotVersion === snapshotVersion &&
        (reads.latest === version ||
          (!sessionState.historyLoaded &&
            displayedHistoryRequest?.request === request &&
            request.isDisplayed())),
    };
    return request;
  }

  async function readCurrentHistory(sessionState, request) {
    const { agentId, sessionId } = sessionState;
    let after = sessionState.historyAfter;
    let result = null;
    do {
      const page = await operations.loadChatHistory({
        agent_id: agentId,
        session_id: sessionId,
        limit: after ? 500 : HISTORY_INITIAL_LIMIT,
        child_limit: 100,
        ...(after ? { after } : {}),
      });
      if (!request.canApply()) return null;
      result = appendBatch(result, orderedBatch(page));
      after = page.next_after;
    } while (result?.has_newer);
    return result;
  }

  function startHistoryRead(sessionState) {
    const request = beginHistoryRequest(sessionState);
    // Only a read without `after` carries reflection Runs.
    const reflectionRequest = sessionState.historyAfter
      ? null
      : reflections.beginRequest(sessionState);
    return {
      sessionState,
      request,
      reflectionRequest,
      runId: sessionState.currentRun?.runId ?? '',
      result: readCurrentHistory(sessionState, request),
    };
  }

  // The URL already names the exact Session. Read its first page while the
  // shell resolves the selectable owner. Only the eventual navigation can
  // display the result, surface its errors, or attach a Run stream.
  function prepareLinkedHistory(link) {
    if (destroyed) return;
    if (
      link &&
      preparedHistory?.sessionState.agentId === link.agentId &&
      preparedHistory.sessionState.sessionId === link.sessionId
    )
      return;
    preparedHistory = null;
    if (!link?.preload) return;
    const session = ensureSessionState(chatState, link.agentId, link.sessionId);
    if (session.historyLoaded || sessionReads.has(session)) return;
    preparedHistory = startHistoryRead(session);
    // The destination may be abandoned before the promise is consumed.
    preparedHistory.result.catch(() => {});
  }

  // A change to the destination before its owner has been resolved makes the
  // earlier page obsolete. The eventual navigation reads it again.
  function invalidatePreparedHistory(target) {
    if (!preparedHistory) return;
    const { agentId, sessionId } = preparedHistory.sessionState;
    if (
      !target ||
      target.all ||
      (target.agentAddress === agentId && target.sessionId === sessionId)
    ) {
      preparedHistory = null;
    }
  }

  function applyReflections(session, request, rows, changedGeneration) {
    if (changedGeneration) {
      // Supersede any read for the former Session. A replacement returned
      // for an incremental cursor has no Reflection rows of its own.
      if (!Array.isArray(rows)) {
        void reflections.refresh(session);
        return;
      }
      request = reflections.beginRequest(session);
    }
    request?.apply(rows);
  }

  async function loadHistoryForSession(
    agentId,
    sessionId,
    { background = false } = {},
  ) {
    if (destroyed) return false;
    const sessionState = ensureSessionState(chatState, agentId, sessionId);
    let read;
    if (preparedHistory?.sessionState === sessionState) {
      if (
        preparedHistory.request.isLatest() &&
        sessionState.historySnapshotVersion ===
          preparedHistory.request.snapshotVersion
      ) {
        read = preparedHistory;
      }
      preparedHistory = null;
    }
    read ??= startHistoryRead(sessionState);
    const { request, reflectionRequest } = read;
    const isDisplayed = () => isDisplayedSession(agentId, sessionId);
    const startedDisplayed = isDisplayed();
    if (startedDisplayed) {
      displayedHistoryRequest = read;
      chatState.loadingHistory = !background || !sessionState.historyLoaded;
      chatState.historyError = '';
      runStream.closeSubscriptionsExcept(sessionState.key);
    }
    const canApply = request.canApply;
    // The Queue owns its freshness and errors. Reading it must not hold the composer.
    void syncSessionQueue(sessionState);
    try {
      let history;
      let staleRunId = read.runId;
      let result = read.result;
      do {
        if (!result) {
          staleRunId = sessionState.currentRun?.runId ?? '';
          result = readCurrentHistory(sessionState, request);
        }
        history = await result;
        result = null;
        if (!history || !canApply()) return false;
        // Run admission can overtake a History response, including while the
        // composer is disabled. Read again rather than reattach the old Run
        // or install the lineage from before an accepted edit.
      } while (
        sessionState.currentRun?.runId &&
        sessionState.currentRun.runId !== staleRunId &&
        history?.active_run?.run_id !== sessionState.currentRun.runId
      );
      // A History reset can discard the observed Run inside loadHistory.
      const heldReadRun =
        staleRunId && sessionState.currentRun?.runId === staleRunId;
      const epoch = sessionState.generationEpoch;
      loadHistory(
        sessionState,
        history?.messages ?? [],
        request.loadOptions(history),
      );
      // The concurrent Queue read may still describe the former Session.
      // Supersede it once the replacement is known, without blocking input.
      if (sessionState.generationEpoch !== epoch)
        void syncSessionQueue(sessionState);
      read.applied = true;
      retainHistory(sessionState);
      applyReflections(
        sessionState,
        reflectionRequest,
        history.reflection_runs,
        sessionState.generationEpoch !== epoch,
      );
      sessionState.markReadFailedRunId = '';
      if (
        !history?.active_run &&
        heldReadRun &&
        (!sessionState.currentRun ||
          isRunActive(sessionState) ||
          sessionState.currentRun?.status === CHAT_STATUS_IDLE ||
          sessionState.historyRuns?.[staleRunId]?.complete === true)
      ) {
        resetStaleRun(sessionState);
        runStream.closeSubscriptionFor(sessionState.key);
      }
      // A loaded result is acknowledged by the Chat view, which knows whether
      // the user can see it.
      if (isDisplayed()) {
        runStream.attachRunStream(
          sessionState,
          attachableHistoryRun(sessionState, history?.active_run),
        );
      }
      return true;
    } catch (error) {
      if (canApply() && isDisplayed()) {
        displayedHistoryRequest = read;
        chatState.historyError = errorMessage(error);
      }
      return false;
    } finally {
      if (displayedHistoryRequest === read) {
        chatState.loadingHistory = false;
        // A visible error belongs to this Session even after loading ends.
        if (!chatState.historyError) displayedHistoryRequest = null;
      }
    }
  }

  async function reconcileRunSession(sessionState, expectedRunId) {
    if (
      destroyed ||
      !sessionState?.agentId ||
      !sessionState?.sessionId ||
      !expectedRunId
    ) {
      return false;
    }

    const initialLoad =
      !sessionState.historyLoaded &&
      displayedHistoryRequest?.sessionState === sessionState
        ? displayedHistoryRequest
        : null;
    const request = beginHistoryRequest(sessionState);
    const reflectionRequest = sessionState.historyAfter
      ? null
      : (initialLoad?.reflectionRequest ??
        reflections.beginRequest(sessionState));
    const isLatestRequest = request.isLatest;
    const observedRunId = sessionState.currentRun?.runId;
    try {
      const history = await readCurrentHistory(sessionState, request);
      // History may settle an older Run while its successor owns the stream.
      // Keep the current Run's projection and subscription in that case.
      if (
        !history ||
        !isLatestRequest() ||
        sessionState.historySnapshotVersion !== request.snapshotVersion
      ) {
        // The first visible read took effect while recovery was reading its
        // older boundary. Continue recovery from the accepted cursor.
        if (
          isLatestRequest() &&
          initialLoad?.applied &&
          sessionState.historySnapshotVersion === request.snapshotVersion + 1
        ) {
          return reconcileRunSession(sessionState, expectedRunId);
        }
        // Keeping the same Run id does not prove the newer read succeeded:
        // it may have failed while this recovery's stream was already closed.
        // The stream owner can independently recognize a restored subscription.
        return sessionState.historyRuns?.[expectedRunId]?.complete === true;
      }

      const currentRunId = sessionState.currentRun?.runId;
      // A reset can remove a Run already known when recovery started. A
      // successor admitted during the read can be newer than the reset.
      // The successor's own durable completion always settles its window.
      const changedGeneration =
        sessionState.historyGeneration &&
        history.history_generation &&
        sessionState.historyGeneration !== history.history_generation;
      const keepSuccessor =
        currentRunId &&
        currentRunId !== expectedRunId &&
        !changedGeneration &&
        (!history.history_reset || currentRunId !== observedRunId) &&
        !history.runs?.some(
          (run) => run.run_id === currentRunId && run.complete === true,
        );

      loadHistory(sessionState, history?.messages ?? [], {
        ...request.loadOptions(history),
        ...(keepSuccessor ? { activeRunId: currentRunId, reset: false } : {}),
        ...(keepSuccessor && currentRunId !== history?.active_run?.run_id
          ? { timelineSequence: undefined }
          : {}),
      });
      if (displayedHistoryRequest?.sessionState === sessionState) {
        clearDisplayedHistoryLoad();
      }
      retainHistory(sessionState);
      applyReflections(
        sessionState,
        reflectionRequest,
        history.reflection_runs,
        changedGeneration,
      );
      sessionState.markReadFailedRunId = '';
      if (keepSuccessor) {
        await syncSessionQueue(sessionState);
        return sessionState.historyRuns?.[expectedRunId]?.complete === true;
      }
      const activeRun = attachableHistoryRun(sessionState, history.active_run);
      if (activeRun) {
        if (isDisplayedSession(sessionState.agentId, sessionState.sessionId)) {
          runStream.attachRunStream(sessionState, activeRun);
        }
      } else if (
        !history.active_run &&
        !hasRetainedTerminalRunProjection(sessionState)
      ) {
        resetStaleRun(sessionState);
        runStream.closeSubscriptionFor(sessionState.key);
      }
      await syncSessionQueue(sessionState);
      return true;
    } catch {
      // Recovery is deliberately silent and retried by chatRunStream. A
      // transient history failure must not replace a real Run failure or the
      // user's current global history error.
      return false;
    }
  }

  function loadOlderHistory(sessionState, limit = HISTORY_OLDER_LIMIT) {
    if (destroyed || !sessionState?.agentId || !sessionState.hasOlderHistory)
      return Promise.resolve(false);
    const reads = readsFor(sessionState);
    if (!reads.older) {
      reads.older = readOlderHistory(sessionState, limit, reads).finally(() => {
        reads.older = null;
        if (reads.current()) sessionState.loadingOlderHistory = false;
      });
    }
    return reads.older;
  }

  async function readOlderHistory(sessionState, limit, reads) {
    const pageBefore = () =>
      sessionState.historyBefore ||
      (sessionState.messages ?? []).find(
        (message) => typeof message?.id === 'string' && message.id.length > 0,
      )?.id ||
      '';
    if (!pageBefore()) {
      sessionState.hasOlderHistory = false;
      return false;
    }
    sessionState.loadingOlderHistory = true;
    sessionState.olderHistoryError = '';
    while (sessionState.hasOlderHistory && pageBefore()) {
      const before = pageBefore();
      const generation = sessionState.historyGeneration;
      const isCurrentBoundary = () =>
        sessionState.hasOlderHistory &&
        pageBefore() === before &&
        sessionState.historyGeneration === generation;
      let history;
      try {
        history = await operations.loadChatHistory({
          agent_id: sessionState.agentId,
          session_id: sessionState.sessionId,
          limit,
          child_limit: 100,
          before,
        });
      } catch (error) {
        if (!reads.current()) return false;
        if (!isCurrentBoundary()) continue;
        sessionState.olderHistoryError = `${t('chat.historyOlderLoadError')} ${errorMessage(error)}`;
        return false;
      }
      if (!reads.current()) return false;
      // Appends leave this boundary valid. A replacement that moved it
      // needs a fresh page, without waiting for another scroll gesture.
      if (!isCurrentBoundary()) continue;
      prependHistory(sessionState, history?.messages ?? [], {
        items: history?.items,
        replaceRunIds: history?.replace_run_ids,
        runs: history?.runs,
        hasMore: history?.has_more === true,
        nextBefore: history?.next_before,
      });
      retainHistory(sessionState);
      return true;
    }
    return false;
  }

  function matchingGap(session, runId, { before, generation }) {
    if (!before || session.historyGeneration !== generation) return;
    const gap = findRunHistoryGap(session, runId);
    return gap?.before === before ? gap : undefined;
  }

  function runHistoryError(session, gap) {
    const failure = session?.runHistoryErrors?.[gap.run_id];
    return !destroyed &&
      failure &&
      failure.before === gap.before &&
      matchingGap(session, gap.run_id, failure)
      ? failure.message
      : '';
  }

  // The viewport, Retry and search all continue the same gap. Only the
  // current cursor can accept a page or display a failure.
  function loadRunHistory(sessionState, gap) {
    if (destroyed || !sessionState) return Promise.resolve(false);
    const runId = gap.run_id;
    const boundary = {
      before: gap.before,
      generation: sessionState.historyGeneration,
    };
    if (!matchingGap(sessionState, runId, boundary))
      return Promise.resolve(false);
    const reads = readsFor(sessionState);
    const pending = reads.runs.get(runId);
    if (
      pending?.before === boundary.before &&
      pending.generation === boundary.generation
    )
      return pending.result;
    delete sessionState.runHistoryErrors[runId];
    reads.runs.set(runId, boundary);
    const currentGap = () =>
      reads.current() &&
      reads.runs.get(runId) === boundary &&
      matchingGap(sessionState, runId, boundary);
    boundary.result = readRunHistory(
      sessionState,
      runId,
      boundary,
      currentGap,
    ).finally(() => {
      if (reads.runs.get(runId) === boundary) reads.runs.delete(runId);
    });
    return boundary.result;
  }

  async function readRunHistory(
    sessionState,
    runId,
    { before, generation },
    currentGap,
  ) {
    const fail = (message) => {
      sessionState.runHistoryErrors[runId] = {
        generation,
        before,
        message: message || t('chat.historyOlderLoadError'),
      };
      return false;
    };
    // An authoritative snapshot can settle a Tool outside the visible window
    // without moving its cursor. Retry that page against the new snapshot.
    // A text patch preserves the gap object and lets the original read finish.
    let attempts = 0;
    for (let gap = currentGap(); gap; gap = currentGap()) {
      if (++attempts > RUN_PAGE_ATTEMPTS) return fail();
      let page;
      try {
        page = await operations.loadTimelineChildren({
          agent_id: sessionState.agentId,
          session_id: sessionState.sessionId,
          run_id: runId,
          before,
          history_generation: generation,
          limit: 100,
        });
      } catch (error) {
        if (gap !== currentGap()) continue;
        return fail(errorMessage(error));
      }
      if (gap !== currentGap()) continue;
      if (!mergeRunChildPage(sessionState, page)) return fail();
      retainHistory(sessionState);
      return true;
    }
    return false;
  }

  return {
    prepareLinkedHistory,
    invalidatePreparedHistory,
    loadHistoryForSession,
    reconcileRunSession,
    loadOlderHistory,
    loadRunHistory,
    runHistoryError,
    retireReads,
    syncDisplayedHistoryLoad,
    destroy() {
      destroyed = true;
      for (const session of Object.values(chatState.sessions))
        if (sessionReads.has(session)) retireReads(session);
      preparedHistory = null;
      historyCache.clear();
      displayedHistoryRequest = null;
      chatState.loadingHistory = false;
    },
  };
}
