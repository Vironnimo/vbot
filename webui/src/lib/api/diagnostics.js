import {
  rpc,
  ApiClientError,
  requireNonEmptyString,
  RPC_ERROR_HTTP,
  RPC_ERROR_NETWORK,
  buildHttpUrl,
  requirePositiveInteger,
} from './transport.js';
import { reportRefusedHttpResponse } from './accessLoss.js';
import { WEBUI_BUILD_FILE, servedWebuiBuild } from '../webuiBuild.js';

export function getDataStoreStatus({ noticesOnly = false, ...options } = {}) {
  return rpc(
    'data_store.status',
    noticesOnly ? { notices_only: true } : {},
    options,
  );
}

// Whether the server installation's update channel publishes a newer vBot:
// `{ installed, channel, checked_at, available: { version_id, version, label } | null, notes? }`.
export function getApplicationUpdateStatus(options = {}) {
  return rpc('application.update_status', {}, options);
}

export function getApplicationChangelog(options = {}) {
  return rpc('application.changelog', {}, options);
}

export function acknowledgeDataStoreIncident(incidentId, options = {}) {
  requireNonEmptyString(
    incidentId,
    'Recovery incident id must be a non-empty string',
    'data_store.incident_acknowledge',
  );
  return rpc(
    'data_store.incident_acknowledge',
    { incident_id: incidentId },
    options,
  );
}

// The server's background activity: `{ activities }`, the list that the
// `activity_status` event pushes on every change.
export function listBackgroundActivity(options = {}) {
  return rpc('activity.list', {}, options);
}

// Hides a finished, failed or restart entry for every client until its work
// runs again; returns `{ activities }`.
export function dismissBackgroundActivity(id, options = {}) {
  requireNonEmptyString(
    id,
    'Activity id must not be empty',
    'activity.dismiss',
  );
  return rpc('activity.dismiss', { id }, options);
}

// The semantic Recall index: its state, coverage, last error and costs.
export function getRecallIndexStatus(options = {}) {
  return rpc('recall.status', {}, options);
}

// Discards the current embeddings and indexes every Passage again; returns
// the resulting index status.
export function rebuildRecallIndex(options = {}) {
  return rpc('recall.rebuild_index', {}, options);
}

// The WebUI build the server serves now, read past the browser cache; null
// when the served files name none.
export async function getServedWebuiBuild(options = {}) {
  const fetchFunction = options.fetch ?? globalThis.fetch;
  let response;
  try {
    response = await fetchFunction(
      buildHttpUrl(`/${WEBUI_BUILD_FILE}`, options.baseUrl),
      { cache: 'no-store', signal: options.signal },
    );
  } catch (error) {
    throw new ApiClientError(
      RPC_ERROR_NETWORK,
      'The served WebUI build could not be read',
      { cause: error },
    );
  }
  if (response.status === 404 || response.status === 410) return null;
  if (!response.ok) {
    await reportRefusedHttpResponse(response);
    throw new ApiClientError(
      RPC_ERROR_HTTP,
      'The served WebUI build could not be read',
      {
        status: response.status,
      },
    );
  }
  try {
    return servedWebuiBuild(await response.json());
  } catch (error) {
    // The server answers an unknown path with the page itself.
    if (error?.name === 'SyntaxError') return null;
    throw new ApiClientError(
      RPC_ERROR_NETWORK,
      'The served WebUI build could not be read',
      { cause: error },
    );
  }
}

// One Statistics report: the requested `sections` (all without them) over
// `since`/`until`, with calendar days in the IANA `timezone`.
export function getStatisticsReport(
  {
    since,
    until,
    timezone,
    sections,
    period,
    usage_detail,
    sparse_usage_series,
  } = {},
  options = {},
) {
  const params = {};
  if (since) params.since = since;
  if (until) params.until = until;
  if (period !== undefined) params.period = period;
  if (usage_detail !== undefined) params.usage_detail = usage_detail;
  if (sparse_usage_series !== undefined)
    params.sparse_usage_series = sparse_usage_series;
  if (timezone) params.timezone = timezone;
  if (Array.isArray(sections) && sections.length > 0) {
    params.sections = [...sections];
  }
  return rpc('statistics.report', params, options);
}

export function getStatisticsPeriod(options = {}) {
  return rpc('statistics.period', {}, options);
}

export function startStatisticsPeriod(options = {}) {
  return rpc('statistics.period.start', {}, options);
}

export function clearStatisticsPeriod(options = {}) {
  return rpc('statistics.period.clear', {}, options);
}

// The usage of one Session's own Runs (`session`), of its Sub-Agents' Runs at
// every depth (`subagents`) and both (`total`), in the report Totals shape.
export function getStatisticsSessionUsage(agentId, sessionId, options = {}) {
  return rpc(
    'statistics.session_usage',
    { agent_id: agentId, session_id: sessionId },
    options,
  );
}

export function getStatisticsRunActivity(params, options = {}) {
  return rpc('statistics.run_activity', params, options);
}

export function listLogs(options = {}) {
  return rpc('log.list', {}, options);
}

export function readLogFile(file, options = {}) {
  requireNonEmptyString(
    file,
    'Log file must be a non-empty string',
    'log.read',
  );

  return rpc('log.read', { file }, options);
}

// Anchor the offset to the file that supplied the newest page.
export function readOlderLogEntries(file, before, { cursor, ...options } = {}) {
  requireNonEmptyString(
    file,
    'Log file must be a non-empty string',
    'log.read',
  );
  requirePositiveInteger(before, 'Log offset', 'log.read');

  return rpc('log.read', { file, before, cursor }, options);
}

export function listClients(options = {}) {
  return rpc('client.list', {}, options);
}

export function debugStatus(options = {}) {
  return rpc('debug.status', {}, options);
}

export function debugTraceList(options = {}) {
  return rpc('debug.trace_list', {}, options);
}

export function debugTraceGet(traceId, options = {}) {
  requireNonEmptyString(
    traceId,
    'Trace id must be a non-empty string',
    'debug.trace_get',
  );

  return rpc('debug.trace_get', { trace_id: traceId }, options);
}

export function debugTraceClear(options = {}) {
  return rpc('debug.trace_clear', {}, options);
}

export function debugSpeechList(options = {}) {
  return rpc('debug.speech_list', {}, options);
}

export function debugSpeechClear(options = {}) {
  return rpc('debug.speech_clear', {}, options);
}

export function debugModelProbe(providerId, connectionId, options = {}) {
  requireNonEmptyString(
    providerId,
    'Provider id must be a non-empty string',
    'debug.model_probe',
  );

  requireNonEmptyString(
    connectionId,
    'Connection id must be a non-empty string',
    'debug.model_probe',
  );

  return rpc(
    'debug.model_probe',
    { provider_id: providerId, connection_id: connectionId },
    options,
  );
}
