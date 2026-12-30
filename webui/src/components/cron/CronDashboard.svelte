<script>
  // The Automations Overview: what needs attention, headline numbers for the
  // last day and week, a timeline from a day ago to a day ahead, the fires of
  // the coming week and every finished Run in pages.
  import { onDestroy, untrack } from 'svelte';
  import {
    getStatisticsReport,
    listRecentCronRuns,
    loadCronOverview,
  } from '$lib/api.js';
  import { formatAgentAddress } from '$lib/agentAddress.js';
  import { activeLocaleTag, t } from '$lib/i18n.js';
  import { createCoalescedRefresh } from '$lib/sessionInvalidation.js';
  import {
    formatDurationMs,
    runStatusLabel,
    runStatusVariant,
  } from '$lib/statisticsView.js';
  import { createViewVisibility } from '$lib/viewVisibility.svelte.js';
  import { useViewMemory } from '$lib/viewMemory.svelte.js';
  import { tooltip } from '$lib/tooltip.js';
  import Banner from '../ui/Banner.svelte';
  import Button from '../ui/Button.svelte';
  import TabList from '../ui/TabList.svelte';
  import CronTimeline from './CronTimeline.svelte';
  import {
    automationCost,
    overviewTiles,
    runsByDay,
    upcomingDays,
    weekAgoHour,
  } from './dashboard.js';
  import { clockTime, dayHeading, statusLabel } from './presentation.js';

  let {
    jobs,
    jobsIncomplete = false,
    timezone,
    scheduleActivity,
    onSelect,
    onSettings,
    onOpenSession,
  } = $props();

  const PAGE = 20;
  const CLOCK_MS = 60000;
  const REFETCH_MS = 5 * CLOCK_MS;

  // A revisit starts from the overview shown last and refreshes it silently
  // (lib/viewMemory.svelte.js); the first visit reveals tiles, timeline and
  // lists together once all three reads settled, instead of piece by piece.
  const memory = useViewMemory('automations.dashboard');
  const remembered = memory.read();
  let overview = $state(remembered?.overview ?? null);
  let overviewError = $state('');
  // The week's Automation cost: undefined while it loads, null when unknown.
  let cost = $state(remembered ? remembered.cost : undefined);
  let costRequest = 0;
  let requestedCostSince;
  // Server time minus local time at the last fetch, so the timeline's now
  // follows the server's clock between fetches.
  let skew = $state(remembered?.skew ?? 0);
  let clock = $state(Date.now());
  let runs = $state(remembered?.runs ?? []);
  let nextBefore = $state(remembered?.nextBefore ?? null);
  let runsLoading = $state(true);
  let revealed = $state(Boolean(remembered));
  let runsError = $state('');
  let filter = $state('all');
  let wanted = PAGE;
  let runsRequest = 0;
  let disposed = false;
  let initialized = false;

  const locale = $derived(activeLocaleTag());
  const now = $derived(clock + skew);
  const costSince = $derived(weekAgoHour(now).toISOString());
  const jobsById = $derived(
    Object.fromEntries(jobs.map((job) => [job.id, job])),
  );
  const alerts = $derived(
    jobs
      .map((job) => ({ job, message: attention(job) }))
      .filter((item) => item.message),
  );
  const tiles = $derived(overviewTiles(overview?.summary, cost, locale));
  const upcoming = $derived(upcomingDays(overview?.upcoming.days, jobsById));
  const runDays = $derived(
    runsByDay(
      runs.filter((run) => Object.hasOwn(jobsById, run.schedule_id)),
      timezone,
    ),
  );
  const filters = $derived([
    {
      id: 'all',
      label: t('cron.dashboard.filter.all'),
      panelId: 'cron-recent-panel',
    },
    {
      id: 'failed',
      label: t('cron.dashboard.filter.failed'),
      panelId: 'cron-recent-panel',
    },
  ]);

  $effect(() => {
    if (revealed) return;
    if (
      (overview !== null || overviewError) &&
      !runsLoading &&
      cost !== undefined
    )
      revealed = true;
  });

  $effect(() => {
    if (!overview || filter !== 'all') return;
    memory.write({ overview, cost, skew, runs, nextBefore });
  });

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

  async function loadOverview() {
    try {
      const result = await loadCronOverview();
      if (disposed) return;
      const serverNow = Date.parse(result.now);
      clock = Date.now();
      skew = Number.isFinite(serverNow) ? serverNow - clock : 0;
      overview = result;
      overviewError = '';
      // The first Statistics read runs in parallel and may have assumed
      // a different hour if this device's clock disagrees with the server.
      if (visibility.visible && requestedCostSince !== costSince)
        void loadCost();
    } catch (failure) {
      if (!disposed) overviewError = failure.message;
    }
  }

  async function loadCost() {
    const request = ++costRequest;
    requestedCostSince = costSince;
    try {
      const report = await getStatisticsReport({
        since: costSince,
        sections: ['runs'],
      });
      if (!disposed && request === costRequest)
        cost = automationCost(report?.runs);
    } catch {
      if (!disposed && request === costRequest) cost = null;
    }
  }

  async function loadRuns() {
    // A user action can overtake an Overview refresh, even on the same filter.
    const request = ++runsRequest;
    const current = () => !disposed && request === runsRequest;
    runsLoading = true;
    runsError = '';
    try {
      const count = wanted;
      const failedOnly = filter === 'failed';
      let before = null;
      const loaded = [];
      do {
        const page = await listRecentCronRuns({
          before,
          limit: Math.min(50, count - loaded.length),
          failedOnly,
        });
        if (!current()) return;
        loaded.push(...page.runs);
        before = page.next_before;
      } while (before && loaded.length < count);
      runs = loaded;
      nextBefore = before;
    } catch (failure) {
      if (current()) runsError = failure.message;
    } finally {
      if (current()) runsLoading = false;
    }
  }

  const visibility = createViewVisibility();
  const refresh = createCoalescedRefresh(() => {
    if (visibility.visible) return Promise.all([loadOverview(), loadRuns()]);
  });

  $effect(() => {
    if (!visibility.visible) return;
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

  $effect(() => {
    if (!visibility.visible) return;
    untrack(() => {
      clock = Date.now();
      void loadCost();
    });
    const clockTimer = setInterval(() => {
      clock = Date.now();
    }, CLOCK_MS);
    const refetchTimer = setInterval(() => {
      refresh.schedule();
      void loadCost();
    }, REFETCH_MS);
    return () => {
      clearInterval(clockTimer);
      clearInterval(refetchTimer);
    };
  });
  onDestroy(() => {
    disposed = true;
    refresh.destroy();
  });

  function chooseFilter(id) {
    filter = id;
    wanted = PAGE;
    runs = [];
    nextBefore = null;
    void loadRuns();
  }

  function more() {
    wanted += PAGE;
    void loadRuns();
  }

  function openRun(run) {
    onOpenSession(
      formatAgentAddress(run.agent_id, run.project_id),
      run.session_id,
    );
  }
</script>

<div class="cron-dashboard page-scroll">
  <h2 class="view-header__title">{t('cron.dashboard.title')}</h2>
  {#if !revealed}
    <p class="cron-dashboard__loading loading-delayed" role="status">
      {t('cron.dashboard.loading')}
    </p>
  {:else}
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

    {#if overviewError}
      <section>
        <Banner variant="error">{overviewError}</Banner>
        <Button variant="tertiary" onClick={() => refresh.run()}
          >{t('common.retry')}</Button
        >
      </section>
    {/if}

    <section aria-busy={overview === null && !overviewError}>
      <div class="tiles">
        {#each tiles as tile (tile.id)}
          <div class="tile tile--{tile.id}" data-tone={tile.tone || undefined}>
            <span class="tile__label">{tile.label}</span>
            <!-- svelte-ignore a11y_no_noninteractive_tabindex (Keyboard users reach the exact value here.) -->
            <span
              class="tile__value"
              tabindex={tile.valueTooltip ? 0 : undefined}
              use:tooltip={tile.valueTooltip ?? ''}>{tile.value}</span
            >
            <span class="tile__detail">{tile.detail}</span>
          </div>
        {/each}
      </div>
    </section>

    <section class="timeline">
      <div class="section-head">
        <h3 class="s-section__title">{t('cron.dashboard.timeline')}</h3>
        <span class="legend" aria-hidden="true">
          <span
            ><i class="dot dot--success"></i>{t(
              'cron.dashboard.legend.completed',
            )}</span
          >
          <span
            ><i class="dot dot--error"></i>{t(
              'cron.dashboard.legend.failed',
            )}</span
          >
          <span
            ><i class="dot dot--info"></i>{t(
              'cron.dashboard.legend.running',
            )}</span
          >
          <span
            ><i class="dot dot--planned"></i>{t(
              'cron.dashboard.legend.planned',
            )}</span
          >
        </span>
      </div>
      {#if overview}
        <CronTimeline
          timeline={overview.timeline}
          {jobsById}
          {now}
          {timezone}
          {onSelect}
          {onOpenSession}
        />
        {#if overview.timeline.runs_truncated}
          <p class="note">{t('cron.dashboard.runsTruncated')}</p>
        {/if}
      {:else if !overviewError}
        <p>{t('cron.dashboard.loading')}</p>
      {/if}
    </section>

    <div class="columns">
      <section class="recent" aria-busy={runsLoading}>
        <div class="section-head">
          <h3 class="s-section__title">{t('cron.dashboard.recent')}</h3>
          <TabList
            items={filters}
            value={filter}
            appearance="segmented"
            density="compact"
            idPrefix="cron-recent"
            ariaLabel={t('cron.dashboard.filter.label')}
            onChange={chooseFilter}
          />
        </div>
        <div
          id="cron-recent-panel"
          role="tabpanel"
          aria-labelledby="cron-recent-tab-{filter}"
        >
          {#if runsError}
            <Banner variant="error">{runsError}</Banner>
            <Button variant="tertiary" onClick={loadRuns}
              >{t('common.retry')}</Button
            >
          {/if}
          {#each runDays as day (day.date)}
            <h4 class="day">
              {dayHeading(day.runs[0].started_at, timezone, new Date(now))}
            </h4>
            {#each day.runs as run (run.run_key)}
              <button class="entry run" onclick={() => openRun(run)}>
                <time datetime={run.started_at}
                  ><i class="dot dot--{runStatusVariant(run.status)}"
                  ></i>{clockTime(run.started_at, timezone)}</time
                >
                <span class="name">{jobsById[run.schedule_id].name}</span>
                <span class="meta">
                  {#if run.status !== 'completed'}
                    <span
                      class="outcome"
                      class:danger={runStatusVariant(run.status) === 'error'}
                      >{runStatusLabel(run.status)}</span
                    >
                  {/if}
                  {#if run.duration_ms != null}
                    <span class="duration"
                      >{formatDurationMs(run.duration_ms)}</span
                    >
                  {/if}
                </span>
              </button>
            {/each}
          {:else}
            {#if !runsError && !jobsIncomplete}<p>
                {runsLoading
                  ? t('cron.runs.loading')
                  : filter === 'failed'
                    ? t('cron.dashboard.noFailed')
                    : t('cron.dashboard.noRecent')}
              </p>{/if}
          {/each}
          {#if nextBefore}
            <div class="more">
              <Button variant="tertiary" onClick={more} disabled={runsLoading}
                >{t('cron.runs.more')}</Button
              >
            </div>
          {/if}
        </div>
      </section>
      <section class="upcoming">
        <div class="section-head">
          <h3 class="s-section__title">{t('cron.dashboard.upcoming')}</h3>
        </div>
        {#if overview}
          {#each upcoming as day (day.date)}
            <h4 class="day">
              {dayHeading(day.items[0].first_fire_at, timezone, new Date(now))}
            </h4>
            {#each day.items as item (item.job_id)}
              <button class="entry" onclick={() => onSelect(item.job)}>
                <time datetime={item.first_fire_at}
                  >{clockTime(item.first_fire_at, timezone)}</time
                >
                <span class="name">{item.job.name}</span>
                {#if item.count > 1}
                  <span
                    class="count"
                    use:tooltip={item.capped
                      ? t('cron.dashboard.firesThatDayCapped', {
                          count: item.count,
                        })
                      : t('cron.dashboard.firesThatDay', { count: item.count })}
                    >{item.capped
                      ? t('cron.dashboard.fireCountCapped', {
                          count: item.count,
                        })
                      : t('cron.dashboard.fireCount', {
                          count: item.count,
                        })}</span
                  >
                {/if}
              </button>
            {/each}
          {:else}
            {#if !overview.upcoming.incomplete && !jobsIncomplete}
              <p>{t('cron.dashboard.noUpcoming')}</p>
            {/if}
          {/each}
          {#if overview.upcoming.incomplete}
            <p class="note">{t('cron.dashboard.upcomingIncomplete')}</p>
          {/if}
        {:else if !overviewError}
          <p>{t('cron.dashboard.loading')}</p>
        {/if}
      </section>
    </div>
  {/if}
</div>

<style>
  .cron-dashboard {
    container-type: inline-size;
  }
  .cron-dashboard__loading {
    margin-top: var(--space-xl);
    color: var(--text-med);
  }
  section {
    margin-top: var(--space-xl);
  }
  h3 {
    padding-bottom: 8px;
    border-bottom: 1px solid var(--border);
  }
  .section-head {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    justify-content: space-between;
    gap: 6px 12px;
    min-height: 36px;
    padding-bottom: 6px;
    border-bottom: 1px solid var(--border);
  }
  .section-head h3 {
    padding-bottom: 0;
    border-bottom: 0;
  }
  .tiles {
    display: grid;
    grid-template-columns: repeat(6, minmax(0, 1fr));
    gap: 10px;
  }
  .tile {
    display: flex;
    flex-direction: column;
    gap: 4px;
    min-width: 0;
    padding: var(--space-md);
    border: 1px solid var(--border);
    border-radius: var(--r-md);
    background: var(--surface-2);
  }
  .tile__label {
    color: var(--text-med);
    font-size: var(--fs-body-sm);
  }
  .tile__value {
    color: var(--text-hi);
    font-size: var(--fs-heading-lg);
    font-weight: 600;
    font-variant-numeric: tabular-nums;
    white-space: nowrap;
  }
  .tile__detail {
    overflow: hidden;
    color: var(--text-lo);
    font-size: var(--fs-label-md);
    text-overflow: ellipsis;
    white-space: nowrap;
  }
  .tile[data-tone='danger'] .tile__value {
    color: var(--red);
  }
  .tile[data-tone='running'] .tile__value {
    color: var(--blue);
  }
  .timeline :global(.cron-timeline) {
    margin-top: 8px;
  }
  .legend {
    display: flex;
    flex-wrap: wrap;
    gap: 4px 12px;
    color: var(--text-lo);
    font-size: var(--fs-label-md);
  }
  .legend > span {
    display: inline-flex;
    align-items: center;
    gap: 5px;
  }
  .dot {
    display: inline-block;
    flex: none;
    width: 8px;
    height: 8px;
    border-radius: 50%;
    background: var(--text-lo);
  }
  .dot--success {
    background: var(--green);
  }
  .dot--error {
    background: var(--red);
  }
  .dot--warn {
    background: var(--amber);
  }
  .dot--info {
    background: var(--blue);
  }
  .dot--planned {
    border: 1.5px solid var(--text-lo);
    background: transparent;
  }
  .columns {
    display: grid;
    grid-template-columns: minmax(0, 3fr) minmax(0, 2fr);
    gap: 0 var(--space-xl);
    align-items: start;
  }
  .day {
    margin: 14px 4px 2px;
    color: var(--text-med);
    font-size: var(--fs-label-md);
    font-weight: 600;
  }
  button.entry,
  .notice {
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
  button.entry:hover,
  button.entry:focus-visible,
  .notice:hover,
  .notice:focus-visible {
    background: var(--surface-2);
  }
  .entry {
    display: grid;
    grid-template-columns: 4.5em minmax(0, 1fr) auto;
    align-items: baseline;
    gap: 10px;
    padding: 7px 4px;
    border-bottom: 1px solid var(--border);
    font-size: var(--fs-body-sm);
  }
  .entry.run {
    grid-template-columns: 5.5em minmax(0, 1fr) auto;
  }
  .entry time {
    display: inline-flex;
    align-items: center;
    gap: 7px;
  }
  .meta {
    display: inline-flex;
    gap: 10px;
  }
  time,
  p,
  .count,
  .duration,
  .notice span {
    color: var(--text-med);
    font-size: var(--fs-label-md);
  }
  time,
  .count,
  .duration {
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
  .note {
    color: var(--text-lo);
  }
  .more {
    margin-top: 8px;
  }
  @container (max-width: 900px) {
    .tiles {
      grid-template-columns: repeat(3, minmax(0, 1fr));
    }
  }
  @container (max-width: 680px) {
    .columns {
      grid-template-columns: minmax(0, 1fr);
    }
  }
  @container (max-width: 480px) {
    .tiles {
      grid-template-columns: repeat(2, minmax(0, 1fr));
    }
    .entry,
    .entry.run {
      grid-template-columns: 5.5em minmax(0, 1fr);
      gap: 2px 8px;
    }
    .count,
    .meta {
      grid-column: 2;
    }
  }
</style>
