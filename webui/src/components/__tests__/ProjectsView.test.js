// @vitest-environment jsdom
import { describe, expect, it, vi } from 'vitest';

import { t } from '../../lib/i18n.js';
import { ApiClientError } from '../../lib/apiErrors.js';

import {
  flushSync,
  createStandaloneNavigation,
  addProjectMock,
  listProjectsMock,
  showProjectMock,
  setProjectMock,
  removeProjectMock,
  reorderProjectsMock,
  rpcMock,
  runThroughAutosave,
  project,
  member,
  cleanScan,
  serveProject,
  mockCatalogs,
  buttonByTestId,
  buttonWithTextContent,
  confirmDialog,
  submitButtonInDialog,
  inputById,
  optionLabels,
  expectSectionOrder,
  setInputValue,
  wait,
  waitForCondition,
  selectDemo,
  toggleByAriaLabel,
  setupProjectsViewSuite,
} from './ProjectsView.support.js';

import { reactiveProps } from './reactiveProps.support.svelte.js';

const { createAutosaveCoordinator, DEFAULT_AUTOSAVE_DEBOUNCE_MS } =
  await import('../../lib/autosave.js');

function autoLoadNames() {
  return [...document.querySelectorAll('.projects-file-name')].map(
    (node) => node.textContent,
  );
}

function rpcCalls(method) {
  return rpcMock.mock.calls.filter((call) => call[0] === method).length;
}

describe('ProjectsView list and selection', () => {
  const view = setupProjectsViewSuite();

  it('opens the first Project as one page with every section and a healthy empty Team', async () => {
    serveProject();
    view.mount();
    await waitForCondition(() => inputById('project-edit-name'));
    expect(
      document.querySelector('[data-testid="project-panel-demo"]'),
    ).toBeTruthy();
    expectSectionOrder([
      'Instructions & Memory',
      'Skills',
      'Team defaults',
      'Agents',
    ]);
    // The display name is the page title; the Repository & advanced row
    // ends the page closed.
    expect(
      inputById('project-edit-name').closest('.cfg-identity'),
    ).not.toBeNull();
    expect(
      document.getElementById('project-detail-advanced-block').hidden,
    ).toBe(true);
    // Rarely changed lists stay closed: Additional files, Commands at
    // Session start, sampling, Skill folders and Agent sources open on
    // request; the Skill selection is open.
    for (const id of [
      'project-auto-load-block',
      'project-context-commands-block',
      'project-model-details',
      'project-skill-folders-block',
      'project-agent-sources-block',
    ])
      expect(document.getElementById(id).hidden).toBe(true);
    // Below the Repository, what every Agent in the Project shares comes
    // before what only the repository's Team uses.
    expect(
      Array.from(document.querySelectorAll('.projects-part')).map(
        (part) => part.dataset.part,
      ),
    ).toEqual(['context', 'team']);
    expect(
      document
        .querySelector('#project-section-defaults')
        .closest('[data-part="team"]'),
    ).not.toBeNull();

    // Editing keeps the one continuous page; no topic switch replaces the form.
    const name = inputById('project-edit-name');
    setInputValue('project-edit-name', 'Draft project');
    expect(document.querySelector('[role="tablist"]')).toBeNull();
    const visible = Array.from(
      document.querySelectorAll('.management-topic'),
    ).filter((panel) => !panel.hidden);
    expect(visible.map((panel) => panel.id)).toEqual([
      'project-detail-panel-context',
      'project-detail-panel-access',
      'project-detail-panel-defaults',
      'project-detail-panel-team',
      'project-detail-panel-details',
    ]);
    expect(
      buttonByTestId('project-repository-rescan').closest(
        '#project-detail-panel-team',
      ),
    ).not.toBeNull();
    expect(
      buttonByTestId('project-remove-demo').closest(
        '#project-detail-panel-details',
      ),
    ).not.toBeNull();
    expect(inputById('project-edit-name')).toBe(name);
    expect(name.value).toBe('Draft project');

    // A clean scan without agents is the normal case, not an error.
    await waitForCondition(() =>
      document.querySelector('#project-detail-panel-team .empty-state'),
    );
    expect(document.querySelector('.projects-team')).toBeNull();
    expect(document.querySelector('[role="alert"]')).toBeNull();
  });

  it('opens the remembered project and reports later list selections', async () => {
    const onProjectSelected = vi.fn();
    const navigation = createStandaloneNavigation();
    listProjectsMock.mockResolvedValue({
      projects: [
        project({ project_id: 'alpha', display_name: 'Alpha' }),
        project({ project_id: 'beta', display_name: 'Beta' }),
      ],
    });
    showProjectMock.mockImplementation((projectId) =>
      Promise.resolve({
        project: project({ project_id: projectId }),
        scan: cleanScan(),
      }),
    );

    view.mount({ navigation, selectedProjectId: 'beta', onProjectSelected });

    // The empty place shows the remembered Project and names it.
    await waitForCondition(() =>
      document.querySelector('[data-testid="project-panel-beta"]'),
    );
    expect(onProjectSelected).toHaveBeenLastCalledWith('beta');
    expect(navigation.place).toEqual(['beta']);

    buttonByTestId('project-toggle-alpha').click();
    flushSync();
    expect(navigation.place).toEqual(['alpha']);
    await waitForCondition(() =>
      document.querySelector('[data-testid="project-panel-alpha"]'),
    );
    expect(onProjectSelected).toHaveBeenLastCalledWith('alpha');

    // Back to a Project that is no longer listed keeps the shown one and
    // corrects the entry.
    navigation.navigate(['removed']);
    flushSync();
    expect(navigation.place).toEqual(['alpha']);
    expect(
      document.querySelector('[data-testid="project-panel-alpha"]'),
    ).toBeTruthy();

    navigation.navigate(['beta']);
    flushSync();
    await waitForCondition(() =>
      document.querySelector('[data-testid="project-panel-beta"]'),
    );
    expect(
      buttonByTestId('project-toggle-alpha').classList.contains(
        'secondary-list__item',
      ),
    ).toBe(true);
    expect(
      document
        .querySelector('.project-list-scroll')
        .classList.contains('secondary-list'),
    ).toBe(true);
  });

  it('reorders Projects with Alt+Arrow against the listed order revision and reloads a refused order', async () => {
    const onToast = vi.fn();
    let stored = { ids: ['alpha', 'beta', 'gamma'], revision: 4 };
    listProjectsMock.mockImplementation(async () => ({
      projects: stored.ids.map((projectId) =>
        project({ project_id: projectId, display_name: projectId }),
      ),
      order_revision: stored.revision,
    }));
    showProjectMock.mockImplementation((projectId) =>
      Promise.resolve({
        project: project({ project_id: projectId }),
        scan: cleanScan(),
      }),
    );
    reorderProjectsMock
      .mockImplementationOnce(async (projectIds) => {
        stored = { ids: projectIds, revision: 5 };
        return { order_revision: 5 };
      })
      .mockRejectedValueOnce(new Error('Order changed in another window'));
    const listedIds = () =>
      [...document.querySelectorAll('[data-testid^="project-toggle-"]')]
        .map((button) => button.dataset.testid.replace('project-toggle-', ''))
        .join(',');
    const moveUp = (projectId) => {
      const button = buttonByTestId(`project-toggle-${projectId}`);
      button.focus();
      button.dispatchEvent(
        new KeyboardEvent('keydown', {
          key: 'ArrowUp',
          altKey: true,
          bubbles: true,
          cancelable: true,
        }),
      );
      flushSync();
    };

    const props = reactiveProps({ onToast, projectsRefreshToken: 0 });
    view.mount(props);
    await waitForCondition(() => listedIds() === 'alpha,beta,gamma');

    moveUp('gamma');
    expect(listedIds()).toBe('alpha,gamma,beta');
    await waitForCondition(() => reorderProjectsMock.mock.calls.length === 1);
    // The reload after a stored order keeps the rows and the moved row's focus.
    props.projectsRefreshToken = 1;
    flushSync();
    await waitForCondition(() => listProjectsMock.mock.calls.length === 2);
    expect(document.activeElement).toBe(buttonByTestId('project-toggle-gamma'));
    expect(reorderProjectsMock).toHaveBeenLastCalledWith(
      ['alpha', 'gamma', 'beta'],
      4,
    );

    // The next move names the stored revision; a refused one shows the
    // stored order again.
    await wait(0);
    moveUp('gamma');
    await waitForCondition(() => onToast.mock.calls.length === 1);
    expect(reorderProjectsMock).toHaveBeenLastCalledWith(
      ['gamma', 'alpha', 'beta'],
      5,
    );
    expect(onToast.mock.calls[0][0]).toMatchObject({ variant: 'error' });
    await waitForCondition(() => listedIds() === 'alpha,gamma,beta');
  });

  it.each([
    [false, 'complete'],
    [true, 'complete'],
    [false, 'failure'],
    [false, 'partial'],
  ])(
    'adds a project from the modal and reviews its team and report (SSH: %s, list: %s)',
    async (useSsh, list) => {
      const refreshed = Promise.withResolvers();
      listProjectsMock
        .mockResolvedValueOnce({ projects: [] })
        .mockReturnValueOnce(refreshed.promise);
      addProjectMock.mockResolvedValue({
        project: project({ project_id: 'demo', display_name: 'My Repo' }),
        scan: {
          team: [
            member({
              agent_id: 'builder',
              display_name: 'Builder',
              model: 'openai/gpt-5.2',
            }),
          ],
          report: {
            clean: false,
            findings: [
              {
                type: 'bad_model',
                detail: 'model not configured',
                agent_id: 'builder',
              },
            ],
          },
        },
      });

      const navigation = createStandaloneNavigation();
      view.mount({ navigation });

      await waitForCondition(() =>
        document.querySelector('[data-testid="project-add-open"]'),
      );
      const addButton = buttonByTestId('project-add-open');
      expect(addButton.querySelector('svg')).toBeTruthy();
      addButton.click();
      flushSync();

      await waitForCondition(() => inputById('projects-add-cwd'));
      const sshDirectory = { host: 'devbox', path: '/srv/shop' };
      const sshError = 'Test SSH host key diagnosis for the server account.';
      if (useSsh) {
        addProjectMock.mockRejectedValueOnce(
          new ApiClientError('invalid_request', sshError, {
            details: { data: { reason: 'host_key' } },
          }),
        );
        document.querySelector('[role="dialog"] [role="checkbox"]').click();
        flushSync();
        const [host, path] = document.querySelectorAll(
          '[role="dialog"] input[type="text"]',
        );
        setInputValue(host.id, sshDirectory.host);
        setInputValue(path.id, sshDirectory.path);
      } else {
        setInputValue('projects-add-cwd', 'C:/repos/demo');
      }
      setInputValue('projects-add-display-name', 'My Repo');
      submitButtonInDialog('Add project').click();

      const payload = {
        ...(useSsh
          ? { ssh_directory: sshDirectory }
          : { cwd: 'C:/repos/demo' }),
        display_name: 'My Repo',
      };
      await waitForCondition(() => addProjectMock.mock.calls.length === 1);
      expect(addProjectMock).toHaveBeenNthCalledWith(1, payload);

      if (useSsh) {
        await waitForCondition(
          () =>
            document.querySelector('[role="dialog"] [role="alert"]')
              ?.textContent === sshError,
        );
        expect(inputById('projects-add-display-name').value).toBe('My Repo');
        submitButtonInDialog('Retry').click();
        await waitForCondition(() => addProjectMock.mock.calls.length === 2);
        expect(addProjectMock).toHaveBeenNthCalledWith(2, payload);
      }

      await waitForCondition(() => listProjectsMock.mock.calls.length === 2);
      expect(inputById('projects-add-display-name')?.disabled).toBe(true);
      if (list === 'failure') refreshed.reject(new Error('list offline'));
      else if (list === 'partial')
        refreshed.resolve({
          projects: [project({ project_id: 'other', display_name: 'Other' })],
          incomplete: true,
        });
      else
        refreshed.resolve({
          projects: [project({ project_id: 'demo', display_name: 'My Repo' })],
        });
      await waitForCondition(() =>
        document.body.textContent.includes('Builder'),
      );
      expect(inputById('projects-add-display-name')).toBeNull();
      // Showing the added Project is a step to its place.
      expect(navigation.place).toEqual(['demo']);
      expect(document.body.textContent.includes('list offline')).toBe(
        list === 'failure',
      );
      expect(addProjectMock).toHaveBeenCalledTimes(useSsh ? 2 : 1);
      // A non-clean report surfaces a collapsed summary at the top of the Team
      // section; the findings themselves stay hidden until expanded.
      expect(document.body.textContent).toContain(
        t('projects.report.findingCountOne'),
      );
      expect(document.body.textContent).not.toContain('model not configured');
      buttonWithTextContent('Show details').click();
      flushSync();
      expect(document.body.textContent).toContain('model not configured');
    },
  );

  it('re-points a project with a missing cwd through project.set with the new cwd', async () => {
    serveProject({ cwd_exists: false });
    view.mount();
    await selectDemo();

    // The row's details card says why the Project needs attention and gives
    // the complete path and id.
    buttonByTestId('project-toggle-demo').focus();
    await vi.waitFor(() =>
      expect(document.getElementById('app-tooltip')?.dataset.floatingOpen).toBe(
        'true',
      ),
    );
    const card = document.getElementById('app-tooltip');
    expect(card.querySelector('.app-tooltip__title').textContent).toBe('Demo');
    expect(card.querySelector('.app-tooltip__text').textContent).toBe(
      t('projects.rePoint.description'),
    );
    const rows = Object.fromEntries(
      [...card.querySelectorAll('dt')].map((term) => [
        term.textContent,
        term.nextElementSibling.textContent,
      ]),
    );
    expect(rows[t('projects.details.repository')]).toBe('C:/repos/default');
    expect(rows[t('projects.details.id')]).toBe('demo');
    expect(Object.keys(rows)).toHaveLength(2);
    expect(card.dataset.floatingSide).toBe('right');

    await waitForCondition(() =>
      document.querySelector('[data-testid="project-repoint-demo"]'),
    );
    buttonByTestId('project-repoint-demo').click();
    flushSync();

    await waitForCondition(() => inputById('projects-repoint-cwd'));
    // Browse starts at the missing folder, or the nearest one above it.
    inputById('projects-repoint-cwd')
      .closest('.path-field')
      .querySelector('.path-field__browse')
      .click();
    await waitForCondition(() =>
      rpcMock.mock.calls.some(([method]) => method === 'filesystem.list'),
    );
    expect(rpcMock).toHaveBeenCalledWith('filesystem.list', {
      path: 'C:/repos/default',
    });
    document
      .querySelector('.path-browser .modal-footer .btn-secondary')
      .click();
    flushSync();
    expect(inputById('projects-repoint-cwd').value).toBe('');
    setInputValue('projects-repoint-cwd', 'C:/repos/moved');
    const refreshed = Promise.withResolvers();
    listProjectsMock.mockReturnValueOnce(refreshed.promise);
    submitButtonInDialog('Re-point').click();

    await waitForCondition(() => listProjectsMock.mock.calls.length === 2);
    expect(setProjectMock).toHaveBeenCalledWith('demo', {
      cwd: 'C:/repos/moved',
    });
    expect(inputById('projects-repoint-cwd')?.disabled).toBe(true);
    refreshed.resolve({
      projects: [project({ project_id: 'demo', cwd: 'C:/repos/moved' })],
    });
    await waitForCondition(() => !inputById('projects-repoint-cwd'));
    expect(buttonByTestId('project-toggle-demo').textContent).toContain(
      'C:/repos/moved',
    );
  });

  it('keeps the chosen SSH target when re-point validation fails and retries with its corrected path', async () => {
    const remote = { host: 'devbox', path: '/C:/shop', platform: 'linux' };
    serveProject({ ssh_directory: remote, cwd: remote.path, cwd_exists: null });
    view.mount();
    await selectDemo();
    expect(document.querySelector('.projects-identity__path').textContent).toBe(
      'devbox:/C:/shop',
    );
    expect(buttonByTestId('project-toggle-demo').textContent).not.toContain(
      t('projects.rePoint.title'),
    );
    expect(
      inputById('project-edit-auto-load').closest('.path-field'),
    ).toBeNull();
    expect(
      inputById('project-skill-folder-add').closest('.path-field'),
    ).toBeNull();

    const sshError = 'Test SFTP path exists, but the shell cannot reach it.';
    setProjectMock.mockRejectedValueOnce(
      new ApiClientError('invalid_request', sshError, {
        details: { data: { reason: 'directory' } },
      }),
    );
    buttonByTestId('project-repoint-demo').click();
    await waitForCondition(() =>
      document.querySelector('[role="dialog"] form'),
    );
    let [host, path] = document.querySelectorAll('[role="dialog"] input');
    expect(host.value).toBe(remote.host);
    expect(path.value).toBe(remote.path);
    setInputValue(path.id, '   ');
    expect(
      document.querySelector('[role="dialog"] button[type="submit"]').disabled,
    ).toBe(true);
    setInputValue(path.id, '/srv/new');
    const toggle = document.querySelector('[role="dialog"] [role="checkbox"]');
    toggle.click();
    flushSync();
    toggle.click();
    flushSync();
    [host, path] = document.querySelectorAll('[role="dialog"] input');
    expect(host.value).toBe(remote.host);
    expect(path.value).toBe('/srv/new');
    submitButtonInDialog('Re-point').click();
    await waitForCondition(
      () =>
        document.querySelector('[role="dialog"] [role="alert"]')
          ?.textContent === sshError,
    );
    expect(submitButtonInDialog('Retry').disabled).toBe(false);
    expect(path.value).toBe('/srv/new');
    setInputValue(path.id, '/srv/moved');
    submitButtonInDialog('Re-point').click();
    await waitForCondition(() => setProjectMock.mock.calls.length === 2);
    expect(setProjectMock).toHaveBeenLastCalledWith('demo', {
      ssh_directory: { host: 'devbox', path: '/srv/moved' },
    });
  });

  it('offers Copy path, Re-point when needed and Remove in a row context menu', async () => {
    const onToast = vi.fn();
    const writeText = vi.fn().mockResolvedValue(undefined);
    Object.defineProperty(navigator, 'clipboard', {
      value: { writeText },
      configurable: true,
    });
    const records = {
      alpha: project({
        project_id: 'alpha',
        display_name: 'Alpha',
        cwd: 'C:/repos/alpha',
      }),
      beta: project({
        project_id: 'beta',
        display_name: 'Beta',
        cwd: 'C:/repos/beta',
        cwd_exists: false,
      }),
    };
    listProjectsMock.mockImplementation(async () => ({
      projects: Object.values(records),
    }));
    showProjectMock.mockImplementation(async (projectId) => ({
      project: records[projectId],
      scan: cleanScan(),
    }));
    setProjectMock.mockImplementation(async (projectId, changes) => {
      records[projectId] = { ...records[projectId], ...changes };
      return { project: records[projectId], scan: cleanScan() };
    });
    removeProjectMock.mockImplementation(async (projectId) => {
      delete records[projectId];
      return { project_id: projectId, archived: true };
    });
    const navigation = createStandaloneNavigation(['alpha']);
    view.mount({ navigation, onToast });
    await waitForCondition(() =>
      document.querySelector('[data-testid="project-panel-alpha"]'),
    );

    const openRowMenu = (projectId) => {
      const event = new MouseEvent('contextmenu', {
        bubbles: true,
        cancelable: true,
        clientX: 40,
        clientY: 80,
      });
      buttonByTestId(`project-toggle-${projectId}`).dispatchEvent(event);
      flushSync();
      expect(event.defaultPrevented).toBe(true);
      return [...document.querySelectorAll('[role="menuitem"]')];
    };
    const labels = (items) => items.map((item) => item.textContent.trim());

    expect(labels(openRowMenu('alpha'))).toEqual(['Copy path', 'Remove…']);
    document.body.dispatchEvent(
      new KeyboardEvent('keydown', { key: 'Escape', bubbles: true }),
    );
    flushSync();

    const betaTrigger = buttonByTestId(
      'project-toggle-beta',
    ).parentElement.querySelector('[aria-haspopup="menu"]');
    expect(betaTrigger.getAttribute('aria-expanded')).toBe('false');
    betaTrigger.click();
    flushSync();
    expect(betaTrigger.getAttribute('aria-expanded')).toBe('true');
    let items = [...document.querySelectorAll('[role="menuitem"]')];
    expect(labels(items)).toEqual(['Copy path', 'Re-point…', 'Remove…']);
    items[0].click();
    await waitForCondition(() => onToast.mock.calls.length === 1);
    expect(betaTrigger.getAttribute('aria-expanded')).toBe('false');
    expect(writeText).toHaveBeenCalledWith('C:/repos/beta');

    // Re-pointing and removing reload the Project list: the shown Project's
    // unsaved edit saves before each dialog opens instead of being replaced.
    setInputValue('project-edit-name', 'Alpha draft');
    items = openRowMenu('beta');
    expect(betaTrigger.getAttribute('aria-expanded')).toBe('true');
    items[1].click();
    await waitForCondition(() => inputById('projects-repoint-cwd'));
    expect(setProjectMock.mock.calls).toEqual([
      ['alpha', { display_name: 'Alpha draft' }],
    ]);
    setInputValue('projects-repoint-cwd', 'C:/repos/moved');
    submitButtonInDialog('Re-point').click();
    await waitForCondition(() => setProjectMock.mock.calls.length === 2);
    expect(setProjectMock).toHaveBeenLastCalledWith('beta', {
      cwd: 'C:/repos/moved',
    });

    await waitForCondition(() => !inputById('projects-repoint-cwd'));
    setInputValue('project-edit-name', 'Alpha final');
    openRowMenu('beta')[2].click();
    await waitForCondition(() => document.querySelector('[role="dialog"]'));
    expect(setProjectMock).toHaveBeenLastCalledWith('alpha', {
      display_name: 'Alpha final',
    });
    expect(document.querySelector('[role="dialog"]').textContent).toContain(
      'Beta',
    );
    confirmDialog('Remove');
    await waitForCondition(() => removeProjectMock.mock.calls.length === 1);
    expect(removeProjectMock).toHaveBeenCalledWith('beta', {
      copyRootedAgentIdentityFiles: false,
      permanent: false,
    });
    await waitForCondition(
      () => !document.querySelector('[data-testid="project-toggle-beta"]'),
    );
    // Removing another Project keeps the shown one with its saved edits.
    expect(navigation.place).toEqual(['alpha']);
    expect(inputById('project-edit-name').value).toBe('Alpha final');
    expect(setProjectMock).toHaveBeenCalledTimes(3);
  });

  it('surfaces a blocked removal as an alert', async () => {
    serveProject();
    removeProjectMock.mockRejectedValue({
      code: 'project_busy',
      message: 'busy',
    });
    view.mount();
    await selectDemo();

    await waitForCondition(() =>
      document.querySelector('[data-testid="project-remove-demo"]'),
    );
    buttonByTestId('project-remove-demo').click();
    flushSync();
    confirmDialog('Remove');

    await waitForCondition(() => removeProjectMock.mock.calls.length === 1);
    expect(removeProjectMock).toHaveBeenCalledWith('demo', {
      copyRootedAgentIdentityFiles: false,
      permanent: false,
    });
    await waitForCondition(() => document.querySelector('[role="alert"]'));
  });

  it('sends the identity-file copy choice and the permanent choice when removing a project', async () => {
    serveProject();
    removeProjectMock.mockResolvedValue({
      project_id: 'demo',
      archive_entry_id: 'arc_demo',
      purged: true,
      purge_pending: false,
      affected_agent_ids: ['alpha', 'beta'],
    });
    view.mount();
    await selectDemo();
    buttonByTestId('project-remove-demo').click();
    flushSync();

    const dialog = document.querySelector('[role="dialog"]');
    const checkbox = (label) =>
      [...dialog.querySelectorAll('[role="checkbox"]')].find((box) =>
        box.textContent.includes(label),
      );
    checkbox(t('projects.remove.copyIdentityFiles')).click();
    expect(dialog.textContent).toContain(t('archive.deleteNotice.kept'));
    checkbox(t('archive.deleteOption.permanent')).click();
    flushSync();
    expect(dialog.textContent).toContain(
      t('projects.remove.permanentConfirmTitle', { name: 'Demo' }),
    );
    expect(dialog.textContent).toContain(t('projects.remove.permanentBody'));
    confirmDialog(t('archive.deletePermanently'));

    await waitForCondition(() => removeProjectMock.mock.calls.length === 1);
    expect(removeProjectMock).toHaveBeenCalledWith('demo', {
      copyRootedAgentIdentityFiles: true,
      permanent: true,
    });
    await waitForCondition(() =>
      document.querySelector('.project-list-state[role="status"]'),
    );
    expect(
      document.querySelector('.project-list-state[role="status"]').textContent,
    ).toContain(
      `${t('projects.remove.deletedPermanently')} ${t('projects.remove.resetManyAgents', { count: 2, copyState: t('projects.remove.filesCopied') })}`,
    );
  });

  it('reloads the catalogs and the Project list when their refresh tokens change', async () => {
    const initial = serveProject();
    const props = reactiveProps({
      modelsRefreshToken: 0,
      projectsRefreshToken: 0,
    });
    view.mount(props);
    await waitForCondition(
      () => rpcCalls('model.list') > 0 && listProjectsMock.mock.calls.length,
    );
    const modelListBefore = rpcCalls('model.list');
    const connectionListBefore = rpcCalls('connection.list');

    props.modelsRefreshToken = 1;
    flushSync();
    await waitForCondition(() => rpcCalls('model.list') > modelListBefore);
    expect(rpcCalls('connection.list')).toBeGreaterThan(connectionListBefore);

    await waitForCondition(() => inputById('project-edit-auto-load'));
    setInputValue('project-edit-auto-load', 'docs/unfinished');
    props.projectsRefreshToken += 1;
    flushSync();
    await waitForCondition(() => showProjectMock.mock.calls.length === 2);
    expect(inputById('project-edit-auto-load').value).toBe('docs/unfinished');

    // The same relative path would refer to another repository after a re-point.
    const moved = { ...initial, cwd: 'C:/repos/moved' };
    listProjectsMock.mockResolvedValue({ projects: [moved] });
    showProjectMock.mockResolvedValue({ project: moved, scan: cleanScan() });
    props.projectsRefreshToken += 1;
    flushSync();
    await waitForCondition(() => showProjectMock.mock.calls.length === 3);
    expect(inputById('project-edit-auto-load').value).toBe('');

    listProjectsMock.mockResolvedValue({
      projects: [
        project({ project_id: 'external', display_name: 'External project' }),
      ],
    });
    props.projectsRefreshToken += 1;
    flushSync();
    await waitForCondition(() =>
      document.querySelector('[data-testid="project-panel-external"]'),
    );
    expect(listProjectsMock).toHaveBeenCalledTimes(4);
  });
});

describe('ProjectsView Project settings', () => {
  const view = setupProjectsViewSuite();

  it.each(['late success', 'early failure'])(
    'keeps shared Memory editable and reconciles a refresh with %s',
    async (refreshOutcome) => {
      const onToast = vi.fn();
      const props = reactiveProps({ onToast, memoriesRefreshToken: 0 });
      const replacing = Promise.withResolvers();
      const refreshing = Promise.withResolvers();
      const reverting = Promise.withResolvers();
      let failHistoryRead = true;
      let deferMemoryRead = false;
      let record = serveProject();
      listProjectsMock.mockImplementation(async () => ({ projects: [record] }));
      showProjectMock.mockImplementation(async () => ({
        project: record,
        scan: cleanScan(),
      }));
      let entries = [
        { id: 1, scope: 'project', content: 'Discuss rollout first.' },
      ];
      let scopeVersion = 'initial';
      const response = () => ({
        project_id: 'demo',
        scope_versions: { project: scopeVersion },
        scopes: { project: entries },
      });
      const catalogs = rpcMock.getMockImplementation();
      rpcMock.mockImplementation(async (method, params) => {
        if (!method.startsWith('memory.')) return catalogs(method, params);
        expect(params.project_id).toBe('demo');
        expect(params).not.toHaveProperty('agent_id');
        if (method === 'memory.list' && deferMemoryRead) {
          deferMemoryRead = false;
          return refreshing.promise;
        }
        if (method === 'memory.add')
          entries = [
            ...entries,
            { id: 2, scope: 'project', content: params.content },
          ];
        if (method === 'memory.replace') {
          await replacing.promise;
          scopeVersion = 'after-edit';
          entries = entries.map((entry) =>
            entry.id === params.entry_id
              ? { ...entry, content: params.content }
              : entry,
          );
        }
        if (method === 'memory.remove')
          entries = entries.filter((entry) => entry.id !== params.entry_id);
        if (method === 'memory.revert') {
          if (!entries.some((entry) => entry.id === 2))
            return { ...response(), revisions: [] };
          scopeVersion = 'after-revert';
          entries = entries.filter((entry) => entry.id !== 2);
          if (refreshOutcome === 'early failure')
            return {
              project_id: 'demo',
              refresh_required: true,
              revisions: [{ id: 3 }],
            };
          const result = { ...response(), revisions: [{ id: 3 }] };
          await reverting.promise;
          return result;
        }
        if (method === 'memory.history' && failHistoryRead) {
          failHistoryRead = false;
          throw new Error('History unavailable');
        }
        if (method === 'memory.history')
          return {
            project_id: 'demo',
            total: 3,
            revisions: [
              {
                id: 2,
                position: 3,
                at: '2026-10-25T12:00:00Z',
                kind: 'edit',
                changes: [
                  { op: 'added', text: 'Keep rollout approval explicit.' },
                ],
              },
              ...['Earlier edit', 'First edit'].map((text, index) => ({
                id: 1,
                position: 2 - index,
                at: '2026-10-24T12:00:00Z',
                kind: 'edit',
                ambiguous_id: true,
                changes: [{ op: 'added', text }],
              })),
            ],
          };
        return response();
      });
      setProjectMock.mockImplementation(async (_id, changes) => {
        record = { ...record, ...changes };
        return { project: record, scan: cleanScan() };
      });
      view.mount(props);
      await selectDemo();
      expect(
        toggleByAriaLabel(t('memory.projectEnabled')).getAttribute(
          'aria-checked',
        ),
      ).toBe('true');
      // The closed row counts the entries, so they load with the Project.
      await waitForCondition(() => rpcCalls('memory.list') === 1);
      toggleByAriaLabel(t('memory.projectEnabled')).click();
      flushSync();
      await waitForCondition(() =>
        document.querySelector('[data-testid="project-save-demo"]'),
      );
      buttonByTestId('project-save-demo').click();
      await waitForCondition(() => setProjectMock.mock.calls.length === 1);
      expect(setProjectMock).toHaveBeenCalledWith('demo', {
        memory_enabled: false,
      });

      const manage = document.querySelector(
        `[aria-label="${t('memory.manage')}"]`,
      );
      manage.click();
      await waitForCondition(() =>
        document.querySelector('.agents-view__memory-entry-content'),
      );
      let scope = document.querySelector('.agents-view__memory-scope');
      expect(
        scope.classList.contains('agents-view__memory-scope--inactive'),
      ).toBe(true);
      buttonWithTextContent(t('common.edit'), scope).click();
      flushSync();
      const edit = scope.querySelector(
        'textarea[aria-label="Edit Memory entry"]',
      );
      edit.value = 'Agree on rollout before deployment.';
      edit.dispatchEvent(new Event('input', { bubbles: true }));
      flushSync();
      if (refreshOutcome === 'early failure') {
        rpcMock.mockRejectedValueOnce(new Error('Write interrupted'));
        buttonWithTextContent(t('common.save'), scope).click();
        await waitForCondition(() =>
          document.querySelector('.memory-editor [role="alert"]'),
        );
        scopeVersion = 'changed';
        buttonWithTextContent(t('memory.reload')).click();
        await waitForCondition(
          () => buttonWithTextContent(t('common.save'), scope).disabled,
        );
        expect(edit.value).toBe('Agree on rollout before deployment.');
        expect(rpcCalls('memory.replace')).toBe(1);
        buttonWithTextContent(t('common.cancel'), scope).click();
        flushSync();
        buttonWithTextContent(t('common.edit'), scope).click();
        flushSync();
        const next = scope.querySelector(
          'textarea[aria-label="Edit Memory entry"]',
        );
        next.value = 'Agree on rollout before deployment.';
        next.dispatchEvent(new Event('input', { bubbles: true }));
        flushSync();
      }
      buttonWithTextContent(t('common.save'), scope).click();
      // A refresh admitted while the write is pending must not later replace
      // the mutation's authoritative result with its earlier list snapshot.
      const staleResponse = structuredClone(response());
      deferMemoryRead = true;
      const readsBefore = rpcCalls('memory.list');
      props.memoriesRefreshToken += 1;
      flushSync();
      await waitForCondition(() => rpcCalls('memory.list') === readsBefore + 1);
      const editor = scope.closest('.memory-editor');
      if (refreshOutcome === 'early failure') {
        refreshing.reject(new Error('Read failed before the write completed'));
        await waitForCondition(() => editor.querySelector('[role="alert"]'));
      }
      replacing.resolve();
      await waitForCondition(() =>
        scope.textContent.includes('Agree on rollout before deployment.'),
      );
      if (refreshOutcome === 'late success') refreshing.resolve(staleResponse);
      await refreshing.promise.catch(() => {});
      await wait(0);
      flushSync();
      expect(scope.textContent).toContain(
        'Agree on rollout before deployment.',
      );
      expect(editor.querySelector('[role="alert"]')).toBeNull();
      expect(rpcMock).toHaveBeenCalledWith('memory.replace', {
        project_id: 'demo',
        scope: 'project',
        entry_id: 1,
        content: 'Agree on rollout before deployment.',
        expected_scope_version:
          refreshOutcome === 'early failure' ? 'changed' : 'initial',
      });

      const add = scope.querySelector(
        'textarea[aria-label="New Project Memory entry"]',
      );
      add.value = 'Keep rollout approval explicit.';
      add.dispatchEvent(new Event('input', { bubbles: true }));
      flushSync();
      buttonWithTextContent(t('memory.add'), scope).click();
      await waitForCondition(
        () => scope.querySelectorAll('.agents-view__memory-entry').length === 2,
      );
      buttonWithTextContent(t('memory.history.show')).click();
      await waitForCondition(() =>
        document.querySelector('.memory-history [role="alert"]'),
      );
      const history = document.querySelector('.memory-history');
      expect(history.textContent).not.toContain(t('memory.history.empty'));
      buttonWithTextContent(t('common.retry'), history).click();
      await waitForCondition(() =>
        document.querySelector('.memory-history__revisions'),
      );
      const historyRows = document.querySelectorAll(
        '.memory-history__revisions > li',
      );
      expect(historyRows).toHaveLength(3);
      for (const row of Array.from(historyRows).slice(1)) {
        expect(row.textContent).toContain(t('memory.history.ambiguousId'));
        expect(row.querySelector('button')).toBeNull();
      }
      const revert = buttonWithTextContent(t('memory.history.revert'));
      add.value = 'Unsubmitted entry';
      add.dispatchEvent(new Event('input', { bubbles: true }));
      flushSync();
      expect(revert.disabled).toBe(true);
      add.value = '';
      add.dispatchEvent(new Event('input', { bubbles: true }));
      flushSync();
      revert.click();
      flushSync();
      confirmDialog(t('memory.history.revert'));
      if (refreshOutcome === 'late success') {
        // Closing the row unmounts History, but the write still owns the editor.
        manage.click();
        flushSync();
        expect(document.querySelector('.memory-history')).toBeNull();
        // Another writer changed the remaining entry after the revert
        // committed. Reopening reads that change before the reply arrives.
        scopeVersion = 'after-external-edit';
        entries = [{ ...entries[0], content: 'External edit after revert.' }];
        const readsBeforeReopen = rpcCalls('memory.list');
        manage.click();
        flushSync();
        await waitForCondition(
          () => rpcCalls('memory.list') > readsBeforeReopen,
        );
        const reopened = document.querySelector('.agents-view__memory-scope');
        expect(buttonWithTextContent(t('common.edit'), reopened).disabled).toBe(
          true,
        );
        reverting.resolve();
      } else {
        await waitForCondition(() =>
          document
            .querySelector('.memory-editor [role="alert"]')
            ?.textContent.includes(t('memory.savedReloadRequired')),
        );
        expect(document.querySelector('.memory-history')).toBeNull();
        buttonWithTextContent(t('memory.reload')).click();
      }
      await waitForCondition(
        () =>
          document.querySelectorAll('.agents-view__memory-entry').length ===
            1 &&
          document
            .querySelector('.agents-view__memory-entry-content')
            ?.textContent.includes(entries[0].content),
      );
      scope = document.querySelector('.agents-view__memory-scope');
      expect(buttonWithTextContent(t('common.edit'), scope).disabled).toBe(
        false,
      );
      expect(rpcCalls('memory.revert')).toBe(1);
      expect(rpcMock).toHaveBeenCalledWith('memory.revert', {
        project_id: 'demo',
        revisions: [2],
      });
      buttonWithTextContent(t('memory.history.show')).click();
      await waitForCondition(() =>
        document.querySelector('.memory-history__revisions'),
      );
      buttonWithTextContent(t('memory.history.revert')).click();
      flushSync();
      confirmDialog(t('memory.history.revert'));
      await waitForCondition(() => onToast.mock.calls.length === 4);
      buttonWithTextContent(t('common.delete'), scope).click();
      flushSync();
      confirmDialog(t('memory.deleteConfirmAction'));
      await waitForCondition(
        () => scope.querySelectorAll('.agents-view__memory-entry').length === 0,
      );
      expect(rpcMock).toHaveBeenCalledWith('memory.remove', {
        project_id: 'demo',
        scope: 'project',
        entry_id: 1,
        expected_scope_version: scopeVersion,
      });
      expect(onToast.mock.calls.map(([toast]) => toast)).toEqual([
        { title: t('memory.updated'), variant: 'success' },
        { title: t('memory.saved'), variant: 'success' },
        { title: t('memory.history.reverted'), variant: 'success' },
        { title: t('memory.history.alreadyReverted'), variant: 'info' },
        { title: t('memory.deleted'), variant: 'success' },
      ]);
    },
  );

  it('shows each Source in the section that uses it, keeps migrated Agent paths on a switch and expands them explicitly', async () => {
    const sources = [
      {
        id: 'claude.agents',
        enabled: true,
        agent_paths: ['.claude/agents/*.md'],
      },
      { id: 'shared.skills', enabled: true },
    ];
    const scan = cleanScan({
      sources: [
        {
          id: 'claude.agents',
          ecosystem: 'claude',
          kind: 'agents',
          detected: true,
          agents: 1,
          skills: 0,
        },
        {
          id: 'shared.skills',
          ecosystem: 'shared',
          kind: 'skills',
          detected: true,
          paths: ['.agents/skills'],
          agents: 0,
          skills: 1,
        },
      ],
    });
    let record = serveProject({ sources }, scan);
    setProjectMock.mockImplementation(async (_id, changes) => {
      record = { ...record, ...changes };
      return { project: record, scan };
    });
    view.mount();
    await selectDemo();
    await wait(0);
    const section = (id) =>
      document.querySelector(`#${id}`).closest('.s-section');
    expect(
      section('project-section-team').querySelector(
        'button[aria-label="Toggle Claude Code"]',
      ),
    ).toBeTruthy();
    expect(
      section('project-section-skills').textContent.includes('.agents/skills'),
    ).toBe(true);
    toggleByAriaLabel('Toggle Claude Code').click();
    flushSync();
    expect(
      toggleByAriaLabel('Toggle Claude Code').getAttribute('aria-checked'),
    ).toBe('false');
    await waitForCondition(() =>
      document.querySelector('[data-testid="project-save-demo"]'),
    );
    buttonByTestId('project-save-demo').click();
    await waitForCondition(() => setProjectMock.mock.calls.length === 1);
    expect(setProjectMock).toHaveBeenLastCalledWith('demo', {
      sources: [{ ...sources[0], enabled: false }, sources[1]],
    });
    buttonWithTextContent('Include all detected definitions').click();
    flushSync();
    await waitForCondition(() =>
      document.querySelector('[data-testid="project-save-demo"]'),
    );
    buttonByTestId('project-save-demo').click();
    await waitForCondition(() => setProjectMock.mock.calls.length === 2);
    expect(setProjectMock).toHaveBeenLastCalledWith('demo', {
      sources: [{ id: 'claude.agents', enabled: false }, sources[1]],
    });
  });

  it('adds a Skill folder first among the Skill Sources and drops one the server refuses', async () => {
    const sources = [
      { id: 'claude.agents', enabled: true },
      { id: 'shared.skills', enabled: true },
    ];
    const scan = cleanScan({
      sources: [
        {
          id: 'claude.agents',
          ecosystem: 'claude',
          kind: 'agents',
          detected: true,
          agents: 1,
          skills: 0,
        },
        {
          id: 'shared.skills',
          ecosystem: 'shared',
          kind: 'skills',
          detected: true,
          agents: 0,
          skills: 1,
        },
      ],
    });
    let record = serveProject({ sources }, scan);
    const writing = Promise.withResolvers();
    setProjectMock.mockImplementation(async (_id, changes) => {
      if (changes.sources.some((source) => source.id === 'folder:missing'))
        throw new Error('Skill folder is not an existing directory: missing');
      await writing.promise;
      // The server stores a folder inside the repository relative to it.
      record = {
        ...record,
        sources: changes.sources.map((source) =>
          source.id === 'folder:C:/repos/demo/.vbot/skills'
            ? { ...source, id: 'folder:.vbot/skills' }
            : source,
        ),
      };
      listProjectsMock.mockResolvedValue({ projects: [record] });
      return { project: record, scan };
    });
    const coordinator = createAutosaveCoordinator();
    view.mount({}, coordinator);
    await selectDemo();
    await wait(0);

    setInputValue('project-skill-folder-add', 'missing');
    buttonByTestId('project-skill-folder-add').click();
    await waitForCondition(() =>
      document.body.textContent.includes(
        'Skill folder is not an existing directory: missing',
      ),
    );
    expect(
      document.querySelector('button[aria-label="Remove missing"]'),
    ).toBeNull();

    setInputValue('project-skill-folder-add', 'C:/repos/demo/.vbot/skills');
    buttonByTestId('project-skill-folder-add').click();
    const leaving = coordinator.flushPending();
    await Promise.resolve();
    expect(setProjectMock).toHaveBeenCalledTimes(2);
    writing.resolve();
    await expect(leaving).resolves.toBe(true);
    await waitForCondition(() =>
      document.querySelector('button[aria-label="Remove .vbot/skills"]'),
    );
    expect(setProjectMock).toHaveBeenLastCalledWith('demo', {
      sources: [
        sources[0],
        { id: 'folder:C:/repos/demo/.vbot/skills', enabled: true },
        sources[1],
      ],
    });
    expect(inputById('project-skill-folder-add').value).toBe('');
    expect(setProjectMock).toHaveBeenCalledTimes(2);
  });

  it('offers Save only for unsaved edits and saves only the changed fields', async () => {
    serveProject({
      default_agent: 'builder',
      default_model: 'openai/gpt-5.2',
      auto_load: ['AGENTS.md'],
    });
    view.mount();
    await selectDemo();
    await waitForCondition(() => inputById('project-edit-name'));
    expect(
      document.querySelector('[data-testid="project-save-demo"]'),
    ).toBeNull();

    setInputValue('project-edit-name', 'Renamed');
    buttonByTestId('project-save-demo').click();
    await waitForCondition(() => setProjectMock.mock.calls.length === 1);
    expect(setProjectMock).toHaveBeenCalledWith('demo', {
      display_name: 'Renamed',
    });
  });

  it.each(
    [false, true].flatMap((returnToOriginal) =>
      ['success', 'error'].map((outcome) => ({ returnToOriginal, outcome })),
    ),
  )(
    'keeps the current editor after leaving a pending save ($outcome, return: $returnToOriginal)',
    async ({ outcome, returnToOriginal }) => {
      const older = Promise.withResolvers();
      const newer = Promise.withResolvers();
      const records = [
        project({ project_id: 'demo', display_name: 'Demo' }),
        project({ project_id: 'other', display_name: 'Other' }),
      ];
      const oldScan = cleanScan({
        team: [member({ agent_id: 'builder', display_name: 'Old team' })],
      });
      const currentScan = cleanScan({
        team: [member({ agent_id: 'builder', display_name: 'Current team' })],
      });
      listProjectsMock.mockImplementation(async () => ({ projects: records }));
      showProjectMock.mockResolvedValueOnce({ scan: oldScan });
      showProjectMock.mockResolvedValue({ scan: currentScan });
      setProjectMock
        .mockReturnValueOnce(older.promise)
        .mockReturnValueOnce(newer.promise);
      const coordinator = createAutosaveCoordinator();
      const navigation = createStandaloneNavigation(['demo']);
      view.mount({ navigation }, coordinator);
      await waitForCondition(() =>
        document.querySelector('[data-testid="project-team-member-builder"]'),
      );
      setInputValue('project-edit-name', 'Older draft');
      const abandonedTransition = coordinator.flushPending();
      await waitForCondition(() => setProjectMock.mock.calls.length === 1);

      // App's Leave anyway releases the pending flush and navigates at once.
      coordinator.releaseRunningSaves();
      navigation.navigate(['other']);
      flushSync();
      await waitForCondition(() =>
        document.querySelector('[data-testid="project-panel-other"]'),
      );
      if (returnToOriginal) {
        navigation.navigate(['demo']);
        flushSync();
      }
      const currentId = returnToOriginal ? 'demo' : 'other';
      await waitForCondition(() =>
        document
          .querySelector(`#project-detail-panel-team`)
          ?.textContent.includes('Current team'),
      );
      setInputValue('project-edit-name', 'Current draft');
      buttonByTestId(`project-save-${currentId}`).click();
      flushSync();
      expect(setProjectMock).toHaveBeenCalledTimes(1);

      if (outcome === 'success') {
        records[0] = { ...records[0], display_name: 'Older draft' };
        older.resolve({ project: records[0], scan: oldScan });
      } else older.reject(new Error('old-save-failure-sentinel'));
      await abandonedTransition;
      await waitForCondition(() => setProjectMock.mock.calls.length === 2);
      expect(navigation.place).toEqual([currentId]);
      expect(inputById('project-edit-name').value).toBe('Current draft');
      expect(
        document.querySelector('#project-detail-panel-team').textContent,
      ).toContain('Current team');
      expect(
        document.querySelector('#project-detail-panel-team').textContent,
      ).not.toContain('Old team');
      expect(document.body.textContent).not.toContain(
        'old-save-failure-sentinel',
      );
      expect(document.querySelector('.save-status__state').textContent).toBe(
        t('common.saving'),
      );
      expect(setProjectMock).toHaveBeenLastCalledWith(currentId, {
        display_name: 'Current draft',
      });

      const saved = {
        ...records.find((record) => record.project_id === currentId),
        display_name: 'Current draft',
      };
      records[returnToOriginal ? 0 : 1] = saved;
      newer.resolve({ project: saved, scan: currentScan });
      await waitForCondition(() => !coordinator.hasPending());
      expect(inputById('project-edit-name').value).toBe('Current draft');
    },
  );

  it('seeds the Agent defaults from the project and saves changed values', async () => {
    serveProject({
      default_temperature: 0.4,
      default_top_p: 0.8,
      default_thinking_effort: 'high',
    });
    // The server always reports the shared default effort.
    mockCatalogs({
      settings: { defaults: { agent: { thinking_effort: 'medium' } } },
    });
    const coordinator = createAutosaveCoordinator();
    view.mount({}, coordinator);
    await selectDemo();

    await waitForCondition(() => inputById('project-edit-temperature'));
    expect(inputById('project-edit-temperature').value).toBe('0.4');
    for (const [field, invalid, stored] of [
      ['temperature', '0,7x', '0.4'],
      ['top-p', '0..8', '0.8'],
      ['top-p', '1.1', '0.8'],
      ['temperature', '-0.1', '0.4'],
    ]) {
      const id = `project-edit-${field}`;
      await runThroughAutosave(() => setInputValue(id, invalid));
      expect(inputById(id).getAttribute('aria-invalid')).toBe('true');
      await expect(coordinator.flushPending()).resolves.toBe(false);
      expect(setProjectMock).not.toHaveBeenCalled();
      setInputValue(id, stored);
    }
    // Thinking effort is a segment; the shared default's level is marked
    // "(default)" and choosing it removes the project default.
    const segment = (label) =>
      [
        ...document.querySelectorAll(
          '#project-edit-thinking-effort [role="radio"]',
        ),
      ].find((option) => option.textContent.trim() === label);
    const checkedLabel = () =>
      [
        ...document.querySelectorAll(
          '#project-edit-thinking-effort [role="radio"]',
        ),
      ]
        .find((option) => option.getAttribute('aria-checked') === 'true')
        ?.textContent.trim();
    expect(checkedLabel()).toBe(t('agents.form.effortLevel.high'));

    setInputValue('project-edit-temperature', '0.2');
    segment(t('agents.form.effortLevel.low')).click();
    flushSync();
    buttonByTestId('project-save-demo').click();

    await waitForCondition(() => setProjectMock.mock.calls.length === 1);
    expect(setProjectMock).toHaveBeenCalledWith('demo', {
      default_temperature: 0.2,
      default_thinking_effort: 'low',
    });

    segment(
      t('common.defaultOption', {
        label: t('agents.form.effortLevel.medium'),
      }),
    ).click();
    flushSync();
    await waitForCondition(() =>
      document.querySelector('[data-testid="project-save-demo"]'),
    );
    buttonByTestId('project-save-demo').click();
    await waitForCondition(() => setProjectMock.mock.calls.length === 2);
    expect(setProjectMock.mock.calls[1][1]).toEqual({
      default_thinking_effort: null,
    });
  });

  it('lets an explicit effort matching the shared default follow it on reselection', async () => {
    const record = serveProject({ default_thinking_effort: 'high' });
    setProjectMock.mockImplementation(async (_id, changes) => {
      Object.assign(record, changes);
      return { project: record, scan: cleanScan() };
    });
    mockCatalogs({
      settings: { defaults: { agent: { thinking_effort: 'high' } } },
    });
    const coordinator = createAutosaveCoordinator();
    view.mount({}, coordinator);
    await selectDemo();
    const selected = () =>
      document.querySelector(
        '#project-edit-thinking-effort [aria-checked="true"]',
      );
    await waitForCondition(() => selected()?.dataset.value === '');
    const panel = document.querySelector('#project-detail-panel-defaults');
    expect(panel.textContent).toContain(
      t('projects.manage.thinkingEffortFixed'),
    );
    expect(coordinator.hasPending()).toBe(false);
    selected().click();
    flushSync();
    expect(panel.textContent).not.toContain(
      t('projects.manage.thinkingEffortFixed'),
    );
    await expect(coordinator.flushPending()).resolves.toBe(true);
    expect(setProjectMock).toHaveBeenCalledExactlyOnceWith('demo', {
      default_thinking_effort: null,
    });
    await waitForCondition(() => !coordinator.hasPending());
    selected().click();
    flushSync();
    expect(coordinator.hasPending()).toBe(false);
  });

  it('offers the Team as default agents, keeps a stored agent outside it, and clears the default', async () => {
    serveProject(
      { default_agent: 'ghost' },
      {
        team: [
          member({ agent_id: 'builder', display_name: 'Builder' }),
          // Without a display name the id is the label, shown once.
          member({ agent_id: 'planner', display_name: '' }),
        ],
      },
    );
    view.mount();
    await selectDemo();
    await waitForCondition(
      () =>
        !inputById('project-edit-agent')?.disabled &&
        document.querySelector('.projects-team'),
    );

    inputById('project-edit-agent').click();
    flushSync();
    await waitForCondition(() => optionLabels().length > 0);
    const options = optionLabels();
    expect(options).toHaveLength(4);
    expect(options[1]).toContain('Builder');
    expect(options[1]).toContain('builder');
    expect(options[2]).toBe('planner');
    expect(options[3]).toContain('ghost');

    document.querySelectorAll('[role="option"]')[0].click();
    flushSync();
    buttonByTestId('project-save-demo').click();
    await waitForCondition(() => setProjectMock.mock.calls.length === 1);
    expect(setProjectMock).toHaveBeenCalledWith('demo', {
      default_agent: null,
    });
  });

  it('labels the project default inherit options from the global defaults', async () => {
    serveProject();
    mockCatalogs({
      settings: {
        defaults: { agent: { model: 'openai/gpt-5.2', temperature: 0.7 } },
      },
    });
    view.mount();
    await selectDemo();

    await waitForCondition(() =>
      inputById('project-edit-model')?.textContent.includes('openai/gpt-5.2'),
    );
    expect(
      document.querySelector('#project-edit-temperature-help').textContent,
    ).toContain('0.7');

    // An own value's reset control names the value it returns to.
    setInputValue('project-edit-temperature', '0.3');
    const resetLabel = t('inherit.resetToValue', { value: '0.7' });
    await waitForCondition(() =>
      document.querySelector(`[aria-label="${resetLabel}"]`),
    );
    document.querySelector(`[aria-label="${resetLabel}"]`).focus();
    await vi.waitFor(() =>
      expect(document.getElementById('app-tooltip')?.textContent).toBe(
        resetLabel,
      ),
    );
  });

  it('keeps Session-start commands editable while their autosave runs', async () => {
    const initial = serveProject();
    const write = Promise.withResolvers();
    setProjectMock.mockReturnValueOnce(write.promise);
    view.mount();
    await selectDemo();
    const id = 'project-context-commands';
    const input = inputById(id);
    input.focus();
    await runThroughAutosave(() => setInputValue(id, 'first'));
    expect(setProjectMock).toHaveBeenCalledExactlyOnceWith('demo', {
      context_commands: ['first'],
    });
    expect(input.disabled).toBe(false);
    setInputValue(id, 'first\nsecond');
    const saved = { ...initial, context_commands: ['first'] };
    listProjectsMock.mockResolvedValue({ projects: [saved] });
    write.resolve({ project: saved, scan: cleanScan() });
    await waitForCondition(() =>
      document.querySelector('[data-testid="project-save-demo"]'),
    );
    expect(input.value).toBe('first\nsecond');
    expect(document.activeElement).toBe(input);
    buttonByTestId('project-save-demo').click();
    await waitForCondition(() => setProjectMock.mock.calls.length === 2);
    expect(setProjectMock).toHaveBeenLastCalledWith('demo', {
      context_commands: ['first', 'second'],
    });
  });

  it('auto-saves each Project edit after the debounce without a Save click', async () => {
    const records = {
      demo: project({ project_id: 'demo', display_name: 'Demo' }),
      other: project({ project_id: 'other', display_name: 'Other' }),
    };
    listProjectsMock.mockImplementation(async () => ({
      projects: Object.values(records),
    }));
    showProjectMock.mockImplementation(async (id) => ({
      project: records[id],
      scan: cleanScan(),
    }));
    setProjectMock.mockImplementation(async (id, changes) => {
      records[id] = { ...records[id], ...changes };
      return { project: records[id], scan: cleanScan() };
    });
    view.mount();
    await selectDemo();
    await waitForCondition(
      () => inputById('project-edit-name')?.value === 'Demo',
    );
    await runThroughAutosave(() =>
      setInputValue('project-edit-name', 'Shared name'),
    );
    await waitForCondition(() => setProjectMock.mock.calls.length === 1);
    expect(setProjectMock).toHaveBeenCalledWith('demo', {
      display_name: 'Shared name',
    });

    // The same delta on another Project is its own change, not a no-op.
    buttonByTestId('project-toggle-other').click();
    await waitForCondition(
      () => inputById('project-edit-name')?.value === 'Other',
    );
    await runThroughAutosave(() =>
      setInputValue('project-edit-name', 'Shared name'),
    );
    await waitForCondition(() => setProjectMock.mock.calls.length === 2);
    expect(setProjectMock).toHaveBeenLastCalledWith('other', {
      display_name: 'Shared name',
    });
  });
});

describe('ProjectsView auto-load files', () => {
  const view = setupProjectsViewSuite();

  it('shows the main instruction file and missing additional files and saves the switches', async () => {
    serveProject({
      auto_load: ['NOTES.md'],
      instruction_status: { main_file: 'CLAUDE.md', missing: ['NOTES.md'] },
    });
    view.mount();
    await selectDemo();

    const main = () =>
      document.querySelector('[data-testid="project-main-instruction-file"]')
        .textContent;
    await waitForCondition(() => main().includes('CLAUDE.md'));
    expect(main()).toContain('Loads CLAUDE.md');
    expect(
      document.querySelector('.projects-file-missing').textContent,
    ).toContain('Not found');
    toggleByAriaLabel('Load the main instruction file').click();
    toggleByAriaLabel('Load folder instructions').click();
    flushSync();
    expect(main()).toContain('CLAUDE.md is not loaded');
    buttonByTestId('project-save-demo').click();

    await waitForCondition(() => setProjectMock.mock.calls.length === 1);
    expect(setProjectMock).toHaveBeenCalledWith('demo', {
      auto_instructions: false,
      folder_instructions: false,
    });
  });

  it.each(['typed path', 'completion', 'browser'])(
    'adds and removes auto-load files through %s and auto-saves them',
    async (method) => {
      // A stored duplicate must survive adding another file. Remove only
      // the clicked occurrence.
      const initial =
        method === 'typed path' ? ['AGENTS.md', 'AGENTS.md'] : ['AGENTS.md'];
      let record = serveProject({ auto_load: initial });
      setProjectMock.mockImplementation(async (_id, changes) => {
        record = { ...record, ...changes };
        listProjectsMock.mockResolvedValue({ projects: [record] });
        return { project: record, scan: cleanScan() };
      });
      view.mount();
      await selectDemo();

      await waitForCondition(() => inputById('project-edit-auto-load'));
      const catalogRpc = rpcMock.getMockImplementation();
      rpcMock.mockImplementation((name, params) => {
        if (name !== 'filesystem.list') return catalogRpc(name, params);
        return Promise.resolve({
          path: params.path,
          entries:
            params.path === ''
              ? [{ name: '.context', kind: 'directory', hidden: true }]
              : [{ name: 'guide.md', kind: 'file', hidden: false }],
        });
      });

      vi.useFakeTimers();
      try {
        const settle = async (ms = 200) => {
          await vi.advanceTimersByTimeAsync(ms);
          flushSync();
        };
        const input = inputById('project-edit-auto-load');
        const enter = (options = {}) => {
          input.dispatchEvent(
            new KeyboardEvent('keydown', {
              key: 'Enter',
              bubbles: true,
              cancelable: true,
              ...options,
            }),
          );
          flushSync();
        };
        const filePath = '.context/guide.md';
        if (method === 'browser') {
          document
            .querySelector('.projects-file-add .path-field__browse')
            .click();
          await settle();
          const filter = document.querySelector('.path-browser__filter');
          filter.value = '.';
          filter.dispatchEvent(new Event('input', { bubbles: true }));
          flushSync();
          const folder = document.querySelector('.path-browser__row');
          expect(folder.textContent.trim()).toBe('.context');
          folder.dispatchEvent(new MouseEvent('dblclick', { bubbles: true }));
          await settle();
          document.querySelector('.path-browser__row').click();
          flushSync();
          expect(autoLoadNames()).toEqual(initial);
          document
            .querySelector('.path-browser .modal-footer .btn-primary')
            .click();
          flushSync();
          expect(document.querySelector('.path-browser')).toBeNull();
        } else {
          input.focus();
          if (method === 'completion') {
            setInputValue('project-edit-auto-load', 'old/g');
            await settle();
            expect(input.getAttribute('aria-expanded')).toBe('true');
            setInputValue('project-edit-auto-load', 'new/b');
            const tab = new KeyboardEvent('keydown', {
              key: 'Tab',
              bubbles: true,
              cancelable: true,
            });
            input.dispatchEvent(tab);
            expect(tab.defaultPrevented).toBe(false);
            await settle(DEFAULT_AUTOSAVE_DEBOUNCE_MS);
            expect(input.value).toBe('new/b');
            expect(setProjectMock).not.toHaveBeenCalled();
          }
          setInputValue(
            'project-edit-auto-load',
            method === 'completion' ? '.context/' : filePath,
          );
          expect(autoLoadNames()).toEqual(initial);
          if (method === 'completion') {
            await settle();
            expect(rpcMock).toHaveBeenCalledWith('filesystem.list', {
              path: '.context',
              root: 'C:/repos/default',
              include_files: true,
            });
            input.dispatchEvent(
              new KeyboardEvent('keydown', { key: 'ArrowDown', bubbles: true }),
            );
            flushSync();
          } else {
            enter({ isComposing: true });
            expect(autoLoadNames()).toEqual(initial);
          }
          enter();
        }
        expect(autoLoadNames()).toEqual([...initial, filePath]);
        expect(input.value).toBe('');
        await settle(DEFAULT_AUTOSAVE_DEBOUNCE_MS);
        expect(setProjectMock).toHaveBeenCalledExactlyOnceWith('demo', {
          auto_load: [...initial, filePath],
        });

        // Choosing a listed file again clears the draft without duplicating it.
        setInputValue('project-edit-auto-load', filePath);
        enter();
        expect(autoLoadNames()).toEqual([...initial, filePath]);
        expect(input.value).toBe('');
        buttonByTestId('project-auto-load-remove-0').click();
        flushSync();
        await settle(DEFAULT_AUTOSAVE_DEBOUNCE_MS);
        expect(setProjectMock).toHaveBeenCalledTimes(2);
        expect(setProjectMock).toHaveBeenLastCalledWith('demo', {
          auto_load: [...initial.slice(1), filePath],
        });
      } finally {
        vi.useRealTimers();
      }
    },
  );

  it('moves auto-load files with Alt+Arrow keys, keeps focus, respects boundaries and auto-saves', async () => {
    const original = serveProject({
      auto_load: ['AGENTS.md', 'docs/guide.md', 'AGENTS.md', 'NOTES.md'],
    });
    const expected = ['docs/guide.md', 'AGENTS.md', 'AGENTS.md', 'NOTES.md'];
    setProjectMock.mockImplementation(async () => {
      const saved = { ...original, auto_load: expected };
      listProjectsMock.mockResolvedValue({ projects: [saved] });
      return { project: saved, scan: cleanScan() };
    });
    view.mount();
    await selectDemo();
    const row = (file) =>
      [...document.querySelectorAll('.projects-file-row')].find(
        (entry) =>
          entry.querySelector('.projects-file-name').textContent === file,
      );
    const press = (file, key) => {
      row(file).focus();
      row(file).dispatchEvent(
        new KeyboardEvent('keydown', {
          key,
          altKey: true,
          bubbles: true,
          cancelable: true,
        }),
      );
      flushSync();
    };
    press('AGENTS.md', 'ArrowUp');
    press('NOTES.md', 'ArrowDown');
    expect(autoLoadNames()).toEqual(original.auto_load);

    vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] });
    press('AGENTS.md', 'ArrowDown');
    await vi.advanceTimersByTimeAsync(0);
    flushSync();
    expect(document.activeElement).toBe(row('AGENTS.md'));
    expect(autoLoadNames()).toEqual(expected);
    await vi.advanceTimersByTimeAsync(DEFAULT_AUTOSAVE_DEBOUNCE_MS);
    expect(setProjectMock).toHaveBeenCalledExactlyOnceWith('demo', {
      auto_load: expected,
    });
  });
});

describe('ProjectsView Skill whitelist', () => {
  const view = setupProjectsViewSuite();

  it('defaults Project Skills on and persists disabled exceptions', async () => {
    serveProject(
      {},
      {
        skills: [
          { name: 'debugging', description: 'Debug the repo.' },
          ' ',
          { name: 'deploy', description: 'Deploy the repo.' },
        ],
      },
    );
    view.mount();
    await selectDemo();
    await waitForCondition(() => toggleByAriaLabel('Toggle skill debugging'));

    const checked = (name) =>
      toggleByAriaLabel(`Toggle skill ${name}`).getAttribute('aria-checked');
    expect(checked('debugging')).toBe('true');
    expect(checked('deploy')).toBe('true');
    expect(
      document.querySelectorAll('button[aria-label="Toggle skill debugging"]'),
    ).toHaveLength(1);
    expect(
      document.querySelectorAll('button[aria-label^="Toggle skill "]'),
    ).toHaveLength(2);
    // Descriptions are never inline; the row tooltip carries them.
    expect(document.body.textContent).not.toContain('Debug the repo.');
    document.body.dispatchEvent(
      new KeyboardEvent('keydown', { key: 'Tab', bubbles: true }),
    );
    toggleByAriaLabel('Toggle skill debugging').focus();
    expect(
      document.querySelector('#app-tooltip .app-tooltip__text').textContent,
    ).toBe('Debug the repo.');

    toggleByAriaLabel('Toggle skill debugging').click();
    flushSync();
    buttonByTestId('project-save-demo').click();

    await waitForCondition(() => setProjectMock.mock.calls.length === 1);
    expect(setProjectMock).toHaveBeenCalledWith('demo', {
      skills_project_disabled: ['debugging'],
    });
  });

  it("offers a listed Project Skill's package actions from its row menu", async () => {
    serveProject(
      { skills_project_disabled: ['lint'] },
      { skills: ['lint', 'deploy'] },
    );
    const pkg = (id, name, extra) => ({
      id,
      name,
      description: '',
      owner_id: null,
      project_id: 'demo',
      shared: false,
      shared_with: [],
      disabled: false,
      status: 'available',
      missing: [],
      optional_missing: [],
      warnings: [],
      ...extra,
    });
    let winner = 'pkg-backup';
    const catalogRpc = rpcMock.getMockImplementation();
    rpcMock.mockImplementation((method, params) => {
      if (method === 'skill.inventory')
        return Promise.resolve({
          skills: [
            pkg('pkg-deploy', 'deploy', {
              origin: 'project:Demo',
              source_kind: 'project',
              source_label: '.agents/skills/deploy',
              editable_scope: null,
            }),
            pkg('pkg-backup', 'deploy', {
              origin: 'project:Demo',
              source_kind: 'project',
              source_label: 'tools/deploy-local',
              editable_scope: null,
            }),
            pkg('pkg-lint', 'lint', {
              origin: 'project:Demo',
              source_kind: 'project',
              editable_scope: null,
            }),
          ],
          agents: [],
          projects: [
            {
              project_id: 'demo',
              skills: [
                { name: 'lint', package_id: 'pkg-lint', active: false },
                {
                  name: 'deploy',
                  package_id: winner,
                  next_package_id:
                    winner === 'pkg-deploy' ? 'pkg-backup' : 'pkg-deploy',
                  active: true,
                },
              ],
            },
          ],
        });
      return catalogRpc(method, params);
    });
    view.mount();
    await selectDemo();
    await waitForCondition(() =>
      document.querySelector('button[aria-label="Actions for deploy"]'),
    );
    const menuItem = (label) =>
      [...document.querySelectorAll('.context-menu [role="menuitem"]')].find(
        (item) =>
          item.querySelector('.context-menu__label').textContent === label,
      );
    const openMenu = async (name) => {
      document
        .querySelector(`button[aria-label="Actions for ${name}"]`)
        .click();
      await waitForCondition(() => menuItem('Copy name'));
    };

    // A disabled Project Skill offers Activate and keeps repository-owned
    // Edit/Delete disabled.
    await openMenu('lint');
    expect(menuItem('Activate in Demo')).toBeTruthy();
    expect(menuItem('Edit instructions').disabled).toBe(true);
    expect(menuItem('Delete…').disabled).toBe(true);
    document.body.dispatchEvent(
      new KeyboardEvent('keydown', { key: 'Escape', bubbles: true }),
    );
    flushSync();

    // Rescanning the repository can replace a package without changing
    // the listed names or delivering a separate Skill invalidation.
    winner = 'pkg-deploy';
    buttonByTestId('project-repository-rescan').click();
    flushSync();
    await waitForCondition(
      () => !buttonByTestId('project-repository-rescan').disabled,
    );
    await openMenu('deploy');
    expect(menuItem('Deactivate in Demo')).toBeTruthy();
    expect(menuItem('Open skill')).toBeTruthy();
    const switchCopy = menuItem(
      t('skills.menu.useNextCopy', {
        path: '.agents/skills/deploy',
        next: 'tools/deploy-local',
      }),
    );
    switchCopy.click();
    await waitForCondition(() =>
      rpcMock.mock.calls.some(([method]) => method === 'skill.set_disabled'),
    );
    expect(rpcMock).toHaveBeenCalledWith('skill.set_disabled', {
      id: 'pkg-deploy',
      disabled: true,
    });
  });

  it('re-scans Team and Skills through the single repository action', async () => {
    const record = serveProject({}, { skills: ['alpha', 'bravo'] });
    view.mount();

    await waitForCondition(() => showProjectMock.mock.calls.length === 1);
    await waitForCondition(
      () => !buttonByTestId('project-repository-rescan').disabled,
    );
    const source = { id: 'claude.agents', enabled: true };
    const filter = document.querySelector(
      '.skills-selection input[type="search"]',
    );
    filter.value = 'alpha';
    filter.dispatchEvent(new Event('input', { bubbles: true }));
    flushSync();
    expect(toggleByAriaLabel('Toggle skill bravo')).toBeFalsy();
    showProjectMock.mockResolvedValue({
      project: {
        ...record,
        sources: [source],
        instruction_status: { main_file: 'CLAUDE.md', missing: [] },
      },
      scan: cleanScan({
        skills: ['bravo'],
        sources: [
          {
            ...source,
            ecosystem: 'claude',
            kind: 'agents',
            detected: true,
            agents: 1,
          },
        ],
        team: [member()],
      }),
    });
    buttonByTestId('project-repository-rescan').click();

    await waitForCondition(() =>
      document.querySelector('.projects-team-member'),
    );
    expect(showProjectMock).toHaveBeenCalledTimes(2);
    expect(filter.isConnected).toBe(true);
    expect(filter.value).toBe('alpha');
    filter.value = '';
    filter.dispatchEvent(new Event('input', { bubbles: true }));
    flushSync();
    expect(toggleByAriaLabel('Toggle skill bravo')).toBeTruthy();
    expect(setProjectMock).not.toHaveBeenCalled();
    expect(toggleByAriaLabel('Toggle Claude Code')).toBeTruthy();
    expect(
      document.querySelector('[data-testid="project-main-instruction-file"]')
        .textContent,
    ).toContain('CLAUDE.md');
    expect(
      document.querySelector('[data-testid="project-save-demo"]'),
    ).toBeNull();
    expect(
      document.querySelector('[data-testid="project-team-refresh"]'),
    ).toBeNull();
    expect(
      document.querySelector('[data-testid="project-skills-refresh"]'),
    ).toBeNull();
  });
});
