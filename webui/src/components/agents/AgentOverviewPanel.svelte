<script>
  // The Agent page's Model section: one card with the Model and its thinking
  // effort side by side, and a summary strip for fallbacks and sampling
  // (`AgentModelSettings.svelte`, webui/design.md -> Configuration page
  // design requirement). Name, description, Placement and Default project
  // live in the identity header (`AgentIdentityHeader.svelte`).
  import { t } from '$lib/i18n.js';
  import { AGENT_FORM_MODE_EDIT } from '$lib/agentForm.js';
  import Button from '../ui/Button.svelte';
  import AgentModelSettings from './AgentModelSettings.svelte';

  let {
    availableModels,
    availableConnections,
    onModelDropdownOpenChange,
    formValues = $bindable(),
    formMode,
    formErrors,
    fieldError,
    navigateToAgentDefaults,
    inheritSource,
    inheritDisplayValue,
    inheritedValue,
  } = $props();
</script>

<div class="agents-view__part" id="agent-detail-panel-overview">
  <section class="s-section" aria-labelledby="agent-section-model">
    <header class="s-section__head">
      <h3 class="s-section__title" id="agent-section-model">
        {t('agents.detail.model')}
      </h3>
      {#if formMode === AGENT_FORM_MODE_EDIT}
        <div class="s-section__aside">
          <Button variant="tertiary" onClick={navigateToAgentDefaults}>
            {t('inherit.editGlobalDefaults')}
          </Button>
        </div>
      {/if}
    </header>
    <div class="s-section__body">
      <AgentModelSettings
        bind:formValues
        card
        {availableModels}
        {availableConnections}
        {formErrors}
        {fieldError}
        {inheritSource}
        {inheritDisplayValue}
        {inheritedValue}
        {onModelDropdownOpenChange}
      />
    </div>
  </section>
</div>
