<script>
  // The Agent page's identity header (webui/design.md -> Configuration page
  // design requirement): the name as an inline-editable title, the
  // description as an editable line with Suggest, then one quiet meta line:
  // the Default project as a folder pill, a chip for a Placement other than
  // In chat, and the id. Name and description edit the autosaved form; the
  // Placement itself is chosen in Workspace & advanced
  // (`AgentPlacementPanel.svelte`).
  import { fromAction } from 'svelte/attachments';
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
  import { agentPlacement } from '$lib/agentPlacement.js';
  import { tooltip } from '$lib/tooltip.js';
  import Button from '../ui/Button.svelte';
  import Dropdown from '../Dropdown.svelte';
  import InfoHint from '../ui/InfoHint.svelte';
  import StatusChip from '../ui/StatusChip.svelte';
  import TextField from '../ui/TextField.svelte';

  let {
    agent = null,
    agents = [],
    projectOptions,
    projectCatalogError,
    formValues = $bindable(),
    formMode,
    formErrors,
    fieldError,
  } = $props();

  const binding = useAgentProfileBinding();
  // Almost every Agent is In chat, which needs no mark; a Helper or Private
  // Agent shows its Placement as a quiet chip.
  let placement = $derived(agent ? agentPlacement(agent) : { kind: 'chat' });
  let placementChip = $derived(
    placement.kind === 'helper'
      ? {
          label: t('agents.placement.helper'),
          help: t('agents.placement.helperHelp'),
        }
      : placement.kind === 'private'
        ? placement.orphaned
          ? {
              label: t('agents.placement.orphaned'),
              help: t('agents.placement.orphanedHelp'),
              variant: 'warn',
            }
          : {
              label: t('agents.placement.privateTo', {
                owner:
                  agents.find((other) => other.id === placement.owner_id)
                    ?.name || placement.owner_id,
              }),
              help: t('agents.placement.privateHelp'),
            }
        : null,
  );
  let projectDropdownOptions = $derived(buildProjectDropdownOptions());
  let isSuggesting = $state(false);
  let suggestError = $state('');
  let descriptionEdits = 0;

  // Drafts a description from the saved Agent's files; the user reviews and
  // saves it like any other edit.
  async function suggestDescription() {
    if (isSuggesting || !formValues.id) return;
    const previous = formValues.description;
    const edits = descriptionEdits;
    const unchanged = () =>
      edits === descriptionEdits && previous === formValues.description;
    isSuggesting = true;
    suggestError = '';
    try {
      const result = await suggestAgentDescription(
        formValues.id,
        agentProfileParams(binding, formValues.id),
      );
      if (
        unchanged() &&
        typeof result?.description === 'string' &&
        result.description
      ) {
        formValues.description = result.description;
      }
    } catch (error) {
      if (!unchanged()) return;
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
      placeholder={t('agents.form.descriptionEmpty')}
      maxlength={AGENT_DESCRIPTION_MAX_LENGTH}
      onInput={(next) => {
        descriptionEdits++;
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
    {#if formMode === AGENT_FORM_MODE_EDIT}
      <span class="agent-identity__field agent-identity__project">
        <svg
          class="agent-identity__project-icon"
          viewBox="0 0 16 16"
          width="13"
          height="13"
          aria-hidden="true"
        >
          <path
            d="M2 4.5V12a1 1 0 0 0 1 1h10a1 1 0 0 0 1-1V6a1 1 0 0 0-1-1H8L6.5 3H3a1 1 0 0 0-1 1.5z"
          />
        </svg>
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
          triggerTooltip={t('agents.form.project')}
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
      {#if placementChip}
        <span class="cfg-identity__sep" aria-hidden="true"></span>
        <StatusChip
          variant={placementChip.variant}
          class="agent-identity__placement"
          tabindex="0"
          data-testid="agent-placement-chip"
          {@attach fromAction(tooltip, () => placementChip.help)}
          >{placementChip.label}</StatusChip
        >
      {/if}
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
