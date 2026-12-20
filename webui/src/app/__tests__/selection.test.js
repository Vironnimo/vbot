// @vitest-environment jsdom

import {
  afterEach,
  beforeEach,
  describe,
  expect,
  it,
  onTestFinished,
  vi,
} from 'vitest';
import {
  createChatNavigationHarness,
  createSelectionHarness,
} from './selection.support.svelte.js';

const { listAgents, listProjects, reorderProjects } = vi.hoisted(() => ({
  listAgents: vi.fn(),
  listProjects: vi.fn(),
  reorderProjects: vi.fn(),
}));
vi.mock('$lib/api.js', () => ({ listAgents, listProjects, reorderProjects }));

function deferred() {
  let resolve;
  const promise = new Promise((done) => {
    resolve = done;
  });
  return { promise, resolve };
}

describe('App selection', () => {
  let selection;
  let dispose;
  beforeEach(() => {
    localStorage.clear();
    listAgents.mockReset();
    listProjects.mockReset();
    reorderProjects.mockReset();
    ({ selection, dispose } = createSelectionHarness());
  });
  afterEach(() => {
    selection.destroy();
    dispose();
  });

  it('falls back to a Chat Agent but retains an existing hidden selection', () => {
    const agents = [
      { id: 'helper', placement: { kind: 'helper' } },
      { id: 'chat' },
    ];
    selection.syncAgents(agents);
    expect(selection.selectedAgentId).toBe('chat');
    selection.selectAgent('helper');
    selection.syncAgents(agents);
    expect(selection.selectedAgentId).toBe('helper');
    selection.syncAgents([{ id: 'hidden', placement: { kind: 'helper' } }]);
    expect(selection.selectedAgentId).toBe('hidden');
  });

  it.each([
    ['browsed', 'browsed'],
    [null, 'working'],
  ])(
    'restores management selection %s alongside the Chat Project',
    (saved, expected) => {
      selection.destroy();
      dispose();
      localStorage.setItem('vbot.selectedProjectId', 'working');
      if (saved) localStorage.setItem('vbot.managedProjectId', saved);
      ({ selection, dispose } = createSelectionHarness());

      expect(selection.selectedProjectId).toBe('working');
      expect(selection.managedProjectId).toBe(expected);
    },
  );

  it('keeps the newest roster and selection when an older server read arrives last', async () => {
    const older = deferred();
    listAgents
      .mockReturnValueOnce(older.promise)
      .mockResolvedValueOnce({
        agents: [null, { id: 'beta' }, { id: 'beta' }, {}],
      })
      .mockResolvedValueOnce({ agents: {} });
    const initial = selection.reloadAgentsFromServer();
    await selection.reloadAgentsFromServer();
    older.resolve({ agents: [{ id: 'deleted' }] });
    await initial;
    expect(selection.agents).toEqual([{ id: 'beta' }]);
    expect(selection.selectedAgentId).toBe('beta');
    expect(selection.agentsRefreshToken).toBe(1);
    await selection.reloadAgentsFromServer();
    expect(selection.agentsError).toBeTruthy();
    expect(selection.agents).toEqual([{ id: 'beta' }]);
    expect(selection.selectedAgentId).toBe('beta');
  });

  it.each(['syncAgents', 'refreshAgents'])(
    'keeps a roster published by %s over a pending server read',
    async (publish) => {
      const response = deferred();
      listAgents.mockReturnValueOnce(response.promise).mockResolvedValueOnce({
        agents: [{ id: 'renamed', name: 'Canonical' }],
      });
      const loading = selection.reloadAgentsFromServer();
      selection[publish]([{ id: 'renamed' }]);
      response.resolve({ agents: [{ id: 'old' }] });
      await loading;
      expect(selection.selectedAgentId).toBe('renamed');
      expect(selection.agents).toEqual([{ id: 'renamed', name: 'Canonical' }]);
      expect(listAgents).toHaveBeenCalledTimes(2);
      expect(selection.agentsRefreshToken).toBe(
        publish === 'refreshAgents' ? 2 : 1,
      );
    },
  );

  it.each([
    ['alone', null, [{ id: 'alpha' }]],
    [
      'after a child published a roster',
      [{ id: 'renamed' }],
      [{ id: 'renamed' }],
    ],
  ])(
    'seeds the mount roster %s with one read and no refresh token',
    async (_case, published, expected) => {
      const response = deferred();
      listAgents.mockReturnValueOnce(response.promise);
      const seeding = selection.seedAgentsFromServer();
      if (published) selection.syncAgents(published);
      response.resolve({ agents: [{ id: 'alpha' }] });
      await seeding;
      expect(selection.agents).toEqual(expected);
      expect(listAgents).toHaveBeenCalledTimes(1);
      expect(selection.agentsRefreshToken).toBe(0);
    },
  );

  it.each([
    ['earlier', 'gamma'],
    ['one', 'alpha'],
    ['idle', 'alpha'],
  ])(
    'tells each subscribed surface of a replayed Agent rename before reconciling Session %s',
    async (sessionId, expected) => {
      listAgents.mockResolvedValue({
        agents: [{ id: 'alpha', current_session_id: 'idle' }, { id: 'gamma' }],
      });
      await selection.seedAgentsFromServer();
      // A Chat area can publish an older local pointer. It is not evidence
      // that the Session belongs to the Agent that reused this id.
      selection.syncAgents([
        { id: 'alpha', current_session_id: 'earlier' },
        { id: 'gamma' },
      ]);
      const { chat, navigator, dispose } =
        createChatNavigationHarness(selection);
      onTestFinished(dispose);
      chat.handleSessionNavigation({ agentId: 'alpha', sessionId });
      const seen = [];
      selection.subscribeAgentRenames((oldId, newId, runs) =>
        seen.push([oldId, newId, selection.selectedAgentId, runs]),
      );
      const unsubscribe = selection.subscribeAgentRenames(() =>
        seen.push('unsubscribed'),
      );
      unsubscribe();

      const activeRuns = [
        { agent_id: 'alpha', session_id: 'one', run_id: 'current' },
      ];
      selection.remapIdentityAgentId(
        'alpha',
        'gamma',
        activeRuns,
        chat.shownSession,
      );
      chat.remapIdentityAgentId('alpha', 'gamma', activeRuns);

      expect(seen).toEqual([['alpha', 'gamma', 'alpha', activeRuns]]);
      expect(selection.selectedAgentId).toBe(expected);
      expect(chat.shownSession).toMatchObject({ agentId: expected, sessionId });
      expect(navigator.location.place).toEqual([expected, sessionId]);
      expect(navigator.location.extra.selection.agentId).toBe(expected);
    },
  );

  it('moves the shown Session through a rename chain before a new roster arrives', async () => {
    const previous = {
      agents: [{ id: 'alpha', current_session_id: 'earlier' }, { id: 'gamma' }],
    };
    const response = deferred();
    listAgents
      .mockResolvedValueOnce(previous)
      .mockReturnValueOnce(response.promise);
    await selection.seedAgentsFromServer();
    const refreshing = selection.reloadAgentsFromServer();
    selection.resetReplayRoster();
    expect(selection.serverAgents).toEqual([]);
    response.resolve(previous);
    await refreshing;
    const { chat, navigator, dispose } = createChatNavigationHarness(selection);
    onTestFinished(dispose);
    chat.handleSessionNavigation({ agentId: 'alpha', sessionId: 'earlier' });
    for (const [from, to] of [
      ['gamma', 'delta'],
      ['alpha', 'gamma'],
    ]) {
      selection.remapIdentityAgentId(from, to, [], chat.shownSession);
      chat.remapIdentityAgentId(from, to, []);
    }
    expect(selection.selectedAgentId).toBe('gamma');
    expect(navigator.location.place).toEqual(['gamma', 'earlier']);
  });

  it('ignores a server read after its App owner is destroyed', async () => {
    const response = deferred();
    listAgents.mockReturnValueOnce(response.promise);
    const loading = selection.reloadAgentsFromServer();
    selection.destroy();
    response.resolve({ agents: [{ id: 'alpha' }] });
    await loading;
    expect(selection.agents).toEqual([]);
    expect(selection.selectedAgentId).toBe('');
    expect(selection.agentsRefreshToken).toBe(0);
  });

  it('keeps the newest valid Project catalog across stale responses and transient errors', async () => {
    const stale = deferred();
    listProjects
      .mockReturnValueOnce(stale.promise)
      .mockResolvedValueOnce({
        projects: [
          null,
          { project_id: 'newest-project' },
          { project_id: 'newest-project' },
          {},
        ],
      })
      .mockResolvedValueOnce({ projects: {} })
      .mockRejectedValueOnce(new Error('temporary project failure'));
    const projectIds = () =>
      selection.projects.map((project) => project.project_id);

    const initial = selection.loadProjects();
    expect(selection.projectsLoaded).toBe(false);
    await expect(selection.loadProjects()).resolves.toBe(true);
    expect(projectIds()).toEqual(['newest-project']);
    expect(selection.projectsLoaded).toBe(true);
    // Chat's Agent picker lists every Project's Team from the cached scans.
    expect(listProjects).toHaveBeenLastCalledWith({ includeScan: true });

    stale.resolve({ projects: [{ project_id: 'stale-project' }] });
    await expect(initial).resolves.toBe(false);
    expect(projectIds()).toEqual(['newest-project']);

    await expect(selection.loadProjects()).resolves.toBe(false);
    expect(projectIds()).toEqual(['newest-project']);
    await expect(selection.loadProjects()).resolves.toBe(false);
    expect(projectIds()).toEqual(['newest-project']);
  });

  it('saves a Project order against the listed revision and reloads a refused one', async () => {
    let stored = { ids: ['alpha', 'beta'], revision: 3 };
    listProjects.mockImplementation(async () => ({
      projects: stored.ids.map((projectId) => ({ project_id: projectId })),
      order_revision: stored.revision,
    }));
    reorderProjects
      .mockImplementationOnce(async (ids) => {
        stored = { ids, revision: 4 };
        return { order_revision: 4 };
      })
      .mockRejectedValueOnce(new Error('order changed'));
    const projectIds = () =>
      selection.projects.map((project) => project.project_id);
    await selection.loadProjects();

    const saving = selection.saveProjectOrder(['beta', 'alpha']);
    expect(projectIds()).toEqual(['beta', 'alpha']);
    await saving;
    expect(reorderProjects).toHaveBeenLastCalledWith(['beta', 'alpha'], 3);

    stored = { ids: ['beta', 'alpha', 'gamma'], revision: 5 };
    const refused = selection.saveProjectOrder(['alpha', 'beta']);
    const dependent = selection.saveProjectOrder(['beta', 'alpha']);
    await Promise.all([
      expect(refused).rejects.toThrow('order changed'),
      expect(dependent).rejects.toThrow('order changed'),
    ]);
    expect(reorderProjects).toHaveBeenCalledTimes(2);
    expect(reorderProjects).toHaveBeenLastCalledWith(['alpha', 'beta'], 4);
    expect(projectIds()).toEqual(stored.ids);
  });

  it('serializes Project moves across Chat areas before applying catalog changes', async () => {
    const alpha = { project_id: 'alpha' };
    const beta = { project_id: 'beta' };
    const gamma = { project_id: 'gamma' };
    const original = { projects: [alpha, beta, gamma], order_revision: 3 };
    const ordered = {
      projects: [gamma, beta, { ...alpha, display_name: 'Updated' }],
      order_revision: 5,
    };
    const first = deferred();
    const second = deferred();
    let server = original;
    listProjects.mockImplementation(async () => server);
    reorderProjects
      .mockReturnValueOnce(first.promise)
      .mockReturnValueOnce(second.promise);
    await selection.loadProjects();

    const move = selection.saveProjectOrder(['beta', 'alpha', 'gamma']);
    const next = selection.saveProjectOrder(['gamma', 'beta', 'alpha']);
    await selection.loadProjects();
    expect(selection.projects).toEqual([gamma, beta, alpha]);
    expect(reorderProjects).toHaveBeenCalledTimes(1);
    first.resolve({ order_revision: 4 });
    await move;
    expect(reorderProjects).toHaveBeenLastCalledWith(
      ['gamma', 'beta', 'alpha'],
      4,
    );
    expect(listProjects).toHaveBeenCalledTimes(1);
    expect(selection.projects).toEqual([gamma, beta, alpha]);
    server = ordered;
    second.resolve({ order_revision: 5 });
    await next;
    expect(selection.projects).toEqual(ordered.projects);
  });
});
