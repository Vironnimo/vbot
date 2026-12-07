<script>
  // The Project page's identity header (webui/design.md -> Configuration
  // page design requirement): the display name as an inline-editable title,
  // then one quiet meta line with the repository path, a Re-point marker
  // while the repository is missing, and the id. The form is the page's save
  // target (`SaveStatus form="project-settings-form"`), so Enter in the
  // title saves.
  import { t } from '$lib/i18n.js';
  import { needsRePoint } from '$lib/projectsView.js';
  import StatusChip from '../ui/StatusChip.svelte';
  import TextField from '../ui/TextField.svelte';
  import { projectLocation } from './projectLabels.js';

  let { project, projectsState, projectsController, handleManualSave } =
    $props();
</script>

<form
  class="cfg-identity projects-identity"
  id="project-settings-form"
  onsubmit={handleManualSave}
>
  <h2 class="cfg-identity__heading">
    <TextField
      id="project-edit-name"
      class="cfg-identity__title"
      ariaLabel={t('projects.manage.displayName')}
      placeholder={project.project_id}
      value={projectsState.editForm.display_name}
      onInput={(next) =>
        projectsController.updateEditField('display_name', next)}
    />
  </h2>
  <div class="cfg-identity__meta">
    {#if needsRePoint(project)}
      <StatusChip variant="error">{t('projects.rePoint.title')}</StatusChip>
    {/if}
    <span class="cfg-identity__code projects-identity__path"
      >{projectLocation(project)}</span
    >
    <span class="cfg-identity__sep" aria-hidden="true"></span>
    <span class="cfg-identity__code">{project.project_id}</span>
  </div>
</form>
