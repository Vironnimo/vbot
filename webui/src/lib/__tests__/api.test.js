import { describe, expect, it, onTestFinished, vi } from 'vitest';
import * as api from '../api.js';
import { defaultChatOperations } from '../api/chatOperations.js';
import { jsonResponse } from './api.support.js';

const {
  ApiClientError,
  RPC_ERROR_HTTP,
  RPC_ERROR_INVALID_CLIENT_REQUEST,
  RPC_ERROR_NETWORK,
  RPC_ERROR_RESPONSE,
} = api;

const RESULT = { result: 'rpc-result-sentinel' };

function rpcFetch(result = RESULT) {
  return vi.fn().mockResolvedValue(jsonResponse({ ok: true, result }));
}

const sentEnvelopes = (fetchFunction) =>
  fetchFunction.mock.calls.map(([, init]) => JSON.parse(init.body));

const invalidRequest = (method) =>
  expect.objectContaining({
    code: RPC_ERROR_INVALID_CLIENT_REQUEST,
    ...(method === undefined ? {} : { method }),
  });

describe('rpc()', () => {
  it('searches the same history scope as the timeline', async () => {
    const fetch = rpcFetch();
    const params = { agent_id: 'coder', session_id: 'side-chat' };
    const ownHistory = defaultChatOperations({ includeInherited: false });
    await ownHistory.loadChatHistory(params, { fetch });
    await ownHistory.loadChatHistory({ ...params, before: 'older' }, { fetch });
    await ownHistory.searchChat({ ...params, query: 'needle' }, { fetch });
    await defaultChatOperations().searchChat(
      { ...params, query: 'needle' },
      { fetch },
    );
    expect(sentEnvelopes(fetch)).toEqual([
      {
        method: 'chat.timeline',
        params: {
          ...params,
          include_inherited: false,
          include_reflections: false,
        },
      },
      {
        method: 'chat.timeline',
        params: {
          ...params,
          before: 'older',
          include_inherited: false,
          include_summary_state: false,
        },
      },
      {
        method: 'chat.search',
        params: { ...params, query: 'needle', include_inherited: false },
      },
      { method: 'chat.search', params: { ...params, query: 'needle' } },
    ]);
  });

  it('sends an explicitly chosen Cron retry destination only when supplied', async () => {
    const fetch = rpcFetch();
    const delivery = {
      kind: 'chat',
      channel_id: 'chosen',
      platform: 'telegram',
      platform_target: '42',
    };
    await api.retryCronDelivery('job', { fetch });
    await api.retryCronDelivery('job', { delivery, fetch });
    expect(sentEnvelopes(fetch)).toEqual([
      { method: 'automation.retry_delivery', params: { id: 'job' } },
      { method: 'automation.retry_delivery', params: { id: 'job', delivery } },
    ]);
  });
  it('posts the RPC envelope to the server and returns its result', async () => {
    const fetchFunction = rpcFetch({ agents: [] });

    await expect(
      api.rpc(
        'agent.list',
        { visible: true },
        { baseUrl: 'http://localhost:8420/', fetch: fetchFunction },
      ),
    ).resolves.toEqual({ agents: [] });

    expect(fetchFunction).toHaveBeenCalledWith(
      'http://localhost:8420/api/rpc',
      {
        method: 'POST',
        headers: { 'content-type': 'application/json' },
        body: JSON.stringify({
          method: 'agent.list',
          params: { visible: true },
        }),
        signal: undefined,
      },
    );
    expect(api.createRpcEnvelope('agent.list')).toEqual({
      method: 'agent.list',
      params: {},
    });
    await expect(
      api.rpc('agent.list', {}, { fetch: rpcFetch(null) }),
    ).resolves.toBeNull();
  });

  it('rejects unencodable params before sending a request', async () => {
    const fetch = rpcFetch();
    const params = {};
    params.self = params;
    await expect(
      api.rpc('agent.list', params, { fetch }),
    ).rejects.toMatchObject({
      code: RPC_ERROR_INVALID_CLIENT_REQUEST,
      method: 'agent.list',
    });
    expect(fetch).not.toHaveBeenCalled();
  });

  it.each([
    [
      'a server RPC error',
      jsonResponse(
        {
          ok: false,
          error: { code: 'active_run', message: 'session is busy' },
        },
        { status: 200 },
      ),
      { code: 'active_run', message: 'session is busy', status: 200 },
    ],
    [
      'an HTTP error carrying an RPC error envelope',
      jsonResponse(
        {
          ok: false,
          error: { code: 'domain_error', message: 'agent does not exist' },
        },
        { ok: false, status: 404 },
      ),
      { code: 'domain_error', message: 'agent does not exist', status: 404 },
    ],
    [
      'an HTTP error without an RPC envelope',
      jsonResponse({ detail: 'Not Found' }, { ok: false, status: 500 }),
      { code: RPC_ERROR_HTTP, status: 500 },
    ],
    [
      'an HTTP error with a null body',
      jsonResponse(null, { ok: false, status: 503 }),
      { code: RPC_ERROR_HTTP, status: 503 },
    ],
    [
      'an HTTP error with a plain-text body',
      new Response('Forbidden', { status: 403 }),
      { code: RPC_ERROR_HTTP, status: 403 },
    ],
    [
      'a response interrupted after the headers',
      {
        ok: true,
        status: 200,
        json: vi.fn().mockRejectedValue(new TypeError('interrupted')),
      },
      { code: RPC_ERROR_NETWORK, status: 200 },
    ],
    [
      'a successful HTTP response with invalid JSON',
      new Response('{'),
      { code: RPC_ERROR_RESPONSE, status: 200 },
    ],
    [
      'a response without an ok flag',
      jsonResponse({ result: {} }),
      { code: RPC_ERROR_RESPONSE },
    ],
    [
      'a success without a result',
      jsonResponse({ ok: true }, { status: 200 }),
      { code: RPC_ERROR_RESPONSE, status: 200 },
    ],
  ])('rejects %s as an ApiClientError', async (_label, response, error) => {
    await expect(
      api.rpc(
        'chat.stream',
        {},
        { fetch: vi.fn().mockResolvedValue(response) },
      ),
    ).rejects.toMatchObject({
      name: 'ApiClientError',
      method: 'chat.stream',
      ...error,
    });
  });

  it('rejects a failed request as a network error', async () => {
    await expect(
      api.rpc(
        'agent.list',
        {},
        { fetch: vi.fn().mockRejectedValue(new Error('offline')) },
      ),
    ).rejects.toMatchObject({ code: RPC_ERROR_NETWORK, method: 'agent.list' });
  });

  it('normalizes an unknown error shape into an ApiClientError', () => {
    const error = api.normalizeRpcError(null, {
      method: 'agent.list',
      status: 200,
    });

    expect(error).toBeInstanceOf(ApiClientError);
    expect(error).toMatchObject({
      code: 'rpc_error',
      method: 'agent.list',
      status: 200,
    });
  });
});

// Each wrapper's wire contract: the RPC method (the first word of the case
// label) and the params it sends, and the result it resolves to.
describe('RPC wrappers', () => {
  it('applies roster defaults without replacing an explicit Agent selection', async () => {
    const firstAccess = { mode: 'selected', allowed: ['read'] };
    const own = { mode: 'selected', allowed: ['bash'] };
    const defaults = {
      tool_loading_default: { on_demand: true },
      permission_rules_default: null,
    };
    const fetch = rpcFetch({
      defaults,
      agents: [
        {
          id: 'one',
          tool_access: firstAccess,
          allowed_skills: ['*'],
          config: { tool_access: firstAccess, allowed_skills: ['*'] },
        },
        {
          id: 'two',
          tool_access: own,
          allowed_skills: [],
          config: { tool_access: own, allowed_skills: [] },
        },
      ],
      order_revision: 4,
    });
    const roster = await api.listAgents({ fetch });
    expect(roster).not.toHaveProperty('defaults');
    expect(roster.order_revision).toBe(4);
    expect(roster.agents[0]).toMatchObject({
      ...defaults,
      tool_access: firstAccess,
      allowed_skills: ['*'],
      config: { tool_access: firstAccess, allowed_skills: ['*'] },
    });
    expect(roster.agents[1]).toMatchObject({
      ...defaults,
      tool_access: own,
      allowed_skills: [],
      config: { tool_access: own, allowed_skills: [] },
    });
  });

  it('sends agent.apply_access_defaults with selected ids and template values', async () => {
    const fetch = rpcFetch({ updated: ['alpha'], unchanged: ['beta'] });
    const result = await api.applyAgentAccessDefaults(
      {
        agentIds: ['alpha', 'beta'],
        toolAccess: { mode: 'selected', allowed: ['read'] },
        allowedSkills: ['*'],
      },
      { fetch },
    );
    expect(result).toEqual({ updated: ['alpha'], unchanged: ['beta'] });
    expect(JSON.parse(fetch.mock.calls[0][1].body)).toMatchObject({
      method: 'agent.apply_access_defaults',
      params: {
        agent_ids: ['alpha', 'beta'],
        tool_access: { mode: 'selected', allowed: ['read'] },
        allowed_skills: ['*'],
      },
    });
  });

  it('loads the timezone catalog on demand and retains a successful answer', async () => {
    const catalog = { timezones: ['Europe/Berlin', 'UTC'] };
    const fetch = rpcFetch(catalog);
    fetch.mockRejectedValueOnce(new Error('offline'));
    vi.stubGlobal('fetch', fetch);
    try {
      await expect(api.listSettingsTimezones()).rejects.toMatchObject({
        code: RPC_ERROR_NETWORK,
      });
      const first = api.listSettingsTimezones();
      expect(api.listSettingsTimezones()).toBe(first);
      expect(await first).toEqual(catalog);
      expect(await api.listSettingsTimezones()).toEqual(catalog);
      expect(sentEnvelopes(fetch)).toEqual([
        { method: 'settings.timezones', params: {} },
        { method: 'settings.timezones', params: {} },
      ]);
    } finally {
      vi.unstubAllGlobals();
    }
  });

  it('restores inherited Session policies without replacing explicit overrides', async () => {
    const global = { enabled: true };
    const perAgent = { enabled: false };
    const override = { enabled: false, tail: 1024 };
    const fetch = rpcFetch({
      sessions: [{ id: 'one', agent_address: 'constructor' }],
      pinned: [
        { id: 'two', agent_address: 'coder' },
        {
          id: 'three',
          agent_address: 'coder',
          compaction_policy_effective: override,
        },
      ],
      total_count: 3,
      compaction_policy_defaults: { global, agents: { coder: perAgent } },
    });
    const page = await api.listSessions(
      ['constructor', 'coder'],
      {},
      { fetch },
    );
    expect(page).not.toHaveProperty('compaction_policy_defaults');
    expect(page.sessions[0].compaction_policy_effective).toEqual(global);
    expect(page.pinned.map((row) => row.compaction_policy_effective)).toEqual([
      perAgent,
      override,
    ]);
  });

  it('shares overlapping catalog reads until completion or invalidation', async () => {
    const reads = [];
    const fetch = vi.fn(() => new Promise((resolve) => reads.push(resolve)));
    vi.stubGlobal('fetch', fetch);
    try {
      const first = api.listModels();
      const shared = api.listModels();
      const connections = api.listConnections();
      const sharedConnections = api.listConnections();
      expect(fetch).toHaveBeenCalledTimes(2);
      expect(shared).toBe(first);
      expect(sharedConnections).toBe(connections);
      api.invalidateCatalogReads();
      const current = api.listModels();
      expect(fetch).toHaveBeenCalledTimes(3);
      reads[0](jsonResponse({ ok: true, result: { models: ['old'] } }));
      await first;
      expect(api.listModels()).toBe(current);
      reads[1](jsonResponse({ ok: true, result: { connections: [] } }));
      reads[2](jsonResponse({ ok: true, result: { models: ['current'] } }));
      await Promise.all([connections, current]);
      fetch.mockResolvedValue(jsonResponse({ ok: true, result: RESULT }));
      await api.listModels();
      expect(fetch).toHaveBeenCalledTimes(4);
      const own = { signal: new AbortController().signal };
      await Promise.all([api.listModels({}, own), api.listModels({}, own)]);
      expect(fetch).toHaveBeenCalledTimes(6);
    } finally {
      api.invalidateCatalogReads();
      vi.unstubAllGlobals();
    }
  });

  const cursor = {
    active_sort: 2460000,
    agent_id: 'alpha',
    session_id: 'session-35',
  };
  const statisticsWindow = {
    since: '2026-06-01T00:00:00Z',
    until: '2026-06-07T12:00:00Z',
    timezone: 'Europe/Berlin',
    sections: ['tools', 'skills'],
  };
  const subAgentWork = {
    id: 'sub-work-one',
    agent_id: 'worker@project-one',
    session_id: 'child-session',
  };
  const stopTarget = {
    ...subAgentWork,
    scope: 'turn',
    expected_generation_id: 'generation',
    item_id: 'selected',
  };
  const wakePhrases = ['Okay Nabu', 'Hey Jarvis'];
  const conversation = {
    agent_id: 'builder@vbot',
    session_id: 'session-1',
    generation_id: 'gen-1',
  };

  it.each([
    [
      'provider.connect with a named account',
      (o) => api.connectProvider('github', 'github:copilot', 'work', o),
      {
        provider_id: 'github',
        connection_id: 'github:copilot',
        account: 'work',
      },
    ],
    [
      'provider.disconnect with the default account',
      (o) => api.disconnectProvider('github', 'github:copilot', undefined, o),
      {
        provider_id: 'github',
        connection_id: 'github:copilot',
        account: 'default',
      },
    ],
    ['data_store.status', (o) => api.getDataStoreStatus(o), {}],
    ['recall.status', (o) => api.getRecallIndexStatus(o), {}],
    ['activity.list', (o) => api.listBackgroundActivity(o), {}],
    [
      'activity.dismiss',
      (o) => api.dismissBackgroundActivity('recall_index', o),
      { id: 'recall_index' },
    ],
    ['recall.rebuild_index', (o) => api.rebuildRecallIndex(o), {}],
    [
      'data_store.incident_acknowledge',
      (o) => api.acknowledgeDataStoreIncident('incident-1', o),
      { incident_id: 'incident-1' },
    ],
    [
      'statistics.report',
      (o) => api.getStatisticsReport(statisticsWindow, o),
      statisticsWindow,
    ],
    [
      'statistics.report with sparse Usage intervals',
      (o) =>
        api.getStatisticsReport(
          { sections: ['usage'], sparse_usage_series: true },
          o,
        ),
      { sections: ['usage'], sparse_usage_series: true },
    ],
    ['log.list', (o) => api.listLogs(o), {}],
    [
      'log.read',
      (o) => api.readLogFile('2026-05-11', o),
      { file: '2026-05-11' },
    ],
    [
      'log.read',
      (o) =>
        api.readOlderLogEntries('2026-05-11', 4096, { ...o, cursor: 'first' }),
      { file: '2026-05-11', before: 4096, cursor: 'first' },
    ],
    [
      'chat.queue_list',
      (o) => api.listQueue('agent-1', 'session-1', o),
      { agent_id: 'agent-1', session_id: 'session-1' },
    ],
    [
      'files.list for a draft',
      (o) => api.listFiles('agent-1', {}, o),
      { agent_id: 'agent-1' },
    ],
    [
      'files.list for a draft in a chosen Project',
      (o) => api.listFiles('agent-1', { workingProjectId: 'vbot' }, o),
      { agent_id: 'agent-1', working_project_id: 'vbot' },
    ],
    [
      'files.list for a draft on an SSH host',
      (o) =>
        api.listFiles(
          'agent-1',
          { sshDirectory: { host: 'lab', path: '/src' } },
          o,
        ),
      { agent_id: 'agent-1', ssh_directory: { host: 'lab', path: '/src' } },
    ],
    [
      'files.list for a draft in the Workspace',
      (o) => api.listFiles('agent-1', { workingProjectId: null }, o),
      { agent_id: 'agent-1', working_project_id: null },
    ],
    [
      'files.list for a Session',
      (o) => api.listFiles('agent-1', { sessionId: 'session-1' }, o),
      { agent_id: 'agent-1', session_id: 'session-1' },
    ],
    [
      'files.list with the entries of a directory',
      (o) =>
        api.listFiles('agent-1', { sessionId: 'session-1', directory: '' }, o),
      { agent_id: 'agent-1', session_id: 'session-1', directory: '' },
    ],
    [
      'filesystem.list for the places',
      (o) => api.listServerDirectory({}, o),
      { path: null },
    ],
    [
      'filesystem.list for files inside a root',
      (o) =>
        api.listServerDirectory(
          { path: 'docs', root: 'C:/repo', include_files: true, prefix: 'Re' },
          o,
        ),
      { path: 'docs', root: 'C:/repo', include_files: true, prefix: 'Re' },
    ],
    [
      'filesystem.create_directory inside a root',
      (o) =>
        api.createServerDirectory(
          { path: 'docs', name: 'New folder', root: 'C:/repo' },
          o,
        ),
      { path: 'docs', name: 'New folder', root: 'C:/repo' },
    ],
    [
      'session.set_agent_overrides',
      (o) =>
        api.setSessionAgentOverrides(
          'agent-1',
          'session-1',
          { model: null, thinking_effort: 'high' },
          o,
        ),
      {
        agent_id: 'agent-1',
        session_id: 'session-1',
        agent_overrides: { model: null, thinking_effort: 'high' },
      },
    ],
    [
      'session.set_agent_overrides',
      (o) =>
        api.setSessionAgentOverrides(
          'agent-1',
          'session-1',
          { model: 'model-1' },
          { ...o, remember: true, expectedGenerationId: 'original' },
        ),
      {
        agent_id: 'agent-1',
        session_id: 'session-1',
        agent_overrides: { model: 'model-1' },
        remember: true,
        expected_generation_id: 'original',
      },
    ],
    [
      'chat.queue_remove',
      (o) => api.removeFromQueue('agent-1', 'session-1', 'queue-1', o),
      { agent_id: 'agent-1', session_id: 'session-1', item_id: 'queue-1' },
    ],
    [
      'chat.queue_update',
      (o) =>
        api.updateQueueItem('agent-1', 'session-1', 'queue-1', '@notes.md', {
          ...o,
          fileMentions: ['notes.md'],
          expectedFileRoot: '/work',
          expectedContent: ' Original ',
        }),
      {
        agent_id: 'agent-1',
        session_id: 'session-1',
        item_id: 'queue-1',
        content: '@notes.md',
        file_mentions: ['notes.md'],
        expected_file_root: '/work',
        expected_content: ' Original ',
      },
    ],
    [
      'subagent.inspect',
      (o) => api.inspectSubAgentWork(subAgentWork, o),
      subAgentWork,
    ],
    ['subagent.stop', (o) => api.stopSubAgent(stopTarget, o), stopTarget],
    [
      'learning.changes',
      (o) => api.loadLearningChanges('coder', 'run-review', o),
      { agent_id: 'coder', run_id: 'run-review' },
    ],
    [
      'learning.undo',
      (o) => api.undoLearningChanges('coder', 'run-review', o),
      { agent_id: 'coder', run_id: 'run-review' },
    ],
    [
      'learning.undo_skills',
      (o) => api.undoLearningSkills('coder', 'run-review', 'revision-set', o),
      { agent_id: 'coder', run_id: 'run-review', expected: 'revision-set' },
    ],
    [
      'agent.rename',
      (o) => api.renameAgent('coder', 'researcher', o),
      { id: 'coder', new_id: 'researcher' },
    ],
    [
      'agent.reorder',
      (o) => api.reorderAgents(['writer', 'coder'], 3, o),
      { agent_ids: ['writer', 'coder'], expected_revision: 3 },
    ],
    [
      'skill.set_disabled',
      (o) =>
        api.setSkillDisabled('package-id', true, {
          ...o,
          expected_incarnation: 'creation-stamp',
        }),
      {
        id: 'package-id',
        disabled: true,
        expected_incarnation: 'creation-stamp',
      },
    ],
    [
      'memory.list',
      (o) => api.listAgentMemories('coder', o),
      { agent_id: 'coder' },
    ],
    [
      'memory.add',
      (o) =>
        api.addAgentMemory('coder', 'agent', 'Keep tests focused.', {
          ...o,
          expected_incarnation: 'creation-stamp',
        }),
      {
        agent_id: 'coder',
        scope: 'agent',
        content: 'Keep tests focused.',
        expected_incarnation: 'creation-stamp',
      },
    ],
    [
      'memory.replace',
      (o) =>
        api.replaceAgentMemory('coder', 'user', 2, 'Deterministic.', {
          ...o,
          expected_scope_version: 'seen',
        }),
      {
        agent_id: 'coder',
        scope: 'user',
        entry_id: 2,
        content: 'Deterministic.',
        expected_scope_version: 'seen',
      },
    ],
    [
      'memory.remove',
      (o) => api.removeAgentMemory('coder', 'agent', 2, o),
      { agent_id: 'coder', scope: 'agent', entry_id: 2 },
    ],
    [
      'memory.list (Project)',
      (o) => api.listProjectMemories('demo', o),
      { project_id: 'demo' },
    ],
    [
      'memory.add (Project)',
      (o) => api.addProjectMemory('demo', 'Keep changes reviewable.', o),
      {
        project_id: 'demo',
        scope: 'project',
        content: 'Keep changes reviewable.',
      },
    ],
    [
      'memory.replace (Project)',
      (o) =>
        api.replaceProjectMemory('demo', 2, 'Discuss deployment first.', o),
      {
        project_id: 'demo',
        scope: 'project',
        entry_id: 2,
        content: 'Discuss deployment first.',
      },
    ],
    [
      'memory.remove (Project)',
      (o) => api.removeProjectMemory('demo', 2, o),
      { project_id: 'demo', scope: 'project', entry_id: 2 },
    ],
    [
      'memory.history (Project)',
      (o) => api.listProjectMemoryHistory('demo', o),
      { project_id: 'demo' },
    ],
    [
      'memory.revert (Project)',
      (o) => api.revertProjectMemory('demo', 3, o),
      { project_id: 'demo', revisions: [3] },
    ],
    [
      'computers.check_ssh_directory',
      (o) =>
        api.checkSshDirectory({ host: ' devbox ', path: ' /srv/shop ' }, o),
      { ssh_directory: { host: 'devbox', path: '/srv/shop' } },
    ],
    [
      'project.add',
      (o) =>
        api.addProject(
          { ssh_directory: { host: 'devbox', path: '/srv/shop' } },
          o,
        ),
      { ssh_directory: { host: 'devbox', path: '/srv/shop' } },
    ],
    [
      'project.add',
      (o) =>
        api.addProject(
          {
            cwd: 'C:/repos/demo',
            display_name: 'Demo',
            default_agent: 'builder',
            default_model: 'openai/gpt-5.2',
            auto_load: ['AGENTS.md'],
          },
          o,
        ),
      {
        cwd: 'C:/repos/demo',
        display_name: 'Demo',
        default_agent: 'builder',
        default_model: 'openai/gpt-5.2',
        auto_load: ['AGENTS.md'],
      },
    ],
    [
      'project.detect',
      (o) => api.detectProject('C:/repos/demo', o),
      { cwd: 'C:/repos/demo' },
    ],
    ['project.list', (o) => api.listProjects({}, o), {}],
    [
      'project.list (with cached scans)',
      (o) => api.listProjects({ includeScan: true }, o),
      { include_scan: true },
    ],
    ['project.show', (o) => api.showProject('demo', o), { project_id: 'demo' }],
    [
      'project.set (id merged into the changes)',
      (o) =>
        api.setProject('demo', { display_name: 'Renamed', cwd: 'C:/x' }, o),
      { display_name: 'Renamed', cwd: 'C:/x', project_id: 'demo' },
    ],
    [
      'project.rm (archived, identity files not copied by default)',
      (o) => api.removeProject('demo', {}, o),
      { project_id: 'demo', copy_rooted_agent_identity_files: false },
    ],
    [
      'project.rm (Rooted-Agent copy choice, permanent)',
      (o) =>
        api.removeProject(
          'demo',
          { copyRootedAgentIdentityFiles: true, permanent: true },
          o,
        ),
      {
        project_id: 'demo',
        copy_rooted_agent_identity_files: true,
        permanent: true,
      },
    ],
    [
      'agent.delete (archived)',
      (o) => api.deleteAgent('coder', {}, o),
      { id: 'coder' },
    ],
    [
      'agent.delete (permanent)',
      (o) =>
        api.deleteAgent(
          'coder',
          { permanent: true },
          { ...o, expected_incarnation: 'original' },
        ),
      { id: 'coder', permanent: true, expected_incarnation: 'original' },
    ],
    [
      'archive.list (filters and cursor)',
      (o) =>
        api.listArchiveEntries(
          {
            kind: 'session',
            agentId: 'coder',
            projectId: '',
            cursor: { archived_at: '2026-10-01T10:00:00Z', entry_id: 'arc_1' },
            limit: 20,
          },
          o,
        ),
      {
        kind: 'session',
        agent_id: 'coder',
        cursor: { archived_at: '2026-10-01T10:00:00Z', entry_id: 'arc_1' },
        limit: 20,
      },
    ],
    ['archive.list (unfiltered)', (o) => api.listArchiveEntries({}, o), {}],
    [
      'archive.show',
      (o) => api.showArchiveEntry('arc_1', {}, o),
      { entry_id: 'arc_1' },
    ],
    [
      'archive.restore',
      (o) => api.restoreArchiveEntry('arc_1', {}, o),
      { entry_id: 'arc_1' },
    ],
    [
      'archive.restore (as a new id)',
      (o) => api.restoreArchiveEntry('arc_1', { targetId: 'coder-2' }, o),
      { entry_id: 'arc_1', target_id: 'coder-2' },
    ],
    [
      'archive.purge_preview',
      (o) => api.previewArchivePurge({ kind: 'session', agentId: 'coder' }, o),
      { kind: 'session', agent_id: 'coder' },
    ],
    [
      'archive.purge (confirmation)',
      (o) => api.purgeArchiveEntries({ confirmationToken: 'purge-token' }, o),
      { confirmation_token: 'purge-token' },
    ],
    [
      'archive.purge (entries)',
      (o) => api.purgeArchiveEntries({ entryIds: ['arc_1', 'arc_2'] }, o),
      { entry_ids: ['arc_1', 'arc_2'] },
    ],
    [
      'archive.purge (all matching)',
      (o) => api.purgeArchiveEntries({ all: true, projectId: 'demo' }, o),
      { all: true, project_id: 'demo' },
    ],
    [
      'project.set_override (numeric 0 sent verbatim)',
      (o) => api.setOverride('demo', 'builder', 'temperature', 0, o),
      {
        project_id: 'demo',
        agent_id: 'builder',
        field: 'temperature',
        value: 0,
      },
    ],
    [
      'project.clear_override',
      (o) => api.clearOverride('demo', 'builder', 'model', o),
      { project_id: 'demo', agent_id: 'builder', field: 'model' },
    ],
    [
      'session.list',
      (o) =>
        api.listSessions(
          ['alpha', 'builder@vbot'],
          {
            limit: 20,
            cursor,
            includeSubagents: false,
            includeMemoryReflections: false,
            includeSkillReflections: true,
            includeCron: false,
            includeChannels: false,
            requiredSession: { agentId: 'alpha', sessionId: 'session-1' },
          },
          o,
        ),
      {
        agent_ids: ['alpha', 'builder@vbot'],
        compact: true,
        limit: 20,
        cursor,
        include_subagents: false,
        include_memory_reflections: false,
        include_skill_reflections: true,
        include_cron: false,
        include_channels: false,
        required_session: { agent_id: 'alpha', session_id: 'session-1' },
      },
    ],
    [
      'session.project_groups',
      (o) =>
        api.listSessionProjectGroups(
          { limit: 5, includeCron: false, includeChannels: false },
          o,
        ),
      { compact: true, limit: 5, include_cron: false, include_channels: false },
    ],
    [
      'session.list (one Project group)',
      (o) => api.listProjectSessions(null, { limit: 10, cursor }, o),
      { working_project_id: null, compact: true, limit: 10, cursor },
    ],
    [
      'session.activity_list',
      (o) => api.listSessionActivity(['alpha', 'builder@vbot'], o),
      { agent_ids: ['alpha', 'builder@vbot'] },
    ],
    [
      'session.activity_list (empty batch)',
      (o) => api.listSessionActivity([], o),
      { agent_ids: [] },
    ],
    [
      'session.get',
      (o) => api.getSession('builder@vbot', 'session-1', o),
      { agent_id: 'builder@vbot', session_id: 'session-1' },
    ],
    [
      'session.rename',
      (o) => api.renameSession('alpha', 'session-1', 'Release planning', o),
      { agent_id: 'alpha', session_id: 'session-1', title: 'Release planning' },
    ],
    [
      'session.rename (empty title clears it)',
      (o) => api.renameSession('alpha', 'session-1', '', o),
      { agent_id: 'alpha', session_id: 'session-1', title: '' },
    ],
    [
      'session.delete (archived)',
      (o) => api.deleteSession('alpha', 'session-1', {}, o),
      { agent_id: 'alpha', session_id: 'session-1' },
    ],
    [
      'session.delete (permanent)',
      (o) => api.deleteSession('alpha', 'session-1', { permanent: true }, o),
      { agent_id: 'alpha', session_id: 'session-1', permanent: true },
    ],
    [
      'chat.cancel',
      (o) => api.cancelRun('run-1', { reason: 'user' }, o),
      { run_id: 'run-1', reason: 'user' },
    ],
    [
      'chat.cancel (no reason)',
      (o) => api.cancelRun('run-2', undefined, o),
      { run_id: 'run-2' },
    ],
    [
      'chat.work',
      (o) => api.getSessionWork('builder@vbot', 'session-1', o),
      { agent_id: 'builder@vbot', session_id: 'session-1' },
    ],
    [
      'chat.stop_all',
      (o) => api.stopAll('builder@vbot', 'session-1', o),
      { agent_id: 'builder@vbot', session_id: 'session-1' },
    ],
    [
      'chat.stop_all (displayed generation)',
      (o) =>
        api.stopAll('builder@vbot', 'session-1', {
          ...o,
          expectedGenerationId: 'original',
        }),
      {
        agent_id: 'builder@vbot',
        session_id: 'session-1',
        expected_generation_id: 'original',
      },
    ],
    [
      'chat.stop_command',
      (o) => api.stopCommand('session-1', 'cmd_one', o),
      { session_id: 'session-1', command_id: 'cmd_one' },
    ],
    [
      'chat.command_output',
      (o) => api.loadCommandOutput('session-1', 'cmd_one', o),
      { session_id: 'session-1', command_id: 'cmd_one' },
    ],
    [
      'chat.cancel_tool_call',
      (o) =>
        api.cancelToolCall(
          { agentId: 'alpha', runId: 'run-1', toolCallId: 'call-1' },
          o,
        ),
      { agent_id: 'alpha', run_id: 'run-1', tool_call_id: 'call-1' },
    ],
    [
      'chat.cancel_tool_call (no Agent)',
      (o) => api.cancelToolCall({ runId: 'run-1', toolCallId: 'call-1' }, o),
      { run_id: 'run-1', tool_call_id: 'call-1' },
    ],
    [
      'task_model.list_targets',
      (o) => api.listTaskModelTargets('speech_to_text', o),
      { task_type: 'speech_to_text' },
    ],
    [
      'task_model.update',
      (o) =>
        api.updateTaskModelSettings(
          { speech_to_text: { target: 'openai/whisper' } },
          o,
        ),
      { model_tasks: { speech_to_text: { target: 'openai/whisper' } } },
    ],
    [
      'task_model.update (based)',
      (o) =>
        api.updateTaskModelSettings(
          { speech_to_text: { target: 'openai/whisper' } },
          { ...o, base: { speech_to_text: { target: '' } } },
        ),
      {
        model_tasks: { speech_to_text: { target: 'openai/whisper' } },
        base: { model_tasks: { speech_to_text: { target: '' } } },
      },
    ],
    ['terminal.list', (o) => api.listTerminals(o), {}],
    [
      'terminal.start',
      (o) => api.startTerminal({ command: 'codex', args: ['--profile'] }, o),
      { command: 'codex', args: ['--profile'] },
    ],
    [
      'terminal.kill',
      (o) => api.killTerminal('term/one', o),
      { terminal_id: 'term/one' },
    ],
    ['live.status', (o) => api.getLiveVoiceStatus(o), {}],
    [
      'live.status (explicit Chat)',
      (o) => api.getLiveVoiceStatus({ conversation, ...o }),
      { conversation },
    ],
    [
      'live.start (explicit Chat)',
      (o) =>
        api.startLiveCall({ media: 'relay', conversation, wakePhrases }, o),
      { media: 'relay', conversation, wake_phrases: wakePhrases },
    ],
    [
      'live.focus',
      (o) =>
        api.focusLiveCall('call-1', { ...conversation, title: 'ignored' }, o),
      { call_id: 'call-1', ...conversation },
    ],
    [
      'live.start (WebRTC offer)',
      (o) => api.startLiveCall({ media: 'webrtc', sdp: 'offer' }, o),
      { media: 'webrtc', sdp: 'offer' },
    ],
    [
      'live.start (relay drops the SDP)',
      (o) => api.startLiveCall({ media: 'relay', sdp: 'ignored' }, o),
      { media: 'relay' },
    ],
    [
      'live.start (relay with wake phrases)',
      (o) => api.startLiveCall({ media: 'relay', wakePhrases }, o),
      { media: 'relay', wake_phrases: wakePhrases },
    ],
    [
      'live.start (WebRTC with wake phrases)',
      (o) =>
        api.startLiveCall({ media: 'webrtc', sdp: 'offer', wakePhrases }, o),
      { media: 'webrtc', sdp: 'offer', wake_phrases: wakePhrases },
    ],
    [
      'live.start (empty wake phrases left out)',
      (o) => api.startLiveCall({ media: 'relay', wakePhrases: [] }, o),
      { media: 'relay' },
    ],
    ['live.stop', (o) => api.stopLiveCall('call-1', o), { call_id: 'call-1' }],
    [
      'live.ui_result (result)',
      (o) =>
        api.sendLiveUiResult(
          'call-1',
          'request-1',
          { result: { applied: true } },
          o,
        ),
      { call_id: 'call-1', request_id: 'request-1', result: { applied: true } },
    ],
    [
      'live.ui_result (error code)',
      (o) =>
        api.sendLiveUiResult(
          'call-1',
          'request-2',
          { error: 'terminal_not_found' },
          o,
        ),
      {
        call_id: 'call-1',
        request_id: 'request-2',
        error: 'terminal_not_found',
      },
    ],
    [
      'skill.install (source link)',
      (o) =>
        api.installSkill(
          { source: 'https://example.test/demo.skill', scope: 'global' },
          o,
        ),
      { source: 'https://example.test/demo.skill', scope: 'global' },
    ],
    [
      'skill.set_pinned',
      (o) =>
        api.setSkillPinned('agent:main', 'deploy', true, {
          ...o,
          expected_incarnation: 'stamp',
        }),
      {
        scope: 'agent:main',
        name: 'deploy',
        pinned: true,
        expected_incarnation: 'stamp',
      },
    ],
    ['skill.inventory', (o) => api.skillInventory(o), { include_usage: false }],
    ['skill.usage', (o) => api.skillUsage(o), {}],
    [
      'skill.usage (overview)',
      (o) => api.skillUsage({ ...o, includeOverview: true }),
      { include_overview: true },
    ],
    ['skill.activity', (o) => api.skillActivity(o), {}],
    [
      'skill.history',
      (o) => api.skillHistory('global', 'deploy', 50, o),
      { scope: 'global', name: 'deploy', limit: 50 },
    ],
    [
      'skill.revert',
      (o) => api.revertSkillRevisions('global', [7, 9], o),
      { scope: 'global', revisions: [7, 9] },
    ],
    [
      'skill.revert (bound private home)',
      (o) =>
        api.revertSkillRevisions('agent:main', [7], {
          ...o,
          expected_incarnation: 'stamp',
        }),
      { scope: 'agent:main', revisions: [7], expected_incarnation: 'stamp' },
    ],
    [
      'librarian.status',
      (o) => api.librarianStatus('main', o),
      { agent_id: 'main' },
    ],
    ['librarian.overview', (o) => api.librarianOverview(o), {}],
    ['librarian.run', (o) => api.runLibrarian('main', o), { agent_id: 'main' }],
    [
      'librarian.undo',
      (o) =>
        api.undoLibrarianPass(
          'main',
          { startedAt: '2026-10-29T10:00:00.123456Z' },
          o,
        ),
      { agent_id: 'main', started_at: '2026-10-29T10:00:00.123456Z' },
    ],
    [
      'librarian.undo',
      (o) =>
        api.undoLibrarianPass(
          'main',
          { passId: 'lp_one', startedAt: '2026-10-29T10:00:00.123456Z' },
          o,
        ),
      { agent_id: 'main', pass_id: 'lp_one' },
    ],
    [
      'skill.restore',
      (o) => api.restoreSkill('global', 'deploy_01', o),
      { scope: 'global', archive_id: 'deploy_01' },
    ],
    [
      'skill.purge',
      (o) => api.purgeSkill('global', 'deploy_01', o),
      { scope: 'global', archive_id: 'deploy_01' },
    ],
    [
      'task_model.local_setup_status',
      (o) => api.getLocalSetupStatus('local/granite-embedding-r2', o),
      { target: 'local/granite-embedding-r2' },
    ],
    [
      'task_model.local_setup_install',
      (o) => api.installLocalSetup('local/granite-embedding-r2', o),
      { target: 'local/granite-embedding-r2' },
    ],
    [
      'task_model.local_setup_cancel',
      (o) => api.cancelLocalSetup('local/granite-embedding-r2', o),
      { target: 'local/granite-embedding-r2' },
    ],
    ['speech.local_memory_status', (o) => api.getLocalSpeechMemory(o), {}],
    [
      'speech.local_unload',
      (o) => api.unloadLocalSpeech('local/qwen3-asr-1.7b', o),
      { target: 'local/qwen3-asr-1.7b' },
    ],
    [
      'speech.prepare_transcription',
      (o) => api.prepareSpeechTranscription(o),
      {},
    ],
    [
      'channel.telegram.pending',
      (o) =>
        api.getPendingTelegramSetup(
          { agent_id: 'alpha', project_id: 'docs', session_id: 's1' },
          o,
        ),
      { agent_id: 'alpha', project_id: 'docs', session_id: 's1' },
    ],
    [
      'channel.telegram.step',
      (o) =>
        api.advanceTelegramSetup(
          { setup_id: 'draft', action: 'token', token: 'token-sentinel' },
          o,
        ),
      { setup_id: 'draft', action: 'token', token: 'token-sentinel' },
    ],
    ['secrets.list', (o) => api.listCredentials(o), {}],
    [
      'secrets.set',
      (o) => api.setCredential('SKILL_TOKEN', 'value-1', o),
      { name: 'SKILL_TOKEN', value: 'value-1' },
    ],
    [
      'secrets.unset',
      (o) => api.unsetCredential('SKILL_TOKEN', o),
      { name: 'SKILL_TOKEN' },
    ],
    ['devices.list', (o) => api.listDevices(o), {}],
    [
      'devices.rename',
      (o) => api.renameDevice('dev-1', 'Laptop', o),
      { id: 'dev-1', name: 'Laptop' },
    ],
    ['devices.revoke', (o) => api.revokeDevice('dev-1', o), { id: 'dev-1' }],
    ['devices.revoke_others', (o) => api.revokeOtherDevices(o), {}],
    ['devices.logout', (o) => api.logOutDevice(o), {}],
    [
      'devices.pending',
      (o) => api.getPendingPairing('K7QM-4XPA', o),
      { code: 'K7QM-4XPA' },
    ],
    [
      'devices.approve',
      (o) => api.approvePairing('K7QM-4XPA', o),
      { code: 'K7QM-4XPA' },
    ],
    [
      'devices.deny',
      (o) => api.denyPairing('K7QM-4XPA', o),
      { code: 'K7QM-4XPA' },
    ],
  ])('sends %s', async (label, call, params) => {
    const fetchFunction = rpcFetch();

    await expect(call({ fetch: fetchFunction })).resolves.toEqual(RESULT);

    expect(sentEnvelopes(fetchFunction)).toEqual([
      { method: label.split(' ')[0], params },
    ]);
  });

  // Wrappers check each required id with the same shared check; the empty Run
  // id stands for all of them. The other cases are distinct request rules.
  it.each([
    ['an empty RPC method', () => api.createRpcEnvelope('', {}), undefined],
    [
      'non-object RPC params',
      () => api.createRpcEnvelope('agent.list', []),
      'agent.list',
    ],
    [
      'an empty Run id',
      () => api.cancelRun('', { reason: 'user' }),
      'chat.cancel',
    ],
    [
      'a non-boolean Skill disabled flag',
      () => api.setSkillDisabled('review-id', 'yes'),
      'skill.set_disabled',
    ],
    [
      'a non-boolean Skill shared flag',
      () => api.shareSkill('main', 'review', 'yes'),
      'skill.share',
    ],
    [
      'a non-boolean Skill pinned flag',
      () => api.setSkillPinned('global', 'review', 'yes'),
      'skill.set_pinned',
    ],
    [
      'a Skill history without a positive limit',
      () => api.skillHistory('global', 'review', 0),
      'skill.history',
    ],
    [
      'a Skill revert naming a non-positive revision',
      () => api.revertSkillRevisions('global', [3, 0]),
      'skill.revert',
    ],
    [
      'a Librarian undo without a pass identity',
      () => api.undoLibrarianPass('main', {}),
      'librarian.undo',
    ],
    [
      'an unknown Memory scope',
      () => api.addAgentMemory('coder', 'other', 'Fact'),
      'memory.add',
    ],
    [
      'a non-positive Memory entry id',
      () => api.removeAgentMemory('coder', 'agent', 0),
      'memory.remove',
    ],
    [
      'an undo without a Run id',
      () => api.undoLearningChanges('coder', ''),
      'learning.undo',
    ],
    [
      'a Project without cwd',
      () => api.addProject({ display_name: 'Demo' }),
      'project.add',
    ],
    [
      'an SSH Project with a blank directory',
      () => api.addProject({ ssh_directory: { host: 'devbox', path: '  ' } }),
      'project.add',
    ],
    [
      'an SSH setup check with a blank directory',
      () => api.checkSshDirectory({ host: 'devbox', path: '  ' }),
      'computers.check_ssh_directory',
    ],
    [
      'an archive purge without entries',
      () => api.purgeArchiveEntries({ entryIds: [] }),
      'archive.purge',
    ],
    [
      'an archive purge naming entries and all',
      () => api.purgeArchiveEntries({ entryIds: ['arc_1'], all: true }),
      'archive.purge',
    ],
    [
      'an archive purge mixing a confirmation with filters',
      () =>
        api.purgeArchiveEntries({
          confirmationToken: 'purge-token',
          kind: 'agent',
        }),
      'archive.purge',
    ],
    [
      'non-object Project changes',
      () => api.setProject('demo', null),
      'project.set',
    ],
    [
      'a directory listing with an empty root',
      () => api.listServerDirectory({ path: '', root: '' }),
      'filesystem.list',
    ],
    [
      'a new folder without a name',
      () => api.createServerDirectory({ path: 'C:/repo', name: '' }),
      'filesystem.create_directory',
    ],
    [
      'a blank Agent id in an activity batch',
      () => api.listSessionActivity(['alpha', '  ']),
      'session.activity_list',
    ],
    [
      'non-object task Model settings',
      () => api.updateTaskModelSettings([]),
      'task_model.update',
    ],
    [
      'task model options without task type',
      () => api.getTaskModelOptions('', 'target'),
      'task_model.options',
    ],
    [
      'an unknown Live media',
      () => api.startLiveCall({ media: 'sip' }),
      'live.start',
    ],
    ['a Live start without request', () => api.startLiveCall(), 'live.start'],
    [
      'a Live conversation missing a Session',
      () =>
        api.startLiveCall({
          media: 'relay',
          conversation: { agent_id: 'main' },
        }),
      'live.start',
    ],
    [
      'an empty generation on a Live Session switch',
      () => api.focusLiveCall('call-1', { ...conversation, generation_id: '' }),
      'live.focus',
    ],
    [
      'a WebRTC Live start without SDP offer',
      () => api.startLiveCall({ media: 'webrtc', sdp: '' }),
      'live.start',
    ],
    [
      'wake phrases that are not a list',
      () => api.startLiveCall({ media: 'relay', wakePhrases: 'Okay Nabu' }),
      'live.start',
    ],
    [
      'an empty wake phrase',
      () => api.startLiveCall({ media: 'relay', wakePhrases: [''] }),
      'live.start',
    ],
    [
      'more wake phrases than the server accepts',
      () =>
        api.startLiveCall({
          media: 'relay',
          wakePhrases: Array.from(
            { length: 9 },
            (_, index) => `Phrase ${index}`,
          ),
        }),
      'live.start',
    ],
    ...[
      {},
      { result: { applied: true }, error: 'operation_failed' },
      { result: ['not', 'an', 'object'] },
      { error: '' },
    ].map((outcome) => [
      `the ambiguous Live UI outcome ${JSON.stringify(outcome)}`,
      () => api.sendLiveUiResult('call-1', 'request-1', outcome),
      'live.ui_result',
    ]),
  ])('rejects %s before sending', (_label, call, method) => {
    const fetchFunction = vi.fn();
    vi.stubGlobal('fetch', fetchFunction);

    expect(call).toThrow(invalidRequest(method));
    expect(fetchFunction).not.toHaveBeenCalled();
  });
});

describe('HTTP media transfers', () => {
  it('uploads a client Skill archive as multipart form data', async () => {
    const fetch = vi
      .fn()
      .mockResolvedValue(
        jsonResponse({ operation: 'installed', name: 'demo' }),
      );
    const signal = new AbortController().signal;

    const result = await api.installSkillArchive(
      new File(['archive-sentinel'], 'demo.skill'),
      { scope: 'agent:main', path: 'skills/demo', dry_run: false },
      { fetch, signal },
    );

    const [url, request] = fetch.mock.calls[0];
    expect(url).toBe(
      '/api/skills/install?scope=agent%3Amain&path=skills%2Fdemo&dry_run=false',
    );
    expect(request.body).toBeInstanceOf(FormData);
    expect(await request.body.get('file').text()).toBe('archive-sentinel');
    expect(request.signal).toBe(signal);
    expect(result.operation).toBe('installed');
  });

  it.each([
    [
      'an upload failure with its detail',
      jsonResponse(
        { detail: 'upload-error-sentinel' },
        { ok: false, status: 413 },
      ),
      { code: RPC_ERROR_HTTP, message: 'upload-error-sentinel', status: 413 },
    ],
    [
      'a changed Skill source with its retry reason',
      jsonResponse(
        { detail: 'changed', data: { reason: 'skill_source_changed' } },
        { ok: false, status: 400 },
      ),
      {
        code: RPC_ERROR_HTTP,
        details: { data: { reason: 'skill_source_changed' } },
      },
    ],
    [
      'a success without operation',
      jsonResponse({}),
      { code: RPC_ERROR_RESPONSE },
    ],
  ])(
    'rejects %s from a Skill archive upload',
    async (_label, response, error) => {
      await expect(
        api.installSkillArchive(
          new Blob(['archive']),
          { scope: 'global' },
          { fetch: vi.fn().mockResolvedValue(response) },
        ),
      ).rejects.toMatchObject(error);
    },
  );

  it('uploads an attachment and returns its metadata', async () => {
    const metadata = {
      attachment_id: 'attachment-text-1',
      filename: 'notes.txt',
      media_type: 'text/plain',
      size_bytes: 5,
    };
    const fetchFunction = vi
      .fn()
      .mockResolvedValue(jsonResponse(metadata, { status: 200 }));

    await expect(
      api.uploadAttachment(
        new File(['hello'], 'notes.txt', { type: 'text/plain' }),
        { fetch: fetchFunction },
      ),
    ).resolves.toEqual(metadata);
  });

  it.each(['attachment', 'transcription'])(
    'keeps HTTP refusals distinct from uncertain %s results across draft handoff',
    async (kind) => {
      const { createMediaTransfer, interruptedTransfer } =
        await import('../api/mediaTransfers.js');
      vi.useFakeTimers({ toFake: ['Date'] });
      onTestFinished(() => vi.useRealTimers());
      const send =
        kind === 'attachment' ? api.uploadAttachment : api.transcribeSpeech;
      const file = new File(['a'], 'a.txt');
      for (const [status, body, retryAfter, interrupted] of [
        [413, '<html>Too large</html>', null, false],
        [415, '', null, false],
        [503, '{"detail":"offline"}', 120, true],
        [200, '{', null, true],
      ]) {
        const response = new Response(body, {
          status,
          headers: retryAfter ? { 'Retry-After': String(retryAfter) } : {},
        });
        const transfer = createMediaTransfer(kind);
        const fetch = vi
          .fn()
          .mockResolvedValueOnce(jsonResponse({ ticket: 'ticket' }))
          .mockResolvedValueOnce(response);
        const attempt = () => send(file, { fetch, transfer });
        const error = await attempt().catch((reason) => reason);
        expect(error).toMatchObject({
          status,
          code: status === 200 ? RPC_ERROR_RESPONSE : RPC_ERROR_HTTP,
        });
        expect(error.retryAt).toBe(
          retryAfter ? Date.now() + retryAfter * 1000 : undefined,
        );
        expect(interruptedTransfer(error)).toBe(interrupted);
        if (!interrupted || retryAfter) {
          // A composer reopening after the previous one was torn down
          // must not even query the ticket until the refusal allows it.
          await expect(attempt()).rejects.toBe(error);
          expect(fetch).toHaveBeenCalledTimes(2);
        }
        if (retryAfter) {
          vi.setSystemTime(error.retryAt);
          fetch.mockResolvedValueOnce(new Response('', { status: 410 }));
          await expect(attempt()).rejects.toHaveProperty('status', 410);
          expect(fetch.mock.calls[2][1].method).toBe('GET');
        }
      }
    },
  );

  it.each(['attachment', 'transcription'])(
    'recovers the lost %s result without uploading a second time',
    async (kind) => {
      const { createMediaTransfer } = await import('../api/mediaTransfers.js');
      const transfer = createMediaTransfer(kind);
      const result =
        kind === 'attachment'
          ? {
              attachment_id: 'att_1',
              filename: 'a.txt',
              media_type: 'text/plain',
              size_bytes: 1,
            }
          : { text: 'only once' };
      const fetch = vi
        .fn()
        .mockResolvedValueOnce(jsonResponse({ ticket: 'ticket' }))
        .mockRejectedValueOnce(new TypeError('answer lost'))
        .mockResolvedValueOnce(jsonResponse(result))
        .mockResolvedValueOnce(new Response(null, { status: 204 }));
      const send = () =>
        kind === 'attachment'
          ? api.uploadAttachment(new File(['a'], 'a.txt'), { fetch, transfer })
          : api.transcribeSpeech(new Blob(['a']), { fetch, transfer });
      await expect(send()).rejects.toHaveProperty('code', 'network_error');
      await expect(send()).resolves.toEqual(result);
      expect(fetch.mock.calls.map(([, request]) => request.method)).toEqual([
        'POST',
        'POST',
        'GET',
        'DELETE',
      ]);
      expect(fetch.mock.calls[1][1].headers['X-Vbot-Media-Transfer']).toBe(
        'ticket',
      );
      expect(fetch.mock.calls[2][1].headers['X-Vbot-Media-Transfer']).toBe(
        'ticket',
      );
    },
  );

  it('keeps the ticket retryable when a transient media lookup returns null JSON', async () => {
    const { createMediaTransfer, interruptedTransfer } =
      await import('../api/mediaTransfers.js');
    const transfer = createMediaTransfer('attachment');
    const result = {
      attachment_id: 'att_1',
      filename: 'a.txt',
      media_type: 'text/plain',
      size_bytes: 1,
    };
    const fetch = vi
      .fn()
      .mockResolvedValueOnce(jsonResponse({ ticket: 'ticket' }))
      .mockRejectedValueOnce(new TypeError('answer lost'))
      .mockResolvedValueOnce(new Response('null', { status: 502 }))
      .mockResolvedValueOnce(new Response('null', { status: 200 }))
      .mockResolvedValueOnce(jsonResponse(result))
      .mockResolvedValueOnce(new Response(null, { status: 204 }));
    const send = () =>
      api.uploadAttachment(new File(['a'], 'a.txt'), { fetch, transfer });

    await expect(send()).rejects.toHaveProperty('code', 'network_error');
    const error = await send().catch((reason) => reason);
    expect(error).toHaveProperty('status', 502);
    expect(interruptedTransfer(error)).toBe(true);
    await expect(send()).rejects.toHaveProperty('code', RPC_ERROR_RESPONSE);
    await expect(send()).resolves.toEqual(result);
    expect(fetch.mock.calls.map(([, request]) => request.method)).toEqual([
      'POST',
      'POST',
      'GET',
      'GET',
      'GET',
      'DELETE',
    ]);
  });

  it('uploads recorded audio and returns the transcription', async () => {
    const fetchFunction = vi
      .fn()
      .mockResolvedValue(
        jsonResponse({ text: 'hello world' }, { status: 200 }),
      );

    await expect(
      api.transcribeSpeech(new Blob(['abc'], { type: 'audio/webm' }), {
        fetch: fetchFunction,
      }),
    ).resolves.toEqual({ text: 'hello world' });

    const [url, request] = fetchFunction.mock.calls[0];
    expect(url).toBe('/api/speech/transcribe');
    expect(request.method).toBe('POST');
    expect(request.body).toBeInstanceOf(FormData);
  });

  it('reports streamed transcription phases across chunk boundaries before the transcript', async () => {
    const events = [
      { type: 'progress', phase: 'queued', elapsed_seconds: 1 },
      { type: 'progress', phase: 'loading', elapsed_seconds: 2 },
      { type: 'progress', phase: 'transcribing', elapsed_seconds: 3 },
      { type: 'result', result: { text: 'Grüße' } },
    ];
    const bytes = new TextEncoder().encode(
      events.map((item) => JSON.stringify(item)).join('\n') + '\n',
    );
    const response = new Response(
      new ReadableStream({
        start(controller) {
          for (let index = 0; index < bytes.length; index += 3)
            controller.enqueue(bytes.slice(index, index + 3));
          controller.close();
        },
      }),
      { headers: { 'Content-Type': 'application/x-ndjson' } },
    );
    const onProgress = vi.fn();
    const fetchFunction = vi.fn().mockResolvedValue(response);

    await expect(
      api.transcribeSpeech(new Blob(['audio']), {
        fetch: fetchFunction,
        onProgress,
      }),
    ).resolves.toEqual({ text: 'Grüße' });

    expect(onProgress.mock.calls.map(([event]) => event.phase)).toEqual([
      'queued',
      'loading',
      'transcribing',
    ]);
    expect(fetchFunction.mock.calls[0][1].headers.Accept).toBe(
      'application/x-ndjson',
    );
  });

  it.each([
    [
      'an error event',
      '{"type":"error","detail":"test-owned sentinel","status":409}\n',
      RPC_ERROR_HTTP,
    ],
    [
      'a stream that ends without result',
      '{"type":"progress","phase":"loading"}\n',
      RPC_ERROR_RESPONSE,
    ],
  ])('rejects a transcription stream with %s', async (_label, body, code) => {
    const fetchFunction = vi.fn().mockResolvedValue(
      new Response(body, {
        headers: { 'Content-Type': 'application/x-ndjson' },
      }),
    );

    await expect(
      api.transcribeSpeech(new Blob(['audio']), {
        fetch: fetchFunction,
        onProgress: vi.fn(),
      }),
    ).rejects.toMatchObject({ code });
  });

  it('streams synthesis progress and returns the server-owned audio artifact', async () => {
    const onProgress = vi.fn();
    const onPlayback = vi.fn();
    const fetch = vi
      .fn()
      .mockResolvedValue(
        new Response(
          '{"type":"progress","phase":"loading","elapsed_seconds":12}\n' +
            '{"type":"playback","url":"/api/speech/playback/stream_test"}\n' +
            '{"type":"result","result":{"url":"/api/speech/artifacts/aud_test"}}\n',
        ),
      );

    const result = await api.previewSpeech('test-owned text', {
      fetch,
      onProgress,
      onPlayback,
      baseUrl: 'http://localhost:9000',
    });

    expect(fetch.mock.calls[0][0]).toBe(
      'http://localhost:9000/api/speech/synthesize',
    );
    expect(JSON.parse(fetch.mock.calls[0][1].body)).toEqual({
      text: 'test-owned text',
    });
    expect(onProgress).toHaveBeenCalledExactlyOnceWith({
      type: 'progress',
      phase: 'loading',
      elapsed_seconds: 12,
    });
    expect(result.url).toBe('/api/speech/artifacts/aud_test');
    expect(onPlayback).toHaveBeenCalledExactlyOnceWith({
      url: '/api/speech/playback/stream_test',
    });
  });

  it.each([
    [
      'an audio URL outside the server artifacts',
      '{"type":"result","result":{"url":"https://external.example/audio"}}\n',
      RPC_ERROR_RESPONSE,
    ],
    [
      'a stream that ends without result',
      '{"type":"progress","phase":"loading"}\n',
      RPC_ERROR_RESPONSE,
    ],
    [
      'an error event',
      '{"type":"error","detail":"test-owned error","status":502}\n',
      RPC_ERROR_HTTP,
    ],
  ])('rejects a synthesis stream with %s', async (_label, body, code) => {
    await expect(
      api.previewSpeech('hello', {
        fetch: vi.fn().mockResolvedValue(new Response(body)),
      }),
    ).rejects.toMatchObject({ code });
  });
});

describe('getServedWebuiBuild()', () => {
  it('distinguishes a failed build read from an absent marker', async () => {
    const fetch = vi.fn().mockResolvedValue(new Response('', { status: 503 }));
    await expect(api.getServedWebuiBuild({ fetch })).rejects.toMatchObject({
      code: RPC_ERROR_HTTP,
      status: 503,
    });
  });
  it.each([
    ['the served build id', new Response('{"build_id":"b1"}'), 'b1'],
    [
      'null for the page served for an unknown path',
      new Response('<html>'),
      null,
    ],
    ['null for a missing file', new Response('', { status: 404 }), null],
  ])('reads %s past the browser cache', async (_label, response, expected) => {
    const fetchFunction = vi.fn().mockResolvedValue(response);

    await expect(
      api.getServedWebuiBuild({ fetch: fetchFunction }),
    ).resolves.toBe(expected);
    expect(fetchFunction).toHaveBeenCalledWith(
      '/build.json',
      expect.objectContaining({ cache: 'no-store' }),
    );
  });
});
