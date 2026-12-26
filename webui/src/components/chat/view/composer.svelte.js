import { getContext } from 'svelte';
import { isRunActive, isSessionEmpty } from '$lib/chatState.js';
import { sessionGenerationKey } from '$lib/chatState/sessionState.js';
import { parseAgentAddress } from '$lib/agentAddress.js';
import { getDraft } from '$lib/composerMemory.js';
import { modelProviderLimits } from '$lib/modelSelection.js';
import {
  CLAUDE_CODE_LOGIN_CONTEXT,
  claudeCodeAuth,
  claudeCodeLoginNeeded,
  isClaudeCodeModel,
} from '$lib/claudeCodeLogin.js';

// Capture input, file browsing and retry destinations for the Session shown
// in this Chat area. An in-flight action must never follow a later selection.
export function createChatViewComposer(context) {
  const { target, navigation, chatState, sessionSettings, actions } = context;
  const boundSession = $derived(context.boundSession);
  // A page may request input, but only the owner can make a particular
  // generation writable. Carry the same pin into the main Chat.
  const pinnedGeneration = $derived(
    boundSession?.generationId || navigation.viewingGenerationId,
  );
  const ownedInput = $derived(target.activeSessionState?.ownedInput);
  const staleGeneration = $derived(
    Boolean(
      pinnedGeneration &&
      target.activeSessionState?.historyGeneration &&
      target.activeSessionState.historyGeneration !== pinnedGeneration,
    ),
  );
  const ownedInputBlocked = $derived(
    Boolean(
      ownedInput &&
      (ownedInput.writable !== true ||
        !ownedInput.generation_id ||
        ownedInput.generation_id !==
          target.activeSessionState?.historyGeneration),
    ),
  );
  const awaitingSessionAccess = $derived(
    (boundSession || pinnedGeneration) &&
      !target.activeSessionState?.historyLoaded,
  );
  let composerDisabled = $derived(
    !target.activeAgent || chatState.loadingHistory || awaitingSessionAccess,
  );
  // A Session of a Live voice call is written only by the call, so it shows a
  // notice in place of the composer.
  let liveCallSession = $derived(Boolean(target.activeAgent?.__liveCall));
  const runRetry = $derived.by(() => {
    const session = target.activeSessionState;
    const runId = session?.retryRunId;
    const generation = session?.historyGeneration;
    if (
      !runId ||
      !generation ||
      context.readOnly ||
      staleGeneration ||
      ownedInputBlocked ||
      liveCallSession ||
      chatState.loadingHistory ||
      chatState.historyError ||
      isRunActive(session) ||
      session.queue.length ||
      session.stoppingAll
    )
      return null;
    return {
      runId,
      pending: session.retryPending,
      async submit() {
        if (session.retryPending) return;
        const epoch = session.actionEpoch;
        session.retryPending = true;
        try {
          if (
            sessionSettings.hasPending(session.key) &&
            !(await sessionSettings.flush(session.key))
          )
            return;
          if (session.actionEpoch === epoch)
            await context.chatController.retryRun(session, runId, generation);
        } finally {
          if (session.actionEpoch === epoch) session.retryPending = false;
        }
      },
    };
  });
  const claudeAuth = $derived(claudeCodeAuth(context.providers));
  const claudeLoginNeeded = $derived.by(() => {
    const view = sessionSettings.view;
    const model =
      view?.modelKnown || view?.kind === 'draft'
        ? view.model
        : target.activeSessionState?.sessionModel || view?.defaultModel;
    return claudeCodeLoginNeeded(claudeAuth) && isClaudeCodeModel(model);
  });
  let claudeLoginOpen = $state(false);
  const claudeLoginUi = getContext(CLAUDE_CODE_LOGIN_CONTEXT);
  function openClaudeCodeLogin() {
    if (claudeLoginUi?.open) {
      claudeLoginUi.open();
      return;
    }
    claudeLoginOpen = true;
  }
  // The composer's per-session draft is keyed by the full displayed-session key
  // (a draft's own key while no Session exists); its per-agent input history is
  // keyed by the agent part alone (bare id for an identity agent,
  // `agent@project` for a project agent), so sessions of the same agent share
  // one history.
  let composerDraftKey = $derived(
    sessionGenerationKey(
      target.displayedSessionKey(),
      ownedInput?.generation_id,
    ),
  );

  let composerHistoryKey = $derived.by(() => {
    const separator = composerDraftKey.indexOf('::');
    return separator >= 0 ? composerDraftKey.slice(0, separator) : '';
  });
  // Each callback closes over the displayed address and draft settings when
  // Svelte hands it to the Composer. The Composer snapshots that function
  // before any async @-mention lookup, so later choices cannot redirect it.
  let composerSendMessage = $derived.by(() => {
    const agent = target.activeAgent;
    if (!agent) {
      return null;
    }
    const draft = target.activeDraft();
    if (draft) {
      const submissionDraft = sessionSettings.draftWithSettings(draft);
      return async (content, options = {}) => {
        if (
          sessionSettings.hasPending(submissionDraft.key) &&
          !(await sessionSettings.flush(submissionDraft.key))
        )
          return false;
        const submitted =
          await sessionSettings.resolveDraftAccess(submissionDraft);
        if (!submitted) return false;
        return await actions.sendDraft(agent, submitted, content, options);
      };
    }
    const sessionState = target.activeSessionState;
    if (!sessionState || staleGeneration || ownedInputBlocked) {
      return null;
    }
    const expectedGenerationId =
      pinnedGeneration || sessionState.historyGeneration;
    return async (content, options = {}) => {
      if (
        sessionSettings.hasPending(sessionState.key) &&
        !(await sessionSettings.flush(sessionState.key))
      )
        return false;
      return await actions.sendStream(agent, sessionState, content, {
        ...options,
        expectedGenerationId,
      });
    };
  });
  // The Secret form a bare `/secret` opened, for the Agent and Session (or
  // draft) displayed then: `{ agentId, projectId, sessionId, send }`.
  let secretForm = $state(null);
  function openSecretForm() {
    const sessionState = target.activeSessionState;
    const draft = sessionState ? null : target.activeDraft();
    const address = sessionState?.agentId ?? draft?.agentAddress ?? '';
    if (!address) return;
    const { agentId, projectId } = parseAgentAddress(address);
    secretForm = {
      agentId,
      projectId,
      sessionId: sessionState?.sessionId ?? '',
      send: sessionState ? null : composerSendMessage,
    };
  }
  let composerListFiles = $derived.by(() => {
    const agentId =
      target.activeSessionState?.agentId ??
      target.activeDraft()?.agentAddress ??
      '';
    if (!agentId) {
      return null;
    }
    // A Session lists the Project it works in; a draft the Project it chose.
    // `request.directory` asks for one directory's entries instead of the index.
    const scope = sessionSettings.readScope({ pinDefaultProject: true });
    return async (request = {}) =>
      await context.chatController.listFiles(agentId, { ...scope, ...request });
  });
  const displayedSessionIsEmpty = () =>
    isSessionEmpty(target.activeSessionState) &&
    getDraft(composerDraftKey).trim().length === 0 &&
    actions.transientCards.length === 0;
  const providerLimits = $derived.by(() => {
    const session = target.activeSessionState;
    const reference =
      isRunActive(session) && session.currentRun?.modelReference;
    const view = sessionSettings.view;
    const selection =
      view?.modelKnown || view?.kind === 'draft'
        ? view.model
        : session?.sessionModel;
    return modelProviderLimits(reference || selection, {
      providers: context.providers,
      observations: context.providerObservations,
      models: view?.catalog?.models,
      resolved: Boolean(reference),
    });
  });

  let settingsControl = $state(null);
  return {
    get pinnedGeneration() {
      return pinnedGeneration;
    },
    get staleGeneration() {
      return staleGeneration;
    },
    get ownedInput() {
      return ownedInput;
    },
    get ownedInputBlocked() {
      return ownedInputBlocked;
    },
    get awaitingSessionAccess() {
      return awaitingSessionAccess;
    },
    get disabled() {
      return composerDisabled;
    },
    get liveCallSession() {
      return liveCallSession;
    },
    get runRetry() {
      return runRetry;
    },
    get claudeAuth() {
      return claudeAuth;
    },
    get claudeLoginOpen() {
      return claudeLoginOpen;
    },
    get claudeLoginNeeded() {
      return claudeLoginNeeded;
    },
    openClaudeCodeLogin,
    closeClaudeCodeLogin() {
      claudeLoginOpen = false;
    },
    get draftKey() {
      return composerDraftKey;
    },
    get historyKey() {
      return composerHistoryKey;
    },
    get sendMessage() {
      return composerSendMessage;
    },
    get listFiles() {
      return composerListFiles;
    },
    get providerLimits() {
      return providerLimits;
    },
    get secretForm() {
      return secretForm;
    },
    openSecretForm,
    closeSecretForm() {
      secretForm = null;
    },
    displayedSessionIsEmpty,
    get settingsControl() {
      return settingsControl;
    },
    set settingsControl(value) {
      settingsControl = value;
    },
  };
}
