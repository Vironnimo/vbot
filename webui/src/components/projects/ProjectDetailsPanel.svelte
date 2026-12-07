<script>
  // "Repository & advanced": the closed section that ends the Project page
  // (webui/design.md -> Configuration page design requirement, rule 5) with
  // the repository folder and its Re-point action, then removing the
  // Project.
  import { t } from '$lib/i18n.js';
  import Button from '../ui/Button.svelte';
  import { projectLocation } from './projectLabels.js';

  let { project, removeDisabled = false, onRePoint, onRemove } = $props();

  let expanded = $state(false);
</script>

<details
  class="s-section management-topic projects-advanced"
  id="project-detail-panel-details"
  bind:open={expanded}
>
  <summary class="s-section__head cfg-advanced__summary">
    <span
      class="disclosure-chevron"
      class:disclosure-chevron--open={expanded}
      aria-hidden="true"
    ></span>
    <h3 class="s-section__title">{t('projects.advancedSection')}</h3>
  </summary>
  <div class="s-section__body">
    <div class="s-group">
      <div class="s-row s-row--compact">
        <div class="s-row-info">
          <div class="s-row-label">{t('projects.details.repository')}</div>
          <div class="s-row-desc projects-advanced__path">
            {projectLocation(project)}
          </div>
        </div>
        <div class="s-row-control">
          <Button
            variant="secondary"
            data-testid={`project-repoint-${project.project_id}`}
            onClick={onRePoint}
          >
            {t('projects.rePoint.submit')}
          </Button>
        </div>
      </div>
      <div class="s-row s-row--compact">
        <div class="s-row-info">
          <div class="s-row-label">{t('projects.removeTitle')}</div>
          <div class="s-row-desc">{t('projects.removeHelp')}</div>
        </div>
        <div class="s-row-control">
          <Button
            variant="danger"
            data-testid={`project-remove-${project.project_id}`}
            disabled={removeDisabled}
            onClick={onRemove}
          >
            {t('projects.remove')}
          </Button>
        </div>
      </div>
    </div>
  </div>
</details>
