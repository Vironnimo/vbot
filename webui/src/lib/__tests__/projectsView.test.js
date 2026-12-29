import { afterEach, describe, expect, it, vi } from 'vitest';
import { t } from '../i18n.js';

import {
  createProjectsController,
  createProjectsState,
  normalizeScanReport,
  projectTeam,
  reorderSourcesOfKind,
  sourceKind,
} from '../projectsView.js';

function deferred() {
  let resolve;
  let reject;
  const promise = new Promise((promiseResolve, promiseReject) => {
    resolve = promiseResolve;
    reject = promiseReject;
  });
  return { promise, reject, resolve };
}

function operations(overrides = {}) {
  return {
    addProject: vi.fn(),
    clearOverride: vi.fn(),
    detectProject: vi.fn(),
    getSettings: vi.fn(),
    listConnections: vi.fn(),
    listModels: vi.fn(),
    listProjects: vi.fn(),
    listTools: vi.fn(),
    removeProject: vi.fn(),
    setOverride: vi.fn(),
    setProject: vi.fn(),
    showProject: vi.fn(),
    ...overrides,
  };
}

// A controller whose Project list holds one stored `demo` record, loaded and
// selected the way the view does on mount.
async function loadedController(stored = {}, overrides = {}) {
  const record = {
    project_id: 'demo',
    display_name: 'Demo',
    cwd: 'C:/repos/demo',
    cwd_exists: true,
    ...stored,
  };
  const projectOperations = operations({
    listProjects: vi.fn().mockResolvedValue({ projects: [record] }),
    showProject: vi.fn().mockResolvedValue({ scan: {} }),
    setProject: vi.fn().mockResolvedValue({ project: record, scan: {} }),
    ...overrides,
  });
  const state = createProjectsState();
  const controller = createProjectsController({
    operations: projectOperations,
    state,
  });
  await controller.loadProjects();
  return { controller, operations: projectOperations, state };
}

afterEach(() => {
  vi.useRealTimers();
});

describe('Projects controller loading', () => {
  it('normalizes listed Projects into stable records', async () => {
    const { state, controller } = await loadedController(
      {},
      {
        listProjects: vi
          .fn()
          .mockResolvedValueOnce({
            projects: [
              {
                project_id: 'demo',
                default_temperature: 0,
                default_top_p: 1,
                default_thinking_effort: '',
                sources: [{ id: 'claude.agents', enabled: true }],
                auto_load: ['AGENTS.md', '  '],
              },
              { project_id: 'bare', sources: [] },
            ],
          })
          .mockResolvedValueOnce({ projects: 'not a list' }),
      },
    );

    // 0 is a real temperature; a legacy '' effort reads as no Project default.
    expect(state.projects[0]).toMatchObject({
      project_id: 'demo',
      default_temperature: 0,
      default_top_p: 1,
      default_thinking_effort: null,
      sources: [{ id: 'claude.agents', enabled: true }],
      model_mappings: {},
      auto_load: ['AGENTS.md'],
    });
    // Absent values get stable defaults; an unknown format falls back.
    expect(state.projects[1]).toMatchObject({
      project_id: 'bare',
      display_name: '',
      cwd_exists: null,
      default_temperature: null,
      default_top_p: null,
      default_thinking_effort: null,
      sources: [],
      model_mappings: {},
      auto_load: [],
      skills_project_disabled: [],
    });
    // The form seeded from the normalized record starts without changes.
    expect(controller.pendingChanges()).toEqual({});

    await controller.loadProjects();
    expect(state.projects).toEqual([]);
    expect(state.selectedProjectId).toBe('');
  });

  it('degrades failed or malformed catalogs to empty lists', async () => {
    const state = createProjectsState();
    const controller = createProjectsController({
      operations: operations({
        listModels: vi.fn().mockResolvedValue({ models: [{ id: 'm' }] }),
        listConnections: vi.fn().mockResolvedValue({}),
        listTools: vi.fn().mockRejectedValue(new Error('offline')),
      }),
      state,
    });

    await controller.loadCatalogs();

    expect(state.availableModels).toEqual([{ id: 'm' }]);
    expect(state.availableConnections).toEqual([]);
    expect(state.toolCatalog).toEqual([]);
  });

  it('uses the latest Model and Tool catalogs after overlapping reloads', async () => {
    const older = deferred();
    const state = createProjectsState();
    const controller = createProjectsController({
      operations: operations({
        listModels: vi
          .fn()
          .mockResolvedValueOnce({ models: [{ id: 'initial', zdr: true }] })
          .mockReturnValueOnce(older.promise)
          .mockResolvedValueOnce({ models: [{ id: 'new' }] }),
        listTools: vi
          .fn()
          .mockResolvedValueOnce({ tools: [] })
          .mockResolvedValueOnce({ tools: [{ name: 'old' }] })
          .mockResolvedValueOnce({ tools: [{ name: 'new' }] }),
      }),
      state,
    });
    controller.trackModelDropdownOpen(true);
    await controller.loadCatalogs();
    expect(state.availableModels).toEqual([{ id: 'initial', zdr: true }]);
    const olderLoad = controller.loadCatalogs();
    await controller.loadCatalogs();
    older.resolve({ models: [{ id: 'old' }] });
    await olderLoad;

    // Hold existing rows steady until close, without stale ZDR.
    expect(state.availableModels).toEqual([{ id: 'initial' }]);
    controller.trackModelDropdownOpen(false);
    expect(state.availableModels).toEqual([{ id: 'new' }]);
    expect(state.toolCatalog).toEqual([{ name: 'new' }]);
  });

  it.each(['before', 'after'])(
    'keeps a stored Project reorder when a stale list answers %s the save',
    async (timing) => {
      const stale = deferred();
      const saved = deferred();
      const listing = (ids, revision) => ({
        projects: ids.map((project_id) => ({ project_id })),
        order_revision: revision,
      });
      const initial = listing(['alpha', 'beta'], 1);
      const result = listing(['beta', 'alpha'], 2);
      const projectOperations = operations({
        listProjects: vi
          .fn()
          .mockResolvedValueOnce(initial)
          .mockReturnValueOnce(stale.promise)
          .mockResolvedValueOnce(result),
        reorderProjects: vi.fn().mockReturnValueOnce(saved.promise),
        showProject: vi.fn().mockResolvedValue({ scan: {} }),
      });
      const state = createProjectsState();
      const controller = createProjectsController({
        operations: projectOperations,
        state,
      });
      await controller.loadProjects();
      const oldLoad = controller.loadProjects({ reload: true });
      const reordered = controller.reorderProjects(['beta', 'alpha']);
      if (timing === 'before') {
        stale.resolve(initial);
        await oldLoad;
      }
      saved.resolve(result);
      await reordered;
      if (timing === 'after') {
        stale.resolve(initial);
        await oldLoad;
      }
      expect(state.projects.map((project) => project.project_id)).toEqual([
        'beta',
        'alpha',
      ]);
      expect(state.orderRevision).toBe(2);
      expect(projectOperations.listProjects).toHaveBeenCalledTimes(3);
    },
  );

  it('rejects an older Projects list response after a newer load wins', async () => {
    const older = deferred();
    const newer = deferred();
    const projectOperations = operations({
      listProjects: vi
        .fn()
        .mockReturnValueOnce(older.promise)
        .mockReturnValueOnce(newer.promise),
      showProject: vi.fn().mockResolvedValue({ scan: null }),
    });
    const state = createProjectsState();
    const controller = createProjectsController({
      operations: projectOperations,
      state,
    });

    const olderLoad = controller.loadProjects();
    const newerLoad = controller.loadProjects();
    newer.resolve({
      projects: [
        {
          project_id: 'new-project',
          display_name: 'New project',
          cwd: 'C:/new',
        },
      ],
    });
    expect(await newerLoad).toBe(true);
    expect(state.projects).toMatchObject([{ project_id: 'new-project' }]);
    expect(state.selectedProjectId).toBe('new-project');

    older.resolve({ projects: [] });
    expect(await olderLoad).toBe(false);
    expect(state.projects).toMatchObject([{ project_id: 'new-project' }]);
  });

  it('retains pending edits and newly discovered Sources when a scan finishes', async () => {
    const read = deferred();
    const agent = { id: 'claude.agents', enabled: true };
    const folder = { id: 'folder:old', enabled: true };
    const discovered = { id: 'opencode.agents', enabled: false };
    const { controller, state } = await loadedController(
      { sources: [agent, folder] },
      {
        showProject: vi
          .fn()
          .mockResolvedValueOnce({ scan: {} })
          .mockReturnValueOnce(read.promise),
      },
    );
    const scanning = controller.refreshScan();
    controller.updateEditField('display_name', 'Renamed');
    controller.updateEditField('sources', [{ ...agent, enabled: false }]);
    read.resolve({
      project: {
        ...controller.selectedProject(),
        sources: [agent, folder, discovered],
      },
      scan: {},
    });
    await scanning;

    expect(state.projects[0].sources).toEqual([agent, folder, discovered]);
    expect(controller.pendingChanges()).toEqual({
      display_name: 'Renamed',
      sources: [{ ...agent, enabled: false }, discovered],
    });
  });

  it('keeps a saved Team override after an older scan finishes', async () => {
    const stale = deferred();
    const scan = (model) => ({
      team: [{ agent_id: 'builder', overrides: { model } }],
    });
    const initial = scan('test/before');
    const saved = scan('test/saved');
    const { controller, state } = await loadedController(
      {},
      {
        showProject: vi
          .fn()
          .mockResolvedValueOnce({ scan: initial })
          .mockReturnValueOnce(stale.promise),
        setOverride: vi.fn().mockResolvedValue({ scan: saved }),
      },
    );
    const oldRead = controller.refreshScan();
    controller.updateOverrideDraft('builder', 'model', 'test/saved');
    await expect(
      controller.setMemberOverride('builder', 'model'),
    ).resolves.toBe(true);

    stale.resolve({ scan: initial });
    await oldRead;

    expect(state.overrideDrafts.builder.model).toBe('test/saved');
    expect(state.activeTeam[0].overrides.model).toBe('test/saved');
    expect(controller.pendingOverrideChanges()).toEqual([]);
    expect(state.scanLoading).toBe(false);
  });

  it.each(['new edit', 'new visit'])(
    'keeps a later source draft after a rejected folder add (%s)',
    async (change) => {
      const write = deferred();
      const { controller, state } = await loadedController(
        {},
        { setProject: vi.fn().mockReturnValue(write.promise) },
      );
      const add = controller.addSkillFolders(['team-skills']);
      const nextEdit = structuredClone(state.editForm.sources);
      if (change === 'new visit') controller.selectProject('demo', {});
      else nextEdit.push({ id: 'folder:later', enabled: true });
      controller.updateEditField('sources', nextEdit);

      write.reject(new Error('old write rejected'));
      await expect(add).resolves.toEqual({
        ok: false,
        error:
          change === 'new visit'
            ? ''
            : expect.stringContaining('old write rejected'),
      });
      expect(state.editForm.sources).toEqual(nextEdit);
      expect(controller.pendingChanges()).toMatchObject({ sources: nextEdit });
    },
  );

  it('reloads Projects on token changes and defers replacement while a modal is open', async () => {
    const oldProject = {
      project_id: 'project-one',
      display_name: 'Old name',
      cwd: 'C:/repo',
    };
    const refreshedProject = { ...oldProject, display_name: 'Fresh name' };
    const projectOperations = operations({
      listProjects: vi
        .fn()
        .mockResolvedValueOnce({ projects: [oldProject] })
        .mockResolvedValueOnce({ projects: [refreshedProject] }),
      showProject: vi.fn().mockResolvedValue({ scan: null }),
    });
    const state = createProjectsState();
    const controller = createProjectsController({
      operations: projectOperations,
      state,
    });

    await controller.loadProjects();
    state.expandedMembers = { reviewer: true };
    controller.updateProjectsRefreshToken(0);
    controller.openAdd();
    await controller.updateProjectsRefreshToken(1);

    expect(projectOperations.listProjects).toHaveBeenCalledTimes(2);
    expect(state.projects[0].display_name).toBe('Old name');

    controller.closeAdd();

    expect(state.projects[0].display_name).toBe('Fresh name');
    expect(state.selectedProjectId).toBe('project-one');
    expect(state.expandedMembers).toEqual({ reviewer: true });
  });

  it('retains incomplete Permission Rule drafts across Project refreshes', async () => {
    const scan = { team: [{ agent_id: 'builder' }] };
    const {
      controller,
      state,
      operations: projectOperations,
    } = await loadedController(
      {},
      {
        showProject: vi.fn().mockResolvedValue({ scan }),
      },
    );
    controller.selectProject('demo', scan);
    const rules = { deny: ['Read()'] };
    controller.updateOverrideDraft('builder', 'permission_rules', rules);

    await controller.loadProjects({ reload: true });

    expect(state.overrideDrafts.builder.permission_rules).toEqual(rules);
    expect(controller.pendingOverrideChanges()).toEqual([
      { agentId: 'builder', field: 'permission_rules', value: rules },
    ]);
    expect(controller.pendingOverrideChanges({ completeOnly: true })).toEqual(
      [],
    );
    await expect(controller.autosave.runSave()).resolves.toBe(true);
    await expect(controller.autosave.runSave('manual')).resolves.toBe(false);
    expect(projectOperations.setOverride).not.toHaveBeenCalled();
    expect(controller.flushPendingProjects()).toBe(false);
    controller.destroy();
  });
});

describe('Projects controller editing', () => {
  const STORED = {
    display_name: 'Demo',
    default_agent: 'builder',
    default_model: 'openai/gpt-5.2',
    default_temperature: 0.5,
    default_top_p: 0.9,
    default_thinking_effort: 'high',
    sources: [],
    model_mappings: {},
    auto_load: ['AGENTS.md'],
    skills_project_disabled: ['pdf', 'deploy'],
  };

  // Each case edits the form of the stored Project above (plus `stored`
  // deviations) and saves; project.set receives only the fields that changed.
  it.each([
    ['nothing for an untouched form', {}, {}, null],
    [
      'a renamed Project',
      {},
      { display_name: 'Renamed' },
      { display_name: 'Renamed' },
    ],
    [
      'null for a cleared display name (the id default)',
      {},
      { display_name: '' },
      { display_name: null },
    ],
    [
      'null for a cleared pointer',
      {},
      { default_agent: '' },
      { default_agent: null },
    ],
    [
      'a changed pointer, trimmed',
      {},
      { default_agent: '  planner  ' },
      { default_agent: 'planner' },
    ],
    [
      'the ordered auto-load list',
      {},
      { auto_load: ['README.md', 'AGENTS.md'] },
      { auto_load: ['README.md', 'AGENTS.md'] },
    ],
    [
      'context commands from their lines',
      { context_commands: ['git status'] },
      { context_commands: 'git status\n  npm outdated  \n' },
      { context_commands: ['git status', 'npm outdated'] },
    ],
    [
      'nothing for unchanged context commands',
      { context_commands: ['git status'] },
      { context_commands: 'git status\n' },
      null,
    ],
    [
      'a changed Source selection',
      {},
      { sources: [{ id: 'claude.agents', enabled: true }] },
      { sources: [{ id: 'claude.agents', enabled: true }] },
    ],
    [
      'nothing for an unchanged empty Source selection',
      {},
      { sources: [] },
      null,
    ],
    [
      'Source priority alone changes the selection',
      {
        sources: [
          { id: 'claude.agents', enabled: true },
          { id: 'opencode.agents', enabled: true },
        ],
      },
      {
        sources: [
          { id: 'opencode.agents', enabled: true },
          { id: 'claude.agents', enabled: true },
        ],
      },
      {
        sources: [
          { id: 'opencode.agents', enabled: true },
          { id: 'claude.agents', enabled: true },
        ],
      },
    ],
    [
      'a cleared Source selection',
      { sources: [{ id: 'claude.agents', enabled: true }] },
      { sources: [] },
      { sources: [] },
    ],
    [
      'an edited Model-wish mapping',
      { model_mappings: {} },
      { model_mappings: { sonnet: 'provider/model' } },
      { model_mappings: { sonnet: 'provider/model' } },
    ],
    [
      'a changed temperature as a number',
      {},
      { default_temperature: '0,2' },
      { default_temperature: 0.2 },
    ],
    [
      'null for an emptied temperature',
      {},
      { default_temperature: '' },
      { default_temperature: null },
    ],
    [
      '0 as a real temperature versus a stored null',
      { default_temperature: null },
      { default_temperature: '0' },
      { default_temperature: 0 },
    ],
    [
      'a changed top_p as a number',
      {},
      { default_top_p: '0,95' },
      { default_top_p: 0.95 },
    ],
    [
      'null for an emptied top_p',
      {},
      { default_top_p: '' },
      { default_top_p: null },
    ],
    [
      'null for a cleared thinking effort',
      { default_thinking_effort: 'high' },
      { default_thinking_effort: '' },
      { default_thinking_effort: null },
    ],
    [
      'a changed thinking effort',
      {},
      { default_thinking_effort: 'low' },
      { default_thinking_effort: 'low' },
    ],
    [
      'nothing for reordered disabled Project Skills',
      {},
      { skills_project_disabled: ['deploy', 'pdf'] },
      null,
    ],
    [
      'an empty disabled Project Skills list as every Project Skill on',
      {},
      { skills_project_disabled: [] },
      { skills_project_disabled: [] },
    ],
    [
      'changed disabled Project Skills',
      {},
      {
        skills_project_disabled: ['debugging'],
      },
      {
        skills_project_disabled: ['debugging'],
      },
    ],
  ])('saves %s', async (_label, stored, edits, expected) => {
    const { controller, operations: projectOperations } =
      await loadedController({ ...STORED, ...stored });
    for (const [field, value] of Object.entries(edits)) {
      controller.updateEditField(field, value);
    }

    await expect(controller.autosave.runSave('manual')).resolves.toBe(true);

    if (expected === null) {
      expect(projectOperations.setProject).not.toHaveBeenCalled();
    } else {
      expect(projectOperations.setProject).toHaveBeenCalledWith(
        'demo',
        expected,
      );
    }
  });

  it('reconciles the saved Project and its scan into the list, form and Team', async () => {
    const stored = {
      project_id: 'demo',
      display_name: 'Demo',
      cwd: 'C:/repos/demo',
      sources: [],
      model_mappings: {},
    };
    const saved = {
      ...stored,
      sources: [{ id: 'claude.agents', enabled: true }],
    };
    const { controller, state } = await loadedController(stored, {
      listProjects: vi
        .fn()
        .mockResolvedValueOnce({ projects: [stored] })
        .mockResolvedValue({ projects: [saved] }),
      setProject: vi.fn().mockResolvedValue({
        project: saved,
        scan: { team: [{ agent_id: 'claude-reviewer' }] },
      }),
    });

    controller.updateEditField('sources', [
      { id: 'claude.agents', enabled: true },
    ]);
    await controller.autosave.runSave('manual');

    expect(state.projects[0].sources).toEqual([
      { id: 'claude.agents', enabled: true },
    ]);
    expect(state.editForm.sources).toEqual([
      { id: 'claude.agents', enabled: true },
    ]);
    expect(controller.pendingChanges()).toEqual({});
    // The ordered Source selection decides the Team, so the saved scan replaces it.
    expect(state.activeTeam.map((entry) => entry.agent_id)).toEqual([
      'claude-reviewer',
    ]);
  });

  it('keeps a confirmed Project through superseding partial reads until a complete list confirms removal', async () => {
    const { controller, operations, state } = await loadedController();
    const first = deferred();
    const started = deferred();
    const newer = deferred();
    const other = { project_id: 'other', display_name: 'Other' };
    operations.setProject.mockResolvedValueOnce({
      project: { ...state.projects[0], display_name: 'Saved' },
      scan: {},
    });
    operations.listProjects
      .mockImplementationOnce(() => {
        started.resolve();
        return first.promise;
      })
      .mockReturnValueOnce(newer.promise)
      .mockResolvedValueOnce({ projects: [other] });

    controller.updateEditField('display_name', 'Saved');
    const saving = controller.autosave.runSave('manual');
    await started.promise;
    const refresh = controller.loadProjects({ reload: true });
    first.resolve({ projects: [other], incomplete: true });
    await expect(saving).resolves.toBe(true);
    newer.resolve({ projects: [other], incomplete: true });
    await refresh;
    expect(state.projectsIncomplete).toBe(true);
    expect(state.editForm.display_name).toBe('Saved');
    expect(controller.pendingChanges()).toEqual({});

    await controller.loadProjects({ reload: true });
    expect(state.projects).toMatchObject([other]);
    expect(state.selectedProjectId).toBe('other');
  });

  it.each(['complete', 'partial'])(
    'preserves newer Project edits and adopts untouched saved fields after a %s list',
    async (list) => {
      const firstSave = deferred();
      let persistedProject = {
        project_id: 'project-one',
        display_name: 'Project one',
        cwd: 'C:/repo',
        memory_enabled: true,
      };
      const setProject = vi
        .fn()
        .mockImplementationOnce(async (_projectId, changes) => {
          await firstSave.promise;
          persistedProject = { ...persistedProject, ...changes };
          return { project: persistedProject, scan: {} };
        })
        .mockImplementationOnce(async (_projectId, changes) => {
          persistedProject = { ...persistedProject, ...changes };
          return { project: persistedProject, scan: {} };
        });
      const state = createProjectsState({ selectedProjectId: 'project-one' });
      state.projects = [persistedProject];
      state.editForm = createProjectsState().editForm;
      state.editForm.display_name = persistedProject.display_name;
      const other = {
        project_id: 'other',
        display_name: 'Other',
        cwd: 'C:/other',
      };
      const listProjects = vi.fn(() => ({
        projects: [other, { ...persistedProject }],
      }));
      if (list === 'partial') {
        listProjects.mockReturnValueOnce({
          projects: [other],
          incomplete: true,
        });
      }
      const controller = createProjectsController({
        operations: operations({
          listProjects,
          setProject,
          showProject: vi.fn().mockResolvedValue({ scan: {} }),
        }),
        state,
      });

      controller.updateEditField('display_name', 'First draft');
      const initialSave = controller.autosave.runSave('manual');
      controller.updateEditField('display_name', 'Latest draft');
      // Another writer changes an untouched field before the refreshed list
      // returns. The next autosave must not restore its old form value.
      persistedProject = { ...persistedProject, memory_enabled: false };
      firstSave.resolve();
      await expect(initialSave).resolves.toBe(true);

      expect(state.projectsIncomplete).toBe(list === 'partial');
      expect(state.projects).toMatchObject([
        other,
        { display_name: 'First draft' },
      ]);
      await controller.loadProjects({ reload: true });
      expect(state.editForm.display_name).toBe('Latest draft');
      expect(state.editForm.memory_enabled).toBe(false);
      expect(controller.pendingChanges()).toEqual({
        display_name: 'Latest draft',
      });

      await expect(controller.autosave.runSave('manual')).resolves.toBe(true);
      expect(setProject).toHaveBeenNthCalledWith(2, 'project-one', {
        display_name: 'Latest draft',
      });
      expect(state.projectsIncomplete).toBe(false);
      expect(state.projects).toMatchObject([
        other,
        { display_name: 'Latest draft' },
      ]);
      expect(controller.pendingChanges()).toEqual({});
    },
  );

  it('saves an added Skill folder after a running save and reports its refusal', async () => {
    const running = deferred();
    const setProject = vi
      .fn()
      .mockReturnValueOnce(running.promise)
      .mockRejectedValueOnce(
        new Error('Skill folder is not an existing directory: missing'),
      );
    const { controller, state } = await loadedController({}, { setProject });

    controller.updateEditField('display_name', 'Renamed');
    const save = controller.autosave.runSave('manual');
    const adding = controller.addSkillFolders(['missing']);
    const leaving = controller.autosave.flush();
    running.resolve({
      project: { project_id: 'demo', display_name: 'Renamed' },
      scan: {},
    });
    await expect(save).resolves.toBe(true);
    await expect(leaving).resolves.toBe(false);
    const result = await adding;

    expect(result.ok).toBe(false);
    expect(result.error).toContain('missing');
    expect(setProject).toHaveBeenCalledTimes(2);
    expect(setProject.mock.calls[1][1].sources).toEqual([
      { id: 'folder:missing', enabled: true },
    ]);
    expect(state.editForm.sources).toEqual([]);
    expect(state.editError).toBe('');
  });

  it('keeps a confirmed Skill folder when the following Team write fails', async () => {
    const scan = { team: [{ agent_id: 'builder' }] };
    const project = { project_id: 'demo', sources: [] };
    const folderWrite = deferred();
    const { controller, state, operations } = await loadedController(project, {
      listProjects: vi.fn(async () => ({ projects: [project] })),
      showProject: vi.fn().mockResolvedValue({ scan }),
      setProject: vi.fn(async (_id, changes) => {
        if (changes.sources) await folderWrite.promise;
        Object.assign(project, changes);
        return { project, scan };
      }),
      setOverride: vi.fn().mockRejectedValue(new Error('Team refused')),
    });
    controller.updateEditField('display_name', 'Renamed');
    const initial = controller.autosave.runSave('manual');
    const adding = controller.addSkillFolders(['shared']);
    const leaving = controller.autosave.flush();
    await expect(initial).resolves.toBe(true);
    expect(operations.setProject).toHaveBeenCalledTimes(2);
    controller.updateOverrideDraft('builder', 'model', 'test/new');
    folderWrite.resolve();
    await expect(leaving).resolves.toBe(false);
    await expect(adding).resolves.toEqual({ ok: true, error: '' });
    expect(operations.setOverride).toHaveBeenCalledOnce();
    expect(state.editForm.sources).toEqual([
      { id: 'folder:shared', enabled: true },
    ]);
    expect(controller.pendingChanges()).toEqual({});
    expect(controller.autosave.hasChanges()).toBe(true);
  });

  it('reports the submitted removal even after opening another confirmation', async () => {
    const removal = deferred();
    const { controller, state, operations } = await loadedController(
      {},
      {
        removeProject: vi.fn().mockReturnValueOnce(removal.promise),
      },
    );
    controller.openRemove({ project_id: 'other' });
    state.removePermanently = true;
    state.copyRootedAgentIdentityFiles = true;
    const removing = controller.confirmRemove();
    controller.openRemove(state.projects[0]);
    removal.resolve({ purged: true, affected_agent_ids: ['coder'] });
    await removing;
    expect(operations.removeProject).toHaveBeenCalledExactlyOnceWith('other', {
      permanent: true,
      copyRootedAgentIdentityFiles: true,
    });
    expect(state.statusMessage).toBe(
      [
        t('projects.remove.deletedPermanently'),
        t('projects.remove.resetOneAgent', {
          copyState: t('projects.remove.filesCopied'),
        }),
      ].join(' '),
    );
    expect(state.removeConfirmProject.project_id).toBe('demo');
    expect(state.removePermanently).toBe(false);
    controller.destroy();
  });

  it.each(['removal', 'list refresh'])(
    'keeps edits to another Project during %s',
    async (stage) => {
      const removal = deferred();
      const reading = deferred();
      const refreshed = deferred();
      const demo = { project_id: 'demo', display_name: 'Demo' };
      const other = { project_id: 'other', display_name: 'Other' };
      const { controller, state } = await loadedController(
        {},
        {
          listProjects: vi
            .fn()
            .mockResolvedValueOnce({ projects: [demo, other] })
            .mockImplementationOnce(() => {
              reading.resolve();
              return refreshed.promise;
            }),
          removeProject: vi.fn().mockReturnValueOnce(removal.promise),
        },
      );
      if (stage === 'list refresh') controller.selectProject('other', {});
      controller.openRemove(other);
      const removing = controller.confirmRemove();
      if (stage === 'removal')
        controller.updateEditField('display_name', 'Draft');
      removal.resolve({ project_id: 'other', archived: true });
      await reading.promise;
      expect(state.projects.map((project) => project.project_id)).toEqual([
        'demo',
      ]);
      if (stage === 'list refresh') {
        controller.selectProject('demo', {});
        controller.updateEditField('display_name', 'Draft');
      }
      refreshed.resolve({ projects: [demo] });
      await removing;

      expect(state.selectedProjectId).toBe('demo');
      expect(state.editForm.display_name).toBe('Draft');
      expect(controller.pendingChanges()).toEqual({ display_name: 'Draft' });
      controller.destroy();
    },
  );

  it('preserves duplicate auto-load entries and rejects invalid or busy moves', () => {
    const state = createProjectsState();
    const controller = createProjectsController({
      operations: operations(),
      state,
    });
    state.editForm.auto_load = ['AGENTS.md', 'NOTES.md', 'AGENTS.md'];
    for (const [from, to] of [
      [0, 0],
      [-1, 1],
      [0, 3],
      [3, 0],
      [null, 1],
      [0, 1.5],
    ]) {
      expect(controller.moveAutoLoadEntry(from, to)).toBe(false);
    }
    state.editSaving = true;
    expect(controller.moveAutoLoadEntry(0, 1)).toBe(false);
    state.editSaving = false;
    expect(state.editForm.auto_load).toEqual([
      'AGENTS.md',
      'NOTES.md',
      'AGENTS.md',
    ]);
    expect(controller.moveAutoLoadEntry(0, 1)).toBe(true);
    expect(state.editForm.auto_load).toEqual([
      'NOTES.md',
      'AGENTS.md',
      'AGENTS.md',
    ]);
  });

  it('owns auto-save timing and cancels pending work when destroyed', async () => {
    vi.useFakeTimers();
    const controller = createProjectsController({
      operations: operations(),
      autoSaveDelayMs: 20,
    });
    const firstSave = vi.fn();
    const secondSave = vi.fn();

    controller.scheduleAutoSave(firstSave);
    controller.scheduleAutoSave(secondSave);
    await vi.advanceTimersByTimeAsync(20);
    expect(firstSave).not.toHaveBeenCalled();
    expect(secondSave).toHaveBeenCalledOnce();

    controller.scheduleAutoSave(secondSave);
    controller.destroy();
    await vi.advanceTimersByTimeAsync(20);
    expect(secondSave).toHaveBeenCalledOnce();
  });
});

describe('Projects controller add dialog', () => {
  async function addWith(fields, detected) {
    vi.useFakeTimers();
    const detectProject = vi.fn().mockResolvedValue(detected);
    const addProject = vi.fn().mockResolvedValue({
      project: { project_id: 'demo' },
      scan: {},
    });
    const controller = createProjectsController({
      operations: operations({
        addProject,
        detectProject,
        listProjects: vi.fn().mockResolvedValue({ projects: [] }),
        showProject: vi.fn().mockResolvedValue({ scan: {} }),
      }),
      detectDelayMs: 20,
    });
    controller.openAdd();
    for (const [field, value] of Object.entries(fields)) {
      controller.updateAddField(field, value);
    }
    await vi.advanceTimersByTimeAsync(20);
    await controller.submitAdd();
    return { addProject, controller };
  }

  const cwd = 'C:/repos/demo';

  it.each([
    [
      'trims the path and omits blank optional fields',
      { cwd: `  ${cwd}  `, display_name: '  ' },
      null,
      { cwd },
    ],
    [
      'includes a typed display name',
      { cwd, display_name: 'Demo' },
      null,
      { cwd, display_name: 'Demo' },
    ],
    [
      'sends the chosen source format when both formats were detected',
      { cwd, sources: [{ id: 'claude.agents', enabled: true }] },
      { formats: { opencode: { agents: 1 }, claude: { skills: 2 } } },
      { cwd },
    ],
    [
      'lets the server pick the format when only one was detected',
      { cwd, sources: [{ id: 'claude.agents', enabled: true }] },
      { formats: { claude: { agents: 1 } } },
      { cwd },
    ],
    [
      'adds a found CLAUDE.md the user opted into',
      { cwd, include_claude_md: true },
      { context_files: { agents_md: false, claude_md: 'CLAUDE.md' } },
      { cwd },
    ],
    [
      'never adds CLAUDE.md next to an AGENTS.md',
      { cwd, include_claude_md: true },
      { context_files: { agents_md: true, claude_md: 'CLAUDE.md' } },
      { cwd },
    ],
  ])('%s', async (_label, fields, detected, expected) => {
    const { addProject, controller } = await addWith(fields, detected);

    expect(addProject).toHaveBeenCalledWith(expected);
    expect(controller.state.isAddOpen).toBe(false);
    expect(controller.state.selectedProjectId).toBe('demo');
  });

  it('debounces path detection and normalizes the winning result', async () => {
    vi.useFakeTimers();
    const detectedSources = [
      { id: 'opencode.agents', agents: 2, skills: 0 },
      { id: 'claude.skills', agents: 0, skills: 3 },
    ];
    const detectProject = vi
      .fn()
      .mockResolvedValue({ cwd_exists: true, sources: detectedSources });
    const controller = createProjectsController({
      operations: operations({ detectProject }),
      detectDelayMs: 20,
    });
    controller.openAdd();

    controller.updateAddField('cwd', 'C:/old');
    controller.updateAddField('cwd', 'C:/new');
    await vi.advanceTimersByTimeAsync(20);

    expect(detectProject).toHaveBeenCalledOnce();
    expect(detectProject).toHaveBeenCalledWith('C:/new');
    // Skills alone make a format present.
    expect(controller.state.addDetect).toEqual({
      cwd_exists: true,
      sources: detectedSources,
    });

    // A missing or foreign response degrades to nothing found.
    detectProject.mockResolvedValue(null);
    controller.updateAddField('cwd', 'C:/elsewhere');
    await vi.advanceTimersByTimeAsync(20);
    expect(controller.state.addDetect).toEqual({
      cwd_exists: false,
      sources: [],
    });
  });

  it('leaves the most recent detection in place when a path is entered again', async () => {
    vi.useFakeTimers();
    const old = deferred();
    const current = deferred();
    const newSources = [{ id: 'opencode.agents', agents: 2, skills: 0 }];
    const detectProject = vi
      .fn()
      .mockReturnValueOnce(old.promise)
      .mockReturnValueOnce(current.promise);
    const controller = createProjectsController({
      operations: operations({ detectProject }),
      detectDelayMs: 20,
    });
    controller.openAdd();
    controller.updateAddField('cwd', cwd);
    await vi.advanceTimersByTimeAsync(20);
    controller.updateAddField('cwd', 'C:/another');
    controller.updateAddField('cwd', cwd);
    await vi.advanceTimersByTimeAsync(20);
    expect(detectProject.mock.calls).toEqual([[cwd], [cwd]]);

    current.resolve({ cwd_exists: true, sources: newSources });
    await vi.advanceTimersByTimeAsync(0);
    old.resolve({
      cwd_exists: true,
      sources: [{ id: 'claude.agents', agents: 1, skills: 0 }],
    });
    await vi.advanceTimersByTimeAsync(0);
    expect(controller.state.addDetect.sources).toEqual(newSources);
  });
});

describe('Projects controller Team overrides', () => {
  const scan = {
    team: [
      {
        agent_id: 'builder',
        overrides: {
          model: 'openai/gpt-mini',
          temperature: 0.3,
          top_p: 0.8,
          thinking_effort: 'low',
          tool_loading: { on_demand: false, always_loaded: ['read'] },
          permission_rules: { read: 'work_area', deny: ['Read(.env)'] },
        },
        effective: {
          model: { value: 'openai/gpt-mini', source: 'override' },
          temperature: { value: 0.3, source: 'override' },
          top_p: { value: 0.8, source: 'override' },
          thinking_effort: { value: 'low', source: 'override' },
        },
      },
      {
        agent_id: 'planner',
        overrides: null,
        effective: {
          model: { value: 'openai/gpt-5.2', source: 'agent' },
          temperature: { value: null, source: null },
          top_p: { value: 0.95, source: 'project_default' },
          thinking_effort: { value: 'high', source: 'project_default' },
        },
      },
    ],
  };

  // Sampling drafts hold only the override itself, never an inherited value.
  it('seeds override drafts from overrides, else from the effective values', async () => {
    const { controller } = await loadedController();
    controller.selectProject('demo', scan);

    expect(controller.overrideDraft('builder')).toEqual({
      model: 'openai/gpt-mini',
      temperature: '0.3',
      top_p: '0.8',
      thinking_effort: 'low',
      compaction_policy: null,
      tool_access: { mode: 'all' },
      // Switched off, the override keeps its Always loaded list.
      tool_loading: { on_demand: false, always_loaded: ['read'] },
      permission_profile: null,
      permission_rules: { read: 'work_area', deny: ['Read(.env)'] },
      project_memory_enabled: true,
    });
    expect(controller.overrideDraft('planner')).toEqual({
      model: 'openai/gpt-5.2',
      temperature: '',
      top_p: '',
      thinking_effort: 'high',
      compaction_policy: null,
      tool_access: { mode: 'all' },
      tool_loading: null,
      permission_profile: null,
      permission_rules: null,
      project_memory_enabled: true,
    });
  });

  it('only saves edited fields when a returning Team member inherits new defaults', async () => {
    const { controller } = await loadedController();
    controller.selectProject('demo', scan);
    controller.updateOverrideDraft('planner', 'temperature', '0.5');
    controller.applyScan({ team: [] });
    const refreshed = structuredClone(scan);
    refreshed.team[1].effective.model.value = 'test/new';
    controller.applyScan(refreshed);

    expect(controller.overrideDraft('planner').model).toBe('test/new');
    expect(controller.pendingOverrideChanges()).toEqual([
      { agentId: 'planner', field: 'temperature', value: 0.5 },
    ]);
  });

  // null: the draft holds no number, so the override is refused unsent.
  it.each([
    ['temperature', '0,7', 0.7],
    ['temperature', '0', 0],
    ['top_p', '0,9', 0.9],
    ['temperature', '', null],
    ['top_p', 'abc', null],
    ['tool_loading', { on_demand: true }, { on_demand: true }],
    [
      'tool_loading',
      { on_demand: false, always_loaded: ['read'] },
      { on_demand: false, always_loaded: ['read'] },
    ],
    ['tool_loading', { on_demand: false }, { on_demand: false }],
    ['tool_loading', {}, null],
    ['project_memory_enabled', false, false],
    ['project_memory_enabled', true, true],
  ])('sets the %s override typed as %j to %j', async (field, draft, sent) => {
    const setOverride = vi.fn().mockResolvedValue({ scan });
    const { controller } = await loadedController({}, { setOverride });
    controller.selectProject('demo', scan);
    controller.updateOverrideDraft('planner', field, draft);

    await expect(controller.setMemberOverride('planner', field)).resolves.toBe(
      sent !== null,
    );
    if (sent === null) {
      expect(setOverride).not.toHaveBeenCalled();
    } else {
      expect(setOverride).toHaveBeenCalledWith('demo', 'planner', field, sent);
    }
  });

  // An emptied sampling box and On-demand Tools that set neither part mean
  // no override.
  it.each([
    ['temperature', ''],
    ['tool_loading', {}],
  ])('clears the %s override saved as %j', async (field, draft) => {
    const setOverride = vi.fn().mockResolvedValue({ scan });
    const clearOverride = vi.fn().mockResolvedValue({ scan });
    const { controller } = await loadedController(
      {},
      { setOverride, clearOverride },
    );
    controller.selectProject('demo', scan);
    controller.updateOverrideDraft('builder', field, draft);

    await expect(controller.autosave.runSave('manual')).resolves.toBe(true);
    expect(clearOverride).toHaveBeenCalledWith('demo', 'builder', field);
    expect(setOverride).not.toHaveBeenCalled();
  });

  it.each(['0.7', '0.3'])(
    'preserves and saves a newer %s draft after an explicit override reset',
    async (latestDraft) => {
      const clearing = deferred();
      const setting = deferred();
      const setStarted = deferred();
      const clearedScan = structuredClone(scan);
      delete clearedScan.team[0].overrides.temperature;
      clearedScan.team[0].effective.temperature = {
        value: 0.1,
        source: 'project_default',
      };
      const setOverride = vi.fn(() => {
        setStarted.resolve();
        return setting.promise;
      });
      const clearOverride = vi.fn(() => clearing.promise);
      const { controller, state } = await loadedController(
        {},
        { clearOverride, setOverride },
      );
      controller.selectProject('demo', scan);
      expect(controller.requestOverrideReset('builder', 'temperature')).toBe(
        true,
      );
      expect(state.pendingOverrideReset).toMatchObject({
        agentId: 'builder',
        field: 'temperature',
      });
      const saving = controller.autosave.runSave('manual');
      expect(clearOverride).toHaveBeenCalledWith(
        'demo',
        'builder',
        'temperature',
      );
      expect(setOverride).not.toHaveBeenCalled();

      // Even returning to the original override is a new edit after Reset.
      controller.updateOverrideDraft('builder', 'temperature', '0.7');
      controller.updateOverrideDraft('builder', 'temperature', latestDraft);
      clearing.resolve({ scan: clearedScan });
      await setStarted.promise;

      expect(state.pendingOverrideReset).toBeNull();
      expect(controller.overrideDraft('builder').temperature).toBe(latestDraft);
      expect(setOverride).toHaveBeenCalledExactlyOnceWith(
        'demo',
        'builder',
        'temperature',
        Number(latestDraft),
      );
      const savedScan = structuredClone(scan);
      savedScan.team[0].overrides.temperature = Number(latestDraft);
      savedScan.team[0].effective.temperature.value = Number(latestDraft);
      setting.resolve({ scan: savedScan });
      await expect(saving).resolves.toBe(true);
      expect(controller.overrideDraft('builder').temperature).toBe(latestDraft);
      expect(controller.pendingOverrideChanges()).toEqual([]);
      controller.destroy();
    },
  );

  it('keeps a queued reset when an earlier write normalizes the draft', async () => {
    const firstWrite = deferred();
    const writtenScan = structuredClone(scan);
    writtenScan.team[0].overrides.temperature = 0.7;
    writtenScan.team[0].effective.temperature.value = 0.7;
    const clearedScan = structuredClone(scan);
    delete clearedScan.team[0].overrides.temperature;
    clearedScan.team[0].effective.temperature = {
      value: 0.1,
      source: 'project_default',
    };
    const setOverride = vi.fn(() => firstWrite.promise);
    const clearOverride = vi.fn().mockResolvedValue({ scan: clearedScan });
    const { controller, state } = await loadedController(
      {},
      { setOverride, clearOverride },
    );
    controller.selectProject('demo', scan);
    controller.updateOverrideDraft('builder', 'temperature', '0,7');
    const saving = controller.autosave.runSave('manual');
    expect(controller.requestOverrideReset('builder', 'temperature')).toBe(
      true,
    );
    firstWrite.resolve({ scan: writtenScan });
    await expect(saving).resolves.toBe(true);
    expect(controller.overrideDraft('builder').temperature).toBe('0.7');
    expect(state.pendingOverrideReset).toMatchObject({
      agentId: 'builder',
      field: 'temperature',
    });

    await expect(controller.autosave.runSave('manual')).resolves.toBe(true);

    expect(setOverride).toHaveBeenCalledExactlyOnceWith(
      'demo',
      'builder',
      'temperature',
      0.7,
    );
    expect(clearOverride).toHaveBeenCalledExactlyOnceWith(
      'demo',
      'builder',
      'temperature',
    );
    expect(setOverride.mock.invocationCallOrder[0]).toBeLessThan(
      clearOverride.mock.invocationCallOrder[0],
    );
    expect(controller.overrideDraft('builder').temperature).toBe('');
    expect(state.pendingOverrideReset).toBeNull();
    expect(controller.pendingOverrideChanges()).toEqual([]);
    controller.destroy();
  });

  it.each(
    ['set', 'clear'].flatMap((operation) =>
      [false, true].flatMap((returnToOriginal) =>
        ['success', 'error'].map((outcome) => ({
          operation,
          returnToOriginal,
          outcome,
        })),
      ),
    ),
  )(
    'ignores stale $operation $outcome after selection changes (return: $returnToOriginal)',
    async ({ operation, returnToOriginal, outcome }) => {
      const older = deferred();
      const newer = deferred();
      const request = vi
        .fn()
        .mockReturnValueOnce(older.promise)
        .mockReturnValueOnce(newer.promise);
      const onToast = vi.fn();
      const state = createProjectsState();
      state.projects = [
        { project_id: 'demo', display_name: 'Demo' },
        { project_id: 'other', display_name: 'Other' },
      ];
      const controller = createProjectsController({
        operations: operations({
          [operation === 'set' ? 'setOverride' : 'clearOverride']: request,
        }),
        state,
        onToast,
      });
      const mutate = () =>
        operation === 'set'
          ? controller.setMemberOverride('builder', 'temperature')
          : controller.clearMemberOverride('builder', 'temperature');
      controller.selectProject('demo', scan);
      controller.updateOverrideDraft('builder', 'temperature', '0.7');
      const oldMutation = mutate();

      const currentScan = structuredClone(scan);
      currentScan.team[0].display_name = 'Current team sentinel';
      currentScan.team[0].overrides.temperature = 0.4;
      currentScan.team[0].effective.temperature.value = 0.4;
      controller.selectProject('other', currentScan);
      if (returnToOriginal) controller.selectProject('demo', currentScan);
      controller.updateOverrideDraft('builder', 'temperature', '0.9');
      const currentMutation = mutate();
      const currentTeam = state.activeTeam;
      expect(state.overrideBusyKey).toBe('builder:temperature');

      if (outcome === 'error') older.reject(new Error('Old failure sentinel'));
      else older.resolve({ scan });
      await expect(oldMutation).resolves.toBe(false);

      expect(state.selectedProjectId).toBe(returnToOriginal ? 'demo' : 'other');
      expect(state.activeTeam).toBe(currentTeam);
      expect(controller.overrideDraft('builder').temperature).toBe('0.9');
      expect(state.overrideBusyKey).toBe('builder:temperature');
      expect(onToast).not.toHaveBeenCalled();
      newer.resolve({ scan: currentScan });
      await expect(currentMutation).resolves.toBe(true);
      expect(state.overrideBusyKey).toBe('');
      controller.destroy();
    },
  );

  it.each(['0.6', '0.8'])(
    'uses the current %s draft for a later field in an override save',
    async (latestTopP) => {
      const firstWrite = deferred();
      const temperatureScan = structuredClone(scan);
      temperatureScan.team[0].overrides.temperature = 0.7;
      temperatureScan.team[0].effective.temperature.value = 0.7;
      const savedScan = structuredClone(temperatureScan);
      savedScan.team[0].overrides.top_p = Number(latestTopP);
      savedScan.team[0].effective.top_p.value = Number(latestTopP);
      const setOverride = vi
        .fn()
        .mockReturnValueOnce(firstWrite.promise)
        .mockResolvedValue({ scan: savedScan });
      const { controller } = await loadedController({}, { setOverride });
      controller.selectProject('demo', scan);
      controller.updateOverrideDraft('builder', 'temperature', '0.7');
      controller.updateOverrideDraft('builder', 'top_p', '0.9');
      const saving = controller.autosave.runSave('manual');
      controller.updateOverrideDraft('builder', 'top_p', latestTopP);
      firstWrite.resolve({ scan: temperatureScan });
      await expect(saving).resolves.toBe(true);

      expect(setOverride.mock.calls).toEqual([
        ['demo', 'builder', 'temperature', 0.7],
        ...(latestTopP === '0.8'
          ? []
          : [['demo', 'builder', 'top_p', Number(latestTopP)]]),
      ]);
      expect(controller.overrideDraft('builder').top_p).toBe(latestTopP);
      expect(controller.pendingOverrideChanges()).toEqual([]);
      controller.destroy();
    },
  );

  it('keeps the confirmed repository and Team when re-point list reads fail or omit the row', async () => {
    const { controller, operations, state } = await loadedController();
    operations.listProjects
      .mockRejectedValueOnce(new Error('offline'))
      .mockResolvedValueOnce({
        projects: [{ project_id: 'other' }],
        incomplete: true,
      });
    for (const folder of ['first', 'second']) {
      const cwd = 'C:/repos/' + folder;
      operations.setProject.mockResolvedValueOnce({
        project: { ...controller.selectedProject(), cwd },
        scan: { team: [{ agent_id: folder }] },
      });
      controller.openRePoint(controller.selectedProject());
      state.rePointCwd = cwd;
      await controller.submitRePoint();
      expect(controller.selectedProject().cwd).toBe(cwd);
      expect(state.activeTeam.map((member) => member.agent_id)).toEqual([
        folder,
      ]);
      expect(Boolean(state.listError)).toBe(folder === 'first');
    }
    expect(state.projectsIncomplete).toBe(true);
  });

  it('keeps the Team of a newer listed repository after re-pointing', async () => {
    const { controller, operations, state } = await loadedController();
    const saved = { ...controller.selectedProject(), cwd: 'C:/repos/saved' };
    const newer = { ...saved, cwd: 'C:/repos/newer' };
    operations.setProject.mockResolvedValueOnce({
      project: saved,
      scan: { team: [{ agent_id: 'saved' }] },
    });
    operations.listProjects.mockResolvedValueOnce({ projects: [newer] });
    operations.showProject.mockResolvedValueOnce({
      project: newer,
      scan: { team: [{ agent_id: 'newer' }] },
    });
    controller.openRePoint(controller.selectedProject());
    state.rePointCwd = saved.cwd;
    await controller.submitRePoint();
    expect(controller.selectedProject().cwd).toBe(newer.cwd);
    expect(state.activeTeam.map((member) => member.agent_id)).toEqual([
      'newer',
    ]);
  });

  it('owns overrides and re-pointing without leaking transport details', async () => {
    const setOverride = vi.fn().mockResolvedValue({ scan: {} });
    const clearOverride = vi.fn().mockResolvedValue({ scan: {} });
    const setProject = vi.fn().mockResolvedValue({
      project: {
        project_id: 'project-one',
        display_name: 'Project one',
        cwd: 'C:/repo',
      },
      scan: {},
    });
    const state = createProjectsState({ selectedProjectId: 'project-one' });
    state.projects = [
      {
        project_id: 'project-one',
        display_name: 'Project one',
        cwd: 'C:/old',
      },
    ];
    const controller = createProjectsController({
      operations: operations({
        clearOverride,
        listProjects: vi.fn().mockResolvedValue({ projects: state.projects }),
        setOverride,
        setProject,
        showProject: vi.fn().mockResolvedValue({ scan: {} }),
      }),
      state,
    });

    controller.updateOverrideDraft('builder', 'model', 'gpt');
    await controller.setMemberOverride('builder', 'model');
    await controller.clearMemberOverride('builder', 'model');
    controller.openRePoint(state.projects[0]);
    state.rePointCwd = ' C:/repo ';
    await controller.submitRePoint();

    expect(setOverride).toHaveBeenCalledWith(
      'project-one',
      'builder',
      'model',
      'gpt',
    );
    expect(clearOverride).toHaveBeenCalledWith(
      'project-one',
      'builder',
      'model',
    );
    expect(setProject).toHaveBeenCalledWith('project-one', { cwd: 'C:/repo' });
  });
});

// Chat's Project context consumes these scan projections too, so they keep
// direct tests of their shape.
describe('Project scan projections', () => {
  it('reorders Sources only among their own kind and keeps the others in place', () => {
    const rows = [
      { id: 'claude.agents', kind: 'agents' },
      { id: 'shared.skills', kind: 'skills' },
      { id: 'codex.agents', kind: 'agents' },
    ];
    const sources = [
      { id: 'claude.agents' },
      { id: 'shared.skills' },
      { id: 'codex.agents' },
      { id: 'folder:.vbot/skills' },
      { id: 'future.thing' },
    ];
    const kindOf = (source) => sourceKind(source, rows);
    expect(sources.map(kindOf)).toEqual([
      'agents',
      'skills',
      'agents',
      'skills',
      null,
    ]);
    expect(
      reorderSourcesOfKind(sources, kindOf, 'skills', 1, 0).map(
        (source) => source.id,
      ),
    ).toEqual([
      'claude.agents',
      'folder:.vbot/skills',
      'codex.agents',
      'shared.skills',
      'future.thing',
    ]);
  });

  it('projects the scan Team into display-ready members with overrides and provenance', () => {
    expect(
      projectTeam({
        team: [
          {
            agent_id: 'builder',
            display_name: 'Builder',
            description: 'Builds things',
            model: 'openai/gpt-5.2',
            temperature: 0.2,
            top_p: 0.9,
            thinking_effort: 'high',
            source: 'opencode',
            source_path: '.opencode/agents/builder.md',
            denied_tools: ['bash'],
            tools: { subagent: { allowed_agents: ['builder'] } },
            overrides: {
              model: 'openai/gpt-mini',
              top_p: 0.8,
              tool_loading: { on_demand: true, always_loaded: [' read '] },
              unknown: 'x',
            },
            effective: {
              model: { value: 'openai/gpt-mini', source: 'override' },
              temperature: { value: 0.2, source: 'agent' },
              top_p: { value: 0.8, source: 'override' },
              thinking_effort: { value: 'high', source: 'agent' },
            },
          },
          { agent_id: 'planner', overrides: { unknown: 'x' } },
        ],
      }),
    ).toMatchObject([
      {
        agent_id: 'builder',
        display_name: 'Builder',
        description: 'Builds things',
        model: 'openai/gpt-5.2',
        temperature: 0.2,
        top_p: 0.9,
        thinking_effort: 'high',
        source: 'opencode',
        source_path: '.opencode/agents/builder.md',
        denied_tools: ['bash'],
        tools: { subagent: { allowed_agents: ['builder'] } },
        // Only the known override fields survive.
        overrides: {
          model: 'openai/gpt-mini',
          top_p: 0.8,
          tool_loading: { on_demand: true, always_loaded: ['read'] },
        },
        effective: {
          model: { value: 'openai/gpt-mini', source: 'override' },
          temperature: { value: 0.2, source: 'agent' },
          top_p: { value: 0.8, source: 'override' },
          thinking_effort: { value: 'high', source: 'agent' },
          tool_access: { value: { mode: 'all' }, source: null },
        },
      },
      {
        agent_id: 'planner',
        display_name: 'planner',
        description: '',
        model: '',
        temperature: null,
        top_p: null,
        thinking_effort: null,
        source: '',
        source_path: '',
        denied_tools: [],
        tools: {},
        // An override object without known fields counts as no override.
        overrides: null,
        effective: {
          model: { value: null, source: null },
          temperature: { value: null, source: null },
          top_p: { value: null, source: null },
          thinking_effort: { value: null, source: null },
          tool_access: { value: { mode: 'all' }, source: null },
        },
      },
    ]);
    expect(projectTeam({})).toEqual([]);
    expect(projectTeam(undefined)).toEqual([]);
  });

  it('treats a missing or clean scan report as healthy', () => {
    for (const report of [undefined, { clean: true, findings: [] }]) {
      expect(normalizeScanReport(report)).toMatchObject({
        clean: true,
        findingCount: 0,
        groups: [],
      });
    }
    // Without a clean flag the findings decide.
    expect(
      normalizeScanReport({
        findings: [{ type: 'bad_model', detail: 'x' }],
      }).clean,
    ).toBe(false);
  });

  it('groups scan findings by type in the stable display order', () => {
    const report = normalizeScanReport({
      clean: false,
      findings: [
        {
          type: 'orphan',
          detail: 'orphan pointer',
          agent_id: 'ghost',
        },
        {
          type: 'slug_collision',
          detail: 'two on one id',
          agent_id: 'dup',
          source_path: 'a.md',
        },
        { type: 'bad_model', detail: 'bad model', agent_id: 'b' },
        { type: 'source_scope', detail: 'excluded', source_path: 'other/a.md' },
        {
          type: 'unslugifiable_name',
          detail: 'no slug',
          agent_id: '',
        },
        {
          type: 'slug_collision',
          detail: 'another collision',
          agent_id: 'dup2',
        },
      ],
    });

    expect(report.clean).toBe(false);
    expect(report.findingCount).toBe(6);
    expect(report.groups.map((group) => group.type)).toEqual([
      'slug_collision',
      'unslugifiable_name',
      'bad_model',
      'orphan',
      'source_scope',
    ]);
    expect(report.groups.flatMap((group) => group.findings)).toHaveLength(
      report.findingCount,
    );
    expect(report.groups[0].findings).toHaveLength(2);
  });
});
