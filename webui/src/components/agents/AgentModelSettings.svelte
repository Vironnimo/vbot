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
  // their own. `card` renders the Agent page's Model card (webui/design.md ->
  // Configuration page design requirement): the Model picker and the
  // Thinking effort segments on one line, a note when a Model change moves
  // the effort, and a summary strip of the fallback chain and sampling whose
  // Edit opens them.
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
  import InfoHint from '../ui/InfoHint.svelte';
  import SegmentedControl from '../ui/SegmentedControl.svelte';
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
    card = false,
    children,
  } = $props();

  // Whether the card's fallback chain and sampling fields are open. They
  // stay mounted, so settings search and validation still reach them; a
  // sampling error opens them.
  let detailsOpen = $state(false);
  let detailsHidden = $derived(card && !detailsOpen);
  // What the last Model change did to the chosen effort, until the effort
  // is chosen again.
  let effortNote = $state('');

  $effect(() => {
    if (card && (formErrors.temperature || formErrors.top_p)) {
      detailsOpen = true;
    }
  });

  // The strip names the fallback chain and the sampling values in force.
  let fallbackSummary = $derived(
    formValues.fallback_models.filter(Boolean).length
      ? formValues.fallback_models
          .filter(Boolean)
          .map(
            (value) =>
              modelSelectionParts(value, availableConnections).model || value,
          )
          .join(', ')
      : t('agents.form.fallbackNone'),
  );

  let samplingSummary = $derived(
    [
      String(formValues.temperature ?? '').trim()
        ? t('sampling.summaryTemperature', { value: formValues.temperature })
        : '',
      String(formValues.top_p ?? '').trim()
        ? t('sampling.summaryTopP', { value: formValues.top_p })
        : '',
    ]
      .filter(Boolean)
      .join(' · ') ||
      (inheritSource('temperature') === 'global_default' ||
      inheritSource('top_p') === 'global_default'
        ? t('agents.form.samplingShared')
        : t('agents.form.samplingProvider')),
  );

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

  // The segments: the Model's levels, the inherited one marked "(default)"
  // (a separate Provider default leads while the default is unknown).
  let effortSegments = $derived(
    markDefaultOption(
      effortOptionsForReasoning(selectedModelReasoning)
        .filter(Boolean)
        .map((option) => ({
          value: option,
          label: t(`agents.form.effortLevel.${option}`),
        })),
      {
        defaultValue: inheritedThinkingEffort,
        fallbackLabel: inheritedThinkingEffort
          ? defaultOptionLabel(
              t(`agents.form.effortLevel.${inheritedThinkingEffort}`),
            )
          : t('inherit.optionProviderDefault'),
      },
    ).map((option) =>
      option.value === ''
        ? {
            ...option,
            tooltip: inheritedThinkingEffort
              ? t('agents.form.effortDefaultShared')
              : t('agents.form.effortDefaultProvider'),
          }
        : option,
    ),
  );

  // A full ladder (an unknown Model) is too wide beside the picker; it takes
  // its own line.
  let effortStacked = $derived(effortSegments.length > 6);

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
    const previous = formValues.thinking_effort;
    formValues.thinking_effort = effortForReasoning(
      previous,
      reasoningForModelValue(
        formValues.model || inheritedModelValue(),
        availableModels,
      ),
    );
    effortNote = effortChangeNote(previous, formValues.thinking_effort);
  }

  function effortChangeNote(previous, next) {
    if (!previous || previous === next) return '';
    const model =
      modelSelectionParts(
        formValues.model || inheritedModelValue(),
        availableConnections,
      ).model || t('agents.form.model');
    const from = t(`agents.form.effortLevel.${previous}`);
    return next
      ? t('agents.form.effortSnapped', {
          from,
          model,
          to: t(`agents.form.effortLevel.${next}`),
        })
      : t('agents.form.effortCleared', { from, model });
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

{#snippet modelPicker()}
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
{/snippet}

{#snippet cardContent()}
  <div class={['cfg-pair', effortStacked && 'agent-model-card--stacked']}>
    <div class="agent-model-card__model">
      <label class="cfg-label" for={`${idPrefix}-model`}>
        {t('agents.form.model')}
      </label>
      {@render modelPicker()}
    </div>
    <div class="agent-model-card__effort">
      <div class="cfg-label" id={`${idPrefix}-thinking-effort-label`}>
        {t('agents.form.thinkingEffort')}
        <InfoHint text={t('agents.form.thinkingEffortCardHelp')} />
      </div>
      {#if effortDropdownDisabled}
        <p
          class="agent-model-card__no-effort"
          id={`${idPrefix}-thinking-effort`}
        >
          {t('agents.form.thinkingEffortNone')}
        </p>
      {:else}
        <SegmentedControl
          id={`${idPrefix}-thinking-effort`}
          fill
          value={thinkingEffortValue}
          options={effortSegments}
          ariaLabelledby={`${idPrefix}-thinking-effort-label`}
          onChange={(selectedValue) => {
            formValues.thinking_effort = selectedValue;
            effortNote = '';
          }}
        />
      {/if}
    </div>
  </div>
  {#if effortNote}
    <p class="cfg-note" role="status">{effortNote}</p>
  {/if}
  <div class="cfg-strip">
    <span
      >{t('agents.form.fallbackModels')}
      <span class="cfg-strip__value">{fallbackSummary}</span></span
    >
    <span aria-hidden="true">·</span>
    <span
      >{t('agents.form.sampling')}
      <span class="cfg-strip__value">{samplingSummary}</span></span
    >
    <Button
      variant="tertiary"
      class="cfg-strip__end"
      aria-expanded={detailsOpen}
      aria-controls={`${idPrefix}-model-details`}
      onClick={() => (detailsOpen = !detailsOpen)}
      >{detailsOpen
        ? t('agents.form.modelDetailsDone')
        : t('common.edit')}</Button
    >
  </div>
  <div
    class="cfg-strip-body s-group__rows agent-model-card__details"
    id={`${idPrefix}-model-details`}
    hidden={detailsHidden}
  >
    {@render fallbackRow()}
    <SamplingSettings
      {idPrefix}
      expanded
      fields={samplingFields}
      onChange={(fieldName, value) => (formValues[fieldName] = value)}
      onClear={(fieldName) => (formValues[fieldName] = '')}
    />
  </div>
{/snippet}

{#snippet rows()}
  <div class="s-row">
    <div class="s-row-info">
      <label class="s-row-label" for={`${idPrefix}-model`}>
        {t('agents.form.model')}
      </label>
    </div>
    <div class="s-row-control">
      {@render modelPicker()}
    </div>
  </div>

  <div class="s-row">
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

  {@render fallbackRow()}

  <SamplingSettings
    {idPrefix}
    fields={samplingFields}
    onChange={(fieldName, value) => (formValues[fieldName] = value)}
    onClear={(fieldName) => (formValues[fieldName] = '')}
  />
{/snippet}

{#snippet fallbackRow()}
  <div class="s-row agent-model-settings__fallbacks">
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
{/snippet}

{#if card}
  <div class="cfg-card agent-model-settings agent-model-card">
    {@render cardContent()}
    {@render children?.()}
  </div>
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
