<script>
  import { createServerFile } from '$lib/api.js';
  import { t } from '$lib/i18n.js';
  import { isImeComposing } from '$lib/keyboard.js';
  import InfoHint from '../ui/InfoHint.svelte';
  import SortableList from '../ui/SortableList.svelte';
  import PathField from '../ui/PathField.svelte';
  import { tooltip } from '$lib/tooltip.js';
  import Toggle from '../ui/Toggle.svelte';
  import TextField from '../ui/TextField.svelte';
  import TextArea from '../ui/TextArea.svelte';
  let { projectsState = $bindable(), projectsController } = $props();

  // Additional files are picked inside the Project folder, relative to it.
  let project = $derived(projectsController.selectedProject());
  // What the server found when the Project was last loaded or saved.
  let instructionStatus = $derived(
    projectsController.selectedProject()?.instruction_status ?? {
      main_file: null,
      missing: [],
    },
  );
  let mainFileSummary = $derived(
    instructionStatus.main_file
      ? projectsState.editForm.auto_instructions
        ? t('projects.instructions.mainLoaded', {
            file: instructionStatus.main_file,
          })
        : t('projects.instructions.mainFound', {
            file: instructionStatus.main_file,
          })
      : t('projects.instructions.mainNone'),
  );

  function addAutoLoadEntries(paths) {
    const previous = projectsState.editForm.auto_load;
    const next = [
      ...new Set([
        ...previous,
        ...paths.map((path) => path.trim()).filter(Boolean),
      ]),
    ];
    if (next.length !== previous.length)
      projectsController.updateEditField('auto_load', next);
    projectsState.autoLoadDraft = '';
  }

  function removeAutoLoadEntry(index) {
    projectsController.updateEditField(
      'auto_load',
      projectsState.editForm.auto_load.filter(
        (_, position) => position !== index,
      ),
    );
  }

  function handleAutoLoadKeydown(event) {
    if (event.key === 'Enter' && !isImeComposing(event)) {
      event.preventDefault();
      addAutoLoadEntries([projectsState.autoLoadDraft]);
    }
  }
</script>

<div class="management-topic" id="project-detail-panel-context">
  <section class="s-section" aria-labelledby="project-section-auto-load">
    <header class="s-section__head">
      <h3 class="s-section__title" id="project-section-auto-load">
        {t('projects.detail.sectionInstructions')}
      </h3>
      <InfoHint text={t('projects.detail.autoLoadInfo')} />
    </header>
    <div class="s-section__body">
      <div class="s-group">
        <div class="s-row s-row--compact">
          <div class="s-row-info">
            <div class="s-row-label">{t('projects.instructions.main')}</div>
            <div class="s-row-desc" data-testid="project-main-instruction-file">
              {mainFileSummary}
            </div>
          </div>
          <div class="s-row-control">
            <Toggle
              checked={projectsState.editForm.auto_instructions}
              ariaLabel={t('projects.instructions.main')}
              onChange={(next) =>
                projectsController.updateEditField('auto_instructions', next)}
            />
          </div>
        </div>
        <div class="s-row s-row--compact">
          <div class="s-row-info">
            <div class="s-row-label">{t('projects.instructions.folders')}</div>
            <div class="s-row-desc">
              {t('projects.instructions.foldersHelp')}
            </div>
          </div>
          <div class="s-row-control">
            <Toggle
              checked={projectsState.editForm.folder_instructions}
              ariaLabel={t('projects.instructions.folders')}
              onChange={(next) =>
                projectsController.updateEditField('folder_instructions', next)}
            />
          </div>
        </div>
      </div>
      <div class="s-subhead">
        <h4 class="s-subhead__title">
          {t('projects.instructions.additional')}
        </h4>
      </div>
      <div class="s-group projects-auto-load">
        {#if projectsState.editForm.auto_load.length > 0}
          <SortableList
            class="projects-file-list"
            itemClass="projects-file-row"
            itemFocusable
            items={projectsState.editForm.auto_load}
            getKey={(filePath) => filePath}
            getLabel={(filePath) => filePath}
            disabled={projectsState.editSaving}
            aria-label={t('projects.instructions.additional')}
            onReorder={(from, to) =>
              projectsController.moveAutoLoadEntry(from, to)}
          >
            {#snippet item(filePath, index)}
              <span
                class="projects-file-name"
                use:tooltip={{
                  text: filePath,
                  mono: true,
                  whenTruncated: true,
                }}>{filePath}</span
              >
              {#if instructionStatus.missing.includes(filePath)}
                <span class="projects-file-missing"
                  >{t('projects.instructions.missing')}</span
                >
              {/if}
              <button
                type="button"
                class="projects-file-remove"
                data-testid={`project-auto-load-remove-${index}`}
                aria-label={t('projects.manage.autoLoadRemove', {
                  file: filePath,
                })}
                onclick={() => removeAutoLoadEntry(index)}
              >
                ×
              </button>
            {/snippet}
          </SortableList>
        {:else}
          <div class="s-group__block s-group__note">
            {t('projects.manage.autoLoadEmpty')}
          </div>
        {/if}
        <div class="s-group__block projects-file-add">
          {#if project?.ssh_directory}
            <TextField
              id="project-edit-auto-load"
              class="projects-file-input"
              code
              value={projectsState.autoLoadDraft}
              placeholder={t('projects.manage.autoLoadPlaceholder')}
              ariaLabel={t('projects.manage.autoLoad')}
              onInput={(next) => (projectsState.autoLoadDraft = next)}
              onkeydown={handleAutoLoadKeydown}
            />
          {:else}
            <PathField
              id="project-edit-auto-load"
              class="projects-file-input"
              mode="file"
              createFile={createServerFile}
              root={project?.cwd ?? ''}
              value={projectsState.autoLoadDraft}
              placeholder={t('projects.manage.autoLoadPlaceholder')}
              ariaLabel={t('projects.manage.autoLoad')}
              browseLabel={t('projects.manage.autoLoadBrowse')}
              onInput={(next) => {
                projectsState.autoLoadDraft = next;
              }}
              onSelect={(path) => addAutoLoadEntries([path])}
              onSelectMany={addAutoLoadEntries}
              rememberLocation="project-additional-files"
              onkeydown={handleAutoLoadKeydown}
            />
          {/if}
        </div>
      </div>
    </div>
  </section>

  <section class="s-section" aria-labelledby="project-section-context-commands">
    <header class="s-section__head">
      <h3 class="s-section__title" id="project-section-context-commands">
        {t('projects.contextCommands.title')}
      </h3>
    </header>
    <p class="s-section__desc" id="project-context-commands-help">
      {t('projects.contextCommands.help')}
    </p>
    <div class="s-section__body">
      <TextArea
        id="project-context-commands"
        code
        autoGrow
        rows={2}
        value={projectsState.editForm.context_commands}
        placeholder={t('projects.contextCommands.placeholder')}
        ariaLabel={t('projects.contextCommands.title')}
        aria-describedby="project-context-commands-help"
        disabled={projectsState.editSaving}
        onInput={(next) =>
          projectsController.updateEditField('context_commands', next)}
      />
    </div>
  </section>
</div>
