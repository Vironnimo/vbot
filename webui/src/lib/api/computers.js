import { rpc, requireNonEmptyString, requirePlainObject } from './transport.js';

export function listComputers(options = {}) {
  return rpc('computers.list', {}, options);
}

export function getPhoneAgents(computerId, options = {}) {
  return rpc('computers.phone_agents', { id: computerId }, options);
}

export function setPhoneAgent(computerId, agent, allowed, options = {}) {
  return rpc(
    'computers.set_phone_agent',
    {
      id: computerId,
      agent_id: agent.id,
      created_at: agent.created_at,
      allowed,
    },
    options,
  );
}

export function checkSshDirectory(directory, options = {}) {
  const method = 'computers.check_ssh_directory';
  requirePlainObject(directory, 'SSH directory must be an object', method);
  const host = requireNonEmptyString(
    typeof directory.host === 'string' ? directory.host.trim() : '',
    'SSH host must be a non-empty string',
    method,
  );
  const path = requireNonEmptyString(
    typeof directory.path === 'string' ? directory.path.trim() : '',
    'SSH directory path must be a non-empty string',
    method,
  );
  return rpc(method, { ssh_directory: { host, path } }, options);
}

export function removeComputer(computerId, options = {}) {
  requireNonEmptyString(
    computerId,
    'Computer id must be a non-empty string',
    'computers.remove',
  );
  return rpc('computers.remove', { id: computerId }, options);
}

export function setSessionExecution(
  agentId,
  sessionId,
  execution,
  options = {},
) {
  requireNonEmptyString(
    agentId,
    'Agent id must be a non-empty string',
    'session.set_execution',
  );
  requireNonEmptyString(
    sessionId,
    'Session id must be a non-empty string',
    'session.set_execution',
  );
  requirePlainObject(
    execution,
    'Execution must be an object',
    'session.set_execution',
  );
  return rpc(
    'session.set_execution',
    {
      agent_id: agentId,
      session_id: sessionId,
      execution,
    },
    options,
  );
}
