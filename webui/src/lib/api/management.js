import {
  agentProfileRpc,
  rpc,
  RPC_ERROR_INVALID_CLIENT_REQUEST,
  ApiClientError,
  requireNonEmptyString,
  requirePlainObject,
  permanentFlag,
  requireOrder,
} from './transport.js';

// `remember` lists the Session Grants to keep for the request's Session; the
// request's `session_grant` suggests them.
export function resolvePermissionApproval(
  id,
  decision,
  { remember, read_folder } = {},
) {
  const params = { id, decision };
  if (remember) params.remember = remember;
  if (read_folder) params.read_folder = read_folder;
  return rpc('permissions.resolve', params);
}

export async function listAgents(options = {}) {
  const { defaults, ...result } = await rpc(
    'agent.list',
    { compact: true },
    options,
  );
  if (!defaults) return result;
  return {
    ...result,
    agents: result.agents.map((agent) => ({
      ...defaults,
      ...agent,
    })),
  };
}

export function reorderAgents(agentIds, expectedRevision, options = {}) {
  requireOrder(agentIds, expectedRevision, 'Agent', 'agent.reorder');
  return rpc(
    'agent.reorder',
    { agent_ids: agentIds, expected_revision: expectedRevision },
    options,
  );
}

export function getAgent(id, options = {}) {
  requireNonEmptyString(id, 'Agent id must be a non-empty string', 'agent.get');
  return agentProfileRpc('agent.get', { id }, options);
}

// Drafts a description from the Agent's own files with its Model; saves nothing.
export function suggestAgentDescription(id, options = {}) {
  requireNonEmptyString(
    id,
    'Agent id must be a non-empty string',
    'agent.suggest_description',
  );
  return agentProfileRpc('agent.suggest_description', { id }, options);
}

// The Agent's SOUL.md with the revision a write names; `soul_conflict` errors
// carry the current file in `details.data`.
export function getAgentSoul(id, options = {}) {
  requireNonEmptyString(
    id,
    'Agent id must be a non-empty string',
    'agent.soul.get',
  );
  return agentProfileRpc('agent.soul.get', { id }, options);
}

export function setAgentSoul(id, content, revision, options = {}) {
  requireNonEmptyString(
    id,
    'Agent id must be a non-empty string',
    'agent.soul.set',
  );
  return agentProfileRpc('agent.soul.set', { id, content, revision }, options);
}

export function createAgent(params = {}, options = {}) {
  requirePlainObject(params, 'Agent payload must be an object', 'agent.create');
  return rpc('agent.create', params, options);
}

export function updateAgent(params = {}, options = {}) {
  requirePlainObject(params, 'Agent payload must be an object', 'agent.update');
  return rpc('agent.update', params, options);
}

export function applyAgentAccessDefaults(
  { agentIds, toolAccess, allowedSkills } = {},
  options = {},
) {
  if (
    !Array.isArray(agentIds) ||
    agentIds.length === 0 ||
    agentIds.some((id) => typeof id !== 'string' || !id)
  ) {
    throw new ApiClientError(
      RPC_ERROR_INVALID_CLIENT_REQUEST,
      'Agent ids must be a non-empty list of ids',
      { method: 'agent.apply_access_defaults' },
    );
  }
  const params = { agent_ids: agentIds };
  if (toolAccess !== undefined) params.tool_access = toolAccess;
  if (allowedSkills !== undefined) params.allowed_skills = allowedSkills;
  return rpc('agent.apply_access_defaults', params, options);
}

// The Tools not offered yet and the user's Agents with whether each already
// has them (webui/settings.md -> New Tools).
export function listNewTools() {
  return rpc('agent.new_tools', {});
}

// Give the new Tools `tools` to exactly the Agents `agentIds`; the others
// lose them. The Tools count as offered afterwards.
export function applyNewTools(tools, agentIds) {
  return rpc('agent.apply_new_tools', { tools, agent_ids: agentIds });
}

export function acknowledgeNewTools(tools) {
  return rpc('agent.apply_new_tools', { tools, acknowledge_only: true });
}

export function listPermissionProfiles() {
  return rpc('permissions.profiles', {});
}

export function savePermissionProfile(name, permissionRules, base = undefined) {
  const params = { name, permission_rules: permissionRules };
  if (base !== undefined) params.base = base;
  return rpc('permissions.save_profile', params);
}

export function deletePermissionProfile(name, base = undefined) {
  const params = { name };
  if (base !== undefined) params.base = base;
  return rpc('permissions.delete_profile', params);
}

// Normalizes a candidate Permission Rules set without saving it: its problems,
// the preset it matches, what it inherits and a preview. `agentId` (an Agent
// address, `agent@project` for a Team member) previews for that Agent's new
// Sessions; `newAgent` is the rule set of an Agent being created, which
// inherits the shared default; without either it is the shared default.
export function validatePermissionRules(
  permissionRules,
  { agentId = '', newAgent = false, cronJob = false } = {},
  options = {},
) {
  const params = { permission_rules: permissionRules ?? null };
  if (agentId) params.agent_id = agentId;
  else if (newAgent) params.new_agent = true;
  // A Cron job's rules lie over the Agent's effective rules.
  if (agentId && cronJob) params.cron_job = true;
  return rpc('permissions.validate', params, options);
}

// The limits the Runs of a Session work under; `{restricted: false}` for full
// access. Without `sessionId` it describes a new Session of `agentId` working
// in `workingProjectId` (undefined: the Agent's default Project; null: its
// Workspace).
export function getSessionPermissions(
  { agentId, sessionId = '', workingProjectId, profile } = {},
  options = {},
) {
  requireNonEmptyString(
    agentId,
    'Agent id must be a non-empty string',
    'permissions.session',
  );
  const params = { agent_id: agentId };
  if (sessionId) params.session_id = sessionId;
  else if (workingProjectId !== undefined)
    params.working_project_id = workingProjectId;
  if (!sessionId && profile) params.profile = profile;
  return rpc('permissions.session', params, options);
}

// Remove the limits a Session inherited from the Session that started it or a
// scheduled job; its later Runs work under the Agent's own rules only.
export function clearSessionCeiling({ agentId, sessionId } = {}, options = {}) {
  requireNonEmptyString(
    agentId,
    'Agent id must be a non-empty string',
    'permissions.clear_session_ceiling',
  );
  requireNonEmptyString(
    sessionId,
    'Session id must be a non-empty string',
    'permissions.clear_session_ceiling',
  );
  return rpc(
    'permissions.clear_session_ceiling',
    { agent_id: agentId, session_id: sessionId },
    options,
  );
}

// Give one Session a Permission Profile by name (`full_access`,
// `restricted` or a custom one), or `null` for the Agent's own rules again.
// Full access also removes the limits the Session inherited
// (`ceiling_cleared`).
export function setSessionPermissions(
  { agentId, sessionId, profile = null, expectedCeiling, rules } = {},
  options = {},
) {
  requireNonEmptyString(
    agentId,
    'Agent id must be a non-empty string',
    'permissions.set_session_rules',
  );
  requireNonEmptyString(
    sessionId,
    'Session id must be a non-empty string',
    'permissions.set_session_rules',
  );
  const params = { agent_id: agentId, session_id: sessionId };
  if (profile) params.profile = profile;
  else params.permission_rules = rules ?? null;
  if (expectedCeiling !== undefined) params.expected_ceiling = expectedCeiling;
  return rpc('permissions.set_session_rules', params, options);
}

// Choose whether one Session's Runs refuse approval requests without asking
// the user: `true` refuses, `false` asks, `null` follows the Settings default.
export function setSessionApprovals(
  { agentId, sessionId, refuseApprovals = null } = {},
  options = {},
) {
  requireNonEmptyString(
    agentId,
    'Agent id must be a non-empty string',
    'permissions.set_session_approvals',
  );
  requireNonEmptyString(
    sessionId,
    'Session id must be a non-empty string',
    'permissions.set_session_approvals',
  );
  return rpc(
    'permissions.set_session_approvals',
    {
      agent_id: agentId,
      session_id: sessionId,
      refuse_approvals: refuseApprovals,
    },
    options,
  );
}

// Take back Session Grants the user gave while approving Tool calls.
export function removeSessionGrants(
  { agentId, sessionId, rules, readFolder, computerId } = {},
  options = {},
) {
  requireNonEmptyString(
    agentId,
    'Agent id must be a non-empty string',
    'permissions.remove_session_grants',
  );
  requireNonEmptyString(
    sessionId,
    'Session id must be a non-empty string',
    'permissions.remove_session_grants',
  );
  return rpc(
    'permissions.remove_session_grants',
    {
      agent_id: agentId,
      session_id: sessionId,
      ...(readFolder
        ? { read_folder: readFolder, computer_id: computerId }
        : { rules }),
    },
    options,
  );
}

export function renameAgent(id, newId, options = {}) {
  requireNonEmptyString(
    id,
    'Agent id must be a non-empty string',
    'agent.rename',
  );
  requireNonEmptyString(
    newId,
    'New agent id must be a non-empty string',
    'agent.rename',
  );
  return rpc('agent.rename', { id, new_id: newId }, options);
}

// Archives the Agent; `permanent` deletes it right away instead.
export function deleteAgent(id, { permanent = false } = {}, options = {}) {
  requireNonEmptyString(
    id,
    'Agent id must be a non-empty string',
    'agent.delete',
  );
  return agentProfileRpc(
    'agent.delete',
    { id, ...permanentFlag(permanent) },
    options,
  );
}

export function listTools(options = {}) {
  return rpc('tool.list', {}, options);
}
