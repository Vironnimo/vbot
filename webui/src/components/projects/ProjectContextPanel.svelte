<script>
  // The Project's Instructions & Memory section (webui/design.md ->
  // Configuration page design requirement): two groups of setting rows. The
  // first says what every Agent loads (main instruction file, folder
  // instructions, Additional files, Session-start commands); the second
  // turns Project Memory on, and `children` add its Memory entries row.
  import { createServerFile } from '$lib/api.js';
  import { t } from '$lib/i18n.js';
  import { isImeComposing } from '$lib/keyboard.js';
  import { contextCommandsSummary } from '$lib/contextCommands.js';
  import DisclosureRow from '../ui/DisclosureRow.svelte';
  import InfoHint from '../ui/InfoHint.svelte';
  import SortableList from '../ui/SortableList.svelte';
  import PathField from '../ui/PathField.svelte';
  import { tooltip } from '$lib/tooltip.js';
  import TextField from '../ui/TextField.svelte';
  import TextArea from '../ui/TextArea.svelte';
  import Toggle from '../ui/Toggle.svelte';
  let { projectsState = $bindable(), projectsController, children } = $props();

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

  // Closed, the Additional files row counts the files and the missing ones.
  let additionalFilesSummary = $derived.by(() => {
    const files = projectsState.editForm.auto_load;
    const count =
      files.length === 0
        ? t('projects.instructions.additionalNone')
        : files.length === 1
          ? t('projects.instructions.additionalOne')
          : t('projects.instructions.additionalCount', { count: files.length });
    const missing = files.filter((file) =>
      instructionStatus.missing.includes(file),
    ).length;
    return missing
      ? `${count} · ${t('projects.instructions.additionalMissing', { count: missing })}`
      : count;
  });

  // A stored path can occur more than once. Keep each occurrence sortable
  // without changing its key when another file moves past it.
  let fileRows = $derived.by(() => {
    const counts = Object.create(null);
    return projectsState.editForm.auto_load.map((path) => {
      const occurrence = counts[path] ?? 0;
      counts[path] = occurrence + 1;
      return { id: JSON.stringify([path, occurrence]), path };
    });
  });

  function addAutoLoadEntries(paths) {
    const previous = projectsState.editForm.auto_load;
    const present = new Set(previous);
    const added = [...new Set(paths.map((path) => path.trim()))].filter(
      (path) => path && !present.has(path),
    );
    if (added.length)
      projectsController.updateEditField('auto_load', [...previous, ...added]);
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
    <div class="s-section__body cfg-stack">
      <div class="s-group projects-context-group">
        <div
          class="s-row s-row--compact"
          data-testid="project-main-instruction-file"
        >
          <div class="s-row-info">
            <div class="s-row-label">{t('projects.instructions.main')}</div>
            <div class="s-row-desc">{mainFileSummary}</div>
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
            <div class="s-row-label">
              {t('projects.instructions.folders')}
              <InfoHint text={t('projects.instructions.foldersHelp')} />
            </div>
            <div class="s-row-desc">
              {projectsState.editForm.folder_instructions
                ? t('projects.instructions.foldersOn')
                : t('projects.instructions.foldersOff')}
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
        <DisclosureRow
          label={t('projects.instructions.additional')}
          summary={additionalFilesSummary}
          toggleLabel={t('projects.instructions.additionalAria')}
          attached={false}
          blockId="project-auto-load-block"
          blockClass="projects-auto-load"
        >
          {#if projectsState.editForm.auto_load.length > 0}
            <SortableList
              class="projects-file-list"
              itemClass="projects-file-row"
              itemFocusable
              items={fileRows}
              getLabel={(row) => row.path}
              disabled={projectsState.editSaving}
              aria-label={t('projects.instructions.additional')}
              onReorder={(from, to) =>
                projectsController.moveAutoLoadEntry(from, to)}
            >
              {#snippet item(row, index)}
                {@const filePath = row.path}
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
          {/if}
          <div class="projects-file-add">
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
        </DisclosureRow>
        <DisclosureRow
          label={t('projects.contextCommands.title')}
          labelFor="project-context-commands"
          help={t('projects.contextCommands.help')}
          summary={contextCommandsSummary(
            projectsState.editForm.context_commands,
          )}
          toggleLabel={t('contextCommands.aria')}
          blockId="project-context-commands-block"
        >
          <TextArea
            id="project-context-commands"
            code
            autoGrow
            rows={2}
            value={projectsState.editForm.context_commands}
            placeholder={t('projects.contextCommands.placeholder')}
            ariaLabel={t('projects.contextCommands.title')}
            onInput={(next) =>
              projectsController.updateEditField('context_commands', next)}
          />
        </DisclosureRow>
      </div>
      <div class="s-group projects-memory-group">
        <div class="s-row s-row--compact">
          <div class="s-row-info">
            <div class="s-row-label">
              {t('memory.projectEnabled')}
              <InfoHint text={t('memory.projectEnabledHelp')} />
            </div>
            <div class="s-row-desc">
              {projectsState.editForm.memory_enabled
                ? t('projects.memoryOn')
                : t('projects.memoryOff')}
            </div>
          </div>
          <div class="s-row-control">
            <Toggle
              checked={projectsState.editForm.memory_enabled}
              ariaLabel={t('memory.projectEnabled')}
              onChange={(next) =>
                projectsController.updateEditField('memory_enabled', next)}
            />
          </div>
        </div>
        {@render children?.()}
      </div>
    </div>
  </section>
</div>
