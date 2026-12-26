import { isRecord } from './sessionState.js';
import { createdSessionId } from './outcomes.js';

// The workspace and Quick Chat use the same first-send receipt. A retired
// receipt acknowledges the input without naming a Session to reopen.
export async function submitNewSession(submit, scope, draft, content, options) {
  const { agentAddress } = draft;
  const response = await submit(
    `${scope}:${draft.key ?? `${agentAddress}::draft`}`,
    {
      agent_id: agentAddress,
      new_session: newSessionParams(draft),
      ...messageParams(content, options),
    },
  );
  return {
    response,
    sessionId:
      response?.session_available === false ? '' : createdSessionId(response),
    destination:
      response?.session_moved === true ? response.agent_id : agentAddress,
  };
}

// What a draft asks of its new Session: the Working Project it chose
// (`workingProjectId`, `null` for the Workspace; absent: the Agent's default
// Project) and the Agent overrides it holds (`agentOverrides`).
function newSessionParams(draft) {
  const params = {};
  if (draft.ephemeral === true) params.ephemeral = true;
  if (draft.permissionProfile)
    params.permission_profile = draft.permissionProfile;
  else if (draft.permissionRules)
    params.permission_rules = draft.permissionRules;
  if (typeof draft.refuseApprovals === 'boolean')
    params.refuse_approvals = draft.refuseApprovals;
  if (draft.fastMode === true) params.fast_mode = true;
  if (isRecord(draft.execution)) params.execution = draft.execution;
  if (draft.sshDirectory) {
    params.ssh_directory = draft.sshDirectory;
  } else if (draft.workingProjectId !== undefined) {
    params.working_project_id = draft.workingProjectId;
  }
  const overrides = Object.fromEntries(
    Object.entries(
      isRecord(draft.agentOverrides) ? draft.agentOverrides : {},
    ).filter(
      ([, value]) => value !== undefined && value !== null && value !== '',
    ),
  );
  if (Object.keys(overrides).length > 0) {
    params.agent_overrides = overrides;
  }
  return params;
}

function messageParams(content, options = {}) {
  const params = { content };
  if (options.inputOrigin) {
    params.input_origin = options.inputOrigin;
  }
  if (Array.isArray(options.fileMentions) && options.fileMentions.length > 0) {
    params.file_mentions = options.fileMentions;
    if (options.expectedFileRoot)
      params.expected_file_root = options.expectedFileRoot;
  }
  return params;
}

export function sessionInputParams(
  agentAddress,
  sessionId,
  content,
  options = {},
) {
  return {
    agent_id: agentAddress,
    session_id: sessionId,
    ...messageParams(content, options),
    ...(options.expectedGenerationId
      ? { expected_generation_id: options.expectedGenerationId }
      : {}),
    ...(options.uiContext ? { ui_context: options.uiContext } : {}),
    ...(options.widgetStates?.length
      ? { widget_states: options.widgetStates }
      : {}),
  };
}
