<script>
  import {
    getSettings as reloadDraftSettings,
    updateSettings as submitDraftSettings,
  } from '$lib/api.js';

  import { onDestroy, untrack } from 'svelte';

  import SegmentedControl from '../ui/SegmentedControl.svelte';
  import ModelPicker from '../ModelPicker.svelte';
  import SaveStatus from '../ui/SaveStatus.svelte';
  import DisclosureRow from '../ui/DisclosureRow.svelte';
  import InfoHint from '../ui/InfoHint.svelte';
  import SamplingSettings from '../sampling/SamplingSettings.svelte';
  import { tooltip } from '$lib/tooltip.js';
  import {
    createDebouncedAutosave,
    useAutosaveContext,
  } from '$lib/autosave.js';
  import { t } from '$lib/i18n.js';
  import { parseSamplingValue } from '$lib/agentForm.js';
  import { createSettingsEditorDraft } from '$lib/settingsEditorDraft.svelte.js';
  import { modelSelectionParts } from '$lib/modelSelection.js';
  import { createModelCatalog } from '$lib/modelCatalog.svelte.js';
  import {
    buildAgentDefaultsPayload,
    normalizeAgentDefaultsSettings,
  } from '$lib/settingsView.js';

  const noop = () => {};
  const AGENT_THINKING_EFFORT_OPTIONS = Object.freeze([
    'none',
    'minimal',
    'low',
    'medium',
    'high',
    'xhigh',
    'max',
  ]);

  function normalizeAgentDefaultsFormValues(rawSettings) {
    const normalized = normalizeAgentDefaultsSettings(rawSettings);

    return {
      model: normalized.model,
      fallback_models: normalized.fallback_models,
      temperature:
        normalized.temperature === null ? '' : String(normalized.temperature),
      top_p: normalized.top_p === null ? '' : String(normalized.top_p),
      thinking_effort: normalized.thinking_effort ?? '',
    };
  }

  let {
    settings = null,
    onCommit = noop,
    onError = noop,
    modelsRefreshToken = 0,
  } = $props();

  let agentDefaults = $state(
    untrack(() => normalizeAgentDefaultsFormValues(settings)),
  );
  let saving = $state(false);
  const agentDefaultsDraft = createSettingsEditorDraft({
    reload: reloadDraftSettings,
    submit: submitDraftSettings,
    getSettings: () => settings,
    onError: (message) => onError(message),
    fromSettings: normalizeAgentDefaultsFormValues,
    read: () => agentDefaults,
    write: (next) => (agentDefaults = next),
    toPayload: buildAgentDefaultsPayload,
  });
  const catalog = createModelCatalog(
    () => modelsRefreshToken,
    (message) => onError(message),
  );
  const MAX_FALLBACK_MODEL_ROWS = 5;
  let canAddFallbackModelRow = $derived(
    agentDefaults.fallback_models.length < MAX_FALLBACK_MODEL_ROWS,
  );
  let thinkingEffortSegments = $derived(
    AGENT_THINKING_EFFORT_OPTIONS.map((option) => ({
      value: option,
      label: t(`agents.form.effortLevel.${option}`),
    })),
  );
  // Keep the fields mounted inside the disclosure so settings search can find them.
  let detailsOpen = $state(false);
  let fallbackSummary = $derived(
    agentDefaults.fallback_models.filter(Boolean).length
      ? agentDefaults.fallback_models
          .filter(Boolean)
          .map(
            (value) =>
              modelSelectionParts(value, catalog.connections).model || value,
          )
          .join(', ')
      : t('agents.form.fallbackNone'),
  );
  let samplingSummary = $derived(
    [
      String(agentDefaults.temperature ?? '').trim()
        ? t('sampling.summaryTemperature', { value: agentDefaults.temperature })
        : '',
      String(agentDefaults.top_p ?? '').trim()
        ? t('sampling.summaryTopP', { value: agentDefaults.top_p })
        : '',
    ]
      .filter(Boolean)
      .join(' · ') || t('agents.form.samplingProvider'),
  );
  // A global default serves every Model, so no single Model's recommendation
  // is offered here.
  let samplingFields = $derived({
    temperature: {
      value: agentDefaults.temperature,
      error: parseSamplingValue('temperature', agentDefaults.temperature).error
        ? t('errors.validation')
        : '',
      clearLabel: t('inherit.resetToProviderDefault'),
    },
    top_p: {
      value: agentDefaults.top_p,
      error: parseSamplingValue('top_p', agentDefaults.top_p).error
        ? t('errors.validation')
        : '',
      clearLabel: t('inherit.resetToProviderDefault'),
    },
  });
  let samplingInvalid = $derived(
    Boolean(samplingFields.temperature.error || samplingFields.top_p.error),
  );
  $effect(() => {
    if (samplingInvalid) detailsOpen = true;
  });
  let saveDisabled = $derived(
    saving || samplingInvalid || !agentDefaultsDraftHasChanges(),
  );
  const autosaveContext = useAutosaveContext();
  const agentDefaultsAutosave = createDebouncedAutosave({
    getSnapshot: () => ({ ...agentDefaults }),
    hasChanges: agentDefaultsDraftHasChanges,
    save: saveAgentDefaults,
  });
  const unregisterAgentDefaultsAutosave = autosaveContext.register(
    agentDefaultsAutosave.participant,
  );

  onDestroy(() => {
    unregisterAgentDefaultsAutosave();
    agentDefaultsAutosave.cancelPendingTimer();
  });

  $effect(() => {
    if (saveDisabled) {
      return;
    }

    agentDefaultsAutosave.scheduleRun();

    return () => {
      agentDefaultsAutosave.cancelPendingTimer();
    };
  });

  function agentDefaultsMatch(left, right) {
    const normalizedLeft = normalizeAgentDefaultsSettings(left);
    const normalizedRight = normalizeAgentDefaultsSettings(right);

    return (
      normalizedLeft.model === normalizedRight.model &&
      JSON.stringify(normalizedLeft.fallback_models) ===
        JSON.stringify(normalizedRight.fallback_models) &&
      normalizedLeft.temperature === normalizedRight.temperature &&
      normalizedLeft.top_p === normalizedRight.top_p &&
      normalizedLeft.thinking_effort === normalizedRight.thinking_effort
    );
  }

  // Dirty state, scheduling and saving all compare the normalized draft (the
  // payload that would be sent) with the persisted values, so an empty
  // fallback row or a respelled sampling value that normalizes to the stored
  // value is not a pending change.
  function agentDefaultsDraftHasChanges() {
    return samplingInvalid || !agentDefaultsMatch(agentDefaults, settings);
  }

  function handleAgentDefaultsChange(key, value) {
    agentDefaults = {
      ...agentDefaults,
      [key]: value,
    };
    onError('');
  }

  function addFallbackModelEntry() {
    handleAgentDefaultsChange('fallback_models', [
      ...agentDefaults.fallback_models,
      '',
    ]);
  }

  function removeFallbackModelEntry(index) {
    handleAgentDefaultsChange(
      'fallback_models',
      agentDefaults.fallback_models.filter(
        (_, entryIndex) => entryIndex !== index,
      ),
    );
  }

  async function saveAgentDefaults() {
    if (samplingInvalid) return false;
    if (!agentDefaultsDraftHasChanges()) {
      return true;
    }

    return agentDefaultsDraft.save({
      onCommit,
      onError,
      setSaving: (value) => (saving = value),
    });
  }
</script>

<div class="cfg-card cfg-card--split agent-defaults-card">
  <div class="cfg-pair">
    <div class="agent-defaults-card__field">
      <div class="cfg-label">
        <label for="settings-defaults-model">
          {t('settings.defaults.model')}
        </label>
        <InfoHint text={t('settings.defaults.modelDescription')} />
      </div>
      <ModelPicker
        id="settings-defaults-model"
        {catalog}
        value={agentDefaults.model}
        emptyOptionLabel={t('settings.defaults.noModelDefault')}
        ariaLabel={t('settings.defaults.model')}
        triggerClass="settings-view__dropdown"
        panelClass="settings-view__model-panel"
        onValueChange={(value) => handleAgentDefaultsChange('model', value)}
      />
    </div>
    <div class="agent-defaults-card__field">
      <div class="cfg-label" id="settings-defaults-thinking-effort-label">
        {t('settings.defaults.thinkingEffort')}
        <InfoHint text={t('settings.defaults.thinkingEffortHelp')} />
      </div>
      <SegmentedControl
        id="settings-defaults-thinking-effort"
        fill
        value={agentDefaults.thinking_effort}
        options={thinkingEffortSegments}
        ariaLabelledby="settings-defaults-thinking-effort-label"
        onChange={(selectedValue) =>
          handleAgentDefaultsChange('thinking_effort', selectedValue)}
      />
    </div>
  </div>
  <DisclosureRow
    class="cfg-disclosure"
    label={t('agents.form.modelDetails')}
    summary={`${fallbackSummary} · ${samplingSummary}`}
    bind:open={detailsOpen}
    blockId="settings-defaults-model-details"
    blockClass="cfg-disclosure-body"
  >
    <div class="s-group__rows agent-defaults-card__details">
      <div class="s-row">
        <div class="s-row-info">
          <div class="s-row-label">
            {t('settings.defaults.fallbackModels')}
            <InfoHint text={t('agents.form.fallbackModelsHelp')} />
          </div>
          <div class="s-row-desc">
            {t('settings.defaults.fallbackModelDescription')}
          </div>
        </div>
        <div class="s-row-control agent-defaults-fallbacks">
          {#each agentDefaults.fallback_models as value, index (index)}
            <div class="settings-view__fallback-row">
              <ModelPicker
                id={`settings-defaults-fallback-model-${index}`}
                {catalog}
                {value}
                emptyOptionLabel={t('settings.defaults.noFallbackModelDefault')}
                ariaLabel={`${t('settings.defaults.fallbackModels')} ${index + 1}`}
                triggerClass="settings-view__dropdown"
                panelClass="settings-view__model-panel"
                onValueChange={(next) =>
                  handleAgentDefaultsChange(
                    'fallback_models',
                    agentDefaults.fallback_models.with(index, next),
                  )}
              />
              <button
                type="button"
                class="settings-view__fallback-remove"
                aria-label={t('agents.form.removeFallbackModel')}
                use:tooltip={t('agents.form.removeFallbackModel')}
                onclick={() => removeFallbackModelEntry(index)}
              >
                ×
              </button>
            </div>
          {/each}
          {#if canAddFallbackModelRow}
            <button
              type="button"
              class="settings-view__fallback-add"
              onclick={addFallbackModelEntry}
            >
              {t('agents.form.addFallbackModel')}
            </button>
          {/if}
        </div>
      </div>

      <SamplingSettings
        idPrefix="settings-defaults"
        expanded
        fields={samplingFields}
        onChange={handleAgentDefaultsChange}
        onClear={(key) => handleAgentDefaultsChange(key, '')}
      />
    </div>
  </DisclosureRow>
</div>
<div class="s-footer">
  <SaveStatus
    {saving}
    pending={agentDefaultsAutosave.participant.hasChanges()}
    onClick={() => agentDefaultsAutosave.participant.runSave('manual')}
  />
</div>
