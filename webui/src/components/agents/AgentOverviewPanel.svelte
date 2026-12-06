<script>
  import { t } from '$lib/i18n.js';
  import {
    agentProfileParams,
    useAgentProfileBinding,
  } from '$lib/agentProfileBinding.js';
  import { suggestAgentDescription } from '$lib/api.js';
  import {
    AGENT_DESCRIPTION_MAX_LENGTH,
    AGENT_FORM_MODE_EDIT,
  } from '$lib/agentForm.js';
  import Button from '../ui/Button.svelte';
  import Dropdown from '../Dropdown.svelte';
  import TextField from '../ui/TextField.svelte';
  import InfoHint from '../ui/InfoHint.svelte';
  import AgentModelSettings from './AgentModelSettings.svelte';
  import AgentSoul from './AgentSoul.svelte';
  import AgentPlacementPanel from './AgentPlacementPanel.svelte';
  import AgentUsedBy from './AgentUsedBy.svelte';
  import { agentPlacement } from '$lib/agentPlacement.js';
  let {
    agent = null,
    agents = [],
    onPlacementChanged = async () => {},
    availableModels,
    availableConnections,
    projectOptions,
    projectCatalogError,
    onModelDropdownOpenChange,
    formValues = $bindable(),
    formMode,
    formErrors,
    fieldError,
    navigateToAgentDefaults,
    inheritSource,
    inheritDisplayValue,
  } = $props();

  const binding = useAgentProfileBinding();
  // Placement belongs to the Agent itself: built-in and Extension Agents and
  // a Team member's profile have none.
  let placementEditable = $derived(
    Boolean(agent && !agent.builtin && !agent.extension_owner),
  );
  let showUsedBy = $derived(
    placementEditable &&
      agentPlacement(agent).kind === 'helper' &&
      !binding?.(),
  );
  let projectDropdownOptions = $derived(buildProjectDropdownOptions());
  let isSuggesting = $state(false);
  let suggestError = $state('');

  // Drafts a description from the saved Agent's files; the user reviews and
  // saves it like any other edit.
  async function suggestDescription() {
    if (isSuggesting || !formValues.id) return;
    isSuggesting = true;
    suggestError = '';
    try {
      const result = await suggestAgentDescription(
        formValues.id,
        agentProfileParams(binding, formValues.id),
      );
      if (typeof result?.description === 'string' && result.description) {
        formValues.description = result.description;
      }
    } catch (error) {
      suggestError = t('agents.form.descriptionSuggestError', {
        error: error?.message || t('errors.generic'),
      });
    } finally {
      isSuggesting = false;
    }
  }

  function buildProjectDropdownOptions() {
    const options = [
      {
        value: '',
        label: t('agents.form.noProject'),
      },
      ...(Array.isArray(projectOptions) ? projectOptions : []),
    ];
    const selected = formValues.root_project_id;
    if (selected && !options.some((option) => option.value === selected)) {
      options.push({
        value: selected,
        label: t('agents.form.unavailableProject'),
        secondaryLabel: selected,
        disabled: true,
      });
    }
    return options;
  }
</script>

<div class="agents-view__part" id="agent-detail-panel-overview">
  <section class="s-section" aria-labelledby="agent-section-general">
    <header class="s-section__head">
      <h3 class="s-section__title" id="agent-section-general">
        {t('agents.detail.general')}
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
      <div class="s-group">
        <div class="s-row">
          <div class="s-row-info">
            <label class="s-row-label" for="agent-name">
              {t('agents.form.name')}
            </label>
            {#if formErrors.name}
              <p
                class="agents-view__row-error"
                id="agent-name-error"
                role="alert"
              >
                {fieldError('name')}
              </p>
            {/if}
          </div>
          <div class="s-row-control">
            <TextField
              id="agent-name"
              invalid={Boolean(formErrors.name)}
              aria-describedby={formErrors.name
                ? 'agent-name-error'
                : undefined}
              value={formValues.name}
              onInput={(next) => (formValues.name = next)}
            />
          </div>
        </div>

        <div class="s-row">
          <div class="s-row-info">
            <div class="s-row-label">
              <label for="agent-description">
                {t('agents.form.description')}
              </label>
              <InfoHint text={t('agents.form.descriptionHelp')} />
            </div>
            {#if formErrors.description || suggestError}
              <p
                class="agents-view__row-error"
                id="agent-description-error"
                role="alert"
              >
                {formErrors.description
                  ? fieldError('description')
                  : suggestError}
              </p>
            {/if}
          </div>
          <div class="s-row-control agents-view__field-with-action">
            <TextField
              id="agent-description"
              invalid={Boolean(formErrors.description)}
              aria-describedby={formErrors.description || suggestError
                ? 'agent-description-error'
                : undefined}
              value={formValues.description}
              placeholder={t('agents.form.descriptionPlaceholder')}
              maxlength={AGENT_DESCRIPTION_MAX_LENGTH}
              onInput={(next) => {
                formValues.description = next;
                suggestError = '';
              }}
            />
            {#if formMode === AGENT_FORM_MODE_EDIT}
              <Button
                variant="tertiary"
                onClick={suggestDescription}
                disabled={isSuggesting}
              >
                {isSuggesting
                  ? t('agents.form.descriptionSuggesting')
                  : t('agents.form.descriptionSuggest')}
              </Button>
            {/if}
          </div>
        </div>

        <AgentModelSettings
          bind:formValues
          collapsible
          {availableModels}
          {availableConnections}
          {formErrors}
          {fieldError}
          {inheritSource}
          {inheritDisplayValue}
          {onModelDropdownOpenChange}
        />

        {#if placementEditable}
          <AgentPlacementPanel
            {agent}
            {agents}
            onChanged={onPlacementChanged}
          />
        {/if}

        {#if formMode === AGENT_FORM_MODE_EDIT}
          <div class="s-row">
            <div class="s-row-info">
              <div class="s-row-label">
                <label for="agent-project">{t('agents.form.project')}</label>
                <InfoHint text={t('agents.form.projectHelp')} />
              </div>
              {#if projectCatalogError}
                <div class="s-row-desc" id="agent-project-help">
                  {t('agents.form.projectUnavailableHelp')}
                </div>
              {/if}
            </div>
            <div class="s-row-control">
              <Dropdown
                id="agent-project"
                value={formValues.root_project_id ?? ''}
                options={projectDropdownOptions}
                disabled={Boolean(projectCatalogError)}
                ariaLabel={t('agents.form.project')}
                ariaDescribedby={projectCatalogError
                  ? 'agent-project-help'
                  : undefined}
                triggerClass="agents-view__dropdown"
                onValueChange={(selectedValue) => {
                  formValues.root_project_id = selectedValue || null;
                }}
              />
            </div>
          </div>
        {/if}

        {#if formMode === AGENT_FORM_MODE_EDIT && agent}
          <AgentSoul
            agentId={agent.id}
            agentName={agent.name}
            refreshKey={agent}
          />
        {/if}
      </div>
      {#if showUsedBy}
        <AgentUsedBy {agent} {agents} onChanged={onPlacementChanged} />
      {/if}
    </div>
  </section>
</div>
