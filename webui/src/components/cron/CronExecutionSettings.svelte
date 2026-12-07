<script>
  import { onDestroy } from 'svelte';
  import { t } from '$lib/i18n.js';
  import {
    defaultChoiceValue,
    defaultOptionLabel,
    markDefaultOption,
  } from '$lib/defaultChoice.js';
  import { parseAgentAddress } from '$lib/agentAddress.js';
  import { listModels, listConnections } from '$lib/api.js';
  import {
    reasoningForModelValue,
    effortOptionsForReasoning,
    effortForReasoning,
    inheritedEffortForReasoning,
  } from '$lib/agentForm.js';
  import {
    buildModelSelectOptions,
    filterModelSelectOptions,
    selectModelValue,
    modelFilterFooterLabel,
    createModelCatalogLoader,
  } from '$lib/modelSelection.js';
  import Dropdown from '../Dropdown.svelte';
  import PermissionRulesEditor from '../permissions/PermissionRulesEditor.svelte';
  import SearchableDropdown from '../SearchableDropdown.svelte';
  import SessionPicker from '../sessions/SessionPicker.svelte';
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
  let address = $derived(parseAgentAddress(values.agent_id));
  let existing = $derived(values.session_mode === 'existing');
  let busy = $derived(editor.isCreating && editor.submittingForm);
  // The fixed Session's summary, from the Session picker.
  let session = $state(null);
  let selectedLoading = $state(false);
  let destroyed = false;
  let models = $state([]);
  let connections = $state([]);
  let modelError = $state('');
  let advanced = $state(false);
  let showAllModels = $state(false);
  const modelCatalog = createModelCatalogLoader({
    listModels,
    listConnections,
    applyCatalogs(catalog) {
      if (!destroyed) {
        models = catalog.models;
        connections = catalog.connections;
      }
    },
  });

  onDestroy(() => {
    destroyed = true;
    modelCatalog.invalidate();
  });

  // Without the picker there is no fixed Session.
  $effect(() => {
    if (existing) return;
    session = null;
    selectedLoading = false;
  });

  $effect(() => {
    if (!advanced) return;
    modelError = '';
    modelCatalog.load().catch((error) => {
      if (!destroyed) modelError = error.message;
    });
  });

  function projectName(id) {
    return (
      projects.find((project) => project.project_id === id)?.display_name || id
    );
  }

  let projectOptions = $derived([
    { value: 'workspace', label: t('cron.execution.workspace') },
    ...projects.map((project) => ({
      value: `project:${project.project_id}`,
      label: project.display_name || project.project_id,
      secondaryLabel: project.project_id,
    })),
    ...(values.working_project_choice.startsWith('project:') &&
    !projects.some(
      (project) =>
        `project:${project.project_id}` === values.working_project_choice,
    )
      ? [
          {
            value: values.working_project_choice,
            label: t('cron.execution.unavailableProject', {
              project: values.working_project_choice.slice(8),
            }),
            disabled: true,
          },
        ]
      : []),
  ]);
  let fixedProject = $derived(
    address.projectId || session?.working_project_id || null,
  );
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
  let allModelOptions = $derived(
    buildModelSelectOptions({
      models,
      connections,
      selectedModelValue: values.model_override,
      emptyLabel: inheritLabel('model'),
    }),
  );
  let modelOptions = $derived(
    filterModelSelectOptions(allModelOptions, {
      showAll: showAllModels,
      selectedModelValue: values.model_override,
    }),
  );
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
            disabled={busy}
            value={values.agent_id}
            options={agentOptions}
            ariaLabel={t('cron.form.agent')}
            placeholder={t('cron.form.agentPlaceholder')}
            onValueChange={(value) => editor.updateFormField('agent_id', value)}
          />
        </div>
      </div>
      <div class="s-row">
        <div class="s-row-info">
          <label class="s-row-label" for="cron-working-project"
            >{t('cron.execution.project')}</label
          >
          <div class="s-row-desc">
            {existing
              ? t('cron.execution.sessionProjectHelp')
              : t('cron.execution.projectHelp')}
          </div>
        </div>
        <div class="s-row-control">
          {#if existing || address.projectId}
            <span data-testid="cron-fixed-project"
              >{existing && !session
                ? selectedLoading
                  ? t('common.loading')
                  : values.session_id
                    ? t('sessionPicker.unavailable')
                    : t('cron.execution.selectSessionFirst')
                : fixedProject
                  ? projects.some(
                      (project) => project.project_id === fixedProject,
                    )
                    ? projectName(fixedProject)
                    : t('cron.execution.unavailableProject', {
                        project: fixedProject,
                      })
                  : t('cron.execution.workspace')}</span
            >
          {:else}
            <SearchableDropdown
              id="cron-working-project"
              disabled={busy}
              value={values.working_project_choice}
              options={projectOptions}
              ariaLabel={t('cron.execution.project')}
              placeholder={t('cron.execution.selectProject')}
              onValueChange={(value) =>
                editor.updateFormField('working_project_choice', value)}
            />
          {/if}
        </div>
      </div>
      {#if !existing && !address.projectId && !values.working_project_choice && !editor.isCreating}
        <Banner variant="warning">{t('cron.execution.legacyProject')}</Banner>
      {/if}
      <div class="s-row">
        <div class="s-row-info">
          <label class="s-row-label" for="cron-session-mode"
            >{t('cron.execution.sessionMode')}</label
          >
          {#if values.session_mode === 'same'}<p class="s-row-desc">
              {t('automation.sameSessionHelp')}
            </p>{/if}
        </div>
        <div class="s-row-control">
          <Dropdown
            id="cron-session-mode"
            disabled={busy}
            value={values.session_mode}
            options={[
              { value: 'new', label: t('cron.execution.newSession') },
              { value: 'same', label: t('automation.sameSession') },
              {
                value: 'existing',
                label: t('sessionPicker.choice'),
              },
            ]}
            ariaLabel={t('cron.execution.sessionMode')}
            onValueChange={(value) =>
              editor.updateFormField('session_mode', value)}
          />
        </div>
      </div>
      {#if existing}
        <div class="s-row">
          <div class="s-row-info">
            <label class="s-row-label" for="cron-job-session"
              >{t('sessionPicker.label')}</label
            >
            <div class="s-row-desc">{t('cron.execution.sessionHelp')}</div>
          </div>
          <div class="s-row-control">
            <SessionPicker
              id="cron-job-session"
              agentId={values.agent_id}
              value={values.session_id || null}
              disabled={busy}
              {projects}
              bind:selected={session}
              bind:selectedLoading
              onValueChange={(value) =>
                editor.updateFormField('session_id', value)}
            />
          </div>
        </div>
      {/if}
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
      {#if modelError}<Banner variant="error"
          >{t('cron.execution.loadModelsError')} {modelError}</Banner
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
            <SearchableDropdown
              id="cron-run-model"
              disabled={busy}
              value={selectModelValue(values.model_override, modelOptions)}
              options={modelOptions}
              ariaLabel={t('agents.form.model')}
              searchPlaceholder={t('agents.form.modelSearchPlaceholder')}
              emptyLabel={t('agents.form.modelSearchEmpty')}
              onValueChange={chooseModel}
              footerActionLabel={modelFilterFooterLabel({
                showAll: showAllModels,
                hiddenCount: allModelOptions.length - modelOptions.length,
              })}
              onFooterAction={() => (showAllModels = !showAllModels)}
              onOpenChange={modelCatalog.trackPickerOpen}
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
                disabled={busy}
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
              disabled={busy}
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
            disabled={busy}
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
