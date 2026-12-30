import { activeLocaleTag, t } from '$lib/i18n.js';
import { parseAgentAddress } from '$lib/agentAddress.js';
import {
  CRON_DELIVERY_APP,
  CRON_DELIVERY_CHAT,
  CRON_DELIVERY_NONE,
  CRON_FREQUENCY_CUSTOM,
  CRON_FREQUENCY_DAILY,
  CRON_FREQUENCY_HOURLY,
  CRON_FREQUENCY_INTERVAL,
  CRON_FREQUENCY_MONTHLY,
  CRON_FREQUENCY_ONCE,
  CRON_FREQUENCY_WEEKLY,
  CRON_FREQUENCY_EMAIL,
  CRON_STATUS_ACTIVE,
  CRON_SCHEDULE_TYPE_EVENT,
  CRON_SCHEDULE_TYPE_INTERVAL,
  CRON_SCHEDULE_TYPE_ONCE,
  CRON_SCHEDULE_TYPE_WEBHOOK,
  CRON_SCHEDULE_TYPE_EMAIL,
  CRON_STATUS_COMPLETED,
  CRON_STATUS_MISSED,
  CRON_WATCH_COMMAND,
  CRON_WATCH_NONE,
  CRON_WATCH_URL,
  CRON_WEEKDAYS,
  cronKeepsDefaultProject,
  cronNeedsProjectChoice,
  cronSessionPayload,
  cronScheduleFields,
  describeCronExpression,
} from '$lib/cronView.js';
import { formatRelativeTime } from '$lib/timeText.js';
import { CARD_ICONS } from './cardIcons.js';

const DAY_MS = 86400000;

// An applied change clears the submitted draft even when storage needs attention.
export function reportCronChange(onToast, result, { title, id } = {}) {
  if (result?.durability_warning) {
    const target = result.event?.id ?? result.id ?? id;
    onToast({
      title: title ?? t('cron.messages.applied'),
      message: t('cron.messages.durabilityWarning', { id: target }),
      variant: 'warn',
      key: 'cron-durability-' + target,
      autoDismiss: false,
    });
  } else if (title) {
    onToast({ title, variant: 'success' });
  }
}

export function displayValue(value) {
  return value || t('cron.notAvailable');
}

export function cronSessionError(values, baseline) {
  const target = cronSessionPayload(values, baseline);
  if (
    target.agent_id &&
    !parseAgentAddress(target.agent_id).projectId &&
    !target.expected_incarnation
  )
    return t('cron.form.agentPlaceholder');
  if (values.session_mode === 'existing' && !values.session_id)
    return t('cron.execution.chooseSession');
  if (
    cronNeedsProjectChoice(values) &&
    !cronKeepsDefaultProject(values, baseline)
  )
    return t('cron.execution.chooseProject');
  return '';
}

export function sessionModeOptions() {
  return [
    { value: 'new', label: t('cron.execution.newSession') },
    { value: 'same', label: t('automation.sameSession') },
    { value: 'existing', label: t('sessionPicker.choice') },
  ];
}

export function triggerOptions() {
  const time = t('automation.time');
  const events = t('automation.events');
  return [
    {
      value: CRON_FREQUENCY_ONCE,
      label: t('cron.frequency.once'),
      secondaryLabel: t('automation.onceHelp'),
      group: time,
    },
    {
      value: CRON_FREQUENCY_INTERVAL,
      label: t('cron.frequency.interval'),
      secondaryLabel: t('automation.intervalHelp'),
      group: time,
    },
    {
      value: 'cron',
      label: t('automation.recurringSchedule'),
      secondaryLabel: t('automation.scheduleHelp'),
      group: time,
    },
    {
      value: 'event',
      label: t('automation.calendar'),
      secondaryLabel: t('automation.calendarHelp'),
      group: time,
    },
    {
      value: CRON_FREQUENCY_EMAIL,
      label: t('cron.frequency.email'),
      secondaryLabel: t('automation.emailHelp'),
      group: events,
    },
    {
      value: 'webhook',
      label: t('automation.webhook'),
      secondaryLabel: t('automation.webhookHelp'),
      group: events,
    },
    {
      value: 'task',
      label: t('automation.program'),
      secondaryLabel: t('automation.programHelp'),
      group: t('automation.programGroup'),
    },
    {
      value: 'startup',
      label: t('automation.startup'),
      secondaryLabel: t('automation.startupHelp'),
      group: t('automation.server'),
    },
  ];
}

export function frequencyOptions() {
  return [
    { value: CRON_FREQUENCY_HOURLY, label: t('cron.frequency.hourly') },
    { value: CRON_FREQUENCY_DAILY, label: t('cron.frequency.daily') },
    { value: CRON_FREQUENCY_WEEKLY, label: t('cron.frequency.weekly') },
    { value: CRON_FREQUENCY_MONTHLY, label: t('cron.frequency.monthly') },
    { value: CRON_FREQUENCY_CUSTOM, label: t('cron.frequency.custom') },
  ];
}

// Who can send requests to a webhook job's URL, as a sentence.
export function webhookReachText(reach) {
  if (reach === 'internet') return t('cron.webhook.reach.internet');
  if (reach === 'network') return t('cron.webhook.reach.network');
  if (reach === 'computer') return t('cron.webhook.reach.computer');
  return '';
}

// An email job's latest mail and the mails it holds for its next Run.
export function emailMailsText(job, timezone, now = new Date()) {
  const email = job?.email;
  if (email?.error) return email.error;
  if (!email?.last_received_at) {
    return t('cron.email.noMail');
  }
  const parts = [compactTimestamp(email.last_received_at, timezone, now)];
  if (email.waiting === 1) {
    parts.push(t('cron.email.waitingOne'));
  } else if (email.waiting > 1) {
    parts.push(t('cron.email.waitingMany', { count: email.waiting }));
  }
  if (email.dropped === 1) {
    parts.push(t('cron.webhook.droppedOne'));
  } else if (email.dropped > 1) {
    parts.push(t('cron.webhook.droppedMany', { count: email.dropped }));
  }
  return parts.join(' · ');
}

// A webhook job's latest request and the requests it holds for its next
// Run, such as "Today 10:00 · 2 requests wait for the next Run".
export function webhookRequestsText(job, timezone, now = new Date()) {
  const webhook = job?.webhook;
  if (webhook?.error) return webhook.error;
  if (!webhook?.last_received_at) {
    return t('cron.webhook.noRequest');
  }
  const parts = [compactTimestamp(webhook.last_received_at, timezone, now)];
  if (webhook.waiting === 1) {
    parts.push(t('cron.webhook.waitingOne'));
  } else if (webhook.waiting > 1) {
    parts.push(t('cron.webhook.waitingMany', { count: webhook.waiting }));
  }
  if (webhook.dropped === 1) {
    parts.push(t('cron.webhook.droppedOne'));
  } else if (webhook.dropped > 1) {
    parts.push(t('cron.webhook.droppedMany', { count: webhook.dropped }));
  }
  return parts.filter(Boolean).join(' · ');
}

// Where a job's answers go, vBot first as the form's default.
export function deliveryKindOptions(programTask = false) {
  return [
    { value: CRON_DELIVERY_APP, label: t('cron.deliveryKind.app') },
    { value: CRON_DELIVERY_CHAT, label: t('cron.deliveryKind.chat') },
    {
      value: CRON_DELIVERY_NONE,
      label: programTask
        ? t('automation.callerOnly')
        : t('cron.deliveryKind.none'),
    },
  ];
}

// Where a saved job's answers go, in words: "vBot", "Not delivered" or the
// chat with its thread and Channel.
export function deliverySummary(job) {
  const delivery = job?.delivery;
  if (delivery?.kind === CRON_DELIVERY_APP) {
    return t('cron.delivery.app');
  }
  if (delivery?.kind !== CRON_DELIVERY_CHAT) {
    return job?.schedule_type === 'task'
      ? t('automation.callerOnly')
      : t('cron.delivery.none');
  }
  if (delivery.thread_id) {
    return t('cron.delivery.chatThread', {
      chat: delivery.platform_target,
      thread: delivery.thread_id,
      channel: delivery.channel_id,
    });
  }
  return t('cron.delivery.chat', {
    chat: delivery.platform_target,
    channel: delivery.channel_id,
  });
}

// What a repeating job checks before each Run; running every time first as
// the form's default.
export function watchKindOptions() {
  return [
    { value: CRON_WATCH_NONE, label: t('cron.watchKind.none') },
    { value: CRON_WATCH_COMMAND, label: t('cron.watchKind.command') },
    { value: CRON_WATCH_URL, label: t('cron.watchKind.url') },
  ];
}

// When a watching job starts a Run: only on a change, the default, or at
// every due time.
export function watchRunsOptions() {
  return [
    { value: 'on_change', label: t('cron.watchRuns.onChange') },
    { value: 'always', label: t('cron.watchRuns.always') },
  ];
}

export function intervalUnitOptions() {
  return [
    { value: 'minutes', label: t('cron.form.intervalUnit.minutes') },
    { value: 'hours', label: t('cron.form.intervalUnit.hours') },
    { value: 'days', label: t('cron.form.intervalUnit.days') },
  ];
}

// The choices of an event job's time: before, at or after the event's start
// or end, by an amount in minutes, hours or days.
export function eventDirectionOptions() {
  return [
    { value: 'before', label: t('cron.eventTime.before') },
    { value: 'at', label: t('cron.eventTime.at') },
    { value: 'after', label: t('cron.eventTime.after') },
  ];
}

export function eventUnitOptions() {
  return [
    { value: 'm', label: t('cron.form.intervalUnit.minutes') },
    { value: 'h', label: t('cron.form.intervalUnit.hours') },
    { value: 'd', label: t('cron.form.intervalUnit.days') },
  ];
}

export function eventEdgeOptions() {
  return [
    { value: 'start', label: t('cron.eventTime.start') },
    { value: 'end', label: t('cron.eventTime.end') },
  ];
}

// When an event job runs, in words: "At start", "30 minutes before start",
// "1 day after end".
export function eventTimeLabel(edge, offsetMinutes) {
  const end = edge === 'end';
  const offset = Number.isInteger(offsetMinutes) ? offsetMinutes : 0;
  if (offset === 0) {
    return end ? t('cron.eventTime.atEnd') : t('cron.eventTime.atStart');
  }
  const amount = eventAmountText(Math.abs(offset));
  if (offset < 0) {
    return end
      ? t('cron.eventTime.beforeEnd', { amount })
      : t('cron.eventTime.beforeStart', { amount });
  }
  return end
    ? t('cron.eventTime.afterEnd', { amount })
    : t('cron.eventTime.afterStart', { amount });
}

function eventAmountText(minutes) {
  if (minutes % 1440 === 0) {
    const count = minutes / 1440;
    return count === 1
      ? t('cron.eventTime.day')
      : t('cron.eventTime.days', { count });
  }
  if (minutes % 60 === 0) {
    const count = minutes / 60;
    return count === 1
      ? t('cron.eventTime.hour')
      : t('cron.eventTime.hours', { count });
  }
  return minutes === 1
    ? t('cron.eventTime.minute')
    : t('cron.eventTime.minutes', { count: minutes });
}

// Monday-first weekday toggles: cron day number, short label, full name.
export function weekdayOptions() {
  return CRON_WEEKDAYS.map((day) => ({
    day,
    short: weekdayName(day, 'short'),
    long: weekdayName(day, 'long'),
  }));
}

// A readable sentence for a cron expression. Planner shapes get their own
// wording; anything else falls back to the generic description, then to the
// expression itself.
// `short` names weekdays in their short form ("Every Mon and Thu at 10:10")
// for compact places such as a row's details card.
export function describeCron(expression, { short = false } = {}) {
  const fields = cronScheduleFields(expression);
  if (fields.frequency === CRON_FREQUENCY_HOURLY) {
    return t('cron.schedule.hourly', {
      minute: fields.minute.padStart(2, '0'),
    });
  }
  if (fields.frequency === CRON_FREQUENCY_DAILY) {
    return t('cron.schedule.daily', { time: fields.time });
  }
  if (fields.frequency === CRON_FREQUENCY_WEEKLY) {
    return describeWeekly(fields.weekdays, fields.time, short);
  }
  if (fields.frequency === CRON_FREQUENCY_MONTHLY) {
    return t('cron.schedule.monthly', {
      day: fields.month_day,
      time: fields.time,
    });
  }
  return describeCronExpression(expression) || String(expression ?? '').trim();
}

export function describeInterval(seconds) {
  if (!Number.isInteger(seconds) || seconds <= 0) {
    return '';
  }
  if (seconds % 86400 === 0) {
    const count = seconds / 86400;
    return count === 1
      ? t('cron.schedule.everyDay')
      : t('cron.schedule.everyDays', { count });
  }
  if (seconds % 3600 === 0) {
    const count = seconds / 3600;
    return count === 1
      ? t('cron.schedule.everyHour')
      : t('cron.schedule.everyHours', { count });
  }
  const count = Math.round(seconds / 60);
  return count === 1
    ? t('cron.schedule.everyMinute')
    : t('cron.schedule.everyMinutes', { count });
}

export function scheduleSummary(job, { short = false } = {}) {
  if (!job) {
    return t('cron.notAvailable');
  }

  if (job.schedule_type === 'startup')
    return job.startup_mode === 'always'
      ? t('automation.everyStart')
      : t('automation.startOnce');
  if (job.schedule_type === 'task') return t('automation.program');
  if (job.schedule_type === CRON_SCHEDULE_TYPE_ONCE) {
    return t('cron.schedule.once');
  }
  if (job.schedule_type === CRON_SCHEDULE_TYPE_INTERVAL) {
    return displayValue(describeInterval(job.interval_seconds));
  }
  if (job.schedule_type === CRON_SCHEDULE_TYPE_WEBHOOK) {
    return t('cron.schedule.webhook');
  }
  if (job.schedule_type === CRON_SCHEDULE_TYPE_EMAIL) {
    return t('cron.schedule.email', {
      channel: job.email?.channel_id || t('cron.notAvailable'),
    });
  }
  if (job.schedule_type === CRON_SCHEDULE_TYPE_EVENT) {
    // A gone or unreadable event is named by its id.
    return t('cron.schedule.event', {
      title: job.event_title || job.event_id || t('cron.notAvailable'),
      timing: eventTimeLabel(job.event_edge, job.event_offset_minutes),
    });
  }

  return displayValue(describeCron(job.cron_expression, { short }));
}

// The exact value behind the readable cadence: the cron expression, or the
// one-time instant. Intervals and event jobs have nothing further to show.
export function scheduleTechnicalValue(job) {
  if (job?.schedule_type === CRON_SCHEDULE_TYPE_ONCE) {
    return job.run_at ? job.schedule_description : '';
  }
  if (
    job?.schedule_type === CRON_SCHEDULE_TYPE_INTERVAL ||
    job?.schedule_type === CRON_SCHEDULE_TYPE_EVENT ||
    job?.schedule_type === CRON_SCHEDULE_TYPE_WEBHOOK ||
    job?.schedule_type === CRON_SCHEDULE_TYPE_EMAIL
  ) {
    return '';
  }

  return job?.cron_expression ?? '';
}

// A short, list-friendly time in the schedule timezone: Today/Tomorrow/
// Yesterday with the time, a weekday within the coming week, otherwise the
// date (with the time only for upcoming instants of the current year).
export function compactTimestamp(value, timezone, now = new Date()) {
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) {
    return '';
  }
  const zone = timezone || 'UTC';
  const time = formatInZone(date, zone, {
    hour: '2-digit',
    minute: '2-digit',
    hourCycle: 'h23',
  });
  const dayOffset = Math.round(
    (zonedDayStart(date, zone) - zonedDayStart(now, zone)) / DAY_MS,
  );
  if (dayOffset === 0) return t('cron.time.today', { time });
  if (dayOffset === 1) return t('cron.time.tomorrow', { time });
  if (dayOffset === -1) return t('cron.time.yesterday', { time });

  const sameYear =
    formatInZone(date, zone, { year: 'numeric' }) ===
    formatInZone(now, zone, { year: 'numeric' });
  if (dayOffset > 1 && dayOffset < 7) {
    return `${formatInZone(date, zone, { weekday: 'short' })} ${time}`;
  }
  const day = formatInZone(date, zone, {
    day: 'numeric',
    month: 'short',
    ...(sameYear ? {} : { year: 'numeric' }),
  });
  return dayOffset > 0 && sameYear ? `${day}, ${time}` : day;
}

// The clock time of an instant in `timezone`, such as `21:00`.
export function clockTime(value, timezone) {
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return '';
  return formatInZone(date, timezone || 'UTC', {
    hour: '2-digit',
    minute: '2-digit',
    hourCycle: 'h23',
  });
}

// The local calendar date of an instant in `timezone` as `YYYY-MM-DD`, the key
// that groups instants by day.
export function localDateKey(value, timezone) {
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return '';
  return new Date(zonedDayStart(date, timezone || 'UTC'))
    .toISOString()
    .slice(0, 10);
}

// A day heading for an instant: Today, Tomorrow, Yesterday, else its weekday
// and date.
export function dayHeading(value, timezone, now = new Date()) {
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return '';
  const zone = timezone || 'UTC';
  const offset = Math.round(
    (zonedDayStart(date, zone) - zonedDayStart(now, zone)) / DAY_MS,
  );
  if (offset === 0) return t('cron.day.today');
  if (offset === 1) return t('cron.day.tomorrow');
  if (offset === -1) return t('cron.day.yesterday');
  const sameYear =
    formatInZone(date, zone, { year: 'numeric' }) ===
    formatInZone(now, zone, { year: 'numeric' });
  return formatInZone(date, zone, {
    weekday: 'long',
    day: 'numeric',
    month: 'long',
    ...(sameYear ? {} : { year: 'numeric' }),
  });
}

export function headerStatusVisible(job) {
  return isTerminalJob(job) || job?.status === 'failed';
}

function describeWeekly(weekdays, time, short = false) {
  const days = new Set(weekdays);
  if (days.size === 5 && [1, 2, 3, 4, 5].every((day) => days.has(day))) {
    return t('cron.schedule.weekdays', { time });
  }
  if (days.size === 2 && days.has(0) && days.has(6)) {
    return t('cron.schedule.weekends', { time });
  }
  if (days.size === 7) {
    return t('cron.schedule.daily', { time });
  }
  const style = short || weekdays.length > 2 ? 'short' : 'long';
  const names = weekdays.map((day) => weekdayName(day, style));
  return t('cron.schedule.weekly', { days: formatList(names), time });
}

function weekdayName(cronDay, style) {
  // 2023-01-01 was a Sunday, so cron day N is January 1 + N.
  return new Intl.DateTimeFormat(activeLocaleTag(), {
    weekday: style,
    timeZone: 'UTC',
  }).format(new Date(Date.UTC(2023, 0, 1 + cronDay)));
}

function formatList(items) {
  try {
    return new Intl.ListFormat(activeLocaleTag(), {
      style: 'long',
      type: 'conjunction',
    }).format(items);
  } catch {
    return items.join(', ');
  }
}

function formatInZone(date, timeZone, options) {
  try {
    return new Intl.DateTimeFormat(activeLocaleTag(), {
      ...options,
      timeZone,
    }).format(date);
  } catch {
    return '';
  }
}

// UTC milliseconds of the calendar day `date` falls on in `timeZone`, so two
// instants compare by their local dates.
function zonedDayStart(date, timeZone) {
  try {
    const parts = new Intl.DateTimeFormat('en-CA', {
      timeZone,
      year: 'numeric',
      month: '2-digit',
      day: '2-digit',
    }).formatToParts(date);
    const part = (type) =>
      Number(parts.find((entry) => entry.type === type)?.value);
    return Date.UTC(part('year'), part('month') - 1, part('day'));
  } catch {
    return Date.UTC(
      date.getUTCFullYear(),
      date.getUTCMonth(),
      date.getUTCDate(),
    );
  }
}

export function sessionSummary(job) {
  if (job?.session_rule === 'same') return t('automation.sameSession');
  return job?.session_id ? job.session_id : t('cron.detail.newSessionEachRun');
}

export function lastResultSupport(job) {
  if (!job?.last_completed_at_display) {
    return waitingText(job);
  }

  return job.last_completed_at_display;
}

// What a job without a Run waits for: its first due time, for a watching
// job the first change its check finds, for a webhook job its first request.
function waitingText(job) {
  if (['task', CRON_SCHEDULE_TYPE_WEBHOOK].includes(job?.schedule_type)) {
    return t('cron.detail.waitingForRequest');
  }
  return job?.watch
    ? t('cron.detail.waitingForChange')
    : t('cron.detail.waitingForFirstRun');
}

// When a job runs next: its next due time, or for an active webhook or email
// job the next request or matching mail.
export function nextRunText(job) {
  if (job?.status === CRON_STATUS_ACTIVE) {
    if (job.schedule_type === 'startup') return t('automation.nextStart');
    if (['task', CRON_SCHEDULE_TYPE_WEBHOOK].includes(job.schedule_type)) {
      return t('cron.detail.nextRequest');
    }
    if (job.schedule_type === CRON_SCHEDULE_TYPE_EMAIL) {
      return t('cron.detail.nextMail');
    }
  }
  return displayValue(job?.next_fire_at_display);
}

export function remainingRunsLabel(job) {
  if (Number.isInteger(job?.remaining_runs)) return String(job.remaining_runs);
  if (job?.schedule_type === 'startup' && job.startup_mode === 'once')
    return job.status === 'completed' ? '0' : '1';
  return job?.remaining_runs === null ? t('cron.detail.unlimited') : '0';
}

export function statusLabel(status) {
  if (status === CRON_STATUS_ACTIVE) {
    return t('cron.status.active');
  }

  if (status === 'paused') {
    return t('cron.status.paused');
  }

  if (status === 'failed') {
    return t('cron.status.failed');
  }

  if (status === CRON_STATUS_MISSED) {
    return t('cron.status.missed');
  }

  return t('cron.status.completed');
}

export function statusChipVariant(job) {
  if (
    job.status === CRON_STATUS_ACTIVE &&
    job.last_outcome !== 'failed' &&
    job.last_outcome !== 'cancelled'
  ) {
    return 'success';
  }

  if (job.status === 'paused' || job.status === CRON_STATUS_MISSED) {
    return 'warn';
  }

  if (
    job.status === 'failed' ||
    job.last_outcome === 'failed' ||
    job.last_outcome === 'cancelled'
  ) {
    return 'error';
  }

  return 'neutral';
}

// `silent`: the successful Run had nothing to report and delivered nothing.
export function outcomeLabel(outcome, silent = false) {
  if (outcome === 'success') {
    return silent ? t('cron.outcome.silent') : t('cron.outcome.success');
  }
  if (outcome === 'failed') {
    return t('cron.outcome.failed');
  }
  if (outcome === 'cancelled') {
    return t('cron.outcome.cancelled');
  }
  if (outcome === 'missed') {
    return t('cron.outcome.missed');
  }
  if (outcome === 'unknown') {
    return t('cron.outcome.unknown');
  }
  return t('cron.notAvailable');
}

const STATUS_TONES = {
  active: 'success',
  paused: 'warning',
  missed: 'warning',
  failed: 'danger',
  completed: 'muted',
};

const OUTCOME_TONES = {
  success: 'success',
  failed: 'danger',
  cancelled: 'warning',
  missed: 'warning',
  unknown: 'muted',
};

const OUTCOME_ICONS = {
  success: CARD_ICONS.success,
  failed: CARD_ICONS.failed,
  cancelled: CARD_ICONS.warning,
  missed: CARD_ICONS.warning,
  unknown: CARD_ICONS.warning,
};

const TIME_TRIGGERS = new Set([
  'cron',
  CRON_SCHEDULE_TYPE_INTERVAL,
  CRON_SCHEDULE_TYPE_ONCE,
  CRON_SCHEDULE_TYPE_EVENT,
]);

// Details card beside a Schedule row. The state is a badge on the name; then
// icon lines in a fixed order, so the same fact sits at the same place on
// every card: the trigger with its exact cron expression at the end, the next
// Run, what a watching job checks and its last check, the last webhook
// request or email, the last result with the failure streak and last error,
// and under a hairline the target Agent with its Session and where answers
// go. Moments are compact in the schedule timezone ("Tomorrow 10:10"), the
// next Run adds its distance. `agentLabel` names the target.
export function scheduleRowDetails(
  job,
  { agentLabel = (target) => target, timezone = '', nowMs = Date.now() } = {},
) {
  const now = new Date(nowMs);
  const compact = (value) =>
    value ? compactTimestamp(value, timezone, now) : '';
  return {
    title: job.name,
    badge: {
      label: statusLabel(job.status),
      tone: STATUS_TONES[job.status] ?? 'muted',
    },
    rows: [
      {
        label: t('cron.card.trigger'),
        icon: TIME_TRIGGERS.has(job.schedule_type)
          ? CARD_ICONS.calendar
          : CARD_ICONS.trigger,
        value: scheduleSummary(job, { short: true }),
        aside: job.schedule_type === 'cron' ? job.cron_expression : '',
      },
      {
        label: t('cron.detail.nextFire'),
        icon: CARD_ICONS.next,
        ...nextRunLine(job, compact, nowMs),
      },
      {
        label: t('cron.card.watch'),
        icon: CARD_ICONS.watch,
        value: job.watch?.target ?? '',
        mono: true,
        note: job.watch
          ? job.watch.always
            ? t('cron.watchRuns.always')
            : t('cron.watchRuns.onChange')
          : '',
      },
      {
        label: t('cron.detail.lastCheck'),
        icon: CARD_ICONS.checked,
        value:
          job.watch && job.last_checked_at ? t('cron.detail.lastCheck') : '',
        trail: compact(job.last_checked_at),
        note: job.last_check_error
          ? t('cron.card.checkFailed', { error: job.last_check_error })
          : '',
        tone: job.last_check_error ? 'danger' : undefined,
      },
      {
        label: t('cron.webhook.lastRequest'),
        icon: CARD_ICONS.received,
        value: job.webhook?.last_received_at
          ? t('cron.webhook.lastRequest')
          : '',
        trail: compact(job.webhook?.last_received_at),
      },
      {
        label: t('cron.email.lastMail'),
        icon: CARD_ICONS.received,
        value: job.email?.last_received_at ? t('cron.email.lastMail') : '',
        trail: compact(job.email?.last_received_at),
      },
      lastResultLine(job, compact),
      {
        label: t('cron.detail.target'),
        icon: CARD_ICONS.agent,
        value: agentLabel(job.agent_id),
        trail: `${sessionPart(job)} · ${deliveryPart(job)}`,
        note: job.delivery_progress?.waiting
          ? t('cron.delivery.waiting', { count: job.delivery_progress.waiting })
          : '',
        divider: true,
      },
    ],
    placement: 'right',
  };
}

// When the job runs next: the next due time with its distance, or for an
// active job started from outside what starts it.
function nextRunLine(job, compact, nowMs) {
  if (
    job.status === CRON_STATUS_ACTIVE &&
    !TIME_TRIGGERS.has(job.schedule_type)
  ) {
    return { value: nextRunText(job) };
  }
  if (!job.next_fire_at) return { value: '' };
  return {
    value: compact(job.next_fire_at),
    trail: formatRelativeTime(job.next_fire_at, nowMs, { style: 'narrow' }),
  };
}

// How the last Run ended and when, with the failure streak and the last
// error; before the first Run, what the job waits for.
function lastResultLine(job, compact) {
  const line = {
    label: t('cron.detail.lastResult'),
    note: job.last_error || '',
  };
  if (!job.last_outcome) {
    return {
      ...line,
      icon: CARD_ICONS.waiting,
      value: waitingText(job),
      tone: 'muted',
    };
  }
  const failures = job.consecutive_failures ?? 0;
  return {
    ...line,
    icon: OUTCOME_ICONS[job.last_outcome] ?? CARD_ICONS.warning,
    value:
      job.last_outcome === 'failed' && failures > 1
        ? t('cron.card.failedStreak', { count: failures })
        : outcomeLabel(job.last_outcome, job.last_run_silent),
    trail: compact(job.last_completed_at),
    tone: OUTCOME_TONES[job.last_outcome],
  };
}

function sessionPart(job) {
  if (job.session_rule === 'same') return t('cron.card.sameSession');
  return job.session_id
    ? t('cron.card.inSession', { id: job.session_id })
    : t('cron.card.newSession');
}

function deliveryPart(job) {
  const task = job.schedule_type === 'task';
  const kind = job.delivery?.kind;
  if (kind !== CRON_DELIVERY_APP && kind !== CRON_DELIVERY_CHAT) {
    return task ? t('cron.card.toCaller') : t('cron.card.noDelivery');
  }
  const target = deliverySummary(job);
  return task
    ? t('cron.card.toCallerAndTarget', { target })
    : t('cron.card.deliversTo', { target });
}
export function isTerminalJob(job) {
  return (
    job?.status === CRON_STATUS_COMPLETED || job?.status === CRON_STATUS_MISSED
  );
}
