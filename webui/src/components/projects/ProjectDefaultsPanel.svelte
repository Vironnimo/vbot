<script>
  import { t } from '$lib/i18n.js';
  import Dropdown from '../Dropdown.svelte';
  import SearchableDropdown from '../SearchableDropdown.svelte';
  import Button from '../ui/Button.svelte';
  import InfoHint from '../ui/InfoHint.svelte';
  import SamplingSettings from '../sampling/SamplingSettings.svelte';
  import {
    buildDefaultAgentOptions,
    PROJECT_THINKING_EFFORT_NO_DEFAULT,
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

  // No project default (the sentinel) follows the global default, which marks
  // its level "(default)"; '' forces the Provider default for the Team.
  let globalThinkingEffort = $derived(globalDefaultText('thinking_effort'));
  let thinkingEffortOptions = $derived(
    markDefaultOption(
      [
        { value: '', label: t('inherit.optionProviderDefault') },
        ...PROJECT_THINKING_EFFORT_OPTIONS.map((option) => ({
          value: option,
          label: t(`agents.form.thinkingEffortOption.${option}`),
        })),
      ],
      {
        defaultValue: globalThinkingEffort,
        unsetValue: PROJECT_THINKING_EFFORT_NO_DEFAULT,
        fallbackLabel: defaultOptionLabel(globalThinkingEffort),
      },
    ),
  );
  let thinkingEffortValue = $derived(
    defaultChoiceValue(projectsState.editForm.default_thinking_effort, {
      defaultValue: globalThinkingEffort,
      unsetValue: PROJECT_THINKING_EFFORT_NO_DEFAULT,
    }),
  );

  // Project defaults serve every Team member's Model, so no single Model's
  // recommendation is offered here.
  let samplingFields = $derived({
    temperature: samplingField('temperature'),
    top_p: samplingField('top_p'),
  });

  // Thinking effort and sampling stay closed under the Model row, whose
  // description names the values the Project sets itself while closed.
  let detailsOpen = $state(false);
  let detailsSummary = $derived(
    [
      projectsState.editForm.default_thinking_effort !==
      PROJECT_THINKING_EFFORT_NO_DEFAULT
        ? t('agents.form.thinkingSummary', {
            effort:
              thinkingEffortOptions.find(
                (option) => option.value === thinkingEffortValue,
              )?.label ?? '',
          })
        : '',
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
      .join(' · '),
  );

  function handleModelRowClick(event) {
    if (
      event.target.closest('button, a, input, select, textarea') ||
      window.getSelection()?.toString()
    )
      return;
    detailsOpen = !detailsOpen;
  }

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
      <div class="s-group">
        <div class="s-row">
          <div class="s-row-info">
            <div class="s-row-label">
              <label for="project-edit-agent">
                {t('projects.manage.defaultAgent')}
              </label>
              <InfoHint text={t('projects.manage.defaultAgentHelp')} />
            </div>
          </div>
          <div class="s-row-control">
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
        </div>
        <!-- svelte-ignore a11y_click_events_have_key_events, a11y_no_static_element_interactions (pointer shortcut for the row; the details button is the keyboard control) -->
        <div class="s-row s-entity__head--toggle" onclick={handleModelRowClick}>
          <div class="s-row-info">
            <div class="s-row-label">
              <label for="project-edit-model">
                {t('projects.manage.defaultModel')}
              </label>
              <InfoHint text={t('projects.manage.defaultModelHelp')} />
            </div>
            {#if !detailsOpen && detailsSummary}
              <div class="s-row-desc">{detailsSummary}</div>
            {/if}
          </div>
          <div class="s-row-control projects-model-control">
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
            <Button
              variant="tertiary"
              icon
              class="s-disclosure-btn"
              aria-controls="project-model-details"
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
          </div>
        </div>
        <div class="s-row" id="project-model-details" hidden={!detailsOpen}>
          <div class="s-row-info">
            <div class="s-row-label">
              <label for="project-edit-thinking-effort">
                {t('projects.manage.defaultThinkingEffort')}
              </label>
              <InfoHint text={t('projects.manage.defaultThinkingEffortHelp')} />
            </div>
          </div>
          <div class="s-row-control">
            <Dropdown
              id="project-edit-thinking-effort"
              value={thinkingEffortValue}
              options={thinkingEffortOptions}
              ariaLabel={t('projects.manage.defaultThinkingEffort')}
              triggerClass="projects-dropdown"
              onValueChange={(value) =>
                updateEditField('default_thinking_effort', value)}
            />
          </div>
        </div>
        <SamplingSettings
          idPrefix="project-edit"
          hidden={!detailsOpen}
          fields={samplingFields}
          onChange={(fieldName, value) =>
            updateEditField(`default_${fieldName}`, value)}
          onClear={(fieldName) => updateEditField(`default_${fieldName}`, '')}
        />
      </div>
    </div>
  </section>
</div>
