<script module>
  const loadSessionListDrawer = () => import('./SessionListDrawer.svelte');
  const loadSessionAdvancedSettings = () =>
    import('./sessions/SessionAdvancedSettings.svelte');
</script>

<script>
  import LazyContent from './ui/LazyContent.svelte';
  import { modelProviderLimits } from '$lib/modelSelection.js';
  import {
    CLAUDE_CODE_LOGIN_CONTEXT,
    claudeCodeAuth,
    claudeCodeLoginNeeded,
    describeClaudeCodeLogin,
    isClaudeCodeModel,
  } from '$lib/claudeCodeLogin.js';
  import ClaudeCodeLoginDialog from './ClaudeCodeLoginDialog.svelte';
  import ContextUsageRing from './chat/ContextUsageRing.svelte';
  import ChatHeader from './chat/ChatHeader.svelte';
  import {
    contextCompactionState,
    isRunActive,
    createChatState,
    isSessionEmpty,
  } from '../lib/chatState.js';
  import ProjectScanBanner from './chat/ProjectScanBanner.svelte';
  import { t } from '$lib/i18n.js';
  import Banner from './ui/Banner.svelte';
  import EmptyState from './ui/EmptyState.svelte';
  import Button from './ui/Button.svelte';
  import ChatTimeline from './ChatTimeline.svelte';
  import QueuedMessages from './QueuedMessages.svelte';
  import ChatComposer from './ChatComposer.svelte';
  import ComposerGoal from './chat/ComposerGoal.svelte';
  import ComposerPlan from './chat/ComposerPlan.svelte';
  import ComposerSessionSettings from './chat/ComposerSessionSettings.svelte';
  import SecretGiveForm from './chat/SecretGiveForm.svelte';
  import SecretRequests from './chat/SecretRequests.svelte';
  import TelegramSetupRequest from './chat/TelegramSetupRequest.svelte';
  import {
    applySessionCompletionActivity,
    sessionGenerationKey,
  } from '$lib/chatState/sessionState.js';
  import ChatSearchPanel from './chat/ChatSearchPanel.svelte';
  import { latestSearchMessage } from '$lib/chatState/sessionSearch.svelte.js';
  import { useNavigation } from '$lib/navigation.svelte.js';
  import { isImeComposing } from '$lib/keyboard.js';
  import ChatActivityPanel from './chat/ChatActivityPanel.svelte';
  import ChatPendingApprovals from './chat/ChatPendingApprovals.svelte';
  import { sessionApprovalRequests } from '$lib/permissionApprovals.js';
  import { reflectionTaskRows } from '../lib/chatTimelinePresentation.js';
  import { getContext, untrack } from 'svelte';
  import { provideContributions } from '$lib/contributionContext.js';
  import { listConnections, listModels } from '$lib/api.js';
  import { getDraft } from '$lib/composerMemory.js';
  import { keepClearOfToasts } from '$lib/toastClearance.js';
  import { provideSpeechOrigin } from '$lib/speechAudio.svelte.js';
  import { agentNeedsModel } from '$lib/onboarding.js';
  import { parseAgentAddress } from '$lib/agentAddress.js';
  import { SESSION_WAITING } from '$lib/sessionActivity.js';
  import { createChatViewActivity } from './chat/view/activity.svelte.js';
  import { createChatViewLifecycle } from './chat/view/lifecycle.svelte.js';
  import { createChatViewTarget } from './chat/view/target.svelte.js';
  import { createChatViewNavigation } from './chat/view/navigation.svelte.js';
  import { createChatViewActions } from './chat/view/actions.svelte.js';
  import { createChatViewLayout } from './chat/view/layout.svelte.js';
  import { createSessionInfo } from './chat/view/sessionInfo.svelte.js';
  import { createSessionSettings } from './chat/view/sessionSettings.svelte.js';
  import './chat/view/chatView.css';

  let {
    active = true,
    // An embedded view stays on its addressed Session throughout its lifetime.
    // SessionView remounts it when the caller changes the address.
    boundSession = null,
    readOnly = false,
    monitor = null,
    onOpenFull = null,
    getUIContext = null,
    presentation,
    workspaceActions,
    onToast = () => {},
    onPreviewFile = null,
    // Open in split view: `{ label, open(target) }` shows a Session or Agent
    // (`{ agentAddress, sessionId?, subAgent? }`) in the workspace's other
    // area; null offers no such action.
    otherArea = null,
    // The workspace's request to show a target chosen in the other area here
    // (`{ target, requestId }`).
    openRequest = null,
    interactive = true,
    composerAvailable = true,
    preserveSessionSelection = false,
    // Keeps this Chat area's unsaved drafts apart from another area's: each
    // area remembers its own draft per Agent.
    draftScope = 0,
    initialSessionFilters = null,
    onSessionFiltersChange,
    initialSessionListOpen = false,
    onSessionListOpenChange = () => {},
    // Whether the Session information panel starts open, and what the user
    // opens or closes there; Search closing it to take its place is not
    // reported.
    initialInfoPanelOpen = false,
    onInfoPanelOpenChange = () => {},
    // Closes the Session list from outside (`{requestId}`): the Main menu
    // was expanded by hand.
    sessionListCloseRequest = null,
    // Receives what the Main menu's Recent Sessions need from this area, or
    // null when it unmounts. ChatWorkspace forwards the area App follows.
    onMenuSessionsSource = null,
    onDisplayedSession = () => {},
    // Reports this Chat's Main menu indicator: `{count, tone, label}` while
    // Agents hold unread results, otherwise null.
    onNavigationIndicator = () => {},
    // Reports the number of unread results with the displayed Session's
    // included: what is unread while nobody looks at the page.
    onUnattendedResults = () => {},
    sharedAgents = [],
    sharedRoster = null,
    sharedSelectedAgentId = '',
    // Chat reading-column width preference: 'comfortable' | 'wide' | 'full'.
    // Phase 3 seeds the persisted value from App; the default keeps the chat
    // self-contained (centered, capped at the comfortable measure).
    chatWidth = 'comfortable',
    // Normal renders Thinking and Tool rows inline. Compact groups each
    // contiguous work span behind a Working disclosure.
    chatWorkingMode = 'normal',
    // Project context. `projects` (with cached Team scans) feeds the Agent
    // picker's Project groups; `selectedProjectId` is the Project of the
    // active Project Agent (empty = an Identity Agent is active). App owns
    // the persisted selection; ChatView reflects it back through
    // `onProjectSelected` so the localStorage mirror stays current.
    projects = [],
    // Whether `projects` has been read: until then a Project missing from it
    // is unknown, not unregistered.
    projectsLoaded = false,
    selectedProjectId = '',
    onProjectSelected = () => {},
    // The agent to restore inside the selected project on the initial mount.
    // Tri-state: null/omitted = nothing remembered (the initial load picks the
    // default), '' = an identity agent was active alongside an open project
    // (restore it, open no team member), or a team member's bare id. Honored
    // only on the first project load after mount (the reload restore); later
    // changes are reported up through `onProjectAgentSelected`, and a genuine
    // project switch jumps to the project default instead.
    sharedSelectedProjectAgentId = null,
    onProjectAgentSelected = () => {},
    onNavigateToProjects = () => {},
    // Stores the user's Project order: (projectIds) => Promise.
    onReorderProjects = async () => {},
    agentsRefreshToken = 0,
    onAgentsChanged,
    onAgentSelected,
    navigateToSubAgent = () => {},
    pendingSessionNavigation = null,
    preloadSession = null,
    onSessionNavigation = () => {},
    // Workspace coordination between retained Chat areas: this area reports
    // Sessions deleted from its drawer, and releases its own pointer to a
    // Session the other area deleted (`{ requestId, deletedSessionId,
    // nextSessionId, agentAddress }`).
    onSessionDeleted = () => {},
    siblingSessionDeletion = null,
    // App's Run event feed (`runEventFeed.svelte.js`): every Run server event
    // in arrival order, read from this Chat's own position, and the Runs
    // active now.
    runEvents = null,
    // App's bounded live map of background shell commands by command id
    // (`command_status_changed`: `{ status, stillRunning, sessionId }`); the
    // controller re-applies the whole map.
    commandStatuses = {},
    // App's Session activity (`sessionActivity.js`): every working or waiting
    // Session by Session key; null until the server first reported it.
    sessionActivity = null,
    terminalsRefreshToken = 0,
    // Bumped when Agent Secrets or Secret requests change; the displayed
    // Session's pending requests are read again.
    agentSecretsRefreshToken = 0,
    channelsRefreshToken = 0,
    modelsRefreshToken = 0,
    connectionSnapshot = null,
    providers = [],
    providerObservations = [],
    // Bumped by App when Session-list continuity is uncertain (replay gap or
    // server restart): activity, the drawer, and the Parent Session link
    // re-read everything. It deliberately does NOT switch the viewed
    // conversation.
    sessionsRefreshToken = 0,
    // App's bounded window of `resource_changed(kind:"sessions")` scopes
    // (`{ id, scope }`); each consumer refreshes only what a scope names.
    sessionInvalidations = [],
    // Bumped when Extension lifecycle changes alter the live slash-command catalog.
    commandsRefreshToken = 0,
    // App's Identity Agent renames, delivered synchronously before the roster
    // is read again (`(oldAgentId, newAgentId)`); returns the unsubscribe.
    subscribeAgentRenames = null,
    // Scope object of the latest `resource_changed(kind:"queue")` (a fresh
    // object per signal); re-syncs the matching held session's queue live.
    queueInvalidation = null,
    // App supplies the server-backed operational state. `null` means Settings
    // are still loading, so Chat does not guess which prerequisite is missing.
    hasConnectedProvider = true,
    // Invoked from the setup notices. App routes Provider setup directly to
    // Settings and Model assignment to the current Agent.
    onConnectProvider = () => {},
    onPickModel = () => {},
  } = $props();

  // A monitor offers native inspection and the host's explicit monitor
  // actions. SessionView remounts on mode changes so writable Extension
  // controls and their action capabilities cannot outlive edit mode.
  if (untrack(() => readOnly)) provideContributions(null);
  const chatState = $state(createChatState());
  const target = createChatViewTarget({
    get selectedProjectId() {
      return selectedProjectId;
    },
    get draftScope() {
      return draftScope;
    },
    get projects() {
      return projects;
    },
    get chatState() {
      return chatState;
    },
    get sharedSelectedProjectAgentId() {
      return sharedSelectedProjectAgentId;
    },
    get onProjectAgentSelected() {
      return onProjectAgentSelected;
    },
    get chatController() {
      return chatController;
    },
    get loadHistoryForSession() {
      return actions.loadHistoryForSession;
    },
    get onProjectSelected() {
      return onProjectSelected;
    },
    get navigation() {
      return navigation;
    },
    get layout() {
      return layout;
    },
    get actions() {
      return actions;
    },
  });
  const navigation = createChatViewNavigation({
    get boundSession() {
      return boundSession;
    },
    get active() {
      return active;
    },
    get sessionsRefreshToken() {
      return sessionsRefreshToken;
    },
    get sessionInvalidations() {
      return sessionInvalidations;
    },
    get chatController() {
      return chatController;
    },
    get pendingSessionNavigation() {
      return pendingSessionNavigation;
    },
    get onProjectAgentSelected() {
      return onProjectAgentSelected;
    },
    get onAgentSelected() {
      return reportAgentSelected;
    },
    get chatState() {
      return chatState;
    },
    get loadCurrentHistory() {
      return actions.loadCurrentHistory;
    },
    get loadHistoryForSession() {
      return actions.loadHistoryForSession;
    },
    get onProjectSelected() {
      return onProjectSelected;
    },
    get lastSharedSelectedAgentId() {
      return lifecycle.lastSharedSelectedAgentId;
    },
    set lastSharedSelectedAgentId(value) {
      lifecycle.lastSharedSelectedAgentId = value;
    },
    get onSessionNavigation() {
      return onSessionNavigation;
    },
    get onSessionDeleted() {
      return onSessionDeleted;
    },
    get siblingSessionDeletion() {
      return siblingSessionDeletion;
    },
    get selectedProjectId() {
      return selectedProjectId;
    },
    get composerAvailable() {
      return composerAvailable;
    },
    get displayedSessionIsEmpty() {
      return displayedSessionIsEmpty;
    },
    get onAgentsChanged() {
      return onAgentsChanged;
    },
    get navigateToSubAgent() {
      return navigateToSubAgent;
    },
    get target() {
      return target;
    },
    get layout() {
      return layout;
    },
    get actions() {
      return actions;
    },
  });
  // Players of this area name its Session as the origin of speech they replay.
  provideSpeechOrigin(() => navigation.shownSession());
  const actions = createChatViewActions({
    get active() {
      return active;
    },
    get boundSession() {
      return boundSession;
    },
    get chatState() {
      return chatState;
    },
    get onAgentSelected() {
      return reportAgentSelected;
    },
    get chatController() {
      return chatController;
    },
    get target() {
      return target;
    },
    get layout() {
      return layout;
    },
    get navigation() {
      return navigation;
    },
    get sessionSettings() {
      return sessionSettings;
    },
  });
  const layout = createChatViewLayout({
    get active() {
      return active;
    },
    get interactive() {
      return interactive;
    },
    get chatState() {
      return chatState;
    },
    get target() {
      return target;
    },
  });

  const sessionInfo = createSessionInfo({
    get target() {
      return target;
    },
    get chatController() {
      return chatController;
    },
    get sessionsRefreshToken() {
      return `${sessionSettings.view?.revision}:${sessionEdits}`;
    },
    get timelineItems() {
      return activity.timelineItems;
    },
    get sessionUsage() {
      return target.activeSessionState?.sessionUsage;
    },
    get subAgentStatuses() {
      return chatState.subAgentStatuses;
    },
  });

  // The composer footer's Project, Model and thinking effort.
  const sessionSettings = createSessionSettings({
    get historyError() {
      return chatState.historyError;
    },
    get active() {
      return active && !boundSession;
    },
    get target() {
      return target;
    },
    get chatController() {
      return chatController;
    },
    get projects() {
      return projects;
    },
    get selectedProjectId() {
      return selectedProjectId;
    },
    get agentsRefreshToken() {
      return agentsRefreshToken;
    },
    get modelsRefreshToken() {
      return modelsRefreshToken;
    },
    get sessionsRefreshToken() {
      return sessionsRefreshToken;
    },
    get sessionInvalidations() {
      return sessionInvalidations;
    },
    listModels,
    listConnections,
    onError: (message, sessionKey) =>
      actions.setSessionActionError(
        message,
        chatState.sessions[sessionKey] ?? null,
      ),
    // `/model` changed the Agent's Model: read its defaults again.
    refreshAgentDefaults: (agentAddress) => {
      if (parseAgentAddress(agentAddress).projectId) {
        return target.refreshProjectTeam();
      }
      return sharedRoster
        ? sharedRoster.reloadAgentsFromServer()
        : chatController.loadAgents({ silent: true });
    },
  });

  let showSessionDrawer = $state(untrack(() => initialSessionListOpen));
  let activityPanelOpen = $state(untrack(() => initialInfoPanelOpen));
  const setInfoPanelOpen = (open) => {
    if (activityPanelOpen === open) return;
    activityPanelOpen = open;
    onInfoPanelOpenChange(open);
  };
  const navigator = useNavigation();
  let searchPanel = $state(null);
  let timeline = $state(null);
  let surfaceWidth = $state(0);
  let activityRunningCount = $state(0);
  // Counts the Sessions this area's drafts created; each one refreshes the
  // Session list.
  let createdSessions = $state(0);
  let sessionEdits = $state(0);
  const componentId = $props.id();
  const chatTitleId = `${componentId}-title`;

  let sessionFilters = $state(untrack(() => initialSessionFilters));

  // A by-Project group's "+" starts a new Session in its Project with the
  // Agent it chose.
  const startSessionInProject = (projectId, agentAddress) =>
    navigation.handleNewSessionWith(agentAddress, (draft) =>
      sessionSettings.startDraftIn(draft, projectId),
    );

  // The draft footer's Agent picker: the draft moves to the chosen Agent,
  // which becomes the active one. Its text, attachments and Project follow;
  // Model and effort become the new Agent's (user decision).
  let composer = $state(null);
  let composerSessionSettings = $state(null);
  const moveDraftToAgent = (agentAddress) => {
    const from = target.activeDraft();
    const view = sessionSettings.view;
    if (!from || view?.kind !== 'draft' || agentAddress === from.agentAddress) {
      return;
    }
    const projectId = view.project.value ?? null;
    return navigation.handleNewSessionWith(agentAddress, (to) => {
      composer?.moveDraft(from.key, to.key);
      sessionSettings.moveDraft(from, to, projectId);
    });
  };

  let newSessionDisabled = $derived(
    !target.activeOwnAgentAddress() ||
      !target.activeAgent ||
      chatState.loadingHistory,
  );

  const setSessionListOpen = (open) => {
    if (showSessionDrawer === open) return;
    showSessionDrawer = open;
    onSessionListOpenChange(open);
  };
  let handledSessionListClose = untrack(() => sessionListCloseRequest);
  $effect(() => {
    const request = sessionListCloseRequest;
    if (!request || request === handledSessionListClose) return;
    handledSessionListClose = request;
    untrack(() => setSessionListOpen(false));
  });

  // The Main menu's Recent Sessions list what this area's All agents view
  // lists, refresh with it and start New session like it.
  const menuSessionsSource = {
    get roster() {
      return target.sessionDrawerAgents;
    },
    get reloadToken() {
      return `${sessionsRefreshToken}:${createdSessions}:${sessionEdits}`;
    },
    get invalidations() {
      return sessionInvalidations;
    },
    get liveActivity() {
      return activity.sessionDrawerActivity;
    },
    get sessionActivity() {
      return sessionActivity;
    },
    get shownSession() {
      if (!active) return null;
      const shown = navigation.shownSession();
      return shown?.sessionId
        ? { agentAddress: shown.agentId, sessionId: shown.sessionId }
        : null;
    },
    get newSessionDisabled() {
      return newSessionDisabled;
    },
    newSession: () => navigation.handleNewSession(),
  };
  $effect(() => {
    const report = onMenuSessionsSource;
    if (!report) return;
    report(menuSessionsSource);
    return () => report(null);
  });

  // Ctrl+Shift+O (Cmd+Shift+O) starts a new Session in the focused Chat area,
  // unless a dialog is open over it.
  function handleNewSessionShortcut(event) {
    if (
      boundSession ||
      !active ||
      !interactive ||
      event.defaultPrevented ||
      event.altKey ||
      !event.shiftKey ||
      !(event.ctrlKey || event.metaKey) ||
      event.key?.toLowerCase() !== 'o' ||
      document.querySelector('[aria-modal="true"]')
    ) {
      return;
    }
    event.preventDefault();
    if (!newSessionDisabled) void navigation.handleNewSession();
  }

  // A picker choice: an Identity Agent by its id, a Project Agent by its
  // `agent@project` address.
  function handleSelectPickerAgent(address) {
    const { agentId, projectId } = parseAgentAddress(address);
    return projectId
      ? target.handleSelectProjectAgent(agentId, projectId)
      : navigation.handleSelectAgent(agentId);
  }

  // A target chosen for this area in the other one applies like a choice in
  // this area's own Session list or Agent bar, once the area shows and knows
  // its Agents.
  let handledOpenRequestId = 0;
  $effect(() => {
    const request = openRequest;
    if (!request || request.requestId === handledOpenRequestId) return;
    if (!active || (!request.target.sessionId && chatState.agents.length === 0))
      return;
    handledOpenRequestId = request.requestId;
    untrack(() => {
      const { agentAddress, sessionId, subAgent } = request.target;
      if (sessionId) {
        void navigation.handleSessionSelected(
          sessionId,
          agentAddress,
          subAgent === true,
        );
      } else {
        void handleSelectPickerAgent(agentAddress);
      }
    });
  });

  // Sub-Agent links carry the child's bare id, qualified like a click on
  // the link.
  let subAgentOtherArea = $derived(
    otherArea && {
      label: otherArea.label,
      open: (link) =>
        otherArea.open({
          agentAddress: target.qualifiedChildAgentAddress(link.agentId),
          sessionId: link.sessionId,
          subAgent: true,
        }),
    },
  );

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
      readOnly ||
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
            await chatController.retryRun(session, runId, generation);
        } finally {
          if (session.actionEpoch === epoch) session.retryPending = false;
        }
      },
    };
  });
  // Provider availability is the first prerequisite for every current Agent.
  // Do not infer it from Models: App supplies Settings' authoritative usable-
  // connection state. A model-less Identity Agent becomes the second step once
  // at least one Provider is connected; Project Agents resolve their Model
  // through Project defaults, and override stand-ins carry no Model field.
  let providerSetupMissing = $derived(
    Boolean(target.activeAgent) && hasConnectedProvider === false,
  );
  const claudeAuth = $derived(claudeCodeAuth(providers));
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
  let agentModelMissing = $derived(
    Boolean(target.activeAgent) &&
      !target.projectAgentActive &&
      !target.activeAgent?.__overrideAddress &&
      hasConnectedProvider === true &&
      agentNeedsModel(target.activeAgent),
  );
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

  $effect(() => {
    const key = target.displayedSessionKey();
    untrack(() => chatController.syncDisplayedSession(key));
  });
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
  let displayedAgentAddress = $derived(
    parseAgentAddress(target.activeSessionState?.agentId ?? ''),
  );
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
      await chatController.listFiles(agentId, { ...scope, ...request });
  });
  const composerLoadModelCatalog = () => sessionSettings.loadCatalog();
  const displayedSessionIsEmpty = () =>
    isSessionEmpty(target.activeSessionState) &&
    getDraft(composerDraftKey).trim().length === 0 &&
    actions.transientCards.length === 0;
  // Chat stays mounted while another primary view is visible so Runs and
  // history can keep reconciling. Only the visible Chat surface may publish
  // navigation into App's shared selection; an async navigation that finishes
  // after Chat is hidden must not overwrite the active view's choice.
  function reportAgentSelected(agentId) {
    if (active) {
      onAgentSelected?.(agentId);
    }
  }

  const permissionApprovals = getContext('permissionApprovals');
  const displayedApprovals = $derived(
    sessionApprovalRequests(
      permissionApprovals?.requests ?? [],
      target.activeSessionState?.agentId,
      target.activeSessionState?.sessionId,
    ),
  );
  const activity = createChatViewActivity({
    chatState,
    target,
    get storedPlan() {
      return sessionSettings.view?.plan ?? null;
    },
    get approvalRequests() {
      return permissionApprovals?.requests ?? [];
    },
    get active() {
      return active;
    },
    get onNavigationIndicator() {
      return onNavigationIndicator;
    },
    get onUnattendedResults() {
      return onUnattendedResults;
    },
  });
  const lifecycle = createChatViewLifecycle({
    get boundSession() {
      return boundSession;
    },
    get readOnly() {
      return readOnly;
    },
    chatState,
    target,
    navigation,
    actions,
    sessionSettings,
    activity,
    reportAgentSelected,
    get draftScope() {
      return draftScope;
    },
    get active() {
      return active;
    },
    get sharedAgents() {
      return sharedAgents;
    },
    get sharedRoster() {
      return sharedRoster;
    },
    get preloadSession() {
      return preloadSession;
    },
    get pendingSessionNavigation() {
      return pendingSessionNavigation;
    },
    get sharedSelectedAgentId() {
      return sharedSelectedAgentId;
    },
    get preserveSessionSelection() {
      return preserveSessionSelection;
    },
    get subscribeAgentRenames() {
      return subscribeAgentRenames;
    },
    get connectionSnapshot() {
      return connectionSnapshot;
    },
    get agentsRefreshToken() {
      return agentsRefreshToken;
    },
    get runEvents() {
      return runEvents;
    },
    get commandStatuses() {
      return commandStatuses;
    },
    get sessionActivity() {
      return sessionActivity;
    },
    get queueInvalidation() {
      return queueInvalidation;
    },
    get terminalsRefreshToken() {
      return terminalsRefreshToken;
    },
    get sessionsRefreshToken() {
      return sessionsRefreshToken;
    },
    get sessionInvalidations() {
      return sessionInvalidations;
    },
    get commandsRefreshToken() {
      return commandsRefreshToken;
    },
    get onAgentsChanged() {
      return onAgentsChanged;
    },
    onSessionCreated() {
      createdSessions += 1;
    },
  });
  const chatController = lifecycle.controller;
  const search = chatController.search;
  const searchOpen = $derived(
    Boolean(
      search.key &&
      active &&
      !staleGeneration &&
      search.isOpenFor(target.activeSessionState),
    ),
  );
  const latestSearchId = $derived(
    searchOpen && search.query
      ? latestSearchMessage(target.activeSessionState?.timelineItems ?? [])
      : '',
  );
  $effect(() => {
    if (search.key && !searchOpen) untrack(search.close);
  });
  $effect(() => {
    if (!searchOpen) return;
    return navigator?.registerLayer({ close: closeSearch });
  });
  $effect(() => {
    latestSearchId;
    target.activeSessionState?.historyAfter;
    target.activeSessionState?.historyEditVersion;
    if (searchOpen) untrack(() => search.refresh());
  });

  function openSearch() {
    const session = target.activeSessionState;
    if (!session?.sessionId) return;
    activityPanelOpen = false;
    search.open(session);
    searchPanel?.focusField();
  }
  function closeSearch() {
    search.close();
    document
      .getElementById(`${chatTitleId}-search`)
      ?.focus({ preventScroll: true });
  }
  function handleChatShortcut(event) {
    if (
      active &&
      interactive &&
      !boundSession &&
      !staleGeneration &&
      !event.defaultPrevented &&
      !isImeComposing(event) &&
      !document.querySelector('[aria-modal="true"]')
    ) {
      if (event.key === 'Escape' && searchOpen) {
        event.preventDefault();
        closeSearch();
        return;
      }
      if (
        (event.ctrlKey || event.metaKey) &&
        !event.shiftKey &&
        !event.altKey &&
        event.key?.toLowerCase() === 'f' &&
        target.activeSessionState?.sessionId &&
        !searchPanel?.fieldFocused()
      ) {
        event.preventDefault();
        openSearch();
        return;
      }
    }
    handleNewSessionShortcut(event);
  }

  $effect(() => {
    chatController.reconcileSubAgentRows(activity.toolRuns, {
      projectId: target.displayedSessionProjectId(),
    });
  });

  $effect(() => {
    const session = target.activeSessionState;
    const agent = target.activeAgent;
    const selection = {
      agentId: session?.agentId || target.activeAgentAddress,
      sessionId: session?.sessionId || agent?.current_session_id || '',
    };
    untrack(() => onDisplayedSession(selection));
  });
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
      providers,
      observations: providerObservations,
      models: view?.catalog?.models,
      resolved: Boolean(reference),
    });
  });
  const contributionContext = $derived({
    agent_id: target.activeAddressing().bareAgentId ?? '',
    session_id: target.activeSessionState?.sessionId ?? '',
    project_id: target.activeAddressing().projectId ?? '',
    run_id: target.activeSessionState?.currentRun?.runId ?? '',
    run_active: isRunActive(target.activeSessionState),
    has_session: Boolean(target.activeSessionState?.sessionId),
    context_tokens: target.activeSessionState?.contextUsage?.tokens ?? null,
    context_window:
      target.activeSessionState?.contextUsage?.context_window ?? null,
    output_speed:
      target.activeSessionState?.outputSpeed?.output_tokens_per_second ?? null,
    computer_id: sessionSettings.view?.execution?.computer_id ?? '',
  });
</script>

<svelte:window onkeydown={handleChatShortcut} />

{#snippet sessionDrawer()}
  {#if showSessionDrawer}
    <LazyContent load={loadSessionListDrawer}>
      {#snippet children(Component)}
        <Component
          agentId={target.activeAgentAddress}
          currentSessionId={navigation.viewingSessionId ||
            target.activeAgent.current_session_id}
          reloadToken={`${sessionsRefreshToken}:${createdSessions}:${sessionEdits}`}
          invalidations={sessionInvalidations}
          agents={target.sessionDrawerAgents}
          liveActivity={activity.sessionDrawerActivity}
          {sessionActivity}
          initialFilters={sessionFilters}
          onFiltersChange={(next) => {
            sessionFilters = next;
            onSessionFiltersChange(next);
          }}
          onSessionSelected={navigation.handleSessionSelected}
          {otherArea}
          onSessionDeleted={navigation.handleSessionDeleted}
          onSessionDeleteStarted={navigation.beginSessionDeletion}
          onCompactionPolicyChange={chatController.applySessionCompactionPolicy}
          {projects}
          {onReorderProjects}
          projectTeams={target.projectGroups}
          onNewSessionInProject={startSessionInProject}
          {newSessionDisabled}
          onNewSession={navigation.handleNewSession}
        />
      {/snippet}
    </LazyContent>
  {/if}
{/snippet}

{#snippet returnIcon()}
  <svg
    class="tray-icon"
    viewBox="0 0 16 16"
    width="14"
    height="14"
    fill="none"
    stroke="currentColor"
    stroke-width="1.3"
    stroke-linecap="round"
    stroke-linejoin="round"
    aria-hidden="true"
  >
    <path d="M6.5 4 2.5 8l4 4" />
    <path d="M3 8h6.25a4.25 4.25 0 0 1 4.25 4.25V13" />
  </svg>
{/snippet}

{#snippet setupIcon()}
  <svg
    class="tray-icon"
    viewBox="0 0 24 24"
    width="14"
    height="14"
    fill="none"
    stroke="currentColor"
    stroke-width="1.5"
    stroke-linecap="round"
    aria-hidden="true"
  >
    <circle cx="12" cy="12" r="8" />
    <path d="M12 8v5m0 3v.01" />
  </svg>
{/snippet}

<section
  class="view view-chat active chat-view"
  data-chat-width={chatWidth}
  aria-label={boundSession ? target.activeAgent?.name : undefined}
  aria-labelledby={boundSession ? undefined : chatTitleId}
  hidden={!active}
>
  {#if !boundSession}
    <ChatHeader
      uiContext={contributionContext}
      titleId={chatTitleId}
      agents={chatState.agents}
      projectGroups={target.projectGroups}
      agentActivity={activity.pickerAgentActivity}
      selectedAddress={target.activeAgentAddress}
      displayedAgentName={target.activeAgent?.__overrideAddress
        ? target.activeAgent.name
        : ''}
      loadingAgents={chatState.loadingAgents}
      onSelectAgent={handleSelectPickerAgent}
      sessionListOpen={showSessionDrawer}
      sessionListDisabled={!target.activeAgent}
      onToggleSessionList={() => setSessionListOpen(!showSessionDrawer)}
      {newSessionDisabled}
      onNewSession={navigation.handleNewSession}
      {otherArea}
      onConfigureAgent={navigator
        ? (address) => {
            const { agentId, projectId } = parseAgentAddress(address);
            if (projectId)
              navigator.navigate('projects', [projectId, 'team', agentId]);
            else navigator.navigate('agents', [agentId]);
          }
        : null}
      actions={workspaceActions}
      {searchOpen}
      searchDisabled={staleGeneration || !target.activeSessionState?.sessionId}
      onSearch={() => (searchOpen ? closeSearch() : openSearch())}
      infoPanelDisabled={staleGeneration}
      infoPanelOpen={!staleGeneration && activityPanelOpen}
      infoPanelId={`${componentId}-info`}
      infoToggleId={`${componentId}-info-toggle`}
      infoRunningCount={staleGeneration ? 0 : activityRunningCount}
      onToggleInfoPanel={() => {
        search.close();
        setInfoPanelOpen(!activityPanelOpen);
      }}
    />
  {:else if onOpenFull && !staleGeneration}
    <div class="chat-view__embed-header">
      <Button
        variant="tertiary"
        disabled={Boolean(
          pinnedGeneration && !target.activeSessionState?.historyLoaded,
        )}
        onClick={() => onOpenFull(navigation.shownSession())}
      >
        {t('appChat.openFull')}
      </Button>
    </div>
  {/if}

  {#if target.projectAgentActive}
    <ProjectScanBanner report={target.projectReport} {onNavigateToProjects} />
    {#if target.projectScanError}
      <Banner variant="error" class="chat-view__state-banner">
        {target.projectScanError}
      </Banner>
    {/if}
  {/if}

  {#if chatState.agentActivityError}
    <Banner variant="warn" class="chat-view__state-banner">
      {t('chat.activityLoadError')}
      {chatState.agentActivityError}
    </Banner>
  {/if}

  {#if chatState.loadingAgents}
    <Banner variant="neutral" class="chat-view__state-banner">
      {t('loading.agents')}
    </Banner>
  {:else if !boundSession && !target.activeAgent && !target.projectAgentActive && chatState.agentsIncomplete}
    <Banner variant="warn" class="chat-view__state-banner">
      {t('chat.incompleteRoster')}
      <Button
        variant="tertiary"
        onClick={() =>
          sharedRoster
            ? sharedRoster.reloadAgentsFromServer()
            : chatController.loadAgents({
                preferredAgentId: sharedSelectedAgentId,
              })}>{t('common.retry')}</Button
      >
    </Banner>
  {:else if !boundSession && chatState.agentsError && (sharedRoster ? !sharedRoster.agentsLoaded : !chatState.agents.length)}
    <Banner variant="error" class="chat-view__state-banner">
      {chatState.agentsError}
      <Button
        variant="tertiary"
        onClick={() =>
          sharedRoster
            ? sharedRoster.seedAgentsFromServer()
            : chatController.loadAgents({
                preferredAgentId: sharedSelectedAgentId,
              })}>{t('common.retry')}</Button
      >
    </Banner>
  {:else if !boundSession && !target.activeAgent && chatState.agents.length === 0 && target.projectGroups.length === 0}
    <EmptyState fill title={t('chat.noAgents')} />
  {:else if !target.activeAgent}
    <EmptyState fill title={t('chat.noAgentSelected')} />
  {:else if staleGeneration}
    <div class="chat-view__content-shell">
      {@render sessionDrawer()}
      <div class="chat-view__surface">
        <Banner variant="error" role="alert" class="chat-view__state-banner">
          {t('chat.sessionReplaced')}
          {#if !boundSession}
            <Button
              variant="tertiary"
              disabled={chatState.loadingHistory ||
                !target.activeSessionState?.historyLoaded}
              onClick={navigation.openReplacement}
              >{t('chat.openReplacement')}</Button
            >
          {/if}
        </Banner>
      </div>
    </div>
  {:else}
    <div class="chat-view__content-shell">
      {@render sessionDrawer()}
      <div
        class="chat-view__surface"
        class:chat-view__surface--info-open={activityPanelOpen || searchOpen}
        bind:clientWidth={surfaceWidth}
        style:--chat-scrollbar-width={`${layout.chatScrollbarWidth}px`}
      >
        <div class="chat-view__timeline-shell">
          <ChatTimeline
            {active}
            {onToast}
            {onPreviewFile}
            bind:this={timeline}
            searchTarget={searchOpen ? search.target : null}
            uiContext={contributionContext}
            timelineItems={activity.timelineItems}
            sessionKey={target.activeSessionState?.key ?? ''}
            historyGeneration={target.activeSessionState?.historyGeneration ??
              ''}
            currentRun={target.activeSessionState?.currentRun ?? null}
            {runRetry}
            agentName={target.activeAgent.name}
            {chatWorkingMode}
            {presentation}
            {readOnly}
            loadingHistory={layout.historyLoadingFeedbackVisible}
            historyLoaded={target.activeSessionState?.historyLoaded ??
              !target.activeAddressing().sessionId}
            transientCards={actions.transientCards}
            submittedTurnScrollKey={actions.submittedTurnScrollKey}
            onScrollbarWidthChange={(width) => {
              layout.chatScrollbarWidth = width;
            }}
            followSessionRequest={navigation.subAgentLinkFollowRequest}
            hasOlderHistory={target.activeSessionState?.hasOlderHistory ===
              true}
            olderHistoryError={target.activeSessionState?.olderHistoryError}
            loadingOlderHistory={target.activeSessionState
              ?.loadingOlderHistory === true}
            subAgentStatuses={chatState.subAgentStatuses}
            backgroundCommandStatuses={target.activeSessionState
              ?.backgroundCommandStatuses}
            commandStatuses={activity.commandStatuses}
            sessionWaiting={sessionActivity?.[
              target.activeSessionState?.key ?? ''
            ]?.state === SESSION_WAITING}
            sessionWorkStartedAt={sessionActivity?.[
              target.activeSessionState?.key ?? ''
            ]?.workStartedAt ?? null}
            onLoadOlder={actions.loadOlderHistory}
            onLoadRunHistory={(gap) =>
              chatController.loadRunHistory(target.activeSessionState, gap)}
            runHistoryError={(gap) =>
              chatController.runHistoryError(target.activeSessionState, gap)}
            onLoadToolCall={(call) =>
              chatController.loadToolCall(target.activeSessionState, call)}
            onNavigateToSubAgent={navigation.handleNavigateToSubAgentLink}
            forkSource={navigation.sessionParentLink?.relation === 'fork' ||
            navigation.sessionParentLink?.relation === 'reflection'
              ? navigation.sessionParentLink
              : null}
            onNavigateToParentSession={navigation.navigateToParentSession}
            otherArea={subAgentOtherArea}
            onCancelToolCall={readOnly
              ? (monitor?.cancelToolCall ?? null)
              : actions.handleCancelToolCall}
            onStopBackgroundCommand={actions.handleStopBackgroundCommand}
            onBackgroundToolCall={({ runId, toolCallId }) =>
              chatController.controlRun(
                target.activeSessionState,
                'background_tool',
                { runId, toolCallId },
              )}
            onCancelSubAgent={actions.handleCancelSubAgent}
            messageEditingDisabledReason={actions.messageEditingDisabledReason}
            onEditMessage={actions.handleEditMessage}
            onChooseModel={!readOnly && composerSessionSettings
              ? () => composerSessionSettings?.openModelPicker()
              : null}
            onClaudeCodeLogin={readOnly ? null : openClaudeCodeLogin}
          />
        </div>
        <div class="chat-view__footer-stack">
          {#if chatState.historyError || chatState.actionError || chatState.commandsError || target.activeSessionState?.actionError || target.activeSessionState?.queueSyncError || target.activeSessionState?.streamError}
            <div class="chat-view__composer-feedback" aria-live="polite">
              <div class="chat-view__measure chat-view__feedback-inner">
                {#if chatState.historyError}
                  <Banner variant="error">
                    {t('chat.historyLoadError')}
                    {chatState.historyError}
                    <Button
                      variant="tertiary"
                      onClick={() => {
                        const { agentAddress, sessionId } =
                          target.activeAddressing();
                        void actions.loadHistoryForSession(
                          agentAddress,
                          sessionId,
                        );
                      }}>{t('common.retry')}</Button
                    >
                  </Banner>
                {/if}
                {#if chatState.actionError}
                  <Banner variant="error">{chatState.actionError}</Banner>
                {/if}
                {#if chatState.commandsError}
                  <Banner variant="error">{chatState.commandsError}</Banner>
                {/if}
                {#if target.activeSessionState?.actionError}
                  <Banner variant="error"
                    >{target.activeSessionState.actionError}</Banner
                  >
                {/if}
                {#if target.activeSessionState?.queueSyncError}
                  <Banner variant="error"
                    >{target.activeSessionState.queueSyncError}</Banner
                  >
                {/if}
                {#if target.activeSessionState?.streamError}
                  <Banner variant="warn"
                    >{target.activeSessionState.streamError}</Banner
                  >
                {/if}
              </div>
            </div>
          {/if}
          {#if readOnly}
            <div class="chat-view__monitor-usage">
              <ContextUsageRing
                {providerLimits}
                contextUsage={target.activeSessionState?.contextUsage}
                contextWindow={target.activeSessionState?.contextUsage
                  ?.context_window}
                usage={target.activeSessionState?.usage}
                sessionUsage={target.activeSessionState?.sessionUsage}
                runUsage={target.activeSessionState?.runUsage}
                compactionPolicy={target.activeSessionState?.compactionPolicy}
                showFigures
              />
            </div>
          {:else}
            <div class="chat-view__composer-shell" use:keepClearOfToasts>
              {#if actions.chatToast}
                <div
                  class="chat-view__command-toast"
                  role="status"
                  aria-live="polite"
                >
                  <p class="chat-view__command-toast-message">
                    {actions.chatToast}
                  </p>
                </div>
              {/if}
              <div class="composer-tray">
                <ChatPendingApprovals
                  requests={displayedApprovals}
                  sessionKey={target.activeSessionState?.key ?? ''}
                  onOpenSession={navigation.handleNavigateToSubAgentLink}
                />
                {#if !boundSession && navigation.subAgentSessionActive}
                  <Banner appearance="tray" aria-live="polite">
                    {@render returnIcon()}
                    <p>{t('chat.subagentSessionNotice')}</p>
                    <Button
                      variant="tertiary"
                      class="chat-view__subagent-session-return"
                      disabled={chatState.loadingHistory}
                      onClick={navigation.handleReturnToCurrentSession}
                    >
                      {navigation.subAgentParentTarget
                        ? t('chat.returnToParentSession')
                        : t('chat.returnToCurrentSession')}
                    </Button>
                  </Banner>
                {:else if !boundSession && navigation.reflectionSessionActive}
                  <Banner appearance="tray" aria-live="polite">
                    {@render returnIcon()}
                    <p>{t('chat.reflectionSessionNotice')}</p>
                    {#if navigation.reflectionSourceTarget}
                      <Button
                        variant="tertiary"
                        class="chat-view__reflection-session-return"
                        disabled={chatState.loadingHistory}
                        onClick={navigation.handleReturnToReflectionSource}
                      >
                        {t('chat.returnToMainSession')}
                      </Button>
                    {/if}
                  </Banner>
                {/if}
                {#if claudeLoginNeeded && composerAvailable && !liveCallSession}
                  <Banner appearance="tray" aria-live="polite">
                    {@render setupIcon()}
                    <p>{describeClaudeCodeLogin(claudeAuth)}</p>
                    <Button variant="tertiary" onClick={openClaudeCodeLogin}>
                      {t('claudeCodeLogin.open')}
                    </Button>
                  </Banner>
                {:else if providerSetupMissing}
                  <Banner appearance="tray" aria-live="polite">
                    {@render setupIcon()}
                    <p>{t('chat.noProvider.title')}</p>
                    <Button
                      variant="tertiary"
                      class="chat-view__no-provider-action"
                      onClick={onConnectProvider}
                    >
                      {t('chat.noProvider.action')}
                    </Button>
                  </Banner>
                {:else if agentModelMissing}
                  <Banner appearance="tray" aria-live="polite">
                    {@render setupIcon()}
                    <p>{t('chat.noModel.title')}</p>
                    <Button
                      variant="tertiary"
                      class="chat-view__no-model-action"
                      onClick={onPickModel}
                    >
                      {t('chat.noModel.action')}
                    </Button>
                  </Banner>
                {/if}
                <SecretRequests
                  agentId={displayedAgentAddress.agentId}
                  projectId={displayedAgentAddress.projectId}
                  sessionId={target.activeSessionState?.sessionId ?? ''}
                  refreshToken={agentSecretsRefreshToken}
                />
                {#if active && composerAvailable && !liveCallSession && !awaitingSessionAccess && !ownedInputBlocked && target.activeSessionState?.sessionId}
                  {#key composerDraftKey}
                    <TelegramSetupRequest
                      agentId={displayedAgentAddress.agentId}
                      projectId={displayedAgentAddress.projectId}
                      sessionId={target.activeSessionState.sessionId}
                      refreshToken={channelsRefreshToken}
                    />
                  {/key}
                {/if}
                <QueuedMessages
                  scopeKey={composerDraftKey}
                  {subscribeAgentRenames}
                  queuedMessages={target.activeSessionState?.queue ?? []}
                  onRemoveQueuedMessage={actions.handleRemoveQueuedMessage}
                  onSteerQueuedMessage={actions.handleSteerQueuedMessage}
                  canSteer={!ownedInputBlocked &&
                    target.activeSessionState?.status === 'running'}
                  onEditQueuedMessage={actions.handleEditQueuedMessage}
                />
                {#if composerAvailable && !liveCallSession}
                  <ComposerPlan
                    plan={activity.runPlan}
                    scopeKey={composerDraftKey}
                  />
                {/if}
                {#if composerAvailable && !liveCallSession && sessionSettings.view?.goal}
                  <ComposerGoal
                    goal={sessionSettings.view.goal}
                    onCommand={actions.handleGoalCommand}
                  />
                {/if}
              </div>
              {#if liveCallSession}
                <Banner appearance="compact" class="chat-view__footer-banner">
                  <p>
                    {t('chat.liveCallNotice')}
                  </p>
                </Banner>
              {:else if ownedInputBlocked}
                <Banner appearance="compact" class="chat-view__footer-banner">
                  <p>{t('chat.inputUnavailable')}</p>
                </Banner>
              {:else if composerAvailable}
                <ChatComposer
                  {providerLimits}
                  bind:this={composer}
                  receiveAndroidShares={active &&
                    interactive &&
                    !boundSession &&
                    !readOnly &&
                    !ownedInput &&
                    Boolean(composerSendMessage)}
                  uiContext={contributionContext}
                  disabled={composerDisabled}
                  isRunning={isRunActive(target.activeSessionState)}
                  cancelling={target.activeSessionState?.cancellingRunIds?.includes(
                    target.activeSessionState?.currentRun?.runId,
                  ) ?? false}
                  draftKey={composerDraftKey}
                  placeholder={ownedInput
                    ? t('chat.ownedMessagePlaceholder')
                    : undefined}
                  widgetSessionKey={target.activeSessionState?.historyGeneration
                    ? sessionGenerationKey(
                        target.displayedSessionKey(),
                        target.activeSessionState.historyGeneration,
                      )
                    : ''}
                  historyKey={composerHistoryKey}
                  focusRequest={layout.composerFocusRequest}
                  availableSkills={ownedInput
                    ? chatState.availableSkills.filter(
                        (item) => item.type !== 'command',
                      )
                    : chatState.availableSkills}
                  contextUsage={target.activeSessionState?.contextUsage}
                  compactionState={!ownedInput &&
                  composerSendMessage &&
                  target.activeSessionState
                    ? contextCompactionState(target.activeSessionState)
                    : 'unavailable'}
                  compactionSubmitting={actions.isCompactionSubmitting(
                    target.activeSessionState,
                  )}
                  onForceCompaction={actions.handleCompactContext}
                  contextWindow={target.activeSessionState?.contextUsage
                    ?.context_window}
                  compactionPolicy={target.activeSessionState?.compactionPolicy}
                  usage={target.activeSessionState?.usage}
                  sessionUsage={target.activeSessionState?.sessionUsage}
                  runUsage={target.activeSessionState?.runUsage}
                  {getUIContext}
                  onSendMessage={composerSendMessage}
                  onCancelRun={actions.handleCancelRun}
                  backgroundWorkRunning={activity.backgroundWorkRunning}
                  stoppingAll={target.activeSessionState?.stoppingAll ?? false}
                  onStopAll={actions.handleStopAll}
                  onTranscriptionError={actions.handleTranscriptionError}
                  onListFiles={composerListFiles}
                  onLoadModelCatalog={composerLoadModelCatalog}
                  onOpenSecretForm={composerSendMessage && !ownedInput
                    ? openSecretForm
                    : null}
                >
                  {#snippet footer(contributions)}
                    {#if !boundSession && !ownedInput && sessionSettings.view}
                      <ComposerSessionSettings
                        bind:this={composerSessionSettings}
                        {active}
                        uiContext={contributions.context}
                        commands={contributions.commands}
                        view={sessionSettings.view}
                        outputSpeed={target.activeSessionState?.outputSpeed}
                        outputLatency={target.activeSessionState?.outputLatency}
                        {projects}
                        {projectsLoaded}
                        onSelectProject={sessionSettings.selectProject}
                        onSelectSshDirectory={sessionSettings.selectSshDirectory}
                        onSelectAgent={moveDraftToAgent}
                        onSelectModel={sessionSettings.selectModel}
                        onSelectFastMode={sessionSettings.selectFastMode}
                        onSelectThinkingEffort={sessionSettings.selectThinkingEffort}
                        onSelectExecution={sessionSettings.selectExecution}
                        onModelPickerOpenChange={sessionSettings.setModelPickerOpen}
                      />
                    {/if}
                  {/snippet}
                </ChatComposer>
              {:else}
                <Banner appearance="compact" class="chat-view__footer-banner">
                  <p>
                    {t('split.sameSession')}
                  </p>
                </Banner>
              {/if}
              {#if secretForm}
                <SecretGiveForm
                  agentId={secretForm.agentId}
                  projectId={secretForm.projectId}
                  sessionId={secretForm.sessionId}
                  onSendCommand={secretForm.send}
                  onGiven={actions.showChatToast}
                  onClose={() => (secretForm = null)}
                />
              {/if}
            </div>
          {/if}
        </div>
        {#if searchOpen}
          <ChatSearchPanel
            bind:this={searchPanel}
            {search}
            agentName={target.activeAgent.name}
            narrow={surfaceWidth > 0 && surfaceWidth < 740}
            onChoose={(hit) =>
              search.select(hit, (dest, current) =>
                timeline?.revealSearchHit(dest, current),
              )}
            onClose={closeSearch}
          />
        {/if}
        {#if !boundSession}
          <ChatActivityPanel
            bind:open={() => activityPanelOpen, setInfoPanelOpen}
            keyboardActive={active && interactive}
            onRunningCountChange={(count) => (activityRunningCount = count)}
            id={`${componentId}-info`}
            toggleId={`${componentId}-info-toggle`}
            timelineItems={activity.toolRuns}
            subAgentStatuses={chatState.subAgentStatuses}
            subAgentWork={chatState.subAgentWork}
            onSubAgentWorkWanted={actions.handleSubAgentWorkWanted}
            subAgentCommands={activity.subAgentCommands}
            backgroundCommandStatuses={target.activeSessionState
              ?.backgroundCommandStatuses}
            commandStatuses={activity.commandStatuses}
            reflectionTasks={reflectionTaskRows(target.activeSessionState)}
            sessionStats={sessionInfo.stats}
            session={sessionInfo.summary}
            usage={sessionInfo.usage}
            subAgentTree={sessionInfo.subAgents}
            onSessionStatsWanted={sessionInfo.setWanted}
            parentSession={navigation.sessionParentLink}
            onNavigateToSubAgent={navigation.handleNavigateToSubAgentLink}
            otherArea={subAgentOtherArea}
            onNavigateToParentSession={navigation.navigateToParentSession}
            onOpenReflection={navigation.handleOpenReflection}
            onLoadReflectionChanges={(row) =>
              chatController.loadReflectionChanges(
                target.activeSessionState,
                row.runId,
              )}
            onUndoReflection={(row) =>
              chatController.undoReflection(
                target.activeSessionState,
                row.runId,
              )}
            onCancelSubAgent={actions.handleCancelSubAgent}
            onStopSubAgentWork={actions.handleStopSubAgentWork}
            onStopBackgroundCommand={actions.handleStopBackgroundCommand}
            onLoadCommandOutput={actions.loadCommandOutput}
            onLoadToolCall={(call) =>
              chatController.loadToolCall(target.activeSessionState, call)}
          >
            {#snippet advancedSettings()}
              {#if target.activeSessionState?.sessionId}
                {#key target.activeSessionState.key}
                  {@const settingsSession = target.activeSessionState}
                  <LazyContent load={loadSessionAdvancedSettings}>
                    {#snippet children(Component)}
                      <Component
                        agentId={settingsSession.agentId}
                        sessionId={settingsSession.sessionId}
                        session={sessionInfo.row}
                        policy={settingsSession.notificationPolicy ?? 'all'}
                        onChanged={() => (sessionEdits += 1)}
                        onCompactionPolicyChange={chatController.applySessionCompactionPolicy}
                        onCommit={(summary) =>
                          applySessionCompletionActivity(
                            settingsSession,
                            summary,
                          )}
                      />
                    {/snippet}
                  </LazyContent>
                {/key}
              {/if}
            {/snippet}
          </ChatActivityPanel>
        {/if}
      </div>
    </div>
  {/if}
</section>

{#if active && claudeLoginOpen}
  <ClaudeCodeLoginDialog
    auth={claudeAuth}
    onClose={() => (claudeLoginOpen = false)}
  />
{/if}
