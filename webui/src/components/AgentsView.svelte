<script>
  import '../styles/settings.css';
  import '$lib/i18n/installViews.js';
  import '../styles/agents.css';
  import { SvelteMap, SvelteSet } from 'svelte/reactivity';
  import { canDeleteAgent, privateAgents } from '$lib/agentPlacement.js';
  import { identityAgentRename } from '$lib/agentAddress.js';
  import { onDestroy, onMount, tick, untrack } from 'svelte';

  import {
    deleteAgent,
    getAgent,
    getSettings,
    listAgents,
    listConnections,
    listModels,
    listProjects,
    listTools,
    reorderAgents,
    skillInventory,
  } from '$lib/api.js';
  import { agentProfileParams } from '$lib/agentProfileBinding.js';
  import { buildAgentTargetCatalog } from '$lib/agentForm.js';
  import { permanentDeleteNotice } from '$lib/archiveView.js';
  import { useAutosaveContext } from '$lib/autosave.js';
  import { writeClipboardText } from '$lib/clipboard.js';
  import { createAgentTargetCatalogLoader } from '$lib/agentTargetOptions.js';
  import { t } from '$lib/i18n.js';
  import { createModelCatalogLoader } from '$lib/modelSelection.js';
  import {
    createStandaloneNavigation,
    subNavigation,
  } from '$lib/navigation.svelte.js';

  import AgentCreateModal from './agents/AgentCreateModal.svelte';
  import AgentEditor from './agents/AgentEditor.svelte';
  import { bindSkillOwners } from './skills/skillsView.js';
  import SettingsDefaultsPanel from './settings/SettingsDefaultsPanel.svelte';
  import SettingsCompactionPanel from './settings/SettingsCompactionPanel.svelte';
  import SettingsToolLoadingPanel from './settings/SettingsToolLoadingPanel.svelte';
  import InfoHint from './ui/InfoHint.svelte';
  import SettingsPermissionRulesPanel from './settings/SettingsPermissionRulesPanel.svelte';
  import SettingsRefuseApprovalsToggle from './settings/SettingsRefuseApprovalsToggle.svelte';
  import SettingsAgentAccessPanel from './settings/SettingsAgentAccessPanel.svelte';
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
  const DEFAULTS_SECTIONS = ['tool_loading', 'permission_rules', 'compaction'];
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
  const profileBinding = () => boundProfile;
  let explicitAgent = $state(null);
  let relatedAgents = $state([]);
  let profileTargetError = $state('');
  let profileTargetRequest = 0;
  let sharedDefaultsOpen = $state(false);
  let systemPromptOpen = $state(false);
  // A pinned pane (shared defaults, System Prompt) replaces the Agent editor.
  const pinnedPaneOpen = $derived(sharedDefaultsOpen || systemPromptOpen);
  const systemPromptNavigation = subNavigation(
    () => navigation,
    SYSTEM_PROMPT_PLACE,
  );
  let sharedSettings = $state(null);
  let sharedSettingsError = $state('');
  let sharedSettingsLoading = $state(false);
  let sharedContent = $state(null);
  let defaultsRequestId = 0;
  let defaultsShowRequestId = 0;
  let destroyed = false;

  // Shows the shared defaults, scrolled to the section the place names (the
  // jump links inside the pane only scroll).
  async function showSharedDefaults(panelId) {
    const requestId = ++defaultsShowRequestId;
    sharedDefaultsOpen = true;
    if (!sharedSettings) await loadSharedSettings();
    await tick();
    if (destroyed || requestId !== defaultsShowRequestId || !sharedDefaultsOpen)
      return;
    if (DEFAULTS_SECTIONS.includes(panelId)) jumpToDefaultsSection(panelId);
    else sharedContent?.scrollTo?.({ top: 0 });
  }

  function jumpToDefaultsSection(panelId) {
    sharedContent
      ?.querySelector(`[data-settings-section="${panelId}"]`)
      ?.scrollIntoView?.({ block: 'start' });
  }

  async function loadSharedSettings() {
    const requestId = ++defaultsRequestId;
    sharedSettingsLoading = true;
    sharedSettingsError = '';
    try {
      const result = await getSettings();
      if (!destroyed && requestId === defaultsRequestId)
        sharedSettings = result;
    } catch (error) {
      if (!destroyed && requestId === defaultsRequestId)
        sharedSettingsError = viewErrorMessage(error, t('settings.loadError'));
    } finally {
      if (!destroyed && requestId === defaultsRequestId)
        sharedSettingsLoading = false;
    }
  }

  function commitSharedAgentDefaults(nextSettings, fields) {
    // Each editor's response can predate a separate Shared defaults save.
    const agent = { ...sharedSettings.defaults?.agent };
    for (const field of fields)
      agent[field] = nextSettings.defaults?.agent?.[field];
    sharedSettings = {
      ...sharedSettings,
      defaults: { ...sharedSettings.defaults, agent },
    };
    void loadAgents({ showLoading: false });
  }

  function commitSharedCompaction(nextSettings) {
    sharedSettings = { ...sharedSettings, compaction: nextSettings.compaction };
    void loadAgents({ showLoading: false });
  }

  function sharedSettingsFailure(message) {
    if (message)
      onToast({
        title: t('errors.appError'),
        message,
        variant: 'error',
      });
  }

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
  let agents = $state(remembered?.agents ?? []);
  let selectedAgentId = $state('');
  // The first roster arrived / a roster read is in flight. A read in flight
  // decides the shown Agent from the place when it lands.
  let agentsLoaded = $state(Boolean(remembered));
  let agentsIncomplete = $state(remembered?.agentsIncomplete ?? false);
  let rosterLoading = $state(false);
  let agentOrderRevision = $state(remembered?.agentOrderRevision ?? 0);
  let isReordering = $state(false);
  let reorderInteractionActive = $state(false);
  let pendingAgentReload = false;
  // The Agent whose deletion awaits confirmation, and the one being deleted.
  let deleteCandidate = $state(null);
  // Whether the confirmed deletion skips the Archive.
  let deletePermanently = $state(false);
  let deletingAgentId = $state('');
  let isCreateModalOpen = $state(false);
  let createPlacement = $state({ kind: 'chat' });
  let isLoading = $state(false);
  let loadError = $state('');
  const initialCatalog = remembered && {
    models: remembered.availableModels,
    connections: remembered.availableConnections,
  };
  let availableModels = $state.raw(initialCatalog?.models ?? []);
  let availableConnections = $state.raw(initialCatalog?.connections ?? []);
  const modelCatalogLoader = createModelCatalogLoader({
    listModels,
    listConnections,
    initialCatalog,
    applyCatalogs(catalogs) {
      availableModels = catalogs.models;
      availableConnections = catalogs.connections;
    },
  });
  // Keep the last choices on a return visit. Only a fresh catalog read
  // can confirm the Provider's retention policy.
  let rememberedModels = $derived(
    availableModels.map((model) =>
      model.zdr === true ? { ...model, zdr: undefined } : model,
    ),
  );
  let availableTools = $state(remembered?.availableTools ?? []);
  // skill.inventory: packages plus each Agent's and Project's Skill access.
  let skillCatalog = $state(
    remembered?.skillCatalog ?? { skills: [], agents: [], projects: [] },
  );
  let skillCatalogRequestId = 0;
  let lastSkillTokens = null;
  let availableProjects = $state(remembered?.availableProjects ?? []);
  let projectTargetProjects = $state(remembered?.projectTargetProjects ?? []);
  let projectCatalogError = $state('');
  let agentTargetCatalogError = $state('');
  // The global agent defaults, fetched once when the create modal opens so it can
  // label its inherit options from the live global default (an agent's
  // "effective" does not exist yet at create time). Empty object on failure.
  let createModalAgentDefaults = $state({});
  // A live model reload fetches in the background but holds the visible option
  // swap while a model picker in the editor is open, so an open selection is
  // never disturbed (the chosen value lives in the editor's form state).
  let lastModelsRefreshToken = null;
  let lastProjectsRefreshToken = null;
  let lastAgentsRefreshToken = null;
  let agentListRequestId = 0;
  let loadingAgentListRequestId = 0;
  const targetCatalog = createAgentTargetCatalogLoader({
    listProjects,
  });

  // A partial read may omit an open editor's Agent. Keep the editor and its
  // draft, without publishing the missing row as part of the new roster.
  let unlistedAgent = $state(null);
  let selectedAgent = $derived(
    boundProfile
      ? explicitAgent
      : (agents.find((agent) => agent.id === selectedAgentId) ??
          (unlistedAgent?.id === selectedAgentId ? unlistedAgent : null)),
  );
  // The editor's key: a new number whenever the shown Agent changes, except
  // when it changes because that Agent's id was renamed, so the open editor
  // and its unsaved draft stay. Plain variables, read and written only here.
  let editorKeyState = { agentId: null, incarnation: null, key: 0 };
  let pendingEditorRename = null;
  let editorKey = $derived.by(() => {
    const agentId = selectedAgent?.id ?? '';
    const incarnation = selectedAgent?.created_at;
    if (
      agentId !== editorKeyState.agentId ||
      incarnation !== editorKeyState.incarnation
    ) {
      const renamed =
        incarnation === editorKeyState.incarnation &&
        pendingEditorRename?.oldId === editorKeyState.agentId &&
        pendingEditorRename?.newId === agentId;
      editorKeyState = {
        agentId,
        incarnation,
        key: renamed ? editorKeyState.key : editorKeyState.key + 1,
      };
      pendingEditorRename = null;
    }
    return editorKeyState.key;
  });
  let delegationAgents = $derived.by(() => {
    if (!boundProfile) return agents;
    const catalog = new SvelteMap(agents.map((agent) => [agent.id, agent]));
    for (const peer of relatedAgents) {
      if (!catalog.has(peer.id)) catalog.set(peer.id, peer);
    }
    if (explicitAgent) catalog.set(explicitAgent.id, explicitAgent);
    return [...catalog.values()];
  });
  let availableAgentTargets = $derived(
    buildAgentTargetCatalog({
      identityAgents: delegationAgents,
      projectTeams: projectTargetProjects,
    }),
  );

  // Place -> shown pane and Agent. Before the first roster read, the read
  // resolves the place itself. An Agent the roster does not know yet (a
  // rename or a new Agent from elsewhere) waits for a roster read, which
  // shows it or falls back and corrects the entry.
  $effect(() => {
    const [target = '', panelId = ''] = navigation.place;
    untrack(() => {
      if (boundProfile) return;
      systemPromptOpen = target === SYSTEM_PROMPT_PLACE;
      if (target === DEFAULTS_PLACE) {
        void showSharedDefaults(panelId);
        return;
      }
      sharedDefaultsOpen = false;
      if (systemPromptOpen) return;
      if (!agentsLoaded) return;
      if (!target) {
        applyAgentSelection(
          resolveShownAgentId([sharedSelectedAgentId, selectedAgentId]),
        );
        showSelectionInPlace();
        return;
      }
      if (agents.some((agent) => agent.id === target)) {
        if (target !== selectedAgentId) applyAgentSelection(target);
        return;
      }
      if (!rosterLoading)
        void loadAgents({ notify: false, showLoading: false });
    });
  });

  // Shown Agent -> place. A roster read that showed another Agent (the place
  // named a deleted or unknown one, or was empty) and a rename correct the
  // current entry.
  $effect(() => {
    const agentId = selectedAgentId;
    const settled = agentsLoaded && !rosterLoading && !pinnedPaneOpen;
    if (boundProfile || !settled) return;
    untrack(() => showSelectionInPlace(agentId));
  });

  function showSelectionInPlace(agentId = selectedAgentId) {
    if (pinnedPaneOpen || (navigation.place[0] ?? '') === agentId) return;
    navigation.replace(agentId ? [agentId] : []);
  }

  // The Agent the place names, else the first of `candidates` the roster
  // knows, else the first Agent.
  function resolveShownAgentId(candidates) {
    const [target = ''] = navigation.place;
    return (
      [target.startsWith('~') ? '' : target, ...candidates].find(
        (agentId) =>
          agentId &&
          (agentsIncomplete || agents.some((agent) => agent.id === agentId)),
      ) ??
      agents[0]?.id ??
      ''
    );
  }

  onMount(() => {
    void loadCatalogs();
    void loadProjectCatalog();
    void loadAgents({ showLoading: !agentsLoaded });
  });

  $effect(() => {
    if (boundProfile || !agentsLoaded) return;
    memory.write({
      agents,
      agentsIncomplete,
      agentOrderRevision,
      availableModels: rememberedModels,
      availableConnections,
      availableTools,
      skillCatalog,
      availableProjects,
      projectTargetProjects,
    });
  });

  // A rename from anywhere (this editor, another window, the CLI) keeps the
  // shown Agent and its open editor on the renamed id. Roster and selection
  // change together, so the editor key never sees the id missing.
  function followAgentRename(oldId, newId, replayActiveRuns) {
    if (!oldId || !newId || oldId === newId) return;
    if (selectedAgentId === oldId) {
      pendingEditorRename = {
        oldId:
          pendingEditorRename?.newId === oldId
            ? pendingEditorRename.oldId
            : oldId,
        newId,
      };
      if (unlistedAgent?.id === oldId)
        unlistedAgent = { ...unlistedAgent, id: newId };
      selectedAgentId = newId;
    }
    if (identityAgentRename(oldId, newId, replayActiveRuns).hasBoth(agents))
      return;
    agents = agents.map((agent) =>
      agent.id === oldId ? { ...agent, id: newId } : agent,
    );
  }

  onMount(() => subscribeAgentRenames?.(followAgentRename));

  onDestroy(() => {
    targetCatalog.dispose();
    destroyed = true;

    modelCatalogLoader.invalidate();
  });

  $effect(() => {
    if (lastAgentsRefreshToken === null) {
      lastAgentsRefreshToken = agentsRefreshToken;
      return;
    }
    if (agentsRefreshToken === lastAgentsRefreshToken) {
      return;
    }
    lastAgentsRefreshToken = agentsRefreshToken;
    if (isReordering || reorderInteractionActive) {
      pendingAgentReload = true;
      return;
    }
    void loadAgents({ notify: false, showLoading: false });
  });

  // Skill access depends on Skills, Agents (allowlists, rooting) and Projects
  // (their Skill lists), so any of their resource events refreshes it. The
  // editor draft is never replaced by a refresh.
  $effect(() => {
    const tokens = [
      skillsRefreshToken,
      agentsRefreshToken,
      projectsRefreshToken,
    ];
    const changed =
      lastSkillTokens &&
      tokens.some((token, index) => token !== lastSkillTokens[index]);
    lastSkillTokens = tokens;
    if (changed)
      loadSkillCatalog().catch((error) => {
        loadError = viewErrorMessage(error, t('agents.loadError'));
      });
  });

  $effect(() => {
    if (lastProjectsRefreshToken === null) {
      lastProjectsRefreshToken = projectsRefreshToken;
      return;
    }
    if (projectsRefreshToken !== lastProjectsRefreshToken) {
      lastProjectsRefreshToken = projectsRefreshToken;
      void loadProjectCatalog();
    }
  });

  async function loadProjectCatalog() {
    const catalog = await targetCatalog.load();
    if (!catalog) return;
    availableProjects = catalog.projects.map((project) => ({
      value: project.project_id,
      label: project.display_name || project.project_id,
    }));
    projectTargetProjects = catalog.projectTeams;
    projectCatalogError = catalog.projectError
      ? viewErrorMessage(
          catalog.projectError,
          t('agents.form.projectLoadError'),
        )
      : '';
    agentTargetCatalogError =
      projectCatalogError ||
      (catalog.failedProjects.length
        ? t('agents.access.projectTargetsLoadError')
        : '');
  }

  // Reload the model catalog when the generic invalidation channel signals a
  // model/provider change (first run is a no-op: mount already loaded).
  $effect(() => {
    if (lastModelsRefreshToken === null) {
      lastModelsRefreshToken = modelsRefreshToken;
      return;
    }
    if (modelsRefreshToken !== lastModelsRefreshToken) {
      lastModelsRefreshToken = modelsRefreshToken;
      modelCatalogLoader.invalidate();
      void reloadModelCatalogs();
    }
  });

  async function reloadModelCatalogs() {
    try {
      await modelCatalogLoader.load();
    } catch (error) {
      loadError = viewErrorMessage(error, t('agents.loadError'));
    }
  }

  async function loadCatalogs() {
    try {
      const [, toolsResult] = await Promise.all([
        modelCatalogLoader.load(),
        listTools(),
        loadSkillCatalog(),
      ]);

      availableTools = Array.isArray(toolsResult?.tools)
        ? toolsResult.tools
        : [];
    } catch (error) {
      loadError = viewErrorMessage(error, t('agents.loadError'));
    }
  }

  async function loadSkillCatalog() {
    const requestId = ++skillCatalogRequestId;
    const result = await skillInventory();
    if (destroyed || requestId !== skillCatalogRequestId) return;
    const agents = Array.isArray(result?.agents) ? result.agents : [];
    skillCatalog = {
      skills: bindSkillOwners(
        Array.isArray(result?.skills) ? result.skills : [],
        agents,
      ),
      agents,
      projects: Array.isArray(result?.projects) ? result.projects : [],
    };
  }

  async function loadProfileTargets() {
    if (!boundProfile?.readRelatedAgents) return;
    const request = ++profileTargetRequest;
    const rows = [];
    const cursors = new SvelteSet();
    let cursor = null;
    try {
      do {
        const result = await boundProfile.readRelatedAgents(cursor);
        if (destroyed || request !== profileTargetRequest) return;
        rows.push(...result.agents);
        cursor = result.next_after;
        if (cursor && cursors.has(cursor))
          throw new Error(t('agents.profile.targetsUnavailable'));
        cursors.add(cursor);
      } while (cursor);
      relatedAgents = rows;
      profileTargetError = '';
    } catch (error) {
      if (destroyed || request !== profileTargetRequest) return;
      relatedAgents = [];
      profileTargetError = viewErrorMessage(
        error,
        t('agents.profile.targetsUnavailable'),
      );
    }
  }

  async function loadAgents(options = {}) {
    void loadProfileTargets();
    const requestId = ++agentListRequestId;
    const showLoading = options.showLoading !== false;
    if (showLoading) {
      isLoading = true;
      loadingAgentListRequestId = requestId;
    }
    rosterLoading = true;
    loadError = '';

    try {
      const [result, exact] = await Promise.all([
        listAgents(),
        boundProfile
          ? getAgent(
              boundProfile.agentId,
              agentProfileParams(profileBinding, boundProfile.agentId),
            )
          : null,
      ]);
      if (destroyed || requestId !== agentListRequestId) {
        return;
      }
      const previousAgent = selectedAgent;
      agents = Array.isArray(result?.agents) ? result.agents : [];
      agentsIncomplete = result?.complete === false;
      unlistedAgent =
        !boundProfile &&
        agentsIncomplete &&
        previousAgent &&
        !agents.some((agent) => agent.id === previousAgent.id)
          ? previousAgent
          : null;
      agentOrderRevision = Number.isInteger(result?.order_revision)
        ? result.order_revision
        : 0;
      if (boundProfile) {
        if (
          exact?.id !== boundProfile.agentId ||
          (boundProfile.expectedIncarnation &&
            exact.created_at !== boundProfile.expectedIncarnation)
        ) {
          explicitAgent = null;
          throw new Error(t('agents.profile.unavailable'));
        }
        explicitAgent = exact;
      } else {
        applyAgentSelection(
          resolveShownAgentId([selectedAgentId, sharedSelectedAgentId]),
        );
      }
      agentsLoaded = true;
      if (options.notify !== false) {
        notifyAgentsChanged();
      }
    } catch (error) {
      if (destroyed || requestId !== agentListRequestId) {
        return;
      }
      if (boundProfile && error?.code === 'agent_not_found')
        explicitAgent = null;
      loadError = viewErrorMessage(error, t('agents.loadError'));
    } finally {
      if (loadingAgentListRequestId === requestId) {
        isLoading = false;
        loadingAgentListRequestId = 0;
      }
      if (requestId === agentListRequestId) {
        rosterLoading = false;
      }
    }
  }

  async function handleAgentsReordered(agentIds) {
    if (isReordering || agentIds.length !== agents.length) {
      return;
    }
    const agentsById = new Map(agents.map((agent) => [agent.id, agent]));
    if (agentIds.some((agentId) => !agentsById.has(agentId))) {
      return;
    }

    const previousAgents = agents;
    agents = agentIds.map((agentId) => agentsById.get(agentId));
    const optimisticOrder = agents;
    isReordering = true;
    try {
      const result = await reorderAgents(agentIds, agentOrderRevision);
      // A concurrent save, rename or roster read published newer rows. Do
      // not replace them with the reorder's snapshot or its rollback.
      if (agents !== optimisticOrder) {
        pendingAgentReload = true;
        return;
      }
      agents = Array.isArray(result?.agents) ? result.agents : agents;
      agentOrderRevision = Number.isInteger(result?.order_revision)
        ? result.order_revision
        : agentOrderRevision;
      // Refresh after the write to supersede a roster read captured before it.
      if (rosterLoading) pendingAgentReload = true;
      notifyAgentsChanged();
    } catch (error) {
      if (agents === optimisticOrder) agents = previousAgents;
      onToast({
        title: viewErrorMessage(error, t('agents.order.saveError')),
        variant: 'error',
      });
      pendingAgentReload = true;
    } finally {
      isReordering = false;
      if (pendingAgentReload) {
        pendingAgentReload = false;
        await loadAgents({ showLoading: false });
      }
    }
  }

  function handleReorderInteractionChange(active) {
    reorderInteractionActive = active;
    if (!active && !isReordering && pendingAgentReload) {
      pendingAgentReload = false;
      void loadAgents({ notify: false, showLoading: false });
    }
  }

  function applyAgentSelection(agentId) {
    if (unlistedAgent && unlistedAgent.id !== agentId) unlistedAgent = null;
    selectedAgentId = agentId;
    const agent = agents.find((item) => item.id === agentId) ?? null;
    if (agent) {
      onAgentSelected?.(agent);
    }
    return true;
  }

  function handleAgentUpdated(nextAgent, options = {}) {
    if (destroyed) return;
    const current = boundProfile
      ? explicitAgent
      : (agents.find((agent) => agent.id === nextAgent.id) ?? unlistedAgent);
    if (
      !current ||
      current.id !== nextAgent.id ||
      current.created_at !== nextAgent.created_at
    )
      return;
    if (boundProfile) explicitAgent = nextAgent;
    if (unlistedAgent === current) unlistedAgent = nextAgent;
    agents = agents.map((agent) =>
      agent.id === nextAgent.id ? nextAgent : agent,
    );
    notifyAgentsChanged();

    if (options.notifySelection !== false && selectedAgentId === nextAgent.id) {
      onAgentSelected?.(nextAgent);
    }
    // A roster captured before this write may arrive on either side of
    // its response. Read again after both have settled.
    if (rosterLoading || options.refresh)
      void loadAgents({ notify: false, showLoading: false });
  }

  function handleAgentRenamed(nextAgent, { oldId, newId }) {
    const shown = selectedAgentId === oldId;
    followAgentRename(oldId, newId);
    agents = agents.map((agent) => (agent.id === newId ? nextAgent : agent));
    if (shown) onAgentSelected?.(nextAgent);
    notifyAgentsChanged();
  }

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
    await loadAgents();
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
      await loadAgents({ showLoading: false });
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

  function notifyAgentsChanged() {
    onAgentsChanged?.(agents, agentsIncomplete);
  }

  function viewErrorMessage(error, fallback) {
    return error?.message || fallback || t('errors.generic');
  }
</script>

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
        projects={availableProjects}
        selectedAgentId={pinnedPaneOpen ? '' : selectedAgentId}
        {sharedDefaultsOpen}
        onOpenSharedDefaults={() => navigation.navigate([DEFAULTS_PLACE])}
        {systemPromptOpen}
        onOpenSystemPrompt={() => navigation.navigate([SYSTEM_PROMPT_PLACE])}
        {isLoading}
        isReordering={isReordering || agentsIncomplete}
        onSelect={(agentId) => navigation.navigate([agentId])}
        onCreate={openCreateModal}
        onReorder={handleAgentsReordered}
        onReorderInteractionChange={handleReorderInteractionChange}
        {deletingAgentId}
        {onOpenChat}
        {onOpenInSplit}
        onCopyId={(agentId) => void copyAgentId(agentId)}
        onDelete={requestAgentDelete}
      />
    {/if}
    <div class="agent-editor-host" hidden={pinnedPaneOpen}>
      {#if !boundProfile && !agentsLoaded}
        <!-- Without a roster the editor would show the create form for a
          moment before the selected Agent replaces it. -->
        {#if loadError}
          <Banner variant="error" role="alert">{loadError}</Banner>
        {:else}<p class="agents-view__list-state loading-delayed" role="status">
            {t('common.loading')}
          </p>{/if}
      {:else if agentsIncomplete && selectedAgentId && !selectedAgent}
        <Banner variant="error" role="alert">{t('agents.loadError')}</Banner>
      {:else if boundProfile && !selectedAgent}
        {#if loadError}
          <Banner variant="error" role="alert">{loadError}</Banner>
        {:else}<p class="agents-view__list-state" role="status">
            {t('common.loading')}
          </p>{/if}
      {:else}
        {#key editorKey}
          <AgentEditor
            agent={selectedAgent}
            unavailable={Boolean(
              unlistedAgent && selectedAgent === unlistedAgent,
            )}
            standaloneProfile={Boolean(boundProfile)}
            {agents}
            onPlacementChanged={() => loadAgents({ showLoading: false })}
            isDeleting={Boolean(selectedAgent) &&
              deletingAgentId === selectedAgent.id}
            {availableModels}
            {availableConnections}
            {availableTools}
            {skillCatalog}
            {availableAgentTargets}
            {delegationAgents}
            agentTargetCatalogError={profileTargetError ||
              agentTargetCatalogError}
            projectOptions={availableProjects}
            {projectCatalogError}
            {loadError}
            onAgentUpdated={handleAgentUpdated}
            onAgentRenamed={handleAgentRenamed}
            onAgentCreated={handleAgentCreated}
            onDeleteRequested={requestAgentDelete}
            {onToast}
            onNavigateToSettingsPanel={navigateFromAgent}
            {onNavigateToAgentPrompt}
            onSkillsChanged={loadSkillCatalog}
            {onOpenSkill}
            {memoriesRefreshToken}
            onModelDropdownOpenChange={modelCatalogLoader.trackPickerOpen}
          />
        {/key}
      {/if}
    </div>

    {#if sharedDefaultsOpen || sharedSettings}
      <div class="agent-shared-pane" hidden={!sharedDefaultsOpen}>
        <div
          class="agent-detail-scroll agent-shared-content page-scroll"
          bind:this={sharedContent}
        >
          <div class="management-header agent-shared-header">
            <div class="detail-top agent-shared-title">
              <div>
                <h2 class="detail-heading view-header__title">
                  {t('agents.shared.title')}
                </h2>
                <p class="agent-shared-scope">
                  {t('agents.shared.scope')}
                </p>
              </div>
              <Button
                variant="secondary"
                onClick={() =>
                  navigation.up(selectedAgentId ? [selectedAgentId] : [])}
                >{t('agents.shared.back')}</Button
              >
            </div>
            <nav
              class="agent-shared-jumps"
              aria-label={t('agents.shared.sections')}
            >
              <Button
                variant="tertiary"
                onClick={() => jumpToDefaultsSection('defaults')}
                >{t('agents.shared.modelTitle')}</Button
              >
              <Button
                variant="tertiary"
                onClick={() => jumpToDefaultsSection('tool_access')}
                >{t('agents.shared.toolAccessTitle')}</Button
              >
              <Button
                variant="tertiary"
                onClick={() => jumpToDefaultsSection('tool_loading')}
                >{t('agents.shared.toolLoadingTitle')}</Button
              >
              <Button
                variant="tertiary"
                onClick={() => jumpToDefaultsSection('permission_rules')}
                >{t('permissions.defaultsTitle')}</Button
              >
              <Button
                variant="tertiary"
                onClick={() => jumpToDefaultsSection('compaction')}
                >{t('settings.compaction.title')}</Button
              >
            </nav>
          </div>
          {#if sharedSettingsLoading}
            <Banner variant="neutral">{t('settings.loading')}</Banner>
          {:else if sharedSettingsError}
            <Banner variant="error"
              >{sharedSettingsError}<Button
                variant="secondary"
                onClick={loadSharedSettings}>{t('common.retry')}</Button
              ></Banner
            >
          {:else if sharedSettings}
            <section
              class="s-section"
              data-settings-section="defaults"
              aria-labelledby="agent-shared-model-title"
            >
              <header class="s-section__head">
                <h3 class="s-section__title" id="agent-shared-model-title">
                  {t('agents.shared.modelTitle')}
                </h3>
                <InfoHint text={t('agents.shared.modelDescription')} />
              </header>
              <div class="s-section__body">
                <SettingsDefaultsPanel
                  settings={sharedSettings}
                  onCommit={(next) =>
                    commitSharedAgentDefaults(next, [
                      'model',
                      'fallback_models',
                      'temperature',
                      'top_p',
                      'thinking_effort',
                    ])}
                  onError={sharedSettingsFailure}
                  {modelsRefreshToken}
                />
              </div>
            </section>

            <section
              class="s-section"
              data-settings-section="tool_access"
              aria-labelledby="agent-shared-tool-access-title"
            >
              <header class="s-section__head">
                <h3
                  class="s-section__title"
                  id="agent-shared-tool-access-title"
                >
                  {t('agents.shared.toolAccessTitle')}
                </h3>
                <InfoHint text={t('agents.shared.toolAccessDescription')} />
              </header>
              <div class="s-section__body">
                <SettingsAgentAccessPanel
                  settings={sharedSettings}
                  tools={availableTools}
                  onCommit={(next) =>
                    commitSharedAgentDefaults(next, [
                      'tool_access',
                      'allowed_skills',
                    ])}
                  onApplied={async (result) => {
                    const count = Array.isArray(result?.updated)
                      ? result.updated.length
                      : 0;
                    if (count > 0) {
                      onToast({
                        title:
                          count === 1
                            ? t('agents.shared.applyDoneOne')
                            : t('agents.shared.applyDoneMany', { count }),
                        variant: 'success',
                      });
                    }
                    await loadAgents();
                  }}
                  onError={sharedSettingsFailure}
                />
              </div>
            </section>

            <section
              class="s-section"
              data-settings-section="tool_loading"
              aria-labelledby="agent-shared-tool-loading-title"
            >
              <header class="s-section__head">
                <h3
                  class="s-section__title"
                  id="agent-shared-tool-loading-title"
                >
                  {t('agents.shared.toolLoadingTitle')}
                </h3>
                <InfoHint text={t('agents.shared.toolLoadingDescription')} />
              </header>
              <div class="s-section__body">
                <SettingsToolLoadingPanel
                  settings={sharedSettings}
                  tools={availableTools}
                  onCommit={(next) =>
                    commitSharedAgentDefaults(next, ['tool_loading'])}
                  onError={sharedSettingsFailure}
                />
              </div>
            </section>

            <section
              class="s-section"
              data-settings-section="permission_rules"
              aria-labelledby="agent-shared-permissions-title"
            >
              <header class="s-section__head">
                <h3
                  class="s-section__title"
                  id="agent-shared-permissions-title"
                >
                  {t('permissions.defaultsTitle')}
                </h3>
                <InfoHint text={t('permissions.defaultsDescription')} />
              </header>
              <div class="s-section__body">
                <SettingsRefuseApprovalsToggle
                  settings={sharedSettings}
                  onCommit={(next) =>
                    (sharedSettings = {
                      ...sharedSettings,
                      permissions: next.permissions,
                    })}
                  onError={sharedSettingsFailure}
                />
                <SettingsPermissionRulesPanel
                  settings={sharedSettings}
                  onCommit={(next) =>
                    commitSharedAgentDefaults(next, ['permission_rules'])}
                  onError={sharedSettingsFailure}
                />
              </div>
            </section>

            <section
              class="s-section"
              data-settings-section="compaction"
              aria-labelledby="agent-shared-compaction-title"
            >
              <header class="s-section__head">
                <h3 class="s-section__title" id="agent-shared-compaction-title">
                  {t('settings.compaction.title')}
                </h3>
                <InfoHint text={t('agents.shared.compactionDescription')} />
              </header>
              <div id="agent-shared-compaction" class="s-section__body">
                <SettingsCompactionPanel
                  settings={sharedSettings}
                  onCommit={commitSharedCompaction}
                  onError={sharedSettingsFailure}
                  {modelsRefreshToken}
                />
              </div>
            </section>
          {/if}
        </div>
      </div>
    {/if}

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
        privateAgents(agents, deleteCandidate.id).length
          ? t('agents.deleteConfirmPrivate', {
              names: privateAgents(agents, deleteCandidate.id)
                .map((agent) => agent.name || agent.id)
                .join(', '),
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
      {availableModels}
      {availableConnections}
      onModelDropdownOpenChange={modelCatalogLoader.trackPickerOpen}
      agentDefaults={createModalAgentDefaults}
      onCreated={handleAgentCreated}
      onClose={() => {
        isCreateModalOpen = false;
      }}
      {onToast}
    />
  {/if}
</section>
