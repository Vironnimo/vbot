import { reconcilePreviews } from './pendingMessages.js';
import { t } from '../i18n.js';
import { sshSetupError } from '../sshSetup.js';
import { markWidgetStatesSent } from '../widgetStates.svelte.js';
import { createSessionSearch } from './sessionSearch.svelte.js';
import { createChatHistory } from './historyLoading.js';
import { createChatQueue } from './queue.js';
import { createChatActivity } from './activity.js';
import { createChatChildTasks } from './childTasks.js';
import { createChatReflections } from './reflections.js';
import { createChatWork } from './work.js';
import { formatAgentAddress } from '../agentAddress.js';
import {
  setAgents,
  selectAgent,
  selectedAgent,
  sessionKey,
  sessionGenerationKey,
  beginSessionAction,
  ensureSessionState,
  isRunActive,
  renameAgentInState,
  isRecord,
} from './sessionState.js';
import { truncateSessionForEdit } from './history.js';
import { isReleasedRun, startRun } from './runEvents.js';
import { takeSessionInvalidations } from '../sessionInvalidation.js';
import { createChatSubmissions, namesKnownCommand } from './submissions.js';
import { submitNewSession, sessionInputParams } from './send.js';
import { commandOutcome } from './outcomes.js';

// Quick Chat, App Chat and view actions share these parts of submission.
export { submitNewSession, sessionInputParams, commandOutcome };

// Own Chat's asynchronous lifecycle end-to-end. ChatView supplies only the few
// navigation/display facts the controller cannot derive from Chat state; RPC
// sequencing, durable-history reconciliation, Queue updates, run transitions,
// error state, reconnects, and subscription cleanup stay behind this boundary.
export function createChatController({
  chatState,
  runStream,
  operations,
  submitChat = createChatSubmissions((params) =>
    operations.startChatRun(params),
  ),
  // The App's Run event feed (`runEventFeed.svelte.js`); without one this
  // owner applies no Run server events.
  runEvents = null,
  isDisplayedSession = () => false,
  shouldLoadCurrentHistory = () => true,
  onAgentsChanged = () => {},
  preserveSessionSelection = false,
  onAgentSelected = () => {},
  onSessionCreated = () => {},
  onRestartQueueDiscarded = () => {},
  submissionScope = '',
}) {
  let handledConnectionSnapshot = null;
  let commandsLoadVersion = 0;
  let agentsLoadVersion = 0;
  let initialHistoryPending = false;
  if (!operations || typeof operations !== 'object')
    throw new TypeError('Chat operations are required');

  // Feed positions: the newest one this owner applied, and the newest one a
  // hidden owner scanned for its displayed Session's Run starts. Those starts
  // apply early, at the positions in `earlyRunStarts`.
  let runEventCursor = 0;
  let runStartCursor = 0;
  const earlyRunStarts = new Set();

  const childTasks = createChatChildTasks({
    chatState,
    operations,
    errorMessage,
  });
  const {
    applyCommandStatuses,
    applySubAgentStatusUpdates,
    cancelSubAgent,
    loadCommandOutput,
    loadSubAgentWork,
    reconcileSubAgentRows,
    reconcileSubAgentTree,
    stopCommand,
    stopSubAgentWork,
  } = childTasks;
  const work = createChatWork({ operations, chatState, reconcileSubAgentTree });
  const activity = createChatActivity({
    chatState,
    operations,
    errorMessage,
    retainsTerminalRunEvent: (runId, session) =>
      runEvents?.retainsTerminal(runId, session) === true,
    applyDeferredRunEvents: () => applyRunEvents(),
  });
  const reflections = createChatReflections({
    operations,
    isDisplayedSession,
    errorMessage,
  });
  const { markSessionCompletionRead, refreshAgentActivity, syncAgentActivity } =
    activity;
  const queue = createChatQueue({
    chatState,
    operations,
    isDisplayedSession,
    refreshSessionHistory: (agentId, sessionId) =>
      loadHistoryForSession(agentId, sessionId, { background: true }),
    errorMessage,
    onRestartQueueDiscarded,
  });
  const {
    refreshSessionQueue,
    syncSessionQueue,
    steerQueued,
    removeQueued,
    updateQueued,
    applyQueueInvalidation,
  } = queue;
  const history = createChatHistory({
    chatState,
    runStream,
    operations,
    isDisplayedSession,
    reflections,
    syncSessionQueue,
    errorMessage,
  });
  const {
    loadHistoryForSession,
    reconcileRunSession,
    loadOlderHistory,
    loadRunHistory,
    syncDisplayedHistoryLoad,
  } = history;
  const search = createSessionSearch({ operations, history, errorMessage });
  let lastHistoryInvalidationId = null;

  // Apply App's Session invalidation window: activity first, then the History
  // of a displayed Session that gained records outside any Run (a goal row),
  // which no Run event delivers.
  function applySessionInvalidations(entries) {
    activity.applySessionInvalidations(entries);
    const { targets, lastId, overflowed } = takeSessionInvalidations(
      entries,
      lastHistoryInvalidationId,
    );
    lastHistoryInvalidationId = lastId;
    const reread = new Set();
    if (overflowed) {
      history.invalidatePreparedHistory();
      for (const session of Object.values(chatState.sessions)) {
        if (isDisplayedSession(session.agentId, session.sessionId))
          reread.add(session);
      }
    }
    for (const target of targets) {
      history.invalidatePreparedHistory(target);
      if (!target.historyAppended) continue;
      const sessionState =
        chatState.sessions[sessionKey(target.agentAddress, target.sessionId)];
      if (
        sessionState &&
        isDisplayedSession(target.agentAddress, target.sessionId)
      )
        reread.add(sessionState);
    }
    for (const session of reread)
      void loadHistoryForSession(session.agentId, session.sessionId, {
        background: true,
      });
  }

  function errorMessage(error) {
    return typeof error?.message === 'string' && error.message
      ? error.message
      : String(error ?? '');
  }

  async function loadAgents({ preferredAgentId = '', silent = false } = {}) {
    // `silent` skips the loadingAgents flag so a background refresh (triggered
    // by resource_changed(kind="agents")) does not tear down the entire chat
    // view via the {#if loadingAgents} conditional, and skips the initial
    // history load that belongs to the mount path. A newer silent refresh
    // inherits that initial load if the mount request is still in flight.
    const requestVersion = ++agentsLoadVersion;
    if (!silent) {
      chatState.loadingAgents = true;
      initialHistoryPending = true;
    }
    chatState.agentsError = null;
    let selectedAgentId;
    try {
      const result = await operations.listAgents();
      if (requestVersion !== agentsLoadVersion) return false;
      const preferred = chatState.selectedAgentId || preferredAgentId;
      if (preferred) {
        selectAgent(chatState, preferred);
      }
      selectedAgentId = setAgents(chatState, result.agents, {
        preserveSessionSelection,
        incomplete: result.complete === false,
      });
      onAgentsChanged(result.agents);
      if (selectedAgentId) {
        onAgentSelected(selectedAgentId);
      }
    } catch (error) {
      if (requestVersion !== agentsLoadVersion) return false;
      chatState.agentsError = errorMessage(error);
      return false;
    } finally {
      if (requestVersion === agentsLoadVersion) {
        chatState.loadingAgents = false;
      }
    }
    const loadInitialHistory = initialHistoryPending;
    initialHistoryPending = Boolean(
      chatState.agentsIncomplete &&
      selectedAgentId &&
      !selectedAgent(chatState),
    );
    if (selectedAgentId && loadInitialHistory && shouldLoadCurrentHistory()) {
      await loadCurrentHistory();
    }
    return true;
  }

  // An Identity Agent was renamed: its Sessions keep their ids and History
  // under the new address. Their Run streams close (a rename admits no
  // active Run); requests still in flight for the old address are superseded.
  function renameAgent(oldAgentId, newAgentId, replayActiveRuns, area) {
    if (!oldAgentId || !newAgentId || oldAgentId === newAgentId) {
      return;
    }
    // Deferred Run events still name the old address.
    applyRunEvents();
    const { rename, renamed } = renameAgentInState(
      chatState,
      oldAgentId,
      newAgentId,
      replayActiveRuns,
      area,
    );
    submitChat.renameAgent?.(rename);
    for (const [oldKey, newKey] of renamed) {
      runStream.closeSubscriptionFor(oldKey);
      history.retireReads(chatState.sessions[newKey]);
      queue.renameSession(oldKey, newKey);
      reflections.renameSession(chatState.sessions[newKey]);
    }
  }

  async function loadCurrentHistory() {
    syncDisplayedHistoryLoad();
    const agent = selectedAgent(chatState);
    if (!agent?.current_session_id) {
      return false;
    }
    return loadHistoryForSession(agent.id, agent.current_session_id);
  }

  function syncDisplayedSession(key) {
    syncDisplayedHistoryLoad();
    runStream.closeSubscriptionsExcept(key);
  }

  // A selection adopted without navigation still shows its current History.
  // While the mount's roster load is pending, that load reads the History
  // itself; a Chat mounted hidden has already finished it for another Agent.
  async function loadAdoptedSelectionHistory() {
    if (initialHistoryPending || !shouldLoadCurrentHistory()) {
      return false;
    }
    return loadCurrentHistory();
  }

  // A Session Compaction Policy saved from this window takes effect at once;
  // other windows reconcile it with their invalidated Session settings row.
  function applySessionCompactionPolicy(agentId, sessionId, policy) {
    const sessionState = chatState.sessions[sessionKey(agentId, sessionId)];
    if (sessionState && isRecord(policy)) {
      sessionState.compactionPolicy = policy;
    }
  }

  // The commands and Skills offered for `agentAddress`: in its Session
  // `sessionId`, or in the Project a new Session would work in
  // (`workingProjectId`, `null` for the Workspace; absent: the Agent's
  // default Project).
  async function loadCommands(
    agentAddress,
    { sessionId = '', workingProjectId } = {},
  ) {
    const requestVersion = ++commandsLoadVersion;
    chatState.commandsError = '';
    try {
      const params = agentAddress ? { agent_id: agentAddress } : {};
      if (agentAddress && sessionId) {
        params.session_id = sessionId;
      } else if (agentAddress && workingProjectId !== undefined) {
        params.working_project_id = workingProjectId;
      }
      const result = await operations.listChatCommands(params);
      if (requestVersion !== commandsLoadVersion) {
        return false;
      }
      chatState.availableSkills = result.items
        .filter(
          (item) => typeof item?.name === 'string' && item.name.length > 0,
        )
        .map((item) => ({
          name:
            item.type === 'command'
              ? normalizeBuiltInCommandName(item.name)
              : item.name,
          description: item.description ?? '',
          type: item.type,
          argument: item.argument,
          argument_hint: item.argument_hint ?? '',
          output: item.output,
          // False for a Skill a command of its name shadows: `/name` runs
          // the command, so the Skill is offered only under `$`.
          slash: item.slash !== false,
        }))
        .filter((item) => item.name.length > 0);
      return true;
    } catch (error) {
      if (requestVersion !== commandsLoadVersion) {
        return false;
      }
      chatState.commandsError = `${t('chat.skillsLoadError')} ${errorMessage(error)}`;
      chatState.availableSkills = [];
      return false;
    }
  }

  // Widget states ride only on a message to an existing Session, whose
  // widgets they come from; the server refuses them with a command, so a
  // send naming a known command carries none. An accepted message delivers
  // them, so they stop counting as changed; a command or a refused send
  // leaves them pending.
  async function sendMessage(sessionState, content, options = {}) {
    if (!sessionState) {
      return { kind: 'ignored' };
    }
    sessionState.actionError = '';
    const previousRunId = sessionState.currentRun?.runId;
    const expectedGenerationId =
      options.expectedGenerationId ?? sessionState.historyGeneration;
    const widgetStates =
      Array.isArray(options.widgetStates) &&
      !namesKnownCommand(content, chatState.availableSkills)
        ? options.widgetStates
        : [];
    try {
      const run = await submitChat(
        // An owned draft can continue in either the embed or Open in Chat.
        // The generation remains part of the exact request in both views.
        `${sessionState.ownedInput ? 'embed' : submissionScope}:${sessionState.key}`,
        sessionInputParams(
          sessionState.agentId,
          sessionState.sessionId,
          content,
          {
            ...options,
            expectedGenerationId,
            widgetStates,
          },
        ),
      );
      if (
        expectedGenerationId &&
        sessionState.historyGeneration &&
        sessionState.historyGeneration !== expectedGenerationId
      ) {
        // The request belongs to the former Session at this address.
        if (run?.session_moved === true) return admitSend(sessionState, run);
        return { kind: 'accepted', runId: run?.run_id ?? '' };
      }
      if (run?.command_handled) {
        return commandOutcome(run, sessionState.agentId);
      }
      markWidgetStatesSent(
        sessionGenerationKey(sessionState.key, expectedGenerationId),
        widgetStates,
      );
      return await admitSend(
        sessionState,
        run,
        previousRunId,
        options.pendingMessage,
      );
    } catch (error) {
      return {
        kind: 'failed',
        error: `${t('chat.sendError')} ${errorMessage(error)}`,
      };
    }
  }

  // The first send from a draft (an Agent shown without a Session) creates
  // its Session: `new_session` asks the server to create it, make it an
  // Identity Agent's current Session, and handle the message there. This is
  // the one place a draft becomes request parameters. The created Session is
  // announced through `onSessionCreated` before its Run attaches, so the view
  // can show it in the draft's place. A response without a Session id (a
  // command that needs no Session) leaves the draft in place.
  async function sendToNewSession(draft, content, options = {}) {
    const agentAddress = draft?.agentAddress ?? '';
    if (!agentAddress) {
      return { kind: 'ignored' };
    }
    chatState.actionError = '';
    try {
      const { response, sessionId, destination } = await submitNewSession(
        submitChat,
        submissionScope,
        draft,
        content,
        options,
      );
      if (response?.accepted === true && response.session_available === false) {
        return {
          kind: 'accepted',
          runId: response.run_id ?? '',
          sessionState: null,
        };
      }
      const sessionState = sessionId
        ? ensureSessionState(chatState, destination, sessionId)
        : null;
      if (sessionState && response?.session_moved !== true) {
        onSessionCreated(sessionState);
      }
      if (response?.command_handled) {
        if (sessionState && isDisplayedSession(agentAddress, sessionId)) {
          void loadHistoryForSession(agentAddress, sessionId);
        }
        return {
          ...commandOutcome(response, agentAddress, { navigation: false }),
          sessionState,
        };
      }
      if (!sessionState) {
        return { kind: 'failed', error: t('chat.sendError') };
      }
      return {
        ...(await admitSend(
          sessionState,
          response,
          undefined,
          options.pendingMessage,
        )),
        sessionState,
      };
    } catch (error) {
      return {
        kind: 'failed',
        error:
          (draft.sshDirectory && sshSetupError(error)) ||
          `${t('chat.sendError')} ${errorMessage(error)}`,
      };
    }
  }

  // Apply an accepted message to its Session: a queued item joins the Queue,
  // a started Run attaches while the Session is displayed.
  async function admitSend(sessionState, run, previousRunId, pendingMessage) {
    if (run?.accepted === true && !run.sse_url) {
      if (run.session_available !== false) {
        const moved = run.session_moved === true;
        await loadHistoryForSession(
          moved ? run.agent_id : sessionState.agentId,
          moved ? run.session_id : sessionState.sessionId,
        );
      }
      return { kind: 'accepted', runId: run.run_id ?? '' };
    }
    if (run?.queued === true) {
      // The item may already have run while its send response was in flight.
      // Read the current Queue; the admission response cannot establish membership.
      await syncSessionQueue(sessionState);
      return { kind: 'queued' };
    }
    return admitRun(sessionState, run, previousRunId, { pendingMessage });
  }

  async function admitRun(
    sessionState,
    run,
    previousRunId,
    { editMessageId, pendingMessage },
  ) {
    const outcome = { kind: 'started', runId: run.run_id ?? '' };
    // History may already have settled this Run and dropped its live events.
    // A delayed acknowledgement must not reopen it or trim the new History.
    if (
      sessionState.historyRuns[run.run_id]?.complete ||
      isReleasedRun(sessionState, run.run_id)
    )
      return outcome;
    const currentRunId = sessionState.currentRun?.runId;
    if (
      currentRunId &&
      currentRunId !== run.run_id &&
      currentRunId !== previousRunId
    ) {
      // Reconcile an edit's new lineage while keeping its successor's stream.
      if (editMessageId) await reconcileRunSession(sessionState, currentRunId);
      return outcome;
    }
    if (
      editMessageId &&
      truncateSessionForEdit(sessionState, editMessageId, run.run_id)
    )
      history.retireReads(sessionState);
    const current = startRun(sessionState, run);
    if (pendingMessage && current.status === 'running') {
      current.pendingMessage = pendingMessage;
      reconcilePreviews(sessionState);
    }
    if (isDisplayedSession(sessionState.agentId, sessionState.sessionId)) {
      runStream.subscribeToRun(sessionState, run.sse_url, {
        afterSequence: 0,
      });
    }
    return outcome;
  }

  // Continue the selected Run in place. No composer input, attachment or
  // pending ordinary-send receipt belongs to this request.
  async function retryRun(session, runId, generation) {
    if (
      !runId ||
      session.retryRunId !== runId ||
      !generation ||
      generation !== session.historyGeneration ||
      isRunActive(session) ||
      session.queue.length
    )
      return;
    const epoch = session.actionEpoch;
    const current = () =>
      session.historyGeneration === generation && session.actionEpoch === epoch;
    session.actionError = '';
    try {
      const run = await operations.retryChatRun({
        agent_id: session.agentId,
        session_id: session.sessionId,
        run_id: runId,
        expected_generation_id: generation,
      });
      if (current()) await admitSend(session, run, runId);
    } catch (error) {
      if (!current() || session.retryRunId !== runId) return;
      session.actionError = `${t('chat.retryRunError')} ${errorMessage(error)}`;
      // Another window may have started work, or admission may have
      // succeeded despite a lost response. Reconcile before offering it again.
      await loadHistoryForSession(session.agentId, session.sessionId, {
        background: true,
      });
    }
  }

  // Admission starts the Run. Only its persisted User event proves that an
  // updated History read will see the edit and its new paging boundary.
  // If that event beats admission, finish trimming the old tail first.
  const pendingEdits = new WeakMap();

  function refreshEditedHistory(session) {
    if (isDisplayedSession(session.agentId, session.sessionId)) {
      void loadHistoryForSession(session.agentId, session.sessionId, {
        background: true,
      });
    }
  }

  function editPersisted(payload) {
    const agent = formatAgentAddress(payload.agent_id, payload.project_id);
    const sessionId = payload.session_id;
    history.invalidatePreparedHistory({ agentAddress: agent, sessionId });
    const session = chatState.sessions[sessionKey(agent, sessionId)];
    if (!session || session.historyRuns[payload.run_id]?.complete) return;
    const pending = pendingEdits.get(session);
    if (pending?.current()) pending.persisted = true;
    else refreshEditedHistory(session);
  }

  async function editMessage(sessionState, messageId, content) {
    if (!sessionState || !messageId) {
      return { kind: 'ignored' };
    }
    // Accepting this edit retires controls on the replaced Run. Its own
    // persistence acknowledgement still belongs to the same Session,
    // even if its first snapshot identified the generation mid-request.
    sessionState.actionError = '';
    const generationEpoch = sessionState.generationEpoch;
    const current = () => generationEpoch === sessionState.generationEpoch;
    const previousRunId = sessionState.currentRun?.runId;
    const pending = { current, persisted: false };
    pendingEdits.set(sessionState, pending);
    try {
      const run = await operations.editChatMessage({
        agent_id: sessionState.agentId,
        session_id: sessionState.sessionId,
        message_id: messageId,
        content,
      });
      if (!current()) return { kind: 'accepted', runId: run.run_id ?? '' };
      return await admitRun(sessionState, run, previousRunId, {
        editMessageId: messageId,
      });
    } catch (error) {
      if (current())
        sessionState.actionError = `${t('chat.editError')} ${errorMessage(error)}`;
      return { kind: 'failed' };
    } finally {
      if (pendingEdits.get(sessionState) === pending)
        pendingEdits.delete(sessionState);
      if (pending.persisted && current()) refreshEditedHistory(sessionState);
    }
  }

  async function cancelActiveRun(sessionState) {
    const runId = sessionState?.currentRun?.runId;
    if (!runId || sessionState.cancellingRunIds.includes(runId)) {
      return;
    }
    const current = beginSessionAction(sessionState);
    sessionState.cancellingRunIds.push(runId);
    try {
      const run = await operations.cancelRun(runId, { reason: 'user' });
      if (!current()) return;
      runStream.mergeRunResponse(sessionState, run);
      await reconcileRunSession(sessionState, runId);
    } catch (error) {
      if (current() && sessionState.currentRun?.runId === runId)
        sessionState.actionError = `${t('chat.cancelError')} ${errorMessage(error)}`;
    } finally {
      if (current())
        sessionState.cancellingRunIds = sessionState.cancellingRunIds.filter(
          (pendingId) => pendingId !== runId,
        );
    }
  }

  // Stops everything the Session runs: its Run, background commands and
  // terminals, and every Sub-Agent below it. Each stopped Run ends through its
  // own live events; the outcome only reports how much was stopped.
  async function stopAll(sessionState) {
    if (!sessionState?.agentId || !sessionState?.sessionId) {
      return { kind: 'unavailable' };
    }
    const current = beginSessionAction(sessionState);
    if (sessionState.stoppingAll) {
      return { kind: 'pending' };
    }
    sessionState.stoppingAll = true;
    try {
      const result = await operations.stopAll(
        sessionState.agentId,
        sessionState.sessionId,
        { expectedGenerationId: sessionState.historyGeneration },
      );
      if (!current()) return { kind: 'unavailable' };
      const stopped = Number(result?.stopped);
      return {
        kind: 'stopped',
        stopped: Number.isFinite(stopped) && stopped > 0 ? stopped : 0,
      };
    } catch (error) {
      if (current())
        sessionState.actionError = `${t('chat.stopAllError')} ${errorMessage(error)}`;
      return { kind: 'failed' };
    } finally {
      if (current()) {
        sessionState.stoppingAll = false;
        work.refresh(sessionState);
      }
    }
  }

  async function controlRun(sessionState, action, { runId, toolCallId } = {}) {
    const currentRun = sessionState?.currentRun;
    const targetRunId = runId ?? currentRun?.runId;
    if (
      !currentRun ||
      currentRun.runId !== targetRunId ||
      currentRun.status !== 'running'
    )
      return;
    const pendingKey = toolCallId ?? action;
    const current = beginSessionAction(sessionState);
    sessionState.pendingRunControls ??= {};
    if (sessionState.pendingRunControls[pendingKey]) return;
    sessionState.pendingRunControls[pendingKey] = true;
    try {
      const run = await operations.controlRun({
        agentId: sessionState.agentId,
        sessionId: sessionState.sessionId,
        runId: targetRunId,
        action,
        toolCallId,
      });
      if (current()) runStream.mergeRunResponse(sessionState, run);
    } catch (error) {
      if (current())
        sessionState.actionError = `${t('chat.controlRunError')} ${errorMessage(error)}`;
    } finally {
      if (current()) delete sessionState.pendingRunControls[pendingKey];
    }
  }

  // The complete arguments and result of one Tool row, read in the History
  // generation the row was projected in.
  function loadToolCall(sessionState, { runId, toolId }) {
    return operations.loadToolCall({
      agent_id: sessionState.agentId,
      session_id: sessionState.sessionId,
      run_id: runId,
      tool_id: toolId,
      history_generation: sessionState.historyGeneration,
    });
  }

  async function cancelTool({
    sessionState,
    agentId = '',
    runId,
    toolCallId,
  } = {}) {
    if (!runId || !toolCallId) {
      return;
    }
    const current = beginSessionAction(sessionState);
    try {
      await operations.cancelToolCall({ agentId, runId, toolCallId });
    } catch (error) {
      if (sessionState && current()) {
        sessionState.actionError = `${t('chat.cancelError')} ${errorMessage(error)}`;
      }
    }
  }

  function applyConnectionSnapshot(snapshot) {
    if (!snapshot || snapshot === handledConnectionSnapshot) {
      return false;
    }
    // The socket may have resumed cleanly while the local feed overflowed.
    // The snapshot names active Runs, but cannot recover a whole missed turn.
    const missed = applyRunEvents({ recovering: true });
    handledConnectionSnapshot = snapshot;
    queue.applyConnectionSnapshot(snapshot);
    // A replay gap or a server restart may have lost the end of a background
    // command. Its live state starts over (App's map with it), and the
    // displayed Session reads its History on: the read reports every live
    // command, so a durable `running` it leaves out has ended. The other
    // Sessions read on when shown.
    const commandEndsMissed =
      snapshot.replay_status === 'gap' ||
      snapshot.replay_status === 'epoch_changed';
    if (commandEndsMissed || missed) history.invalidatePreparedHistory();
    if (commandEndsMissed) childTasks.forgetLearnedCommandStatuses();
    runStream.applyConnectionSnapshot(snapshot);
    if (missed) activity.refreshAllActivity();
    for (const sessionState of Object.values(chatState.sessions)) {
      if (!isDisplayedSession(sessionState.agentId, sessionState.sessionId)) {
        continue;
      }
      recoverDisplayedSession(
        sessionState,
        missed || commandEndsMissed || sessionState.ownedInput,
      );
    }
    return true;
  }

  function recoverDisplayedSession(session, refreshHistory) {
    if (refreshHistory) {
      // History reads the Queue too. A full page triggers its own
      // Reflection refresh once it has applied.
      const readsInFull = !session.historyAfter;
      void loadHistoryForSession(session.agentId, session.sessionId, {
        background: true,
      });
      if (readsInFull) return;
    }
    void reflections.refresh(session);
  }

  // Apply the App's new Run events. A shown Chat applies each as it arrives.
  // A hidden one (`deferred`) leaves them in the feed: the App carries the
  // Runs of every Session, Swarm participants included, and nothing shows
  // them meanwhile. It applies them when shown, or before a completion fact
  // or activity read that must follow them. Its displayed Session's Run
  // starts still apply at once, so that Session streams as when shown.
  function handleRunEvents({ deferred = false } = {}) {
    if (deferred) {
      applyDisplayedRunStarts();
    } else {
      applyRunEvents();
    }
  }

  function applyRunEvents({ recovering = false } = {}) {
    if (!runEvents || runEventCursor >= runEvents.end) {
      return false;
    }
    const { events, from, end, missed } = runEvents.read(runEventCursor);
    // Advance first: applying an event can lead back here.
    runEventCursor = end;
    runStartCursor = Math.max(runStartCursor, end);
    events.forEach((serverEvent, index) => {
      if (!earlyRunStarts.has(from + index)) {
        runStream.handleServerEvent(serverEvent);
        if (
          serverEvent?.payload?.history === 'replaced' &&
          serverEvent.payload.run_event_type === 'user_message_persisted'
        )
          editPersisted(serverEvent.payload);
      }
    });
    earlyRunStarts.clear();
    if (missed && !recovering) recoverRunEvents();
    return missed;
  }

  function applyDisplayedRunStarts() {
    const after = Math.max(runEventCursor, runStartCursor);
    if (!runEvents || after >= runEvents.end) {
      return;
    }
    const { events, from, end } = runEvents.read(after);
    runStartCursor = end;
    events.forEach((serverEvent, index) => {
      const payload = serverEvent?.payload;
      if (
        serverEvent?.type === 'run_started' &&
        isDisplayedSession(
          formatAgentAddress(payload?.agent_id, payload?.project_id),
          payload?.session_id,
        )
      ) {
        earlyRunStarts.add(from + index);
        runStream.handleServerEvent(serverEvent);
      }
    });
  }

  // Run events left the feed before this owner applied them. Start again
  // from current state, as after a reconnect: the feed's active Runs,
  // durable completion activity, held Queues and the displayed History.
  function recoverRunEvents() {
    history.invalidatePreparedHistory();
    runStream.applyConnectionSnapshot({ active_runs: runEvents.activeRuns });
    activity.refreshAllActivity();
    for (const sessionState of Object.values(chatState.sessions)) {
      if (isDisplayedSession(sessionState.agentId, sessionState.sessionId)) {
        recoverDisplayedSession(sessionState, true);
      } else void refreshSessionQueue(sessionState);
    }
  }

  // A Chat owner created after the app connected (split view's second area,
  // leaving onboarding, recovery remounts) starts from current server state:
  // the latest connection snapshot with the feed's live Run list. The events
  // already in the feed are reflected in that list and may have lost the
  // terminal events of Runs the snapshot named, so they are not replayed.
  function startFromServerState(connectionSnapshot) {
    if (!connectionSnapshot || !runEvents) {
      return false;
    }
    runEventCursor = runEvents.end;
    runStartCursor = runEventCursor;
    handledConnectionSnapshot = connectionSnapshot;
    // A new owner holds no Sessions yet, so the snapshot's Queue scopes have
    // nothing to reconcile; its Sessions load their Queues when opened.
    runStream.applyConnectionSnapshot({
      ...connectionSnapshot,
      active_runs: runEvents.activeRuns,
    });
    return true;
  }

  function destroy() {
    agentsLoadVersion += 1;
    initialHistoryPending = false;
    chatState.loadingAgents = false;
    runStream.closeSubscriptions();
    search.close();
    history.destroy();
    queue.destroy();
    childTasks.dispose();
    activity.dispose();
    work.destroy();
  }

  return {
    search,
    applyCommandStatuses,
    applyConnectionSnapshot,
    applyQueueInvalidation,
    applySessionCompactionPolicy,
    applySessionInvalidations,
    applySubAgentStatusUpdates,
    cancelActiveRun,
    cancelSubAgent,
    cancelTool,
    controlRun,
    destroy,
    editMessage,
    handleRunEvents,
    startFromServerState,
    listFiles: (agentAddress, target) =>
      operations.listFiles(agentAddress, target),
    getSession: (...args) => operations.getSession(...args),
    getSessionChangeStats: (...args) =>
      operations.getSessionChangeStats(...args),
    getSessionUsage: (...args) => operations.getSessionUsage(...args),
    getSubAgentTree: childTasks.getSubAgentTree,
    listSessions: (...args) => operations.listSessions(...args),
    loadAdoptedSelectionHistory,
    prepareLinkedHistory: history.prepareLinkedHistory,
    loadAgents,
    loadCommandOutput,
    loadCommands,
    loadCurrentHistory,
    syncDisplayedSession,
    loadHistoryForSession,
    loadOlderHistory,
    loadRunHistory,
    runHistoryError: history.runHistoryError,
    loadToolCall,
    loadReflectionChanges: reflections.loadChanges,
    loadSubAgentWork,
    loadProject: (projectId) => operations.showProject(projectId),
    markSessionCompletionRead,
    reconcileRunSession,
    reconcileSubAgentRows,
    reconcileSubAgentTree,
    refreshAgentActivity,
    refreshReflections: reflections.refresh,
    refreshSessionQueue,
    removeQueued,
    renameAgent,
    retryRun,
    steerQueued,
    sendMessage,
    setSessionAgentOverrides: (...args) =>
      operations.setSessionAgentOverrides(...args),
    setSessionFastMode: (...args) => operations.setSessionFastMode(...args),
    setSessionExecution: (...args) => operations.setSessionExecution(...args),
    sendToNewSession,
    stopAll,
    stopCommand,
    stopSubAgentWork,
    syncAgentActivity,
    syncSessionWork: work.sync,
    syncSessionQueue,
    undoReflection: reflections.undo,
    updateQueued,
  };
}

function normalizeBuiltInCommandName(value) {
  if (typeof value !== 'string') {
    return '';
  }
  return value.trim().replace(/^\/+/, '').toLowerCase();
}
