import cronstrue from 'cronstrue';

import { formatAgentAddress, parseAgentAddress } from './agentAddress.js';
import { asText } from './values.js';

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

function intervalFormFields(seconds) {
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

// Where a job delivers each Run's final answer: nowhere, to vBot with a
// notification, or to a chat of one of the target Agent's Channels.
export const CRON_DELIVERY_NONE = 'none';
export const CRON_DELIVERY_APP = 'app';
export const CRON_DELIVERY_CHAT = 'chat';

// What a repeating job checks before each Run: nothing, a command or a URL.
// The Run starts only when the check's output changed, or at every due time
// with the output when the watch is `always`.
export const CRON_WATCH_NONE = 'none';
export const CRON_WATCH_COMMAND = 'command';
export const CRON_WATCH_URL = 'url';
const WATCH_KINDS = [CRON_WATCH_COMMAND, CRON_WATCH_URL];

export const CRON_STATUS_ACTIVE = 'active';
const CRON_STATUS_PAUSED = 'paused';
export const CRON_STATUS_COMPLETED = 'completed';
const CRON_STATUS_FAILED = 'failed';
export const CRON_STATUS_MISSED = 'missed';

export function createCronViewState() {
  return {
    agents: [],
    jobs: [],
    loadingAgents: false,
    loadingJobs: false,
    agentsError: '',
    jobsError: '',
    systemTimezone: 'UTC',
  };
}

export function createCronFormValues(
  job = null,
  systemTimezone = 'UTC',
  agents = [],
) {
  if (!job) {
    const schedule = defaultScheduleFields();
    return {
      id: '',
      name: '',
      startup_mode: 'once',
      prompt: '',
      schedule_type: CRON_SCHEDULE_TYPE_CRON,
      cron_expression: buildCronExpression(schedule),
      ...schedule,
      ...intervalFormFields(null),
      run_at: '',
      event_id: '',
      event_title: '',
      ...eventTimeFields('start', 0),
      repeat: '',
      ...cronSessionFields(),
      model_override: '',
      thinking_effort_override: '',
      original_run_overrides: {},
      permission_rules: null,
      original_permission_rules: null,
      notification_policy: 'all',
      ...deliveryFormFields({ kind: CRON_DELIVERY_APP }),
      ...watchFormFields(null),
      ...emailFormFields(null),
      original_run_at: '',
      system_timezone: systemTimezone,
    };
  }

  const normalized = normalizeCronJob(job, systemTimezone);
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

  return {
    id: normalized.id,
    name: normalized.name,
    prompt: normalized.prompt,
    schedule_type: normalized.schedule_type,
    cron_expression: normalized.cron_expression ?? '',
    ...schedule,
    ...intervalFormFields(normalized.interval_seconds),
    run_at: toDateTimeLocalInput(normalized.run_at, systemTimezone),
    event_id: normalized.event_id ?? '',
    event_title: normalized.event_title ?? '',
    ...eventTimeFields(normalized.event_edge, normalized.event_offset_minutes),
    repeat:
      normalized.remaining_runs === null
        ? ''
        : String(normalized.remaining_runs),
    ...cronSessionFields(normalized, agents),
    startup_mode: normalized.startup_mode ?? 'once',
    model_override: normalized.run_overrides?.model ?? '',
    thinking_effort_override: normalized.run_overrides?.thinking_effort ?? '',
    original_run_overrides: normalized.run_overrides ?? {},
    permission_rules: normalized.permission_rules,
    original_permission_rules: normalized.permission_rules,
    notification_policy: normalized.notification_policy,
    ...deliveryFormFields(normalized.delivery),
    ...watchFormFields(normalized.watch),
    ...emailFormFields(normalized.email),
    original_run_at: normalized.run_at ?? '',
    system_timezone: systemTimezone,
  };
}

function deliveryFormFields(delivery) {
  return {
    delivery_kind: delivery?.kind ?? CRON_DELIVERY_NONE,
    delivery_channel_id: delivery?.channel_id ?? '',
    delivery_platform: delivery?.platform ?? '',
    delivery_platform_target: delivery?.platform_target ?? '',
    delivery_thread_id: delivery?.thread_id ?? '',
  };
}

// The `delivery` param of `automation.create` and `automation.update` the form describes.
// Only a chat carries its Channel, chat and optional thread.
function cronDeliveryPayload(formValues) {
  const kind = normalizeDeliveryKind(formValues?.delivery_kind);
  if (kind !== CRON_DELIVERY_CHAT) {
    return { kind };
  }
  const payload = {
    kind,
    channel_id: requiredText(formValues?.delivery_channel_id),
    platform_target: requiredText(formValues?.delivery_platform_target),
  };
  const threadId = optionalText(formValues?.delivery_thread_id);
  const platform = optionalText(formValues?.delivery_platform);
  if (platform !== null) payload.platform = platform;
  if (threadId !== null) {
    payload.thread_id = threadId;
  }
  return payload;
}

function watchFormFields(watch) {
  return {
    watch_kind: watch?.kind ?? CRON_WATCH_NONE,
    watch_target: watch?.target ?? '',
    watch_always: watch?.always === true,
  };
}

// The senders are edited as one text of addresses and @domains.
function emailFormFields(email) {
  return {
    email_channel_id: email?.channel_id ?? '',
    email_senders: (email?.senders ?? []).join(', '),
    email_subject: email?.subject ?? '',
  };
}

// The addresses and @domains a senders text names, in its order.
export function emailSenders(text) {
  return asText(text)
    .split(/[\s,;]+/)
    .filter(Boolean);
}

// The `email` param of `automation.create` and `automation.update` the form describes:
// the email Channel and the filters it sets; null for another schedule.
function cronEmailPayload(formValues) {
  if (
    normalizeScheduleType(formValues?.schedule_type) !==
    CRON_SCHEDULE_TYPE_EMAIL
  ) {
    return null;
  }
  const email = { channel_id: requiredText(formValues?.email_channel_id) };
  const senders = emailSenders(formValues?.email_senders);
  if (senders.length) {
    email.senders = senders;
  }
  const subject = optionalText(formValues?.email_subject);
  if (subject !== null) {
    email.subject = subject;
  }
  return email;
}

// Only cron and interval schedules repeat at times of their own, so only
// they can check before each Run.
export function canWatch(scheduleType) {
  return (
    scheduleType === CRON_SCHEDULE_TYPE_CRON ||
    scheduleType === CRON_SCHEDULE_TYPE_INTERVAL
  );
}

// The `watch` param of `automation.create` and `automation.update` the form describes:
// `{command}` or `{url}` with `always` when every due time starts a Run, or
// null for none and for a schedule that cannot watch.
function cronWatchPayload(formValues) {
  const kind = formValues?.watch_kind;
  if (
    !WATCH_KINDS.includes(kind) ||
    !canWatch(normalizeScheduleType(formValues?.schedule_type))
  ) {
    return null;
  }
  const watch = { [kind]: requiredText(formValues?.watch_target) };
  if (formValues?.watch_always === true) {
    watch.always = true;
  }
  return watch;
}

export function applyAgentListResponse(state, result) {
  const rawAgents = Array.isArray(result?.agents) ? result.agents : [];
  state.agents = rawAgents
    .map((agent) => ({
      ...agent,
      id: asText(agent?.id),
      name: asText(agent?.name) || asText(agent?.id),
    }))
    .filter((agent) => agent.id.length > 0);
  return state.agents;
}

export function applyCronListResponse(state, result) {
  state.systemTimezone = optionalText(result?.system_timezone) ?? 'UTC';
  state.jobs = normalizeCronJobs(result?.jobs, state.systemTimezone);
  return state.jobs;
}

function normalizeCronJobs(jobs, systemTimezone = 'UTC') {
  const rawJobs = Array.isArray(jobs) ? jobs : [];
  return rawJobs.map((job) => normalizeCronJob(job, systemTimezone));
}

export function visibleCronJobs(jobs, systemTimezone = 'UTC') {
  return normalizeCronJobs(jobs, systemTimezone).sort(
    (a, b) => a.name.localeCompare(b.name) || a.id.localeCompare(b.id),
  );
}

// Values are compared as the payloads normalize them, so a draft that differs
// from the saved job only in surrounding whitespace or the spelling of its
// repeat count counts as saved; otherwise it would stay unsaved after every
// successful write.
export function cronFormFingerprint(formValues) {
  return JSON.stringify(cronFormSnapshot(formValues));
}

function cronFormSnapshot(formValues) {
  const values = formValues ?? {};
  const schedule = normalizeScheduleType(values.schedule_type);
  return {
    agent_id: requiredText(values.agent_id),
    expected_incarnation: values.expected_incarnation ?? null,
    name: requiredText(values.name),
    startup_mode:
      values.schedule_type === 'startup' ? values.startup_mode : null,
    prompt: requiredText(values.prompt),
    schedule_type: schedule,
    cron_expression:
      schedule === 'cron' ? requiredText(values.cron_expression) : '',
    interval_seconds:
      schedule === 'interval' ? cronIntervalSeconds(values) : null,
    run_at: schedule === 'once' ? requiredText(values.run_at) : '',
    event_id: schedule === 'event' ? requiredText(values.event_id) : '',
    event_time: schedule === 'event' ? eventTimeText(values) : '',
    repeat: schedule === 'event' ? '' : repeatFingerprint(values.repeat),
    session_id: requiredText(values.session_id),
    session_mode:
      values.session_mode ?? (values.session_id ? 'existing' : 'new'),
    working_project_choice: workingProjectChoice(values),
    run_overrides: cronRunOverrides(values),
    permission_rules: values.permission_rules ?? null,
    notification_policy: values.notification_policy ?? 'all',
    delivery: cronDeliveryPayload(values),
    watch: cronWatchPayload(values),
    email: cronEmailPayload(values),
  };
}

// A valid repeat count compares by its number; invalid input stays as typed,
// so it remains a change that validation reports.
function repeatFingerprint(value) {
  const text = requiredText(value);
  const count = positiveInteger(text);
  return count > 0 ? String(count) : text;
}

// Entering once explicitly sets one Run, even if the previous budget was
// already down to one. Leaving it restores the chosen recurring limit.
export function cronRepeatChanged(values, baseline) {
  return (
    (values.schedule_type === 'once') !== (baseline.schedule_type === 'once') ||
    repeatFingerprint(values.repeat) !== baseline.repeat
  );
}

function cronRunOverrides(values) {
  const overrides = {};
  if (optionalText(values.model_override))
    overrides.model = values.model_override.trim();
  const effort = optionalText(values.thinking_effort_override);
  if (effort) overrides.thinking_effort = effort;
  return overrides;
}

function agentIncarnation(agents, address) {
  return agents?.find((agent) => agent.id === address)?.created_at ?? null;
}

// Do not display a replacement as selected. Its option stays available so
// the user can explicitly choose it, including when the id is unchanged.
export function cronAgentSelection(values, agents) {
  const current = agentIncarnation(agents, values.agent_id);
  return current && current !== values.expected_incarnation
    ? ''
    : values.agent_id;
}

// Calendar and Automations both edit the same Session binding. An Automation's
// own conversation has no pinned id, just like a fresh Session for each Run.
export function cronSessionFields(job, agents = []) {
  const rule = job?.session_rule ?? (job?.session_id ? 'pinned' : 'new');
  const agentId = cronJobTarget(job);
  return {
    agent_id: agentId,
    expected_incarnation: agentIncarnation(agents, agentId),
    session_id: job?.session_id ?? '',
    session_mode: rule === 'pinned' ? 'existing' : rule,
    working_project_choice:
      rule !== 'pinned' &&
      !parseAgentAddress(agentId).projectId &&
      Object.hasOwn(job ?? {}, 'working_project_id')
        ? job.working_project_id === null
          ? 'workspace'
          : `project:${job.working_project_id}`
        : '',
  };
}

// A rename keeps the same Session and location. Move each address
// independently because the draft may already target another Agent.
export function renameCronAgent(values, baseline, oldId, newId) {
  if (values?.agent_id === oldId && !values.project_id) values.agent_id = newId;
  return baseline?.agent_id === oldId && !baseline.project_id
    ? { ...baseline, agent_id: newId }
    : baseline;
}

export function renameCronJob(job, oldId, newId) {
  if (job?.project_id || cronJobTarget(job) !== oldId) return job;
  return { ...job, agent_id: newId, target: newId };
}

// A response can predate a rename or already name the new owner of a reused
// id. Reread lists after a rename. Until then only follow the submitted
// Identity through its own aliases in a write acknowledgement.
export function trackCronRequest(submitted = null) {
  const aliases = new Set();
  let renamed = false;
  return {
    get renamed() {
      return renamed;
    },
    renameAgent(oldId, newId) {
      renamed = true;
      if (submitted?.agent_id === oldId && !submitted.project_id) {
        aliases.add(oldId);
        submitted.agent_id = newId;
      }
    },
    resolveJob(job) {
      const target = cronJobTarget(job);
      return aliases.has(target)
        ? renameCronJob(job, target, submitted.agent_id)
        : job;
    },
  };
}

// Another editor can change the binding during our save. Adopt the server's
// binding as a unit unless the user has already started choosing another one.
export function applySavedCronSession(values, submitted, job, agents) {
  const binding = cronSessionFields(job, agents);
  // A roster refresh may already show a different Agent under the same id.
  if (binding.agent_id === submitted.agent_id)
    binding.expected_incarnation = submitted.expected_incarnation;
  if (Object.keys(binding).every((key) => values[key] === submitted[key]))
    Object.assign(values, binding);
  return binding;
}

// The two modes that create Sessions share a location. A pinned Session
// and a Project Agent each determine their own location.
export function updateCronFormField(values, field, value, agents) {
  if (field === 'agent_id') {
    const incarnation = agentIncarnation(agents, value);
    if (
      values.agent_id === value &&
      values.expected_incarnation === incarnation
    )
      return;
    values.expected_incarnation = incarnation;
    values.session_id = '';
    values.session_mode = 'new';
    values.working_project_choice = '';
  } else if (values[field] === value) {
    return;
  } else if (field === 'session_mode') {
    values.session_id = '';
    if (value === 'existing' || values.session_mode === 'existing')
      values.working_project_choice = '';
  }
  values[field] = value;
}

function choosesWorkingProject(values) {
  return (
    values.session_mode !== 'existing' &&
    !values.session_id &&
    !parseAgentAddress(values.agent_id).projectId
  );
}

function workingProjectChoice(values) {
  return choosesWorkingProject(values)
    ? (values.working_project_choice ?? '')
    : '';
}

export function cronNeedsProjectChoice(values) {
  return choosesWorkingProject(values) && !values.working_project_choice;
}

// An old job may follow the Agent's default. Leave that binding untouched
// until the user actually chooses a location or changes the Session target.
export function cronKeepsDefaultProject(values, baseline) {
  return Boolean(
    baseline &&
    cronNeedsProjectChoice(values) &&
    !baseline.working_project_choice &&
    baseline.agent_id === values.agent_id &&
    baseline.expected_incarnation === values.expected_incarnation &&
    baseline.session_mode === values.session_mode,
  );
}

// The other editor may have retargeted the job since we opened it. Send
// the whole chosen binding on a change and leave it out on unrelated edits.
export function cronSessionPayload(values, baseline = null) {
  const choice = workingProjectChoice(values);
  if (
    baseline &&
    baseline.agent_id === values.agent_id &&
    baseline.expected_incarnation === values.expected_incarnation &&
    baseline.session_mode === values.session_mode &&
    baseline.session_id === values.session_id &&
    workingProjectChoice(baseline) === choice
  )
    return {};

  const payload = { agent_id: requiredText(values.agent_id) };
  if (
    values.expected_incarnation &&
    !parseAgentAddress(payload.agent_id).projectId
  )
    payload.expected_incarnation = values.expected_incarnation;
  const sessionId = optionalText(values.session_id);
  if (baseline || sessionId !== null) payload.session_id = sessionId;
  if (baseline || values.session_mode === 'same')
    payload.session_rule = sessionId
      ? 'pinned'
      : (values.session_mode ?? 'new');
  if (choice === 'workspace') payload.working_project_id = null;
  else if (choice.startsWith('project:'))
    payload.working_project_id = choice.slice(8);
  return payload;
}

function cronExecutionPayload(values, baseline = null) {
  const updating = Boolean(baseline);
  const payload = cronSessionPayload(values, baseline);
  if (
    values.schedule_type === 'startup' &&
    values.startup_mode !== baseline?.startup_mode
  )
    payload.startup_mode = values.startup_mode ?? 'once';
  // The job's own Permission Rules; null uses the Agent's.
  const rules = values.permission_rules ?? null;
  if (updating) {
    if (
      JSON.stringify(rules) !==
      JSON.stringify(values.original_permission_rules ?? null)
    )
      payload.permission_rules = rules;
  } else if (rules !== null) payload.permission_rules = rules;
  const overrides = cronRunOverrides(values);
  if (!updating) {
    if (Object.keys(overrides).length) payload.run_overrides = overrides;
    return payload;
  }
  const original = values.original_run_overrides ?? {};
  const patch = {};
  if ((overrides.model ?? null) !== (original.model ?? null)) {
    patch.model = overrides.model ?? null;
  }
  if (
    (overrides.thinking_effort ?? null) !== (original.thinking_effort ?? null)
  ) {
    patch.thinking_effort = overrides.thinking_effort ?? null;
  }
  if (Object.keys(patch).length) payload.run_overrides = patch;
  return payload;
}

export function buildCreateCronPayload(formValues) {
  const scheduleType = normalizeScheduleType(formValues?.schedule_type);

  const payload = {
    ...(scheduleType === 'task'
      ? {}
      : { prompt: requiredText(formValues?.prompt) }),
    schedule_type: scheduleType,
  };
  const name = optionalText(formValues?.name);
  if (name !== null) {
    payload.name = name;
  }

  if (scheduleType === CRON_SCHEDULE_TYPE_CRON) {
    payload.cron_expression = requiredText(formValues?.cron_expression);
  } else if (scheduleType === CRON_SCHEDULE_TYPE_INTERVAL) {
    payload.interval_seconds = cronIntervalSeconds(formValues);
  } else if (scheduleType === CRON_SCHEDULE_TYPE_EVENT) {
    payload.event_id = requiredText(formValues?.event_id);
    payload.event_time = eventTimeText(formValues);
  } else if (scheduleType === CRON_SCHEDULE_TYPE_ONCE) {
    payload.run_at = requiredText(formValues?.run_at);
  }
  // The event's occurrences drive an event job's repetition.
  const repeat = optionalPositiveInteger(formValues?.repeat);
  if (repeat !== null && scheduleType !== CRON_SCHEDULE_TYPE_EVENT) {
    payload.repeat = repeat;
  }

  payload.delivery = cronDeliveryPayload(formValues);
  payload.notification_policy = formValues.notification_policy ?? 'all';
  Object.assign(payload, cronExecutionPayload(formValues));
  const watch = cronWatchPayload(formValues);
  if (watch !== null) {
    payload.watch = watch;
  }
  const email = cronEmailPayload(formValues);
  if (email !== null) {
    payload.email = email;
  }

  return payload;
}

export function buildUpdateCronPayload(formValues, baseline = {}) {
  const draft = cronFormSnapshot(formValues);
  const payload = {
    id: formValues.id,
    ...cronExecutionPayload(formValues, baseline),
  };

  // A list read may still be in flight when the user saves. An unrelated
  // edit must leave newer server values (including the trigger) untouched.
  for (const key of ['name', 'prompt', 'notification_policy', 'delivery']) {
    if (key === 'prompt' && draft.schedule_type === 'task') continue;
    if (JSON.stringify(draft[key]) !== JSON.stringify(baseline[key]))
      payload[key] = draft[key];
  }

  const kindChanged = draft.schedule_type !== baseline.schedule_type;
  if (kindChanged) payload.schedule_type = draft.schedule_type;
  const timingFields = {
    cron: ['cron_expression'],
    interval: ['interval_seconds'],
    event: ['event_id', 'event_time'],
    once: ['run_at'],
  };
  for (const key of timingFields[draft.schedule_type] ?? []) {
    if (kindChanged || draft[key] !== baseline[key])
      payload[key] =
        key === 'run_at' ? resolveOnceRunAtValue(formValues) : draft[key];
  }
  // These triggers are whole-object replacements. Protect settings the
  // user left unchanged inside them with the server's edit precondition.
  for (const key of ['watch', 'email']) {
    if (key === 'email' && !draft.email && !baseline.email) continue;
    if (JSON.stringify(draft[key]) === JSON.stringify(baseline[key])) continue;
    payload[key] = draft[key];
    if (Object.hasOwn(baseline, key)) {
      payload.trigger_base ??= {};
      payload.trigger_base[key] = baseline[key];
    }
  }
  if (
    draft.schedule_type !== CRON_SCHEDULE_TYPE_EVENT &&
    cronRepeatChanged(formValues, baseline)
  )
    payload.repeat = optionalPositiveInteger(formValues.repeat);

  return payload;
}

function resolveOnceRunAtValue(formValues) {
  const runAt = requiredText(formValues?.run_at);
  const originalRunAt = optionalText(formValues?.original_run_at);
  const systemTimezone = optionalText(formValues?.system_timezone) ?? 'UTC';

  if (
    originalRunAt !== null &&
    runAt === toDateTimeLocalInput(originalRunAt, systemTimezone)
  ) {
    return originalRunAt;
  }

  return runAt;
}

function normalizeCronJob(job, systemTimezone = 'UTC') {
  const scheduleType = normalizeScheduleType(job?.schedule_type);
  const cronExpression = optionalText(job?.cron_expression);
  const intervalSeconds =
    Number.isInteger(job?.interval_seconds) && job.interval_seconds > 0
      ? job.interval_seconds
      : null;
  const runAt = optionalText(job?.run_at);
  const remainingRuns =
    Number.isInteger(job?.remaining_runs) && job.remaining_runs >= 0
      ? job.remaining_runs
      : null;
  const lastFiredAt = optionalText(job?.last_fired_at);
  const lastAttemptAt = optionalText(job?.last_attempt_at);
  const lastCompletedAt = optionalText(job?.last_completed_at);
  const nextFireAt = optionalText(job?.next_fire_at);
  const lastCheckedAt = optionalText(job?.last_checked_at);
  const lastChangedAt = optionalText(job?.last_changed_at);
  return {
    id: asText(job?.id),
    can_convert_to_reminder: job?.can_convert_to_reminder === true,
    reminder_fixed_timezone: optionalText(job?.reminder_fixed_timezone),
    // The form pre-fill and save round-trip key on the full outside address so a
    // project job preselects its `agent@project` dropdown option and writes the
    // address back to `automation.create/update` (not the bare id, which would silently
    // strip the project). `automation.list` formats `target` server-side; we fall back
    // to building it from `agent_id` + `project_id` if `target` is ever absent.
    agent_id: cronJobTarget(job),
    name: asText(job?.name) || asText(job?.prompt),
    prompt: asText(job?.prompt),
    schedule_type: scheduleType,
    cron_expression: cronExpression,
    interval_seconds: intervalSeconds,
    run_at: runAt,
    event_id: optionalText(job?.event_id),
    event_edge: job?.event_edge === 'end' ? 'end' : 'start',
    event_offset_minutes: Number.isInteger(job?.event_offset_minutes)
      ? job.event_offset_minutes
      : 0,
    // Null while the event is gone or unreadable.
    event_title: optionalText(job?.event_title),
    remaining_runs: remainingRuns,
    session_id: optionalText(job?.session_id),
    session_rule: job?.session_rule ?? (job?.session_id ? 'pinned' : 'new'),
    startup_mode: job?.startup_mode ?? null,
    ...(Object.hasOwn(job ?? {}, 'working_project_id')
      ? { working_project_id: optionalText(job.working_project_id) }
      : {}),
    run_overrides: job?.run_overrides ?? {},
    // The user's Permission Rules for the job's Runs, or null for the Agent's.
    permission_rules:
      job?.permission_rules && typeof job.permission_rules === 'object'
        ? job.permission_rules
        : null,
    notification_policy: job?.notification_policy ?? 'all',
    delivery: normalizeDelivery(job?.delivery),
    // What the job checks before each Run, or null.
    watch: normalizeWatch(job?.watch),
    status: normalizeStatus(job?.status),
    last_fired_at: lastFiredAt,
    last_attempt_at: lastAttemptAt,
    last_completed_at: lastCompletedAt,
    last_run_id: optionalText(job?.last_run_id),
    last_outcome: optionalText(job?.last_outcome),
    // The latest Run succeeded with nothing to report ([SILENT]).
    last_run_silent: job?.last_run_silent === true,
    // The latest answer that was not silent, or null.
    last_result: normalizeLastResult(job?.last_result, systemTimezone),
    last_error: optionalText(job?.last_error),
    delivery_progress: {
      waiting: Math.max(0, Number(job?.delivery_progress?.waiting) || 0),
      uncertain: Math.max(0, Number(job?.delivery_progress?.uncertain) || 0),
      platform_blocked: Math.max(
        0,
        Number(job?.delivery_progress?.platform_blocked) || 0,
      ),
      error: optionalText(job?.delivery_progress?.error),
      last_delivered_at: optionalText(
        job?.delivery_progress?.last_delivered_at,
      ),
      // Older messages evicted without delivery confirmation.
      dropped: Math.max(0, Number(job?.delivery_progress?.dropped) || 0),
    },
    // The latest alert no Run reports, until the user marks it read; or null.
    unread_alert: normalizeUnreadAlert(job?.unread_alert, systemTimezone),
    // The latest check, the latest change whose Run succeeded, and why the
    // latest check failed (null once a check succeeds again).
    last_checked_at: lastCheckedAt,
    last_changed_at: lastChangedAt,
    last_check_error: optionalText(job?.last_check_error),
    consecutive_failures: Number.isInteger(job?.consecutive_failures)
      ? job.consecutive_failures
      : 0,
    next_fire_at: nextFireAt,
    created_at: optionalText(job?.created_at),
    // A webhook job's URL and requests; null for another schedule.
    webhook: normalizeWebhook(job?.webhook, systemTimezone),
    // An email job's Channel, filters and mails; null for another schedule.
    email: normalizeEmail(job?.email, systemTimezone),
    schedule_description: deriveScheduleDescription(
      scheduleType,
      cronExpression,
      intervalSeconds,
      runAt,
      systemTimezone,
    ),
    last_attempt_at_display: formatTimestamp(lastAttemptAt, systemTimezone),
    last_fired_at_display: formatTimestamp(lastFiredAt, systemTimezone),
    last_completed_at_display: formatTimestamp(lastCompletedAt, systemTimezone),
    next_fire_at_display: formatTimestamp(nextFireAt, systemTimezone),
    last_checked_at_display: formatTimestamp(lastCheckedAt, systemTimezone),
    last_changed_at_display: formatTimestamp(lastChangedAt, systemTimezone),
  };
}

// `url` is null while the server's address is unknown, then `path` names
// the route; `reach` says who can call it (internet, network or computer).
// `waiting` requests wait for the next Run; `dropped` ones were dropped unseen
// since the last Run started. A normalized webhook stays as it is.
function normalizeWebhook(webhook, systemTimezone) {
  if (!webhook || typeof webhook !== 'object') {
    return null;
  }
  const lastReceivedAt = optionalText(webhook.last_received_at);
  return {
    url: optionalText(webhook.url),
    path: asText(webhook.path),
    reach: optionalText(webhook.reach),
    error: optionalText(webhook.error),
    last_received_at: lastReceivedAt,
    last_received_at_display: formatTimestamp(lastReceivedAt, systemTimezone),
    waiting: Number.isInteger(webhook.waiting) ? webhook.waiting : 0,
    dropped: Number.isInteger(webhook.dropped) ? webhook.dropped : 0,
  };
}

// `senders` are addresses or @domains, `subject` the text the subject
// contains, or null. `waiting` mails wait for the next Run; `dropped` ones
// were dropped unseen since the last Run started. A normalized email stays as
// it is.
function normalizeEmail(email, systemTimezone) {
  const channelId = optionalText(email?.channel_id);
  if (channelId === null) {
    return null;
  }
  const lastReceivedAt = optionalText(email.last_received_at);
  return {
    channel_id: channelId,
    senders: Array.isArray(email.senders)
      ? email.senders.map(asText).filter(Boolean)
      : [],
    subject: optionalText(email.subject),
    error: optionalText(email.error),
    last_received_at: lastReceivedAt,
    last_received_at_display: formatTimestamp(lastReceivedAt, systemTimezone),
    waiting: Number.isInteger(email.waiting) ? email.waiting : 0,
    dropped: Number.isInteger(email.dropped) ? email.dropped : 0,
  };
}

// `{command}` or `{url}` as `{kind, target, always}`; anything else is no
// watch. A normalized watch stays as it is, since listed jobs are normalized
// again.
function normalizeWatch(watch) {
  const always = watch?.always === true;
  if (WATCH_KINDS.includes(watch?.kind)) {
    const target = optionalText(watch.target);
    return target === null ? null : { kind: watch.kind, target, always };
  }
  for (const kind of WATCH_KINDS) {
    const target = optionalText(watch?.[kind]);
    if (target !== null) {
      return { kind, target, always };
    }
  }
  return null;
}

function normalizeDelivery(delivery) {
  const kind = normalizeDeliveryKind(delivery?.kind);
  if (kind !== CRON_DELIVERY_CHAT) {
    return { kind };
  }
  return {
    kind,
    channel_id: asText(delivery.channel_id),
    ...(optionalText(delivery.platform) !== null
      ? { platform: optionalText(delivery.platform) }
      : {}),
    platform_target: asText(delivery.platform_target),
    thread_id: optionalText(delivery.thread_id),
  };
}

function normalizeDeliveryKind(value) {
  return value === CRON_DELIVERY_APP || value === CRON_DELIVERY_CHAT
    ? value
    : CRON_DELIVERY_NONE;
}

function normalizeUnreadAlert(alert, systemTimezone) {
  const message = asText(alert?.message);
  if (!message) {
    return null;
  }
  const at = optionalText(alert?.at);
  return {
    message,
    at,
    kind: alert?.kind === 'delivery' ? 'delivery' : 'failure',
    at_display: formatTimestamp(at, systemTimezone),
  };
}

function normalizeLastResult(result, systemTimezone) {
  const text = asText(result?.text);
  if (!text) {
    return null;
  }
  const at = optionalText(result?.at);
  return {
    text,
    at,
    run_id: optionalText(result?.run_id),
    at_display: formatTimestamp(at, systemTimezone),
  };
}

function deriveScheduleDescription(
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

function toDateTimeLocalInput(value, timezone = 'UTC') {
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

function formatTimestamp(value, timezone) {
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

// The readable + savable target of a cron job. `automation.list` returns `target`
// already formatted as `agent@project` (bare `agent` for identity); we use it
// verbatim and only synthesize it from `agent_id`/`project_id` as a fallback so
// the view never has to format the address itself.
function cronJobTarget(job) {
  const target = optionalText(job?.target);
  if (target !== null) {
    return target;
  }

  const agentId = asText(job?.agent_id);
  const projectId = optionalText(job?.project_id);
  return formatAgentAddress(agentId, projectId);
}

// The combined identity + project agent dropdown lives in the shared
// `agentTargetOptions` module now that System Prompt previews reuse it. Cron
// keeps its historical builder names for its callers: the option VALUE is
// still the `agent@project` address (bare id for identity), so saving sends it
// straight through as the `automation.create/update` `agent_id`.
export {
  buildAgentTargetOptions as buildCronAgentOptions,
  buildAgentTargetDropdownOptions as buildCronAgentDropdownOptions,
} from './agentTargetOptions.js';

function normalizeScheduleType(value) {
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

function normalizeStatus(value) {
  if (
    value === CRON_STATUS_PAUSED ||
    value === CRON_STATUS_COMPLETED ||
    value === CRON_STATUS_FAILED ||
    value === CRON_STATUS_MISSED
  ) {
    return value;
  }

  return CRON_STATUS_ACTIVE;
}

function requiredText(value) {
  return asText(value).trim();
}

function positiveInteger(value) {
  const normalized = Number(asText(value).trim());
  return Number.isInteger(normalized) && normalized > 0 ? normalized : 0;
}

function optionalPositiveInteger(value) {
  const normalized = asText(value).trim();
  return normalized ? positiveInteger(normalized) : null;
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

function optionalText(value) {
  const normalized = asText(value).trim();
  return normalized ? normalized : null;
}
