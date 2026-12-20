import { PENDING_INPUTS_RESOURCE } from '@vbot/extension-sdk/lib/extensionInputs.js';
import { t, tOr } from '@vbot/extension-sdk/lib/i18n.js';
import {
  isSettingsConflict,
  sameSettingsSections,
} from '@vbot/extension-sdk/lib/settingsSave.js';

const DEFAULT_TIMEOUT_SECONDS = 120;
export const MCP_DESCRIPTION_MAX_LENGTH = 200;
const clone = (value) => JSON.parse(JSON.stringify(value));
const mappings = [
  'environment',
  'credential_environment',
  'credential_headers',
];
// Settings that exist only with OAuth: the redirect and client identity.
const oauthClientFields = [
  'oauth_redirect_uri',
  'oauth_redirect_host',
  'oauth_client_id',
  'oauth_client_metadata_url',
  'oauth_client_secret',
  'oauth_scopes',
];
export const MCP_SAMPLING_POLICIES = ['off', 'ask', 'allow'];
export const MCP_ROOTS_POLICIES = ['off', 'workspace'];

export function mcpDraft(configuration = null) {
  const source = configuration ?? {
    id: '',
    transport: 'stdio',
    enabled: true,
  };
  return {
    ...clone(source),
    description: source.description ?? '',
    command: source.command ?? '',
    args: [...(source.args ?? [])],
    cwd: source.cwd ?? '',
    url: source.url ?? '',
    oauth: source.oauth ?? false,
    oauth_redirect_uri: source.oauth_redirect_uri ?? '',
    oauth_client_id: source.oauth_client_id ?? '',
    oauth_client_metadata_url: source.oauth_client_metadata_url ?? '',
    oauth_client_secret: source.oauth_client_secret ?? '',
    oauth_scopes: (source.oauth_scopes ?? []).join(' '),
    sampling: source.sampling ?? 'off',
    roots: source.roots ?? 'off',
    timeout: String(source.timeout ?? DEFAULT_TIMEOUT_SECONDS),
    ...Object.fromEntries(
      mappings.map((field) => [
        field,
        Object.entries(source[field] ?? {}).map(([name, value]) => ({
          name,
          value,
        })),
      ]),
    ),
  };
}

export function mcpConfiguration(draft, original = null) {
  // Form defaults (empty mappings, OAuth off, ...) would change the saved
  // configuration and restart a running connection on a description edit.
  const baseline = original && mcpDraft(original);
  const onlyDescription =
    baseline &&
    sameSettingsSections(
      baseline,
      draft,
      Object.keys({ ...baseline, ...draft }).filter(
        (key) => key !== 'description',
      ),
    );
  const record = clone(onlyDescription ? original : draft);
  record.description = (draft.description ?? '').trim();
  if (!record.description) delete record.description;
  if (onlyDescription) return record;
  record.timeout = Number(draft.timeout);
  for (const field of mappings) {
    const entries = draft[field].map(({ name, value }) => [name.trim(), value]);
    if (
      entries.some(([name]) => !name) ||
      new Set(entries.map(([name]) => name)).size !== entries.length
    ) {
      throw new Error(t('mcp.mappingInvalid'));
    }
    record[field] = Object.fromEntries(entries);
  }
  record.oauth_client_id = (draft.oauth_client_id ?? '').trim();
  record.oauth_client_metadata_url = (
    draft.oauth_client_metadata_url ?? ''
  ).trim();
  record.oauth_client_secret = (draft.oauth_client_secret ?? '').trim();
  record.oauth_scopes = [
    ...new Set((draft.oauth_scopes ?? '').split(/\s+/).filter(Boolean)),
  ];
  if (record.transport === 'stdio') {
    delete record.url;
    delete record.oauth;
  } else {
    delete record.command;
    delete record.args;
    delete record.cwd;
  }
  if (!record.oauth)
    for (const field of oauthClientFields) delete record[field];
  if (!record.cwd) delete record.cwd;
  for (const field of oauthClientFields)
    if (!record[field]?.length) delete record[field];
  return record;
}

export function mcpCredentialNames(configuration) {
  return [
    ...new Set([
      ...Object.values(configuration.credential_environment ?? {}),
      ...Object.values(configuration.credential_headers ?? {}),
      ...(configuration.oauth_client_secret
        ? [configuration.oauth_client_secret]
        : []),
    ]),
  ];
}

// The resources of the changes the MCP Extension publishes: what `list`
// reports for a connection, a management job that finished
// (`CONNECTIONS_RESOURCE` and `JOBS_RESOURCE` in
// `resources/extensions/mcp/_management.py`), and its pending inputs, which
// `list` reports as each connection's `pending_requests`.
const LIVE_RESOURCES = new Set([
  'connections',
  'jobs',
  PENDING_INPUTS_RESOURCE,
]);

// A connection that references credentials without a value needs setup
// before it can connect. Its row shows the same status and "Waiting for"
// line as an Extension waiting for its settings; `null` when nothing is
// missing.
export function mcpSetupNeeded(connection) {
  const missing = connection?.missing_credentials ?? [];
  if (!missing.length) return null;
  return {
    hint: t('settings.extensions.waiting'),
    waitingFor: t('settings.extensions.waitingFor', {
      fields: missing.join(', '),
    }),
  };
}

// The advice for a failed connection's diagnosed `problem` (`status`
// reports its `code` and details); a code this WebUI does not know shows
// the Extension's own English advice.
export function mcpProblemText(problem) {
  if (!problem) return '';
  if (problem.code === 'command_not_found' && problem.requirement)
    return t('mcp.problemInstall', {
      command: problem.command,
      requirement: problem.requirement,
    });
  return tOr(`mcp.problem.${problem.code}`, problem.message ?? '', {
    command: problem.command,
    directory: problem.directory,
    credential: problem.credential,
    host: problem.host,
    status: problem.status,
    seconds: problem.seconds,
  });
}

// What importing the chosen servers of an import preview takes: the server
// names and their connection ids for the `import` operation, then the
// credential values the user typed for missing credentials, and the
// connections those values complete, which are enabled after saving.
// `values` holds the typed values by `mcpCredentialSlot`.
export function mcpImportPlan(servers, chosen, values = {}) {
  const plan = { servers: [], ids: {}, credentials: [], enable: [] };
  for (const server of servers) {
    if (!chosen.has(server.name) || server.error || server.conflict) continue;
    plan.servers.push(server.name);
    plan.ids[server.name] = server.id;
    const missing = server.credentials.filter(
      (credential) => credential.state === 'missing',
    );
    const typed = missing.filter(
      (credential) => values[mcpCredentialSlot(server, credential)],
    );
    for (const credential of typed)
      plan.credentials.push({
        id: server.id,
        key: credential.name,
        value: values[mcpCredentialSlot(server, credential)],
      });
    if (
      missing.length &&
      typed.length === missing.length &&
      !server.unresolved &&
      !server.disabled
    )
      plan.enable.push(server.id);
  }
  return plan;
}

// The key of a typed credential value: its server's name and its target.
export function mcpCredentialSlot(server, credential) {
  return `${server.name}\n${credential.target}`;
}

// This controller owns RPC reconciliation. The MCP Extension publishes a
// change whenever a connection's state or a job changes, so the panel reads
// `list` again only then (`handleInvalidation`), never on a timer. Drafts
// stay in the modal, so a status refresh can never replace a half-written
// connection or secret.
export function createMcpSettings({ onChange, operation }) {
  let state = {
    connections: [],
    loading: true,
    busy: false,
    error: '',
    notice: '',
    job: null,
    inspector: null,
  };
  let disposed = false;
  let generation = 0;
  let inspectionGeneration = 0;
  // Whether the shown error is a failed read, which the next read replaces;
  // an action's error stays until the next action.
  let readFailed = false;
  // One read runs at a time; changes arriving meanwhile read once more after it.
  let reading = null;
  let readQueued = false;
  const publish = (patch) => {
    state = { ...state, ...patch };
    if (!disposed) onChange(state);
  };
  const invoke = (name, args = {}) => operation('mcp', name, args);
  function setPreview(preview) {
    if (state.inspector)
      publish({ inspector: { ...state.inspector, preview } });
  }
  async function readPreview() {
    const preview = state.inspector?.preview;
    if (!preview?.jobId || !preview.loading) return;
    try {
      const job = await invoke('job', { job_id: preview.jobId });
      if (state.inspector?.preview !== preview || job.state === 'running')
        return;
      if (job.state === 'completed') {
        setPreview({ key: preview.key, result: job.result.data });
      } else {
        setPreview({
          key: preview.key,
          error:
            job.state === 'cancelled'
              ? t('mcp.readCancelled')
              : (job.error ??
                job.result?.error?.message ??
                t('mcp.readFailed')),
        });
      }
    } catch (error) {
      if (state.inspector?.preview === preview)
        setPreview({ key: preview.key, error: error.message });
    }
  }
  async function refresh() {
    const request = ++generation;
    const current = () => !disposed && request === generation;
    try {
      if (state.inspector?.preview?.loading) await readPreview();
      if (state.job) {
        const result = await invoke('job', { job_id: state.job.job_id });
        if (!current()) return;
        if (result.state !== 'running')
          publish({ job: null, ...outcome(result) });
      }
      const result = await invoke('list');
      if (!current()) return;
      publish({
        connections: result.connections,
        loading: false,
        ...(readFailed ? { error: '' } : {}),
      });
      readFailed = false;
    } catch (error) {
      if (!current()) return;
      // A failure stays visible until the user retries or a change arrives.
      readFailed = true;
      publish({ error: error.message, loading: false });
    }
  }
  function outcome(job) {
    if (job.state === 'failed')
      return {
        error: job.error ?? job.result?.error?.message ?? t('mcp.testFailed'),
      };
    return {
      notice:
        job.state === 'cancelled'
          ? t('mcp.testCancelled')
          : t('mcp.testPassed', {
              checks: (job.result?.verified ?? []).join(', '),
            }),
    };
  }
  function refreshSoon() {
    readQueued = true;
    reading ??= (async () => {
      try {
        while (readQueued && !disposed) {
          readQueued = false;
          await refresh();
        }
      } finally {
        reading = null;
      }
    })();
    return reading;
  }
  async function act(work) {
    if (state.busy || disposed) return false;
    ++generation;
    readFailed = false;
    publish({ busy: true, error: '', notice: '' });
    try {
      await work();
      if (disposed) return false;
      await refresh();
      return true;
    } catch (error) {
      publish({ error: error.message });
      return false;
    } finally {
      publish({ busy: false });
    }
  }
  return {
    refresh,
    // An App Extension invalidation (`{owner, change}`): a change of the MCP
    // connections, jobs or pending inputs, or one without an owner (reconnect
    // or Extension reload), reads the connections again.
    handleInvalidation({ owner, change }) {
      if (
        owner == null ||
        (owner === 'mcp' && (!change || LIVE_RESOURCES.has(change.resource)))
      )
        void refreshSoon();
    },
    async inspect(
      id,
      { kind = 'tool', query = '', offset = 0, agent = '' } = {},
    ) {
      const request = ++inspectionGeneration;
      const params = { id, kind, query, offset, ...(agent ? { agent } : {}) };
      const inspector = { ...params, loading: false, error: '', data: null };
      publish({ inspector: { ...inspector, loading: true } });
      try {
        const data = await invoke('inspect', params);
        if (!disposed && request === inspectionGeneration)
          publish({ inspector: { ...inspector, data } });
      } catch (error) {
        if (!disposed && request === inspectionGeneration)
          publish({ inspector: { ...inspector, error: error.message } });
      }
    },
    // Only the user's explicit read sends anything to the server. The two
    // operations are fixed here, never supplied by an item in the catalog.
    async readItem(key, kind, args) {
      const inspector = state.inspector;
      if (
        !inspector?.data?.agent_access?.allowed ||
        inspector.preview?.loading ||
        !inspector.agent ||
        !inspector.data.configuration.enabled
      )
        return;
      const request = inspectionGeneration;
      setPreview({ key, loading: true });
      try {
        const job = await invoke('invoke', {
          id: inspector.id,
          agent: inspector.agent,
          operation: kind === 'prompt' ? 'prompts/get' : 'resources/read',
          arguments: args,
        });
        if (disposed || request !== inspectionGeneration) return;
        setPreview({ key, loading: true, jobId: job.job_id });
        // The completion event can arrive before the initial reply.
        await readPreview();
      } catch (error) {
        if (!disposed && request === inspectionGeneration)
          setPreview({ key, error: error.message });
      }
    },
    async cancelRead() {
      const preview = state.inspector?.preview;
      if (!preview?.jobId) return;
      try {
        await invoke('cancel-job', { job_id: preview.jobId });
        await readPreview();
      } catch (error) {
        if (state.inspector?.preview === preview)
          setPreview({ key: preview.key, error: error.message });
      }
    },
    closeInspector() {
      ++inspectionGeneration;
      publish({ inspector: null });
    },
    save(draft, original) {
      return act(async () => {
        const connection = mcpConfiguration(draft, original);
        try {
          // The owner checks this baseline while committing. A separate list
          // preflight would let another window write between check and save.
          await invoke('save', {
            connection,
            base: original ? clone(original) : null,
          });
        } catch (error) {
          if (isSettingsConflict(error)) {
            // Reopening must use the current record even if its invalidation
            // has not arrived. The modal retains this unsaved draft.
            await refresh();
            throw new Error(original ? t('mcp.changed') : t('mcp.duplicate'), {
              cause: error,
            });
          }
          throw error;
        }
        publish({
          notice: t('mcp.saved'),
        });
      });
    },
    mutate(name, id) {
      return act(async () => {
        await invoke(name, { id });
      });
    },
    test(id) {
      return act(async () => {
        publish({ job: { ...(await invoke('test', { id })), connection: id } });
      });
    },
    cancel() {
      return act(async () => {
        if (state.job) await invoke('cancel-job', { job_id: state.job.job_id });
      });
    },
    credential(id, key, value) {
      return act(async () => {
        await invoke('credential', { id, key, value });
        publish({
          notice: value ? t('mcp.credentialSaved') : t('mcp.credentialCleared'),
        });
      });
    },
    // The servers `source` (setup text from another client, a command line
    // or a URL) would import; saves nothing. `ids` replaces proposed
    // connection ids by server name.
    previewImport(source, ids = null) {
      return invoke('import', ids ? { source, ids } : { source });
    },
    // Saves the planned servers of `source` (see `mcpImportPlan`), stores the
    // typed credentials and enables the connections they complete. `saved`
    // tells whether the connections exist even when a later step failed.
    async importServers(source, plan) {
      let saved = false;
      const ok = await act(async () => {
        await invoke('import', {
          source,
          apply: true,
          servers: plan.servers,
          ids: plan.ids,
        });
        saved = true;
        for (const credential of plan.credentials)
          await invoke('credential', credential);
        for (const id of plan.enable) await invoke('enable', { id });
        publish({
          notice: t('mcp.imported', { count: plan.servers.length }),
        });
      });
      return { ok, saved };
    },
    dispose() {
      disposed = true;
      ++generation;
      ++inspectionGeneration;
    },
  };
}
