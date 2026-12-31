<script>
  // The Project's Agent defaults (webui/design.md -> Configuration page
  // design requirement): one card with the Default agent, then the default
  // Model and Thinking effort on one line, then a disclosure for sampling.
  import { t } from '$lib/i18n.js';
  import { parseSamplingValue } from '$lib/agentForm.js';
  import Dropdown from '../Dropdown.svelte';
  import ModelPicker from '../ModelPicker.svelte';
  import DisclosureRow from '../ui/DisclosureRow.svelte';
  import InfoHint from '../ui/InfoHint.svelte';
  import SegmentedControl from '../ui/SegmentedControl.svelte';
  import SamplingSettings from '../sampling/SamplingSettings.svelte';
  import {
    buildDefaultAgentOptions,
    PROJECT_THINKING_EFFORT_OPTIONS,
  } from '$lib/projectsView.js';
  import {
    defaultChoiceValue,
    defaultOptionLabel,
    markDefaultOption,
  } from '$lib/defaultChoice.js';
  let {
    projectsState = $bindable(),
    projectsController,
    modelCatalog,
  } = $props();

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
  // An explicit Project value can equal the shared default without following it.
  let fixedAtDefault = $derived(
    globalThinkingEffort !== '' &&
      projectsState.editForm.default_thinking_effort === globalThinkingEffort,
  );
  let thinkingEffortSegments = $derived(
    markDefaultOption(
      PROJECT_THINKING_EFFORT_OPTIONS.map((option) => ({
        value: option,
        label: t(`agents.form.effortLevel.${option}`),
      })),
      { defaultValue: globalThinkingEffort },
    ).map((option) =>
      option.value === ''
        ? {
            ...option,
            allowReselect: fixedAtDefault,
            tooltip: fixedAtDefault
              ? t('projects.manage.thinkingEffortFixed')
              : t('agents.form.effortDefaultShared'),
          }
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

  // The closed disclosure summarizes the Project's own or inherited sampling values.
  let samplingOpen = $state(false);
  $effect(() => {
    if (samplingFields.temperature.error || samplingFields.top_p.error)
      samplingOpen = true;
  });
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
    const value = projectsState.editForm[`default_${fieldName}`];
    return {
      value,
      error: parseSamplingValue(fieldName, value).error
        ? t('errors.validation')
        : '',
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
</script>

<div class="management-topic" id="project-detail-panel-defaults">
  <section class="s-section" aria-labelledby="project-section-defaults">
    <header class="s-section__head">
      <h3 class="s-section__title" id="project-section-defaults">
        {t('projects.defaultsSection')}
      </h3>
      <InfoHint text={t('projects.defaultsSummary')} />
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
              <ModelPicker
                id="project-edit-model"
                catalog={modelCatalog}
                value={projectsState.editForm.default_model}
                emptyOptionLabel={defaultModelInheritLabel()}
                inheritedValue={globalDefaultText('model')}
                ariaLabel={t('projects.manage.defaultModel')}
                triggerClass="projects-dropdown"
                panelClass="projects-view__search-panel"
                onValueChange={(value) =>
                  updateEditField('default_model', value)}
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
          {#if fixedAtDefault}
            <p class="cfg-note">{t('projects.manage.thinkingEffortFixed')}</p>
          {/if}
          <DisclosureRow
            class="cfg-disclosure"
            label={t('agents.form.sampling')}
            summary={samplingSummary}
            bind:open={samplingOpen}
            blockId="project-model-details"
            blockClass="cfg-disclosure-body"
          >
            <div class="s-group__rows projects-defaults-card__details">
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
          </DisclosureRow>
        </div>
      </div>
    </div>
  </section>
</div>
