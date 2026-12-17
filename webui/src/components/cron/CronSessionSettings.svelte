<script>
  import { t } from '$lib/i18n.js';
  import { parseAgentAddress } from '$lib/agentAddress.js';
  import { sshLocation } from '$lib/computers.svelte.js';
  import { cronKeepsDefaultProject } from '$lib/cronView.js';
  import Dropdown from '../Dropdown.svelte';
  import SearchableDropdown from '../SearchableDropdown.svelte';
  import SessionPicker from '../sessions/SessionPicker.svelte';
  import FormField from '../ui/FormField.svelte';
  import Banner from '../ui/Banner.svelte';
  import { sessionModeOptions } from './presentation.js';

  let {
    values,
    baseline,
    projects = [],
    disabled = false,
    calendar = false,
    onChange,
    selectedSession = $bindable(null),
  } = $props();

  let prefix = $derived(calendar ? 'calendar-job' : 'cron');
  let sessionId = $derived(
    calendar ? 'calendar-job-session' : 'cron-job-session',
  );
  let existing = $derived(values.session_mode === 'existing');
  let agentProject = $derived(parseAgentAddress(values.agent_id).projectId);
  let fixed = $derived(existing || Boolean(agentProject));
  let selectedLoading = $state(false);

  $effect(() => {
    if (existing) return;
    selectedSession = null;
    selectedLoading = false;
  });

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

  function projectName(id) {
    const project = projects.find((item) => item.project_id === id);
    return project
      ? project.display_name || id
      : t('cron.execution.unavailableProject', { project: id });
  }

  function fixedLocation() {
    if (agentProject) return projectName(agentProject);
    if (!values.session_id) return t('cron.execution.selectSessionFirst');
    if (!selectedSession || selectedSession.id !== values.session_id)
      return selectedLoading
        ? t('common.loading')
        : t('sessionPicker.unavailable');
    if (selectedSession.working_project_id)
      return projectName(selectedSession.working_project_id);
    return (
      sshLocation(selectedSession.ssh_directory) ||
      t('cron.execution.workspace')
    );
  }
</script>

<!-- The Calendar dialog stacks fields. Automation settings use rows. -->
{#snippet field(controlId, label, help, control)}
  {#if calendar}
    <FormField {controlId} {label} {help}>
      {#snippet children({ describedBy })}
        {@render control(controlId, describedBy)}
      {/snippet}
    </FormField>
  {:else}
    <div class="s-row">
      <div class="s-row-info">
        <label class="s-row-label" for={controlId}>{label}</label>
        {#if help}
          <div class="s-row-desc" id={`${controlId}-help`}>{help}</div>
        {/if}
      </div>
      <div class="s-row-control">
        {@render control(controlId, help ? `${controlId}-help` : undefined)}
      </div>
    </div>
  {/if}
{/snippet}

{#snippet mode(id, describedBy)}
  <Dropdown
    {id}
    {disabled}
    value={values.session_mode}
    options={sessionModeOptions()}
    ariaLabel={t('cron.execution.sessionMode')}
    ariaDescribedby={describedBy}
    onValueChange={(value) => onChange('session_mode', value)}
  />
{/snippet}

{#snippet picker(id)}
  <SessionPicker
    {id}
    agentId={values.agent_id}
    value={values.session_id || null}
    {disabled}
    {projects}
    bind:selected={selectedSession}
    bind:selectedLoading
    onValueChange={(value) => onChange('session_id', value)}
  />
{/snippet}

{#snippet location(id, describedBy)}
  {#if fixed}
    <output {id} data-testid={id} aria-describedby={describedBy}
      >{fixedLocation()}</output
    >
  {:else}
    <SearchableDropdown
      {id}
      {disabled}
      value={values.working_project_choice}
      options={projectOptions}
      ariaLabel={t('cron.execution.project')}
      ariaDescribedby={describedBy}
      placeholder={t('cron.execution.selectProject')}
      onValueChange={(value) => onChange('working_project_choice', value)}
    />
  {/if}
{/snippet}

{@render field(
  `${prefix}-session-mode`,
  t('cron.execution.sessionMode'),
  values.session_mode === 'same' ? t('automation.sameSessionHelp') : '',
  mode,
)}
{#if existing}
  {@render field(
    sessionId,
    t('sessionPicker.label'),
    t('cron.execution.sessionHelp'),
    picker,
  )}
{/if}
{@render field(
  `${prefix}-${fixed ? 'fixed' : 'working'}-project`,
  t('cron.execution.project'),
  agentProject
    ? t('cron.execution.agentProjectHelp')
    : existing
      ? t('cron.execution.sessionProjectHelp')
      : t('cron.execution.projectHelp'),
  location,
)}
{#if cronKeepsDefaultProject(values, baseline)}
  <Banner variant="warning">{t('cron.execution.legacyProject')}</Banner>
{/if}
