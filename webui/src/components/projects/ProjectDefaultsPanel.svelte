<script>
  // The Project's Agent defaults (webui/design.md -> Configuration page
  // design requirement): one card with the Default agent, then the default
  // Model and Thinking effort on one line, then sampling as a summary strip
  // whose Edit opens its fields in place.
  import { t } from '$lib/i18n.js';
  import Dropdown from '../Dropdown.svelte';
  import SearchableDropdown from '../SearchableDropdown.svelte';
  import Button from '../ui/Button.svelte';
  import InfoHint from '../ui/InfoHint.svelte';
  import SegmentedControl from '../ui/SegmentedControl.svelte';
  import SamplingSettings from '../sampling/SamplingSettings.svelte';
  import {
    buildDefaultAgentOptions,
    PROJECT_THINKING_EFFORT_OPTIONS,
  } from '$lib/projectsView.js';
  import {
    selectModelValue,
    filterModelSelectOptions,
    buildModelSelectOptions,
    modelFilterFooterLabel,
    modelSelectionValue,
    parseModelSelectionValue,
  } from '$lib/modelSelection.js';
  import {
    defaultChoiceValue,
    defaultOptionLabel,
    markDefaultOption,
  } from '$lib/defaultChoice.js';
  let {
    projectsState = $bindable(),
    projectsController,
    onNavigateToSettingsPanel,
    trackModelDropdownOpen,
  } = $props();

  let allModelOptions = $derived(
    buildModelSelectOptions({
      models: projectsState.availableModels,
      connections: projectsState.availableConnections,
      selectedModelValue: projectsState.editForm.default_model,
      emptyLabel: defaultModelInheritLabel(),
    }),
  );

  let modelOptions = $derived(
    filterModelSelectOptions(allModelOptions, {
      showAll: projectsState.showAllModels,
      selectedModelValue: projectsState.editForm.default_model,
    }),
  );

  let modelFilterFooter = $derived(
    modelFilterFooterLabel({
      showAll: projectsState.showAllModels,
      hiddenCount: allModelOptions.length - modelOptions.length,
    }),
  );

  let modelSelectValue = $derived(
    selectModelValue(projectsState.editForm.default_model, modelOptions),
  );

  let agentOptions = $derived(
    buildDefaultAgentOptions({
      team: projectsState.activeTeam,
      currentValue: projectsState.editForm.default_agent,
      emptyLabel: t('projects.manage.defaultAgentEmpty'),
      unavailableLabel: (agentId) =>
        t('projects.manage.defaultAgentUnavailable', { agentId }),
    }),
  );

  // No project default ('') follows the shared default, whose level is marked
  // "(default)".
  let globalThinkingEffort = $derived(globalDefaultText('thinking_effort'));
  let thinkingEffortSegments = $derived(
    markDefaultOption(
      PROJECT_THINKING_EFFORT_OPTIONS.map((option) => ({
        value: option,
        label: t(`agents.form.effortLevel.${option}`),
      })),
      { defaultValue: globalThinkingEffort },
    ).map((option) =>
      option.value === ''
        ? { ...option, tooltip: t('agents.form.effortDefaultShared') }
        : option,
    ),
  );
  let thinkingEffortValue = $derived(
    defaultChoiceValue(projectsState.editForm.default_thinking_effort, {
      defaultValue: globalThinkingEffort,
    }),
  );

  // Project defaults serve every Team member's Model, so no single Model's
  // recommendation is offered here.
  let samplingFields = $derived({
    temperature: samplingField('temperature'),
    top_p: samplingField('top_p'),
  });

  // Sampling is rarely changed: a summary strip names the Project's own
  // values, or where the values come from, and Edit opens the fields.
  let samplingOpen = $state(false);
  let samplingSummary = $derived(
    [
      samplingFields.temperature.value
        ? t('sampling.summaryTemperature', {
            value: samplingFields.temperature.value,
          })
        : '',
      samplingFields.top_p.value
        ? t('sampling.summaryTopP', { value: samplingFields.top_p.value })
        : '',
    ]
      .filter(Boolean)
      .join(' · ') ||
      (globalDefaultText('temperature') || globalDefaultText('top_p')
        ? t('agents.form.samplingShared')
        : t('agents.form.samplingProvider')),
  );

  function samplingField(fieldName) {
    const inherited = globalDefaultText(fieldName);
    return {
      value: projectsState.editForm[`default_${fieldName}`],
      hint: inherited
        ? t('inherit.hint', { value: inherited })
        : t('inherit.hintProviderDefault'),
      clearLabel: inherited
        ? t('inherit.resetToValue', { value: inherited })
        : t('inherit.resetToProviderDefault'),
    };
  }

  function defaultModelInheritLabel() {
    const value = globalDefaultText('model');
    return value ? defaultOptionLabel(value) : t('inherit.optionNotConfigured');
  }

  function globalDefaultText(fieldName) {
    const defaults = projectsState.globalAgentDefaults;
    const raw =
      defaults && typeof defaults === 'object' ? defaults[fieldName] : null;
    return raw === null || raw === undefined ? '' : String(raw).trim();
  }

  function updateEditField(field, value) {
    projectsController.updateEditField(field, value);
  }

  function navigateToAgentDefaults() {
    onNavigateToSettingsPanel('defaults');
  }

  function updateModelSelection(selectedValue) {
    const selection = parseModelSelectionValue(selectedValue);
    projectsController.updateEditField(
      'default_model',
      modelSelectionValue(selection.model, selection.connectionLocalId),
    );
  }
</script>

<div class="management-topic" id="project-detail-panel-defaults">
  <section class="s-section" aria-labelledby="project-section-defaults">
    <header class="s-section__head">
      <h3 class="s-section__title" id="project-section-defaults">
        {t('projects.defaultsSection')}
      </h3>
      <InfoHint text={t('projects.defaultsSummary')} />
      <div class="s-section__aside">
        <Button variant="tertiary" onClick={navigateToAgentDefaults}>
          {t('inherit.editGlobalDefaults')}
        </Button>
      </div>
    </header>
    <div class="s-section__body">
      <div class="cfg-card cfg-card--split projects-defaults-card">
        <div class="cfg-card__part projects-defaults-card__agent">
          <div class="cfg-label">
            <label for="project-edit-agent">
              {t('projects.manage.defaultAgent')}
            </label>
            <InfoHint text={t('projects.manage.defaultAgentHelp')} />
          </div>
          <Dropdown
            id="project-edit-agent"
            value={projectsState.editForm.default_agent}
            options={agentOptions}
            placeholder={t('projects.manage.defaultAgentEmpty')}
            ariaLabel={t('projects.manage.defaultAgent')}
            triggerClass="projects-dropdown"
            onValueChange={(value) => updateEditField('default_agent', value)}
          />
        </div>
        <div class="cfg-card__part">
          <div class="cfg-pair">
            <div class="projects-defaults-card__field">
              <div class="cfg-label">
                <label for="project-edit-model">
                  {t('projects.manage.defaultModel')}
                </label>
                <InfoHint text={t('projects.manage.defaultModelHelp')} />
              </div>
              <SearchableDropdown
                id="project-edit-model"
                value={modelSelectValue}
                options={modelOptions}
                placeholder={defaultModelInheritLabel()}
                searchPlaceholder={t('projects.manage.modelSearchPlaceholder')}
                emptyLabel={t('projects.manage.modelSearchEmpty')}
                ariaLabel={t('projects.manage.defaultModel')}
                triggerClass="projects-dropdown"
                panelClass="projects-view__search-panel"
                footerActionLabel={modelFilterFooter}
                onFooterAction={() =>
                  (projectsState.showAllModels = !projectsState.showAllModels)}
                onOpenChange={trackModelDropdownOpen}
                onValueChange={updateModelSelection}
              />
            </div>
            <div class="projects-defaults-card__field">
              <div class="cfg-label" id="project-edit-thinking-effort-label">
                {t('projects.manage.defaultThinkingEffort')}
                <InfoHint
                  text={t('projects.manage.defaultThinkingEffortHelp')}
                />
              </div>
              <SegmentedControl
                id="project-edit-thinking-effort"
                fill
                value={thinkingEffortValue}
                options={thinkingEffortSegments}
                ariaLabelledby="project-edit-thinking-effort-label"
                onChange={(value) =>
                  updateEditField('default_thinking_effort', value)}
              />
            </div>
          </div>
          <div class="cfg-strip">
            <span
              >{t('agents.form.sampling')}
              <span class="cfg-strip__value">{samplingSummary}</span></span
            >
            <Button
              variant="tertiary"
              class="cfg-strip__end"
              aria-expanded={samplingOpen}
              aria-controls="project-model-details"
              onClick={() => (samplingOpen = !samplingOpen)}
              >{samplingOpen
                ? t('agents.form.modelDetailsDone')
                : t('common.edit')}</Button
            >
          </div>
          <div
            class="cfg-strip-body s-group__rows projects-defaults-card__details"
            id="project-model-details"
            hidden={!samplingOpen}
          >
            <SamplingSettings
              idPrefix="project-edit"
              expanded
              fields={samplingFields}
              onChange={(fieldName, value) =>
                updateEditField(`default_${fieldName}`, value)}
              onClear={(fieldName) =>
                updateEditField(`default_${fieldName}`, '')}
            />
          </div>
        </div>
      </div>
    </div>
  </section>
</div>
