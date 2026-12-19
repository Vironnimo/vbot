import {
  ApiClientError,
  RPC_ERROR_HTTP,
  RPC_ERROR_NETWORK,
  buildHttpUrl,
  rpc,
  agentProfileRpc,
  requireNonEmptyString,
  requirePlainObject,
  requireAgentMemoryMutation,
  requirePositiveInteger,
  requireMemoryScope,
} from './transport.js';
import { reportRefusedHttpResponse } from './accessLoss.js';
import { providerAccountPayload } from '../providerAccount.js';
import { trackSettingsResponse } from '../settingsResponseOrder.js';
import { WEBUI_BUILD_FILE, servedWebuiBuild } from '../webuiBuild.js';

export function getSettings(options = {}) {
  return trackSettingsResponse(
    rpc('settings.get', { include_timezones: false }, options),
  );
}

// Timezone names come from this server's tzdata and need one read per page.
// Retire a failed request so opening Preferences again or clicking Retry works.
let settingsTimezones;

export function listSettingsTimezones() {
  settingsTimezones ??= rpc('settings.timezones').catch((error) => {
    settingsTimezones = undefined;
    throw error;
  });
  return settingsTimezones;
}

export function listExtensionPages(options = {}) {
  return rpc('extensions.pages', {}, options);
}

export function listExtensionContributions(options = {}) {
  return rpc('extensions.contributions', {}, options);
}

export function invokeExtensionContribution(
  descriptor,
  operation,
  params = {},
) {
  return rpc('extensions.contribution_operation', {
    extension: descriptor.extension,
    id: descriptor.local_id,
    epoch: descriptor.epoch,
    operation,
    params,
  });
}

export function readExtensionContributionSources(requests, options = {}) {
  return rpc('extensions.contribution_sources', { requests }, options);
}

export function invokeExtensionPageService(
  extension,
  page,
  epoch,
  kind,
  name = '',
  params = {},
) {
  return rpc('extensions.page_service', {
    extension,
    page,
    epoch,
    kind,
    name,
    params,
  });
}

export function invokeExtensionPageOperation(
  name,
  operation,
  arguments_,
  page,
  options = {},
) {
  return rpc(
    'extensions.operation',
    { name, operation, arguments: arguments_, page },
    options,
  );
}

export function openExtensionPageRun(
  name,
  page,
  groupId,
  runId,
  afterSequence = 0,
  options = {},
) {
  return rpc(
    'extensions.page_run',
    {
      name,
      page,
      group_id: groupId,
      run_id: runId,
      after_sequence: afterSequence,
      ...(options.timeline === true ? { timeline: true } : {}),
      ...(options.timeline === true && options.childLimit
        ? { child_limit: options.childLimit }
        : {}),
    },
    options,
  );
}

export function cancelExtensionPageToolCall(
  name,
  page,
  groupId,
  runId,
  toolCallId,
) {
  return rpc('extensions.page_cancel_tool', {
    name,
    page,
    group_id: groupId,
    run_id: runId,
    tool_call_id: toolCallId,
  });
}

export function resolveExtensionPageSession(
  name,
  page,
  groupId,
  participantId,
  { interaction = false, generationId } = {},
) {
  return rpc('extensions.page_session', {
    name,
    page,
    group_id: groupId,
    participant_id: participantId,
    ...(interaction ? { interaction: true } : {}),
    ...(generationId ? { generation_id: generationId } : {}),
  });
}

export function prepareExtensionPageSession(
  name,
  page,
  target,
  draftKey,
  requestId,
) {
  return rpc('extensions.page_session_draft', {
    name,
    page,
    target,
    draft_key: draftKey,
    request_id: requestId,
  });
}

export function openExtensionPageSpecialist(name, page, profile, requestId) {
  return rpc('extensions.page_open_specialist', {
    name,
    page,
    profile,
    request_id: requestId,
  });
}

export function readExtensionPageHistory(
  name,
  page,
  groupId,
  participantId,
  query = {},
  options = {},
) {
  return rpc(
    'extensions.page_history',
    {
      name,
      page,
      group_id: groupId,
      participant_id: participantId,
      query,
    },
    options,
  );
}

// The steps before a history gap of one participant's Run
// (`chat.timeline_children` for an Extension page).
export function readExtensionPageTimelineChildren(
  name,
  page,
  groupId,
  participantId,
  { runId, before, historyGeneration, limit = 100 },
  options = {},
) {
  return rpc(
    'extensions.page_timeline_children',
    {
      name,
      page,
      group_id: groupId,
      participant_id: participantId,
      run_id: runId,
      before,
      history_generation: historyGeneration,
      limit,
    },
    options,
  );
}

// The complete arguments and result of one Tool row of a participant's Run
// (`chat.tool_call` for an Extension page).
export function readExtensionPageToolCall(
  name,
  page,
  groupId,
  participantId,
  { runId, toolId, historyGeneration },
  options = {},
) {
  return rpc(
    'extensions.page_tool_call',
    {
      name,
      page,
      group_id: groupId,
      participant_id: participantId,
      run_id: runId,
      tool_id: toolId,
      history_generation: historyGeneration,
    },
    options,
  );
}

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

// The semantic Recall index: its state, coverage, last error and costs.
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

export function getRecallIndexStatus(options = {}) {
  return rpc('recall.status', {}, options);
}

// Discards the current embeddings and indexes every Passage again; returns
// the resulting index status.
export function rebuildRecallIndex(options = {}) {
  return rpc('recall.rebuild_index', {}, options);
}

export function createDataSnapshot(reason = 'rpc', options = {}) {
  requireNonEmptyString(
    reason,
    'Snapshot reason must be a non-empty string',
    'data_store.snapshot_create',
  );
  return rpc('data_store.snapshot_create', { reason }, options);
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

export function updateSettings(settings, options = {}) {
  requirePlainObject(
    settings,
    'Settings update must be an object',
    'settings.update',
  );
  return trackSettingsResponse(
    rpc('settings.update', { ...settings, include_timezones: false }, options),
  );
}

export function setServiceKey(params = {}, options = {}) {
  requirePlainObject(
    params,
    'Service key payload must be an object',
    'settings.set_service_key',
  );
  return trackSettingsResponse(
    rpc(
      'settings.set_service_key',
      { ...params, include_timezones: false },
      options,
    ),
  );
}

// Named credentials of the server's Secret Store: `secrets.list` reports
// names, states and sources, never a value; a value enters only through
// `setCredential`.
export function listCredentials(options = {}) {
  return rpc('secrets.list', {}, options);
}

export function setCredential(name, value, options = {}) {
  requireNonEmptyString(
    name,
    'Credential name must be a non-empty string',
    'secrets.set',
  );
  requireNonEmptyString(
    value,
    'Credential value must be a non-empty string',
    'secrets.set',
  );
  return rpc('secrets.set', { name, value }, options);
}

export function unsetCredential(name, options = {}) {
  requireNonEmptyString(
    name,
    'Credential name must be a non-empty string',
    'secrets.unset',
  );
  return rpc('secrets.unset', { name }, options);
}

export function listAgentMemories(agentId, options = {}) {
  requireNonEmptyString(
    agentId,
    'Agent id must be a non-empty string',
    'memory.list',
  );
  return agentProfileRpc('memory.list', { agent_id: agentId }, options);
}

export function addAgentMemory(agentId, scope, content, options = {}) {
  requireAgentMemoryMutation(agentId, scope, content, 'memory.add');
  return agentProfileRpc(
    'memory.add',
    { agent_id: agentId, scope, content },
    options,
  );
}

function memoryEntryRpc(
  method,
  params,
  { expected_scope_version, ...options },
) {
  if (expected_scope_version !== undefined)
    params.expected_scope_version = expected_scope_version;
  return agentProfileRpc(method, params, options);
}

export function replaceAgentMemory(
  agentId,
  scope,
  entryId,
  content,
  options = {},
) {
  requireAgentMemoryMutation(agentId, scope, content, 'memory.replace');
  requirePositiveInteger(entryId, 'Memory entry id', 'memory.replace');
  return memoryEntryRpc(
    'memory.replace',
    { agent_id: agentId, scope, entry_id: entryId, content },
    options,
  );
}

export function removeAgentMemory(agentId, scope, entryId, options = {}) {
  requireNonEmptyString(
    agentId,
    'Agent id must be a non-empty string',
    'memory.remove',
  );
  requireMemoryScope(scope, 'memory.remove');
  requirePositiveInteger(entryId, 'Memory entry id', 'memory.remove');
  return memoryEntryRpc(
    'memory.remove',
    { agent_id: agentId, scope, entry_id: entryId },
    options,
  );
}

export function listProjectMemories(projectId, options = {}) {
  requireNonEmptyString(
    projectId,
    'Project id must be a non-empty string',
    'memory.list',
  );
  return rpc('memory.list', { project_id: projectId }, options);
}

export function addProjectMemory(projectId, content, options = {}) {
  requireNonEmptyString(
    projectId,
    'Project id must be a non-empty string',
    'memory.add',
  );
  requireNonEmptyString(
    content,
    'Memory content must be a non-empty string',
    'memory.add',
  );
  return rpc(
    'memory.add',
    { project_id: projectId, scope: 'project', content },
    options,
  );
}

export function replaceProjectMemory(
  projectId,
  entryId,
  content,
  options = {},
) {
  requireNonEmptyString(
    projectId,
    'Project id must be a non-empty string',
    'memory.replace',
  );
  requirePositiveInteger(entryId, 'Memory entry id', 'memory.replace');
  requireNonEmptyString(
    content,
    'Memory content must be a non-empty string',
    'memory.replace',
  );
  return memoryEntryRpc(
    'memory.replace',
    { project_id: projectId, scope: 'project', entry_id: entryId, content },
    options,
  );
}

export function removeProjectMemory(projectId, entryId, options = {}) {
  requireNonEmptyString(
    projectId,
    'Project id must be a non-empty string',
    'memory.remove',
  );
  requirePositiveInteger(entryId, 'Memory entry id', 'memory.remove');
  return memoryEntryRpc(
    'memory.remove',
    { project_id: projectId, scope: 'project', entry_id: entryId },
    options,
  );
}

export function listProjectMemoryHistory(projectId, options = {}) {
  requireNonEmptyString(
    projectId,
    'Project id must be a non-empty string',
    'memory.history',
  );
  return rpc('memory.history', { project_id: projectId }, options);
}

export function revertProjectMemory(projectId, revision, options = {}) {
  requireNonEmptyString(
    projectId,
    'Project id must be a non-empty string',
    'memory.revert',
  );
  requirePositiveInteger(revision, 'Memory revision', 'memory.revert');
  return rpc(
    'memory.revert',
    { project_id: projectId, revisions: [revision] },
    options,
  );
}

export function listProviderRoutingOptions(params = {}, options = {}) {
  requirePlainObject(
    params,
    'Provider routing filters must be an object',
    'provider.routing_options',
  );
  return rpc('provider.routing_options', params, options);
}

// Files of the directory an existing Session works in (`sessionId`), or the
// one a new Session of the Agent would work in: in `workingProjectId` when
// given (`null` names the Workspace), else in the Agent's default Project.
// `directory` (relative, '' = that root) also asks for its direct `entries`,
// ignored ones included; the recursive index may then come back empty.
export function listFiles(
  agentId,
  { sessionId = '', workingProjectId, sshDirectory, directory } = {},
  options = {},
) {
  requireNonEmptyString(
    agentId,
    'Agent id must be a non-empty string',
    'files.list',
  );
  const params = { agent_id: agentId };
  if (sessionId) {
    params.session_id = sessionId;
  } else if (sshDirectory) {
    params.ssh_directory = sshDirectory;
  } else if (workingProjectId !== undefined) {
    params.working_project_id = workingProjectId;
  }
  if (typeof directory === 'string') {
    params.directory = directory;
  }
  return rpc('files.list', params, options);
}

export function setProviderKey(params = {}, options = {}) {
  requirePlainObject(
    params,
    'Provider key payload must be an object',
    'provider.set_key',
  );
  return rpc('provider.set_key', params, options);
}

export function unsetProviderKey(params = {}, options = {}) {
  requirePlainObject(
    params,
    'Provider key payload must be an object',
    'provider.unset_key',
  );
  return rpc('provider.unset_key', params, options);
}

export function listCustomProviders(options = {}) {
  return rpc('provider.custom_list', {}, options);
}

export function saveCustomProvider(params = {}, options = {}) {
  requirePlainObject(
    params,
    'Custom Provider payload must be an object',
    'provider.custom_save',
  );
  return rpc('provider.custom_save', params, options);
}

export function deleteCustomProvider(params = {}, options = {}) {
  requirePlainObject(
    params,
    'Custom Provider delete payload must be an object',
    'provider.custom_delete',
  );
  return rpc('provider.custom_delete', params, options);
}

export function getProviderUsage(options = {}) {
  return rpc('provider.usage', {}, options);
}

export function getProviderUsageHistory(params = {}, options = {}) {
  return rpc('provider.usage_history', params, options);
}

export function clearProviderUsageHistory(options = {}) {
  return rpc('provider.usage_history.clear', {}, options);
}

export function listChannels(options = {}) {
  return rpc('channel.list', {}, options);
}

export function startTelegramSetup(params = {}, options = {}) {
  return rpc('channel.telegram.setup', params, options);
}

export function getPendingTelegramSetup(params, options = {}) {
  return rpc('channel.telegram.pending', params, options);
}

export function getTelegramSetup(params, options = {}) {
  return rpc('channel.telegram.status', params, options);
}

export function advanceTelegramSetup(params, options = {}) {
  return rpc('channel.telegram.step', params, options);
}

export function getTelegramDirectory(params, options = {}) {
  return rpc('channel.telegram.directory', params, options);
}

export function revokeTelegramChat(params, options = {}) {
  return rpc('channel.telegram.revoke', params, options);
}

export function getWhatsAppStatus(id, options = {}) {
  return rpc('channel.whatsapp.status', { id }, options);
}
export function setupWhatsApp(id, options = {}) {
  return rpc('channel.whatsapp.setup', { id }, options);
}
export function pairWhatsApp(id, reset = false, options = {}) {
  return rpc('channel.whatsapp.pair', { id, reset }, options);
}
export function selectWhatsAppAccount(id, choice, confirmation, options = {}) {
  return rpc('channel.whatsapp.account', { id, choice, confirmation }, options);
}

export function getChannelStatus(id, options = {}) {
  requireNonEmptyString(
    id,
    'Channel id must be a non-empty string',
    'channel.status',
  );
  return rpc('channel.status', { id }, options);
}

export function getChannelAccess(id, options = {}) {
  requireNonEmptyString(
    id,
    'Channel id must be a non-empty string',
    'channel.access.get',
  );
  return rpc('channel.access.get', { id }, options);
}

export function createChannel(params = {}, options = {}) {
  requirePlainObject(
    params,
    'Channel payload must be an object',
    'channel.create',
  );
  return rpc('channel.create', params, options);
}

export function updateChannel(params = {}, options = {}) {
  requirePlainObject(
    params,
    'Channel payload must be an object',
    'channel.update',
  );
  return rpc('channel.update', params, options);
}

export function enableChannel(id, options = {}) {
  requireNonEmptyString(
    id,
    'Channel id must be a non-empty string',
    'channel.enable',
  );
  return rpc('channel.enable', { id }, options);
}

export function disableChannel(id, options = {}) {
  requireNonEmptyString(
    id,
    'Channel id must be a non-empty string',
    'channel.disable',
  );
  return rpc('channel.disable', { id }, options);
}

export function setChannelMemberTools(id, accessScopeId, policy, options = {}) {
  requireNonEmptyString(
    id,
    'Channel id must be a non-empty string',
    'channel.member_tools.set',
  );
  return rpc(
    'channel.member_tools.set',
    {
      id,
      ...(accessScopeId === null ? {} : { access_scope_id: accessScopeId }),
      policy,
    },
    options,
  );
}

export function setChannelIdentity(id, userId, options = {}) {
  requireNonEmptyString(
    id,
    'Channel id must be a non-empty string',
    'channel.identity.set',
  );
  requireNonEmptyString(
    userId,
    'Channel user id must be a non-empty string',
    'channel.identity.set',
  );
  return rpc('channel.identity.set', { id, user_id: userId }, options);
}

export function grantChannelAdmin(id, accessScopeId, userId, options = {}) {
  return mutateChannelAdmin(
    'channel.admin.grant',
    id,
    accessScopeId,
    userId,
    options,
  );
}

export function revokeChannelAdmin(id, accessScopeId, userId, options = {}) {
  return mutateChannelAdmin(
    'channel.admin.revoke',
    id,
    accessScopeId,
    userId,
    options,
  );
}

function mutateChannelAdmin(method, id, accessScopeId, userId, options) {
  requireNonEmptyString(id, 'Channel id must be a non-empty string', method);
  requireNonEmptyString(
    accessScopeId,
    'Channel group id must be a non-empty string',
    method,
  );
  requireNonEmptyString(
    userId,
    'Channel user id must be a non-empty string',
    method,
  );
  return rpc(
    method,
    { id, access_scope_id: accessScopeId, user_id: userId },
    options,
  );
}

export function listExtensions(options = {}) {
  return rpc('extensions.list', {}, options);
}

export function extensionOperation(name, operation, args = {}, options = {}) {
  return rpc(
    'extensions.operation',
    { name, operation, arguments: args },
    options,
  );
}

export function listExtensionRequests(options = {}) {
  return rpc('extensions.requests', {}, options);
}

export function reloadExtensions(options = {}) {
  return rpc('extensions.reload', {}, options);
}

export function setExtensionSecret(params = {}, options = {}) {
  requirePlainObject(
    params,
    'Extension secret payload must be an object',
    'extensions.set_secret',
  );
  return rpc('extensions.set_secret', params, options);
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

// Reads the page of entries that start before byte offset `before` (a result's
// `next_before`); an older page has no stream cursor.
export function readOlderLogEntries(file, before, options = {}) {
  requireNonEmptyString(
    file,
    'Log file must be a non-empty string',
    'log.read',
  );
  requirePositiveInteger(before, 'Log offset', 'log.read');

  return rpc('log.read', { file, before }, options);
}

export function listClients(options = {}) {
  return rpc('client.list', {}, options);
}

export function deleteChannel(channelId, options = {}) {
  requireNonEmptyString(
    channelId,
    'Channel id must be a non-empty string',
    'channel.delete',
  );

  return rpc('channel.delete', { id: channelId }, options);
}

export async function connectProvider(
  providerId,
  connectionId,
  account = undefined,
  options = {},
) {
  return (options.rpc ?? rpc)(
    'provider.connect',
    providerAccountPayload(providerId, connectionId, account),
    options,
  );
}

export async function disconnectProvider(
  providerId,
  connectionId,
  account = undefined,
  options = {},
) {
  return (options.rpc ?? rpc)(
    'provider.disconnect',
    providerAccountPayload(providerId, connectionId, account),
    options,
  );
}

export function getProviderConnectionStatus(
  providerId,
  connectionId,
  { recheckRejected = false, ...options } = {},
) {
  return rpc(
    'provider.connection_status',
    {
      provider_id: providerId,
      connection_id: connectionId,
      ...(recheckRejected ? { recheck_rejected: true } : {}),
    },
    options,
  );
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
