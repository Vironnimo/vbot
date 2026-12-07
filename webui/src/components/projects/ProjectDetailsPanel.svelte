<script>
  // "Repository & advanced": the closed disclosure row that ends the Project
  // page (webui/design.md -> Configuration page design requirement) with the
  // repository folder and its Re-point action, then removing the Project.
  import { t } from '$lib/i18n.js';
  import Button from '../ui/Button.svelte';
  import DisclosureRow from '../ui/DisclosureRow.svelte';
  import { projectLocation } from './projectLabels.js';

  let { project, removeDisabled = false, onRePoint, onRemove } = $props();

  let expanded = $state(false);
</script>

<section
  class="s-section management-topic projects-advanced"
  id="project-detail-panel-details"
  aria-label={t('projects.advancedSection')}
>
  <div class="s-group">
    <DisclosureRow
      label={t('projects.advancedSection')}
      summary={t('projects.advancedSummary')}
      bind:open={expanded}
      attached={false}
      blockId="project-detail-advanced-block"
      blockClass="s-group__block--list s-group__rows s-group__rows--flush"
    >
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
    </DisclosureRow>
  </div>
</section>
