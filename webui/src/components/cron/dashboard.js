// Pure presentation of the Automations Overview: headline numbers, the
// timeline lanes and the day groups of upcoming fires and finished Runs.
import { t } from '$lib/i18n.js';
import {
  formatCost,
  formatCostExact,
  formatDurationMs,
  formatInteger,
  formatPercent,
} from '$lib/statisticsView.js';
import { localDateKey } from './presentation.js';

const HOUR_MS = 3600000;
// The timeline shows this far back and ahead of now.
export const TIMELINE_SPAN_MS = 24 * HOUR_MS;

export function problemCount(counts) {
  return (counts?.failed ?? 0) + (counts?.interrupted ?? 0);
}

// The headline tiles. `cost` is the week's Automation cost in USD, null when
// unknown and undefined while it loads.
export function overviewTiles(summary, cost, locale) {
  const day = summary?.day ?? {};
  const week = summary?.week ?? {};
  const decided = (week.completed ?? 0) + problemCount(week);
  const running = summary?.running ?? 0;
  const tiles = [
    {
      id: 'runs',
      label: t('cron.dashboard.tile.runs'),
      value: formatInteger(day.runs ?? 0, locale),
      detail: t('cron.dashboard.tile.runsWeek', {
        count: formatInteger(week.runs ?? 0, locale),
      }),
    },
    {
      id: 'failed',
      label: t('cron.dashboard.tile.failed'),
      value: formatInteger(problemCount(week), locale),
      detail: t('cron.dashboard.tile.failedDay', {
        count: formatInteger(problemCount(day), locale),
      }),
      tone: problemCount(week) > 0 ? 'danger' : '',
    },
    {
      id: 'success',
      label: t('cron.dashboard.tile.success'),
      value: formatPercent(
        decided ? (week.completed ?? 0) / decided : null,
        locale,
      ),
      detail: decided
        ? t('cron.dashboard.tile.successDetail', {
            completed: formatInteger(week.completed ?? 0, locale),
            count: formatInteger(decided, locale),
          })
        : t('cron.dashboard.tile.noFinished'),
    },
    {
      id: 'duration',
      label: t('cron.dashboard.tile.duration'),
      value: formatDurationMs(week.avg_duration_ms),
      detail: t('cron.dashboard.tile.durationDetail'),
    },
    {
      id: 'cost',
      label: t('cron.dashboard.tile.cost'),
      value: cost === undefined ? '…' : formatCost(cost, locale),
      valueTooltip:
        cost === undefined || cost === null
          ? ''
          : formatCostExact(cost, locale),
      detail:
        cost === null
          ? t('cron.dashboard.tile.costUnknown')
          : t('cron.dashboard.tile.costDetail'),
    },
    {
      id: 'running',
      label: t('cron.dashboard.tile.running'),
      value: formatInteger(running, locale),
      detail:
        running > 0
          ? t('cron.dashboard.tile.runningDetail')
          : t('cron.dashboard.tile.idle'),
      tone: running > 0 ? 'running' : '',
    },
  ];
  // Statistics can supply a cost even if the Overview request failed.
  return summary
    ? tiles
    : tiles.map((tile) =>
        tile.id === 'cost'
          ? tile
          : { id: tile.id, label: tile.label, value: '—', detail: '' },
      );
}

// The position of `instant` on a timeline from `since` to `until`, in
// percent. A still-running Run that started before the window sits at its
// left edge; other out-of-window events have no position.
export function timelinePosition(instant, since, until, running = false) {
  const at = Date.parse(instant);
  if (!Number.isFinite(at) || at > until) return null;
  if (at < since) return running ? 0 : null;
  return ((at - since) / (until - since)) * 100;
}

// One lane per current Automation with a Run or a fire in the window, by
// name.
export function timelineLanes(timeline, jobsById, since, until) {
  const lanes = Object.create(null);
  function lane(jobId) {
    if (!Object.hasOwn(jobsById, jobId)) return null;
    const job = jobsById[jobId];
    lanes[jobId] ??= { job, runs: [], fires: [] };
    return lanes[jobId];
  }
  for (const run of timeline?.runs ?? []) {
    const left = timelinePosition(
      run.started_at,
      since,
      until,
      run.status === 'running',
    );
    if (left === null) continue;
    lane(run.schedule_id)?.runs.push({ ...run, left });
  }
  for (const fire of timeline?.fires ?? []) {
    const left = timelinePosition(fire.fire_at, since, until);
    if (left === null) continue;
    lane(fire.job_id)?.fires.push({ ...fire, left });
  }
  return Object.values(lanes).sort((a, b) =>
    a.job.name.localeCompare(b.job.name),
  );
}

// Axis ticks at local 00:00, 06:00, 12:00 and 18:00 inside the window.
export function timelineTicks(since, until, timezone) {
  const zone = timezone || 'UTC';
  let format;
  try {
    format = new Intl.DateTimeFormat('en-GB', {
      timeZone: zone,
      hour: '2-digit',
      minute: '2-digit',
      hourCycle: 'h23',
    });
  } catch {
    return [];
  }
  const step = HOUR_MS / 4;
  const ticks = [];
  for (let at = Math.ceil(since / step) * step; at <= until; at += step) {
    const [hour, minute] = format.format(at).split(':').map(Number);
    if (minute !== 0 || hour % 6 !== 0) continue;
    ticks.push({
      at,
      left: ((at - since) / (until - since)) * 100,
      label: `${String(hour).padStart(2, '0')}:00`,
      midnight: hour === 0,
    });
  }
  return ticks;
}

// Upcoming fires grouped by local date; each item is one Automation's first
// fire of that day with the day's count.
export function upcomingDays(days, jobsById) {
  const groups = {};
  for (const day of days ?? []) {
    if (!Object.hasOwn(jobsById, day.job_id)) continue;
    const job = jobsById[day.job_id];
    groups[day.date] ??= { date: day.date, items: [] };
    groups[day.date].items.push({ ...day, job });
  }
  return Object.values(groups)
    .sort((a, b) => a.date.localeCompare(b.date))
    .map((group) => ({
      ...group,
      items: group.items.sort(
        (a, b) =>
          Date.parse(a.first_fire_at) - Date.parse(b.first_fire_at) ||
          a.job.name.localeCompare(b.job.name),
      ),
    }));
}

// Keep first-seen day order and Run order within each day. Even ordered UTC
// starts can revisit a local date when the clock rolls back over midnight.
export function runsByDay(runs, timezone) {
  const groups = new Map();
  for (const run of runs) {
    const date = localDateKey(run.started_at, timezone);
    if (!groups.has(date)) groups.set(date, { date, runs: [] });
    groups.get(date).runs.push(run);
  }
  return [...groups.values()];
}

// The Automation cost of a Statistics `runs` section, null when unknown.
export function automationCost(section) {
  const row = section?.by_origin?.find((item) => item.origin === 'automation');
  if (!row) return 0;
  return row.cost_usd ?? null;
}

// The start of the hour a week before `now`, the Statistics window bound.
export function weekAgoHour(now) {
  return new Date(Math.floor((now - 7 * 24 * HOUR_MS) / HOUR_MS) * HOUR_MS);
}
