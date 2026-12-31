import { defaultChatOperations } from '$lib/api/chatOperations.js';
import { identityAgentRename } from '$lib/agentAddress.js';
import {
  createChatController,
  newestDisplayedCompletion,
  selectAgent,
  setAgents,
} from '$lib/chatState.js';
import { createChatRunStream } from '$lib/chatRunStream.js';
import { subscribeRunEvents } from '$lib/api.js';
import { t } from '$lib/i18n.js';
import { getContext, onMount, untrack } from 'svelte';

// Own this retained Chat area's roster, event inputs, stream and browser lifetime.
export function createChatViewLifecycle(context) {
  const {
    chatState,
    target,
    navigation,
    actions,
    sessionSettings,
    reportAgentSelected,
  } = context;
  let lastCommandsAddress = undefined;
  let lastSharedSelectedAgentId = '';
  let lastSharedAgents = null;
  let lastAgentsRefreshToken = null;

  $effect(() => {
    if (context.boundSession) return;
    const roster = context.sharedRoster;
    const rows = roster ? roster.agents : context.sharedAgents;
    if (roster) {
      chatState.agentsError = roster.agentsError;
      chatState.loadingAgents = !roster.agentsLoaded && !roster.agentsError;
      if (!roster.agentsLoaded) return;
    } else if (!rows.length) return;
    if (rows === lastSharedAgents) return;
    const first = lastSharedAgents === null;
    lastSharedAgents = rows;
    untrack(() => {
      if (first && roster && context.sharedSelectedAgentId) {
        selectAgent(chatState, context.sharedSelectedAgentId);
      }
      const previousAgentId = chatState.selectedAgentId;
      const wasUnlisted =
        chatState.agentsIncomplete &&
        previousAgentId &&
        !target.agentById(previousAgentId);
      const selectedAgentId = setAgents(chatState, rows, {
        preserveSessionSelection: context.preserveSessionSelection,
        incomplete: roster?.agentsIncomplete === true,
      });
      if (
        !first &&
        selectedAgentId !== previousAgentId &&
        !target.projectAgentActive &&
        !navigation.viewingSessionAgentId
      ) {
        // A roster fallback replaces the selected Identity Agent. A past
        // Session of the removed Agent must not follow the new owner.
        navigation.clearSessionOverride();
        void chatController.loadAdoptedSelectionHistory();
      }
      if (
        wasUnlisted &&
        selectedAgentId === previousAgentId &&
        target.agentById(selectedAgentId)
      ) {
        void chatController.loadAdoptedSelectionHistory();
      } else if (
        first &&
        roster &&
        !context.pendingSessionNavigation &&
        !context.preloadSession?.preload
      ) {
        void chatController.loadAdoptedSelectionHistory();
      }
    });
  });

  let initialSharedAgentSyncDone = false;
  $effect(() => {
    if (!context.active) {
      return;
    }
    const firstSync = !initialSharedAgentSyncDone;
    initialSharedAgentSyncDone = true;
    if (
      context.sharedSelectedAgentId &&
      context.sharedSelectedAgentId !== chatState.selectedAgentId &&
      chatState.agents.some(
        (agent) => agent.id === context.sharedSelectedAgentId,
      )
    ) {
      lastSharedSelectedAgentId = context.sharedSelectedAgentId;
      if (firstSync) {
        // Mount-time prop reconciliation, not user navigation: sync silently.
        // Routing this through handleSelectAgent would clear a just-restored
        // override and report a session navigation during a history restore —
        // the report then pushes a phantom entry over the restored one (the
        // mount-path echo hole). The controller still loads the adopted
        // Agent's current History when Chat was mounted hidden.
        selectAgent(chatState, context.sharedSelectedAgentId);
        void chatController.loadAdoptedSelectionHistory();
        return;
      }
      // Following the shared selection corrects Chat's place; the choice was
      // made (and recorded) where the Agent was selected.
      navigation.handleSelectAgent(context.sharedSelectedAgentId, {
        focusComposer: false,
        step: false,
      });
    }
  });

  // An Identity Agent was renamed (from any window or the CLI): this area
  // keeps showing the same Session, with its History, drafts and Session
  // settings, under the new id. A History read in flight for the old id is
  // superseded, so the shown Session is read again.
  function renameAgent(
    oldAgentId,
    newAgentId,
    replayActiveRuns,
    roster = lastSharedAgents,
  ) {
    if (!oldAgentId || !newAgentId || oldAgentId === newAgentId) {
      return;
    }
    const rename = identityAgentRename(
      oldAgentId,
      newAgentId,
      replayActiveRuns,
      roster,
    );
    const before = navigation.shownSession();
    const movesSelection = rename.movesSelection(
      lastSharedSelectedAgentId,
      before,
      chatState.agents,
    );
    chatController.renameAgent(oldAgentId, newAgentId, replayActiveRuns, {
      shown: before,
      roster,
    });
    navigation.renameAgent(rename);
    sessionSettings.renameAgent(rename);
    actions.renameAgent(rename);
    if (movesSelection) {
      lastSharedSelectedAgentId = newAgentId;
    }
    const shown = target.activeSessionState;
    if (shown?.agentId === newAgentId && before?.agentId === oldAgentId) {
      void actions.loadHistoryForSession(newAgentId, shown.sessionId);
    }
  }

  $effect(() => context.subscribeAgentRenames?.(renameAgent));

  // The controller owns reconnect deduplication and reconciliation; the View
  // only forwards the latest reactive input.
  $effect(() => {
    chatController.applyConnectionSnapshot(context.connectionSnapshot);
  });

  $effect(() => {
    if (context.boundSession || context.sharedRoster) return;
    if (lastAgentsRefreshToken === null) {
      lastAgentsRefreshToken = context.agentsRefreshToken;
      return;
    }
    if (context.agentsRefreshToken !== lastAgentsRefreshToken) {
      lastAgentsRefreshToken = context.agentsRefreshToken;
      loadAgents({
        preferredAgentId: context.sharedSelectedAgentId,
        silent: true,
      });
    }
  });

  // A shown Chat applies each Run event as it arrives. A hidden one wakes only
  // for Run starts; the controller applies the rest when it is shown again.
  $effect(() => {
    if (!context.runEvents) {
      return;
    }
    const deferred = !context.active;
    void (deferred ? context.runEvents.runStarts : context.runEvents.end);
    untrack(() => chatController.handleRunEvents({ deferred }));
  });

  $effect(() => {
    const statuses = context.commandStatuses;
    untrack(() => chatController.applyCommandStatuses(statuses));
  });

  // App's Session activity decides Agent activity and which unread results
  // count (only those of idle Sessions).
  $effect(() => {
    chatState.sessionActivity = context.sessionActivity;
  });

  $effect(() => {
    // The tree-wide work read should not compete with the first History.
    const sessionState =
      context.active && !target.openingHistory
        ? target.activeSessionState
        : null;
    void sessionState?.generationEpoch;
    void context.runEvents?.lifecycle;
    void context.commandStatuses;
    void context.queueInvalidation;
    void context.terminalsRefreshToken;
    void context.connectionSnapshot;
    void context.sessionsRefreshToken;
    void context.sessionInvalidations;
    untrack(() => chatController.syncSessionWork(sessionState));
  });

  let lastHello = null;
  let activityConnectionRevision = 0;
  let readBeforeHello = false;

  // Durable completion activity for the displayed Agent addresses. A reconnect
  // or a full Session refresh re-reads every address; an address joining the
  // set is read once. Scoped Session invalidations are applied separately.
  $effect(() => {
    if (context.boundSession) return;
    const hello = context.connectionSnapshot;
    if (hello && hello !== lastHello) {
      // The hello has no durable completion counters. If a fallback read
      // already ran, it can have missed events before this socket subscribed.
      if (lastHello || readBeforeHello) activityConnectionRevision += 1;
      lastHello = hello;
    }
    const roster = context.sharedRoster;
    const addresses = context.activity.pickerAgentAddresses;
    const refreshKey = `${context.sessionsRefreshToken}:${activityConnectionRevision}`;
    const sync = () => {
      if (!hello && addresses.length) readBeforeHello = true;
      chatController.syncAgentActivity(addresses, refreshKey);
    };
    if (
      addresses.length &&
      roster &&
      ((!hello && !readBeforeHello) ||
        (!roster.agentsLoaded && !roster.agentsError) ||
        roster.projectsSettled === false)
    ) {
      // Batch the initial rosters after the socket subscribes. A slow catalog
      // or unavailable socket must not withhold activity for known addresses.
      const timer = setTimeout(sync, 200);
      return () => clearTimeout(timer);
    }
    untrack(sync);
  });

  $effect(() => {
    const entries = context.sessionInvalidations;
    untrack(() => chatController.applySessionInvalidations(entries));
  });

  // A read acknowledgement tells every connected app, including the vBot tray,
  // that the user has seen the result, so only a page the user is looking at
  // (visible and focused) sends it. Attention is read live; regaining focus or
  // visibility bumps the revision so the displayed Session is checked again.
  let pageAttentionRevision = $state(0);
  const pageAttended = () =>
    document.visibilityState === 'visible' && document.hasFocus();

  $effect(() => {
    void pageAttentionRevision;
    const sessionState = target.activeSessionState;
    const through = newestDisplayedCompletion(sessionState);
    if (
      !context.active ||
      !through ||
      sessionState.markReadFailedRunId === through ||
      !target.isDisplayedSession(
        sessionState.agentId,
        sessionState.sessionId,
      ) ||
      !sessionState.localUnreadCount ||
      !pageAttended()
    ) {
      return;
    }
    void chatController.markSessionCompletionRead(sessionState, through);
  });

  // Re-sync a held session's queue when another window mutates it. App forwards
  // the generic `resource_changed(kind:"queue")` signal as a scope object (a
  // fresh object per signal, so this re-fires even for a repeat scope). Only
  // the exact addressed Session is synced, and only where this Chat shows
  // its Queue or still holds items. Any other Session reads its Queue when opened.
  $effect(() => {
    chatController.applyQueueInvalidation(context.queueInvalidation);
  });

  onMount(() => {
    if (context.boundSession) {
      const { agentAddress, sessionId } = context.boundSession;
      void actions.loadHistoryForSession(agentAddress, sessionId);
    } else if (!context.sharedRoster) {
      loadAgents({ preferredAgentId: context.sharedSelectedAgentId });
    }
    const onPageAttentionChange = () => {
      pageAttentionRevision += 1;
    };
    const onVisibilityChange = () => {
      onPageAttentionChange();
      if (document.visibilityState !== 'visible') {
        return;
      }
      const sessionState = target.activeSessionState;
      if (
        !sessionState?.currentRun?.runId ||
        sessionState.status !== 'running'
      ) {
        return;
      }
      if (sessionState.streamError) {
        void chatController.reconcileRunSession(
          sessionState,
          sessionState.currentRun.runId,
        );
      }
    };
    document.addEventListener('visibilitychange', onVisibilityChange);
    window.addEventListener('focus', onPageAttentionChange);
    return () => {
      document.removeEventListener('visibilitychange', onVisibilityChange);
      window.removeEventListener('focus', onPageAttentionChange);
      chatController.destroy();
    };
  });

  // Reload command/skill suggestions whenever the context.active address, the
  // Project its Skills come from (the Session's, or the one a draft chose) or
  // the live command catalog changes. The token does not disturb the draft or
  // context.active selection. The mount's roster read decides the first address, so
  // nothing loads before it ends.
  $effect(() => {
    if (context.readOnly || chatState.loadingAgents) {
      return;
    }
    const { agentAddress } = target.activeAddressing();
    const scope = sessionSettings.readScope();
    const commandsKey = `${context.commandsRefreshToken}:${agentAddress}:${JSON.stringify(scope)}`;
    if (commandsKey === lastCommandsAddress) {
      return;
    }
    lastCommandsAddress = commandsKey;
    chatController.loadCommands(agentAddress, scope);
  });

  const loadAgents = (options = {}) => chatController.loadAgents(options);

  const runStream = createChatRunStream({
    childLimit: 100,
    acceptsSession: context.boundSession
      ? target.isDisplayedSession
      : undefined,
    chatState,
    subscribeRunEvents,
    refreshSessionQueue: (sessionState) =>
      chatController.refreshSessionQueue(sessionState),
    reconcileRunSession: (sessionState, expectedRunId) =>
      chatController.reconcileRunSession(sessionState, expectedRunId),
    isDisplayedSession: target.isDisplayedSession,
    updateSubAgentRunStatuses: (updates, options) =>
      chatController.applySubAgentStatusUpdates(updates, options),
    // A finished review's row reports what it changed, displayed or not.
    onReflectionFinished: (sourceState) =>
      chatController.refreshReflections(sourceState),
  });
  const chatController = createChatController({
    // Canonical popup Chats continue any first input with an uncertain reply,
    // including slash input whose identity is held only in memory.
    submitChat: getContext('chatPopupOrigin')?.()?.submit,
    operations: defaultChatOperations({
      includeInherited: untrack(
        () => context.boundSession?.includeInherited ?? true,
      ),
    }),
    submissionScope: untrack(() => context.draftScope ?? 0),
    chatState,
    preserveSessionSelection: untrack(() => context.preserveSessionSelection),
    runStream,
    runEvents: untrack(() => context.runEvents),
    isDisplayedSession: target.isDisplayedSession,
    shouldLoadCurrentHistory: () =>
      !context.boundSession &&
      !navigation.viewingSessionId &&
      !target.projectAgentActive,
    onAgentsChanged: (agents) => context.onAgentsChanged?.(agents),
    onAgentSelected: reportAgentSelected,
    onSessionCreated: (sessionState) => {
      navigation.adoptCreatedSession(
        sessionState.agentId,
        sessionState.sessionId,
      );
      context.onSessionCreated();
    },
    onRestartQueueDiscarded: (count) => {
      actions.showChatToast(
        count === 1
          ? t('queue.restartDiscardedOne')
          : t('queue.restartDiscardedMany', { count }),
      );
    },
  });
  // Before the snapshot/event effects run: a fresh owner adopts the current
  // Run state instead of replaying the events already in App's feed.
  untrack(() =>
    chatController.startFromServerState(context.connectionSnapshot),
  );

  $effect.pre(() => {
    const session = context.preloadSession;
    untrack(() => chatController.prepareLinkedHistory(session));
  });

  return {
    controller: chatController,
    get lastSharedSelectedAgentId() {
      return lastSharedSelectedAgentId;
    },
    set lastSharedSelectedAgentId(value) {
      lastSharedSelectedAgentId = value;
    },
  };
}
