import cronstrue from 'cronstrue';
import { asText } from '../values.js';

export const CRON_SCHEDULE_TYPE_CRON = 'cron';
export const CRON_SCHEDULE_TYPE_INTERVAL = 'interval';
export const CRON_SCHEDULE_TYPE_ONCE = 'once';
export const CRON_SCHEDULE_TYPE_EVENT = 'event';
// A webhook job runs whenever a request that proves its secret reaches its
// URL; it keeps no time of its own.
export const CRON_SCHEDULE_TYPE_WEBHOOK = 'webhook';
// An email job runs whenever an email Channel of its Agent receives a mail
// that matches its filters; it keeps no time of its own.
export const CRON_SCHEDULE_TYPE_EMAIL = 'email';

// The schedule planner offers readable frequencies instead of raw cron syntax.
// `once` and `interval` map to their own schedule types; hourly, daily, weekly
// and monthly each generate one five-field cron expression; `custom` edits the
// expression directly. A stored expression that no planner shape can express
// loads as `custom`, so loading never rewrites a schedule.
export const CRON_FREQUENCY_ONCE = 'once';
export const CRON_FREQUENCY_INTERVAL = 'interval';
export const CRON_FREQUENCY_HOURLY = 'hourly';
export const CRON_FREQUENCY_DAILY = 'daily';
export const CRON_FREQUENCY_WEEKLY = 'weekly';
export const CRON_FREQUENCY_MONTHLY = 'monthly';
export const CRON_FREQUENCY_CUSTOM = 'custom';
// The Calendar trigger runs at the selected point of each event occurrence.
export const CRON_FREQUENCY_EVENT = 'event';
// Runs on each webhook request, as its own schedule type.
export const CRON_FREQUENCY_WEBHOOK = 'webhook';
// Runs on each matching mail, as its own schedule type.
export const CRON_FREQUENCY_EMAIL = 'email';

// Seconds per interval unit, in display order.
export const CRON_INTERVAL_UNIT_SECONDS = {
  minutes: 60,
  hours: 3600,
  days: 86400,
};

// Cron weekday numbers (0 = Sunday) in Monday-first display order.
export const CRON_WEEKDAYS = [1, 2, 3, 4, 5, 6, 0];

const PLANNER_FREQUENCIES = new Set([
  CRON_FREQUENCY_HOURLY,
  CRON_FREQUENCY_DAILY,
  CRON_FREQUENCY_WEEKLY,
  CRON_FREQUENCY_MONTHLY,
]);

function defaultScheduleFields() {
  return {
    frequency: CRON_FREQUENCY_DAILY,
    time: '09:00',
    minute: '0',
    weekdays: [1, 2, 3, 4, 5],
    month_day: '1',
  };
}

export function scheduleFormFields(normalized) {
  if (!normalized) return defaultScheduleFields();
  const schedule = cronScheduleFields(normalized.cron_expression);
  if (['task', 'startup'].includes(normalized.schedule_type)) {
    schedule.frequency = normalized.schedule_type;
  } else if (normalized.schedule_type === CRON_SCHEDULE_TYPE_ONCE) {
    schedule.frequency = CRON_FREQUENCY_ONCE;
  } else if (normalized.schedule_type === CRON_SCHEDULE_TYPE_INTERVAL) {
    schedule.frequency = CRON_FREQUENCY_INTERVAL;
  } else if (normalized.schedule_type === CRON_SCHEDULE_TYPE_EVENT) {
    schedule.frequency = CRON_FREQUENCY_EVENT;
  } else if (normalized.schedule_type === CRON_SCHEDULE_TYPE_WEBHOOK) {
    schedule.frequency = CRON_FREQUENCY_WEBHOOK;
  } else if (normalized.schedule_type === CRON_SCHEDULE_TYPE_EMAIL) {
    schedule.frequency = CRON_FREQUENCY_EMAIL;
  }
  return schedule;
}

// The planner fields a cron expression corresponds to. Only plain numbers,
// weekday lists and ranges, and `*` are recognized; anything else (steps,
// months, day of month combined with weekdays) is `custom` with default fields.
export function cronScheduleFields(expression) {
  const fields = defaultScheduleFields();
  const custom = { ...fields, frequency: CRON_FREQUENCY_CUSTOM };
  const parts = asText(expression).trim().split(/\s+/);
  if (parts.length !== 5) {
    return custom;
  }

  const [minutePart, hourPart, dayPart, monthPart, weekdayPart] = parts;
  const minute = cronNumber(minutePart, 0, 59);
  if (minute === null || monthPart !== '*') {
    return custom;
  }
  if (hourPart === '*') {
    return dayPart === '*' && weekdayPart === '*'
      ? { ...fields, frequency: CRON_FREQUENCY_HOURLY, minute: String(minute) }
      : custom;
  }

  const hour = cronNumber(hourPart, 0, 23);
  if (hour === null) {
    return custom;
  }
  const time = `${pad2(hour)}:${pad2(minute)}`;
  if (dayPart === '*' && weekdayPart === '*') {
    return { ...fields, frequency: CRON_FREQUENCY_DAILY, time };
  }
  if (dayPart === '*') {
    const weekdays = parseCronWeekdays(weekdayPart);
    return weekdays
      ? { ...fields, frequency: CRON_FREQUENCY_WEEKLY, time, weekdays }
      : custom;
  }
  const monthDay = weekdayPart === '*' ? cronNumber(dayPart, 1, 31) : null;
  return monthDay === null
    ? custom
    : {
        ...fields,
        frequency: CRON_FREQUENCY_MONTHLY,
        time,
        month_day: String(monthDay),
      };
}

// The cron expression the planner fields describe, or '' while they are
// incomplete (no time, no weekday, a day or minute out of range). Only the
// planner frequencies build an expression; the others return ''.
export function buildCronExpression(values) {
  const frequency = values?.frequency;
  if (frequency === CRON_FREQUENCY_HOURLY) {
    const minute = cronNumber(asText(values.minute).trim(), 0, 59);
    return minute === null ? '' : `${minute} * * * *`;
  }
  if (!PLANNER_FREQUENCIES.has(frequency)) {
    return '';
  }

  const time = parseTimeOfDay(values.time);
  if (!time) {
    return '';
  }
  const prefix = `${time.minute} ${time.hour}`;
  if (frequency === CRON_FREQUENCY_DAILY) {
    return `${prefix} * * *`;
  }
  if (frequency === CRON_FREQUENCY_WEEKLY) {
    const weekdays = formatCronWeekdays(values.weekdays);
    return weekdays ? `${prefix} * * ${weekdays}` : '';
  }
  const monthDay = cronNumber(asText(values.month_day).trim(), 1, 31);
  return monthDay === null ? '' : `${prefix} ${monthDay} * *`;
}

// Apply a planner edit to the form. `patch` holds changed planner fields
// (`frequency`, `time`, `minute`, `weekdays`, `month_day`, `interval_value`,
// `interval_unit`) or, for `custom`, `cron_expression`. The persisted fields
// (`schedule_type`, `cron_expression`) follow, so dirty tracking and payloads
// only ever see the effective schedule.
export function updateCronSchedule(formValues, patch) {
  const previousFrequency = formValues.frequency;
  Object.assign(formValues, patch);
  const frequency = formValues.frequency;

  // A one-time schedule runs exactly once: its hidden repeat limit is 1, and
  // it returns to unlimited when the schedule becomes recurring again.
  if (frequency === CRON_FREQUENCY_ONCE && previousFrequency !== frequency) {
    formValues.repeat = '1';
  } else if (
    (previousFrequency === CRON_FREQUENCY_ONCE &&
      frequency !== previousFrequency) ||
    frequency === CRON_FREQUENCY_EVENT
  ) {
    formValues.repeat = '';
  }

  if (['task', 'startup', 'event'].includes(frequency)) {
    formValues.schedule_type = frequency;
    if (frequency === 'task' && previousFrequency !== frequency) {
      formValues.prompt = '';
      formValues.delivery_kind = 'none';
    }
    return;
  }
  if (frequency === CRON_FREQUENCY_ONCE) {
    formValues.schedule_type = CRON_SCHEDULE_TYPE_ONCE;
    return;
  }
  if (frequency === CRON_FREQUENCY_INTERVAL) {
    formValues.schedule_type = CRON_SCHEDULE_TYPE_INTERVAL;
    return;
  }
  if (frequency === CRON_FREQUENCY_WEBHOOK) {
    formValues.schedule_type = CRON_SCHEDULE_TYPE_WEBHOOK;
    return;
  }
  if (frequency === CRON_FREQUENCY_EMAIL) {
    formValues.schedule_type = CRON_SCHEDULE_TYPE_EMAIL;
    return;
  }

  formValues.schedule_type = CRON_SCHEDULE_TYPE_CRON;
  if (frequency !== CRON_FREQUENCY_CUSTOM) {
    formValues.cron_expression = buildCronExpression(formValues);
    return;
  }
  // A hand-edited expression keeps the planner fields in step, so switching
  // back to a planner frequency starts from the same time and days.
  const parsed = cronScheduleFields(formValues.cron_expression);
  if (parsed.frequency !== CRON_FREQUENCY_CUSTOM) {
    formValues.time = parsed.time;
    formValues.minute = parsed.minute;
    formValues.weekdays = parsed.weekdays;
    formValues.month_day = parsed.month_day;
  }
}

// The interval the form describes, in seconds; 0 while it is incomplete.
export function cronIntervalSeconds(formValues) {
  const unitSeconds = CRON_INTERVAL_UNIT_SECONDS[formValues?.interval_unit];
  return unitSeconds
    ? positiveInteger(formValues?.interval_value) * unitSeconds
    : 0;
}

export function intervalFormFields(seconds) {
  if (!Number.isInteger(seconds) || seconds <= 0) {
    return { interval_value: '1', interval_unit: 'hours' };
  }
  for (const unit of ['days', 'hours']) {
    const unitSeconds = CRON_INTERVAL_UNIT_SECONDS[unit];
    if (seconds % unitSeconds === 0) {
      return {
        interval_value: String(seconds / unitSeconds),
        interval_unit: unit,
      };
    }
  }
  return {
    interval_value: String(Math.round(seconds / 60)),
    interval_unit: 'minutes',
  };
}

// An event job runs at its event's start or end, shifted by a signed offset
// in minutes. Forms edit it as an edge (start, end), a direction (before, at,
// after) and an amount in one unit (m, h, d); `automation.create` and `automation.update`
// take it as event time text such as `start - 30m`.
export const EVENT_TIME_UNIT_MINUTES = { m: 1, h: 60, d: 1440 };
const MAX_EVENT_OFFSET_MINUTES = 31 * 1440;

// The form fields of an event edge and offset, in the largest whole unit.
export function eventTimeFields(edge, offsetMinutes) {
  const offset = Number.isInteger(offsetMinutes) ? offsetMinutes : 0;
  const minutes = Math.abs(offset);
  const unit = minutes % 1440 === 0 ? 'd' : minutes % 60 === 0 ? 'h' : 'm';
  return {
    event_edge: edge === 'end' ? 'end' : 'start',
    event_direction: offset < 0 ? 'before' : offset > 0 ? 'after' : 'at',
    event_amount: minutes
      ? String(minutes / EVENT_TIME_UNIT_MINUTES[unit])
      : '30',
    event_unit: minutes ? unit : 'm',
  };
}

// The event time text the form fields describe, or '' while the amount is
// missing or the offset exceeds 31 days.
export function eventTimeText(fields) {
  const edge = fields?.event_edge === 'end' ? 'end' : 'start';
  const direction = fields?.event_direction;
  if (direction !== 'before' && direction !== 'after') {
    return edge;
  }
  const amount = positiveInteger(fields.event_amount);
  const unitMinutes = EVENT_TIME_UNIT_MINUTES[fields.event_unit];
  if (
    !amount ||
    !unitMinutes ||
    amount * unitMinutes > MAX_EVENT_OFFSET_MINUTES
  ) {
    return '';
  }
  const sign = direction === 'before' ? '-' : '+';
  return `${edge} ${sign} ${amount}${fields.event_unit}`;
}

function cronNumber(value, min, max) {
  if (!/^\d{1,2}$/.test(value)) {
    return null;
  }
  const number = Number(value);
  return number >= min && number <= max ? number : null;
}

function parseCronWeekdays(value) {
  const days = new Set();
  for (const part of value.split(',')) {
    const range = /^(\d)(?:-(\d))?$/.exec(part);
    if (!range) {
      return null;
    }
    const first = Number(range[1]);
    const last = range[2] === undefined ? first : Number(range[2]);
    if (last > 7 || last < first) {
      return null;
    }
    // croniter expands an explicit equal-ended range (1-1) to the whole
    // week. A single number (1) still selects only that weekday.
    if (range[2] !== undefined && first === last) {
      for (const day of CRON_WEEKDAYS) days.add(day);
      continue;
    }
    for (let day = first; day <= last; day += 1) {
      days.add(day % 7);
    }
  }
  return CRON_WEEKDAYS.filter((day) => days.has(day));
}

// Ascending cron weekday numbers with runs of three or more as ranges, so
// Monday to Friday reads `1-5`.
function formatCronWeekdays(weekdays) {
  const days = [...new Set(Array.isArray(weekdays) ? weekdays : [])]
    .filter((day) => Number.isInteger(day) && day >= 0 && day <= 6)
    .sort((left, right) => left - right);
  const groups = [];
  for (const day of days) {
    const group = groups.at(-1);
    if (group && day === group[1] + 1) {
      group[1] = day;
    } else {
      groups.push([day, day]);
    }
  }
  return groups
    .flatMap(([first, last]) => {
      if (last - first >= 2) return [`${first}-${last}`];
      return first === last ? [String(first)] : [String(first), String(last)];
    })
    .join(',');
}

function parseTimeOfDay(value) {
  const match = /^(\d{1,2}):(\d{2})$/.exec(asText(value).trim());
  if (!match) {
    return null;
  }
  const hour = Number(match[1]);
  const minute = Number(match[2]);
  return hour <= 23 && minute <= 59 ? { hour, minute } : null;
}

function pad2(value) {
  return String(value).padStart(2, '0');
}

// Human-readable plain-text description of a cron expression, e.g.
// "0 9 * * 1-5" → "At 09:00, Monday through Friday". Returns '' for empty or
// unparseable expressions so callers can hide the preview instead of showing
// a parser error.
export function describeCronExpression(expression) {
  const normalized = asText(expression).trim();
  if (!normalized) {
    return '';
  }

  try {
    return cronstrue.toString(normalized, { use24HourTimeFormat: true });
  } catch {
    return '';
  }
}

export function normalizeScheduleType(value) {
  if (
    value === 'task' ||
    value === 'startup' ||
    value === CRON_SCHEDULE_TYPE_INTERVAL ||
    value === CRON_SCHEDULE_TYPE_EVENT ||
    value === CRON_SCHEDULE_TYPE_WEBHOOK ||
    value === CRON_SCHEDULE_TYPE_EMAIL
  ) {
    return value;
  }
  return value === CRON_SCHEDULE_TYPE_ONCE
    ? CRON_SCHEDULE_TYPE_ONCE
    : CRON_SCHEDULE_TYPE_CRON;
}

export function positiveInteger(value) {
  const normalized = Number(asText(value).trim());
  return Number.isInteger(normalized) && normalized > 0 ? normalized : 0;
}

export function deriveScheduleDescription(
  scheduleType,
  cronExpression,
  intervalSeconds,
  runAt,
  systemTimezone,
) {
  if (scheduleType === CRON_SCHEDULE_TYPE_CRON) {
    return cronExpression;
  }
  if (scheduleType === CRON_SCHEDULE_TYPE_INTERVAL) {
    return formatInterval(intervalSeconds);
  }
  if (
    scheduleType === CRON_SCHEDULE_TYPE_EVENT ||
    scheduleType === CRON_SCHEDULE_TYPE_WEBHOOK ||
    scheduleType === CRON_SCHEDULE_TYPE_EMAIL
  ) {
    return '';
  }

  return formatTimestamp(runAt, systemTimezone);
}

export function toDateTimeLocalInput(value, timezone = 'UTC') {
  if (!value) {
    return '';
  }

  const parsed = new Date(value);
  if (Number.isNaN(parsed.getTime())) {
    return '';
  }

  try {
    const parts = new Intl.DateTimeFormat('en-CA', {
      timeZone: timezone,
      year: 'numeric',
      month: '2-digit',
      day: '2-digit',
      hour: '2-digit',
      minute: '2-digit',
      hourCycle: 'h23',
    }).formatToParts(parsed);
    const part = (type) =>
      parts.find((entry) => entry.type === type)?.value ?? '';
    return `${part('year')}-${part('month')}-${part('day')}T${part('hour')}:${part('minute')}`;
  } catch {
    return '';
  }
}

export function formatTimestamp(value, timezone) {
  if (!value) {
    return '';
  }

  const parsed = new Date(value);
  if (Number.isNaN(parsed.getTime())) {
    return '';
  }

  try {
    return new Intl.DateTimeFormat('en-GB', {
      timeZone: timezone,
      year: 'numeric',
      month: 'short',
      day: '2-digit',
      hour: '2-digit',
      minute: '2-digit',
      hourCycle: 'h23',
      timeZoneName: 'short',
    }).format(parsed);
  } catch {
    return '';
  }
}

function formatInterval(seconds) {
  if (!Number.isInteger(seconds) || seconds < 60) {
    return '';
  }
  if (seconds % 86400 === 0) {
    return `every ${seconds / 86400}d`;
  }
  if (seconds % 3600 === 0) {
    return `every ${seconds / 3600}h`;
  }
  return `every ${seconds / 60}m`;
}
