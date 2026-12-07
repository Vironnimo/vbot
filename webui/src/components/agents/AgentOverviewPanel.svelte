<script>
  // The Agent page's Model section: one card with the Model and its thinking
  // effort side by side, and a closed row for fallbacks and sampling
  // (`AgentModelSettings.svelte`, webui/design.md -> Configuration page
  // design requirement). Values inherited from the Shared defaults carry
  // "(default)" in the controls; the title's "?" says where they come from.
  import { t } from '$lib/i18n.js';
  import InfoHint from '../ui/InfoHint.svelte';
  import AgentModelSettings from './AgentModelSettings.svelte';

  let {
    availableModels,
    availableConnections,
    onModelDropdownOpenChange,
    formValues = $bindable(),
    formErrors,
    fieldError,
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
      <InfoHint text={t('agents.detail.modelHelp')} />
    </header>
    <div class="s-section__body">
      <AgentModelSettings
        bind:formValues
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
