import { parseAgentAddress } from '../agentAddress.js';
import { isRecord } from './sessionState.js';
import { resolveMoveActionFromResponse } from './addressing.js';

// The outcome a handled slash command asks Chat to present. Only a command
// sent in an existing Session can navigate: from a draft, the server answers
// navigation commands with a notice.
export function commandOutcome(
  response,
  agentAddress,
  { navigation = true } = {},
) {
  const action = response?.data?.navigation;
  if (
    response.output === 'action' &&
    ['open_side_chat', 'open_side_chat_draft'].includes(action?.kind) &&
    trimmedText(action.agent_id) &&
    trimmedText(action.session_id) &&
    (action.kind !== 'open_side_chat_draft' ||
      trimmedText(action.source_generation_id))
  ) {
    const { agent_id, project_id, session_id } = action;
    return {
      kind: 'side_chat',
      draft: action.kind === 'open_side_chat_draft',
      sourceGenerationId: action.source_generation_id,
      address: {
        agent_id,
        project_id,
        session_id,
        ...(trimmedText(action.generation_id)
          ? { generation_id: action.generation_id }
          : {}),
      },
      questionDraft: response.data.question_draft,
      reply: response.reply,
    };
  }
  if (
    response.output === 'action' &&
    action?.kind === 'open_extension_page' &&
    typeof action.extension === 'string' &&
    typeof action.page === 'string' &&
    typeof action.route === 'string'
  ) {
    return { kind: 'extension_page', navigation: action };
  }
  if (navigation) {
    const move = resolveMoveActionFromResponse(response);
    if (move) {
      return { kind: 'move', move, reply: response.reply };
    }
    const sessionSwitch = commandSwitchFromResponse(response);
    const { projectId } = parseAgentAddress(agentAddress);
    if (sessionSwitch && !projectId) {
      return { kind: 'switch', sessionSwitch, reply: response.reply };
    }
    // `/new` names no Session: the next conversation starts as a draft.
    if (
      response.data?.command === 'new' &&
      !trimmedText(response.data.session_id)
    ) {
      return { kind: 'draft', agentAddress, reply: response.reply };
    }
  }
  // `/model <value|reset>` captures the Agent's new Model on an existing
  // Session. Bare `/model` only reports it.
  const modelChange =
    response.data?.command === 'model' &&
    typeof response.data.model === 'string'
      ? { appliedModel: response.data.model }
      : {};
  if (response.output === 'transient') {
    return { kind: 'transient', reply: response.reply, ...modelChange };
  }
  return { kind: 'toast', reply: response.reply, ...modelChange };
}

function trimmedText(value) {
  return typeof value === 'string' ? value.trim() : '';
}

// The Session a draft's send created: a Run or queued response names it at
// its top level, a handled command at its top level or in its data.
export function createdSessionId(response) {
  if (!isRecord(response)) {
    return '';
  }
  return (
    trimmedText(response.session_id) ||
    (response.command_handled === true
      ? trimmedText(response.data?.session_id)
      : trimmedText(response.item?.session_id))
  );
}

function commandSwitchFromResponse(response) {
  const data = response?.data;
  const sessionId = trimmedText(data?.session_id);
  if (!sessionId || data.command !== 'handoff') {
    return null;
  }
  const targetAgentId = trimmedText(data.agent_id);
  return { sessionId, targetAgentId };
}
