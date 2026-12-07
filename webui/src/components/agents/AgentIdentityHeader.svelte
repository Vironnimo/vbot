<script>
  // The Agent page's identity header (webui/design.md -> Configuration page
  // design requirement): the name as an inline-editable title, the
  // description as an editable line with Suggest, then one quiet meta line
  // with Placement, the Default project ("Starts in") and the id. Name and
  // description edit the autosaved form; Placement saves on its own
  // (`AgentPlacementPanel.svelte`).
  import { t } from '$lib/i18n.js';
  import {
    agentProfileParams,
    useAgentProfileBinding,
  } from '$lib/agentProfileBinding.js';
  import { suggestAgentDescription } from '$lib/api.js';
  import {
    AGENT_DESCRIPTION_MAX_LENGTH,
    AGENT_FORM_MODE_CREATE,
    AGENT_FORM_MODE_EDIT,
  } from '$lib/agentForm.js';
  import Button from '../ui/Button.svelte';
  import Dropdown from '../Dropdown.svelte';
  import InfoHint from '../ui/InfoHint.svelte';
  import TextField from '../ui/TextField.svelte';
  import AgentPlacementPanel from './AgentPlacementPanel.svelte';

  let {
    agent = null,
    agents = [],
    onPlacementChanged = async () => {},
    projectOptions,
    projectCatalogError,
    formValues = $bindable(),
    formMode,
    formErrors,
    fieldError,
  } = $props();

  const binding = useAgentProfileBinding();
  // Placement belongs to the Agent itself: built-in and Extension Agents and
  // a Team member's profile have none.
  let placementEditable = $derived(
    Boolean(agent && !agent.builtin && !agent.extension_owner),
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
      { value: '', label: t('agents.form.noProject') },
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

<header class="cfg-identity agent-identity">
  <h2 class="cfg-identity__heading">
    <TextField
      id="agent-name"
      class="cfg-identity__title"
      ariaLabel={t('agents.form.name')}
      placeholder={t('agents.form.namePlaceholder')}
      invalid={Boolean(formErrors.name)}
      aria-describedby={formErrors.name ? 'agent-name-error' : undefined}
      value={formValues.name}
      onInput={(next) => (formValues.name = next)}
    />
  </h2>
  {#if formErrors.name}
    <p class="cfg-error" id="agent-name-error" role="alert">
      {fieldError('name')}
    </p>
  {/if}
  <div class="cfg-identity__description">
    <TextField
      id="agent-description"
      class="cfg-identity__line"
      ariaLabel={t('agents.form.description')}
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
    <InfoHint text={t('agents.form.descriptionHelp')} />
    {#if formMode === AGENT_FORM_MODE_EDIT}
      <Button
        variant="tertiary"
        class="agent-identity__suggest"
        onClick={suggestDescription}
        disabled={isSuggesting}
      >
        {isSuggesting
          ? t('agents.form.descriptionSuggesting')
          : t('agents.form.descriptionSuggest')}
      </Button>
    {/if}
  </div>
  {#if formErrors.description || suggestError}
    <p class="cfg-error" id="agent-description-error" role="alert">
      {formErrors.description ? fieldError('description') : suggestError}
    </p>
  {/if}

  <div class="cfg-identity__meta">
    {#if placementEditable}
      <AgentPlacementPanel {agent} {agents} onChanged={onPlacementChanged} />
      <span class="cfg-identity__sep" aria-hidden="true"></span>
    {/if}
    {#if formMode === AGENT_FORM_MODE_EDIT}
      <span class="agent-identity__field">
        <span id="agent-project-label">{t('agents.form.projectShort')}</span>
        <Dropdown
          id="agent-project"
          value={formValues.root_project_id ?? ''}
          options={projectDropdownOptions}
          disabled={Boolean(projectCatalogError)}
          ariaLabel={t('agents.form.project')}
          ariaDescribedby={projectCatalogError
            ? 'agent-project-help'
            : undefined}
          triggerClass="agent-identity__pill"
          onValueChange={(selectedValue) => {
            formValues.root_project_id = selectedValue || null;
          }}
        />
        <InfoHint text={t('agents.form.projectHelp')} />
        {#if projectCatalogError}
          <span class="agent-identity__warn" id="agent-project-help"
            >{t('agents.form.projectUnavailableHelp')}</span
          >
        {/if}
      </span>
      <span class="cfg-identity__sep" aria-hidden="true"></span>
      <span class="cfg-identity__code agent-identity__id">
        {t('agents.detail.idValue', { id: agent?.id ?? formValues.id })}
      </span>
    {:else if formMode === AGENT_FORM_MODE_CREATE}
      <span class="cfg-identity__code agent-identity__id"
        >{t('agents.detail.newSubtitle')}</span
      >
    {/if}
  </div>
</header>
