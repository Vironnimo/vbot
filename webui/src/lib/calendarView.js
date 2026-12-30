// Calendar view controller and pure date helpers.
//
// The calendar renders a server-owned projection: `calendar.window` returns
// expanded event occurrences plus the live cron projection for one window, and
// `automation.list` names the Cron jobs bound to events (their Agent jobs). All
// instants arrive as UTC ISO strings and are rendered in the SERVER timezone
// (reported per response) — never the browser's accidental local zone, matching
// the Cron view's convention. Grid math itself works on plain calendar day
// keys ("YYYY-MM-DD"), which are timezone-neutral.

import {
  createCalendarEvent,
  deleteCalendarEvent,
  getCalendarWindow,
  listCronJobs,
  updateCalendarEvent,
} from './api.js';
import { activeLocaleTag } from './i18n.js';
import {
  addDays as addDaysToKey,
  addMonths,
  daysFrom,
  FIRST_DAY,
  isDateValue as isDayKey,
  LAST_DAY,
  monthGrid,
  utcDate as dayKeyToUtcDate,
  utcMilliseconds,
} from './dateTimeFields.js';
import {
  dateTimeFormat,
  formatDateKey,
  timeZoneOffsetMilliseconds,
  wallTimeInstants,
} from './dateTimePrefs.svelte.js';
import { renameCronJob, trackCronRequest } from './cronView.js';

export const CALENDAR_VIEWS = ['month', 'week', 'day', 'agenda'];
const AGENDA_DAYS = 14;

// ---------------------------------------------------------------------------
// Pure day-key helpers. A day key is a calendar date "YYYY-MM-DD"; weekday of a
// calendar date is absolute, so all grid math runs on UTC values and never
// touches the browser's local zone.
// ---------------------------------------------------------------------------

export function todayKey(timeZone = 'UTC') {
  return dayKeyInZone(new Date().toISOString(), timeZone);
}

export { addDaysToKey, dayKeyToUtcDate, isDayKey };

// Monday-first weekday index (0..6) of a calendar day key.
function weekdayIndex(key) {
  const sundayFirst = dayKeyToUtcDate(key).getUTCDay();
  return (sundayFirst + 6) % 7;
}

export function weekStartKey(key) {
  return addDaysToKey(key, -weekdayIndex(key));
}

export function monthGridDays(anchorKey, currentDayKey = todayKey()) {
  return monthGrid(anchorKey).map(({ value, day, inMonth }) => ({
    key: value,
    dayOfMonth: day,
    inMonth,
    isToday: value === currentDayKey,
  }));
}

export function monthLabel(year, monthIndex, locale = activeLocaleTag()) {
  return new Intl.DateTimeFormat(locale, {
    month: 'long',
    year: 'numeric',
    timeZone: 'UTC',
  }).format(new Date(utcMilliseconds(year, monthIndex, 1)));
}

export function dayHeadingLabel(key, locale = activeLocaleTag()) {
  return new Intl.DateTimeFormat(locale, {
    weekday: 'long',
    day: 'numeric',
    month: 'long',
    year: 'numeric',
    timeZone: 'UTC',
  }).format(dayKeyToUtcDate(key));
}

// Toolbar heading of the week view: the Monday-to-Sunday range with its year
// ("Sep 28 – Oct 4, 2026"), so compact column headers stay unambiguous when a
// week crosses a month or year boundary.
export function weekRangeLabel(anchorKey, locale = activeLocaleTag()) {
  const { from, to } = windowForView('week', anchorKey);
  const formatter = new Intl.DateTimeFormat(locale, {
    month: 'short',
    day: 'numeric',
    year: 'numeric',
    timeZone: 'UTC',
  });
  return formatter.formatRange(dayKeyToUtcDate(from), dayKeyToUtcDate(to));
}

// Compact week-column header parts ("Mon" + 21). The full date remains the
// heading's accessible name and the toolbar carries month and year.
export function weekColumnLabel(key, locale = activeLocaleTag()) {
  const date = dayKeyToUtcDate(key);
  return {
    weekday: new Intl.DateTimeFormat(locale, {
      weekday: 'short',
      timeZone: 'UTC',
    }).format(date),
    dayOfMonth: date.getUTCDate(),
  };
}

export function weekdayLabels(locale = activeLocaleTag()) {
  const formatter = new Intl.DateTimeFormat(locale, {
    weekday: 'short',
    timeZone: 'UTC',
  });
  // 2023-01-02 is a Monday.
  return Array.from({ length: 7 }, (_, index) =>
    formatter.format(new Date(Date.UTC(2023, 0, 2 + index))),
  );
}

// ---------------------------------------------------------------------------
// Server-timezone rendering. Instants arrive as UTC ISO strings and are shown
// in the server's IANA zone.
// ---------------------------------------------------------------------------

function dayKeyInZone(instantIso, timeZone) {
  if (!instantIso) {
    return '';
  }
  return formatDateKey(new Date(instantIso), timeZone);
}

export function formatTimeInZone(
  instantIso,
  timeZone,
  locale = activeLocaleTag(),
) {
  const instant = Date.parse(instantIso);
  return dateTimeFormat(locale, {
    timeZone,
    hour: '2-digit',
    minute: '2-digit',
    ...(repeatedClock(instant, timeZone)
      ? { timeZoneName: 'shortOffset' }
      : {}),
  }).format(instant);
}

function repeatedClock(instant, timeZone) {
  const wall = instant + timeZoneOffsetMilliseconds(instant, timeZone);
  return wallTimeInstants(wall, timeZone).matches.length > 1;
}

export function formatCalendarRange(start, end, locale, options) {
  const { timeZone } = options;
  if (
    !repeatedClock(start.getTime(), timeZone) &&
    !repeatedClock(end.getTime(), timeZone)
  ) {
    return dateTimeFormat(locale, options).formatRange(start, end);
  }
  // Intl.formatRange can collapse two distinct instants into one wall time.
  const formatter = dateTimeFormat(locale, {
    ...options,
    timeZoneName: 'shortOffset',
  });
  const first = formatter.format(start);
  return start.getTime() === end.getTime()
    ? first
    : `${first} – ${formatter.format(end)}`;
}

// ---------------------------------------------------------------------------
// Window computation per view. Bounds are inclusive calendar day keys; the
// server expands a date bound to that full local day.
// ---------------------------------------------------------------------------

export function daysForView(view, anchorKey) {
  if (view === 'month') return monthGrid(anchorKey).map((day) => day.value);
  if (view === 'week') return daysFrom(weekStartKey(anchorKey), 7);
  if (view === 'day') return [anchorKey];
  return daysFrom(anchorKey, AGENDA_DAYS);
}

export function windowForView(view, anchorKey) {
  const days = daysForView(view, anchorKey);
  return { from: days[0], to: days.at(-1) };
}

// The anchor of the previous (-1) or next (+1) period of a view.
export function stepAnchor(view, anchorKey, direction) {
  if (view === 'month') {
    const next = addMonths(`${anchorKey.slice(0, 7)}-01`, direction);
    return isDayKey(next) ? next : anchorKey;
  }
  const length = view === 'week' ? 7 : view === 'day' ? 1 : AGENDA_DAYS;
  const next = addDaysToKey(anchorKey, direction * length);
  if (isDayKey(next)) return next;
  const edge = direction < 0 ? FIRST_DAY : LAST_DAY;
  return daysForView(view, anchorKey).includes(edge) ? anchorKey : edge;
}

// ---------------------------------------------------------------------------
// Occurrence grouping for the grid.
// ---------------------------------------------------------------------------

export function dayKeyForOccurrence(occurrence, timeZone) {
  if (occurrence.all_day) {
    return String(occurrence.start ?? '').slice(0, 10);
  }
  return dayKeyInZone(occurrence.start_utc, timeZone);
}

export function groupByDay(items, dayKeyOf) {
  const grouped = {};
  for (const item of items) {
    const key = dayKeyOf(item);
    if (!key) {
      continue;
    }
    if (!grouped[key]) {
      grouped[key] = [];
    }
    grouped[key].push(item);
  }
  return grouped;
}

const DAY_MS = 86_400_000;

// A local date may disappear or occur in disjoint UTC spans. Split the
// visible window into stretches of constant offset once for all appointments.
// IANA offsets are less than a day and transitions more than a day apart.
function visibleOffsets(timeZone, from, until) {
  const periods = [];
  let start = from - DAY_MS;
  const end = until + DAY_MS;
  // Intl's numeric year alone cannot distinguish 1 BC from 1 AD. Probe
  // inside year 1 at the lower edge (well before any IANA transitions).
  const earliest = utcMilliseconds(1, 0, 2);
  const offsetAt = (at) =>
    timeZoneOffsetMilliseconds(Math.max(earliest, at), timeZone);
  let offset = offsetAt(start);
  for (let probe = start + DAY_MS; probe <= end; probe += DAY_MS) {
    const next = offsetAt(probe);
    if (next === offset) continue;
    let low = probe - DAY_MS;
    let high = probe;
    while (high - low > 1) {
      const middle = Math.floor((low + high) / 2);
      if (offsetAt(middle) === offset) low = middle;
      else high = middle;
    }
    periods.push({ start, end: high, offset });
    start = high;
    offset = next;
  }
  periods.push({ start, end, offset });
  return periods;
}

// Repeat an occurrence on every visible day it overlaps. Calendar ends are
// exclusive, including midnight and all-day dates; bound the walk to the view.
export function groupOccurrencesByDay(items, timeZone, { from, to }) {
  const grouped = {};
  const firstDay = dayKeyToUtcDate(from).getTime();
  const until = dayKeyToUtcDate(to).getTime() + DAY_MS;
  // All-day dates are already local calendar labels, not UTC instants.
  const calendarDays = [{ start: firstDay, end: until, offset: 0 }];
  let periods;
  for (const item of items) {
    const endText = item.all_day ? item.end?.slice(0, 10) : item.end_utc;
    if (item.kind === 'reminder' || !endText) {
      const day = dayKeyForOccurrence(item, timeZone);
      if (day >= from && day <= to) (grouped[day] ??= []).push(item);
      continue;
    }
    if (!item.all_day) periods ??= visibleOffsets(timeZone, firstDay, until);
    const start = Date.parse(
      item.all_day ? item.start?.slice(0, 10) : item.start_utc,
    );
    const end = Date.parse(endText);
    const days = new Set();
    for (const period of item.all_day ? calendarDays : periods) {
      const wallStart = Math.max(
        firstDay,
        Math.max(period.start, start) + period.offset,
      );
      const wallEnd = Math.min(
        until,
        Math.min(period.end, end) + period.offset,
      );
      if (wallStart >= wallEnd) continue;
      for (
        let day = Math.floor(wallStart / DAY_MS) * DAY_MS;
        day < wallEnd;
        day += DAY_MS
      ) {
        days.add(new Date(day).toISOString().slice(0, 10));
      }
    }
    for (const day of days) (grouped[day] ??= []).push(item);
  }
  return grouped;
}

export function sortDayEntries(entries) {
  return [...entries].sort((left, right) => {
    if (left.all_day !== right.all_day) {
      return left.all_day ? -1 : 1;
    }
    if (left.all_day) {
      return String(left.title).localeCompare(String(right.title));
    }
    return (
      Date.parse(left.start_utc || left.fire_at) -
        Date.parse(right.start_utc || right.fire_at) ||
      String(left.title).localeCompare(String(right.title))
    );
  });
}

export function eventById(events, eventId) {
  return events.find((event) => event.id === eventId) ?? null;
}

// The Agent jobs of one event, in created order.
export function eventJobs(jobs, eventId) {
  return jobs.filter((job) => job.event_id === eventId);
}

// When an Agent job is due for one occurrence: its start or end, shifted by
// the job's offset. Null when the occurrence has no such instant.
export function eventJobDueAt(job, occurrence) {
  const edge =
    job.event_edge === 'end' ? occurrence.end_utc : occurrence.start_utc;
  const instant = Date.parse(edge ?? '');
  if (Number.isNaN(instant)) {
    return null;
  }
  return new Date(instant + (job.event_offset_minutes ?? 0) * 60000);
}

// ---------------------------------------------------------------------------
// Controller: owns the server projection and layer toggles.
// ---------------------------------------------------------------------------

export function createCalendarViewState() {
  return {
    loading: false,
    loadError: '',
    view: 'month',
    anchorKey: todayKey(),
    occurrences: [],
    eventsIncomplete: false,
    events: [],
    // Schedule Runs of the window, without those of Agent jobs, which their
    // events show.
    cron: [],
    cronIncomplete: false,
    // The Cron jobs bound to events (`schedule_type` event), as `automation.list`
    // returns them; `jobsError` says why they could not be read.
    jobs: [],
    jobsError: '',
    // Unknown until the first catalog arrives, independent of the Run preview.
    jobsComplete: null,
    systemTimeZone: 'UTC',
    timeZoneResolved: false,
    showCronLayer: false,
  };
}

export function createCalendarController({ state }) {
  let loadRequestId = 0;
  let jobsRequest = null;
  let started = false;
  // The anchor only stands for "today", guessed in UTC until the first load
  // reports the server timezone.
  let followToday = false;

  // Shows one period and loads its window. `today` marks an anchor that means
  // the current day, so the first load moves it to the server's day.
  function show(view, anchorKey, { today = false } = {}) {
    followToday = today && !state.timeZoneResolved;
    if (started && state.view === view && state.anchorKey === anchorKey) {
      return Promise.resolve();
    }
    started = true;
    state.view = view;
    state.anchorKey = anchorKey;
    // A previous window's entries and completeness cannot describe this period.
    return load();
  }

  async function load({ silent = false, waitForJobs = false } = {}) {
    // A failed navigation leaves the last successful window behind the
    // error. A refresh must not reveal it under the new period's heading.
    if (!silent || state.loadError) {
      state.loading = true;
    }
    state.loadError = '';
    const requestId = ++loadRequestId;
    const { from, to } = windowForView(state.view, state.anchorKey);
    const jobs = loadJobs();
    try {
      // Date bounds expand to local midnight and the following midnight.
      // At the two calendar edges those instants can fall outside UTC years 1..9999.
      const result = await getCalendarWindow({
        from: from === FIRST_DAY ? `${from}T00:00:00Z` : from,
        to: to === LAST_DAY ? `${to}T23:59:59.999999Z` : to,
      });
      if (requestId !== loadRequestId) {
        return;
      }
      const systemTimeZone = result.system_timezone ?? 'UTC';
      const initialZoneResolution = !state.timeZoneResolved;
      state.systemTimeZone = systemTimeZone;
      state.timeZoneResolved = true;
      if (initialZoneResolution && followToday) {
        followToday = false;
        const serverToday = todayKey(systemTimeZone);
        if (serverToday !== state.anchorKey) {
          state.anchorKey = serverToday;
          return load({ silent: true, waitForJobs });
        }
      }
      state.occurrences = result.occurrences ?? [];
      state.eventsIncomplete = result.calendar_incomplete === true;
      state.events = result.events ?? [];
      state.cron = (result.cron ?? []).filter((item) => !item.event_id);
      state.cronIncomplete = result.cron_incomplete === true;
    } catch (error) {
      if (requestId !== loadRequestId) {
        return;
      }
      state.loadError = error?.message ?? String(error);
    } finally {
      if (requestId === loadRequestId) {
        state.loading = false;
      }
    }
    if (waitForJobs) await jobs;
  }

  // Bound jobs enrich the Calendar independently of the window request.
  async function loadJobs() {
    const request = trackCronRequest();
    jobsRequest = request;
    try {
      const result = await listCronJobs();
      if (request !== jobsRequest) return;
      if (request.renamed) return loadJobs();
      state.jobs = (result?.jobs ?? []).filter(
        (job) => job.schedule_type === 'event',
      );
      state.jobsError = '';
      state.jobsComplete = result?.catalog_incomplete !== true;
    } catch (error) {
      if (request === jobsRequest) {
        state.jobsError = error?.message ?? String(error);
        state.jobsComplete = false;
      }
    } finally {
      if (request === jobsRequest) jobsRequest = null;
    }
  }

  function renameAgent(oldId, newId) {
    jobsRequest?.renameAgent(oldId, newId);
    state.jobs = state.jobs.map((job) => renameCronJob(job, oldId, newId));
  }

  function toggleJobs() {
    state.showCronLayer = !state.showCronLayer;
  }

  // The dialog can reopen before the independent list request finishes.
  // Create and update return the same job row as automation.list.
  async function jobChanged(id, job, { waitForJobs = false } = {}) {
    const index = state.jobs.findIndex((row) => row.id === id);
    if (job?.schedule_type === 'event') {
      if (index < 0) state.jobs.push(job);
      else state.jobs[index] = job;
    } else if (index >= 0) {
      state.jobs.splice(index, 1);
    }
    await load({ silent: true, waitForJobs });
    if (waitForJobs) return state.jobs.find((row) => row.id === id);
  }

  async function createEvent(payload) {
    const result = await createCalendarEvent(payload);
    await load({ silent: true });
    return result;
  }

  // `id` names a whole event or, for a repeating event, one occurrence.
  async function updateEvent(id, payload) {
    const result = await updateCalendarEvent({ id, ...payload });
    await load({ silent: true });
    return result;
  }

  // A whole event goes with its Agent jobs; an occurrence id removes only
  // that occurrence.
  async function deleteEvent(id) {
    const result = await deleteCalendarEvent(id);
    await load({ silent: true });
    return result;
  }

  return {
    show,
    load,
    loadJobs,
    toggleJobs,
    renameAgent,
    jobChanged,
    createEvent,
    updateEvent,
    deleteEvent,
  };
}
