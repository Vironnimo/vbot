import {
  agentProfileRpc,
  rpc,
  RPC_ERROR_INVALID_CLIENT_REQUEST,
  ApiClientError,
  requireNonEmptyString,
  requirePlainObject,
} from './transport.js';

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
export function undoLibrarianPass(
  agentId,
  { passId, startedAt },
  options = {},
) {
  requireNonEmptyString(
    agentId,
    'Agent id must be a non-empty string',
    'librarian.undo',
  );
  requireNonEmptyString(
    passId ?? startedAt,
    'Pass identity must be a non-empty string',
    'librarian.undo',
  );
  return rpc(
    'librarian.undo',
    {
      agent_id: agentId,
      ...(passId ? { pass_id: passId } : { started_at: startedAt }),
    },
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
