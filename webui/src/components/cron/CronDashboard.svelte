<script>
  import { onDestroy, untrack } from 'svelte';
  import { listRecentCronRuns } from '$lib/api.js';
  import { formatAgentAddress } from '$lib/agentAddress.js';
  import { CRON_STATUS_ACTIVE } from '$lib/cronView.js';
  import { t } from '$lib/i18n.js';
  import { createCoalescedRefresh } from '$lib/sessionInvalidation.js';
  import { runStatusLabel, runStatusVariant } from '$lib/statisticsView.js';
  import Banner from '../ui/Banner.svelte';
  import Button from '../ui/Button.svelte';
  import { compactTimestamp, statusLabel } from './presentation.js';

  let {
    jobs,
    timezone,
    scheduleActivity,
    onSelect,
    onSettings,
    onOpenSession,
  } = $props();
  let recent = $state(null);
  let error = $state('');
  let initialized = false;
  const upcoming = $derived(
    jobs
      .filter(
        (job) =>
          job.status === CRON_STATUS_ACTIVE &&
          Number.isFinite(Date.parse(job.next_fire_at)),
      )
      .sort((a, b) => Date.parse(a.next_fire_at) - Date.parse(b.next_fire_at))
      .slice(0, 3),
  );
  const jobsById = $derived(
    Object.fromEntries(jobs.map((job) => [job.id, job])),
  );
  const visibleRuns = $derived(
    recent?.filter((run) => jobsById[run.schedule_id]) ?? [],
  );
  const alerts = $derived(
    jobs
      .map((job) => ({ job, message: attention(job) }))
      .filter((item) => item.message),
  );

  function attention(job) {
    if (job.unread_alert) return job.unread_alert.message;
    if (job.delivery_progress.platform_blocked)
      return t('cron.delivery.platformBlocked', {
        count: job.delivery_progress.platform_blocked,
      });
    if (job.delivery_progress.uncertain) return t('cron.delivery.uncertain');
    if (job.status === 'failed')
      return job.last_error || statusLabel(job.status);
    return '';
  }

  const refresh = createCoalescedRefresh(async () => {
    try {
      const result = await listRecentCronRuns();
      recent = result.runs;
      error = '';
    } catch (failure) {
      error = failure.message;
    }
  });
  $effect(() => {
    void jobs;
    void scheduleActivity;
    untrack(() => {
      if (initialized) refresh.schedule();
      else {
        initialized = true;
        void refresh.run();
      }
    });
  });
  onDestroy(() => refresh.destroy());
</script>

<div class="cron-dashboard page-scroll">
  <h2 class="view-header__title">{t('cron.dashboard.title')}</h2>
  {#if alerts.length}
    <section class="attention">
      <h3 class="s-section__title">{t('cron.dashboard.attention')}</h3>
      {#each alerts as { job, message } (job.id)}
        <button class="notice" onclick={() => onSettings(job)}
          ><strong>{job.name}</strong><span>{message}</span></button
        >
      {/each}
    </section>
  {/if}
  <section>
    <h3 class="s-section__title">{t('cron.dashboard.upcoming')}</h3>
    {#each upcoming as job (job.id)}
      <button class="entry" onclick={() => onSelect(job)}>
        <time datetime={job.next_fire_at}
          >{compactTimestamp(job.next_fire_at, timezone)}</time
        >
        <span>{job.name}</span>
      </button>
    {:else}
      <p>{t('cron.dashboard.noUpcoming')}</p>
    {/each}
  </section>
  <section aria-busy={recent === null && !error}>
    <h3 class="s-section__title">{t('cron.dashboard.recent')}</h3>
    {#if error}
      <Banner variant="error">{error}</Banner>
      <Button variant="tertiary" onClick={() => refresh.run()}
        >{t('common.retry')}</Button
      >
    {/if}
    {#each visibleRuns as run (run.run_key)}
      <button
        class="entry"
        onclick={() =>
          onOpenSession(
            formatAgentAddress(run.agent_id, run.project_id),
            run.session_id,
          )}
      >
        <time datetime={run.completed_at}
          >{compactTimestamp(run.completed_at, timezone)}</time
        >
        <span>{jobsById[run.schedule_id].name}</span>
        {#if run.status !== 'completed'}
          <span
            class="outcome"
            class:danger={runStatusVariant(run.status) === 'error'}
            >{runStatusLabel(run.status)}</span
          >
        {/if}
      </button>
    {:else}
      {#if !error}<p>
          {recent === null
            ? t('cron.runs.loading')
            : t('cron.dashboard.noRecent')}
        </p>{/if}
    {/each}
  </section>
</div>

<style>
  .cron-dashboard {
    container-type: inline-size;
  }
  section {
    margin-top: var(--space-xl);
  }
  h3 {
    padding-bottom: 8px;
    border-bottom: 1px solid var(--border);
  }
  button {
    width: 100%;
    color: var(--text-hi);
    font: inherit;
    text-align: left;
    cursor: pointer;
    overflow-wrap: anywhere;
    background: transparent;
    border: 0;
    border-radius: var(--r-sm);
  }
  button:hover,
  button:focus-visible {
    background: var(--surface-2);
  }
  .entry {
    display: grid;
    grid-template-columns: 8.5em minmax(0, 1fr) auto;
    align-items: baseline;
    gap: 10px;
    padding: 10px 4px;
    border-bottom: 1px solid var(--border);
    font-size: var(--fs-body-sm);
  }
  time,
  p,
  .notice span {
    color: var(--text-med);
    font-size: var(--fs-label-md);
  }
  time {
    font-variant-numeric: tabular-nums;
  }
  .outcome {
    color: var(--amber);
    font-size: var(--fs-label-md);
  }
  .danger {
    color: var(--red);
  }
  .notice {
    display: grid;
    gap: 3px;
    padding: 8px 10px;
    margin-top: 6px;
    border-left: 2px solid var(--amber);
  }
  .attention h3 {
    color: var(--amber);
  }
  p {
    margin: 10px 4px;
  }
  @container (max-width:420px) {
    .entry {
      grid-template-columns: 9em minmax(0, 1fr);
      gap: 2px 8px;
    }
    .outcome {
      grid-column: 2;
    }
  }
</style>
