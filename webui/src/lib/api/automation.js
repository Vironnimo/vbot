import {
  rpc,
  requireNonEmptyString,
  RPC_ERROR_INVALID_CLIENT_REQUEST,
  ApiClientError,
  requirePlainObject,
} from './transport.js';

export function listTerminals(options = {}) {
  return rpc('terminal.list', {}, options);
}

export function readTerminal(terminalId, options = {}) {
  return rpc('terminal.read', { terminal_id: terminalId }, options);
}

export function startTerminal(params = {}, options = {}) {
  return rpc('terminal.start', params, options);
}

export function killTerminal(terminalId, options = {}) {
  requireNonEmptyString(
    terminalId,
    'Terminal id must be a non-empty string',
    'terminal.kill',
  );
  return rpc('terminal.kill', { terminal_id: terminalId }, options);
}

export function forgetTerminal(terminalId, options = {}) {
  requireNonEmptyString(
    terminalId,
    'Terminal id must be a non-empty string',
    'terminal.forget',
  );
  return rpc('terminal.forget', { terminal_id: terminalId }, options);
}

export function createTerminalGroup(name, options = {}) {
  requireNonEmptyString(
    name,
    'Group name must be a non-empty string',
    'terminal.group.create',
  );
  return rpc('terminal.group.create', { name }, options);
}

export function renameTerminalGroup(groupId, name, options = {}) {
  requireNonEmptyString(
    groupId,
    'Group id must be a non-empty string',
    'terminal.group.rename',
  );
  requireNonEmptyString(
    name,
    'Group name must be a non-empty string',
    'terminal.group.rename',
  );
  return rpc('terminal.group.rename', { group_id: groupId, name }, options);
}

export function deleteTerminalGroup(groupId, options = {}) {
  requireNonEmptyString(
    groupId,
    'Group id must be a non-empty string',
    'terminal.group.delete',
  );
  return rpc('terminal.group.delete', { group_id: groupId }, options);
}

export function moveTerminal(terminalId, groupId, options = {}) {
  requireNonEmptyString(
    terminalId,
    'Terminal id must be a non-empty string',
    'terminal.move',
  );
  return rpc(
    'terminal.move',
    { terminal_id: terminalId, group_id: groupId || null },
    options,
  );
}

export function setTerminalGroupOrder(groupId, order, options = {}) {
  requireNonEmptyString(
    groupId,
    'Group id must be a non-empty string',
    'terminal.group.order',
  );
  if (!Array.isArray(order) || order.some((id) => typeof id !== 'string')) {
    throw new ApiClientError(
      RPC_ERROR_INVALID_CLIENT_REQUEST,
      'Terminal group order must be an array of terminal ids',
    );
  }
  return rpc('terminal.group.order', { group_id: groupId, order }, options);
}

export function listCronJobs(options = {}) {
  return rpc('automation.list', {}, options);
}

export function createCronJob(params = {}, options = {}) {
  return rpc('automation.create', params, options);
}

export function updateCronJob(params = {}, options = {}) {
  return rpc('automation.update', params, options);
}

export function convertCronToReminder(id, options = {}) {
  requireNonEmptyString(
    id,
    'Cron job id must be a non-empty string',
    'automation.convert_to_reminder',
  );
  return rpc('automation.convert_to_reminder', { id }, options);
}

export function deleteCronJob(id, options = {}) {
  requireNonEmptyString(
    id,
    'Cron job id must be a non-empty string',
    'automation.delete',
  );

  return rpc('automation.delete', { id }, options);
}

export function enableCronJob(id, options = {}) {
  requireNonEmptyString(
    id,
    'Cron job id must be a non-empty string',
    'automation.enable',
  );

  return rpc('automation.enable', { id }, options);
}

export function retryCronDelivery(id, { delivery, ...options } = {}) {
  requireNonEmptyString(
    id,
    'Cron job id must be a non-empty string',
    'automation.retry_delivery',
  );
  return rpc(
    'automation.retry_delivery',
    { id, ...(delivery ? { delivery } : {}) },
    options,
  );
}

// Marks a job's unread alert as read; returns the job.
export function acknowledgeCronAlert(id, options = {}) {
  requireNonEmptyString(
    id,
    'Cron job id must be a non-empty string',
    'automation.acknowledge_alert',
  );
  return rpc('automation.acknowledge_alert', { id }, options);
}

export function disableCronJob(id, options = {}) {
  requireNonEmptyString(
    id,
    'Cron job id must be a non-empty string',
    'automation.disable',
  );

  return rpc('automation.disable', { id }, options);
}

// The secret a webhook job's requests prove, with the job's `webhook`.
export function getCronWebhookSecret(id, options = {}) {
  requireNonEmptyString(
    id,
    'Cron job id must be a non-empty string',
    'automation.secret',
  );

  return rpc('automation.secret', { id }, options);
}

// Replace a webhook job's secret; requests with the old one are refused.
export function rotateCronWebhookSecret(id, options = {}) {
  requireNonEmptyString(
    id,
    'Cron job id must be a non-empty string',
    'automation.rotate_secret',
  );

  return rpc('automation.rotate_secret', { id }, options);
}

export function getCalendarWindow(params = {}, options = {}) {
  requirePlainObject(
    params,
    'Calendar window payload must be an object',
    'calendar.window',
  );
  requireNonEmptyString(
    params.from,
    'Calendar window start must be a non-empty string',
    'calendar.window',
  );
  requireNonEmptyString(
    params.to,
    'Calendar window end must be a non-empty string',
    'calendar.window',
  );

  return rpc('calendar.window', params, options);
}

export function createCalendarEvent(params = {}, options = {}) {
  requirePlainObject(
    params,
    'Calendar event payload must be an object',
    'calendar.create',
  );

  return rpc('calendar.create', params, options);
}

export function updateCalendarEvent(params = {}, options = {}) {
  requirePlainObject(
    params,
    'Calendar event payload must be an object',
    'calendar.update',
  );
  requireNonEmptyString(
    params.id,
    'Calendar event id must be a non-empty string',
    'calendar.update',
  );

  return rpc('calendar.update', params, options);
}

export function deleteCalendarEvent(id, options = {}) {
  requireNonEmptyString(
    id,
    'Calendar event id must be a non-empty string',
    'calendar.delete',
  );

  return rpc('calendar.delete', { id }, options);
}

export function loadCronActivity(options = {}) {
  return rpc('automation.activity', {}, options);
}

// Finished Runs of all Automations, newest start first; `failedOnly` keeps
// failed and interrupted Runs. Page with the returned `next_before`.
export function listRecentCronRuns(
  { before = null, limit = 20, failedOnly = false } = {},
  options = {},
) {
  const params = { limit };
  if (before !== null) params.before = before;
  if (failedOnly) params.failed_only = true;
  return rpc('automation.recent_runs', params, options);
}

// Run counts, the Runs of the last day, and the fires of the next day and week.
export function loadCronOverview(options = {}) {
  return rpc('automation.overview', {}, options);
}

export function listCronRuns(
  id,
  { before = null, limit = 5 } = {},
  options = {},
) {
  return rpc(
    'automation.runs',
    { id, limit, ...(before === null ? {} : { before }) },
    options,
  );
}

export function markCronRead(
  id,
  { read_through: through, alert_at: alertAt } = {},
  options = {},
) {
  return rpc(
    'automation.mark_read',
    {
      id,
      ...(through ? { through } : {}),
      ...(alertAt ? { alert_at: alertAt } : {}),
    },
    options,
  );
}
