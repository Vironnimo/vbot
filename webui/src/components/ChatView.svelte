<script module>
  const loadSessionListDrawer = () => import('./SessionListDrawer.svelte');
</script>

<script>
  import LazyContent from './ui/LazyContent.svelte';
  import ClaudeCodeLoginDialog from './ClaudeCodeLoginDialog.svelte';
  import ChatHeader from './chat/ChatHeader.svelte';
  import { isRunActive, createChatState } from '../lib/chatState.js';
  import ProjectScanBanner from './chat/ProjectScanBanner.svelte';
  import { t } from '$lib/i18n.js';
  import Banner from './ui/Banner.svelte';
  import EmptyState from './ui/EmptyState.svelte';
  import Button from './ui/Button.svelte';
  import { withPendingMessages } from '$lib/chatState/pendingMessages.js';
  import ChatTimeline from './ChatTimeline.svelte';
  import ChatSearchPanel from './chat/ChatSearchPanel.svelte';
  import { useNavigation } from '$lib/navigation.svelte.js';
  import { getContext, untrack } from 'svelte';
  import { provideContributions } from '$lib/contributionContext.js';
  import { listConnections, listModels } from '$lib/api.js';
  import { provideSpeechOrigin } from '$lib/speechAudio.svelte.js';
  import { parseAgentAddress } from '$lib/agentAddress.js';
  import { trackSessionOpen } from '$lib/clientMetrics.js';
  import { isChatAgent } from '$lib/agentPlacement.js';
  import { SESSION_WAITING } from '$lib/sessionActivity.js';
  import { createChatViewActivity } from './chat/view/activity.svelte.js';
  import { createChatViewLifecycle } from './chat/view/lifecycle.svelte.js';
  import { createChatViewTarget } from './chat/view/target.svelte.js';
  import { createChatViewNavigation } from './chat/view/navigation.svelte.js';
  import { createChatViewActions } from './chat/view/actions.svelte.js';
  import { createChatViewLayout } from './chat/view/layout.svelte.js';
  import { createSessionSettings } from './chat/view/sessionSettings.svelte.js';

  import ChatFooter from './chat/view/ChatFooter.svelte';
  import SessionInformation from './chat/view/SessionInformation.svelte';
  import { createChatViewComposer } from './chat/view/composer.svelte.js';
  import { createChatViewPanels } from './chat/view/panels.svelte.js';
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
    liveChatAction = null,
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
    chatState,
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
    onAgentSelected: reportAgentSelected,
    chatState,
    get loadCurrentHistory() {
      return actions.loadCurrentHistory;
    },
    get loadHistoryForSession() {
      return actions.loadHistoryForSession;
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
      return input.displayedSessionIsEmpty;
    },
    get onAgentsChanged() {
      return onAgentsChanged;
    },
    get navigateToSubAgent() {
      return navigateToSubAgent;
    },
    target,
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
    get presentation() {
      return presentation;
    },
    get boundSession() {
      return boundSession;
    },
    chatState,
    onAgentSelected: reportAgentSelected,
    get chatController() {
      return chatController;
    },
    target,
    get layout() {
      return layout;
    },
    navigation,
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
    target,
  });

  // The composer footer's Project, Model and thinking effort.
  const sessionSettings = createSessionSettings({
    sessionForKey: (key) => chatState.sessions[key],
    get historyError() {
      return chatState.historyError;
    },
    get active() {
      return active && !boundSession;
    },
    target,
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
  const navigator = useNavigation();
  let timeline = $state(null);
  let surfaceWidth = $state(0);
  // Counts the Sessions this area's drafts created; each one refreshes the
  // Session list.
  let createdSessions = $state(0);
  const componentId = $props.id();
  const chatTitleId = `${componentId}-title`;

  let sessionFilters = $state(untrack(() => initialSessionFilters));

  // A by-Project group's "+" starts a new Session in its Project with the
  // Agent it chose.
  const startSessionInProject = (projectId, agentAddress) =>
    navigation.handleNewSessionWith(agentAddress, (draft) =>
      sessionSettings.startDraftIn(draft, projectId),
    );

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
      return `${sessionsRefreshToken}:${createdSessions}:${panels.sessionEdits}`;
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
    newSession: navigation.handleNewSession,
    get otherAreaLabel() {
      return otherArea?.label;
    },
    onSessionDeleted: navigation.handleSessionDeleted,
    onSessionDeleteStarted: navigation.beginSessionDeletion,
    get onCompactionPolicyChange() {
      return chatController.applySessionCompactionPolicy;
    },
  };
  $effect(() => {
    const report = onMenuSessionsSource;
    if (!report) return;
    report(menuSessionsSource);
    return () => report(null);
  });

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

  const input = createChatViewComposer({
    chatState,
    target,
    navigation,
    actions,
    sessionSettings,
    get chatController() {
      return chatController;
    },
    get boundSession() {
      return boundSession;
    },
    get readOnly() {
      return readOnly;
    },
    get providers() {
      return providers;
    },
    get providerObservations() {
      return providerObservations;
    },
  });
  $effect(() => {
    const key = target.displayedSessionKey();
    untrack(() => chatController.syncDisplayedSession(key));
  });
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

  const panels = createChatViewPanels({
    activity,
    chatState,
    chatController,
    sessionSettings,
    target,
    search,
    navigation,
    navigator,
    chatTitleId,
    get active() {
      return active;
    },
    get interactive() {
      return interactive;
    },
    get boundSession() {
      return boundSession;
    },
    get staleGeneration() {
      return input.staleGeneration;
    },
    get newSessionDisabled() {
      return newSessionDisabled;
    },
    get initialInfoPanelOpen() {
      return initialInfoPanelOpen;
    },
    get onInfoPanelOpenChange() {
      return onInfoPanelOpenChange;
    },
  });
  const staleGeneration = $derived(input.staleGeneration);
  const searchOpen = $derived(panels.searchOpen);
  $effect(() => {
    if (!active || !activity.readySession) {
      chatController.reconcileSubAgentRows([]);
      return;
    }
    chatController.reconcileSubAgentRows(activity.toolRuns, {
      ...target.activeAddressing(),
      projectId: target.displayedSessionProjectId(),
    });
  });

  const session = $derived(target.activeSessionState);
  // Measured from before the view renders the Session: for a long History
  // kept in the page, rendering is the whole wait.
  const openedKey = $derived(active && session?.sessionId ? session.key : '');
  $effect.pre(() => {
    if (!openedKey) return;
    const shown = untrack(() =>
      trackSessionOpen(session.historyLoaded ? 'kept' : 'loaded'),
    );
    $effect(() => {
      if (session?.historyLoaded) shown();
    });
  });
  // Use this Chat area's displayed Session, including overrides. The App's
  // selection can name the other half of a split or a different Agent.
  const liveAction = $derived.by(() => {
    if (
      !liveChatAction ||
      readOnly ||
      boundSession ||
      staleGeneration ||
      !session?.historyLoaded ||
      !session.sessionId ||
      session.ownedInput ||
      !sessionSettings.view?.isPersonalChat ||
      sessionSettings.view.usesSsh
    )
      return null;
    const agent = target.activeAgent;
    const { projectId, bareAgentId } = target.activeAddressing();
    if (projectId) {
      const team = target.projectGroups.find(
        (group) => group.projectId === projectId,
      );
      if (!team?.members.some((member) => member.agent_id === bareAgentId))
        return null;
    } else if (!agent || agent.__overrideAddress || !isChatAgent(agent))
      return null;
    return liveChatAction({
      agent_id: session.agentId,
      session_id: session.sessionId,
      ...(session.historyGeneration
        ? { generation_id: session.historyGeneration }
        : {}),
    });
  });
  const displayedActivity = $derived(sessionActivity?.[session?.key ?? '']);
  $effect(() => {
    const agent = target.activeAgent;
    const selection = {
      agentId: session?.agentId || target.activeAgentAddress,
      sessionId: session?.sessionId || agent?.current_session_id || '',
    };
    untrack(() => onDisplayedSession(selection));
  });
  const contributionContext = $derived({
    agent_id: target.activeAddressing().bareAgentId ?? '',
    session_id: session?.sessionId ?? '',
    project_id: target.activeAddressing().projectId ?? '',
    run_id: session?.currentRun?.runId ?? '',
    run_active: isRunActive(session),
    has_session: Boolean(session?.sessionId),
    context_tokens: session?.contextUsage?.tokens ?? null,
    context_window: session?.contextUsage?.context_window ?? null,
    output_speed: session?.outputSpeed?.output_tokens_per_second ?? null,
    computer_id: sessionSettings.view?.execution?.computer_id ?? '',
  });
</script>

<svelte:window onkeydown={panels.handleChatShortcut} />

{#snippet sessionDrawer()}
  {#if showSessionDrawer}
    <LazyContent load={loadSessionListDrawer}>
      {#snippet children(Component)}
        <Component
          agentId={target.activeAgentAddress}
          currentSessionId={navigation.viewingSessionId ||
            target.activeAgent.current_session_id}
          reloadToken={menuSessionsSource.reloadToken}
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
      {liveAction}
      {searchOpen}
      searchDisabled={staleGeneration || !session?.sessionId}
      onSearch={panels.toggleSearch}
      infoPanelDisabled={staleGeneration}
      infoPanelOpen={!staleGeneration && panels.infoOpen}
      infoPanelId={`${componentId}-info`}
      infoToggleId={`${componentId}-info-toggle`}
      infoRunningCount={staleGeneration ? 0 : panels.runningCount}
      onToggleInfoPanel={panels.toggleInfo}
    />
  {:else if onOpenFull && !staleGeneration}
    <div class="chat-view__embed-header">
      <Button
        variant="tertiary"
        disabled={Boolean(input.pinnedGeneration && !session?.historyLoaded)}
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
              disabled={chatState.loadingHistory || !session?.historyLoaded}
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
        class:chat-view__surface--info-open={panels.infoOpen || searchOpen}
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
            timelineItems={withPendingMessages(
              activity.timelineItems,
              session,
              actions.sending,
            )}
            sessionKey={session?.key ?? ''}
            historyGeneration={session?.historyGeneration ?? ''}
            currentRun={session?.currentRun ?? null}
            runRetry={input.runRetry}
            agentName={target.activeAgent.name}
            {chatWorkingMode}
            {presentation}
            {readOnly}
            loadingHistory={layout.historyLoadingFeedbackVisible}
            historyLoaded={session?.historyLoaded ??
              !target.activeAddressing().sessionId}
            transientCards={actions.transientCards}
            submittedTurnScrollKey={actions.submittedTurnScrollKey}
            onScrollbarWidthChange={(width) => {
              layout.chatScrollbarWidth = width;
            }}
            followSessionRequest={navigation.subAgentLinkFollowRequest}
            hasOlderHistory={session?.hasOlderHistory === true}
            olderHistoryError={session?.olderHistoryError}
            loadingOlderHistory={session?.loadingOlderHistory === true}
            subAgentStatuses={chatState.subAgentStatuses}
            backgroundCommandStatuses={session?.backgroundCommandStatuses}
            commandStatuses={activity.commandStatuses}
            sessionWaiting={displayedActivity?.state === SESSION_WAITING}
            sessionWorkStartedAt={displayedActivity?.workStartedAt ?? null}
            sessionWorkSpanId={displayedActivity?.workSpanId ?? null}
            onLoadOlder={actions.loadOlderHistory}
            onLoadRunHistory={(gap) =>
              chatController.loadRunHistory(session, gap)}
            runHistoryError={(gap) =>
              chatController.runHistoryError(session, gap)}
            onLoadToolCall={(call) =>
              chatController.loadToolCall(session, call)}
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
              chatController.controlRun(session, 'background_tool', {
                runId,
                toolCallId,
              })}
            onCancelSubAgent={actions.handleCancelSubAgent}
            messageEditingDisabledReason={actions.messageEditingDisabledReason}
            onEditMessage={actions.handleEditMessage}
            onChooseModel={!readOnly && input.settingsControl
              ? () => input.settingsControl?.openModelPicker()
              : null}
            onClaudeCodeLogin={readOnly ? null : input.openClaudeCodeLogin}
          />
        </div>

        <ChatFooter
          {active}
          {interactive}
          {boundSession}
          {readOnly}
          {composerAvailable}
          {chatState}
          {input}
          {activity}
          {actions}
          {target}
          {navigation}
          {layout}
          {sessionSettings}
          {contributionContext}
          {agentSecretsRefreshToken}
          {channelsRefreshToken}
          {projects}
          {projectsLoaded}
          {subscribeAgentRenames}
          {getUIContext}
          {hasConnectedProvider}
          {onConnectProvider}
          {onPickModel}
          approvalRequests={permissionApprovals?.requests ?? []}
        />
        {#if searchOpen}
          <ChatSearchPanel
            bind:this={panels.searchPanel}
            {search}
            agentName={target.activeAgent.name}
            narrow={surfaceWidth > 0 && surfaceWidth < 740}
            onChoose={(hit) =>
              search.select(hit, (dest, current) =>
                timeline?.revealSearchHit(dest, current),
              )}
            onClose={panels.closeSearch}
          />
        {/if}
        {#if !boundSession}
          <SessionInformation
            {panels}
            {active}
            {interactive}
            {componentId}
            {chatState}
            {activity}
            {actions}
            {target}
            {navigation}
            {chatController}
            {subAgentOtherArea}
          />
        {/if}
      </div>
    </div>
  {/if}
</section>

{#if active && input.claudeLoginOpen}
  <ClaudeCodeLoginDialog
    auth={input.claudeAuth}
    onClose={input.closeClaudeCodeLogin}
  />
{/if}
