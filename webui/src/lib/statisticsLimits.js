// Pure helpers of the Statistics Limits tab: live Subscription usage windows
// (provider.usage) and their hourly history (provider.usage_history), with the
// vBot Runs that overlap a history interval (statistics.run_activity). The
// local Statistics report sections live in statisticsView.js.

import { t } from './i18n.js';
import {
  formatCost,
  formatCreditBalance,
  formatDateTime,
  formatInteger,
} from './statisticsView/formatting.js';
import { formatAbsoluteTime, formatMoment } from './timeText.js';

export const USAGE_HISTORY_RANGES = Object.freeze(['24h', '7d', '30d', 'all']);

// Percent-used thresholds at which a provider usage window turns warn / critical.
const USAGE_SEVERITY_THRESHOLDS = Object.freeze({
  warn: 75,
  critical: 90,
});

const EM_DASH = '—';
const MINUTE_MS = 60_000;
const HOUR_MS = 60 * MINUTE_MS;
const DAY_MS = 24 * HOUR_MS;
const USAGE_HISTORY_GAP_MS = 90 * MINUTE_MS;

function toFiniteNumber(value) {
  return typeof value === 'number' && Number.isFinite(value) ? value : 0;
}

// Clamp a provider usage percentage to [0, 100] so a bar width and severity can
// never run off the track even if a provider over-reports.
export function clampUsagePercent(value) {
  return Math.max(0, Math.min(100, toFiniteNumber(value)));
}

// Map a usage percentage to a severity bucket for the bar color.
export function usageSeverity(percent) {
  const value = clampUsagePercent(percent);
  if (value >= USAGE_SEVERITY_THRESHOLDS.critical) {
    return 'critical';
  }
  if (value >= USAGE_SEVERITY_THRESHOLDS.warn) {
    return 'warn';
  }
  return 'ok';
}

function providerUsageTargetKey(snapshot) {
  const connection =
    typeof snapshot?.connection === 'string' ? snapshot.connection : '';
  const account =
    typeof snapshot?.account === 'string' && snapshot.account
      ? snapshot.account
      : 'default';
  return `${connection}::${account}`;
}

// Generic time windows can have different upstream labels for the same
// duration. Named quotas such as "Week (Opus)" keep their own column.
function comparisonPeriod({ label, window_seconds: seconds }) {
  if (label === 'Month') return { id: label, order: 31 * DAY_MS };
  const duration = /^(\d+(?:\.\d+)?)([hm])$/.exec(label);
  let fromLabel;
  if (label === 'Week') fromLabel = 7 * DAY_MS;
  else if (label === 'Day') fromLabel = DAY_MS;
  else if (duration)
    fromLabel =
      Number(duration[1]) * (duration[2] === 'h' ? HOUR_MS : MINUTE_MS);
  else return { id: label, order: Infinity };

  const order = seconds > 0 ? seconds * 1000 : fromLabel;
  if (order === 7 * DAY_MS) return { id: 'Week', order };
  if (order === DAY_MS) return { id: 'Day', order };
  const id =
    order % HOUR_MS === 0 ? `${order / HOUR_MS}h` : `${order / MINUTE_MS}m`;
  return { id, order };
}

export function usageComparison(providers, locale) {
  const periods = new Map();
  const rows = [];
  const balances = [];
  for (const snapshot of providers) {
    const credits = usageCreditsText(snapshot.credits, locale);
    const byPeriod = new Map();
    for (const window of snapshot.windows ?? []) {
      const period = comparisonPeriod(window);
      periods.set(period.id, period);
      if (!byPeriod.has(period.id)) byPeriod.set(period.id, []);
      byPeriod.get(period.id).push(window);
    }
    const row = {
      key: providerUsageTargetKey(snapshot),
      snapshot,
      byPeriod,
      credits,
    };
    if (byPeriod.size) rows.push(row);
    else if (credits) balances.push(row);
  }
  return {
    periods: [...periods.values()].sort(
      (a, b) => a.order - b.order || a.id.localeCompare(b.id, locale),
    ),
    rows,
    balances,
  };
}

export function usageHistorySince(range, now = Date.now()) {
  if (range === 'all') {
    return null;
  }
  const duration =
    range === '24h' ? DAY_MS : range === '30d' ? 30 * DAY_MS : 7 * DAY_MS;
  const timestamp = Number.isFinite(now) ? now : Date.now();
  return new Date(timestamp - duration).toISOString();
}

function historyWindowLabel(window) {
  const label = window.label;
  if (window.role === 'primary')
    return t('statistics.limits.primaryWindow', { label });
  if (window.role === 'secondary')
    return t('statistics.limits.secondaryWindow', { label });
  return label;
}

export function buildUsageHistorySeries(samples) {
  const byKey = new Map();
  for (const sample of Array.isArray(samples) ? samples : []) {
    const sampledAt = parseIso(sample?.sampled_at);
    if (sampledAt === null || !Array.isArray(sample?.providers)) {
      continue;
    }
    for (const snapshot of sample.providers) {
      const targetKey = providerUsageTargetKey(snapshot);
      if (!targetKey.startsWith('::') && Array.isArray(snapshot?.windows)) {
        for (const window of snapshot.windows) {
          if (
            typeof window?.label !== 'string' ||
            !Number.isFinite(window?.used_percent)
          ) {
            continue;
          }
          const duration = Number.isFinite(window.window_seconds)
            ? window.window_seconds
            : null;
          const key = JSON.stringify([
            targetKey,
            window.label,
            duration,
            window.role,
          ]);
          let series = byKey.get(key);
          if (!series) {
            series = {
              key,
              targetKey,
              connection: snapshot.connection,
              account: snapshot.account || 'default',
              plan: snapshot.plan ?? null,
              label: historyWindowLabel(window),
              windowSeconds: duration,
              points: [],
            };
            byKey.set(key, series);
          }
          series.plan = snapshot.plan ?? series.plan;
          series.points.push({
            displayName: snapshot.display_name || snapshot.connection,
            sampledAt: sample.sampled_at,
            timestamp: sampledAt.getTime(),
            usedPercent: clampUsagePercent(window.used_percent),
            resetAt:
              typeof window.reset_at === 'string' ? window.reset_at : null,
          });
        }
      }
    }
  }
  return [...byKey.values()]
    .map((series) => {
      series.points.sort((left, right) => left.timestamp - right.timestamp);
      // Once windows collide, even a later single value could be either
      // window. Keep all points in this range without comparing any of them.
      if (
        series.points.some(
          (point, index, points) =>
            point.timestamp === points[index - 1]?.timestamp,
        )
      ) {
        for (const point of series.points) point.ambiguous = true;
      }
      return { ...series, displayName: series.points.at(-1).displayName };
    })
    .sort(
      (left, right) =>
        left.displayName.localeCompare(right.displayName) ||
        left.account.localeCompare(right.account) ||
        left.label.localeCompare(right.label),
    );
}

// How one snapshot relates to the one before it in the same series: a gap
// (no snapshot for too long), a reset (the window restarted or the reported
// reset time moved, so the values are not comparable), or a comparable change.
function usageHistoryStepKind(previous, current) {
  if (previous.ambiguous || current.ambiguous) return 'ambiguous';
  if (current.timestamp - previous.timestamp > USAGE_HISTORY_GAP_MS) {
    return 'gap';
  }
  const resetChanged =
    previous.resetAt !== current.resetAt &&
    (previous.resetAt !== null || current.resetAt !== null);
  return resetChanged || current.usedPercent < previous.usedPercent
    ? 'reset'
    : 'change';
}

export function usageHistoryIntervals(seriesList) {
  const intervals = [];
  for (const series of Array.isArray(seriesList) ? seriesList : []) {
    const points = Array.isArray(series?.points) ? series.points : [];
    for (let index = 1; index < points.length; index += 1) {
      const previous = points[index - 1];
      const current = points[index];
      const elapsedMs = current.timestamp - previous.timestamp;
      if (elapsedMs <= 0) {
        continue;
      }
      const kind = usageHistoryStepKind(previous, current);
      if (kind === 'ambiguous') continue;
      intervals.push({
        id: `${series.key}::${current.sampledAt}`,
        kind,
        seriesKey: series.key,
        connection: series.connection,
        account: series.account,
        displayName: current.displayName,
        label: series.label,
        from: previous,
        to: current,
        elapsedMs,
        delta:
          kind === 'change' ? current.usedPercent - previous.usedPercent : null,
      });
    }
  }
  return intervals.sort((left, right) => {
    const leftChange = left.kind === 'change' ? Math.max(0, left.delta) : -1;
    const rightChange = right.kind === 'change' ? Math.max(0, right.delta) : -1;
    return (
      rightChange - leftChange ||
      right.to.timestamp - left.to.timestamp ||
      left.id.localeCompare(right.id)
    );
  });
}

export function usageHistoryPolylineSegments(
  points,
  width = 720,
  height = 160,
) {
  const safePoints = Array.isArray(points) ? points : [];
  if (safePoints.length === 0) {
    return [];
  }
  const coordinates = usageHistoryPointCoordinates(safePoints, width, height);
  const segments = [];
  let current = [coordinates[0]];
  for (let index = 1; index < safePoints.length; index += 1) {
    if (
      usageHistoryStepKind(safePoints[index - 1], safePoints[index]) !==
      'change'
    ) {
      segments.push(current);
      current = [];
    }
    current.push(coordinates[index]);
  }
  segments.push(current);
  return segments.map((segment) =>
    segment.map(({ x, y }) => `${x.toFixed(2)},${y.toFixed(2)}`).join(' '),
  );
}

export function usageHistoryPointCoordinates(
  points,
  width = 720,
  height = 160,
) {
  const safePoints = Array.isArray(points) ? points : [];
  if (safePoints.length === 0) {
    return [];
  }
  const firstTimestamp = safePoints[0].timestamp;
  const lastTimestamp = safePoints.at(-1).timestamp;
  const span = Math.max(1, lastTimestamp - firstTimestamp);
  return safePoints.map((point) => ({
    x: ((point.timestamp - firstTimestamp) / span) * width,
    y: height - (clampUsagePercent(point.usedPercent) / 100) * height,
  }));
}

export function usageHistorySummary(samples) {
  const safeSamples = Array.isArray(samples) ? samples : [];
  const targets = new Set();
  const failures = [];
  for (const sample of safeSamples) {
    for (const snapshot of Array.isArray(sample?.providers)
      ? sample.providers
      : []) {
      targets.add(providerUsageTargetKey(snapshot));
      if (
        snapshot?.error ||
        snapshot?.warning ||
        (!snapshot?.credits?.enabled &&
          !Number.isFinite(snapshot?.credits?.balance) &&
          (!Array.isArray(snapshot?.windows) || snapshot.windows.length === 0))
      ) {
        failures.push({
          sampledAt: sample.sampled_at,
          connection: snapshot?.connection,
          account: snapshot?.account || 'default',
          error: snapshot?.error || snapshot?.warning,
        });
      }
    }
  }
  return {
    samples: safeSamples.length,
    targets: targets.size,
    failures: failures.reverse(),
    firstSample: safeSamples[0]?.sampled_at ?? null,
    lastSample: safeSamples.at(-1)?.sampled_at ?? null,
  };
}

/** A Run's input and output tokens, reported and estimated alike. */
export function runTokens(run) {
  return (
    toFiniteNumber(run?.measured_input_tokens) +
    toFiniteNumber(run?.measured_output_tokens) +
    toFiniteNumber(run?.estimated_input_tokens) +
    toFiniteNumber(run?.estimated_output_tokens)
  );
}

export function runActivityTotals(runs) {
  const totals = { runs: 0, tokens: 0 };
  for (const run of Array.isArray(runs) ? runs : []) {
    totals.runs += 1;
    totals.tokens += runTokens(run);
  }
  return totals;
}

export function formatUsageDelta(value, locale = 'en') {
  if (!Number.isFinite(value)) {
    return EM_DASH;
  }
  const sign = value > 0 ? '+' : '';
  return `${sign}${new Intl.NumberFormat(locale, {
    maximumFractionDigits: 1,
  }).format(value)} pp`;
}

// A Provider amount in its unit: USD as money with cents, any other unit
// (requests, interactions) as a whole number.
export function formatUsageAmount(value, unit, locale = 'en') {
  return unit === 'USD'
    ? formatCost(value, locale)
    : formatInteger(value, locale);
}

// The unit line under a usage window, or null when the window has no units.
// Money amounts carry their currency, so they need no unit word.
export function usageWindowUnitsText(window, locale = 'en') {
  if (window?.unlimited) {
    return t('statistics.limits.unlimited');
  }
  const unit = window?.unit ?? null;
  const money = unit === 'USD';
  const amount = (value) => formatUsageAmount(value, unit, locale);
  const unitLabel = unit ?? t('statistics.limits.units');
  if (window?.remaining_units != null && window?.total_units != null) {
    const remaining = amount(window.remaining_units);
    const total = amount(window.total_units);
    return money
      ? t('statistics.limits.remainingAmount', { remaining, total })
      : t('statistics.limits.remainingUnits', {
          remaining,
          total,
          unit: unitLabel,
        });
  }
  if (window?.used_units != null) {
    const used = amount(window.used_units);
    return money
      ? t('statistics.limits.usedAmount', { used })
      : t('statistics.limits.usedUnits', { used, unit: unitLabel });
  }
  if (window?.remaining_units != null) {
    const remaining = amount(window.remaining_units);
    return money
      ? t('statistics.limits.remainingOnlyAmount', { remaining })
      : t('statistics.limits.remainingOnlyUnits', {
          remaining,
          unit: unitLabel,
        });
  }
  if (window?.total_units != null) {
    const total = amount(window.total_units);
    return money
      ? t('statistics.limits.totalAmount', { total })
      : t('statistics.limits.totalUnits', { total, unit: unitLabel });
  }
  return null;
}

// Availability and the last reported balance are independent measurements.
export function usageCreditsText(credits, locale = 'en') {
  if (!Number.isFinite(credits?.balance)) {
    return credits?.enabled ? t('statistics.limits.creditsAvailable') : null;
  }
  const label = credits.unit
    ? t('statistics.limits.balance', {
        balance: formatUsageAmount(credits.balance, credits.unit, locale),
      })
    : t('statistics.limits.credits', {
        balance: formatCreditBalance(credits.balance, locale),
      });
  return !credits.enabled && credits.balance > 0
    ? t('statistics.limits.disabledBalance', { label })
    : label;
}

// Build a relative ("3h 12m") + absolute reset-time model for a usage window.
// `now` is injectable so the relative part is deterministic in tests. Returns
// null for a missing / unparseable timestamp so the component can omit it.
export function formatResetAt(isoString, locale = 'en', now = Date.now()) {
  const date = parseIso(isoString);
  if (date === null) {
    return null;
  }
  const deltaMs = date.getTime() - now;
  return {
    absolute: formatDateTime(isoString, locale),
    relative: deltaMs > 0 ? formatRelativeDuration(deltaMs) : null,
    isPast: deltaMs <= 0,
  };
}

// Compact "2d 4h" / "3h 12m" / "45m" / "<1m" duration for a future instant.
// Shows at most the two largest non-zero units.
function formatRelativeDuration(milliseconds) {
  if (!Number.isFinite(milliseconds) || milliseconds <= 0) {
    return null;
  }
  if (milliseconds < MINUTE_MS) {
    return '<1m';
  }
  const days = Math.floor(milliseconds / DAY_MS);
  const hours = Math.floor((milliseconds % DAY_MS) / HOUR_MS);
  const minutes = Math.floor((milliseconds % HOUR_MS) / MINUTE_MS);
  if (days > 0) {
    return hours > 0 ? `${days}d ${hours}h` : `${days}d`;
  }
  if (hours > 0) {
    return minutes > 0 ? `${hours}h ${minutes}m` : `${hours}h`;
  }
  return `${minutes}m`;
}

function parseIso(isoString) {
  if (typeof isoString !== 'string' || isoString.length === 0) {
    return null;
  }
  const date = new Date(isoString);
  return Number.isNaN(date.getTime()) ? null : date;
}

const USED_PERCENT_FORMAT = { maximumFractionDigits: 1 };

function formatUsedPercent(value, locale) {
  return `${new Intl.NumberFormat(locale, USED_PERCENT_FORMAT).format(
    clampUsagePercent(value),
  )}%`;
}

// Evenly spaced point indices, always keeping the first and the last.
function sampledIndices(length, maxCount) {
  if (length <= maxCount) {
    return Array.from({ length }, (_, index) => index);
  }
  const indices = new Set();
  for (let step = 0; step < maxCount; step += 1) {
    indices.add(Math.round((step * (length - 1)) / (maxCount - 1)));
  }
  return [...indices].sort((left, right) => left - right);
}

/**
 * Hover and focus slots over a usage-history trace: each covers the span
 * nearest to one point (at most `maxSlots` evenly chosen points), in percent
 * of the plot, with the point's own position inside the slot.
 */
export function usageHistorySlots(
  points,
  maxSlots = 96,
  width = 720,
  height = 160,
) {
  const safePoints = Array.isArray(points) ? points : [];
  if (safePoints.length === 0) {
    return [];
  }
  const coordinates = usageHistoryPointCoordinates(safePoints, width, height);
  const indices = sampledIndices(safePoints.length, Math.max(2, maxSlots));
  const occurrences = new Map();
  return indices.map((index, position) => {
    // Ambiguous windows can have several readings at the same instant,
    // including exact duplicates. An index in the rolling range is unstable.
    const point = safePoints[index];
    const reading = JSON.stringify([
      point.sampledAt,
      point.usedPercent,
      point.resetAt,
    ]);
    const occurrence = occurrences.get(reading) ?? 0;
    occurrences.set(reading, occurrence + 1);
    const x = coordinates[index].x;
    const start =
      position === 0 ? 0 : (coordinates[indices[position - 1]].x + x) / 2;
    const end =
      position === indices.length - 1
        ? width
        : (coordinates[indices[position + 1]].x + x) / 2;
    const span = Math.max(0, end - start);
    return {
      key: `${reading}:${occurrence}`,
      index,
      left: (start / width) * 100,
      width: (span / width) * 100,
      at: span > 0 ? ((x - start) / span) * 100 : 50,
      y: (coordinates[index].y / height) * 100,
    };
  });
}

function usageStepRow(previous, current, locale) {
  const kind = usageHistoryStepKind(previous, current);
  const values = `${formatUsedPercent(previous.usedPercent, locale)} → ${formatUsedPercent(current.usedPercent, locale)}`;
  const label = t('statistics.limits.sincePrevious');
  if (kind === 'gap') {
    return {
      label,
      value: t('statistics.limits.gapDetail', {
        duration: formatRelativeDuration(
          current.timestamp - previous.timestamp,
        ),
      }),
      tone: 'muted',
    };
  }
  if (kind === 'reset') {
    return { label, value: t('statistics.limits.resetDetail', { values }) };
  }
  return {
    label,
    value: `${formatUsageDelta(current.usedPercent - previous.usedPercent, locale)} (${values})`,
  };
}

/** One snapshot of a usage-history trace. */
export function usageHistoryPointTooltip(
  points,
  index,
  locale = 'en',
  nowMs = Date.now(),
) {
  const point = points?.[index];
  if (!point) {
    return '';
  }
  const rows = [
    {
      label: t('statistics.limits.used'),
      value: formatUsedPercent(point.usedPercent, locale),
    },
  ];
  if (index > 0 && !point.ambiguous && !points[index - 1].ambiguous) {
    rows.push(usageStepRow(points[index - 1], point, locale));
  }
  if (point.resetAt) {
    rows.push({
      label: t('statistics.limits.resets'),
      value: formatMoment(point.resetAt, { nowMs }),
    });
  }
  return { title: formatMoment(point.sampledAt, { nowMs }), rows };
}

/** One entry of the largest-changes list: both snapshots and what changed. */
export function usageHistoryIntervalTooltip(
  interval,
  locale = 'en',
  nowMs = Date.now(),
) {
  if (!interval) {
    return '';
  }
  return {
    title: `${interval.displayName} · ${interval.label}`,
    rows: [
      usageStepRow(interval.from, interval.to, locale),
      {
        label: t('statistics.limits.from'),
        value: formatAbsoluteTime(interval.from.sampledAt),
      },
      {
        label: t('statistics.limits.to'),
        value: formatMoment(interval.to.sampledAt, { nowMs }),
      },
      { label: t('statistics.limits.account'), value: interval.account },
    ],
  };
}
