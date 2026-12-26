<script>
  import '$lib/i18n/installViews.js';
  // The Statistics view: header, tabs and the range toolbar render at once;
  // each tab then requests only its own report sections. Answers stay cached
  // per (sections, range, time zone, measurement start) for the page's lifetime
  // (lib/statisticsReports.svelte.js), so a revisited tab shows its last
  // numbers immediately while a fresh request updates them. Limits reads
  // live provider usage instead and keeps its own controls; the Overview
  // shows the same live usage as a compact strip.
  import { onDestroy, untrack } from 'svelte';
  import {
    getStatisticsPeriod,
    startStatisticsPeriod,
    clearStatisticsPeriod,
  } from '$lib/api.js';
  import {
    createStandaloneNavigation,
    subNavigation,
  } from '$lib/navigation.svelte.js';
  import { dateTimePrefs } from '$lib/dateTimePrefs.svelte.js';
  import { t, activeLocaleTag } from '$lib/i18n.js';
  import {
    requestStatisticsReport,
    statisticsReport,
  } from '$lib/statisticsReports.svelte.js';
  import {
    DEFAULT_STATISTICS_RANGE,
    STATISTICS_RANGES,
    STATISTICS_TABS,
    formatDateTime,
    formatSeriesDate,
    isStatisticsRange,
    statisticsReportSelection,
    statisticsTabForPlace,
    statisticsTabLabel,
    statisticsTabShowsReport,
  } from '$lib/statisticsView.js';
  import LazyContent from './ui/LazyContent.svelte';
  import { loadProviderUsage } from '$lib/providerUsage.svelte.js';
  import Banner from './ui/Banner.svelte';
  import Button from './ui/Button.svelte';
  import EmptyState from './ui/EmptyState.svelte';
  import InfoHint from './ui/InfoHint.svelte';
  import TabList from './ui/TabList.svelte';
  import ProviderLimits from './statistics/ProviderLimits.svelte';
  import ActivityPanel from './statistics/ActivityPanel.svelte';
  import LimitsStrip from './statistics/LimitsStrip.svelte';
  import OverviewPanel from './statistics/OverviewPanel.svelte';
  import UsagePanel from './statistics/UsagePanel.svelte';
  import RunsPanel from './statistics/RunsPanel.svelte';
  import ToolsPanel from './statistics/ToolsPanel.svelte';
  import ExtensionsPanel from './statistics/ExtensionsPanel.svelte';
  import DiagnosticsPanel from './statistics/DiagnosticsPanel.svelte';
  import StatisticsSkeleton from './statistics/StatisticsSkeleton.svelte';
  import './statistics/report.css';

  let {
    // The place is the shown tab; an empty place shows the Overview. The
    // Logs tab continues it with the shown log file (`['logs', file]`).
    navigation = createStandaloneNavigation(),
    refreshToken = 0,
  } = $props();

  const RANGE_STORAGE_KEY = 'vbot.statistics.range';
  const PERIOD_STORAGE_KEY = 'vbot.statistics.period';

  const activeTab = $derived(statisticsTabForPlace(navigation.place[0] ?? ''));
  const stored = readStoredPreferences();
  let preferredRange = $state(stored.range);
  let periodStartedAt = $state(null);
  let lastSeenStart = stored.startedAt;
  let periodLoaded = $state(false);
  let periodBusy = $state(false);
  let periodError = $state(null);
  let periodRetry = $state(loadPeriod);
  let periodRequest = 0;
  let disposed = false;
  onDestroy(() => {
    disposed = true;
    periodRequest += 1;
  });
  let limitsOpened = $state(false);
  // Representation choices shared by the tabs; they are not places.
  let usageDimension = $state('agent');
  let granularity = $state(null);
  let overviewMetric = $state('cost');
  let activityMetric = $state('runs');
  let usageMetric = $state('cost');
  let recentCallsOpen = $state(false);

  const locale = $derived(activeLocaleTag());
  const timeZone = $derived(dateTimePrefs.timeZone);
  const showsReport = $derived(statisticsTabShowsReport(activeTab));
  const reportTab = $derived(showsReport ? activeTab : null);
  const logsNavigation = subNavigation(() => navigation, 'logs');
  const loadLogsView = () => import('./LogsView.svelte');
  const selection = $derived(
    statisticsReportSelection(preferredRange, timeZone, periodStartedAt),
  );
  const range = $derived(selection.range);
  const query = $derived(
    periodLoaded && reportTab ? selection.query(reportTab) : null,
  );
  const reportKey = $derived(query?.key);
  const entry = $derived(reportKey ? statisticsReport(reportKey) : null);
  const recentCallsQuery = $derived(
    reportTab === 'usage' && entry?.report?.usage
      ? selection.query('calls', entry.report.window?.since)
      : null,
  );
  const recentCallsKey = $derived(recentCallsQuery?.key);
  const recentCallsEntry = $derived(
    recentCallsKey ? statisticsReport(recentCallsKey) : null,
  );
  const extensionsQuery = $derived(
    periodLoaded ? selection.query('extensions') : null,
  );
  const extensionsEntry = $derived(
    extensionsQuery ? statisticsReport(extensionsQuery.key) : null,
  );
  const extensionsVisible = $derived(
    extensionsEntry?.report?.extensions?.extensions?.length > 0,
  );
  const activityQuery = $derived(
    periodLoaded && activeTab === 'overview'
      ? selection.query('activity')
      : null,
  );
  const activityKey = $derived(activityQuery?.key);
  const activityEntry = $derived(
    activityKey ? statisticsReport(activityKey) : null,
  );
  const tabs = $derived(
    STATISTICS_TABS.filter(
      (id) =>
        id !== 'extensions' || extensionsVisible || activeTab === 'extensions',
    ).map((id) => ({ id, label: statisticsTabLabel(id) })),
  );

  // A reconnect gap can change the reports while leaving the shared start
  // alone. Revalidate the active queries even when their keys stay the same.
  let lastRefreshToken = untrack(() => refreshToken);
  $effect(() => {
    const token = refreshToken;
    const invalidated = token !== lastRefreshToken;
    lastRefreshToken = token;
    untrack(() => {
      loadPeriod();
      if (invalidated) refreshReports();
    });
  });

  $effect(() => {
    const requested = navigation.place[0] ?? '';
    const tab = activeTab;
    untrack(() => {
      if (tab === 'limits') limitsOpened = true;
      if (requested !== tab) navigation.replace([tab]);
    });
  });

  // Revalidate on a change of report key. Confirming All time after a failed
  // period read changes the saved preference but keeps the same report.
  $effect(() => {
    if (reportKey) untrack(() => requestStatisticsReport(query));
  });

  $effect(() => {
    if (activityKey) untrack(() => requestStatisticsReport(activityQuery));
  });

  $effect(() => {
    // Wait for the summary's effective window before fetching its detail.
    if (recentCallsOpen && recentCallsKey && !entry.loading) {
      untrack(refreshRecentCalls);
    }
  });

  // A report can see a changed start before its invalidation arrives.
  // Read the authoritative period again, since the report may itself be late.
  const periodChanged = $derived(
    [entry, activityEntry, extensionsEntry, recentCallsEntry].some(
      (item) => item?.error?.periodChanged,
    ),
  );
  $effect(() => {
    if (periodChanged) untrack(() => loadPeriod());
  });

  // Show the cached availability while revalidating once per range visit.
  // A fresh check waits for the shown tab, unless a matching request is
  // already in flight (including the Extensions tab's own report).
  let checkedExtensionsKey = null;
  $effect(() => {
    const selected = extensionsQuery;
    if (!selected) return;
    if (checkedExtensionsKey === selected.key) return;
    if (!extensionsEntry.loading && entry?.loading) {
      checkedExtensionsKey = null;
      return;
    }
    checkedExtensionsKey = selected.key;
    untrack(() => requestStatisticsReport(selected));
  });

  function refresh() {
    loadPeriod();
    refreshReports();
    if (activeTab === 'overview') loadProviderUsage();
  }

  function refreshReports() {
    if (query) requestStatisticsReport(query, { force: true });
    if (extensionsQuery && extensionsQuery.key !== query?.key)
      requestStatisticsReport(extensionsQuery, { force: true });
    if (activityQuery) {
      requestStatisticsReport(activityQuery, { force: true });
    }
  }

  function refreshRecentCalls() {
    if (recentCallsQuery)
      requestStatisticsReport(recentCallsQuery, { force: true });
  }

  function showTab(tab) {
    navigation.navigate([tab]);
  }

  function openUsage(dimension) {
    if (dimension) usageDimension = dimension;
    showTab('usage');
  }

  function readStoredPreferences() {
    try {
      const range = localStorage.getItem(RANGE_STORAGE_KEY);
      return {
        range: isStatisticsRange(range) ? range : DEFAULT_STATISTICS_RANGE,
        startedAt: localStorage.getItem(PERIOD_STORAGE_KEY),
      };
    } catch {
      return { range: DEFAULT_STATISTICS_RANGE, startedAt: null };
    }
  }

  function chooseRange(next) {
    preferredRange = next;
    try {
      if (typeof localStorage !== 'undefined') {
        localStorage.setItem(RANGE_STORAGE_KEY, next);
      }
    } catch {
      // Storage may be unavailable; the range then lasts for this visit.
    }
  }

  function applyPeriod(result, select = false) {
    const startedAt = result?.started_at ?? null;
    const seen = lastSeenStart;
    try {
      localStorage.setItem(PERIOD_STORAGE_KEY, startedAt ?? '');
    } catch {
      // The shared server state still works when browser storage is unavailable.
    }
    lastSeenStart = startedAt;
    periodStartedAt = startedAt;
    if (startedAt && (select || seen !== startedAt)) chooseRange('period');
    if (!startedAt && preferredRange === 'period') chooseRange('all');
    periodLoaded = true;
  }

  async function loadPeriod() {
    if (periodBusy || disposed) return;
    const request = ++periodRequest;
    try {
      const result = await getStatisticsPeriod();
      if (disposed || request !== periodRequest) return;
      applyPeriod(result);
      periodError = null;
    } catch (error) {
      if (disposed || request !== periodRequest) return;
      periodError = error;
      periodRetry = loadPeriod;
      // A retry can recover the same start. Keep the preference and last seen
      // start so an ordinary range chosen in the meantime also survives.
      periodStartedAt = null;
      periodLoaded = true;
    }
  }

  async function changePeriod(start) {
    if (periodBusy) return;
    periodBusy = true;
    periodError = null;
    periodRequest += 1;
    try {
      const result = await (start
        ? startStatisticsPeriod()
        : clearStatisticsPeriod());
      if (disposed) return;
      applyPeriod(result, start);
    } catch (error) {
      if (!disposed) {
        periodError = error;
        periodRetry = () => changePeriod(start);
      }
    } finally {
      periodBusy = false;
      if (!disposed && !periodError) loadPeriod();
    }
  }

  function errorText(error) {
    if (typeof error?.message === 'string' && error.message.trim()) {
      return error.message.trim();
    }
    return t('statistics.loadError');
  }
</script>

<section
  class="stats-view view-frame"
  class:stats-view--fill={activeTab === 'logs'}
  aria-labelledby="stats-title"
>
  <header class="stats-view__header view-header">
    <div class="view-header__intro">
      <h2 id="stats-title" class="stats-view__title view-header__title">
        {t('statistics.title')}
      </h2>
      <p class="stats-view__subtitle view-header__subtitle">
        {t('statistics.subtitle')}
      </p>
    </div>
  </header>

  <div class="stats-view__subnav view-toolbar view-toolbar--tabs">
    <TabList
      class="view-toolbar__tabs"
      items={tabs}
      value={activeTab}
      ariaLabel={t('statistics.title')}
      idPrefix="statistics-subviews"
      onChange={showTab}
    />
  </div>

  {#if showsReport}
    <div class="stats-period view-toolbar">
      <div class="stats-toolbar__range">
        {#if periodStartedAt}
          <span class="stats-note">
            {t('statistics.period.since', {
              time: formatDateTime(periodStartedAt, locale),
            })}
          </span>
        {:else}
          <span class="stats-toolbar__label"
            >{t('statistics.period.label')}</span
          >
        {/if}
        <InfoHint text={t('statistics.period.help')} />
      </div>
      <div class="view-toolbar__actions">
        {#if periodStartedAt}
          <Button
            variant="tertiary"
            disabled={periodBusy}
            onClick={() => changePeriod(false)}
          >
            {t('statistics.period.clear')}
          </Button>
        {/if}
        <Button
          variant="secondary"
          disabled={!periodLoaded || periodBusy}
          onClick={() => changePeriod(true)}
        >
          {t('statistics.period.start')}
        </Button>
      </div>
    </div>
    {#if periodError}
      <Banner variant="error" aria-live="polite">
        <span>{errorText(periodError)}</span>
        <Button variant="secondary" disabled={periodBusy} onClick={periodRetry}
          >{t('common.retry')}</Button
        >
      </Banner>
    {/if}
  {/if}

  {#if activeTab === 'overview'}
    <LimitsStrip onOpenLimits={() => showTab('limits')} />
  {/if}

  {#if activityEntry}
    {#if activityEntry.error}
      <Banner variant="error" aria-live="polite">
        <span>{errorText(activityEntry.error)}</span>
        <Button
          variant="secondary"
          disabled={activityEntry.loading}
          onClick={refresh}
        >
          {t('common.retry')}
        </Button>
      </Banner>
    {/if}
    {#if activityEntry.report?.activity}
      <ActivityPanel
        section={activityEntry.report.activity}
        generatedAt={activityEntry.report.generated_at}
        measurementPeriod={range === 'period'}
        bind:metric={activityMetric}
      />
    {:else if !activityEntry.error}
      <StatisticsSkeleton tab="activity" />
    {/if}
  {/if}

  {#if showsReport}
    <div class="stats-toolbar view-toolbar">
      <div class="stats-toolbar__range">
        <span class="stats-toolbar__label" id="stats-range-label"
          >{t('statistics.range.label')}</span
        >
        <div
          class="stats-toggle"
          role="group"
          aria-labelledby="stats-range-label"
        >
          {#each STATISTICS_RANGES.filter((id) => id !== 'period' || periodStartedAt) as id (id)}
            <button
              type="button"
              class="stats-toggle__option"
              class:stats-toggle__option--active={range === id}
              aria-pressed={range === id}
              aria-label={t(`statistics.range.${id}`)}
              onclick={() => chooseRange(id)}
              >{t(`statistics.range.short.${id}`)}</button
            >
          {/each}
        </div>
        <InfoHint
          text={range === 'period'
            ? t('statistics.period.activeHelp')
            : t('statistics.range.hint', { timezone: timeZone })}
        />
        {#if range !== 'period' && entry?.report?.window?.since}
          <span class="stats-toolbar__meta view-toolbar__meta">
            {t('statistics.range.since', {
              time: formatSeriesDate(
                entry.report.window.since,
                'hour',
                locale,
                { long: true },
              ),
            })}
          </span>
        {/if}
      </div>
      <div class="stats-toolbar__status view-toolbar__actions">
        <span class="stats-toolbar__meta view-toolbar__meta" role="status">
          {#if entry?.loading && entry.report}
            <span class="stats-toolbar__pulse" aria-hidden="true"></span>
            {t('statistics.updating')}
          {:else if entry?.report?.generated_at}
            {t('statistics.generatedAt', {
              time: formatDateTime(entry.report.generated_at, locale),
            })}
          {/if}
        </span>
        <Button
          variant="secondary"
          disabled={Boolean(entry?.loading)}
          onClick={refresh}
        >
          {t('common.refresh')}
        </Button>
      </div>
    </div>
  {/if}

  <div
    class="stats-view__panel"
    role="tabpanel"
    id={`statistics-subviews-panel-${activeTab}`}
    aria-labelledby={`statistics-subviews-tab-${activeTab}`}
    aria-busy={showsReport && (!periodLoaded || Boolean(entry?.loading))}
  >
    {#if activeTab === 'logs'}
      <LazyContent load={loadLogsView}>
        {#snippet children(Component)}
          <Component navigation={logsNavigation} embedded />
        {/snippet}
      </LazyContent>
    {/if}
    {#if limitsOpened}
      <ProviderLimits active={activeTab === 'limits'} />
    {/if}
    {#if entry}
      {#if entry.error}
        <Banner variant="error" aria-live="polite">
          <span>{errorText(entry.error)}</span>
          <Button
            variant="secondary"
            disabled={entry.loading}
            onClick={refresh}
          >
            {t('common.retry')}
          </Button>
        </Banner>
      {/if}
      {#if entry.report}
        {@const report = entry.report}
        {#if activeTab === 'overview'}
          {#if report.overview}
            <OverviewPanel
              measurementPeriod={range === 'period'}
              section={report.overview}
              bucket={report.window?.bucket}
              bind:granularity
              bind:metric={overviewMetric}
              onOpenUsage={openUsage}
              onNavigate={showTab}
            />
          {:else}
            {@render missingSection()}
          {/if}
        {:else if activeTab === 'usage'}
          {#if report.usage}
            <UsagePanel
              section={report.usage}
              bucket={report.window?.bucket}
              bind:recentCallsOpen
              recentCalls={recentCallsEntry?.report?.usage?.recent_calls}
              recentCallsError={recentCallsEntry?.error
                ? errorText(recentCallsEntry.error)
                : ''}
              onRetryRecentCalls={refreshRecentCalls}
              bind:dimension={usageDimension}
              bind:granularity
              bind:metric={usageMetric}
            />
          {:else}
            {@render missingSection()}
          {/if}
        {:else if activeTab === 'runs'}
          {#if report.runs}
            <RunsPanel section={report.runs} />
          {:else}
            {@render missingSection()}
          {/if}
        {:else if activeTab === 'tools'}
          {#if report.tools || report.skills}
            <ToolsPanel tools={report.tools} skills={report.skills} />
          {:else}
            {@render missingSection()}
          {/if}
        {:else if activeTab === 'extensions'}
          {#if report.extensions}
            <ExtensionsPanel section={report.extensions} />
          {:else}
            {@render missingSection()}
          {/if}
        {:else if activeTab === 'diagnostics'}
          {#if report.diagnostics}
            <DiagnosticsPanel section={report.diagnostics} />
          {:else}
            {@render missingSection()}
          {/if}
        {/if}
      {:else if !entry.error}
        <StatisticsSkeleton tab={activeTab} />
      {/if}
    {:else if !periodLoaded && showsReport}
      <StatisticsSkeleton tab={activeTab} />
    {/if}
  </div>
</section>

{#snippet missingSection()}
  <EmptyState density="compact" description={t('statistics.sectionMissing')} />
{/snippet}
