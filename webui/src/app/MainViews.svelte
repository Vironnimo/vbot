<script module>
  const loadExtensionPage = () => import('../components/ExtensionPage.svelte');
  const loadAgentsView = () => import('../components/AgentsView.svelte');
  export const loadTerminalsView = () =>
    import('../components/TerminalsView.svelte');
  const loadProjectsView = () => import('../components/ProjectsView.svelte');
  const loadCalendarView = () => import('../components/CalendarView.svelte');
  const loadCronView = () => import('../components/CronView.svelte');
  const loadSkillsView = () => import('../components/skills/SkillsView.svelte');
  const loadSettingsView = () => import('../components/SettingsView.svelte');
  const loadStatisticsView = () =>
    import('../components/StatisticsView.svelte');
</script>

<script>
  import { t } from '$lib/i18n.js';
  import { useNavigation } from '$lib/navigation.svelte.js';
  import { useAutosaveContext } from '$lib/autosave.js';
  import { dateTimePrefs } from '$lib/dateTimePrefs.svelte.js';
  import LazyContent from '../components/ui/LazyContent.svelte';
  import Modal from '../components/ui/Modal.svelte';

  let {
    appControllerState,
    serverUnavailable,
    setup,
    selection,
    desktop,
    schedules,
    extensions,
    chatNavigation,
    openView,
    navigateToSettingsPanel,
    navigateToAgentDefaults,
    extensionProfile = $bindable(),
    settingsScrollPosition = $bindable(),
    terminalsView = $bindable(),
    settingsView = $bindable(),
    cronNewJobDraft = $bindable(),
  } = $props();

  const navigator = useNavigation();
  const autosave = useAutosaveContext();
  const activeViewId = $derived(navigator.location.view);

  // Another view chose a different Agent: Chat follows the shared selection
  // when it is shown next instead of returning to its old place.
  const selectAgentFromView = (agentOrId) => {
    const agentId =
      typeof agentOrId === 'string' ? agentOrId : (agentOrId?.id ?? '');
    if (agentId && agentId !== selection.selectedAgentId) {
      navigator.forget('chat');
    }
    selection.selectAgent(agentId);
  };

  function editExtensionAgent(agentId, options) {
    const revision = navigator.location.revision;
    autosave.requestTransition(() => {
      if (revision === navigator.location.revision) {
        extensionProfile = { agentId, ...options, revision };
      }
    });
  }

  // Reopen the last Chat place only when that Agent was already selected.
  const openAgentChat = (agentId) => {
    if (!agentId) return false;
    selectAgentFromView(agentId);
    return openView('chat');
  };

  const openCronJobFromCalendar = (jobId) =>
    navigator.navigate('cron', typeof jobId === 'string' ? [jobId] : []);

  const rememberSettingsScrollPosition = (position) => {
    settingsScrollPosition = position;
  };

  // Deep-link to the System Prompt editor in Agents with a given Agent's
  // scope; it falls back to the default scope when that scope does not exist.
  const navigateToAgentPromptScope = (agentId) =>
    navigator.navigate('agents', [
      '~system-prompt',
      'edit',
      ...(agentId ? [`agent:${agentId}`] : []),
    ]);

  // Deep-link to one Skill's page in the Skills manager, seen from an Agent.
  const navigateToAgentSkill = (agentId, skillId) =>
    navigator.navigate('skills', [`agent:${agentId}`, skillId]);

  const navigateToProjectSkill = (projectId, skillId) =>
    navigator.navigate('skills', [`project:${projectId}`, skillId]);
</script>

{#if activeViewId.startsWith('extension:')}
  {@const page = extensions.extensionPages.find(
    (item) => item.route === activeViewId,
  )}
  <LazyContent load={loadExtensionPage}>
    {#snippet children(Component)}
      <Component
        descriptor={page}
        apiCapabilities={extensions.apiCapabilities}
        navigation={navigator.view(activeViewId)}
        theme={{ ...extensions.extensionPageTheme }}
        locale={setup.settings?.appearance?.language ?? 'en'}
        timezone={dateTimePrefs.timeZone}
        subscribeInvalidations={extensions.subscribeInvalidations}
        onToast={(message, variant) =>
          desktop.showToast({ title: message, variant })}
        onOpenSession={(address) => chatNavigation.openSessionLink(address)}
        onOpenAgent={editExtensionAgent}
      />
    {/snippet}
  </LazyContent>
  {#if extensionProfile && extensionProfile.revision === navigator.location.revision}
    {#key extensionProfile}
      <Modal
        title={t('agents.profile.edit')}
        size="xl"
        variant="sheet"
        onClose={() =>
          autosave.requestTransition(() => (extensionProfile = null))}
      >
        {#snippet body()}
          <LazyContent load={loadAgentsView}>
            {#snippet children(Component)}
              <Component
                profile={extensionProfile}
                agentsRefreshToken={selection.agentsRefreshToken}
                memoriesRefreshToken={appControllerState.memoriesRefreshToken}
                modelsRefreshToken={appControllerState.modelsRefreshToken}
                projectsRefreshToken={appControllerState.projectsRefreshToken}
                skillsRefreshToken={appControllerState.skillsRefreshToken}
                onToast={desktop.showToast}
                onNavigateToSettingsPanel={navigateToSettingsPanel}
                onNavigateToAgentPrompt={navigateToAgentPromptScope}
                onOpenSkill={navigateToAgentSkill}
              />
            {/snippet}
          </LazyContent>
        {/snippet}
      </Modal>
    {/key}
  {/if}
{:else if activeViewId === 'agents'}
  <LazyContent load={loadAgentsView}>
    {#snippet children(Component)}
      <Component
        navigation={navigator.view('agents')}
        sharedSelectedAgentId={selection.selectedAgentId}
        onAgentsChanged={selection.refreshAgents}
        onAgentSelected={selectAgentFromView}
        onOpenChat={openAgentChat}
        onOpenInSplit={(agentAddress) =>
          chatNavigation.openInSplit({ agentAddress })}
        onToast={desktop.showToast}
        onNavigateToSettingsPanel={navigateToSettingsPanel}
        onNavigateToAgentPrompt={navigateToAgentPromptScope}
        onOpenSkill={navigateToAgentSkill}
        subscribeAgentRenames={selection.subscribeAgentRenames}
        agentsRefreshToken={selection.agentsRefreshToken}
        memoriesRefreshToken={appControllerState.memoriesRefreshToken}
        modelsRefreshToken={appControllerState.modelsRefreshToken}
        projectsRefreshToken={appControllerState.projectsRefreshToken}
        skillsRefreshToken={appControllerState.skillsRefreshToken}
      />
    {/snippet}
  </LazyContent>
{:else if activeViewId === 'terminals'}
  <LazyContent load={loadTerminalsView}>
    {#snippet children(Component)}
      <Component
        bind:this={terminalsView}
        navigation={navigator.view('terminals')}
        terminalsRefreshToken={appControllerState.terminalsRefreshToken}
        {serverUnavailable}
        onToast={desktop.showToast}
        onOpenSession={chatNavigation.navigateToSession}
      />
    {/snippet}
  </LazyContent>
{:else if activeViewId === 'projects'}
  <LazyContent load={loadProjectsView}>
    {#snippet children(Component)}
      <Component
        navigation={navigator.view('projects')}
        selectedProjectId={selection.managedProjectId}
        memoriesRefreshToken={appControllerState.memoriesRefreshToken}
        onProjectSelected={selection.selectManagedProject}
        onToast={desktop.showToast}
        onNavigateToSettingsPanel={navigateToSettingsPanel}
        onOpenSkill={navigateToProjectSkill}
        agentsRefreshToken={selection.agentsRefreshToken}
        modelsRefreshToken={appControllerState.modelsRefreshToken}
        projectsRefreshToken={appControllerState.projectsRefreshToken}
        skillsRefreshToken={appControllerState.skillsRefreshToken}
      />
    {/snippet}
  </LazyContent>
{:else if activeViewId === 'calendar'}
  <LazyContent load={loadCalendarView}>
    {#snippet children(Component)}
      <Component
        navigation={navigator.view('calendar')}
        onToast={desktop.showToast}
        {serverUnavailable}
        calendarRefreshToken={appControllerState.calendarRefreshToken}
        cronRefreshToken={appControllerState.cronRefreshToken}
        subscribeAgentRenames={selection.subscribeAgentRenames}
        agentsRefreshToken={selection.agentsRefreshToken}
        projectsRefreshToken={appControllerState.projectsRefreshToken}
        onOpenCronJob={openCronJobFromCalendar}
        onOpenSession={chatNavigation.navigateToSession}
      />
    {/snippet}
  </LazyContent>
{:else if activeViewId === 'cron'}
  <LazyContent load={loadCronView}>
    {#snippet children(Component)}
      <Component
        navigation={navigator.view('cron')}
        modelsRefreshToken={appControllerState.modelsRefreshToken}
        subscribeAgentRenames={selection.subscribeAgentRenames}
        bind:newJobDraft={cronNewJobDraft}
        scheduleActivity={schedules.jobs}
        activityError={schedules.error}
        onRefreshActivity={schedules.refresh}
        onOpenSession={chatNavigation.navigateToSession}
        onToast={desktop.showToast}
        {serverUnavailable}
        cronRefreshToken={appControllerState.cronRefreshToken}
        agentsRefreshToken={selection.agentsRefreshToken}
        projectsRefreshToken={appControllerState.projectsRefreshToken}
      />
    {/snippet}
  </LazyContent>
{:else if activeViewId === 'skills'}
  <LazyContent load={loadSkillsView}>
    {#snippet children(Component)}
      <Component
        navigation={navigator.view('skills')}
        onToast={desktop.showToast}
        settings={setup.settings}
        onSettingsCommit={setup.acceptEditorSettings}
        onOpenSession={chatNavigation.navigateToSession}
        skillsRefreshToken={appControllerState.skillsRefreshToken}
        agentsRefreshToken={selection.agentsRefreshToken}
        projectsRefreshToken={appControllerState.projectsRefreshToken}
      />
    {/snippet}
  </LazyContent>
{:else if activeViewId === 'settings'}
  <LazyContent load={loadSettingsView}>
    {#snippet children(Component)}
      <Component
        bind:this={settingsView}
        navigation={navigator.view('settings')}
        onSettingsCommit={setup.acceptEditorSettings}
        onNavigateToAgentDefaults={navigateToAgentDefaults}
        providerAuthEvent={appControllerState.providerAuthEvent}
        onToast={desktop.showToast}
        agents={selection.agents}
        projects={selection.projects}
        desktopCapabilities={desktop.desktopCapabilities}
        desktopVoice={desktop.desktopVoice}
        desktopZoom={desktop.desktopZoom}
        quickChatRevision={desktop.quickChatRevision}
        debugTracesRefreshToken={appControllerState.debugTracesRefreshToken}
        onOpenSetupGuide={setup.reopenOnboarding}
        modelsRefreshToken={appControllerState.modelsRefreshToken}
        recallIndexStatus={appControllerState.recallIndexStatus}
        backgroundActivity={appControllerState.backgroundActivity}
        secretStore={appControllerState.secretStore}
        clientsRefreshToken={appControllerState.clientsRefreshToken}
        devicesRefreshToken={appControllerState.devicesRefreshToken}
        credentialsRefreshToken={appControllerState.credentialsRefreshToken}
        agentSecretsRefreshToken={appControllerState.agentSecretsRefreshToken}
        channelsRefreshToken={appControllerState.channelsRefreshToken}
        archiveRefreshToken={appControllerState.archiveRefreshToken}
        agentsRefreshToken={selection.agentsRefreshToken}
        projectsRefreshToken={appControllerState.projectsRefreshToken}
        sessionsRefreshToken={appControllerState.sessionsRefreshToken}
        skillsRefreshToken={appControllerState.skillsRefreshToken}
        onOpenSession={chatNavigation.navigateToSession}
        initialScrollPosition={settingsScrollPosition}
        onScrollPositionChange={rememberSettingsScrollPosition}
        subscribeExtensionInvalidations={extensions.subscribeInvalidations}
      />
    {/snippet}
  </LazyContent>
{:else if activeViewId === 'statistics'}
  <LazyContent load={loadStatisticsView}>
    {#snippet children(Component)}
      <Component
        navigation={navigator.view('statistics')}
        refreshToken={appControllerState.statisticsRefreshToken}
      />
    {/snippet}
  </LazyContent>
{/if}
