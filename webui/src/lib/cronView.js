import { parseAgentAddress } from './agentAddress.js';
import { asOptionalText as optionalText, asText } from './values.js';
import {
  CRON_DELIVERY_APP,
  CRON_DELIVERY_CHAT,
  CRON_DELIVERY_NONE,
  CRON_WATCH_NONE,
  WATCH_KINDS,
  cronJobTarget,
  normalizeCronJob,
  normalizeDeliveryKind,
} from './cronView/jobs.js';
import {
  CRON_SCHEDULE_TYPE_CRON,
  CRON_SCHEDULE_TYPE_EMAIL,
  CRON_SCHEDULE_TYPE_EVENT,
  CRON_SCHEDULE_TYPE_INTERVAL,
  CRON_SCHEDULE_TYPE_ONCE,
  buildCronExpression,
  cronIntervalSeconds,
  eventTimeFields,
  eventTimeText,
  intervalFormFields,
  normalizeScheduleType,
  positiveInteger,
  scheduleFormFields,
  toDateTimeLocalInput,
} from './cronView/schedule.js';

export {
  CRON_DELIVERY_APP,
  CRON_DELIVERY_CHAT,
  CRON_DELIVERY_NONE,
  CRON_STATUS_ACTIVE,
  CRON_STATUS_COMPLETED,
  CRON_STATUS_MISSED,
  CRON_WATCH_COMMAND,
  CRON_WATCH_NONE,
  CRON_WATCH_URL,
  applyAgentListResponse,
  applyCronListResponse,
  createCronViewState,
  visibleCronJobs,
} from './cronView/jobs.js';
export {
  CRON_FREQUENCY_CUSTOM,
  CRON_FREQUENCY_DAILY,
  CRON_FREQUENCY_EMAIL,
  CRON_FREQUENCY_EVENT,
  CRON_FREQUENCY_HOURLY,
  CRON_FREQUENCY_INTERVAL,
  CRON_FREQUENCY_MONTHLY,
  CRON_FREQUENCY_ONCE,
  CRON_FREQUENCY_WEBHOOK,
  CRON_FREQUENCY_WEEKLY,
  CRON_INTERVAL_UNIT_SECONDS,
  CRON_SCHEDULE_TYPE_CRON,
  CRON_SCHEDULE_TYPE_EMAIL,
  CRON_SCHEDULE_TYPE_EVENT,
  CRON_SCHEDULE_TYPE_INTERVAL,
  CRON_SCHEDULE_TYPE_ONCE,
  CRON_SCHEDULE_TYPE_WEBHOOK,
  CRON_WEEKDAYS,
  EVENT_TIME_UNIT_MINUTES,
  buildCronExpression,
  cronIntervalSeconds,
  cronScheduleFields,
  describeCronExpression,
  eventTimeFields,
  eventTimeText,
  updateCronSchedule,
} from './cronView/schedule.js';

// The combined identity + project agent dropdown lives in the shared
// `agentTargetOptions` module now that System Prompt previews reuse it. Cron
// keeps its historical builder names for its callers: the option VALUE is
// still the `agent@project` address (bare id for identity), so saving sends it
// straight through as the `automation.create/update` `agent_id`.
export {
  buildAgentTargetOptions as buildCronAgentOptions,
  buildAgentTargetDropdownOptions as buildCronAgentDropdownOptions,
} from './agentTargetOptions.js';

export function createCronFormValues(
  job = null,
  systemTimezone = 'UTC',
  agents = [],
) {
  if (!job) {
    const schedule = scheduleFormFields();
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
  const schedule = scheduleFormFields(normalized);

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

function requiredText(value) {
  return asText(value).trim();
}

function optionalPositiveInteger(value) {
  const normalized = asText(value).trim();
  return normalized ? positiveInteger(normalized) : null;
}
