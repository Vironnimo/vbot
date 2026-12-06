<script>
  // How an Agent runs: its Model with the thinking effort, the fallback chain,
  // and the collapsed Advanced sampling block. It edits the bound
  // Agent form values (`createAgentFormValues`), and an empty field shows
  // what it inherits (`inheritSource`/`inheritDisplayValue` read the Agent's
  // `effective` block). An Agent's page and the Librarian's Settings panel
  // both use it; `idPrefix` keeps their element ids apart. `children`
  // continues the group with more rows of the same Agent (Live voice adds
  // its Tools there). `nested` renders the rows inside a disclosure of a
  // larger group (Live voice's Agent for requests) instead of a group of
  // their own. `collapsible` renders the rows straight into the caller's
  // group: the Model row leads, and Thinking effort, the fallback chain and
  // Advanced sampling stay hidden until its disclosure button opens them.
  import '../../styles/agentModelSettings.css';
  import { t } from '$lib/i18n.js';
  import {
    reasoningForModelValue,
    effortOptionsForReasoning,
    effortForReasoning,
    samplingRecommendationsForModelValue,
    THINKING_EFFORT_OPTIONS,
  } from '$lib/agentForm.js';
  import SearchableDropdown from '../SearchableDropdown.svelte';
  import Dropdown from '../Dropdown.svelte';
  import SamplingSettings from '../sampling/SamplingSettings.svelte';
  import Button from '../ui/Button.svelte';
  import {
    selectModelValue,
    filterModelSelectOptions,
    buildModelSelectOptions,
    modelFilterFooterLabel,
    modelSelectionParts,
    modelSelectionValue,
    parseModelSelectionValue,
  } from '$lib/modelSelection.js';
  import {
    defaultChoiceValue,
    defaultOptionLabel,
    markDefaultOption,
  } from '$lib/defaultChoice.js';

  const noop = () => {};

  let {
    availableModels = [],
    availableConnections = [],
    formValues = $bindable(),
    formErrors = {},
    fieldError = noop,
    inheritSource,
    inheritDisplayValue,
    onModelDropdownOpenChange = noop,
    idPrefix = 'agent',
    nested = false,
    collapsible = false,
    children,
  } = $props();

  // Whether a collapsible Model row shows its details. They stay mounted, so
  // settings search and validation still reach them; a sampling error opens
  // them.
  let detailsOpen = $state(false);
  let detailsHidden = $derived(collapsible && !detailsOpen);
  let rowClass = $derived(collapsible ? 'agent-model-settings' : '');

  $effect(() => {
    if (collapsible && (formErrors.temperature || formErrors.top_p)) {
      detailsOpen = true;
    }
  });

  // The closed Model row names the details that differ from what it
  // inherits: its own thinking effort and the fallback count.
  let detailsSummary = $derived(
    [
      formValues.thinking_effort
        ? t('agents.form.thinkingSummary', {
            effort: effortLabel(formValues.thinking_effort),
          })
        : '',
      formValues.fallback_models.length
        ? t(
            formValues.fallback_models.length === 1
              ? 'agents.form.fallbackSummaryOne'
              : 'agents.form.fallbackSummary',
            { count: formValues.fallback_models.length },
          )
        : '',
    ]
      .filter(Boolean)
      .join(' · '),
  );

  // The row's text toggles its details too; its controls keep their own
  // clicks.
  function handleModelRowClick(event) {
    if (
      event.target.closest('button, a, input, select, textarea') ||
      window.getSelection()?.toString()
    )
      return;
    detailsOpen = !detailsOpen;
  }

  let showAllModels = $state(false);

  let allModelOptions = $derived(
    selectModelOptions(formValues.model, inheritModelLabel('model')),
  );

  let modelOptions = $derived(
    filterModelSelectOptions(allModelOptions, {
      showAll: showAllModels,
      selectedModelValue: formValues.model,
    }),
  );

  let modelFilterFooter = $derived(
    modelFilterFooterLabel({
      showAll: showAllModels,
      hiddenCount: allModelOptions.length - modelOptions.length,
    }),
  );

  let modelSelectValue = $derived(
    selectModelValue(formValues.model, modelOptions),
  );

  // The control column is narrow: the trigger's card splits the choice into
  // the complete Model id and its Connection, and says where an inherited
  // Model comes from.
  let modelTriggerTooltip = $derived(modelTriggerDetails(formValues.model));

  // The Model a Run would use: the Agent's own, else the inherited global
  // default. Its catalog recommendations are offered beside the sampling
  // fields.
  let samplingRecommendations = $derived(
    samplingRecommendationsForModelValue(
      formValues.model || inheritedModelValue(),
      availableModels,
    ),
  );

  let samplingFields = $derived({
    temperature: samplingField('temperature'),
    top_p: samplingField('top_p'),
  });

  function inheritedModelValue() {
    return inheritSource('model') === 'global_default'
      ? inheritDisplayValue('model')
      : '';
  }

  function samplingField(fieldName) {
    return {
      value: formValues[fieldName],
      hint:
        inheritSource(fieldName) === 'global_default'
          ? t('inherit.hint', { value: inheritDisplayValue(fieldName) })
          : t('inherit.hintProviderDefault'),
      error: formErrors[fieldName] ? fieldError(fieldName) : '',
      recommended: samplingRecommendations[fieldName],
    };
  }

  function modelTriggerDetails(value) {
    const inherited = value ? '' : inheritedModelValue();
    if (!value && !inherited) {
      return { text: t('agents.details.modelNotConfigured'), placement: 'top' };
    }
    const parts = modelSelectionParts(value || inherited, availableConnections);
    return {
      text: inherited ? t('agents.details.modelInherited') : '',
      rows: [
        { label: t('agents.form.model'), value: parts.model },
        {
          label: t('agents.details.connection'),
          value:
            parts.connection ||
            (inherited ? '' : t('agents.details.anyConnection')),
        },
      ],
      placement: 'top',
    };
  }

  // The fallback chain binds to the raw ordered list. Every row shares one
  // unfiltered option catalog — a chain is short (max 5) and rows stay
  // comparable, so no per-row show/hide footer is needed.
  const MAX_FALLBACK_MODEL_ROWS = 5;

  let allFallbackModelOptions = $derived(
    selectModelOptions('', t('agents.form.fallbackModelInherit')),
  );

  let fallbackModelRows = $derived(
    formValues.fallback_models.map((binding) => ({
      binding,
      selectValue: selectModelValue(binding, allFallbackModelOptions),
    })),
  );

  let canAddFallbackModelRow = $derived(
    formValues.fallback_models.length < MAX_FALLBACK_MODEL_ROWS,
  );

  let selectedModelReasoning = $derived(
    reasoningForModelValue(formValues.model, availableModels),
  );

  // A non-reasoning model has no effort to steer — the control is disabled.
  // Reasoning support is treated as enabled unless the catalog says ``false``
  // (an unknown/custom model stays editable).
  let effortDropdownDisabled = $derived(
    selectedModelReasoning?.supported === false,
  );

  // The inherited effort is the level marked "(default)"; with none set the
  // Provider decides.
  let inheritedThinkingEffort = $derived(
    inheritSource('thinking_effort') === 'global_default'
      ? inheritDisplayValue('thinking_effort')
      : '',
  );

  let thinkingEffortOptions = $derived(
    markDefaultOption(
      effortOptionsForReasoning(selectedModelReasoning)
        .filter(Boolean)
        .map((option) => ({ value: option, label: effortLabel(option) })),
      {
        defaultValue: inheritedThinkingEffort,
        fallbackLabel: inheritedThinkingEffort
          ? defaultOptionLabel(effortLabel(inheritedThinkingEffort))
          : t('inherit.optionProviderDefault'),
      },
    ),
  );

  let thinkingEffortValue = $derived(
    defaultChoiceValue(formValues.thinking_effort, {
      defaultValue: inheritedThinkingEffort,
    }),
  );

  function selectModelOptions(selectedModelValue, emptyLabel) {
    return buildModelSelectOptions({
      models: availableModels,
      connections: availableConnections,
      selectedModelValue,
      emptyLabel,
    });
  }

  function updateModelSelection(selectedValue) {
    const selection = parseModelSelectionValue(selectedValue);
    formValues.model = modelSelectionValue(
      selection.model,
      selection.connectionLocalId,
    );
    formValues.thinking_effort = effortForReasoning(
      formValues.thinking_effort,
      reasoningForModelValue(
        formValues.model || inheritedModelValue(),
        availableModels,
      ),
    );
  }

  function updateFallbackModelEntry(index, selectedValue) {
    const selection = parseModelSelectionValue(selectedValue);
    const next = [...formValues.fallback_models];
    next[index] = modelSelectionValue(
      selection.model,
      selection.connectionLocalId,
    );
    formValues.fallback_models = next;
  }

  function addFallbackModelEntry() {
    formValues.fallback_models = [...formValues.fallback_models, ''];
  }

  function removeFallbackModelEntry(index) {
    formValues.fallback_models = formValues.fallback_models.filter(
      (_, entryIndex) => entryIndex !== index,
    );
  }

  function effortLabel(option) {
    return THINKING_EFFORT_OPTIONS.includes(option)
      ? t(`agents.form.thinkingEffortOption.${option}`)
      : option;
  }

  // The empty-option label for the model / fallback-model select. Uses that
  // field's effective source: a global default fills the value; a fully
  // unconfigured model shows "Inherit (not configured)".
  function inheritModelLabel(fieldName) {
    if (inheritSource(fieldName) === 'global_default') {
      return defaultOptionLabel(inheritDisplayValue(fieldName));
    }
    return t('inherit.optionNotConfigured');
  }
</script>

{#snippet rows()}
  <!-- svelte-ignore a11y_click_events_have_key_events, a11y_no_static_element_interactions (pointer shortcut for the row; the details button is the keyboard control) -->
  <div
    class={['s-row', rowClass, collapsible && 's-entity__head--toggle']}
    onclick={collapsible ? handleModelRowClick : undefined}
  >
    <div class="s-row-info">
      <label class="s-row-label" for={`${idPrefix}-model`}>
        {t('agents.form.model')}
      </label>
      {#if collapsible && !detailsOpen && detailsSummary}
        <div class="s-row-desc">{detailsSummary}</div>
      {/if}
    </div>
    <div
      class={['s-row-control', collapsible && 'agent-model-settings__control']}
    >
      <SearchableDropdown
        id={`${idPrefix}-model`}
        value={modelSelectValue}
        options={modelOptions}
        placeholder={inheritModelLabel('model')}
        searchPlaceholder={t('agents.form.modelSearchPlaceholder')}
        emptyLabel={t('agents.form.modelSearchEmpty')}
        ariaLabel={t('agents.form.model')}
        triggerClass="agent-model-settings__dropdown"
        triggerTooltip={modelTriggerTooltip}
        footerActionLabel={modelFilterFooter}
        onFooterAction={() => (showAllModels = !showAllModels)}
        onOpenChange={onModelDropdownOpenChange}
        onValueChange={updateModelSelection}
      />
      {#if collapsible}
        <Button
          variant="tertiary"
          icon
          class="s-disclosure-btn"
          aria-controls={`${idPrefix}-model-details`}
          aria-expanded={detailsOpen}
          ariaLabel={t('agents.form.modelDetailsAria')}
          onClick={() => (detailsOpen = !detailsOpen)}
        >
          <span
            class="disclosure-chevron"
            class:disclosure-chevron--open={detailsOpen}
            aria-hidden="true"
          ></span>
        </Button>
      {/if}
    </div>
  </div>

  <div
    class={['s-row', rowClass]}
    id={collapsible ? `${idPrefix}-model-details` : undefined}
    hidden={detailsHidden}
  >
    <div class="s-row-info">
      <label class="s-row-label" for={`${idPrefix}-thinking-effort`}>
        {t('agents.form.thinkingEffort')}
      </label>
      <div class="s-row-desc" id={`${idPrefix}-thinking-effort-help`}>
        {effortDropdownDisabled
          ? t('agents.form.thinkingEffortUnsupported')
          : t('agents.form.thinkingEffortDescription')}
      </div>
    </div>
    <div class="s-row-control">
      <Dropdown
        id={`${idPrefix}-thinking-effort`}
        value={thinkingEffortValue}
        options={thinkingEffortOptions}
        disabled={effortDropdownDisabled}
        ariaLabel={t('agents.form.thinkingEffort')}
        ariaDescribedby={`${idPrefix}-thinking-effort-help`}
        triggerClass="agent-model-settings__dropdown"
        listClass="agent-model-settings__thinking-list"
        onValueChange={(selectedValue) => {
          formValues.thinking_effort = selectedValue;
        }}
      />
    </div>
  </div>

  <div
    class={['s-row', 'agent-model-settings__fallbacks', rowClass]}
    hidden={detailsHidden}
  >
    <div class="s-row-info">
      <div class="s-row-label" id={`${idPrefix}-fallback-models-label`}>
        {t('agents.form.fallbackModels')}
      </div>
      <div class="s-row-desc">
        {t('agents.form.fallbackModelsHelp')}
      </div>
    </div>
    <div class="s-row-control agent-model-settings__fallback-list">
      {#each fallbackModelRows as row, index (index)}
        <div class="agent-model-settings__fallback-row">
          <SearchableDropdown
            id={`${idPrefix}-fallback-model-${index}`}
            value={row.selectValue}
            options={allFallbackModelOptions}
            placeholder={t('agents.form.fallbackModelPlaceholder')}
            searchPlaceholder={t('agents.form.modelSearchPlaceholder')}
            emptyLabel={t('agents.form.modelSearchEmpty')}
            ariaLabel={`${t('agents.form.fallbackModels')} ${index + 1}`}
            triggerClass="agent-model-settings__dropdown"
            onOpenChange={onModelDropdownOpenChange}
            onValueChange={(selectedValue) =>
              updateFallbackModelEntry(index, selectedValue)}
          />
          <button
            type="button"
            class="agent-model-settings__fallback-remove"
            aria-label={t('agents.form.removeFallbackModel')}
            onclick={() => removeFallbackModelEntry(index)}
          >
            ×
          </button>
        </div>
      {/each}
      {#if canAddFallbackModelRow}
        <button
          type="button"
          class="agent-model-settings__fallback-add"
          onclick={addFallbackModelEntry}
        >
          {t('agents.form.addFallbackModel')}
        </button>
      {/if}
    </div>
  </div>

  <SamplingSettings
    {idPrefix}
    fields={samplingFields}
    onChange={(fieldName, value) => (formValues[fieldName] = value)}
    onClear={(fieldName) => (formValues[fieldName] = '')}
    hidden={detailsHidden}
  />
{/snippet}

{#if collapsible}
  {@render rows()}
  {@render children?.()}
{:else}
  <div
    class={nested
      ? 's-group__rows agent-model-settings'
      : 's-group agent-model-settings'}
  >
    {@render rows()}
    {@render children?.()}
  </div>
{/if}
