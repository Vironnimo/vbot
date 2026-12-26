import { rpc, requirePlainObject } from './transport.js';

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
