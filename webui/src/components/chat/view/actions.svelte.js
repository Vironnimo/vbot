import { getContext, onDestroy, onMount } from 'svelte';
import {
  isRunActive,
  visibleTimelineItemsForRender,
  selectAgent,
} from '../../../lib/chatState.js';
import { t } from '$lib/i18n.js';
import { getAppChats } from '$lib/appChats.svelte.js';
import { qualifyAgentAddress } from '$lib/agentAddress.js';
import { getDraft, setDraft } from '$lib/composerMemory.js';
import { sessionKey } from '$lib/chatState/sessionState.js';
import { containsPotentialApiKey } from '$lib/secretDetection.js';
import { pendingUserRow } from '$lib/chatState/pendingMessages.js';
import { commandOutcome } from '$lib/chatState/controller.js';
import {
  conversationTimelineRows,
  visibleRunChildren,
} from '$lib/chatTimelinePresentation.js';

function commandReplyAnchor(session, presentation) {
  // Use the underlying Run even when its only child, a Compaction
  // separator, currently renders as a standalone divider.
  const tail = session?.timelineItems?.at(-1);
  if (
    presentation !== 'conversation' &&
    tail?.type === 'assistant_run' &&
    tail.status === 'running'
  ) {
    const children = visibleRunChildren(tail);
    const child = children.at(-1);
    return {
      anchorId: tail.id,
      anchorChildId: child?.id ?? null,
      provisional: child?.streaming
        ? {
            timestamp: child.timestamp,
            previousId: children.findLast((row) => !row.streaming)?.id ?? null,
          }
        : null,
    };
  }
  const items = visibleTimelineItemsForRender(session);
  // In a conversation embed the temporary activity line retires once
  // the answer arrives. Anchor to the last actual message instead.
  const anchor =
    presentation === 'conversation'
      ? conversationTimelineRows(items).findLast(
          (row) => row.type !== 'run_status' || row.status !== 'running',
        )
      : items.at(-1);
  return { anchorId: anchor?.id ?? null };
}

export function createChatViewActions(context) {
  const appChats = getAppChats();
  const getPopupOrigin = getContext('chatPopupOrigin');
  // Chat-local bottom toast for transient command replies and lifecycle notices.
  // Operation errors stay beside the composer until their owner clears them.
  let chatToast = $state('');

  // Non-persisted `output: "transient"` command cards (/status, /help) rendered
  // in the chat stream. Kept in a dedicated array so incoming run events never
  // clear them; only a displayed-session change (or reload) empties them. Each
  // card carries the id of the timeline item it followed at creation, so the
  // timeline anchors it in place instead of restacking all cards at the bottom.
  let transientCards = $state([]);

  let displayedSessionGeneration = $state(0);

  let generationSessionKey = '';
  let historyGeneration = '';

  let destroyed = false;

  let transientCardSeq = 0;

  let submittedTurnScrollKey = $state(0);
  let sending = $state.raw(null);

  // Cover preparation and admission, even before a first send has a Session.
  // A busy Session uses the editable Queue until the user chooses Steer.
  function previewMessage(content) {
    const session = context.target.activeSessionState;
    if (!content || isRunActive(session)) return null;
    const text =
      typeof content === 'string'
        ? content
        : (content.find((block) => block.type === 'text')?.text ?? '');
    // A Command may not be a message at all. Leave Secret capture and
    // masking to the server and never show their unprocessed input.
    if (text.trimStart().startsWith('/') || containsPotentialApiKey(text))
      return null;
    const item = pendingUserRow('pending-send', content);
    sending = {
      item,
      key: context.target.displayedSessionKey(),
      epoch: session?.generationEpoch,
      previousRunId: session?.currentRun?.runId,
    };
    submittedTurnScrollKey += 1;
    return {
      item,
      finish() {
        if (sending?.item === item) sending = null;
      },
    };
  }

  // Bottom command toast auto-dismiss. Kept as a single constant so the
  // dwell time can be tuned in one place.
  const CHAT_TOAST_TIMEOUT_MS = 5000;

  let chatToastTimeoutId = null;

  onDestroy(() => {
    destroyed = true;
    if (chatToastTimeoutId !== null) {
      clearTimeout(chatToastTimeoutId);
      chatToastTimeoutId = null;
    }
  });

  const updateDisplayedSessionGeneration = () => {
    const key = context.target.displayedSessionKey();
    const generation =
      context.target.activeSessionState?.historyGeneration ?? '';
    if (
      key !== generationSessionKey ||
      (historyGeneration && historyGeneration !== generation)
    ) {
      generationSessionKey = key;
      displayedSessionGeneration += 1;
      transientCards = [];
    }
    historyGeneration = generation;
  };

  // An Identity Agent rename keeps the displayed Session under a new key: it
  // keeps its transient cards and presentation generation.
  const renameAgent = (rename) => {
    generationSessionKey = rename.key(generationSessionKey);
    if (sending) sending = { ...sending, key: rename.key(sending.key) };
  };

  // Capture synchronously too: a navigation can change the displayed key
  // before Svelte flushes its effects. Leaving and re-entering the same
  // Session retires older presentation.
  const captureDisplayedSession = (
    sessionKey = context.target.displayedSessionKey(),
  ) => {
    updateDisplayedSessionGeneration();
    return { sessionKey, generation: displayedSessionGeneration };
  };

  const isDisplayedSessionCurrent = (presentation) => {
    return (
      !destroyed &&
      presentation.sessionKey &&
      context.target.displayedSessionKey() === presentation.sessionKey &&
      displayedSessionGeneration === presentation.generation
    );
  };

  // A History reload keeps the cards unless the Session itself changed.
  $effect(updateDisplayedSessionGeneration);

  // A retry can reuse a discarded draft's id. The first delta's timestamp
  // survives live finalization, but History uses the saved Message's time.
  // Once the child settles or disappears, keep that decision through reloads.
  $effect.pre(() => {
    for (const card of transientCards) {
      if (!card.provisional) continue;
      const run = context.target.activeSessionState?.timelineItems.findLast(
        (row) => row.id === card.anchorId,
      );
      if (!run) continue;
      const child = run.items.findLast((row) => row.id === card.anchorChildId);
      if (
        !child ||
        (run.source !== 'history' &&
          child.timestamp !== card.provisional.timestamp)
      )
        card.anchorChildId = card.provisional.previousId;
      else if (child.streaming) continue;
      card.provisional = null;
    }
  });

  const showChatToast = (message) => {
    if (chatToastTimeoutId !== null) {
      clearTimeout(chatToastTimeoutId);
      chatToastTimeoutId = null;
    }

    chatToast = typeof message === 'string' ? message : '';

    if (!chatToast) {
      return;
    }

    chatToastTimeoutId = setTimeout(() => {
      chatToast = '';
      chatToastTimeoutId = null;
    }, CHAT_TOAST_TIMEOUT_MS);
  };
  onMount(() => {
    const popup = getPopupOrigin?.();
    if (popup?.notice) showChatToast(popup.notice);
    // The first input of a popup draft is already admitted before the
    // canonical Chat mounts. Runs appear in its timeline; command replies
    // use the same transient cards and navigation as subsequent inputs.
    if (popup?.launch?.firstCommand && context.boundSession) {
      const outcome = commandOutcome(
        popup.launch.firstCommand,
        context.boundSession.agentAddress,
      );
      popup.launch.firstCommand = null;
      void presentSendOutcome(
        outcome,
        context.target.activeAgent,
        context.target.activeSessionState,
        () => {},
      );
    }
  });

  const clearSessionActionError = (
    sessionState = context.target.activeSessionState,
  ) => {
    context.chatState.actionError = '';
    if (sessionState) {
      sessionState.actionError = '';
    }
  };

  const setSessionActionError = (
    message,
    sessionState = context.target.activeSessionState,
  ) => {
    if (sessionState) {
      sessionState.actionError = message;
      return;
    }
    context.chatState.actionError = message;
  };

  const appendTransientCard = (text, sessionState) => {
    const body = typeof text === 'string' ? text : '';
    if (!body) {
      return;
    }
    // Anchor the card to the timeline item present when the command ran, so it
    // stays at that position (like a chat message) instead of being pushed to
    // the bottom by later messages. `null` anchors a card created on an empty
    // timeline to the top. `createdAt` is the fallback anchor: when a history
    // reload replaces the anchor item's live id, the card keeps its
    // chronological position by creation time instead of sinking to the end.
    transientCardSeq += 1;
    transientCards = [
      ...transientCards,
      {
        id: `transient-${transientCardSeq}`,
        text: body,
        ...commandReplyAnchor(sessionState, context.presentation),
        createdAt: Date.now(),
      },
    ];
  };

  const handleTranscriptionError = (message) => {
    setSessionActionError(message);
  };

  const isSent = (outcome) =>
    outcome.kind !== 'failed' &&
    outcome.kind !== 'ignored' &&
    !outcome.questionDraft;

  const sendStream = async (agent, sessionState, content, options = {}) => {
    const presentation = captureDisplayedSession(sessionState?.key ?? '');
    const focusAfterSend = context.layout.captureComposerFocus({
      includeMobile: true,
    });
    const outcome = await context.chatController.sendMessage(
      sessionState,
      content,
      options,
    );
    if (outcome.kind === 'failed') throw new Error(outcome.error);
    if (outcome.appliedModel !== undefined) {
      context.sessionSettings.modelCommandApplied({
        agentAddress: sessionState.agentId,
        sessionKey: sessionState.key,
        model: outcome.appliedModel,
      });
    }
    if (isDisplayedSessionCurrent(presentation)) {
      return presentSendOutcome(outcome, agent, sessionState, focusAfterSend);
    }
    return isSent(outcome);
  };

  // The first send from a draft creates its Session, which then shows in the
  // draft's place and starts with the draft's Project and overrides. The
  // Composer continues in that Session (`draftKey`); a command that needed no
  // Session leaves the draft displayed.
  const sendDraft = async (agent, draft, content, options = {}) => {
    const presentation = captureDisplayedSession(draft.key);
    const focusAfterSend = context.layout.captureComposerFocus({
      includeMobile: true,
    });
    const outcome = await context.chatController.sendToNewSession(
      draft,
      content,
      options,
    );
    if (outcome.kind === 'failed') throw new Error(outcome.error);
    const sessionState = outcome.sessionState ?? null;
    if (sessionState) {
      context.sessionSettings.draftSent(draft, sessionState);
    }
    if (outcome.appliedModel !== undefined) {
      context.sessionSettings.modelCommandApplied({
        agentAddress: draft.agentAddress,
        model: outcome.appliedModel,
        draft: sessionState ? null : draft,
        sessionKey: sessionState?.key ?? '',
      });
    }
    const shown = sessionState
      ? context.target.isDisplayedSession(
          sessionState.agentId,
          sessionState.sessionId,
        )
      : isDisplayedSessionCurrent(presentation);
    const sent = shown
      ? await presentSendOutcome(outcome, agent, sessionState, focusAfterSend)
      : isSent(outcome);
    if (!sent) {
      return false;
    }
    return sessionState ? { draftKey: sessionState.key } : true;
  };

  const presentSendOutcome = async (
    outcome,
    agent,
    sessionState,
    focusAfterSend,
  ) => {
    // Session-changing commands may succeed, but the embedding site owns
    // which conversation is displayed. Its address never follows a command.
    if (
      context.boundSession &&
      ['move', 'switch', 'draft'].includes(outcome.kind)
    ) {
      showChatToast(outcome.reply);
      return true;
    }
    if (outcome.kind === 'move') {
      await context.navigation.moveSessionToAgent(outcome.move);
      focusAfterSend();
    } else if (outcome.kind === 'switch') {
      const targetAgentId = outcome.sessionSwitch.targetAgentId || agent.id;
      if (targetAgentId !== context.chatState.selectedAgentId) {
        selectAgent(context.chatState, targetAgentId);
        context.onAgentSelected?.(targetAgentId);
      }
      await context.navigation.switchToCurrentSession(
        targetAgentId,
        outcome.sessionSwitch.sessionId,
      );
      focusAfterSend();
    } else if (outcome.kind === 'draft') {
      if (context.navigation.showAgentDraft(outcome.agentAddress)) {
        focusAfterSend();
      } else {
        showChatToast(outcome.reply);
      }
    } else if (outcome.kind === 'side_chat') {
      if (!context.active || !appChats) return isSent(outcome);
      const { address, draft, sourceGenerationId, questionDraft, reply } =
        outcome;
      const open = draft ? appChats.openSideDraft : appChats.openSession;
      open(
        {
          address,
          ...(draft ? { sourceGenerationId } : {}),
          title: t('appChat.sideTitle'),
          notice: reply,
          presentation: 'conversation',
          includeInherited: false,
        },
        getPopupOrigin?.().instance,
      );
      if (questionDraft) {
        const key = sessionKey(
          qualifyAgentAddress(address.agent_id, address.project_id),
          address.session_id,
        );
        if (!getDraft(key)) setDraft(key, questionDraft);
        // Keep the source input when the target already has a different draft
        // or composer memory excludes this text (e.g. a potential API key).
        return getDraft(key) === questionDraft;
      }
    } else if (outcome.kind === 'extension_page') {
      window.dispatchEvent(
        new CustomEvent('vbot-extension-page', { detail: outcome.navigation }),
      );
    } else if (outcome.kind === 'transient') {
      appendTransientCard(outcome.reply, sessionState);
    } else if (outcome.kind === 'toast') {
      showChatToast(outcome.reply);
    } else if (outcome.kind === 'started' && !sending) {
      submittedTurnScrollKey += 1;
    }
    return isSent(outcome);
  };

  async function sendActionCommand(agent, sessionState, command) {
    const epoch = sessionState.generationEpoch;
    try {
      await sendStream(agent, sessionState, command);
    } catch (error) {
      if (sessionState.generationEpoch === epoch)
        setSessionActionError(error.message, sessionState);
    }
  }

  // The goal bar's buttons send `/goal pause|resume|clear` like typed commands.
  const handleGoalCommand = async (argument) => {
    const agent = context.target.activeAgent;
    const sessionState = context.target.activeSessionState;
    if (agent && sessionState) {
      await sendActionCommand(agent, sessionState, `/goal ${argument}`);
    }
  };

  // The context card's Compaction action. An active Run takes the request at
  // its next safe step; otherwise the server-owned manual `/compact` command
  // starts its own Run through the ordinary send path (no local state).
  const handleCompactContext = async () => {
    const agent = context.target.activeAgent;
    const sessionState = context.target.activeSessionState;
    if (!agent || !sessionState) {
      return;
    }
    if (isRunActive(sessionState)) {
      await context.chatController.controlRun(sessionState, 'compact');
      return;
    }
    if (sessionState.compactionSubmitting) return;
    const { key, historyGeneration, generationEpoch } = sessionState;
    sessionState.compactionSubmitting = true;
    try {
      if (
        context.sessionSettings.hasPending(key) &&
        !(await context.sessionSettings.flush(key))
      )
        return;
      // Autosave can outlive the Session that showed the context card.
      if (
        context.chatState.sessions[sessionState.key] !== sessionState ||
        sessionState.historyGeneration !== historyGeneration
      )
        return;
      await sendActionCommand(agent, sessionState, '/compact');
    } finally {
      if (sessionState.generationEpoch === generationEpoch)
        sessionState.compactionSubmitting = false;
    }
  };

  const isCompactionSubmitting = (sessionState) =>
    Boolean(
      sessionState?.pendingRunControls?.compact ||
      sessionState?.compactionSubmitting,
    );

  function messageEditingDisabledReason(session) {
    if (session?.ownedInput) return t('chat.editUnavailableOwned');
    if (
      session === context.target.activeSessionState &&
      context.chatState.loadingHistory
    )
      return t('chat.editUnavailableLoading');
    if (isRunActive(session)) return t('chat.editUnavailableRunning');
    if (session?.queue?.length) return t('chat.editUnavailableQueued');
    return '';
  }

  const handleEditMessage = async (messageId, content) => {
    const sessionState = context.target.activeSessionState;
    if (!sessionState) return false;
    const generation = sessionState.historyGeneration;
    const presentation = captureDisplayedSession(sessionState.key);
    if (
      context.sessionSettings.hasPending(sessionState.key) &&
      !(await context.sessionSettings.flush(sessionState.key))
    )
      return false;
    // While a settings write was in flight, this address may have been
    // replaced or a Run may have started in another tab.
    if (
      context.chatState.sessions[sessionState.key] !== sessionState ||
      (generation && generation !== sessionState.historyGeneration) ||
      messageEditingDisabledReason(sessionState)
    )
      return false;
    const outcome = await context.chatController.editMessage(
      sessionState,
      messageId,
      content,
    );
    if (isDisplayedSessionCurrent(presentation) && outcome.kind === 'started') {
      submittedTurnScrollKey += 1;
    }
    return outcome.kind === 'started' || outcome.kind === 'accepted';
  };

  const handleCancelRun = async () => {
    await context.chatController.cancelActiveRun(
      context.target.activeSessionState,
    );
  };

  // Stop all reports its outcome only while its Session is still displayed.
  const handleStopAll = async () => {
    const presentation = captureDisplayedSession();
    const outcome = await context.chatController.stopAll(
      context.target.activeSessionState,
    );
    if (
      outcome?.kind === 'stopped' &&
      isDisplayedSessionCurrent(presentation)
    ) {
      showChatToast(
        outcome.stopped > 0 ? t('chat.stopAllDone') : t('chat.stopAllNothing'),
      );
    }
  };

  // Per-tool-call cancel: cancel the bash without aborting the owning run.
  const handleCancelToolCall = async ({ runId, toolCallId } = {}) => {
    const agent = context.target.activeAgent;
    await context.chatController.cancelTool({
      sessionState: context.target.activeSessionState,
      agentId: agent?.id ?? '',
      runId,
      toolCallId,
    });
  };

  const handleCancelSubAgent = async ({ tool, target, subAgentId } = {}) => {
    await context.chatController.cancelSubAgent({
      tool,
      target,
      subAgentId,
      sessionState: context.target.activeSessionState,
      projectId: context.target.displayedSessionProjectId(),
    });
  };

  const handleStopSubAgentWork = async ({ tool, target, subAgentId } = {}) => {
    await context.chatController.stopSubAgentWork({
      tool,
      target,
      subAgentId,
      sessionState: context.target.activeSessionState,
      projectId: context.target.displayedSessionProjectId(),
    });
  };

  const handleSubAgentWorkWanted = ({ tool, target, subAgentId } = {}) => {
    void context.chatController.loadSubAgentWork({
      tool,
      target,
      subAgentId,
      projectId: context.target.displayedSessionProjectId(),
    });
  };

  const handleStopBackgroundCommand = async ({ commandId } = {}) => {
    await context.chatController.stopCommand({
      sessionState: context.target.activeSessionState,
      commandId,
    });
  };

  // The Activity panel's output view reads the displayed Session's command.
  const loadCommandOutput = (commandId) =>
    context.chatController.loadCommandOutput({
      sessionState: context.target.activeSessionState,
      commandId,
    });

  const handleSteerQueuedMessage = async (queuedMessageId) => {
    const sessionState = context.target.activeSessionState;
    submittedTurnScrollKey += 1;
    return await context.chatController.steerQueued(
      sessionState,
      queuedMessageId,
    );
  };

  const handleRemoveQueuedMessage = async (queuedMessageId) => {
    const sessionState = context.target.activeSessionState;
    return await context.chatController.removeQueued(
      sessionState,
      queuedMessageId,
    );
  };

  const handleEditQueuedMessage = async (
    queuedMessageId,
    newContent,
    expectedContent,
  ) => {
    const sessionState = context.target.activeSessionState;
    if (!sessionState) {
      return false;
    }
    return await context.chatController.updateQueued(
      sessionState,
      queuedMessageId,
      newContent,
      expectedContent,
    );
  };

  const loadCurrentHistory = () => {
    context.chatState.actionError = '';
    return context.chatController.loadCurrentHistory();
  };

  // Load a session's history by its outside agent spelling (bare id for an
  // identity session, `agent@project` for a project-agent session) — one path
  // for both worlds, since `chat.history` parses the address (trap 2).
  //
  // Stale-response discipline: the displayed session can change while
  // `chat.history` is in flight (rapid switching, fast Back/Forward). After
  // every await, per-session state may always be written (each response lands
  // in its own session state), but global UI state (`context.chatState.loadingHistory`,
  // `context.chatState.historyError`) and the SSE stream attach belong to the DISPLAYED session
  // only — a stale response must not re-open a subscription the newer
  // navigation just closed, unlock the composer early, or banner-error a
  // healthy session.
  const loadHistoryForSession = (agentId, sessionId) => {
    context.chatState.actionError = '';
    return context.chatController.loadHistoryForSession(agentId, sessionId);
  };

  const loadOlderHistory = () =>
    context.chatController.loadOlderHistory(context.target.activeSessionState);

  return {
    captureDisplayedSession,
    isDisplayedSessionCurrent,
    loadCurrentHistory,
    loadHistoryForSession,
    loadOlderHistory,
    renameAgent,
    get chatToast() {
      return chatToast;
    },
    get transientCards() {
      return transientCards;
    },
    previewMessage,
    get sending() {
      return sending?.key === context.target.displayedSessionKey() &&
        sending?.epoch === context.target.activeSessionState?.generationEpoch
        ? sending
        : null;
    },
    get submittedTurnScrollKey() {
      return submittedTurnScrollKey;
    },
    get showChatToast() {
      return showChatToast;
    },
    get clearSessionActionError() {
      return clearSessionActionError;
    },
    get setSessionActionError() {
      return setSessionActionError;
    },
    get handleTranscriptionError() {
      return handleTranscriptionError;
    },
    get sendStream() {
      return sendStream;
    },
    get sendDraft() {
      return sendDraft;
    },
    get handleEditMessage() {
      return handleEditMessage;
    },
    get messageEditingDisabledReason() {
      return messageEditingDisabledReason(context.target.activeSessionState);
    },
    get handleCompactContext() {
      return handleCompactContext;
    },
    get handleGoalCommand() {
      return handleGoalCommand;
    },
    get isCompactionSubmitting() {
      return isCompactionSubmitting;
    },
    get handleCancelRun() {
      return handleCancelRun;
    },
    get handleStopAll() {
      return handleStopAll;
    },
    get handleCancelToolCall() {
      return handleCancelToolCall;
    },
    get handleCancelSubAgent() {
      return handleCancelSubAgent;
    },
    get handleStopSubAgentWork() {
      return handleStopSubAgentWork;
    },
    get handleSubAgentWorkWanted() {
      return handleSubAgentWorkWanted;
    },
    get handleStopBackgroundCommand() {
      return handleStopBackgroundCommand;
    },
    get loadCommandOutput() {
      return loadCommandOutput;
    },
    get handleSteerQueuedMessage() {
      return handleSteerQueuedMessage;
    },
    get handleRemoveQueuedMessage() {
      return handleRemoveQueuedMessage;
    },
    get handleEditQueuedMessage() {
      return handleEditQueuedMessage;
    },
  };
}
