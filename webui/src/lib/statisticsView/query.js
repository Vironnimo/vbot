import {
  dateTimePartsInZone,
  timeZoneOffsetMilliseconds,
} from '../dateTimePrefs.svelte.js';
import { t } from '../i18n.js';

const DAY_MS = 86_400_000;

export const STATISTICS_TABS = Object.freeze([
  'overview',
  'usage',
  'runs',
  'tools',
  'limits',
  'extensions',
  'diagnostics',
  'logs',
]);

// Tabs that show no range report: Limits reads live provider usage, Logs
// the application's log files.
const REPORTLESS_TABS = Object.freeze(['limits', 'logs']);

/** Whether a tab shows the range report (and so the range and period
 *  controls). */
export function statisticsTabShowsReport(tab) {
  return !REPORTLESS_TABS.includes(tab);
}

// The `statistics.report` sections one tab renders, requested in one call.
// Limits reads live provider usage instead of the report.
const TAB_SECTIONS = Object.freeze({
  overview: Object.freeze(['overview']),
  usage: Object.freeze(['usage']),
  calls: Object.freeze(['usage']),
  runs: Object.freeze(['runs']),
  tools: Object.freeze(['tools', 'skills']),
  extensions: Object.freeze(['extensions']),
  diagnostics: Object.freeze(['diagnostics']),
  // Not a tab: the Overview's activity calendar, asked for all time beside
  // the Overview's own report.
  activity: Object.freeze(['activity']),
});

const USAGE_DETAILS = Object.freeze({ usage: 'summary', calls: 'calls' });

// Places of retired tabs open the tab that now holds their content.
const RETIRED_PLACES = Object.freeze({
  compactions: 'diagnostics',
  skills: 'tools',
});

export const STATISTICS_RANGES = Object.freeze([
  '24h',
  '7d',
  '30d',
  '90d',
  'all',
  'period',
]);
export const DEFAULT_STATISTICS_RANGE = '30d';
const RANGE_DAYS = Object.freeze({ '7d': 7, '30d': 30, '90d': 90 });

/** The report sections a tab requests; none for Limits. */
export function statisticsTabSections(tab) {
  return Object.hasOwn(TAB_SECTIONS, tab) ? TAB_SECTIONS[tab] : [];
}

/** The tab a navigation place shows: a tab id, a retired tab's successor,
 *  or the Overview. */
export function statisticsTabForPlace(place) {
  if (STATISTICS_TABS.includes(place)) return place;
  return Object.hasOwn(RETIRED_PLACES, place)
    ? RETIRED_PLACES[place]
    : STATISTICS_TABS[0];
}

const TAB_LABELS = Object.freeze({
  overview: () => t('statistics.subview.overview'),
  usage: () => t('statistics.subview.usage'),
  runs: () => t('statistics.subview.runs'),
  tools: () => t('statistics.subview.tools'),
  limits: () => t('statistics.subview.limits'),
  extensions: () => t('statistics.subview.extensions'),
  diagnostics: () => t('statistics.subview.diagnostics'),
  logs: () => t('logs.title'),
});

/** A tab's name. */
export function statisticsTabLabel(tab) {
  return (TAB_LABELS[tab] ?? TAB_LABELS.overview)();
}

export function isStatisticsRange(value) {
  return STATISTICS_RANGES.includes(value);
}

function zonedParts(instant, timeZone) {
  try {
    return dateTimePartsInZone(instant, timeZone || 'UTC');
  } catch {
    return dateTimePartsInZone(instant, 'UTC');
  }
}

// Statistics deliberately treats an unsupported zone as UTC for window
// projection; the original requested zone is still sent to the server.
function zoneOffset(instant, timeZone) {
  try {
    return timeZoneOffsetMilliseconds(instant, timeZone || 'UTC');
  } catch {
    return timeZoneOffsetMilliseconds(instant, 'UTC');
  }
}

// The first instant of this local day. Midnight may repeat or be skipped
// by DST; an offset correction alone oscillates across a midnight gap.
function zonedMidnight(year, monthIndex, day, timeZone) {
  const wall = Date.UTC(year, monthIndex, day);
  const candidates = [
    ...new Set(
      [-DAY_MS, 0, DAY_MS].map(
        (shift) => wall - zoneOffset(wall + shift, timeZone),
      ),
    ),
  ].sort((left, right) => left - right);
  const local = (instant) => instant + zoneOffset(instant, timeZone);
  const midnight = candidates.find((instant) => local(instant) === wall);
  if (midnight !== undefined) return midnight;
  // No midnight exists: find the transition into the day (also handles a
  // skipped calendar day), rather than including time from the previous day.
  let start = candidates[0];
  let end = candidates.at(-1);
  while (end - start > 1) {
    const middle = Math.floor((start + end) / 2);
    if (local(middle) >= wall) end = middle;
    else start = middle;
  }
  return end;
}

/**
 * The report window of a range: `24h` is the rolling last day, `7d`, `30d`
 * and `90d` are that many calendar days in `timeZone` including today, and
 * `all` has no start. The server floors `since` to the hour.
 */
export function statisticsWindow(range, timeZone = 'UTC', now = Date.now()) {
  if (range === '24h') {
    return { since: new Date(now - DAY_MS).toISOString() };
  }
  const days = RANGE_DAYS[range];
  if (!days) return {};
  const today = zonedParts(now, timeZone);
  const start = zonedMidnight(
    today.year,
    today.month - 1,
    today.day - (days - 1),
    timeZone,
  );
  return { since: new Date(start).toISOString() };
}

/** Resolve the toolbar and every report from the same available range.
 * A saved period can be unavailable until the server confirms its start. */
export function statisticsReportSelection(
  preference,
  timeZone,
  periodStartedAt,
) {
  const range =
    preference === 'period' && !periodStartedAt ? 'all' : preference;
  return {
    range,
    query(tab, summarySince = null) {
      // The activity calendar covers all time outside a measurement period.
      const reportRange =
        tab === 'activity' && range !== 'period' ? 'all' : range;
      return new StatisticsReportQuery(
        tab,
        reportRange,
        timeZone,
        periodStartedAt,
        tab === 'calls' && range !== 'period' ? summarySince : null,
      );
    },
  };
}

/** One report's cache identity and request window. The window is resolved
 * at request time. The Recent calls disclosure shares the start of the
 * displayed summary, even if it opens after an hour or day boundary. */
export class StatisticsReportQuery {
  constructor(
    tab,
    range,
    timeZone = 'UTC',
    periodStartedAt = null,
    summarySince = null,
  ) {
    this.tab = tab;
    this.range = range;
    this.timeZone = timeZone;
    this.periodStartedAt = periodStartedAt;
    this.summarySince = summarySince;
    Object.freeze(this);
  }

  get key() {
    const period = this.range === 'period' ? `|${this.periodStartedAt}` : '';
    const detail = Object.hasOwn(USAGE_DETAILS, this.tab)
      ? `|${USAGE_DETAILS[this.tab]}`
      : '';
    const since = this.summarySince ? `|${this.summarySince}` : '';
    return `${statisticsTabSections(this.tab).join('+')}|${this.range}|${this.timeZone}${period}${detail}${since}`;
  }

  params(now = Date.now()) {
    return {
      ...(this.range === 'period'
        ? { period: true }
        : this.summarySince
          ? { since: this.summarySince }
          : statisticsWindow(this.range, this.timeZone, now)),
      timezone: this.timeZone,
      sections: [...statisticsTabSections(this.tab)],
      ...(Object.hasOwn(USAGE_DETAILS, this.tab)
        ? { usage_detail: USAGE_DETAILS[this.tab] }
        : {}),
      ...(this.tab === 'usage' ? { sparse_usage_series: true } : {}),
    };
  }
}
