<script>
  import '../styles/settings.css';
  import '$lib/i18n/installViews.js';
  import '../styles/agents.css';
  import { canDeleteAgent, privateAgents } from '$lib/agentPlacement.js';
  import { untrack } from 'svelte';
  import { deleteAgent, getSettings } from '$lib/api.js';
  import { buildAgentTargetCatalog } from '$lib/agentForm.js';
  import { permanentDeleteNotice } from '$lib/archiveView.js';
  import { useAutosaveContext } from '$lib/autosave.js';
  import { writeClipboardText } from '$lib/clipboard.js';
  import { t } from '$lib/i18n.js';
  import {
    createStandaloneNavigation,
    subNavigation,
  } from '$lib/navigation.svelte.js';

  import AgentCreateModal from './agents/AgentCreateModal.svelte';
  import AgentEditor from './agents/AgentEditor.svelte';
  import AgentSharedDefaults, {
    DEFAULTS_SECTIONS,
  } from './agents/AgentSharedDefaults.svelte';
  import { createAgentCatalogs } from './agents/catalogs.svelte.js';
  import { createAgentRoster } from './agents/roster.svelte.js';
  import Banner from './ui/Banner.svelte';
  import Button from './ui/Button.svelte';
  import ConfirmDialog from './ui/ConfirmDialog.svelte';
  import ArchiveDeleteOption from './archive/ArchiveDeleteOption.svelte';
  import AgentListPane from './agents/AgentListPane.svelte';
  import LazyContent from './ui/LazyContent.svelte';
  import { useViewMemory } from '$lib/viewMemory.svelte.js';

  const noop = () => {};
  // The shared defaults place. Agent ids are letters, digits, hyphens and
  // underscores, so it never names an Agent.
  const DEFAULTS_PLACE = '~defaults';
  // The System Prompt place; the System Prompt editor owns the rest of it.
  const SYSTEM_PROMPT_PLACE = '~system-prompt';
  const loadSystemPromptView = () => import('./SystemPromptView.svelte');
  const autosaveContext = useAutosaveContext();
  let {
    // The place is the shown Agent (`[agentId]`), the shared defaults
    // (`['~defaults']`, or `['~defaults', <section>]` for its
    // `compaction`, `tool_loading` or `permission_rules` section) or the
    // System Prompt (`['~system-prompt', ...]`, the rest being the System
    // Prompt editor's place); an empty place shows the shared selected Agent.
    navigation = createStandaloneNavigation(),
    // Seeds the empty place; the place decides what the view shows.
    sharedSelectedAgentId = '',
    // An explicit profile keeps the editor on this identity inside its owning view.
    profile = null,
    onAgentsChanged,
    onAgentSelected,
    // Shows the Agent's Chat (its list row's Open chat).
    onOpenChat = noop,
    // Shows the Agent's Chat beside the Chat area shown now (its list row's
    // Open in split view).
    onOpenInSplit = noop,
    onToast = noop,
    onNavigateToSettingsPanel = noop,
    onNavigateToAgentPrompt = noop,
    // Opens a Skill's page in the Skills manager: (agentId, skillId).
    onOpenSkill = noop,
    // Calls the listener with (oldId, newId) when an Agent's id changes,
    // before the roster reloads; returns the unsubscribe function.
    subscribeAgentRenames = null,
    modelsRefreshToken = 0,
    projectsRefreshToken = 0,
    agentsRefreshToken = 0,
    memoriesRefreshToken = 0,
    skillsRefreshToken = 0,
  } = $props();
  // The host keys each editor by its immutable opening request. Deferred writes
  // continue to name the original identity even while the host is replacing it.
  const boundProfile = untrack(() => profile);
  let defaultsPlace = $state.raw(null);
  const sharedDefaultsOpen = $derived(Boolean(defaultsPlace));
  let systemPromptOpen = $state(false);
  // A pinned pane (shared defaults, System Prompt) replaces the Agent editor.
  const pinnedPaneOpen = $derived(sharedDefaultsOpen || systemPromptOpen);
  const systemPromptNavigation = subNavigation(
    () => navigation,
    SYSTEM_PROMPT_PLACE,
  );

  function navigateFromAgent(panelId) {
    if (boundProfile) return onNavigateToSettingsPanel(panelId);
    if (panelId === 'defaults' || DEFAULTS_SECTIONS.includes(panelId))
      return navigation.navigate([
        DEFAULTS_PLACE,
        ...(DEFAULTS_SECTIONS.includes(panelId) ? [panelId] : []),
      ]);
    return onNavigateToSettingsPanel(panelId);
  }

  // The Agents view starts a revisit from the roster and catalogs it showed
  // last and refreshes them silently (lib/viewMemory.svelte.js). A bound
  // profile editor reads its own Agent and keeps nothing.
  const memory = useViewMemory('agents');
  const remembered = boundProfile ? undefined : memory.read();
  // The Agent whose deletion awaits confirmation, and the one being deleted.
  let deleteCandidate = $state(null);
  // Whether the confirmed deletion skips the Archive.
  let deletePermanently = $state(false);
  let deletingAgentId = $state('');
  let isCreateModalOpen = $state(false);
  let createPlacement = $state({ kind: 'chat' });
  let loadError = $state('');
  // The global agent defaults, fetched once when the create modal opens so it can
  // label its inherit options from the live global default (an agent's
  // "effective" does not exist yet at create time). Empty object on failure.
  let createModalAgentDefaults = $state({});
  const catalogs = createAgentCatalogs(remembered, () => ({
    models: modelsRefreshToken,
    projects: projectsRefreshToken,
    agents: agentsRefreshToken,
    skills: skillsRefreshToken,
  }));
  const roster = createAgentRoster({
    boundProfile,
    remembered,
    readTarget: () => navigation.place[0] ?? '',
    sharedSelection: () => sharedSelectedAgentId,
    refreshToken: () => agentsRefreshToken,
    onAgentsChanged: (...args) => onAgentsChanged?.(...args),
    onAgentSelected: (agent) => onAgentSelected?.(agent),
    onToast: (notice) => onToast(notice),
    subscribeAgentRenames: (follow) => subscribeAgentRenames?.(follow),
    setLoadError: (message) => (loadError = message),
  });
  const agents = $derived(roster.agents);
  const selectedAgent = $derived(roster.selectedAgent);
  const selectedAgentId = $derived(roster.selectedAgentId);
  let availableAgentTargets = $derived(
    buildAgentTargetCatalog({
      identityAgents: roster.delegationAgents,
      projectTeams: catalogs.projectTeams,
    }),
  );

  // Place -> shown pane and Agent. Before the first roster read, the read
  // resolves the place itself. An Agent the roster does not know yet (a
  // rename or a new Agent from elsewhere) waits for a roster read, which
  // shows it or falls back and corrects the entry.
  $effect(() => {
    const place = navigation.place;
    const [target = ''] = place;
    untrack(() => {
      if (boundProfile) return;
      systemPromptOpen = target === SYSTEM_PROMPT_PLACE;
      defaultsPlace = target === DEFAULTS_PLACE ? place : null;
      if (pinnedPaneOpen || !roster.loaded) return;
      roster.selectFromPlace(target);
      if (!target) showSelectionInPlace();
    });
  });

  // Shown Agent -> place. A roster read that showed another Agent (the place
  // named a deleted or unknown one, or was empty) and a rename correct the
  // current entry.
  $effect(() => {
    const agentId = selectedAgentId;
    const settled = roster.loaded && !roster.refreshing && !pinnedPaneOpen;
    if (boundProfile || !settled) return;
    untrack(() => showSelectionInPlace(agentId));
  });

  function showSelectionInPlace(agentId = selectedAgentId) {
    if (pinnedPaneOpen || (navigation.place[0] ?? '') === agentId) return;
    navigation.replace(agentId ? [agentId] : []);
  }

  $effect(() => {
    if (boundProfile || !roster.loaded) return;
    memory.write({
      ...roster.snapshot(),
      ...catalogs.snapshot(),
    });
  });

  function openCreateModal(placement = { kind: 'chat' }) {
    return autosaveContext.requestTransition(() => {
      createPlacement = placement?.kind ? placement : { kind: 'chat' };
      return openCreateModalAfterSave();
    });
  }

  async function openCreateModalAfterSave() {
    // Fetch the global agent defaults so the modal can label its inherit options.
    // Best-effort: an empty object (fetch failure) makes the modal render the
    // absent-case labels.
    createModalAgentDefaults = {};

    isCreateModalOpen = true;
    try {
      const result = await getSettings();
      const defaults = result?.defaults?.agent;
      createModalAgentDefaults =
        defaults && typeof defaults === 'object' ? defaults : {};
    } catch {
      createModalAgentDefaults = {};
    }
  }

  // Showing the new Agent is a step. Creation also emits a roster
  // invalidation; whichever roster read lands last shows the Agent the place
  // names.
  async function handleAgentCreated(agentId) {
    isCreateModalOpen = false;
    navigation.navigate([agentId]);
    await roster.load();
  }

  function stillListed(candidate) {
    return (
      candidate?.created_at &&
      agents.some(
        (agent) =>
          agent.id === candidate.id &&
          agent.created_at === candidate.created_at,
      )
    );
  }

  $effect(() => {
    if (deleteCandidate && !stillListed(deleteCandidate))
      deleteCandidate = null;
  });

  // Every deletion, from a list row or the editor, is confirmed first.
  function requestAgentDelete(agent) {
    if (
      !stillListed(agent) ||
      !canDeleteAgent(agent, agents) ||
      deletingAgentId
    )
      return;
    deletePermanently = false;
    deleteCandidate = {
      id: agent.id,
      name: agent.name,
      created_at: agent.created_at,
    };
  }

  // A deleted shown Agent: the roster read falls back to another Agent and
  // corrects the entry.
  async function confirmAgentDelete() {
    const agent = deleteCandidate;
    const permanent = deletePermanently;
    deleteCandidate = null;
    if (!stillListed(agent) || deletingAgentId) return;
    deletingAgentId = agent.id;
    try {
      const result = await deleteAgent(
        agent.id,
        { permanent },
        { expected_incarnation: agent.created_at },
      );
      if (permanent) {
        const notice = permanentDeleteNotice(
          result,
          t('agents.deletedPermanently'),
        );
        onToast({ title: notice.text, variant: notice.variant });
      } else {
        onToast({ title: t('agents.deleted'), variant: 'success' });
      }
      await roster.load({ showLoading: false });
    } catch (error) {
      onToast({
        title: t('agents.deleteError'),
        message: deleteErrorText(error),
        variant: 'error',
      });
    } finally {
      deletingAgentId = '';
    }
  }

  // The server's refusals name internal references; say what the user can do.
  function deleteErrorText(error) {
    const member = agents.find(
      (agent) => agent.id === error?.details?.data?.agent_id,
    );
    if (error?.code === 'agent_in_use')
      return member
        ? t('agents.deleteInUseMember', { name: member.name || member.id })
        : t('agents.deleteInUse');
    if (error?.code === 'agent_busy')
      return member
        ? t('agents.deleteBusyMember', { name: member.name || member.id })
        : t('agents.deleteBusy');
    if (error?.code === 'last_agent') return t('errors.minimumAgents');
    return error?.message || '';
  }

  async function copyAgentId(agentId) {
    try {
      await writeClipboardText(agentId);
      onToast({
        title: t('agents.menu.idCopied', { id: agentId }),
        variant: 'success',
      });
    } catch {
      onToast({ title: t('agents.menu.copyFailed'), variant: 'error' });
    }
  }
</script>

{#snippet catalogWarnings(toolsOnly = false)}
  {#each Object.entries(catalogs.errors) as [name, error] (name)}
    {#if !toolsOnly || name === 'tools'}
      <Banner variant="error" role="alert">
        {name === 'tools'
          ? t('agents.toolsUnavailable')
          : name === 'skills'
            ? t('agents.skillsUnavailable')
            : t('agents.modelsUnavailable')}
        {error}
        <Button variant="tertiary" onClick={() => catalogs.loadCatalog(name)}
          >{t('common.retry')}</Button
        >
      </Banner>
    {/if}
  {/each}
{/snippet}

<section
  class="agents-view"
  class:view={!boundProfile}
  class:active={!boundProfile}
  aria-label={boundProfile ? t('agents.profile.edit') : undefined}
  aria-labelledby={boundProfile ? undefined : 'agents-list-title'}
>
  <div class="agents-layout">
    {#if !boundProfile}<AgentListPane
        {agents}
        projects={catalogs.projects}
        selectedAgentId={pinnedPaneOpen ? '' : selectedAgentId}
        {sharedDefaultsOpen}
        onOpenSharedDefaults={() => navigation.navigate([DEFAULTS_PLACE])}
        {systemPromptOpen}
        onOpenSystemPrompt={() => navigation.navigate([SYSTEM_PROMPT_PLACE])}
        isLoading={roster.loading}
        isReordering={roster.reordering || roster.incomplete}
        onSelect={(agentId) => navigation.navigate([agentId])}
        onCreate={openCreateModal}
        onReorder={roster.reorder}
        onReorderInteractionChange={roster.setReorderActive}
        {deletingAgentId}
        {onOpenChat}
        {onOpenInSplit}
        onCopyId={(agentId) => void copyAgentId(agentId)}
        onDelete={requestAgentDelete}
      />
    {/if}
    <div class="agent-editor-host" hidden={pinnedPaneOpen}>
      {#if !boundProfile && !roster.loaded}
        <!-- Without a roster the editor would show the create form for a
          moment before the selected Agent replaces it. -->
        {#if loadError}
          <Banner variant="error" role="alert">{loadError}</Banner>
        {:else}<p class="agents-view__list-state loading-delayed" role="status">
            {t('common.loading')}
          </p>{/if}
      {:else if roster.incomplete && selectedAgentId && !selectedAgent}
        <Banner variant="error" role="alert">{t('agents.loadError')}</Banner>
      {:else if boundProfile && !selectedAgent}
        {#if loadError}
          <Banner variant="error" role="alert">{loadError}</Banner>
        {:else}<p class="agents-view__list-state" role="status">
            {t('common.loading')}
          </p>{/if}
      {:else}
        {#key roster.editorKey}
          <AgentEditor
            agent={selectedAgent}
            unavailable={roster.unavailable}
            standaloneProfile={Boolean(boundProfile)}
            {agents}
            onPlacementChanged={() => roster.load({ showLoading: false })}
            isDeleting={Boolean(selectedAgent) &&
              deletingAgentId === selectedAgent.id}
            availableModels={catalogs.models}
            availableConnections={catalogs.connections}
            availableTools={catalogs.tools}
            skillCatalog={catalogs.skills}
            {availableAgentTargets}
            delegationAgents={roster.delegationAgents}
            agentTargetCatalogError={roster.profileTargetError ||
              catalogs.targetError}
            projectOptions={catalogs.projects}
            projectCatalogError={catalogs.projectError}
            {loadError}
            {catalogWarnings}
            onAgentUpdated={roster.update}
            onAgentRenamed={roster.rename}
            onAgentCreated={handleAgentCreated}
            onDeleteRequested={requestAgentDelete}
            {onToast}
            onNavigateToSettingsPanel={navigateFromAgent}
            {onNavigateToAgentPrompt}
            onSkillsChanged={catalogs.loadSkills}
            {onOpenSkill}
            {memoriesRefreshToken}
            onModelDropdownOpenChange={catalogs.trackPickerOpen}
          />
        {/key}
      {/if}
    </div>

    <AgentSharedDefaults
      place={defaultsPlace}
      {catalogWarnings}
      availableTools={catalogs.tools}
      {modelsRefreshToken}
      {onToast}
      loadAgents={roster.load}
      onBack={() => navigation.up(selectedAgentId ? [selectedAgentId] : [])}
    />

    {#if systemPromptOpen}
      <div class="agent-shared-pane">
        <LazyContent load={loadSystemPromptView}>
          {#snippet children(Component)}
            <Component
              navigation={systemPromptNavigation}
              {subscribeAgentRenames}
              {onToast}
              {agentsRefreshToken}
            />
          {/snippet}
        </LazyContent>
      </div>
    {/if}
  </div>

  {#if deleteCandidate}
    {@const members = privateAgents(agents, deleteCandidate.id)}
    <ConfirmDialog
      title={deletePermanently
        ? t('agents.deletePermanentConfirmTitle', {
            name: deleteCandidate.name || deleteCandidate.id,
          })
        : t('agents.deleteConfirmTitle', {
            name: deleteCandidate.name || deleteCandidate.id,
          })}
      body={[
        deletePermanently
          ? t('agents.deletePermanentConfirm')
          : t('agents.deleteConfirm'),
        members.length
          ? t('agents.deleteConfirmPrivate', {
              names: members.map((agent) => agent.name || agent.id).join(', '),
            })
          : '',
      ]
        .filter(Boolean)
        .join(' ')}
      confirmLabel={deletePermanently
        ? t('archive.deletePermanently')
        : t('common.delete')}
      onConfirm={confirmAgentDelete}
      onCancel={() => (deleteCandidate = null)}
    >
      {#snippet bodyExtra()}
        <ArchiveDeleteOption
          permanent={deletePermanently}
          onChange={(next) => (deletePermanently = next)}
        />
      {/snippet}
    </ConfirmDialog>
  {/if}

  {#if isCreateModalOpen}
    <AgentCreateModal
      {agents}
      initialPlacement={createPlacement}
      availableModels={catalogs.models}
      availableConnections={catalogs.connections}
      onModelDropdownOpenChange={catalogs.trackPickerOpen}
      agentDefaults={createModalAgentDefaults}
      onCreated={handleAgentCreated}
      onClose={() => {
        isCreateModalOpen = false;
      }}
      {onToast}
    />
  {/if}
</section>
