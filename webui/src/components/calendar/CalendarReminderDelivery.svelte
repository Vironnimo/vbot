<script>
  import { onDestroy } from 'svelte';
  import { listAgents, listProjects } from '$lib/api.js';
  import {
    buildAgentTargetOptions,
    createAgentTargetCatalogLoader,
  } from '$lib/agentTargetOptions.js';
  import { t } from '$lib/i18n.js';
  import Dropdown from '../Dropdown.svelte';
  import FormField from '../ui/FormField.svelte';
  import TextField from '../ui/TextField.svelte';
  import Banner from '../ui/Banner.svelte';

  let { values, agentsRefreshToken, disabled, onTarget, onOffset } = $props();
  let options = $state([]);
  let loadError = $state('');
  let targetOptions = $derived(
    values.target && !options.some((option) => option.value === values.target)
      ? [{ value: values.target, label: values.target }, ...options]
      : options,
  );

  const catalog = createAgentTargetCatalogLoader({ listAgents, listProjects });
  onDestroy(() => catalog.dispose());

  $effect(() => {
    void agentsRefreshToken;
    catalog.load().then((result) => {
      if (!result) return;
      options = buildAgentTargetOptions(result.agents, result.projectTeams);
      if (!disabled && !values.target) onTarget(options[0]?.value ?? '');
      loadError =
        result.agentsIncomplete ||
        result.projectError ||
        result.failedProjects.length
          ? t('calendar.jobs.targetsPartial')
          : '';
    });
  });
</script>

<div class="calendar-form-pair">
  <FormField
    label={t('calendar.form.reminderAgent')}
    controlId="calendar-reminder-target"
  >
    <Dropdown
      id="calendar-reminder-target"
      {disabled}
      value={values.target}
      options={targetOptions}
      placeholder={t('calendar.jobs.chooseAgent')}
      ariaLabel={t('calendar.form.reminderAgent')}
      onValueChange={(next) => !disabled && onTarget(next)}
    />
  </FormField>
  {#if values.kind !== 'reminder'}
    <FormField
      label={t('calendar.form.minutesBefore')}
      controlId="calendar-reminder-minutes"
    >
      <TextField
        id="calendar-reminder-minutes"
        {disabled}
        type="number"
        min="0"
        max="44640"
        value={values.minutes_before}
        onInput={onOffset}
      />
    </FormField>
  {/if}
</div>
{#if loadError}
  <Banner variant="warn">{loadError}</Banner>
{/if}
