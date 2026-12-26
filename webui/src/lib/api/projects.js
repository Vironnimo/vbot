import {
  rpc,
  RPC_ERROR_INVALID_CLIENT_REQUEST,
  ApiClientError,
  requireNonEmptyString,
  requirePlainObject,
  permanentFlag,
  requireOrder,
} from './transport.js';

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
  requireOrder(projectIds, expectedRevision, 'Project', 'project.reorder');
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
