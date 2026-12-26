<script>
  import { t } from '$lib/i18n.js';
  import {
    defaultChoiceValue,
    defaultOptionLabel,
    markDefaultOption,
  } from '$lib/defaultChoice.js';
  import { parseAgentAddress } from '$lib/agentAddress.js';
  import { cronAgentSelection } from '$lib/cronView.js';
  import {
    reasoningForModelValue,
    effortOptionsForReasoning,
    effortForReasoning,
    inheritedEffortForReasoning,
  } from '$lib/agentForm.js';
  import { createModelCatalog } from '$lib/modelCatalog.svelte.js';
  import PermissionRulesEditor from '../permissions/PermissionRulesEditor.svelte';
  import SearchableDropdown from '../SearchableDropdown.svelte';
  import ModelPicker from '../ModelPicker.svelte';
  import CronSessionSettings from './CronSessionSettings.svelte';
  import TextField from '../ui/TextField.svelte';
  import Banner from '../ui/Banner.svelte';
  import DisclosureRow from '../ui/DisclosureRow.svelte';
  import InfoHint from '../ui/InfoHint.svelte';
  import SegmentedControl from '../ui/SegmentedControl.svelte';

  let {
    editor,
    agentOptions = [],
    agents = [],
    projects = [],
    modelsRefreshToken = 0,
    taskSection,
    resultSection,
    advancedRows,
  } = $props();
  let values = $derived(editor.formValues);
  let showRepeatLimit = $derived(
    !editor.isOnceSchedule &&
      !editor.isEventSchedule &&
      !(editor.isStartupSchedule && values.startup_mode === 'once'),
  );
  let selectedAgent = $derived(cronAgentSelection(values, agents));
  let address = $derived(parseAgentAddress(selectedAgent));
  let existing = $derived(values.session_mode === 'existing');
  // The fixed Session's summary, from the Session picker.
  let session = $state(null);
  let advanced = $state(false);
  const catalog = createModelCatalog(() =>
    advanced ? modelsRefreshToken : null,
  );
  let models = $derived(catalog.models);

  let identityAgent = $derived(
    agents.find((agent) => agent.id === address.agentId),
  );
  let projectAgent = $derived(
    projects
      .find((project) => project.project_id === address.projectId)
      ?.scan?.team?.find((member) => member.agent_id === address.agentId),
  );
  let targetAgent = $derived(address.projectId ? projectAgent : identityAgent);

  function inherited(field) {
    const overrides = existing ? session?.agent_overrides : null;
    return (
      overrides?.[field] ??
      targetAgent?.effective?.[field]?.value ??
      targetAgent?.[field] ??
      ''
    );
  }
  function inheritLabel(field) {
    const value = inherited(field);
    return value
      ? defaultOptionLabel(value)
      : existing
        ? t('cron.execution.inheritSession')
        : t('cron.execution.inheritAgent');
  }
  let reasoning = $derived(
    reasoningForModelValue(values.model_override || inherited('model'), models),
  );
  // The level a Run without an override uses, snapped to the Run's Model.
  let inheritedEffort = $derived(
    inheritedEffortForReasoning(inherited('thinking_effort'), reasoning) ||
      null,
  );
  // The inherited effort is the option marked "(default)".
  let effortOptions = $derived(
    markDefaultOption(
      effortOptionsForReasoning(reasoning).map((level) => ({
        value: level,
        label: t(`agents.form.effortLevel.${level}`),
      })),
      {
        defaultValue: inheritedEffort,
        fallbackLabel: inheritLabel('thinking_effort'),
      },
    ),
  );
  let effortValue = $derived(
    defaultChoiceValue(values.thinking_effort_override, {
      defaultValue: inheritedEffort,
    }),
  );

  function chooseModel(value) {
    editor.updateFormField('model_override', value);
    editor.updateFormField(
      'thinking_effort_override',
      effortForReasoning(
        values.thinking_effort_override,
        reasoningForModelValue(value || inherited('model'), models),
      ),
    );
  }
</script>

<section class="s-section" aria-labelledby="cron-execution-title">
  <header class="s-section__head">
    <h3 class="s-section__title" id="cron-execution-title">
      {t('cron.execution.title')}
      <InfoHint text={t('cron.execution.description')} />
    </h3>
  </header>
  <div class="s-section__body">
    <div class="s-group">
      <div class="s-row">
        <div class="s-row-info">
          <label class="s-row-label" for="cron-form-agent"
            >{t('cron.form.agent')}</label
          >
        </div>
        <div class="s-row-control">
          <SearchableDropdown
            id="cron-form-agent"
            disabled={editor.executionDisabled}
            value={selectedAgent}
            options={agentOptions}
            ariaLabel={t('cron.form.agent')}
            placeholder={t('cron.form.agentPlaceholder')}
            onValueChange={(value) => editor.updateFormField('agent_id', value)}
          />
        </div>
      </div>
      <CronSessionSettings
        {values}
        baseline={editor.savedValues}
        {projects}
        disabled={editor.executionDisabled}
        onChange={editor.updateFormField}
        bind:selectedSession={session}
      />
    </div>
  </div>
</section>

{@render taskSection()}
{@render resultSection()}

<!-- Rarely changed overrides, then the saved Automation's identifier and
     deletion: one closed disclosure row in a group of its own ends the page
     (webui/design.md -> Configuration page design requirement). -->
<section
  class="s-section cron-advanced"
  aria-label={t('cron.execution.advanced')}
>
  <div class="s-group">
    <DisclosureRow
      label={t('cron.execution.advanced')}
      help={t('cron.execution.overridesHelp')}
      summary={editor.isCreating
        ? showRepeatLimit
          ? t('cron.execution.advancedSummaryRepeat')
          : t('cron.execution.advancedSummary')
        : showRepeatLimit
          ? t('cron.execution.advancedSummaryRepeatSaved')
          : t('cron.execution.advancedSummarySaved')}
      bind:open={advanced}
      attached={false}
      blockId="cron-advanced-block"
      blockClass="s-group__block--list s-group__rows s-group__rows--flush"
    >
      {#if catalog.error}<Banner variant="error"
          >{t('cron.execution.loadModelsError')} {catalog.error}</Banner
        >{/if}
      <!-- Model and Thinking effort share one line, as on an Agent's
           Model card (webui/design.md -> Configuration page design
           requirement, rule 4). -->
      <div class="s-row s-row--stacked cron-model-pair">
        <div class="cfg-pair">
          <div class="cron-model-pair__field">
            <label class="cfg-label" for="cron-run-model"
              >{t('agents.form.model')}</label
            >
            <ModelPicker
              id="cron-run-model"
              disabled={editor.executionDisabled}
              {catalog}
              value={values.model_override}
              inheritedValue={inherited('model')}
              emptyOptionLabel={inheritLabel('model')}
              ariaLabel={t('agents.form.model')}
              onValueChange={chooseModel}
            />
          </div>
          <div class="cron-model-pair__field">
            <div class="cfg-label" id="cron-run-effort-label">
              {t('agents.form.thinkingEffort')}
              <InfoHint text={t('agents.form.thinkingEffortCardHelp')} />
            </div>
            {#if reasoning?.supported === false}
              <p class="cron-model-pair__no-effort" id="cron-run-effort">
                {t('agents.form.thinkingEffortNone')}
              </p>
            {:else}
              <SegmentedControl
                id="cron-run-effort"
                fill
                value={effortValue}
                options={effortOptions}
                disabled={editor.executionDisabled}
                ariaLabelledby="cron-run-effort-label"
                onChange={(value) =>
                  editor.updateFormField('thinking_effort_override', value)}
              />
            {/if}
          </div>
        </div>
      </div>
      {#if showRepeatLimit}
        <div class="s-row">
          <div class="s-row-info">
            <label class="s-row-label" for="cron-job-repeat"
              >{t('cron.form.repeat')}</label
            >
          </div>
          <div class="s-row-control s-row-control--number">
            <TextField
              id="cron-job-repeat"
              type="number"
              min="1"
              step="1"
              value={values.repeat}
              disabled={editor.executionDisabled}
              placeholder={t('cron.form.repeatPlaceholder')}
              onInput={(next) => editor.updateFormField('repeat', next)}
            />
          </div>
        </div>
      {/if}
      {#if values.agent_id}
        <div class="s-row s-row--stacked cron-permissions">
          <div class="s-row-info">
            <span class="s-row-label" id="cron-permissions-title">
              {t('cron.permissions.title')}
              <InfoHint text={t('cron.permissions.help')} />
            </span>
          </div>
          <PermissionRulesEditor
            value={values.permission_rules}
            level="override"
            agentId={values.agent_id}
            cronJob
            inset
            disabled={editor.executionDisabled}
            idPrefix="cron-permission-rules"
            onChange={(next) =>
              editor.updateFormField('permission_rules', next)}
          />
        </div>
      {/if}
      {@render advancedRows?.()}
    </DisclosureRow>
  </div>
</section>
