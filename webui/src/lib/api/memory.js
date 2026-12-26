import {
  agentProfileRpc,
  rpc,
  RPC_ERROR_INVALID_CLIENT_REQUEST,
  ApiClientError,
  requireNonEmptyString,
  requirePositiveInteger,
} from './transport.js';

function requireAgentMemoryMutation(agentId, scope, content, method) {
  requireNonEmptyString(agentId, 'Agent id must be a non-empty string', method);
  requireMemoryScope(scope, method);
  requireNonEmptyString(
    content,
    'Memory content must be a non-empty string',
    method,
  );
}

function requireMemoryScope(scope, method) {
  if (scope !== 'agent' && scope !== 'user') {
    throw new ApiClientError(
      RPC_ERROR_INVALID_CLIENT_REQUEST,
      'Memory scope must be agent or user',
      { method },
    );
  }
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
