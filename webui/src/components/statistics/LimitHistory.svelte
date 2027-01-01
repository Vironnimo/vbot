<script>
  import './limitHistory.css';
  import { onMount, tick, untrack } from 'svelte';

  import Badge from '../ui/Badge.svelte';
  import Banner from '../ui/Banner.svelte';
  import Button from '../ui/Button.svelte';
  import ConfirmDialog from '../ui/ConfirmDialog.svelte';
  import EmptyState from '../ui/EmptyState.svelte';
  import ModelId from '../ui/ModelId.svelte';
  import AgentName from './report/AgentName.svelte';
  import { tooltip } from '$lib/tooltip.js';
  import {
    clearProviderUsageHistory,
    getProviderUsageHistory,
    getStatisticsRunActivity,
  } from '$lib/api.js';
  import { activeLocaleTag, t } from '$lib/i18n.js';
  import {
    formatDateTime,
    formatDurationMs,
    formatInteger,
    formatPercent,
    formatTokensExact,
    runStatusLabel,
    runStatusVariant,
    sessionTooltip,
  } from '$lib/statisticsView.js';
  import {
    USAGE_HISTORY_RANGES,
    buildUsageHistorySeries,
    formatUsageDelta,
    runActivityTotals,
    runTokens,
    usageHistoryIntervalTooltip,
    usageHistoryIntervals,
    usageHistoryPointCoordinates,
    usageHistoryPointTooltip,
    usageHistoryPolylineSegments,
    usageHistorySince,
    usageHistorySlots,
    usageHistorySummary,
  } from '$lib/statisticsLimits.js';

  const HISTORY_REFRESH_INTERVAL_MS = 60_000;
  const CHART_WIDTH = 720;
  const CHART_HEIGHT = 160;
  const CHART_TICKS = [0, 25, 50, 75, 100];
  const MAX_INTERVAL_ROWS = 12;
  // Runs of the selected interval shown before "Show all".
  const RUN_PREVIEW_COUNT = 10;

  let range = $state('7d');
  let historyReport = $state.raw(null);
  let historyLoading = $state(false);
  let historyError = $state('');
  let deletedSamples = $state(null);
  let selectedIntervalId = $state(null);
  let activityReport = $state.raw(null);
  let activityLoading = $state(false);
  let activityError = $state('');
  let clearConfirmOpen = $state(false);
  let clearing = $state(false);
  let clearError = $state('');
  let showAllRuns = $state(false);
  let showFailures = $state(false);
  // Per trace, the snapshot slot that takes the Tab stop (the latest by
  // default); arrow keys move between the snapshots of one trace.
  const activeSlots = $state({});
  let root;
  let pageVisible = $state(true);
  let destroyed = false;
  let historyGeneration = 0;
  let activityWindow = null;

  const locale = $derived(activeLocaleTag());
  const samples = $derived(historyReport?.samples ?? []);
  const historySummary = $derived(usageHistorySummary(samples));
  // Delete is global. An empty filtered report cannot rule out older samples.
  const historyEmpty = $derived(
    historyReport !== null &&
      historySummary.samples === 0 &&
      (range === 'all' || deletedSamples !== null),
  );
  const seriesList = $derived(buildUsageHistorySeries(samples));
  const intervals = $derived(usageHistoryIntervals(seriesList));
  const selectedInterval = $derived(
    intervals.find((interval) => interval.id === selectedIntervalId) ??
      intervals[0] ??
      null,
  );
  const intervalRows = $derived.by(() => {
    const rows = intervals.slice(0, MAX_INTERVAL_ROWS);
    if (selectedInterval && !rows.includes(selectedInterval))
      rows.push(selectedInterval);
    return rows;
  });
  const activityTotals = $derived(
    runActivityTotals(activityReport?.runs ?? []),
  );
  const activityRuns = $derived(activityReport?.runs ?? []);
  const shownRuns = $derived(
    showAllRuns ? activityRuns : activityRuns.slice(0, RUN_PREVIEW_COUNT),
  );

  onMount(() => {
    const handleVisibilityChange = () => {
      pageVisible = document.visibilityState !== 'hidden';
    };
    handleVisibilityChange();
    document.addEventListener('visibilitychange', handleVisibilityChange);
    return () => {
      destroyed = true;
      document.removeEventListener('visibilitychange', handleVisibilityChange);
    };
  });

  $effect(() => {
    const selectedRange = range;
    if (!pageVisible) {
      return;
    }
    untrack(() => loadHistory(selectedRange));
    const timer = setInterval(
      () => loadHistory(selectedRange),
      HISTORY_REFRESH_INTERVAL_MS,
    );
    return () => clearInterval(timer);
  });

  function resetActivity() {
    activityWindow = null;
    showAllRuns = false;
    activityLoading = false;
    activityReport = null;
    activityError = '';
  }

  async function loadHistory(selectedRange) {
    if (historyLoading) return;
    const generation = ++historyGeneration;
    historyLoading = true;
    historyError = '';
    const since = usageHistorySince(selectedRange);
    try {
      const result = await getProviderUsageHistory(
        since === null ? {} : { since },
      );
      if (destroyed || generation !== historyGeneration) {
        return;
      }
      const focusedTrace = document.activeElement?.closest(
        '.limit-trace__slots',
      );
      historyReport = result;
      // If a focused reading left the chart, restore focus to this trace's
      // new Tab stop only when the update itself dropped keyboard focus.
      if (focusedTrace && root.contains(focusedTrace)) {
        void tick().then(() => {
          if (
            focusedTrace.isConnected &&
            document.activeElement === document.body
          )
            focusedTrace
              .querySelector('[tabindex="0"]')
              ?.focus({ preventScroll: true });
        });
      }
      if (!historySummary.failures.length) showFailures = false;
      if (samples.length) deletedSamples = null;
      if (
        selectedIntervalId &&
        !intervals.some((interval) => interval.id === selectedIntervalId)
      ) {
        selectedIntervalId = null;
      }
      // The same interval can gain a Run or updated totals between snapshots.
      loadRunActivity();
    } catch (error) {
      if (destroyed || generation !== historyGeneration) {
        return;
      }
      historyError = errorMessageText(
        error,
        t('statistics.limits.historyLoadError'),
      );
    } finally {
      if (!destroyed && generation === historyGeneration) {
        historyLoading = false;
      }
    }
  }

  async function loadRunActivity() {
    const since = selectedInterval?.from.sampledAt;
    const until = selectedInterval?.to.sampledAt;
    if (!since || !until) return resetActivity();
    if (activityWindow?.since !== since || activityWindow.until !== until) {
      resetActivity();
    }
    if (!pageVisible) return;
    if (activityWindow?.pending) {
      // Several successful history refreshes can overlap one slow activity read.
      activityWindow.refresh = true;
      return;
    }
    const request = { since, until, pending: true, refresh: false };
    activityWindow = request;
    activityLoading = !activityReport;
    activityError = '';
    try {
      const result = await getStatisticsRunActivity({ since, until });
      if (destroyed || activityWindow !== request) {
        return;
      }
      activityReport = result;
    } catch (error) {
      if (destroyed || activityWindow !== request) {
        return;
      }
      activityReport = null;
      activityError = errorMessageText(
        error,
        t('statistics.limits.activityLoadError'),
      );
    } finally {
      if (!destroyed && activityWindow === request) {
        request.pending = false;
        activityLoading = false;
        // Keep failures visible for Retry or the next scheduled refresh.
        if (request.refresh && !activityError) loadRunActivity();
      }
    }
  }

  async function clearHistory() {
    if (clearing) return;
    clearing = true;
    clearError = '';
    deletedSamples = null;
    try {
      const result = await clearProviderUsageHistory();
      if (destroyed) {
        return;
      }
      clearConfirmOpen = false;
      historyGeneration += 1;
      resetActivity();
      historyLoading = false;
      historyError = '';
      showFailures = false;
      historyReport = {
        generated_at: new Date().toISOString(),
        samples: [],
      };
      selectedIntervalId = null;
      deletedSamples = result?.deleted_samples ?? 0;
    } catch (error) {
      if (!destroyed) {
        clearError = errorMessageText(
          error,
          t('statistics.limits.historyClearError'),
        );
      }
    } finally {
      if (!destroyed) {
        clearing = false;
      }
    }
  }

  function errorMessageText(error, fallback) {
    return typeof error?.message === 'string' && error.message.trim()
      ? error.message.trim()
      : fallback;
  }

  function rangeLabel(value) {
    switch (value) {
      case '24h':
        return t('statistics.limits.range24h');
      case '30d':
        return t('statistics.limits.range30d');
      case 'all':
        return t('statistics.limits.rangeAll');
      default:
        return t('statistics.limits.range7d');
    }
  }

  function intervalKindLabel(interval) {
    if (interval.kind === 'gap') {
      return t('statistics.limits.gap');
    }
    if (interval.kind === 'reset') {
      return t('statistics.limits.reset');
    }
    return formatUsageDelta(interval.delta, locale);
  }

  function intervalBadgeVariant(interval) {
    if (interval.kind === 'gap') {
      return 'warn';
    }
    if (interval.kind === 'reset') {
      return 'info';
    }
    return interval.delta >= 15
      ? 'error'
      : interval.delta > 0
        ? 'warn'
        : 'neutral';
  }

  function moveSlotFocus(event, position, count) {
    const target =
      event.key === 'ArrowRight' || event.key === 'ArrowUp'
        ? position + 1
        : event.key === 'ArrowLeft' || event.key === 'ArrowDown'
          ? position - 1
          : event.key === 'Home'
            ? 0
            : event.key === 'End'
              ? count - 1
              : null;
    if (target === null) {
      return;
    }
    event.preventDefault();
    const next = Math.max(0, Math.min(count - 1, target));
    event.currentTarget.parentElement?.children[next]?.focus();
  }
</script>

<section
  bind:this={root}
  class="limit-history"
  aria-labelledby="limit-history-title"
>
  <div class="limit-history__head">
    <div>
      <h3 id="limit-history-title">
        {t('statistics.limits.historyTitle')}
      </h3>
      <p>
        {t('statistics.limits.historyDescription')}
      </p>
    </div>
  </div>

  <div class="limit-history__controls">
    <div
      class="limit-history__range"
      role="group"
      aria-label={t('statistics.limits.historyRange')}
    >
      {#each USAGE_HISTORY_RANGES as value (value)}
        <button
          type="button"
          class:active={range === value}
          aria-pressed={range === value}
          onclick={() => {
            if (range === value) return;
            // Only a refresh of the same range can retain its snapshots.
            ++historyGeneration;
            historyLoading = false;
            resetActivity();
            historyReport = null;
            showFailures = false;
            deletedSamples = null;
            selectedIntervalId = null;
            range = value;
          }}
        >
          {rangeLabel(value)}
        </button>
      {/each}
    </div>
    {#if historySummary.lastSample}
      <span class="limit-history__last">
        {t('statistics.limits.lastSnapshot', {
          time: formatDateTime(historySummary.lastSample, locale),
        })}
      </span>
    {/if}
  </div>

  {#if historyError}
    <Banner variant="error" aria-live="polite">
      <span>{historyError}</span>
      <Button variant="secondary" onClick={() => loadHistory(range)}>
        {t('common.retry')}
      </Button>
    </Banner>
  {/if}
  {#if deletedSamples !== null}
    <Banner variant="success" aria-live="polite"
      >{t('statistics.limits.historyCleared', {
        count: formatInteger(deletedSamples, locale),
      })}</Banner
    >
  {/if}

  {#if historyReport === null}
    {#if historyLoading}
      <p class="limit-history__loading">
        {t('statistics.limits.historyLoading')}
      </p>
    {/if}
  {:else if historySummary.samples === 0}
    <EmptyState
      density="compact"
      title={historyEmpty
        ? t('statistics.limits.noHistoryTitle')
        : t('statistics.limits.noHistoryInRange')}
      description={historyEmpty ? t('statistics.limits.noHistory') : ''}
    />
  {:else}
    <dl class="limit-history__summary">
      <div>
        <dt>{t('statistics.limits.snapshots')}</dt>
        <dd>{formatInteger(historySummary.samples, locale)}</dd>
      </div>
      <div>
        <dt>{t('statistics.limits.connections')}</dt>
        <dd>{formatInteger(historySummary.targets, locale)}</dd>
      </div>
      <div>
        <dt>{t('statistics.limits.unavailableSamples')}</dt>
        <dd>
          {#if historySummary.failures.length}
            <button
              type="button"
              aria-expanded={showFailures}
              onclick={() => (showFailures = !showFailures)}
            >
              {t('statistics.limits.failureDetails', {
                count: formatInteger(historySummary.failures.length, locale),
              })}
            </button>
          {:else}
            {formatInteger(0, locale)}
          {/if}
        </dd>
      </div>
      <div>
        <dt>{t('statistics.limits.since')}</dt>
        <dd>{formatDateTime(historySummary.firstSample, locale)}</dd>
      </div>
    </dl>

    {#if showFailures}
      <ol class="limit-history__failures">
        {#each historySummary.failures as failure (failure)}
          <li>
            <time datetime={failure.sampledAt}
              >{formatDateTime(failure.sampledAt, locale)}</time
            >
            · {failure.connection} · {failure.account}
            {#if failure.error}<strong>{failure.error}</strong>{/if}
          </li>
        {/each}
      </ol>
    {/if}

    {#if seriesList.length === 0}
      <EmptyState
        density="compact"
        description={t('statistics.limits.noSuccessfulHistory')}
      />
    {:else}
      <div class="limit-history__traces">
        {#each seriesList as series (series.key)}
          {@const latest = series.points.at(-1)}
          {@const readings = latest.ambiguous
            ? series.points.filter(
                (point) => point.timestamp === latest.timestamp,
              )
            : [latest]}
          {@const latestUsage = readings
            .map((point) => formatPercent(point.usedPercent / 100, locale, 0))
            .join(' · ')}
          {@const segments = usageHistoryPolylineSegments(
            series.points,
            CHART_WIDTH,
            CHART_HEIGHT,
          )}
          {@const markers = usageHistoryPointCoordinates(
            series.points,
            CHART_WIDTH,
            CHART_HEIGHT,
          )}
          {@const slots = usageHistorySlots(
            series.points,
            96,
            CHART_WIDTH,
            CHART_HEIGHT,
          )}
          {@const activeKey =
            slots.find((slot) => slot.key === activeSlots[series.key])?.key ??
            slots.at(-1)?.key}
          <article class="limit-trace">
            <header>
              <div>
                <span class="limit-trace__provider">{series.displayName}</span>
                <span class="limit-trace__window">{series.label}</span>
              </div>
              <div class="limit-trace__meta">
                <Badge variant="neutral">{series.account}</Badge>
                <strong>{latestUsage}</strong>
              </div>
            </header>
            <div class="limit-trace__plot">
              <svg
                viewBox={`0 0 ${CHART_WIDTH} ${CHART_HEIGHT}`}
                preserveAspectRatio="none"
                role="img"
                aria-label={t('statistics.limits.traceAria', {
                  provider: series.displayName,
                  window: series.label,
                  usage: latestUsage,
                })}
              >
                {#each CHART_TICKS as tick (tick)}
                  <line
                    class="limit-trace__grid"
                    x1="0"
                    x2={CHART_WIDTH}
                    y1={CHART_HEIGHT - (tick / 100) * CHART_HEIGHT}
                    y2={CHART_HEIGHT - (tick / 100) * CHART_HEIGHT}
                  ></line>
                {/each}
                {#each segments as points, index (`${index}:${points}`)}
                  <polyline class="limit-trace__line" {points}></polyline>
                {/each}
                {#each markers as marker, index (`${marker.x}:${marker.y}:${index}`)}
                  <circle
                    class="limit-trace__point"
                    cx={marker.x}
                    cy={marker.y}
                    r="3"
                  ></circle>
                {/each}
              </svg>
              <div
                class="limit-trace__slots"
                role="group"
                aria-label={t('statistics.limits.pointsAria', {
                  provider: series.displayName,
                  window: series.label,
                })}
              >
                {#each slots as slot, position (slot.key)}
                  {@const point = series.points[slot.index]}
                  <button
                    type="button"
                    class="limit-trace__slot"
                    style:left={`${slot.left}%`}
                    style:width={`${slot.width}%`}
                    style:--at={`${slot.at}%`}
                    style:--y={`${slot.y}%`}
                    tabindex={slot.key === activeKey ? 0 : -1}
                    aria-label={t('statistics.limits.pointAria', {
                      time: formatDateTime(point.sampledAt, locale),
                      percent: Math.round(point.usedPercent),
                    })}
                    onfocus={() => (activeSlots[series.key] = slot.key)}
                    onkeydown={(event) =>
                      moveSlotFocus(event, position, slots.length)}
                    use:tooltip={() => ({
                      ...usageHistoryPointTooltip(
                        series.points,
                        slot.index,
                        locale,
                      ),
                      alignTo: '.limit-trace__dot',
                    })}><span class="limit-trace__dot"></span></button
                  >
                {/each}
              </div>
              <span class="limit-trace__axis limit-trace__axis--top">100%</span>
              <span class="limit-trace__axis limit-trace__axis--bottom">0%</span
              >
            </div>
            <footer>
              <span>{formatDateTime(series.points[0].sampledAt, locale)}</span>
              <span>{formatDateTime(latest.sampledAt, locale)}</span>
            </footer>
          </article>
        {/each}
      </div>

      {#if intervals.length === 0}
        <EmptyState
          density="compact"
          title={t('statistics.limits.waitingForComparison')}
          description={t('statistics.limits.waitingForComparisonDescription')}
        />
      {:else}
        <div class="limit-history__analysis">
          <section
            class="limit-intervals"
            aria-labelledby="limit-intervals-title"
          >
            <div class="limit-history__section-head">
              <div>
                <h4 id="limit-intervals-title">
                  {t('statistics.limits.largestChanges')}
                </h4>
                <p>
                  {t('statistics.limits.largestChangesNote')}
                </p>
              </div>
            </div>
            <div class="limit-intervals__list">
              {#each intervalRows as interval, index (interval.id)}
                {#if index === MAX_INTERVAL_ROWS}
                  <p>
                    {t('statistics.limits.outsideRanking', {
                      count: formatInteger(MAX_INTERVAL_ROWS, locale),
                    })}
                  </p>
                {/if}
                <button
                  type="button"
                  class:active={selectedInterval?.id === interval.id}
                  aria-pressed={selectedInterval?.id === interval.id}
                  onclick={() => {
                    selectedIntervalId = interval.id;
                    loadRunActivity();
                  }}
                  use:tooltip={() => ({
                    ...usageHistoryIntervalTooltip(interval, locale),
                    placement: 'right',
                  })}
                >
                  <span class="limit-intervals__identity">
                    <strong>{interval.displayName}</strong>
                    <span>{interval.label} · {interval.account}</span>
                  </span>
                  <span class="limit-intervals__outcome">
                    <Badge variant={intervalBadgeVariant(interval)}>
                      {intervalKindLabel(interval)}
                    </Badge>
                    <time>{formatDateTime(interval.to.sampledAt, locale)}</time>
                  </span>
                </button>
              {/each}
            </div>
          </section>

          <section
            class="limit-activity"
            aria-labelledby="limit-activity-title"
          >
            <div class="limit-history__section-head">
              <div>
                <h4 id="limit-activity-title">
                  {t('statistics.limits.vbotActivity')}
                </h4>
                {#if selectedInterval}
                  <p>
                    {selectedInterval.displayName} · {selectedInterval.account} ·
                    {selectedInterval.label}
                  </p>
                  <p>
                    {formatDateTime(selectedInterval.from.sampledAt, locale)}
                    →
                    {formatDateTime(selectedInterval.to.sampledAt, locale)}
                  </p>
                {/if}
              </div>
              {#if selectedInterval}
                <Badge variant={intervalBadgeVariant(selectedInterval)}>
                  {intervalKindLabel(selectedInterval)}
                </Badge>
              {/if}
            </div>

            <Banner variant="info">
              {t('statistics.limits.correlationNotice')}
            </Banner>

            {#if activityError}
              <Banner variant="error" aria-live="polite">
                <span>{activityError}</span>
                <Button variant="secondary" onClick={() => loadRunActivity()}
                  >{t('common.retry')}</Button
                >
              </Banner>
            {:else if activityLoading}
              <p class="limit-history__loading">
                {t('statistics.limits.activityLoading')}
              </p>
            {:else if activityReport}
              <dl class="limit-activity__summary">
                <div>
                  <dt>{t('statistics.limits.runs')}</dt>
                  <dd>
                    {formatInteger(
                      activityReport.total_runs ?? activityTotals.runs,
                      locale,
                    )}
                  </dd>
                </div>
                <div>
                  <dt>
                    {activityReport.truncated
                      ? t('statistics.limits.loadedTokens')
                      : t('statistics.limits.tokens')}
                  </dt>
                  <dd>{formatTokensExact(activityTotals.tokens, locale)}</dd>
                </div>
              </dl>

              {#if activityReport.truncated}
                <Banner variant="warn">
                  {t('statistics.limits.activityTruncated', {
                    count: formatInteger(activityTotals.runs, locale),
                    total: formatInteger(activityReport.total_runs, locale),
                  })}
                </Banner>
              {/if}

              {#if activityRuns.length === 0}
                <EmptyState
                  density="compact"
                  description={t('statistics.limits.noRunsInInterval')}
                />
              {:else}
                <ol class="limit-runs">
                  {#each shownRuns as run (run)}
                    <li>
                      <div class="limit-run__head">
                        <div>
                          <strong><AgentName agentId={run.agent_id} /></strong>
                          <span use:tooltip={sessionTooltip(run)}
                            >{run.session_title ?? run.session_id}</span
                          >
                        </div>
                        <Badge
                          variant={run.status === 'cancelled'
                            ? 'warn'
                            : runStatusVariant(run.status)}
                        >
                          {runStatusLabel(run.status)}
                        </Badge>
                      </div>
                      <div class="limit-run__meta">
                        <span>{formatDateTime(run.started_at, locale)}</span>
                        <span>{formatDurationMs(run.duration_ms)}</span>
                        <span>
                          {t('statistics.limits.toolCalls', {
                            count: formatInteger(run.tool_calls, locale),
                          })}
                        </span>
                      </div>
                      <div class="limit-run__models">
                        {#each run.models as model (model)}
                          <span
                            class="limit-run__model"
                            use:tooltip={{
                              text: model,
                              whenTruncated: true,
                            }}><ModelId id={model} /></span
                          >
                        {/each}
                      </div>
                      <div class="limit-run__tokens">
                        <span>
                          {t('statistics.tokens.count', {
                            count: formatTokensExact(runTokens(run), locale),
                          })}
                        </span>
                      </div>
                    </li>
                  {/each}
                </ol>
                {#if activityRuns.length > RUN_PREVIEW_COUNT}
                  <Button
                    variant="tertiary"
                    class="limit-runs__toggle"
                    aria-expanded={showAllRuns}
                    onClick={() => (showAllRuns = !showAllRuns)}
                  >
                    {showAllRuns
                      ? t('statistics.limits.showFewerRuns')
                      : activityReport.truncated
                        ? t('statistics.limits.showLoadedRuns', {
                            count: formatInteger(activityRuns.length, locale),
                          })
                        : t('statistics.limits.showAllRuns', {
                            count: formatInteger(activityRuns.length, locale),
                          })}
                  </Button>
                {/if}
              {/if}
            {/if}
          </section>
        </div>
      {/if}
    {/if}
  {/if}

  <!-- Deleting the history is rare and destructive: a quiet action at the
       end, confirmed in a dialog. -->
  <div class="limit-history__footer">
    <Button
      variant="tertiary"
      class="limit-history__delete"
      disabled={historyReport === null || historyEmpty}
      disabledReason={historyEmpty
        ? t('statistics.limits.noHistoryToDelete')
        : ''}
      onClick={() => (clearConfirmOpen = true)}
    >
      {t('statistics.limits.deleteHistory')}
    </Button>
  </div>
</section>

{#if clearConfirmOpen}
  <ConfirmDialog
    title={t('statistics.limits.deleteHistoryTitle')}
    body={t('statistics.limits.deleteHistoryBody')}
    confirmLabel={t('statistics.limits.deleteHistoryConfirm')}
    busy={clearing}
    error={clearError}
    onConfirm={clearHistory}
    onCancel={() => {
      clearConfirmOpen = false;
      clearError = '';
    }}
  />
{/if}
