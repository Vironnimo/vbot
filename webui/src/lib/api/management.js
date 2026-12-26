import {
  agentProfileRpc,
  rpc,
  RPC_ERROR_INVALID_CLIENT_REQUEST,
  ApiClientError,
  requireNonEmptyString,
  requirePlainObject,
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

// Settings and pickers ask for the same catalogs in one render turn. Share
// only a read in flight: subsequent reads still observe the server anew.
const pendingCatalogReads = new Map();

export function invalidateCatalogReads() {
  pendingCatalogReads.clear();
}

function readCatalog(method, params, options) {
  // A caller's cancellation, transport or server target belongs to that call.
  if (Object.keys(options).length) return rpc(method, params, options);
  const key = JSON.stringify([method, Object.entries(params).sort()]);
  if (!pendingCatalogReads.has(key)) {
    const read = rpc(method, params).finally(() => {
      if (pendingCatalogReads.get(key) === read)
        pendingCatalogReads.delete(key);
    });
    pendingCatalogReads.set(key, read);
  }
  return pendingCatalogReads.get(key);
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
  if (
    !Array.isArray(agentIds) ||
    agentIds.some((agentId) => typeof agentId !== 'string' || !agentId)
  ) {
    throw new ApiClientError(
      RPC_ERROR_INVALID_CLIENT_REQUEST,
      'Agent order must be a list of non-empty ids',
      { method: 'agent.reorder' },
    );
  }
  if (!Number.isInteger(expectedRevision) || expectedRevision < 0) {
    throw new ApiClientError(
      RPC_ERROR_INVALID_CLIENT_REQUEST,
      'Agent order revision must be a non-negative integer',
      { method: 'agent.reorder' },
    );
  }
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

export function listModels(params = {}, options = {}) {
  requirePlainObject(params, 'Model filters must be an object', 'model.list');
  return readCatalog('model.list', { ...params, compact: true }, options);
}

export function listModelFavorites(options = {}) {
  return rpc('model.favorites', {}, options);
}

export function setModelFavorite(model, favorite, options = {}) {
  requireNonEmptyString(
    model,
    'Model id must be a non-empty string',
    'model.set_favorite',
  );
  return rpc('model.set_favorite', { model, favorite }, options);
}

export function refreshModelDatabase(params = {}, options = {}) {
  requirePlainObject(
    params,
    'Model refresh options must be an object',
    'model.refresh_db',
  );
  return rpc('model.refresh_db', params, options);
}

export function listConnections(options = {}) {
  return readCatalog('connection.list', {}, options);
}

export function setConnectionEnabled(params = {}, options = {}) {
  requirePlainObject(
    params,
    'Connection update must be an object',
    'connection.set_enabled',
  );
  return rpc('connection.set_enabled', params, options);
}

export function listTools(options = {}) {
  return rpc('tool.list', {}, options);
}

export function createSkill(params = {}, options = {}) {
  requirePlainObject(params, 'Skill payload must be an object', 'skill.create');
  return rpc('skill.create', params, options);
}

export function installSkill(params = {}, options = {}) {
  requirePlainObject(
    params,
    'Skill installation must be an object',
    'skill.install',
  );
  return rpc('skill.install', params, options);
}

export function updateSkill(params = {}, options = {}) {
  requirePlainObject(params, 'Skill payload must be an object', 'skill.update');
  return rpc('skill.update', params, options);
}

export function deleteSkill(scope, name, options = {}) {
  requireNonEmptyString(
    scope,
    'Skill scope must be a non-empty string',
    'skill.delete',
  );
  requireNonEmptyString(
    name,
    'Skill name must be a non-empty string',
    'skill.delete',
  );
  return agentProfileRpc('skill.delete', { scope, name }, options);
}

export function inspectSkill(id, options = {}) {
  requireNonEmptyString(
    id,
    'Skill id must be a non-empty string',
    'skill.inspect',
  );
  return agentProfileRpc('skill.inspect', { id }, options);
}

export function skillInventory(options = {}) {
  return rpc('skill.inventory', { include_usage: false }, options);
}

export function skillUsage({ includeOverview, ...options } = {}) {
  return rpc(
    'skill.usage',
    includeOverview ? { include_overview: true } : {},
    options,
  );
}

export function skillActivity(options = {}) {
  return rpc('skill.activity', {}, options);
}

// Turns one Skill package off or on again by its inventory id; a
// same-named package from another source is not affected.
export function setSkillDisabled(id, disabled, options = {}) {
  requireNonEmptyString(
    id,
    'Skill package id must be a non-empty string',
    'skill.set_disabled',
  );
  if (typeof disabled !== 'boolean') {
    throw new ApiClientError(
      RPC_ERROR_INVALID_CLIENT_REQUEST,
      'Disabled flag must be a boolean',
      { method: 'skill.set_disabled' },
    );
  }
  return agentProfileRpc('skill.set_disabled', { id, disabled }, options);
}

function requireSkillScope(scope, method) {
  requireNonEmptyString(
    scope,
    'Skill scope must be a non-empty string',
    method,
  );
}

export function setSkillPinned(scope, name, pinned, options = {}) {
  requireSkillScope(scope, 'skill.set_pinned');
  requireNonEmptyString(
    name,
    'Skill name must be a non-empty string',
    'skill.set_pinned',
  );
  if (typeof pinned !== 'boolean') {
    throw new ApiClientError(
      RPC_ERROR_INVALID_CLIENT_REQUEST,
      'Pinned flag must be a boolean',
      { method: 'skill.set_pinned' },
    );
  }
  return agentProfileRpc('skill.set_pinned', { scope, name, pinned }, options);
}

// The newest `limit` recorded revisions of one Skill in an editable scope.
export function skillHistory(scope, name, limit, options = {}) {
  requireSkillScope(scope, 'skill.history');
  requireNonEmptyString(
    name,
    'Skill name must be a non-empty string',
    'skill.history',
  );
  if (!Number.isInteger(limit) || limit < 1) {
    throw new ApiClientError(
      RPC_ERROR_INVALID_CLIENT_REQUEST,
      'History limit must be a positive integer',
      { method: 'skill.history' },
    );
  }
  return rpc('skill.history', { scope, name, limit }, options);
}

// Takes back the named revisions of one scope, all or none.
export function revertSkillRevisions(scope, revisions, options = {}) {
  requireSkillScope(scope, 'skill.revert');
  if (
    !Array.isArray(revisions) ||
    revisions.length === 0 ||
    revisions.some((id) => !Number.isInteger(id) || id <= 0)
  ) {
    throw new ApiClientError(
      RPC_ERROR_INVALID_CLIENT_REQUEST,
      'Skill revisions must be a non-empty list of positive integers',
      { method: 'skill.revert' },
    );
  }
  return agentProfileRpc('skill.revert', { scope, revisions }, options);
}

// An Identity Agent's Librarian settings, its last pass with the Skill
// revisions that pass recorded, and the next scheduled pass.
export function librarianStatus(agentId, options = {}) {
  requireNonEmptyString(
    agentId,
    'Agent id must be a non-empty string',
    'librarian.status',
  );
  return rpc('librarian.status', { agent_id: agentId }, options);
}

// Whether the built-in Librarian Agent is available (`problem` says why not),
// the Librarian settings and its recent passes over all Agents, each with the
// curated Agent and the Librarian Session of its merge.
export function librarianOverview(options = {}) {
  return rpc('librarian.overview', {}, options);
}

// Starts a Librarian pass of an Agent now; returns its status.
export function runLibrarian(agentId, options = {}) {
  requireNonEmptyString(
    agentId,
    'Agent id must be a non-empty string',
    'librarian.run',
  );
  return rpc('librarian.run', { agent_id: agentId }, options);
}

// Reverts the exact pass shown, across all Skill homes and learning changes.
export function undoLibrarianPass(agentId, startedAt, options = {}) {
  requireNonEmptyString(
    agentId,
    'Agent id must be a non-empty string',
    'librarian.undo',
  );
  requireNonEmptyString(
    startedAt,
    'Pass start must be a non-empty string',
    'librarian.undo',
  );
  return rpc(
    'librarian.undo',
    { agent_id: agentId, started_at: startedAt },
    options,
  );
}

export function restoreSkill(scope, archiveId, options = {}) {
  requireSkillScope(scope, 'skill.restore');
  requireNonEmptyString(
    archiveId,
    'Skill archive id must be a non-empty string',
    'skill.restore',
  );
  return rpc('skill.restore', { scope, archive_id: archiveId }, options);
}

export function purgeSkill(scope, archiveId, options = {}) {
  requireSkillScope(scope, 'skill.purge');
  requireNonEmptyString(
    archiveId,
    'Skill archive id must be a non-empty string',
    'skill.purge',
  );
  return rpc('skill.purge', { scope, archive_id: archiveId }, options);
}

export function shareSkill(
  agentId,
  name,
  shared,
  receivers = [],
  { expected_incarnations, ...options } = {},
) {
  requireNonEmptyString(
    agentId,
    'Agent id must be a non-empty string',
    'skill.share',
  );
  requireNonEmptyString(
    name,
    'Skill name must be a non-empty string',
    'skill.share',
  );
  if (typeof shared !== 'boolean') {
    throw new ApiClientError(
      RPC_ERROR_INVALID_CLIENT_REQUEST,
      'Shared flag must be a boolean',
      { method: 'skill.share' },
    );
  }
  return rpc(
    'skill.share',
    {
      agent_id: agentId,
      name,
      shared,
      receivers,
      ...(expected_incarnations && { expected_incarnations }),
    },
    options,
  );
}

export function listPrompts(params = {}, options = {}) {
  requirePlainObject(params, 'Prompt scope must be an object', 'prompt.list');
  return rpc('prompt.list', params, options);
}

export function updatePromptBlock(params = {}, options = {}) {
  requirePlainObject(
    params,
    'Prompt update must be an object',
    'prompt.update',
  );
  return rpc('prompt.update', params, options);
}

export function resetPromptBlock(params = {}, options = {}) {
  requirePlainObject(params, 'Prompt reset must be an object', 'prompt.reset');
  return rpc('prompt.reset', params, options);
}

export function createPromptBlock(params = {}, options = {}) {
  requirePlainObject(
    params,
    'Prompt block must be an object',
    'prompt.create_block',
  );
  return rpc('prompt.create_block', params, options);
}

export function removePromptBlock(params = {}, options = {}) {
  requirePlainObject(
    params,
    'Prompt block must be an object',
    'prompt.remove_block',
  );
  return rpc('prompt.remove_block', params, options);
}

export function resetPromptLayout(params = {}, options = {}) {
  requirePlainObject(
    params,
    'Prompt scope must be an object',
    'prompt.reset_layout',
  );
  return rpc('prompt.reset_layout', params, options);
}

export function setPromptLayout(params = {}, options = {}) {
  requirePlainObject(
    params,
    'Prompt layout must be an object',
    'prompt.set_layout',
  );
  return rpc('prompt.set_layout', params, options);
}

export function previewPrompt(params = {}, options = {}) {
  requirePlainObject(
    params,
    'Prompt preview must be an object',
    'prompt.preview',
  );
  return rpc('prompt.preview', params, options);
}

export function addProject(params = {}, options = {}) {
  requirePlainObject(
    params,
    'Project payload must be an object',
    'project.add',
  );

  if (Object.hasOwn(params, 'ssh_directory')) {
    requireNonEmptyString(
      params.ssh_directory?.host?.trim?.(),
      'SSH host must be a non-empty string',
      'project.add',
    );
    requireNonEmptyString(
      params.ssh_directory?.path?.trim?.(),
      'SSH directory must be a non-empty string',
      'project.add',
    );
  } else {
    requireNonEmptyString(
      params.cwd,
      'Project cwd must be a non-empty string',
      'project.add',
    );
  }

  return rpc('project.add', params, options);
}

// `includeScan` attaches each Project's cached `scan` (Team + report): the
// server scans a repository only once, `showProject` re-scans it.
export function listProjects({ includeScan = false } = {}, options = {}) {
  return rpc(
    'project.list',
    includeScan ? { include_scan: true } : {},
    options,
  );
}

// Store the user's Project order: every registered Project id, in the new
// order, against the `order_revision` last read from `listProjects`.
export function reorderProjects(projectIds, expectedRevision, options = {}) {
  if (
    !Array.isArray(projectIds) ||
    projectIds.some((projectId) => typeof projectId !== 'string' || !projectId)
  ) {
    throw new ApiClientError(
      RPC_ERROR_INVALID_CLIENT_REQUEST,
      'Project order must be a list of non-empty ids',
      { method: 'project.reorder' },
    );
  }
  if (!Number.isInteger(expectedRevision) || expectedRevision < 0) {
    throw new ApiClientError(
      RPC_ERROR_INVALID_CLIENT_REQUEST,
      'Project order revision must be a non-negative integer',
      { method: 'project.reorder' },
    );
  }
  return rpc(
    'project.reorder',
    { project_ids: projectIds, expected_revision: expectedRevision },
    options,
  );
}

// Probe a cwd for detected Agent, Skill and instruction Sources. Called by
// the add dialog while the user types a path; a nonexistent cwd is a success
// with `cwd_exists: false`, never an error.
export function detectProject(cwd, options = {}) {
  requireNonEmptyString(
    cwd,
    'Project cwd must be a non-empty string',
    'project.detect',
  );

  return rpc('project.detect', { cwd }, options);
}

export function showProject(projectId, options = {}) {
  requireNonEmptyString(
    projectId,
    'Project id must be a non-empty string',
    'project.show',
  );

  return rpc('project.show', { project_id: projectId }, options);
}

export function setProject(projectId, changes = {}, options = {}) {
  requireNonEmptyString(
    projectId,
    'Project id must be a non-empty string',
    'project.set',
  );

  requirePlainObject(
    changes,
    'Project changes must be an object',
    'project.set',
  );

  return rpc('project.set', { ...changes, project_id: projectId }, options);
}

export function setOverride(projectId, agentId, field, value, options = {}) {
  requireNonEmptyString(
    projectId,
    'Project id must be a non-empty string',
    'project.set_override',
  );

  requireNonEmptyString(
    agentId,
    'Agent id must be a non-empty string',
    'project.set_override',
  );

  requireNonEmptyString(
    field,
    'Override field must be a non-empty string',
    'project.set_override',
  );

  // A per-agent override (model / temperature / top_p / thinking_effort /
  // compaction_policy / tool_access / tool_loading) becomes the top tier of that field's
  // resolution chain for this agent in this project. The value shape is
  // field-specific (a model address string, a number, an effort string, an
  // object); the server validates it against the canonical agent rules.
  return rpc(
    'project.set_override',
    { project_id: projectId, agent_id: agentId, field, value },
    options,
  );
}

export function clearOverride(projectId, agentId, field, options = {}) {
  requireNonEmptyString(
    projectId,
    'Project id must be a non-empty string',
    'project.clear_override',
  );

  requireNonEmptyString(
    agentId,
    'Agent id must be a non-empty string',
    'project.clear_override',
  );

  requireNonEmptyString(
    field,
    'Override field must be a non-empty string',
    'project.clear_override',
  );

  // Drop one overridden field for this agent; clearing the agent's last field
  // removes the override entry entirely (server-side). The field falls back through
  // its chain.
  return rpc(
    'project.clear_override',
    { project_id: projectId, agent_id: agentId, field },
    options,
  );
}

// Archives the Project; `permanent` deletes it right away instead.
export function removeProject(
  projectId,
  { copyRootedAgentIdentityFiles = false, permanent = false } = {},
  options = {},
) {
  requireNonEmptyString(
    projectId,
    'Project id must be a non-empty string',
    'project.rm',
  );
  return rpc(
    'project.rm',
    {
      project_id: projectId,
      copy_rooted_agent_identity_files: copyRootedAgentIdentityFiles === true,
      ...permanentFlag(permanent),
    },
    options,
  );
}

// A delete sends `permanent` only when it deletes permanently.
function permanentFlag(permanent) {
  return permanent === true ? { permanent: true } : {};
}

const ARCHIVE_PURGE_IDS_MAX = 100;

function archiveFilterParams({ kind, agentId, projectId } = {}) {
  return {
    ...(kind ? { kind } : {}),
    ...(agentId ? { agent_id: agentId } : {}),
    ...(projectId ? { project_id: projectId } : {}),
  };
}

// One page of archive entries, newest first. `cursor` is the previous page's
// `next_cursor`; `agentId` alone selects an Identity Agent's scope and
// `projectId` alone every entry of a Project.
export function listArchiveEntries(
  { kind = '', agentId = '', projectId = '', cursor = null, limit } = {},
  options = {},
) {
  return rpc(
    'archive.list',
    {
      ...archiveFilterParams({ kind, agentId, projectId }),
      ...(cursor ? { cursor } : {}),
      ...(limit === undefined ? {} : { limit }),
    },
    options,
  );
}

export function showArchiveEntry(entryId, { sessionLimit } = {}, options = {}) {
  requireNonEmptyString(
    entryId,
    'Archive entry id must be a non-empty string',
    'archive.show',
  );
  return rpc(
    'archive.show',
    {
      entry_id: entryId,
      ...(sessionLimit === undefined ? {} : { session_limit: sessionLimit }),
    },
    options,
  );
}

// Restores an entry; `targetId` restores it under a new id.
export function restoreArchiveEntry(
  entryId,
  { targetId = '' } = {},
  options = {},
) {
  requireNonEmptyString(
    entryId,
    'Archive entry id must be a non-empty string',
    'archive.restore',
  );
  return rpc(
    'archive.restore',
    { entry_id: entryId, ...(targetId ? { target_id: targetId } : {}) },
    options,
  );
}

// The exact set of matches a bulk delete confirmation may authorize.
export function previewArchivePurge(filters = {}, options = {}) {
  return rpc('archive.purge_preview', archiveFilterParams(filters), options);
}

// Deletes the named entryIds (1 to 100), all current matches, or the fixed
// set recorded by a bulk delete preview.
export function purgeArchiveEntries(
  {
    entryIds = null,
    confirmationToken = null,
    all = false,
    kind = '',
    agentId = '',
    projectId = '',
  } = {},
  options = {},
) {
  if (confirmationToken !== null) {
    requireNonEmptyString(
      confirmationToken,
      'Archive purge confirmation token must be a non-empty string',
      'archive.purge',
    );
    if (entryIds !== null || all || kind || agentId || projectId) {
      throw new ApiClientError(
        RPC_ERROR_INVALID_CLIENT_REQUEST,
        'Archive purge confirmation token must be used on its own',
        { method: 'archive.purge' },
      );
    }
    return rpc(
      'archive.purge',
      { confirmation_token: confirmationToken },
      options,
    );
  }
  if (all === true) {
    if (entryIds !== null) {
      throw new ApiClientError(
        RPC_ERROR_INVALID_CLIENT_REQUEST,
        'Archive purge takes entry ids or all, not both',
        { method: 'archive.purge' },
      );
    }
    return rpc(
      'archive.purge',
      { all: true, ...archiveFilterParams({ kind, agentId, projectId }) },
      options,
    );
  }
  if (
    !Array.isArray(entryIds) ||
    entryIds.length < 1 ||
    entryIds.length > ARCHIVE_PURGE_IDS_MAX ||
    entryIds.some((entryId) => typeof entryId !== 'string' || !entryId)
  ) {
    throw new ApiClientError(
      RPC_ERROR_INVALID_CLIENT_REQUEST,
      `Archive purge needs 1 to ${ARCHIVE_PURGE_IDS_MAX} entry ids`,
      { method: 'archive.purge' },
    );
  }
  return rpc('archive.purge', { entry_ids: entryIds }, options);
}
