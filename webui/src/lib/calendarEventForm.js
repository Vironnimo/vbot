// The Calendar's event form: an event or one occurrence as editable values,
// and those values as a `calendar.create` or `calendar.update` payload.
//
// The form edits the event-zone wall clock; the grid uses the application zone. A timed event
// stores nominal local times in its own zone (`tz_name`) and optional exact
// endpoints; an all-day event stores dates with an exclusive end, which the
// form shows inclusively as its last day. Repetition is an RFC 5545 RRULE: the
// form edits the common shapes (every N days, weeks on chosen weekdays,
// months on a day or weekday, years; ending never, after a count or on a
// date) and keeps any other rule unchanged as custom text.

import { addDaysToKey, isDayKey } from './calendarView.js';
import { daysInMonth, utcMilliseconds } from './dateTimeFields.js';
import {
  timeZoneOffsetMilliseconds as zoneOffset,
  wallTimeInstants,
} from './dateTimePrefs.svelte.js';

export const WEEKDAY_CODES = ['mo', 'tu', 'we', 'th', 'fr', 'sa', 'su'];
// The structured editor accepts the same ranges as core/calendar/recurrence.py.
const FIRST_EVENT_DAY = '1000-01-01';
const LAST_EVENT_DAY = '9000-12-31';
export const MAX_RRULE_INTERVAL = 1000;
export const MAX_RRULE_COUNT = 10000;

export function validRecurrenceNumber(value, max) {
  const number = positiveWhole(value);
  return number > 0 && number <= max;
}

const FREQUENCIES = {
  DAILY: 'daily',
  WEEKLY: 'weekly',
  MONTHLY: 'monthly',
  YEARLY: 'yearly',
};
const FORM_PARTS = new Set([
  'FREQ',
  'INTERVAL',
  'COUNT',
  'UNTIL',
  'BYDAY',
  'BYMONTHDAY',
]);

function recurrenceDefaults() {
  return {
    freq: 'none',
    interval: '1',
    by_weekday: [],
    monthly_by: 'day',
    end_mode: 'never',
    end_count: '10',
    end_until: '',
    custom_rrule: '',
  };
}

// A new event's values: one hour from 09:00 on `dayKey`, not repeating.
export function emptyEventForm(dayKey) {
  return {
    kind: 'event',
    target: '',
    notify: false,
    minutes_before: '15',
    title: '',
    description: '',
    location: '',
    all_day: false,
    start_date: dayKey,
    start_time: '09:00',
    end_date: dayKey,
    end_time: '10:00',
    ...recurrenceDefaults(),
  };
}

// A whole event's values, its times in the event's own zone.
export function eventFormValues(event, systemTimeZone = 'UTC') {
  const allDay = Boolean(event.all_day);
  const zone = event.tz_name || systemTimeZone;
  const times = allDay
    ? allDayTimes(event.start, event.end)
    : timedEventFields(event, zone);
  return {
    kind: event.kind || 'event',
    title: event.title ?? '',
    description: event.description ?? '',
    location: event.location ?? '',
    all_day: allDay,
    ...defaultTimes(allDay),
    ...times,
    ...(!allDay ? { timezone: zone } : {}),
    ...sourceSpan(event, times, zone),
    ...parseRrule(event.rrule, times.start_date),
  };
}

// One occurrence's values: its own title, place, notes and times.
export function occurrenceFormValues(
  occurrence,
  systemTimeZone = 'UTC',
  series = null,
) {
  const allDay = Boolean(occurrence.all_day);
  const zone = occurrence.timezone || systemTimeZone;
  const override = series?.overrides?.[occurrence.original_start];
  const times = allDay
    ? allDayTimes(occurrence.start, occurrence.end)
    : {
        ...wallClockFields('start', Date.parse(occurrence.start_utc), zone),
        ...wallClockFields('end', Date.parse(occurrence.end_utc), zone),
      };
  return {
    kind: occurrence.kind || 'event',
    title: occurrence.title ?? '',
    description: occurrence.description ?? '',
    location: occurrence.location ?? '',
    all_day: allDay,
    ...defaultTimes(allDay),
    ...times,
    ...(!allDay ? { timezone: zone } : {}),
    ...sourceSpan(occurrence, times, zone, override?.start ? override : series),
    ...recurrenceDefaults(),
  };
}

function clockKey(values) {
  return `${values.start_date}T${values.start_time}/${values.end_date}T${values.end_time}`;
}

function sourceSpan(source, times, zone, stored = source) {
  if (source.all_day) return {};
  const first = Date.parse(source.start_utc);
  const last = Date.parse(source.end_utc);
  const exact =
    Number.isFinite(first) &&
    (source.kind === 'reminder' ? last === first : last > first);
  const duration =
    naiveWallMilliseconds(stored?.end) - naiveWallMilliseconds(stored?.start);
  return {
    _source_times: {
      ...(exact ? { start: source.start_utc, end: source.end_utc } : {}),
      timezone: zone,
      duration: duration > 0 ? duration : null,
      start_clock: `${times.start_date}T${times.start_time}`,
      end_clock: `${times.end_date}T${times.end_time}`,
    },
  };
}

// A spring gap can push the displayed end forward. Moving an otherwise
// untouched appointment keeps its stored length, including a moved occurrence.
function storedDuration(values) {
  const original = values._source_times;
  return !values.all_day &&
    original?.duration &&
    clockKey(values) === `${original.start_clock}/${original.end_clock}`
    ? original.duration
    : null;
}

function defaultTimes(allDay) {
  return allDay ? { start_time: '09:00', end_time: '10:00' } : {};
}

// All-day dates: the exclusive stored end is shown as the last day.
function allDayTimes(start, end) {
  const startDate = String(start ?? '').slice(0, 10);
  const lastDay = end ? addDaysToKey(String(end).slice(0, 10), -1) : startDate;
  return {
    start_date: startDate,
    end_date: lastDay < startDate ? startDate : lastDay,
  };
}

// The first problem or '' when the values can be saved. One occurrence
// (`repeats: false`) does not edit the repetition.
export function eventFormProblem(
  values,
  { repeats = true, baseline = null } = {},
) {
  if (!String(values.title ?? '').trim()) {
    return 'title';
  }
  const point = values.kind === 'reminder';
  if (!isDayKey(values.start_date) || (!point && !isDayKey(values.end_date))) {
    return 'date';
  }
  // The Calendar checks explicit endpoints in the event's zone. A distant
  // occurrence can still be renamed without sending either endpoint.
  if (
    !baseline ||
    values.all_day !== baseline.all_day ||
    clockKey(values) !== clockKey(baseline)
  ) {
    if (
      values.start_date < FIRST_EVENT_DAY ||
      values.start_date > LAST_EVENT_DAY ||
      (!point && values.end_date > LAST_EVENT_DAY)
    ) {
      return 'year';
    }
    // The stored end is the day after the last visible day.
    if (!point && values.all_day && values.end_date === LAST_EVENT_DAY) {
      return 'allDayEnd';
    }
  }
  if (point) {
    if (!values.all_day && !isTime(values.start_time)) return 'time';
  } else if (values.all_day) {
    if (values.end_date < values.start_date) {
      return 'end';
    }
  } else if (!(spanMilliseconds(values) > 0)) {
    return 'end';
  }
  if (!repeats || values.freq === 'none') {
    return '';
  }
  if (values.freq === 'custom') {
    return values.custom_rrule.trim() ? '' : 'recurrence';
  }
  if (values.freq === 'weekly' && !values.by_weekday.length) return 'weekdays';
  if (!validRecurrenceNumber(values.interval, MAX_RRULE_INTERVAL)) {
    return 'recurrence';
  }
  if (
    values.end_mode === 'count' &&
    !validRecurrenceNumber(values.end_count, MAX_RRULE_COUNT)
  ) {
    return 'recurrence';
  }
  if (
    values.end_mode === 'until' &&
    (!isDayKey(values.end_until) || values.end_until < values.start_date)
  ) {
    return 'recurrence';
  }
  return '';
}

// The `calendar.create` / `calendar.update` fields of valid values. An edit
// with a baseline sends only changed fields. One occurrence (`repeats:
// false`) takes no rule; clearing a series' repetition sends a null rule.
export function eventFormPayload(
  values,
  { repeats = true, baseline = null } = {},
) {
  const payload = {
    title: values.title.trim(),
    description: values.description.trim() || null,
    location: values.location.trim() || null,
  };
  const point = values.kind === 'reminder';
  if (point && !baseline) payload.kind = 'reminder';
  if (values.all_day) {
    payload.start = values.start_date;
    if (!point) payload.end = addDaysToKey(values.end_date, 1);
  } else {
    payload.start = wallDateTime(values.start_date, values.start_time);
    if (!point) payload.end = wallDateTime(values.end_date, values.end_time);
    if (values.timezone) {
      const zone = values.timezone;
      const startWall = naiveWallMilliseconds(payload.start);
      const exactStart = unchangedEndpoint(values, 'start');
      const start = exactStart
        ? Date.parse(exactStart)
        : zoneInstant(startWall, zone);
      payload.start = exactStart ?? new Date(start).toISOString();
      if (!point) {
        // A nonexistent start moves the whole entered interval by the gap.
        const shift = exactStart
          ? 0
          : start + zoneOffset(start, zone) - startWall;
        const exactEnd = shift === 0 ? unchangedEndpoint(values, 'end') : null;
        const endWall = naiveWallMilliseconds(payload.end);
        const end = exactEnd
          ? Date.parse(exactEnd)
          : zoneInstant(endWall + shift, zone, start);
        // UTC alone loses a nominal end in a gap. For a move of the same
        // length, Calendar can derive that end from the stored duration.
        if (
          baseline &&
          !exactStart &&
          !exactEnd &&
          storedDuration(baseline) === endWall - startWall &&
          end + zoneOffset(end, zone) !== endWall + shift
        ) {
          delete payload.end;
        } else {
          payload.end = exactEnd ?? new Date(end).toISOString();
        }
      }
      if (repeats) payload.timezone = values.timezone;
    }
  }
  if (!baseline && values.target && (point || values.notify)) {
    payload.target = values.target;
    if (values.notify && !point)
      payload.reminder_minutes = [Number(values.minutes_before)];
  }
  if (repeats) {
    payload.rrule = buildRrule(values);
  }
  if (baseline) {
    const previous = eventFormPayload(baseline, { repeats });
    // A title-only edit must keep the nominal series times, rule and seconds
    // the form may display differently. A deliberate time edit normally writes
    // both ends so a resolved DST-gap start anchors the entered duration.
    if (payload.start === previous.start && payload.end === previous.end) {
      delete payload.start;
      delete payload.end;
    }
    for (const key of [
      'title',
      'description',
      'location',
      'rrule',
      'timezone',
    ]) {
      if (payload[key] === previous[key]) delete payload[key];
    }
  }
  return payload;
}

// Moves the start and keeps the event's length, as calendars do: the end
// follows a changed start date or time.
export function moveEventStart(values, patch) {
  if (values.kind === 'reminder') {
    Object.assign(values, patch);
    return;
  }
  const before = storedDuration(values) ?? spanMilliseconds(values);
  Object.assign(values, patch);
  if (before === null) {
    return;
  }
  if (values.all_day) {
    values.end_date = addDaysToKey(values.start_date, before / 86400000);
    return;
  }
  // Undoing a move restores the exact displayed end, including gaps and folds.
  const original = values._source_times;
  if (
    original?.duration === before &&
    original.start_clock === `${values.start_date}T${values.start_time}`
  ) {
    [values.end_date, values.end_time] = original.end_clock.split('T');
    return;
  }
  const start = clockMilliseconds(values.start_date, values.start_time);
  if (start === null) {
    return;
  }
  const end = new Date(start + before).toISOString();
  values.end_date = end.slice(0, 10);
  values.end_time = clockTime(end);
}

function spanMilliseconds(values) {
  if (values.all_day) {
    const point = values.kind === 'reminder';
    if (
      !isDayKey(values.start_date) ||
      (!point && !isDayKey(values.end_date))
    ) {
      return null;
    }
    return Math.max(
      Date.parse(values.end_date) - Date.parse(values.start_date),
      0,
    );
  }
  const start = clockMilliseconds(values.start_date, values.start_time);
  const end = clockMilliseconds(values.end_date, values.end_time);
  if (start === null || end === null) return null;
  if (end > start || !values.timezone) return Math.max(end - start, 0);

  // A clock can run backwards across an overlap. Keep exact endpoints and
  // allow an edited end in the repeated hour if it follows the start.
  const exactStart = unchangedEndpoint(values, 'start');
  const exactEnd = unchangedEndpoint(values, 'end');
  const first = exactStart
    ? Date.parse(exactStart)
    : zoneInstant(start, values.timezone);
  const last = exactEnd
    ? Date.parse(exactEnd)
    : wallTimeInstants(end, values.timezone).matches.find(
        (instant) => instant > first,
      );
  return last > first ? last - first : 0;
}

function clockMilliseconds(day, time) {
  if (!isDayKey(day) || !isTime(time)) {
    return null;
  }
  return naiveWallMilliseconds(wallDateTime(day, time));
}

// ---------------------------------------------------------------------------
// RRULE
// ---------------------------------------------------------------------------

// The recurrence fields of a stored rule. A rule the form cannot show as it
// is loads as `custom`, keeping its text.
export function parseRrule(text, startDayKey) {
  const fields = recurrenceDefaults();
  const rule = String(text ?? '')
    .trim()
    .replace(/^RRULE:/i, '');
  if (!rule) {
    return fields;
  }
  const custom = { ...fields, freq: 'custom', custom_rrule: rule };
  const parts = {};
  for (const item of rule.split(';')) {
    const [key, value, ...rest] = item.split('=');
    const name = key.toUpperCase();
    if (!value || rest.length || !FORM_PARTS.has(name) || name in parts) {
      return custom;
    }
    parts[name] = value.toUpperCase();
  }
  const freq = FREQUENCIES[parts.FREQ];
  if (!freq) {
    return custom;
  }
  fields.freq = freq;
  if (parts.INTERVAL !== undefined) {
    if (!positiveWhole(parts.INTERVAL)) return custom;
    fields.interval = String(Number(parts.INTERVAL));
  }
  if (parts.COUNT !== undefined) {
    if (!positiveWhole(parts.COUNT) || parts.UNTIL !== undefined) return custom;
    fields.end_mode = 'count';
    fields.end_count = String(Number(parts.COUNT));
  } else if (parts.UNTIL !== undefined) {
    // A rule ending at a time of day is kept as it is.
    const until = /^(\d{4})(\d{2})(\d{2})$/.exec(parts.UNTIL);
    if (!until) return custom;
    fields.end_mode = 'until';
    fields.end_until = `${until[1]}-${until[2]}-${until[3]}`;
  }

  if (freq === 'weekly') {
    if (parts.BYMONTHDAY !== undefined) return custom;
    // Keep track of which selectors the stored rule inferred from DTSTART.
    // Moving the start can change the rule even when the controls stay put.
    if (!parts.BYDAY) fields._implicit_weekday = true;
    const days = parts.BYDAY
      ? parts.BYDAY.split(',').map((day) => day.toLowerCase())
      : [weekdayCode(startDayKey)];
    if (days.some((day) => !WEEKDAY_CODES.includes(day))) return custom;
    fields.by_weekday = WEEKDAY_CODES.filter((day) => days.includes(day));
    return fields;
  }
  if (freq === 'monthly') {
    if (parts.BYDAY !== undefined && parts.BYMONTHDAY !== undefined) {
      return custom;
    }
    if (parts.BYMONTHDAY !== undefined) {
      if (Number(parts.BYMONTHDAY) !== dayOfMonth(startDayKey)) return custom;
      fields._explicit_month_day = true;
    }
    if (parts.BYDAY !== undefined) {
      const choice = monthlyWeekdayChoice(parts.BYDAY, startDayKey);
      if (!choice) return custom;
      fields.monthly_by = choice;
    }
    return fields;
  }
  return parts.BYDAY === undefined && parts.BYMONTHDAY === undefined
    ? fields
    : custom;
}

// The rule the recurrence fields describe, or null for no repetition.
export function buildRrule(values) {
  if (values.freq === 'none') {
    return null;
  }
  if (values.freq === 'custom') {
    return values.custom_rrule.trim() || null;
  }
  const parts = [`FREQ=${values.freq.toUpperCase()}`];
  const interval = positiveWhole(values.interval);
  if (interval > 1) {
    parts.push(`INTERVAL=${interval}`);
  }
  if (values.freq === 'weekly' && values.by_weekday.length) {
    const days = WEEKDAY_CODES.filter((day) => values.by_weekday.includes(day));
    const implicit =
      values._implicit_weekday &&
      days.length === 1 &&
      days[0] === weekdayCode(values.start_date);
    if (!implicit) parts.push(`BYDAY=${days.join(',').toUpperCase()}`);
  }
  const monthlyBy = monthlyChoice(values);
  if (
    values.freq === 'monthly' &&
    monthlyBy === 'day' &&
    values._explicit_month_day
  ) {
    parts.push(`BYMONTHDAY=${dayOfMonth(values.start_date)}`);
  } else if (values.freq === 'monthly' && monthlyBy !== 'day') {
    const weekday = weekdayCode(values.start_date).toUpperCase();
    const ordinal = monthlyBy === 'last' ? -1 : weekOfMonth(values.start_date);
    parts.push(`BYDAY=${ordinal}${weekday}`);
  }
  if (values.end_mode === 'count') {
    parts.push(`COUNT=${positiveWhole(values.end_count)}`);
  } else if (values.end_mode === 'until') {
    parts.push(`UNTIL=${values.end_until.replaceAll('-', '')}`);
  }
  return parts.join(';');
}

// The monthly repetitions a start day offers: on its day of the month, on
// its weekday of the first four weeks ("third Tuesday"), and on the last such
// weekday when it falls in the month's last seven days.
export function monthlyChoices(startDayKey) {
  if (!isDayKey(startDayKey)) {
    return ['day'];
  }
  const choices = ['day'];
  if (weekOfMonth(startDayKey) <= 4) {
    choices.push('nth');
  }
  if (inLastWeek(startDayKey)) {
    choices.push('last');
  }
  return choices;
}

// The monthly repetition the values describe: the chosen one, or the day of
// the month while the start day does not offer it. The choice itself stays,
// so a start typed through intermediate dates keeps it once the final date
// offers it again.
export function monthlyChoice(values) {
  return monthlyChoices(values.start_date).includes(values.monthly_by)
    ? values.monthly_by
    : 'day';
}

export function weekOfMonth(dayKey) {
  return Math.ceil(dayOfMonth(dayKey) / 7);
}

export function weekdayCode(dayKey) {
  if (!isDayKey(dayKey)) {
    return 'mo';
  }
  return WEEKDAY_CODES[(new Date(`${dayKey}T00:00:00Z`).getUTCDay() + 6) % 7];
}

function monthlyWeekdayChoice(byDay, startDayKey) {
  const match = /^(-1|[1-4])(MO|TU|WE|TH|FR|SA|SU)$/.exec(byDay);
  if (!match || match[2].toLowerCase() !== weekdayCode(startDayKey)) {
    return '';
  }
  if (match[1] === '-1') {
    return inLastWeek(startDayKey) ? 'last' : '';
  }
  return Number(match[1]) === weekOfMonth(startDayKey) ? 'nth' : '';
}

function inLastWeek(dayKey) {
  const [year, month] = dayKey.split('-').map(Number);
  return dayOfMonth(dayKey) + 7 > daysInMonth(year, month);
}

function dayOfMonth(dayKey) {
  return Number(String(dayKey).slice(8, 10));
}

// ---------------------------------------------------------------------------
// Wall clocks
// ---------------------------------------------------------------------------

// Treat a naive local time as UTC to do wall-clock arithmetic.
function naiveWallMilliseconds(naive) {
  const match =
    /^(\d{4})-(\d{2})-(\d{2})(?:T(\d{2}):(\d{2})(?::(\d{2}))?)?/.exec(
      String(naive ?? ''),
    );
  if (!match) {
    return Number.NaN;
  }
  const [year, month, day, hour, minute, second] = match
    .slice(1)
    .map((part) => Number(part ?? 0));
  return utcMilliseconds(year, month - 1, day, hour, minute, second);
}

function unchangedEndpoint(values, name) {
  const original = values._source_times;
  const clock = `${values[`${name}_date`]}T${values[`${name}_time`]}`;
  return original?.timezone === values.timezone &&
    original[`${name}_clock`] === clock
    ? original[name]
    : null;
}

function zoneInstant(wall, timeZone, after = -Infinity) {
  if (!Number.isFinite(wall)) return Number.NaN;
  const { matches, forward } = wallTimeInstants(wall, timeZone);
  // An overlap uses the first instant unless an end needs the second to
  // follow its start. A nonexistent wall time resolves forward by the gap.
  return matches.find((instant) => instant > after) ?? matches[0] ?? forward;
}

function timedEventFields(event, systemTimeZone) {
  const zone = event.tz_name || systemTimeZone;
  const nominalStart = naiveWallMilliseconds(event.start);
  const nominalEnd = naiveWallMilliseconds(event.end);
  const start = event.start_utc
    ? Date.parse(event.start_utc)
    : zoneInstant(nominalStart, zone);
  // A skipped start moves the whole span; resolving its nominal end alone
  // would shorten the event or even make both ends equal in the editor.
  const shiftedStart = Number.isFinite(start)
    ? start + zoneOffset(start, zone)
    : Number.NaN;
  const end = event.end_utc
    ? Date.parse(event.end_utc)
    : zoneInstant(shiftedStart + nominalEnd - nominalStart, zone);
  return {
    ...wallClockFields('start', start, systemTimeZone),
    ...wallClockFields('end', end, systemTimeZone),
  };
}

// `<prefix>_date` and `<prefix>_time` of an instant on `timeZone`'s wall clock.
function wallClockFields(prefix, instant, timeZone) {
  if (!Number.isFinite(instant)) {
    return { [`${prefix}_date`]: '', [`${prefix}_time`]: '' };
  }
  const wall = new Date(instant + zoneOffset(instant, timeZone)).toISOString();
  return {
    [`${prefix}_date`]: wall.slice(0, 10),
    [`${prefix}_time`]: clockTime(wall),
  };
}

// TimeField edits minutes. Keep non-zero seconds in the form itself until
// the user replaces that clock, including when only its day moves.
function clockTime(iso) {
  return iso.slice(11, iso.slice(17, 19) === '00' ? 16 : 19);
}

function wallDateTime(day, time) {
  return `${day}T${time.length === 5 ? time + ':00' : time}`;
}

function isTime(value) {
  return /^([01]\d|2[0-3]):[0-5]\d(?::[0-5]\d)?$/.test(String(value ?? ''));
}

function positiveWhole(value) {
  const text = String(value ?? '').trim();
  const number = Number(text);
  return /^\d+$/.test(text) && number >= 1 ? number : 0;
}
