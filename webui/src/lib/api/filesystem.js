import {
  rpc,
  RPC_ERROR_INVALID_CLIENT_REQUEST,
  ApiClientError,
  requireNonEmptyString,
} from './transport.js';

// One directory of the server's filesystem, for path pickers. `path` null
// lists the places to start from (filesystem roots plus `home`); otherwise an
// absolute path, `~` or `~/...`, or with `root` a path relative to that root
// ('' is the root itself). `include_files` adds files to the directories;
// `prefix` keeps only entries whose names start with it, ignoring case.
// The params keep the RPC's own shape so an isolated Extension page can pass
// its host bridge as the same listing function.
export function listServerDirectory(
  {
    path = null,
    root,
    include_files: includeFiles = false,
    prefix = null,
  } = {},
  options = {},
) {
  if (path !== null && typeof path !== 'string') {
    throw invalidListing('Directory path must be a string or null');
  }
  if (root !== undefined && (typeof root !== 'string' || root === '')) {
    throw invalidListing('Directory root must be a non-empty string');
  }
  if (prefix !== null && typeof prefix !== 'string') {
    throw invalidListing('Name prefix must be a string or null');
  }
  const params = { path };
  if (root !== undefined) params.root = root;
  if (includeFiles) params.include_files = true;
  if (prefix) params.prefix = prefix;
  return rpc('filesystem.list', params, options);
}

// Creates the folder `name` inside the directory `path` (the same forms as a
// listing's `path`, with `root` relative to it) and resolves to `{path}`, the
// new folder's path in that form. The params keep the RPC's own shape too.
export function createServerDirectory(params = {}, options = {}) {
  return createEntry('filesystem.create_directory', params, options);
}

export function createServerFile(params = {}, options = {}) {
  return createEntry('filesystem.create_file', params, options);
}

function createEntry(method, { path, name, root }, options) {
  if (typeof path !== 'string') {
    throw invalidRequest(method, 'Directory path must be a string');
  }
  if (typeof name !== 'string' || name === '') {
    throw invalidRequest(method, 'Entry name must be a non-empty string');
  }
  if (root !== undefined && (typeof root !== 'string' || root === '')) {
    throw invalidRequest(method, 'Directory root must be a non-empty string');
  }
  const params = { path, name };
  if (root !== undefined) params.root = root;
  return rpc(method, params, options);
}

function invalidListing(message) {
  return invalidRequest('filesystem.list', message);
}

function invalidRequest(method, message) {
  return new ApiClientError(RPC_ERROR_INVALID_CLIENT_REQUEST, message, {
    method,
  });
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
