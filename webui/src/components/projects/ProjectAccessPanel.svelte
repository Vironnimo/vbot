<script>
  import { onDestroy } from 'svelte';
  import { t } from '$lib/i18n.js';
  import { skillInventory } from '$lib/api.js';
  import SkillDialogs from '../skills/SkillDialogs.svelte';
  import SkillSelectionPanel from '../skills/SkillSelectionPanel.svelte';
  import { createSkillActions } from '../skills/actions.svelte.js';
  import {
    projectSkillPatch,
    projectSkillView,
  } from '../skills/skillAccess.js';
  import { projectRowMenu } from '../skills/skillMenus.js';
  import { skillCatalogFromInventory } from '../skills/skillsView.js';
  import TextField from '../ui/TextField.svelte';
  import PathField from '../ui/PathField.svelte';
  import ProjectSourceList from './ProjectSourceList.svelte';
  import { isImeComposing } from '$lib/keyboard.js';
  import Button from '../ui/Button.svelte';
  import ContextMenu from '../ui/ContextMenu.svelte';
  import { contextMenuAnchor } from '../ui/contextMenu.js';
  import { buildProjectSkillRows, sourceKind } from '$lib/projectsView.js';
  import DisclosureRow from '../ui/DisclosureRow.svelte';
  import InfoHint from '../ui/InfoHint.svelte';
  import { sourceCountLabel } from './projectLabels.js';

  const noop = () => {};

  let {
    projectsState,
    projectsController,
    onToast = noop,
    // Opens a Skill's page in the Skills manager: (projectId, skillId).
    onOpenSkill = noop,
    skillsRefreshToken = 0,
    agentsRefreshToken = 0,
    projectsRefreshToken = 0,
  } = $props();

  // The Skill inventory behind the rows' menus: each row's package, so a
  // Skill can be opened, edited, turned off or deleted where it is listed.
  let skillCatalog = $state({ skills: [], agents: [], projects: [] });
  let skillCatalogRequest = 0;
  let destroyed = false;
  onDestroy(() => (destroyed = true));

  async function loadSkillCatalog() {
    const request = ++skillCatalogRequest;
    // A scan can change the winning copy without changing any Skill name
    // or emitting a resource event. Never offer the previous scan's actions.
    skillCatalog = { skills: [], agents: [], projects: [] };
    if (!projectsState.activeScanSkills.length) return;
    try {
      const result = await skillInventory();
      if (destroyed || request !== skillCatalogRequest) return;
      skillCatalog = skillCatalogFromInventory(result);
    } catch {
      // Without the inventory the rows keep their toggles; menus offer only
      // the Project switch and Copy name.
    }
  }

  // Read after each Project scan and on Skill, Agent or Project changes.
  $effect(() => {
    void [skillsRefreshToken, agentsRefreshToken, projectsRefreshToken];
    void loadSkillCatalog();
  });

  const skillActions = createSkillActions({
    get inventory() {
      return skillCatalog.skills;
    },
    get agents() {
      return skillCatalog.agents;
    },
    inspected: null,
    get onToast() {
      return onToast;
    },
    loadInventory: loadSkillCatalog,
  });

  let projectSkillRows = $derived(
    buildProjectSkillRows({
      projectSkills: projectsState.activeScanSkills,
      skillsProjectDisabled: projectsState.editForm.skills_project_disabled,
    }),
  );

  // Project Skills as one selection group, shared with the Skills manager's
  // Project view; toggles edit the draft's disabled list.
  let skillView = $derived(
    projectSkillView(
      projectSkillRows.map((row) => ({
        ...row,
        active: row.enabled,
        packageId: packages.get(row.name)?.id ?? null,
        source: packages.get(row.name)?.source_label,
      })),
    ),
  );

  let skillQuery = $state('');

  let skillSources = $derived(
    projectsState.editForm.sources.filter(
      (source) => sourceKind(source, projectsState.activeSources) === 'skills',
    ),
  );

  // The package each row's name resolves to in this Project (the inventory's
  // Project pool), so the row menu acts on the copy the Project uses.
  let packages = $derived.by(() => {
    const byId = new Map(skillCatalog.skills.map((entry) => [entry.id, entry]));
    return new Map(
      (
        skillCatalog.projects.find(
          (project) => project.project_id === projectsState.selectedProjectId,
        )?.skills ?? []
      ).map((row) => [row.name, byId.get(row.package_id)]),
    );
  });

  let skillMenu = $state(null);

  function openSkillMenu(_groupId, item, event) {
    const projectId = projectsState.selectedProjectId;
    skillMenu = {
      ...contextMenuAnchor(event),
      ...projectRowMenu(
        item,
        {
          projectName:
            projectsState.editForm.display_name ||
            projectsController.selectedProject()?.display_name ||
            projectId,
          entry: packages.get(item.name),
          toggle: (on) => setProjectSkills([item.name], on),
        },
        {
          open: (entry) => onOpenSkill(projectId, entry.id),
          edit: (entry) => void skillActions.startEdit(entry),
          copyName: (name) => void skillActions.copyName(name),
          setDisabled: (entry, disabled) =>
            skillActions.setDisabled(entry, disabled),
          remove: (entry) => skillActions.requestDelete(entry),
        },
      ),
    };
  }

  function setProjectSkills(names, active) {
    const patch = projectSkillPatch(projectsState.editForm, names, active);
    for (const [field, values] of Object.entries(patch))
      projectsController.replaceListField(field, values);
  }

  function setSkillGroup(_groupId, active) {
    const group = skillView.groups[0];
    if (group)
      setProjectSkills(
        group.items.map((item) => item.name),
        active,
      );
  }

  // The folder being added: typed or browsed, absolute or inside the
  // repository; the server stores it and refuses one it cannot use.
  let folderDraft = $state('');
  let folderError = $state('');
  let folderAdding = $state(false);

  function setFolderDraft(next) {
    folderDraft = next;
    folderError = '';
  }

  function addOnEnter(event) {
    if (event.key !== 'Enter' || isImeComposing(event)) return;
    event.preventDefault();
    void addFolders([folderDraft]);
  }

  async function addFolders(paths) {
    if (!paths.length || folderAdding) return;
    folderAdding = true;
    folderError = '';
    const result = await projectsController.addSkillFolders(paths);
    folderAdding = false;
    if (result.ok) folderDraft = '';
    else folderError = result.error;
  }
</script>

<div class="management-topic" id="project-detail-panel-access">
  <section class="s-section" aria-labelledby="project-section-skills">
    <header class="s-section__head">
      <h3 class="s-section__title" id="project-section-skills">
        {t('projects.detail.sectionSkills')}
      </h3>
      <InfoHint text={t('projects.manage.allowedSkillsHelp')} />
    </header>
    <!-- The Skill selection is open, the rarely changed Skill folders stay
         closed below it. -->
    <div class="s-section__body cfg-stack">
      <SkillSelectionPanel
        groups={skillView.groups}
        active={skillView.active}
        total={skillView.total}
        query={skillQuery}
        showFilter
        onQuery={(next) => (skillQuery = next)}
        onToggle={(_groupId, name, active) => setProjectSkills([name], active)}
        onSetAll={setSkillGroup}
        onSetItems={(items, active) =>
          setProjectSkills(
            items.map((item) => item.name),
            active,
          )}
        onContextMenu={openSkillMenu}
        columns
        emptyTitle={t('skills.empty.project')}
        emptyHelp={t('skills.empty.projectHelp')}
      />

      <div class="s-group">
        <DisclosureRow
          label={t('projects.sources.skillsTitle')}
          help={t('projects.sources.skillsHelp')}
          summary={sourceCountLabel(skillSources)}
          attached={false}
          blockId="project-skill-folders-block"
          blockClass="s-group__block--list"
        >
          <ProjectSourceList
            {projectsState}
            {projectsController}
            kind="skills"
          />
          <div class="s-group__block projects-file-add">
            {#if projectsController.selectedProject()?.ssh_directory}
              <TextField
                id="project-skill-folder-add"
                class="projects-file-input"
                code
                disabled={folderAdding}
                value={folderDraft}
                invalid={folderError !== ''}
                placeholder={t('projects.sources.folderPlaceholder')}
                ariaLabel={t('projects.sources.addFolder')}
                onInput={setFolderDraft}
                onkeydown={addOnEnter}
              />
            {:else}
              <PathField
                id="project-skill-folder-add"
                class="projects-file-input"
                mode="directory"
                startPath={projectsController.selectedProject()?.cwd ?? ''}
                projectShortcuts
                rememberLocation={`project-skill-folders.${projectsState.selectedProjectId}`}
                onSelectMany={addFolders}
                disabled={folderAdding}
                value={folderDraft}
                invalid={folderError !== ''}
                placeholder={t('projects.sources.folderPlaceholder')}
                ariaLabel={t('projects.sources.addFolder')}
                onInput={setFolderDraft}
                onkeydown={addOnEnter}
              />
            {/if}
            <Button
              variant="secondary"
              data-testid="project-skill-folder-add"
              loading={folderAdding}
              disabled={folderDraft.trim().length === 0}
              onClick={() => addFolders([folderDraft])}
            >
              {t('projects.sources.addFolder')}
            </Button>
          </div>
          {#if folderError}
            <div
              class="s-group__block s-group__note projects-source-problem"
              role="alert"
            >
              {folderError}
            </div>
          {/if}
        </DisclosureRow>
      </div>
    </div>
  </section>
</div>

<SkillDialogs actions={skillActions} />
<ContextMenu menu={skillMenu} onClose={() => (skillMenu = null)} />
