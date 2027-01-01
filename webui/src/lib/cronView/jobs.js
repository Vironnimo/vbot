import { formatAgentAddress } from '../agentAddress.js';
import { asOptionalText as optionalText, asText } from '../values.js';
import {
  deriveScheduleDescription,
  formatTimestamp,
  normalizeScheduleType,
} from './schedule.js';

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
export const WATCH_KINDS = [CRON_WATCH_COMMAND, CRON_WATCH_URL];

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
    jobsIncomplete: false,
    systemTimezone: 'UTC',
  };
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
  state.jobsIncomplete = result?.catalog_incomplete === true;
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

export function normalizeCronJob(job, systemTimezone = 'UTC') {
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
    can_convert_to_reminder:
      job?.can_convert_to_reminder === true &&
      Boolean(optionalText(job?.reminder_revision)),
    reminder_revision: optionalText(job?.reminder_revision),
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

export function normalizeDeliveryKind(value) {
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

// The readable + savable target of a cron job. `automation.list` returns `target`
// already formatted as `agent@project` (bare `agent` for identity); we use it
// verbatim and only synthesize it from `agent_id`/`project_id` as a fallback so
// the view never has to format the address itself.
export function cronJobTarget(job) {
  const target = optionalText(job?.target);
  if (target !== null) {
    return target;
  }

  const agentId = asText(job?.agent_id);
  const projectId = optionalText(job?.project_id);
  return formatAgentAddress(agentId, projectId);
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
