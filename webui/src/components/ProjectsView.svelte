<script>
  import '../styles/settings.css';
  import '$lib/i18n/installViews.js';
  import '../styles/projects.css';
  import SecondaryPane from './ui/SecondaryPane.svelte';
  import { t } from '$lib/i18n.js';
  import ContributionSurface from './extensions/ContributionSurface.svelte';
  import RowMenuButton from './ui/RowMenuButton.svelte';
  import Button from './ui/Button.svelte';
  import SaveStatus from './ui/SaveStatus.svelte';
  import Banner from './ui/Banner.svelte';
  import ContextMenu from './ui/ContextMenu.svelte';
  import { contextMenuAnchor, isContextMenuKey } from './ui/contextMenu.js';
  import EmptyState from './ui/EmptyState.svelte';
  import SortableList from './ui/SortableList.svelte';
  import { moveItem } from './ui/sortable.js';
  import {
    needsRePoint,
    createProjectsController,
    createProjectsState,
    hasManageChanges,
  } from '$lib/projectsView.js';
  import StatusChip from './ui/StatusChip.svelte';
  import { tooltip } from '$lib/tooltip.js';
  import { writeClipboardText } from '$lib/clipboard.js';
  import { createStandaloneNavigation } from '$lib/navigation.svelte.js';
  import { onDestroy, onMount, untrack } from 'svelte';
  import {
    createAutosaveParticipant,
    useAutosaveContext,
  } from '$lib/autosave.js';
  import ProjectOverviewPanel from './projects/ProjectOverviewPanel.svelte';
  import ProjectDefaultsPanel from './projects/ProjectDefaultsPanel.svelte';
  import ProjectTeamPanel from './projects/ProjectTeamPanel.svelte';
  import ProjectContextPanel from './projects/ProjectContextPanel.svelte';
  import ProjectMemoryPanel from './projects/ProjectMemoryPanel.svelte';
  import ProjectAccessPanel from './projects/ProjectAccessPanel.svelte';
  import ProjectDialogs from './projects/ProjectDialogs.svelte';
  import {
    projectLocation,
    projectRowDetails,
  } from './projects/projectLabels.js';

  const noop = () => {};

  let {
    // The place is the shown Project (`[projectId]`); an empty place shows
    // the shared managed Project or the first one.
    navigation = createStandaloneNavigation(),
    // Seeds the empty place; the place decides what the view shows.
    selectedProjectId: preferredProjectId = '',
    onProjectSelected = noop,
    onToast = noop,
    onNavigateToSettingsPanel = noop,
    modelsRefreshToken = 0,
    projectsRefreshToken = 0,
    skillsRefreshToken = 0,
    agentsRefreshToken = 0,
    memoriesRefreshToken = 0,
    // Opens a Skill's page in the Skills manager: (projectId, skillId).
    onOpenSkill = noop,
  } = $props();

  let projectsState = $state(createProjectsState());
  const projectsController = createProjectsController({
    state: untrack(() => projectsState),
    targetProjectId: () => navigation.place[0] ?? '',
    onProjectSelected: (projectId) => onProjectSelected(projectId),
    // Showing the Project just added is a step.
    onProjectAdded: (projectId) => navigation.navigate([projectId]),
    onToast: (toast) => onToast(toast),
  });

  let hasProjects = $derived(projectsState.projects.length > 0);

  let selectedProject = $derived(projectsController.selectedProject());
  let findingsExpanded = $state(false);
  let editorElement = $state();

  function focusEditorField({ field } = {}) {
    if (field !== 'display_name') throw new Error(t('errors.validation'));
    const control = editorElement?.querySelector('#project-edit-name');
    if (!control) return { focused: false };
    control.focus();
    return { focused: true };
  }

  // The sparse project.set changes the open form represents versus the saved
  // project — empty when the form matches what the server already holds.
  let pendingChanges = $derived(projectsController.pendingChanges());
  let pendingToolAccessOverrides = $derived(
    projectsController.pendingOverrideChanges(),
  );
  let automaticOverrides = $derived(
    projectsController.pendingOverrideChanges({ completeOnly: true }),
  );
  const autosaveContext = useAutosaveContext();
  const projectAutosave = createAutosaveParticipant({
    cancelPending: () => {
      projectsController.clearAutoSave({ flushPending: false });
      projectsController.clearToolAccessOverrideAutoSave({
        flushPending: false,
      });
    },
    getSnapshot: () => ({
      projectId: projectsState.selectedProjectId,
      project: pendingChanges,
      toolAccessOverrides: pendingToolAccessOverrides,
      overrideReset: projectsState.pendingOverrideReset,
    }),
    hasChanges: () =>
      hasManageChanges(projectsController.pendingChanges()) ||
      projectsState.pendingOverrideReset !== null ||
      projectsController.pendingOverrideChanges().length > 0,
    save: async (reason) => {
      if (
        hasManageChanges(projectsController.pendingChanges()) &&
        !(await projectsController.saveSelectedProject())
      ) {
        return false;
      }
      return projectsController.savePendingOverrides({
        completeOnly: reason === 'auto',
      });
    },
  });
  const unregisterProjectAutosave = autosaveContext.register(projectAutosave);

  // Place -> shown Project. Every list load shows the Project the place
  // names when it is listed; a place naming no listed Project waits for a
  // load in flight, else the entry is corrected to the shown Project.
  $effect(() => {
    const projectId = navigation.place[0] ?? '';
    untrack(() => {
      if (!projectsState.projectsLoaded) return;
      const listed = (id) =>
        Boolean(id) &&
        projectsState.projects.some((project) => project.project_id === id);
      if (!projectId) {
        const fallback =
          [preferredProjectId, projectsState.selectedProjectId].find(listed) ??
          projectsState.projects[0]?.project_id ??
          '';
        if (fallback && fallback !== projectsState.selectedProjectId)
          projectsController.selectProject(fallback);
        showSelectionInPlace();
        return;
      }
      if (listed(projectId)) {
        if (projectId !== projectsState.selectedProjectId)
          projectsController.selectProject(projectId);
        return;
      }
      if (!projectsState.loadingProjects) showSelectionInPlace();
    });
  });

  // Shown Project -> place. A list load that showed another Project (the
  // place named a removed one, or was empty) corrects the current entry.
  $effect(() => {
    const projectId = projectsState.selectedProjectId;
    if (!projectsState.projectsLoaded || projectsState.loadingProjects) return;
    untrack(() => showSelectionInPlace(projectId));
  });

  function showSelectionInPlace(projectId = projectsState.selectedProjectId) {
    if ((navigation.place[0] ?? '') === projectId) return;
    navigation.replace(projectId ? [projectId] : []);
  }

  onMount(() => {
    void projectsController.initialize(preferredProjectId);
  });

  onDestroy(() => {
    unregisterProjectAutosave();
    projectsController.destroy();
  });

  // Auto-save the settings form once it has been idle for the debounce window.
  $effect(() => {
    if (
      projectsState.editSaving ||
      (!hasManageChanges(pendingChanges) &&
        automaticOverrides.length === 0 &&
        !projectsState.pendingOverrideReset)
    )
      return;

    JSON.stringify(projectsState.overrideDrafts);
    JSON.stringify(projectsState.editForm);
    projectsController.scheduleAutoSave(() => projectAutosave.runSave());

    return () => {
      projectsController.clearAutoSave();
    };
  });

  // Reload the model catalog when the generic invalidation channel signals a
  // model/provider change (first run is a no-op: mount already loaded).
  $effect(() => {
    projectsController.updateModelsRefreshToken(modelsRefreshToken);
  });

  // Reload Project list/detail/scan state after another surface mutates the
  // server-owned Project catalog. The controller defers visible replacement
  // while this view owns an active form, picker, modal, or save.
  $effect(() => {
    projectsController.updateProjectsRefreshToken(projectsRefreshToken);
  });

  function trackModelDropdownOpen(open) {
    projectsController.trackModelDropdownOpen(open);
  }

  // Adding, re-pointing and removing a Project reload the Project list, which
  // replaces the shown Project's form and Team drafts: pending edits save
  // first, or the shared prompt discards them.
  function openAdd() {
    return autosaveContext.requestTransition(() =>
      projectsController.openAdd(),
    );
  }

  function refreshScan() {
    void projectsController.refreshScan();
  }

  function navigateToExtensions(_extensionName) {
    onNavigateToSettingsPanel('extensions');
  }

  function handleManualSave(event) {
    event.preventDefault();
    void projectAutosave.runSave('manual');
  }

  function updateToolAccessOverride(agentId, value) {
    projectsController.updateOverrideDraft(agentId, 'tool_access', value);
    projectsController.scheduleToolAccessOverrideAutoSave(() =>
      projectAutosave.runSave(),
    );
  }

  function clearOverride(agentId, field) {
    if (!projectsController.requestOverrideReset(agentId, field)) return false;
    return projectAutosave.runSave('manual');
  }

  function removeOne(project) {
    return autosaveContext.requestTransition(() =>
      projectsController.openRemove(project),
    );
  }

  function openRePoint(project) {
    return autosaveContext.requestTransition(() =>
      projectsController.openRePoint(project),
    );
  }

  function removeDisabled(project) {
    return (
      projectsState.removingProjectId === project.project_id ||
      (project.project_id === projectsState.selectedProjectId &&
        projectsState.editSaving)
    );
  }

  // The open row context menu (./ui/ContextMenu.svelte), or null.
  let menu = $state(null);

  // Copy path, Re-point... (only when the repository is missing) | Remove...
  function projectMenu(project) {
    const items = [
      {
        id: 'copy-path',
        label: t('projects.menu.copyPath'),
        group: 'project',
        onSelect: () => void copyProjectPath(projectLocation(project)),
      },
    ];
    if (needsRePoint(project))
      items.push({
        id: 're-point',
        label: t('projects.menu.rePoint'),
        group: 'project',
        onSelect: () => openRePoint(project),
      });
    items.push({
      id: 'remove',
      label: t('projects.menu.remove'),
      danger: true,
      group: 'remove',
      disabled: removeDisabled(project),
      onSelect: () => removeOne(project),
    });
    return {
      label: t('projects.menu.label', {
        name: project.display_name || project.project_id,
      }),
      items,
    };
  }

  // A touch hold that already started a reorder drag prevents the
  // `contextmenu` that follows it, so the drag keeps the gesture.
  function openMenu(project, event) {
    if (event.defaultPrevented) return;
    event.preventDefault();
    menu = {
      rowId: project.project_id,
      ...contextMenuAnchor(event),
      ...projectMenu(project),
    };
  }

  async function copyProjectPath(path) {
    try {
      await writeClipboardText(path);
      onToast({ title: t('projects.menu.pathCopied'), variant: 'success' });
    } catch {
      onToast({ title: t('projects.menu.copyFailed'), variant: 'error' });
    }
  }
</script>

<section
  class="projects-view view active"
  aria-labelledby="projects-list-title"
>
  <div class="projects-layout">
    <SecondaryPane
      paneKey="projects"
      class="project-list-pane"
      aria-labelledby="projects-list-title"
    >
      <div class="pane-header secondary-pane__header">
        <span id="projects-list-title" class="secondary-pane__title">
          {t('projects.title')}
        </span>
        <div class="pane-header-actions">
          <Button
            variant="tertiary"
            icon
            ariaLabel={t('projects.add.title')}
            tooltip={t('projects.add.title')}
            data-testid="project-add-open"
            onClick={openAdd}
          >
            <svg viewBox="0 0 14 14" width="14" height="14" aria-hidden="true">
              <path d="M7 1.5v11M1.5 7h11" />
            </svg>
          </Button>
        </div>
      </div>

      <div class="project-list-scroll secondary-pane__scroll secondary-list">
        {#if projectsState.listError}
          <Banner variant="error" role="alert">
            {projectsState.listError}
          </Banner>
        {/if}
        {#if projectsState.statusMessage}
          <p class="project-list-state" role="status">
            {projectsState.statusMessage}
          </p>
        {/if}

        <!-- Only the first load replaces the list: a reload (after every
             reorder) keeps the rows, their focus and a running drag. -->
        {#if projectsState.loadingProjects && !projectsState.projectsLoaded}
          <p class="project-list-state" role="status">
            {t('projects.loading')}
          </p>
        {:else if !hasProjects}
          <EmptyState
            density="compact"
            title={t('projects.emptyTitle')}
            description={t('projects.emptySubtitle')}
          />
        {:else}
          <SortableList
            class="project-list"
            itemClass="project-list-row"
            items={projectsState.projects}
            getKey={(project) => project.project_id}
            getLabel={(project) => project.display_name || project.project_id}
            disabled={projectsState.reorderingProjects}
            aria-label={t('projects.title')}
            onReorder={(from, to) =>
              projectsController.reorderProjects(
                moveItem(projectsState.projects, from, to).map(
                  (project) => project.project_id,
                ),
              )}
            onDragActiveChange={projectsController.setReorderDragActive}
          >
            {#snippet item(project)}
              <div class="management-action-row row-menu-host">
                <button
                  type="button"
                  class="project-item secondary-list__item"
                  class:active={project.project_id ===
                    projectsState.selectedProjectId}
                  data-testid={`project-toggle-${project.project_id}`}
                  use:tooltip={() => projectRowDetails(project)}
                  onclick={() => navigation.navigate([project.project_id])}
                  oncontextmenu={(event) => openMenu(project, event)}
                  onkeydown={(event) => {
                    if (isContextMenuKey(event)) openMenu(project, event);
                  }}
                >
                  <span class="project-item-inner">
                    <span class="project-item-head">
                      <span class="project-item-name">
                        {project.display_name || project.project_id}
                      </span>
                      {#if needsRePoint(project)}
                        <StatusChip variant="error">
                          {t('projects.rePoint.title')}
                        </StatusChip>
                      {/if}
                    </span>
                    <span class="project-item-cwd"
                      >{projectLocation(project)}</span
                    >
                  </span>
                </button>
                <RowMenuButton
                  label={t('projects.menu.label', {
                    name: project.display_name || project.project_id,
                  })}
                  expanded={menu?.rowId === project.project_id}
                  onClick={(event) => openMenu(project, event)}
                />
              </div>
            {/snippet}
          </SortableList>
        {/if}
      </div>
    </SecondaryPane>

    {#if !selectedProject}
      <div class="project-detail-pane">
        <EmptyState
          fill
          class="master-detail-empty"
          title={t('projects.detail.empty')}
        />
      </div>
    {:else}
      {#key selectedProject.project_id}
        <div
          class="project-detail-pane"
          bind:this={editorElement}
          data-testid={`project-panel-${selectedProject.project_id}`}
        >
          <div class="project-detail-scroll page-scroll">
            <div class="management-header">
              <div class="detail-top">
                <div>
                  <div class="detail-heading-row">
                    <h2 class="detail-heading view-header__title">
                      {selectedProject.display_name ||
                        selectedProject.project_id}
                    </h2>
                    {#if needsRePoint(selectedProject)}
                      <StatusChip variant="error">
                        {t('projects.rePoint.title')}
                      </StatusChip>
                    {/if}
                  </div>
                  <div class="detail-sub">
                    {projectLocation(selectedProject)}
                  </div>
                </div>
              </div>
            </div>

            {#if projectsState.editError}
              <Banner variant="error" role="alert">
                {projectsState.editError}
              </Banner>
            {/if}

            {#snippet overviewSection()}
              <ProjectOverviewPanel
                bind:projectsState
                {projectsController}
                {handleManualSave}
              >
                {#snippet repositoryActions()}
                  <div class="detail-btns">
                    <Button
                      variant="secondary"
                      data-testid={`project-repoint-${selectedProject.project_id}`}
                      onClick={() => openRePoint(selectedProject)}
                    >
                      {t('projects.rePoint.submit')}
                    </Button>
                    <Button
                      variant="danger"
                      data-testid={`project-remove-${selectedProject.project_id}`}
                      disabled={removeDisabled(selectedProject)}
                      onClick={() => removeOne(selectedProject)}
                    >
                      {t('projects.remove')}
                    </Button>
                  </div>{/snippet}
              </ProjectOverviewPanel>
            {/snippet}
            {#snippet contextSection()}
              <div
                class="projects-part"
                role="group"
                aria-labelledby="project-part-context"
              >
                <header class="projects-part__head">
                  <p class="projects-part__title" id="project-part-context">
                    {t('projects.part.context')}
                  </p>
                  <p class="projects-part__desc">
                    {t('projects.part.contextSummary')}
                  </p>
                </header>
                <ProjectContextPanel bind:projectsState {projectsController} />
                <ProjectMemoryPanel
                  projectId={selectedProject.project_id}
                  enabled={projectsState.editForm.memory_enabled}
                  onEnabledChange={(value) =>
                    (projectsState.editForm.memory_enabled = value)}
                  refreshToken={memoriesRefreshToken}
                  {onToast}
                />
                <ProjectAccessPanel
                  {projectsState}
                  {projectsController}
                  {onToast}
                  {onOpenSkill}
                  {skillsRefreshToken}
                  {agentsRefreshToken}
                  {projectsRefreshToken}
                />
              </div>
            {/snippet}
            {#snippet teamSection()}
              <div
                class="projects-part"
                role="group"
                aria-labelledby="project-part-team"
              >
                <header class="projects-part__head">
                  <p class="projects-part__title" id="project-part-team">
                    {t('projects.part.team')}
                  </p>
                  <p class="projects-part__desc">
                    {t('projects.part.teamSummary')}
                  </p>
                </header>
                <ProjectDefaultsPanel
                  bind:projectsState
                  {projectsController}
                  {onNavigateToSettingsPanel}
                  {trackModelDropdownOpen}
                />
                <ProjectTeamPanel
                  requestedMember={navigation.place[0] ===
                    selectedProject.project_id && navigation.place[1] === 'team'
                    ? navigation.place[2]
                    : ''}
                  bind:findingsExpanded
                  bind:projectsState
                  {projectsController}
                  {trackModelDropdownOpen}
                  {updateToolAccessOverride}
                  {clearOverride}
                  {navigateToExtensions}
                >
                  {#snippet scanAction()}
                    <Button
                      variant="tertiary"
                      data-testid="project-repository-rescan"
                      loading={projectsState.scanRefreshRequested}
                      disabled={projectsState.scanLoading}
                      onClick={refreshScan}
                    >
                      {projectsState.scanRefreshRequested
                        ? t('projects.repository.rescanning')
                        : t('projects.repository.rescan')}
                    </Button>{/snippet}
                </ProjectTeamPanel>
              </div>
            {/snippet}
            <ContributionSurface
              surface="project.editor.sections"
              context={{
                project_id: selectedProject.project_id,
                editor_mode: 'edit',
                view: 'projects',
              }}
              data={{
                editor: {
                  id: selectedProject.project_id,
                  mode: 'edit',
                  values: {
                    display_name: String(
                      projectsState.editForm.display_name ?? '',
                    ).slice(0, 1024),
                  },
                },
              }}
              commands={{ 'editor.focus': focusEditorField }}
              builtins={[
                {
                  id: 'core:project.editor.overview',
                  title: t('projects.repositorySection'),
                  order: 10,
                  render: overviewSection,
                },
                {
                  id: 'core:project.editor.context',
                  title: t('projects.part.context'),
                  order: 20,
                  render: contextSection,
                },
                {
                  id: 'core:project.editor.team',
                  title: t('projects.part.team'),
                  order: 30,
                  render: teamSection,
                },
              ]}
            />
            <div class="management-footer">
              <SaveStatus
                type="submit"
                form="project-settings-form"
                data-testid={`project-save-${selectedProject.project_id}`}
                saving={projectsState.editSaving ||
                  projectsState.overrideBusyKey !== ''}
                pending={projectAutosave.hasChanges()}
              />
            </div>
          </div>
        </div>
      {/key}
    {/if}
  </div>

  <ProjectDialogs bind:projectsState {projectsController} />
  <ContextMenu {menu} onClose={() => (menu = null)} />
</section>
