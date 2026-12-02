<script>
  // The Overview's timeline: one lane per Automation from a day ago to a day
  // ahead, its Runs as status-coloured dots left of now and its planned fires
  // as rings right of it. A dot opens its Run's Session. Running Runs are
  // keyboard stops here; the list below links finished Runs.
  import { formatAgentAddress } from '$lib/agentAddress.js';
  import { t } from '$lib/i18n.js';
  import {
    formatDurationMs,
    runStatusLabel,
    runStatusVariant,
  } from '$lib/statisticsView.js';
  import { tooltip } from '$lib/tooltip.js';
  import { compactTimestamp } from './presentation.js';
  import {
    TIMELINE_SPAN_MS,
    timelineLanes,
    timelineTicks,
  } from './dashboard.js';

  let { timeline, jobsById, now, timezone, onSelect, onOpenSession } = $props();

  const since = $derived(now - TIMELINE_SPAN_MS);
  const until = $derived(now + TIMELINE_SPAN_MS);
  const lanes = $derived(timelineLanes(timeline, jobsById, since, until));
  const ticks = $derived(timelineTicks(since, until, timezone));

  function runCard(job, run) {
    return {
      title: job.name,
      rows: [
        { label: t('cron.card.status'), value: runStatusLabel(run.status) },
        {
          label: t('cron.runs.started'),
          value: compactTimestamp(run.started_at, timezone, new Date(now)),
        },
        ...(run.duration_ms == null
          ? []
          : [
              {
                label: t('cron.dashboard.duration'),
                value: formatDurationMs(run.duration_ms),
              },
            ]),
      ],
    };
  }

  function fireCard(job, fire) {
    return {
      title: job.name,
      text: fire.more ? t('cron.dashboard.plannedMore') : '',
      rows: [
        {
          label: t('cron.dashboard.planned'),
          value: compactTimestamp(fire.fire_at, timezone, new Date(now)),
        },
      ],
    };
  }
</script>

<div class="cron-timeline">
  {#if lanes.length}
    <div class="axis" aria-hidden="true">
      <span class="axis-label"></span>
      <span class="axis-track">
        {#each ticks as tick (tick.at)}
          <!-- A label next to now would collide with the now label. -->
          {#if Math.abs(tick.left - 50) >= 11}
            <span
              class="tick"
              class:midnight={tick.midnight}
              style:left="{tick.left}%">{tick.label}</span
            >
          {/if}
        {/each}
        <span class="tick now-label" style:left="50%"
          >{t('cron.dashboard.now')}</span
        >
      </span>
    </div>
    <ul class="lanes">
      {#each lanes as lane (lane.job.id)}
        <li class="lane">
          <button
            type="button"
            class="lane-name"
            onclick={() => onSelect(lane.job)}>{lane.job.name}</button
          >
          <span class="track">
            {#each ticks as tick (tick.at)}
              <span
                class="grid"
                class:midnight={tick.midnight}
                style:left="{tick.left}%"
                aria-hidden="true"
              ></span>
            {/each}
            <span class="now" aria-hidden="true"></span>
            {#each lane.fires as fire (fire.fire_at)}
              <span
                class="mark fire"
                style:left="{fire.left}%"
                role="img"
                aria-label={t('cron.dashboard.plannedAt', {
                  time: compactTimestamp(fire.fire_at, timezone, new Date(now)),
                })}
                use:tooltip={() => fireCard(lane.job, fire)}
              ></span>
            {/each}
            {#each lane.runs as run (run.run_key)}
              <button
                type="button"
                tabindex={run.status === 'running' ? 0 : -1}
                class="mark run run--{runStatusVariant(run.status)}"
                class:at-start={run.left === 0}
                style:left="{run.left}%"
                aria-label={t('cron.dashboard.runAt', {
                  status: runStatusLabel(run.status),
                  time: compactTimestamp(
                    run.started_at,
                    timezone,
                    new Date(now),
                  ),
                })}
                use:tooltip={() => runCard(lane.job, run)}
                onclick={() =>
                  onOpenSession(
                    formatAgentAddress(run.agent_id, run.project_id),
                    run.session_id,
                  )}
              ></button>
            {/each}
          </span>
        </li>
      {/each}
    </ul>
  {:else}
    <p class="empty">{t('cron.dashboard.timelineEmpty')}</p>
  {/if}
</div>

<style>
  .cron-timeline {
    --lane-label: minmax(8em, 13em);
    container-type: inline-size;
  }
  .axis,
  .lane {
    display: grid;
    grid-template-columns: var(--lane-label) minmax(0, 1fr);
    gap: 12px;
    align-items: center;
  }
  .axis {
    height: 22px;
  }
  .axis-track,
  .track {
    position: relative;
    height: 100%;
  }
  .tick {
    position: absolute;
    top: 2px;
    color: var(--text-lo);
    font-size: var(--fs-label-sm, 11px);
    font-variant-numeric: tabular-nums;
    transform: translateX(-50%);
    white-space: nowrap;
  }
  .tick.midnight {
    color: var(--text-med);
  }
  .now-label {
    color: var(--accent);
    font-weight: 600;
  }
  .lanes {
    margin: 0;
    padding: 0;
    list-style: none;
  }
  .lane {
    min-height: 30px;
    border-top: 1px solid var(--border);
  }
  .lane:last-child {
    border-bottom: 1px solid var(--border);
  }
  .track {
    display: grid;
    align-self: stretch;
    align-content: center;
    gap: 6px;
    height: auto;
    padding-block: 5px;
  }
  .lane-name {
    overflow: hidden;
    padding: 4px;
    color: var(--text-hi);
    font: inherit;
    font-size: var(--fs-body-sm);
    text-align: left;
    text-overflow: ellipsis;
    white-space: nowrap;
    cursor: pointer;
    background: transparent;
    border: 0;
    border-radius: var(--r-sm);
  }
  .lane-name:hover,
  .lane-name:focus-visible {
    background: var(--surface-2);
  }
  .grid,
  .now {
    position: absolute;
    top: 0;
    bottom: 0;
    width: 1px;
    background: var(--border);
  }
  .grid.midnight {
    background: var(--surface-3);
  }
  .now {
    left: 50%;
    width: 2px;
    background: var(--accent);
    opacity: 0.7;
  }
  .mark {
    position: absolute;
    top: 50%;
    width: 10px;
    height: 10px;
    padding: 0;
    border-radius: 50%;
    transform: translate(-50%, -50%);
  }
  .fire {
    border: 1.5px solid var(--text-lo);
    background: var(--bg);
  }
  .run {
    border: 0;
    cursor: pointer;
    background: var(--text-lo);
  }
  /* Several ongoing Runs can predate the window. Stack their buttons so
     each Session stays reachable at the left edge. */
  .run.at-start {
    position: relative;
    top: auto;
    justify-self: start;
    transform: translateX(-50%);
  }
  .run:hover,
  .run:focus-visible {
    z-index: 1;
    outline: 2px solid var(--text-hi);
    outline-offset: 1px;
  }
  .run--success {
    background: var(--green);
  }
  .run--error {
    background: var(--red);
  }
  .run--warn {
    background: var(--amber);
  }
  .run--info {
    background: var(--blue);
    box-shadow: 0 0 0 3px color-mix(in srgb, var(--blue) 30%, transparent);
  }
  .empty {
    margin: 10px 4px;
    color: var(--text-med);
    font-size: var(--fs-label-md);
  }
  @container (max-width: 520px) {
    .axis,
    .lane {
      grid-template-columns: minmax(0, 1fr);
      gap: 0;
    }
    .axis-label {
      display: none;
    }
    .lane {
      height: auto;
      padding: 4px 0;
    }
    .track {
      min-height: 22px;
    }
  }
</style>
