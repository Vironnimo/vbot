// @vitest-environment jsdom
import { setImmediate } from 'node:timers/promises';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { flushSync, mount, unmount } from 'svelte';
import { SvelteMap } from 'svelte/reactivity';
import { fileURLToPath } from 'node:url';
import { readStyleSheet } from '../../../__tests__/styles.support.js';
import { init, t } from '../../../lib/i18n.js';
import { createStandaloneNavigation } from '../../../lib/navigation.svelte.js';
import { rpcBackedApiMock } from '../../__tests__/apiMock.support.js';
import {
  filterSkills,
  skillInstructionBody,
  skillSourceLabel,
} from '../skillsView.js';
import { withSkillUsage } from '../skillRecords.js';
const rpcMock = vi.fn();
vi.mock(
  'svelte',
  async () => import('../../../../node_modules/svelte/src/index-client.js'),
);
vi.mock('$lib/api.js', () => rpcBackedApiMock(rpcMock));
const { default: SkillsView } = await import('../SkillsView.svelte');
const { default: ViewMemoryHost } =
  await import('../../__tests__/ViewMemoryHost.support.svelte');
const { createViewMemory } = await import('../../../lib/viewMemory.svelte.js');

const entry = (id, name, extra = {}) => ({
  id,
  name,
  description: `Purpose of ${name}`,
  origin: 'agent',
  source_kind: 'agent',
  owner_id: 'main',
  project_id: null,
  editable_scope: 'agent:main',
  shared: false,
  shared_with: [],
  disabled: false,
  status: 'available',
  missing: [],
  optional_missing: [],
  warnings: [],
  ...extra,
});
const base = () => [
  entry('bundled', 'teach', {
    origin: 'bundled',
    source_kind: 'bundled',
    owner_id: null,
    editable_scope: null,
  }),
  entry('private', 'deploy', { unconfirmed_shares: ['reviewer'] }),
  entry('shared', 'notes', { shared: true, shared_with: ['reviewer'] }),
  entry('disabled', 'broken', {
    origin: 'global',
    owner_id: null,
    editable_scope: 'global',
    status: 'disabled',
    disabled: true,
    warnings: ['diagnostic-sentinel'],
  }),
];
const grant = (name, packageId, kind, own = kind === 'own') => ({
  name,
  package_id: packageId,
  own,
  grant: kind,
  available: true,
});
const agent = (id, name, allowed, skills) => ({
  id,
  name,
  incarnation: `${id}-stamp`,
  root_project_id: null,
  allowed_skills: allowed,
  excluded_skills: [],
  mode: allowed.includes('*') ? 'all' : 'selected',
  skills,
});
// Main owns deploy and notes (shared with Reviewer, whose selection does not
// allow it); both Agents allow the bundled teach, which Repo does not activate.
const baseAgents = () => [
  agent(
    'main',
    'Main',
    ['*'],
    [
      grant('deploy', 'private', 'own'),
      grant('notes', 'shared', 'own'),
      grant('teach', 'bundled', 'allowed'),
    ],
  ),
  agent(
    'reviewer',
    'Reviewer',
    ['teach'],
    [
      grant('notes', 'shared', 'not_selected'),
      grant('teach', 'bundled', 'allowed'),
    ],
  ),
];
const baseProjects = () => [
  {
    project_id: 'repo',
    name: 'Repo',
    skills_project_disabled: ['lint'],
    skills: [
      {
        name: 'lint',
        package_id: 'proj-lint',
        active: false,
      },
    ],
  },
];
const button = (name, root = document.body) =>
  [...root.querySelectorAll('button')].find(
    (el) => (el.getAttribute('aria-label') || el.textContent.trim()) === name,
  );
const click = (el) => {
  expect(el).toBeTruthy();
  el.click();
  flushSync();
};
const input = (el, value) => {
  el.value = value;
  el.dispatchEvent(new Event('input', { bubbles: true }));
  flushSync();
};
const key = (el, name) => {
  el.dispatchEvent(new KeyboardEvent('keydown', { key: name, bubbles: true }));
  flushSync();
};
const rows = () => [...document.querySelectorAll('[data-skill-id]')];
const choose = (id) => click(document.querySelector(`[data-skill-id="${id}"]`));
const collection = (name) =>
  click(
    [...document.querySelectorAll('.skills-collection')].find(
      (el) => el.querySelector('.skills-collection-name').textContent === name,
    ),
  );
const texts = (selector, root = document) =>
  [...root.querySelectorAll(selector)].map((el) => el.textContent.trim());
const calls = (method) =>
  rpcMock.mock.calls.filter(([name]) => name === method).map(([, p]) => p);
const rightClick = (el) => {
  el.dispatchEvent(
    new MouseEvent('contextmenu', {
      bubbles: true,
      cancelable: true,
      clientX: 40,
      clientY: 40,
    }),
  );
  flushSync();
};
// The open context menu's items in order, a separator as '|', a disabled
// item with its hint.
const menu = () =>
  [...document.querySelector('.context-menu').children].map((el) =>
    el.getAttribute('role') === 'separator'
      ? '|'
      : [el.textContent.trim(), el.disabled ? 'disabled' : '']
          .filter(Boolean)
          .join(' '),
  );
// The package items of the bundled fixture, opened with `openLabel`.
const BUNDLED_PACKAGE_ITEMS = (openLabel) => [
  openLabel,
  'Edit instructions Ships with vBot disabled',
  'Copy name',
  '|',
  'Turn this skill off',
  '|',
  'Delete… Ships with vBot disabled',
];
const pick = (label) =>
  click(
    [...document.querySelectorAll('.context-menu [role="menuitem"]')].find(
      (el) => el.querySelector('.context-menu__label').textContent === label,
    ),
  );
async function settle() {
  // The RPC fakes and Svelte updates complete in the current microtask queue.
  await setImmediate();
  flushSync();
}

let component, inventory, archived, agents, projects, usage;
const onToast = vi.fn();
const refreshState = new SvelteMap();
function notifySkillsChanged() {
  flushSync(() => refreshState.set('token', refreshState.get('token') + 1));
}
const snapshot = () => ({
  skills: inventory,
  archived,
  agents,
  projects,
  stale_shared: [],
  policy_diagnostics: [],
});
function defaultRpc(method, params) {
  if (method === 'skill.inventory') return snapshot();
  if (method === 'skill.activity') return { groups: [], passes: [] };
  if (method === 'skill.usage') return { usage };
  if (method === 'skill.inspect')
    return {
      id: params.id,
      content: `# Instructions\n\ncontent-${params.id}`,
      content_revision: 'inspected-content',
    };
  return {};
}
beforeEach(() => {
  init('en');
  refreshState.set('token', 0);
  document.body.innerHTML = '';
  inventory = base();
  usage = [];
  archived = [];
  agents = baseAgents();
  projects = baseProjects();
  onToast.mockReset();
  rpcMock.mockReset();
  rpcMock.mockImplementation(async (method, params) =>
    defaultRpc(method, params),
  );
});
afterEach(async () => {
  if (component) await unmount(component);
  component = null;
  document.body.innerHTML = '';
});
async function render(props = {}) {
  component = mount(SkillsView, {
    target: document.body,
    props: {
      navigation: createStandaloneNavigation(['all']),
      settings: {},
      ...props,
      onToast,
      get skillsRefreshToken() {
        return refreshState.get('token');
      },
    },
  });
  flushSync();
  await settle();
}
async function openAddMenu() {
  click(button('Add skills'));
  await settle();
  return document.querySelector('[role="menu"]');
}
async function addMenuItem(label) {
  const menu = await openAddMenu();
  click(button(label, menu));
  await settle();
}

describe('Skills manager', () => {
  it('starts on Overview, ranks by distinct recent sessions and opens the exact package', async () => {
    inventory[1].created_by = 'reflection';
    inventory[2].created_by = 'agent';
    inventory[2].name = 'deploy';
    usage = inventory.map(({ id }, index) => ({
      id,
      uses: index === 0 ? 50 : 2,
      uses_30d: [0, 1, 2, 0][index],
      created_30d: index === 1,
      reused: [null, true, false, null][index],
    }));
    const navigation = createStandaloneNavigation();
    await render({ navigation });
    expect(navigation.place).toEqual(['overview']);
    expect(calls('skill.usage')).toEqual([{ include_overview: true }]);
    expect(texts('.skills-overview__stats dd')).toEqual(['4', '2', '1', '0']);
    expect(texts('.skills-overview__skill strong')).toEqual([
      '2 sessions',
      '1 session',
    ]);
    expect(texts('.skills-overview__learning strong')).toEqual(['1 of 2']);
    expect(document.querySelector('.skills-overview__attention')).toBeNull();
    const top = document.querySelector('.skills-overview__skill');
    top.focus();
    click(top);
    await settle();
    expect(navigation.place).toEqual(['overview', 'shared']);
    click(button('Back to Overview'));
    await settle();
    expect(document.activeElement).toBe(top);
    inventory[1].status = 'invalid';
    notifySkillsChanged();
    await settle();
    click(document.querySelector('.skills-overview__attention button'));
    expect(navigation.place).toEqual(['overview', 'private']);
    expect(
      document.querySelectorAll('.skills-overview__attention button'),
    ).toHaveLength(1);
  });

  it('shows cross-Agent pass results, opens the right Session and undoes only the selected pass', async () => {
    const onOpenSession = vi.fn();
    const started_at = '2026-10-01T08:00:00.000000Z';
    const pass = {
      agent_id: 'main',
      pass_id: 'lp_one',
      started_at,
      finished_at: started_at,
      changed: 1,
      outcome: 'failed',
      session_id: 'report',
    };
    let undone = false;
    rpcMock.mockImplementation(async (method, params) => {
      if (method === 'librarian.overview')
        return {
          settings: { enabled: true, interval_days: 7 },
          running: 'reviewer',
          running_session_id: 'current',
          passes: [pass, { ...pass, pass_id: 'lp_two', session_id: null }],
        };
      if (method === 'skill.activity')
        return {
          groups: [],
          passes: [
            { ...pass, pass_id: 'lp_two', can_undo: false },
            { ...pass, undone, can_undo: !undone },
          ],
        };
      if (method === 'librarian.undo') undone = true;
      return defaultRpc(method, params);
    });
    const settings = new SvelteMap();
    await render({
      navigation: createStandaloneNavigation(),
      onOpenSession,
      settings: {
        get librarian() {
          return settings.get('librarian');
        },
      },
    });
    const section = document.querySelector('.skills-overview__librarian');
    flushSync(() => settings.set('librarian', { enabled: false }));
    expect(section.textContent).toContain(t('skills.overview.scheduleOff'));
    expect(
      document.querySelector('.skills-overview__attention').textContent,
    ).toContain('Main');
    const sessions = section.querySelectorAll(
      '.skills-overview__pass .btn-tertiary',
    );
    click(sessions[0]);
    click(sessions[1]);
    expect(onOpenSession.mock.calls).toEqual([
      ['librarian', 'current'],
      ['librarian', 'report'],
    ]);
    click(sessions[2]);
    await settle();
    expect(calls('librarian.undo')).toHaveLength(0);
    click(
      button(
        t('skills.revert.togetherAction'),
        document.querySelector('[role="dialog"]'),
      ),
    );
    await settle();
    expect(calls('librarian.undo')).toEqual([
      { agent_id: 'main', pass_id: 'lp_one' },
    ]);
    expect(section.textContent).toContain(t('skills.overview.undone'));
    expect(
      section.querySelectorAll('.skills-overview__pass .btn-tertiary'),
    ).toHaveLength(2);
  });

  it.each([false, true])(
    'opens the installed package even if an event supersedes its refresh (%s)',
    async (superseded) => {
      let deferInventory = false;
      const pendingReads = [];
      await render();
      collection('Main');
      await addMenuItem('Install skills…');
      input(
        document.querySelector('#skill-install-source'),
        'https://example.test/demo.skill',
      );
      rpcMock.mockImplementation(async (method, params) => {
        if (method === 'skill.install') {
          inventory = [...inventory, entry('installed-private', 'demo')];
          return { operation: 'installed', scope: 'agent:main', name: 'demo' };
        }
        if (method === 'skill.inventory' && deferInventory)
          return new Promise((resolve) => pendingReads.push(resolve));
        if (method === 'skill.inspect')
          return { id: params.id, content: 'installed-instructions-sentinel' };
        return defaultRpc(method, params);
      });
      notifySkillsChanged();
      await settle();
      expect(document.querySelector('#skill-install-source').value).toBe(
        'https://example.test/demo.skill',
      );
      deferInventory = superseded;
      click(button(t('skills.install.action')));
      await settle();
      if (superseded) {
        notifySkillsChanged();
        await settle();
        expect(pendingReads).toHaveLength(2);
        pendingReads[0](snapshot());
        await settle();
        pendingReads[1](snapshot());
      }
      await settle();
      expect(rpcMock).toHaveBeenCalledWith(
        'skill.install',
        expect.objectContaining({
          scope: 'agent:main',
          expected_incarnation: 'main-stamp',
          return_choices: true,
        }),
      );
      expect(document.querySelector('[role="dialog"]')).toBeNull();
      expect(document.querySelector('.skills-content').textContent).toContain(
        'installed-instructions-sentinel',
      );
    },
  );
  it('shows a cached SSH Project Skill until opening it verifies the selected package', async () => {
    const remote = entry('remote', 'audit', {
      project_id: 'repo',
      source_label: 'tools/audit',
      owner_id: null,
      source_kind: 'project',
      editable_scope: null,
      origin: 'project:Repo',
      status: 'last_scanned',
    });
    const second = { ...remote, id: 'second', source_label: 'backup/audit' };
    projects[0].skills = [
      {
        name: 'audit',
        package_id: 'remote',
        next_package_id: 'second',
        active: true,
      },
    ];
    inventory = [remote, second];
    rpcMock.mockImplementation(async (method, params) => {
      if (method === 'skill.inspect')
        inventory = [remote, second].map((row) => ({
          ...row,
          status: 'available',
        }));
      return defaultRpc(method, params);
    });
    await render();
    const row = rows()[0];
    expect(row.textContent).toContain(t('skills.status.lastScanned'));
    expect(row.textContent).toContain(t('skills.summary.lastScanned'));
    expect(calls('skill.inspect')).toEqual([]);
    rightClick(row);
    expect(menu()).toContain(
      t('skills.menu.turnOffCopy', { path: remote.source_label }),
    );
    key(document.querySelector('.context-menu'), 'Escape');
    choose('remote');
    await settle();
    expect(calls('skill.inspect')).toEqual([{ id: 'remote' }]);
    expect(document.querySelector('.skills-page-meta').textContent).toContain(
      t('skills.status.available'),
    );
    expect(texts('.skills-page-note')).toContain(
      t('skills.detail.projectNext', { path: second.source_label }),
    );
  });
  it('opens a package page in place of its collection and returns to the collection as it was left', async () => {
    const styles = document.createElement('style');
    styles.textContent = ['../skills.css', '../../../styles/app.css']
      .map((path) =>
        readStyleSheet(fileURLToPath(new URL(path, import.meta.url))),
      )
      .join('\n');
    document.body.append(styles);
    await render();

    const view = document.querySelector('.skills-view');
    const collectionPage = view.querySelector('.skills-collection-page');
    expect(getComputedStyle(view).display).toBe('flex');
    expect(getComputedStyle(view).flexDirection).toBe('row');
    input(document.querySelector('input[type="search"]'), 'deploy');
    const returns = [
      () => key(document.activeElement, 'Escape'),
      () => click(button('All skills', view.querySelector('.skills-crumbs'))),
      () => collection('All skills'),
      () => click(button('Back to All skills')),
    ];
    for (const leave of returns) {
      choose('private');
      await settle();
      // Navigation and one content column: the package page replaces the
      // collection page, whose filters stay as they were.
      expect(getComputedStyle(collectionPage).display).toBe('none');
      expect(view.querySelector('.skills-main > .skills-page')).not.toBeNull();
      expect(document.activeElement).toBe(view.querySelector('.skills-page'));
      expect(texts('.skills-crumbs__trail li')).toEqual([
        'All skills',
        'deploy',
      ]);
      expect(view.querySelector('.skills-content').textContent).toContain(
        'content-private',
      );
      leave();
      await settle();
      expect(view.querySelector('.skills-page')).toBeNull();
      expect(getComputedStyle(collectionPage).display).not.toBe('none');
      expect(document.querySelector('input[type="search"]').value).toBe(
        'deploy',
      );
      expect(document.activeElement.dataset.skillId).toBe('private');
      expect(document.activeElement.closest('.skills-row').classList).toContain(
        'skills-row--current',
      );
    }

    // Escape that another layer consumed, or typed in a text field, stays.
    choose('private');
    await settle();
    const page = view.querySelector('.skills-page');
    page.addEventListener('keydown', (event) => event.preventDefault(), {
      once: true,
    });
    page.dispatchEvent(
      new KeyboardEvent('keydown', {
        key: 'Escape',
        bubbles: true,
        cancelable: true,
      }),
    );
    flushSync();
    expect(view.querySelector('.skills-page')).not.toBeNull();
  });

  it.each([
    ['ambiguous', 'all', null],
    ['outside the collection', 'global', 'bundled'],
    ['absent from the Agent selection', 'agent:main', 'disabled'],
    ['no longer selected', 'all', 'bundled'],
  ])(
    'drops a legacy package link when %s',
    async (reason, scope, canonical_id) => {
      const id = 'f'.repeat(64);
      let resolve;
      rpcMock.mockImplementation(async (method, params) => {
        if (method === 'skill.inspect' && params.id === id)
          return new Promise((done) => {
            resolve = done;
          });
        return defaultRpc(method, params);
      });
      const navigation = createStandaloneNavigation([scope, id]);
      await render({ navigation });
      const moved = reason === 'no longer selected';
      if (moved) navigation.navigate(['overview']);
      resolve({ id, canonical_id });
      await settle();
      expect(navigation.place).toEqual([moved ? 'overview' : scope]);
      expect(calls('skill.inspect').map((call) => call.id)).toEqual([id]);
    },
  );

  it('shows collection, package and folder pages as its places', async () => {
    const old = 'a'.repeat(64);
    rpcMock.mockImplementation(async (method, params) => {
      if (method === 'skill.inspect' && params.id === old)
        return { id: old, canonical_id: 'bundled', content: 'old content' };
      return defaultRpc(method, params);
    });
    const navigation = createStandaloneNavigation(['all', old]);
    await render({ navigation });
    expect(navigation.place).toEqual(['all', 'bundled']);
    expect(document.querySelector('.skills-content').textContent).toContain(
      'content-bundled',
    );
    expect(calls('skill.set_disabled')).toEqual([]);
    navigation.navigate(['all', 'private']);
    await settle();
    expect(document.querySelector('.skills-content').textContent).toContain(
      'content-private',
    );
    click(button('Back to All skills'));
    await settle();
    expect(navigation.place).toEqual(['all']);
    expect(document.querySelector('.skills-page')).toBeNull();

    collection('Main');
    await settle();
    expect(navigation.place).toEqual(['agent:main']);
    await addMenuItem('Manage skill folders…');
    expect(navigation.place).toEqual(['directories']);

    // A package that no longer exists leaves its collection page shown.
    navigation.navigate(['global', 'gone']);
    await settle();
    expect(navigation.place).toEqual(['global']);
    expect(calls('skill.inspect').map((call) => call.id)).not.toContain('gone');
    expect(document.querySelector('#skills-title').textContent.trim()).toBe(
      'Global',
    );

    // If both the Agent collection and the package vanish, the vanished
    // package must not send us back into the vanished collection.
    navigation.navigate(['agent:main', 'private']);
    await settle();
    agents = [];
    inventory = [];
    notifySkillsChanged();
    await settle();
    expect(navigation.place).toEqual(['overview']);
  });

  it('groups collections into library, Agents and Projects and filters each library source', async () => {
    await render();
    expect(texts('.skills-nav .secondary-list__group')).toEqual([
      'Library',
      'Agents',
      'Projects',
    ]);
    expect(
      [...document.querySelectorAll('.skills-collection')].map((el) => [
        el.querySelector('.skills-collection-name').textContent,
        el.querySelector('.skills-count')?.textContent,
      ]),
    ).toEqual([
      ['Overview', undefined],
      ['All skills', '4'],
      ['Global', '1'],
      ['Bundled', '1'],
      ['Shared skills', '1'],
      ['Archived', '0'],
      ['Main', '3'],
      ['Reviewer', '1'],
      ['Repo', '0'],
    ]);
    collection('Global');
    expect(rows().map((row) => row.dataset.skillId)).toEqual(['disabled']);
    collection('Bundled');
    expect(rows().map((row) => row.dataset.skillId)).toEqual(['bundled']);
    collection('Shared skills');
    expect(rows().map((row) => row.dataset.skillId)).toEqual(['shared']);
    collection('All skills');
    expect(rows()).toHaveLength(4);

    click(button('Skill collections'));
    expect(texts('.dropdown-primitive__group-label')).toEqual([
      'Library',
      'Agents',
      'Projects',
    ]);
    const options = [...document.querySelectorAll('[role="option"]')];
    expect(
      options.map((el) => [
        el.querySelector('.dropdown-primitive__option-label').textContent,
        el
          .querySelector('.dropdown-primitive__option-meta')
          ?.textContent.trim(),
      ]),
    ).toEqual([
      ['Overview', undefined],
      ['All skills', '4'],
      ['Global', '1'],
      ['Bundled', '1'],
      ['Shared skills', '1'],
      ['Archived', '0'],
      ['Main', '3'],
      ['Reviewer', '1'],
      ['Repo', '0'],
    ]);
    click(options[2]);
    expect(rows().map((row) => row.dataset.skillId)).toEqual(['disabled']);

    // A collection's card says what its count counts.
    key(document.body, 'Tab');
    [...document.querySelectorAll('.skills-collection')][6].focus();
    const card = document.getElementById('app-tooltip');
    expect(card.querySelector('.app-tooltip__title').textContent).toBe('Main');
    expect(card.querySelector('.app-tooltip__text').textContent).toBe(
      t('skills.collectionHint.agent'),
    );
  });

  it('lists each package on one line with its source, who gets it and its own controls, and its description only as a tooltip', async () => {
    await render();
    const list = document.querySelector('.skills-list');
    // Explicit user requirement: every row shows its on/off switch, Edit and
    // Delete; a read-only package keeps Edit and Delete disabled.
    const controls = (row) => row.closest('.skills-row');
    expect(
      rows().map((row) => [
        controls(row)
          .querySelector('[role="switch"]')
          .getAttribute('aria-checked'),
        ...[
          ...controls(row).querySelectorAll(
            '.skills-row-actions button:not([role="switch"])',
          ),
        ].map((control) => [
          control.getAttribute('aria-label'),
          control.disabled,
        ]),
      ]),
    ).toEqual([
      ['false', ['Edit broken', false], ['Delete broken', false]],
      ['true', ['Edit deploy', false], ['Delete deploy', false]],
      ['true', ['Edit notes', false], ['Delete notes', false]],
      ['true', ['Edit teach', true], ['Delete teach', true]],
    ]);
    expect(list.querySelectorAll('[role="checkbox"]')).toHaveLength(0);
    expect(
      rows().map((row) => [
        row.dataset.skillId,
        row.querySelector('.skills-row-source').textContent,
        row.querySelector('.skills-row-summary').textContent,
        row.querySelector('button'),
      ]),
    ).toEqual([
      ['disabled', 'Global', 'Turned off', null],
      ['private', 'Private', 'Main only', null],
      ['shared', 'Private', 'Main + 0 shared (1 blocked)', null],
      ['bundled', 'Bundled', '2 of 2 Agents', null],
    ]);
    // Explicit user requirement: no skill list renders descriptions inline.
    expect(list.textContent).not.toContain('Purpose of');
    key(document.body, 'Tab');
    rows()[1].focus();
    // The row's details card: the description leads, then where the package
    // lives and who gets it.
    const card = document.getElementById('app-tooltip');
    expect(card.querySelector('.app-tooltip__title').textContent).toBe(
      'deploy',
    );
    expect(card.querySelector('.app-tooltip__text').textContent).toBe(
      'Purpose of deploy',
    );
    expect(
      [...card.querySelectorAll('dd')].map((value) => value.textContent),
    ).toEqual(['Private skill of Main', 'Main only']);
    expect(
      rpcMock.mock.calls.some(([method]) => method === 'skill.inspect'),
    ).toBe(false);

    // The row's switch turns the package off; its Delete asks first.
    click(controls(rows()[1]).querySelector('[role="switch"]'));
    await settle();
    expect(calls('skill.set_disabled')).toEqual([
      { id: 'private', disabled: true, expected_incarnation: 'main-stamp' },
    ]);
    click(button('Delete deploy', list));
    await settle();
    expect(document.querySelector('[role="dialog"]').textContent).toContain(
      'deploy',
    );
    expect(calls('skill.delete')).toEqual([]);
  });

  it('offers install, create and folder setup from one keyboard-operable add menu', async () => {
    await render();
    const trigger = button('Add skills');
    expect(trigger.closest('.skills-toolbar')).toBeTruthy();
    expect(trigger.getAttribute('aria-haspopup')).toBe('menu');
    const menu = await openAddMenu();
    expect(trigger.getAttribute('aria-expanded')).toBe('true');
    expect(texts('[role="menuitem"]', menu)).toEqual([
      'Install skills…',
      'Create skill…',
      'Manage skill folders…',
    ]);
    expect(document.activeElement.textContent).toBe('Install skills…');
    key(document.activeElement, 'ArrowDown');
    expect(document.activeElement.textContent).toBe('Create skill…');
    key(document.activeElement, 'End');
    expect(document.activeElement.textContent).toBe('Manage skill folders…');
    key(document.activeElement, 'Escape');
    expect(document.querySelector('[role="menu"]')).toBeNull();
    expect(document.activeElement).toBe(trigger);

    collection('Bundled');
    await addMenuItem('Manage skill folders…');
    const directories = document.querySelector('.skills-directories');
    expect(directories.hidden).toBe(false);
    expect(document.querySelector('#skills-title').textContent.trim()).toBe(
      'Skill folders',
    );
    expect(document.activeElement).toBe(
      directories.querySelector('.skills-directory-add input'),
    );
    input(document.activeElement, '/draft/location');
    click(button('← Back'));
    await settle();
    expect(directories.hidden).toBe(true);
    expect(rows().map((row) => row.dataset.skillId)).toEqual(['bundled']);
    expect(document.activeElement).toBe(button('Add skills'));
    await addMenuItem('Manage skill folders…');
    expect(document.activeElement.value).toBe('/draft/location');
  });

  it('limits pages to 50 Skills and searches outside the current page', async () => {
    agents = Array.from({ length: 2 }, (_, i) =>
      agent(`agent-${i}`, `Agent ${i}`, ['*'], []),
    );
    inventory = agents.flatMap((owner, i) =>
      Array.from({ length: 50 }, (_, j) =>
        entry(`id-${i}-${j}`, `skill-${String(i * 50 + j).padStart(3, '0')}`, {
          owner_id: owner.id,
          editable_scope: `agent:${owner.id}`,
        }),
      ),
    );
    await render();
    expect(rows()).toHaveLength(50);
    expect(rows().at(-1).dataset.skillId).toBe('id-0-49');
    click(button('Next page'));
    expect(rows()).toHaveLength(50);
    expect(rows()[0].dataset.skillId).toBe('id-1-0');
    expect(rows().at(-1).dataset.skillId).toBe('id-1-49');
    expect(button('Next page').disabled).toBe(true);
    input(document.querySelector('input[type="search"]'), 'skill-000');
    expect(rows().map((row) => row.dataset.skillId)).toEqual(['id-0-0']);
  });
  it('opens the exact duplicate-name package and rejects late detail responses', async () => {
    inventory = [
      entry('first', 'duplicate'),
      entry('second', 'duplicate', {
        origin: 'project:Second',
        owner_id: null,
        project_id: 'second',
        editable_scope: null,
      }),
    ];
    let finish;
    rpcMock.mockImplementation(async (method, params) => {
      if (method === 'skill.inspect' && params.id === 'first')
        return new Promise((resolve) => {
          finish = resolve;
        });
      if (method === 'skill.inspect')
        return { id: params.id, content: 'second-sentinel' };
      return defaultRpc(method, params);
    });
    await render();
    choose('first');
    await settle();
    choose('second');
    await settle();
    finish({ id: 'first', content: 'stale-sentinel' });
    await settle();
    expect(document.querySelector('.skills-content').textContent).toContain(
      'second-sentinel',
    );
    expect(document.querySelector('.skills-content').textContent).not.toContain(
      'stale-sentinel',
    );
    expect(button('Edit instructions').disabled).toBe(true);
    expect(rpcMock).toHaveBeenCalledWith('skill.inspect', { id: 'second' });
    expect(document.querySelector('.skills-page-note').textContent).toBe(
      'Also exists as Main’s private copy.',
    );
  });
  it.each([false, true])(
    'saves a shared original in its owner scope and preserves newer edits (%s)',
    async (editWhileSaving) => {
      let finishSave;
      rpcMock.mockImplementation((method, params) =>
        method === 'skill.update'
          ? new Promise((resolve) => (finishSave = resolve))
          : Promise.resolve(defaultRpc(method, params)),
      );
      await render();
      choose('shared');
      await settle();
      expect(calls('skill.inspect')).toEqual([
        { id: 'shared', expected_incarnation: 'main-stamp' },
      ]);
      click(button('Edit instructions'));
      const dialog = document.querySelector('[role="dialog"]');
      const textarea = dialog.querySelector('textarea');
      input(textarea, 'updated-content-sentinel');
      // A fresh inventory under a reused Agent id cannot rebind this draft.
      agents = [{ ...agents[0], incarnation: 'replacement' }, agents[1]];
      notifySkillsChanged();
      await settle();
      expect(calls('skill.inspect').at(-1)).toEqual({
        id: 'shared',
        expected_incarnation: 'replacement',
      });
      click(button('Save', dialog));
      expect(calls('skill.update')).toEqual([
        {
          scope: 'agent:main',
          expected_incarnation: 'main-stamp',
          name: 'notes',
          content: 'updated-content-sentinel',
          expected_content_revision: 'inspected-content',
        },
      ]);
      if (editWhileSaving) {
        textarea.focus();
        input(textarea, 'newer-content-sentinel');
      }
      finishSave({ content_revision: 'saved-content' });
      await settle();
      if (editWhileSaving) {
        expect(document.querySelector('[role="dialog"]')).toBe(dialog);
        expect(dialog.querySelector('textarea')).toBe(textarea);
        expect(textarea.value).toBe('newer-content-sentinel');
        expect(document.activeElement).toBe(textarea);
        expect(button('Save', dialog).disabled).toBe(false);
        expect(calls('skill.update')).toHaveLength(1);
        click(button('Save', dialog));
        expect(calls('skill.update').at(-1)).toEqual({
          scope: 'agent:main',
          expected_incarnation: 'main-stamp',
          name: 'notes',
          content: 'newer-content-sentinel',
          expected_content_revision: 'saved-content',
        });
        finishSave({});
        await settle();
      }
      expect(document.querySelector('[role="dialog"]')).toBeNull();
    },
  );
  it('creates in the selected Agent scope, freezes pending inputs and retains failed drafts', async () => {
    let finishCreate;
    let failCreate;
    rpcMock.mockImplementation((method, params) =>
      method === 'skill.create'
        ? new Promise((resolve, reject) => {
            finishCreate = resolve;
            failCreate = reject;
          })
        : Promise.resolve(defaultRpc(method, params)),
    );
    await render();
    collection('Main');
    await addMenuItem('Create skill…');
    const dialog = document.querySelector('[role="dialog"]');
    input(dialog.querySelector('#new-skill-name'), 'new-sentinel');
    input(dialog.querySelector('#new-skill-description'), 'Use for: reports');
    input(dialog.querySelector('#new-skill-content'), 'draft-sentinel');
    const callsBefore = calls('skill.inventory').length;
    notifySkillsChanged();
    await settle();
    expect(calls('skill.inventory')).toHaveLength(callsBefore + 1);
    expect(dialog.querySelector('textarea').value).toBe('draft-sentinel');
    click(button('Create skill', dialog));
    const fields = [
      dialog.querySelector('#create-scope'),
      dialog.querySelector('#new-skill-name'),
      dialog.querySelector('#new-skill-description'),
      dialog.querySelector('#new-skill-content'),
    ];
    expect(fields.map((field) => field.disabled)).toEqual([
      true,
      true,
      true,
      true,
    ]);
    failCreate(new Error('create-failed-sentinel'));
    await settle();
    expect(document.querySelector('[role="dialog"]')).toBe(dialog);
    expect(fields.map((field) => field.disabled)).toEqual([
      false,
      false,
      false,
      false,
    ]);
    expect(fields.slice(1).map((field) => field.value)).toEqual([
      'new-sentinel',
      'Use for: reports',
      'draft-sentinel',
    ]);
    agents = [{ ...agents[0], incarnation: 'replacement' }, agents[1]];
    notifySkillsChanged();
    await settle();
    expect(button('Create skill', dialog).disabled).toBe(true);
    click(fields[0]);
    await settle();
    click(document.querySelectorAll('[role="option"]')[1]);
    await settle();
    click(button('Create skill', dialog));
    finishCreate({});
    await settle();
    expect(rpcMock).toHaveBeenCalledWith('skill.create', {
      scope: 'agent:main',
      expected_incarnation: 'replacement',
      name: 'new-sentinel',
      content:
        '---\nname: "new-sentinel"\ndescription: "Use for: reports"\n---\n\ndraft-sentinel',
    });
    expect(calls('skill.create')).toHaveLength(2);
    expect(calls('skill.create')[0].expected_incarnation).toBe('main-stamp');
    expect(document.querySelector('[role="dialog"]')).toBeNull();
  });

  it('saves an Agent skill selection immediately from its collection', async () => {
    await render();
    collection('Main');
    expect(document.querySelector('.skills-list')).toBeNull();
    expect(texts('.s-check-group__title')).toEqual(['Own skills', 'Bundled']);
    // Rows are single-line; descriptions only appear in the tooltip.
    expect(
      document.querySelector('.skills-selection').textContent,
    ).not.toContain('Purpose of');
    // Own Skills turn off through the exclusions, like any other Skill.
    click(button('Toggle skill deploy'));
    await settle();
    click(button('Toggle skill teach'));
    await settle();
    expect(calls('agent.update')).toEqual([
      {
        id: 'main',
        expected_incarnation: 'main-stamp',
        excluded_skills: ['deploy'],
      },
      {
        id: 'main',
        expected_incarnation: 'main-stamp',
        excluded_skills: ['teach'],
      },
    ]);

    collection('Reviewer');
    expect(
      document
        .querySelector('.skills-selection__auto [role="switch"]')
        .getAttribute('aria-checked'),
    ).toBe('false');
    click(document.querySelector('.skills-selection__auto [role="switch"]'));
    await settle();
    // Turning on auto-add keeps the unticked shared Skill off.
    expect(calls('agent.update').at(-1)).toEqual({
      id: 'reviewer',
      expected_incarnation: 'reviewer-stamp',
      allowed_skills: ['*'],
      excluded_skills: ['notes'],
    });

    click(document.querySelector('[data-item-key="teach"]'));
    await settle();
    expect(rpcMock).toHaveBeenCalledWith('skill.inspect', { id: 'bundled' });
    expect(document.querySelector('#skill-page-title').textContent.trim()).toBe(
      'teach',
    );
    expect(texts('.skills-crumbs__trail li')).toEqual(['Reviewer', 'teach']);
    click(button('Back to Reviewer'));
    await settle();
    // Unknown saved names do not count as active, but can still be removed
    // when there are no available Skills left.
    agents = [agent('reviewer', 'Reviewer', ['gone'], [])];
    inventory = [];
    notifySkillsChanged();
    await settle();
    click(button('Toggle skill gone'));
    await settle();
    expect(calls('agent.update').at(-1)).toEqual({
      id: 'reviewer',
      expected_incarnation: 'reviewer-stamp',
      allowed_skills: [],
    });
  });

  it('switches Project copies by id and changes Project selection only by name', async () => {
    const copy = (id, path) =>
      entry(id, 'lint', {
        origin: 'project:Repo',
        project_id: 'repo',
        source_kind: 'project',
        source_label: path,
        owner_id: null,
        editable_scope: null,
      });
    const first = '.agents/skills/lint-one';
    const next = 'shared/other_lint';
    const last = 'extra/lint';
    inventory = [copy('a', last), copy('b', first), copy('c', next)];
    function projectWith(winner, active = true) {
      return {
        project_id: 'repo',
        name: 'Repo',
        skills_project_disabled: active ? ['missing'] : ['missing', 'lint'],
        skills: [
          { name: 'lint', package_id: winner, next_package_id: 'c', active },
        ],
      };
    }
    projects = [projectWith('b')];
    await render();
    expect(texts('.skills-row-source')).toEqual([last, first, next]);
    const toggle = (id) =>
      document
        .querySelector(`[data-skill-id="${id}"]`)
        .closest('.skills-row')
        .querySelector('[role="switch"]');
    expect(toggle('b').getAttribute('aria-label')).toContain(first);
    expect(toggle('c').getAttribute('aria-label')).toContain(next);
    expect(texts('.skills-row-summary')[2]).toBe(
      t('skills.summary.projectNext', { name: 'Repo' }),
    );
    choose('b');
    await settle();
    expect(document.querySelector('.skills-page-source').textContent).toContain(
      first,
    );
    expect(texts('.skills-page-note')).toContain(
      t('skills.detail.projectNext', { path: next }),
    );

    // The inventory order is unrelated to precedence. A refresh reports
    // which folder actually won, even if sources changed during the write.
    inventory = [
      inventory[0],
      { ...inventory[1], disabled: true, status: 'disabled' },
      inventory[2],
    ];
    projects = [projectWith('a')];
    click(button(t('skills.detail.turnOffCopy')));
    await settle();
    expect(calls('skill.set_disabled')).toEqual([{ id: 'b', disabled: true }]);
    expect(onToast).toHaveBeenLastCalledWith(
      expect.objectContaining({
        title: expect.stringContaining(last),
      }),
    );
    click(button('Back to All skills'));
    await settle();
    expect(
      ['a', 'b', 'c'].map((id) => toggle(id).getAttribute('aria-checked')),
    ).toEqual(['true', 'false', 'true']);

    // Turning a package back on cannot release a saved Project exclusion.
    projects = [projectWith('a', false)];
    notifySkillsChanged();
    await settle();
    expect(texts('.skills-row-summary')).toEqual(
      Array(3).fill(t('skills.summary.projectExcluded', { name: 'Repo' })),
    );
    inventory = [inventory[0], copy('b', first), inventory[2]];
    click(toggle('b'));
    await settle();
    expect(calls('skill.set_disabled').at(-1)).toEqual({
      id: 'b',
      disabled: false,
    });
    expect(calls('project.set')).toEqual([]);
    expect(onToast).toHaveBeenLastCalledWith(
      expect.objectContaining({
        title: expect.stringContaining(
          t('skills.projectExcludedToast', { name: 'lint' }),
        ),
      }),
    );
    collection('Repo');
    expect(button('Toggle skill lint').getAttribute('aria-checked')).toBe(
      'false',
    );
    click(button('Toggle skill lint'));
    await settle();
    expect(calls('project.set')).toEqual([
      { project_id: 'repo', skills_project_disabled: ['missing'] },
    ]);
  });

  it('offers library, Agent and Project row actions in context menus', async () => {
    const writeText = vi.fn(async () => {});
    Object.defineProperty(navigator, 'clipboard', {
      value: { writeText },
      configurable: true,
    });
    inventory.push(
      entry('proj-lint', 'lint', {
        origin: 'project:Repo',
        source_kind: 'project',
        owner_id: null,
        project_id: 'repo',
        editable_scope: null,
      }),
    );
    agents[1].root_project_id = 'repo';
    agents[1].skills[1] = grant('teach', 'bundled', 'project');
    await render();

    rightClick(document.querySelector('[data-skill-id="shared"]'));
    expect(
      document.querySelector('.context-menu').getAttribute('aria-label'),
    ).toBe('Actions for notes');
    expect(menu()).toEqual([
      'Open',
      'Edit instructions',
      'Copy name',
      '|',
      'Turn this skill off',
      '|',
      'Delete…',
    ]);
    pick('Copy name');
    await settle();
    expect(writeText).toHaveBeenCalledWith('notes');
    expect(onToast).toHaveBeenCalledWith({
      title: 'Copied notes',
      variant: 'success',
    });
    // The keyboard opens the same menu; a read-only package keeps Edit and
    // Delete disabled with the reason, and a package that is off offers Turn
    // on again.
    key(document.querySelector('[data-skill-id="bundled"]'), 'ContextMenu');
    expect(menu()).toEqual(BUNDLED_PACKAGE_ITEMS('Open'));
    key(document.querySelector('.context-menu'), 'Escape');
    key(document.querySelector('[data-skill-id="disabled"]'), 'ContextMenu');
    expect(menu()).toContain('Turn this skill on');
    pick('Turn this skill on');
    await settle();
    expect(calls('skill.set_disabled')).toEqual([
      { id: 'disabled', disabled: false },
    ]);
    // Edit opens the package page, then its editor with the loaded content.
    rightClick(document.querySelector('[data-skill-id="shared"]'));
    pick('Edit instructions');
    await settle();
    expect(document.querySelector('#skill-page-title').textContent.trim()).toBe(
      'notes',
    );
    expect(document.querySelector('[role="dialog"] textarea').value).toContain(
      'content-shared',
    );
    click(button('Cancel', document.querySelector('[role="dialog"]')));
    click(button('Back to All skills'));
    await settle();

    // An Agent row turns the Skill on or off for that Agent and offers the
    // package items, also through its "⋯" button. A Project grant stays
    // fixed and says where it is managed.
    collection('Main');
    rightClick(
      document
        .querySelector('[data-item-key="deploy"]')
        .closest('.s-check-item'),
    );
    expect(menu()).toEqual([
      'Turn off for Main',
      'Open skill',
      'Edit instructions',
      'Copy name',
      '|',
      'Turn this skill off',
      '|',
      'Delete…',
    ]);
    pick('Turn off for Main');
    await settle();
    expect(calls('agent.update')).toEqual([
      {
        id: 'main',
        expected_incarnation: 'main-stamp',
        excluded_skills: ['deploy'],
      },
    ]);
    expect(button('Actions for teach')).toBeDefined();
    click(button('Actions for deploy'));
    pick('Delete…');
    click(button('Delete', document.querySelector('[role="dialog"]')));
    await settle();
    expect(calls('skill.delete')).toEqual([
      {
        scope: 'agent:main',
        name: 'deploy',
        expected_incarnation: 'main-stamp',
      },
    ]);
    rightClick(
      document
        .querySelector('[data-item-key="teach"]')
        .closest('.s-check-item'),
    );
    expect(menu()).toEqual([
      'Turn off for Main',
      ...BUNDLED_PACKAGE_ITEMS('Open skill'),
    ]);
    agents = [{ ...agents[0], incarnation: 'replacement' }, agents[1]];
    notifySkillsChanged();
    await settle();
    pick('Turn off for Main');
    await settle();
    expect(calls('agent.update')).toHaveLength(1);
    collection('Reviewer');
    key(document.querySelector('[data-item-key="teach"]'), 'ContextMenu');
    expect(menu()[0]).toBe(
      'Turn off for Reviewer Managed in project Repo disabled',
    );
    key(document.querySelector('.context-menu'), 'Escape');
    // Shared with Reviewer, notes is still Main's package, which Edit and
    // Delete act on from here too.
    rightClick(
      document
        .querySelector('[data-item-key="notes"]')
        .closest('.s-check-item'),
    );
    expect(menu()).toContain('Delete…');
    key(document.querySelector('.context-menu'), 'Escape');

    collection('Repo');
    rightClick(
      document.querySelector('[data-item-key="lint"]').closest('.s-check-item'),
    );
    expect(menu()[0]).toBe('Activate in Repo');
    projects = [{ ...projects[0], skills_project_disabled: ['lint', 'other'] }];
    notifySkillsChanged();
    await settle();
    pick('Activate in Repo');
    await settle();
    expect(calls('project.set')).toEqual([
      { project_id: 'repo', skills_project_disabled: ['other'] },
    ]);
  });

  it('changes Agent and Project access from the Skill detail', async () => {
    inventory.push(
      entry('proj-lint', 'lint', {
        origin: 'project:Repo',
        source_kind: 'project',
        owner_id: null,
        project_id: 'repo',
        editable_scope: null,
      }),
    );
    await render();
    choose('bundled');
    await settle();
    let access = document.querySelector('.skills-access');
    expect(button('Allow for Main', access).getAttribute('aria-checked')).toBe(
      'true',
    );
    // Bundled Skills have no Project activation rows.
    expect(button('Active in project Repo', access)).toBeUndefined();
    click(button('Allow for Main', access));
    await settle();
    expect(calls('agent.update')).toEqual([
      {
        id: 'main',
        expected_incarnation: 'main-stamp',
        excluded_skills: ['teach'],
      },
    ]);
    click(button('Back to All skills'));
    await settle();
    choose('proj-lint');
    await settle();
    access = document.querySelector('.skills-access');
    click(button('Active in project Repo', access));
    await settle();
    expect(calls('project.set')).toEqual([
      { project_id: 'repo', skills_project_disabled: [] },
    ]);
  });

  it('shares a private Skill through its Agent rows and allows a blocked receiver', async () => {
    await render();
    choose('shared');
    await settle();
    let access = document.querySelector('.skills-access');
    const owner = button('Allow for Main', access);
    expect(owner.querySelector('.s-check-row__state').textContent).toBe(
      'Owner',
    );
    click(owner);
    await settle();
    const share = button('Share with Reviewer', access);
    expect(share.getAttribute('aria-checked')).toBe('true');
    expect(share.textContent).toContain(
      'Blocked by this Agent’s skill selection',
    );
    click(button('Allow notes for Reviewer', access));
    await settle();
    expect(calls('agent.update')).toEqual([
      {
        id: 'main',
        expected_incarnation: 'main-stamp',
        excluded_skills: ['notes'],
      },
      {
        id: 'reviewer',
        expected_incarnation: 'reviewer-stamp',
        allowed_skills: ['teach', 'notes'],
      },
    ]);
    click(button('Share with Reviewer', access));
    await settle();
    choose('private');
    await settle();
    access = document.querySelector('.skills-access');
    const pending = button('Share with Reviewer', access);
    expect(pending.getAttribute('aria-checked')).toBe('false');
    expect(pending.querySelector('.s-check-row__state')).not.toBeNull();
    click(button('Share with Reviewer', access));
    await settle();
    expect(calls('skill.share')).toEqual([
      {
        agent_id: 'main',
        name: 'notes',
        shared: false,
        receivers: [],
        expected_incarnations: {
          main: 'main-stamp',
          reviewer: 'reviewer-stamp',
        },
      },
      {
        agent_id: 'main',
        name: 'deploy',
        shared: true,
        receivers: ['reviewer'],
        expected_incarnations: {
          main: 'main-stamp',
          reviewer: 'reviewer-stamp',
        },
      },
    ]);
  });

  it('turns a Skill off and back on from its page header', async () => {
    await render();
    choose('private');
    await settle();
    rpcMock.mockRejectedValueOnce(new Error('mutation-sentinel'));
    click(button('Turn this skill off'));
    await settle();
    expect(onToast).toHaveBeenCalledWith({
      title: `${t('skills.toggleError')} mutation-sentinel`,
      variant: 'error',
    });
    let finish;
    rpcMock.mockImplementation(async (method, params) => {
      if (method === 'skill.set_disabled')
        return new Promise((resolve) => {
          finish = resolve;
        });
      return defaultRpc(method, params);
    });
    click(button('Turn this skill off'));
    expect(button('Turn this skill off').disabled).toBe(true);
    finish({});
    await settle();
    expect(calls('skill.set_disabled')).toEqual([
      { id: 'private', disabled: true, expected_incarnation: 'main-stamp' },
      { id: 'private', disabled: true, expected_incarnation: 'main-stamp' },
    ]);

    click(button('Back to All skills'));
    await settle();
    choose('disabled');
    await settle();
    const detail = document.querySelector('.skills-page');
    expect(button('Turn this skill off', detail)).toBeUndefined();
    expect(
      [...detail.querySelectorAll('.skills-access [role="checkbox"]')].every(
        (box) => box.disabled,
      ),
    ).toBe(true);
    click(button('Turn on', detail));
    await settle();
    expect(calls('skill.set_disabled').at(-1)).toEqual({
      id: 'disabled',
      disabled: false,
    });
  });
  it('refreshes the list immediately after connecting a Skill folder', async () => {
    await render();
    await addMenuItem('Manage skill folders…');
    rpcMock.mockImplementation(async (method, params) => {
      if (method === 'settings.update') {
        inventory = [
          ...inventory,
          entry('folder-sentinel', 'folder-skill', {
            origin: 'global',
            owner_id: null,
            editable_scope: null,
          }),
        ];
        return { skills: { directories: params.skills.directories } };
      }
      return defaultRpc(method, params);
    });
    input(
      document.querySelector('.skills-directory-add input'),
      '/skills/folder-sentinel',
    );
    click(button('Add directory'));
    click(button('Save'));
    await settle();
    expect(rpcMock).toHaveBeenCalledWith('settings.update', {
      skills: { directories: ['/skills/folder-sentinel'] },
      base: { skills: { directories: [] } },
    });
    collection('All skills');
    expect(rows().map((row) => row.dataset.skillId)).toContain(
      'folder-sentinel',
    );
  });
  it('confirms deletion into the archive from the page header', async () => {
    await render();
    choose('shared');
    await settle();
    click(button('Delete notes', document.querySelector('.skills-page')));
    const dialog = document.querySelector('[role="dialog"]');
    expect(dialog.textContent).toContain('It moves to Archived');
    expect(calls('skill.delete')).toEqual([]);
    agents = [{ ...agents[0], incarnation: 'replacement' }, agents[1]];
    notifySkillsChanged();
    await settle();
    click(button('Delete', dialog));
    await settle();
    expect(calls('skill.delete')).toEqual([
      {
        scope: 'agent:main',
        name: 'notes',
        expected_incarnation: 'main-stamp',
      },
    ]);
  });
  it('shows who created a Skill, its last change and use, and pins it from its page', async () => {
    inventory[1] = entry('private', 'deploy', {
      created_by: 'reflection',
      changed_by: 'human',
      changed_at: '2026-09-30T08:00:00.000000Z',
      pinned: false,
    });
    usage = [
      {
        id: 'private',
        uses: 3,
        last_used_at: '2026-10-01T08:00:00.000000Z',
      },
      { id: 'bundled', uses: 0, last_used_at: null },
    ];
    rpcMock.mockImplementation(async (method, params) => {
      if (method === 'skill.set_pinned')
        inventory = inventory.map((item) =>
          item.name === params.name ? { ...item, pinned: params.pinned } : item,
        );
      return defaultRpc(method, params);
    });
    await render();
    choose('private');
    await settle();
    const detail = document.querySelector('.skills-page');
    const facts = () =>
      Object.fromEntries(
        [...detail.querySelectorAll('.skills-page-fact')].map((el) => [
          el.dataset.fact,
          el.querySelector('dd').textContent,
        ]),
      );
    expect(facts().created).toBe('A background Reflection');
    expect(facts().changed).toContain('You');
    expect(facts().used).toContain('3 sessions');
    expect(button('Pin deploy', detail).getAttribute('aria-pressed')).toBe(
      'false',
    );
    expect(texts('.skills-page-meta .badge', detail)).toEqual([]);

    click(button('Pin deploy', detail));
    await settle();
    expect(calls('skill.set_pinned')).toEqual([
      {
        scope: 'agent:main',
        name: 'deploy',
        pinned: true,
        expected_incarnation: 'main-stamp',
      },
    ]);
    expect(button('Pin deploy', detail).getAttribute('aria-pressed')).toBe(
      'true',
    );
    expect(texts('.skills-page-meta .badge', detail)).toEqual(['Pinned']);

    // A read-only package has no pin and no authoring facts.
    click(button('Back to All skills'));
    await settle();
    choose('bundled');
    await settle();
    expect(button('Pin teach')).toBeUndefined();
    expect(document.querySelector('[data-fact="created"]')).toBeNull();
    expect(document.querySelector('[data-fact="used"]').textContent).toContain(
      t('skills.facts.neverUsed'),
    );
  });

  it('lists an editable Skill history and reverts a revision together with the later one it needs', async () => {
    const revision = (id, kind, actor, files = []) => ({
      id,
      at: `2026-09-${27 + id}T08:00:00.000000Z`,
      skill: 'deploy',
      kind,
      actor,
      files,
    });
    const revisions = [
      revision(3, 'change', 'reflection', [
        { path: 'SKILL.md', change: 'updated' },
      ]),
      revision(2, 'change', 'extension', [
        { path: 'SKILL.md', change: 'updated' },
        { path: 'notes.md', change: 'created' },
      ]),
      revision(1, 'baseline', 'external'),
    ];
    let interrupted = false;
    rpcMock.mockImplementation(async (method, params) => {
      if (method === 'skill.history') return { scope: params.scope, revisions };
      if (method === 'skill.revert' && params.revisions.length === 1)
        throw Object.assign(new Error('conflict-sentinel'), {
          code: 'domain_error',
          details: { data: { revision: 2, later: 3, skill: 'deploy' } },
        });
      if (method === 'skill.revert') {
        if (!interrupted) {
          interrupted = true;
          throw Object.assign(new Error('History temporarily unavailable'), {
            code: 'skill_revert_pending',
            details: { data: { revisions: [3, 2] } },
          });
        }
        return { scope: params.scope };
      }
      return defaultRpc(method, params);
    });
    const tab = (label) =>
      [...document.querySelectorAll('[role="tab"]')].find(
        (el) => el.textContent.trim() === label,
      );
    await render();
    // Only an editable package has a history.
    choose('bundled');
    await settle();
    expect(tab('History')).toBeUndefined();
    click(button('Back to All skills'));
    await settle();
    choose('private');
    await settle();
    click(tab('History'));
    await settle();
    expect(calls('skill.history')).toEqual([
      { scope: 'agent:main', name: 'deploy', limit: 50 },
    ]);
    const items = [...document.querySelectorAll('.skills-history__item')];
    expect(texts('.skills-history__what')).toEqual([
      'Changed',
      'Changed',
      'Recorded as found',
    ]);
    expect(texts('.skills-history__meta', items[0])[0]).toContain(
      'A background Reflection',
    );
    expect(texts('.skills-history__meta', items[1])[0]).toContain(
      'An Extension',
    );
    expect(texts('.skills-history__files li', items[1])).toEqual([
      'Changed SKILL.md',
      'Added notes.md',
    ]);
    // A baseline only records the package as found.
    expect(button('Revert revision 1')).toBeUndefined();

    click(button('Revert revision 2'));
    let dialog = document.querySelector('[role="dialog"]');
    expect(dialog.textContent).toContain(
      t('skills.revert.confirm', { revision: 2, name: 'deploy' }),
    );
    click(button('Revert', dialog));
    await settle();
    // The server names the later revision; the dialog offers both together.
    dialog = document.querySelector('[role="dialog"]');
    expect(dialog.textContent).toContain(
      t('skills.revert.together', {
        later: 3,
        name: 'deploy',
        revisions: '2, 3',
      }),
    );
    const historyReads = calls('skill.history').length;
    click(button('Revert together', dialog));
    await settle();
    dialog = document.querySelector('[role="dialog"]');
    expect(dialog.textContent).toContain(
      t('skills.revert.pendingTitle', { revisions: '2, 3' }),
    );
    expect(onToast).toHaveBeenCalledWith({
      title: 'History temporarily unavailable',
      variant: 'error',
    });
    click(button('Revert together', dialog));
    await settle();
    expect(calls('skill.revert')).toEqual([
      {
        scope: 'agent:main',
        expected_incarnation: 'main-stamp',
        revisions: [2],
      },
      {
        scope: 'agent:main',
        expected_incarnation: 'main-stamp',
        revisions: [2, 3],
      },
      {
        scope: 'agent:main',
        expected_incarnation: 'main-stamp',
        revisions: [2, 3],
      },
    ]);
    expect(onToast).toHaveBeenCalledWith({
      title: 'Revisions 2, 3 reverted.',
      variant: 'success',
    });
    // The inventory reload after the revert reloads the history.
    expect(calls('skill.history').length).toBeGreaterThan(historyReads);
  });

  it('shows an Agent’s last Librarian pass, links its changes and Session, reverts them together, starts a pass and names why another Agent gets none', async () => {
    inventory.push(
      entry('foreign-deploy', 'deploy', {
        owner_id: 'reviewer',
        editable_scope: 'agent:reviewer',
        shared: true,
        shared_with: ['main'],
      }),
    );
    const change = (id, skill, kind, extra = {}) => ({
      id,
      at: `2026-09-30T10:0${id - 6}:00.000000Z`,
      skill,
      kind,
      actor: 'librarian',
      files: [],
      ...extra,
    });
    archived = [
      {
        scope: 'agent:main',
        archive_id: 'old-deploy_01',
        name: 'old-deploy',
        archived_at: '2026-09-30T10:03:00.000000Z',
        reason: 'absorbed',
        absorbed_into: 'deploy',
        archived_by: 'librarian',
        description: 'Purpose of old-deploy',
      },
    ];
    const mainStatus = {
      agent_id: 'main',
      settings: {
        enabled: true,
        interval_days: 7,
        archive_after_days: 90,
        consolidate: true,
      },
      available: true,
      unscheduled_reason: null,
      running: false,
      running_since: null,
      last_pass: {
        started_at: '2026-09-30T10:00:00.000000Z',
        finished_at: '2026-09-30T10:04:00.000000Z',
        trigger: 'schedule',
        archived: 1,
        candidates: 3,
        consolidation: 'ran',
        session_id: 'lib-1',
        run_id: 'r-9',
        created: 0,
        changed: 1,
        merged: 1,
      },
      next_due_at: '2999-10-07T10:04:00.000000Z',
      changes: [
        change(9, 'old-deploy', 'archive', {
          reason: 'absorbed',
          absorbed_into: 'deploy',
          followed: [
            { kind: 'shared', id: 'coder', name: 'Coder' },
            { kind: 'automation', id: 'job-2', name: 'Morning' },
            { kind: 'cron', id: 'job-1', name: 'Nightly' },
          ],
        }),
        change(8, 'deploy', 'change'),
        change(8, 'deploy', 'change', { skill_owner_id: 'reviewer' }),
        change(7, 'stale', 'archive', { reason: 'inactive' }),
      ],
    };
    let otherStatus = {};
    let undoConflict = true;
    rpcMock.mockImplementation(async (method, params) => {
      if (method === 'librarian.status' && params.agent_id === 'main')
        return mainStatus;
      if (method === 'librarian.status')
        return {
          ...mainStatus,
          agent_id: params.agent_id,
          last_pass: null,
          ...otherStatus,
        };
      if (method === 'librarian.run' && params.agent_id === 'main')
        return {
          ...mainStatus,
          running: true,
          running_since: '2026-10-01T09:00:00.000000Z',
          running_session_id: 'lib-2',
          last_pass: {
            ...mainStatus.last_pass,
            outcome: 'interrupted',
            history_incomplete: true,
          },
          changes: [],
        };
      if (method === 'librarian.run')
        throw Object.assign(new Error('busy-sentinel'), {
          code: 'agent_busy',
        });
      if (method === 'librarian.undo') {
        if (undoConflict)
          throw Object.assign(new Error('Nothing was undone.'), {
            code: 'learning_undo_conflict',
            details: {
              data: {
                store: 'skill',
                skill: 'deploy',
                skill_owner_id: 'reviewer',
                later: { revision: 9, actor: 'human' },
              },
            },
          });
        return mainStatus;
      }
      if (method === 'skill.history') return { revisions: [] };
      return defaultRpc(method, params);
    });
    const section = () => document.querySelector('.skills-librarian');
    const facts = () =>
      [...section().querySelectorAll('.skills-page-fact')].map((fact) => [
        fact.querySelector('dt').textContent.trim(),
        fact.querySelector('dd').textContent.trim(),
      ]);
    const onOpenSession = vi.fn();
    await render({ onOpenSession });
    collection('Main');
    await settle();
    expect(calls('librarian.status')).toContainEqual({ agent_id: 'main' });
    expect(facts()).toEqual([
      ['Schedule', 'Every 7 days while the Agent is idle'],
      ['Next pass', expect.stringContaining('2999')],
      ['Last pass', expect.stringContaining('(scheduled)')],
      ['Retired as unused', '1'],
      ['Merging', '1 merged away, 1 changed, 0 created'],
      ['Session', 'Open session'],
    ]);
    // The merge ran in a Session of the Librarian, which Chat opens.
    click(button('Open session', section()));
    expect(onOpenSession).toHaveBeenCalledWith('librarian', 'lib-1');
    expect(texts('.skills-librarian .skills-history__what')).toEqual([
      'Merged into deploy · Planned moves: share with Coder, automation “Morning”, cron job “Nightly”. Individual moves can fail.',
      'Changed',
      'Changed',
      'Retired as unused',
    ]);
    // A purged Skill has neither a page nor an archive entry to link to.
    expect(
      section().querySelector('span.skills-librarian__skill').textContent,
    ).toBe('stale');

    click(button('Revert together', section()));
    let dialog = document.querySelector('[role="dialog"]');
    expect(dialog.textContent).toContain(t('skills.revert.pass'));
    click(button('Revert together', dialog));
    await settle();
    expect(onToast).toHaveBeenCalledWith({
      title: expect.stringContaining('deploy (reviewer)'),
      variant: 'error',
    });
    // A pass conflict is never expanded into later edits outside that pass.
    expect(document.querySelector('[role="dialog"]')).toBeNull();
    expect(calls('skill.revert')).toEqual([]);
    undoConflict = false;
    click(button('Revert together', section()));
    dialog = document.querySelector('[role="dialog"]');
    click(button('Revert together', dialog));
    await settle();
    expect(calls('librarian.undo')).toEqual([
      { agent_id: 'main', started_at: mainStatus.last_pass.started_at },
      { agent_id: 'main', started_at: mainStatus.last_pass.started_at },
    ]);
    expect(onToast).toHaveBeenCalledWith({
      title: t('skills.revert.passDone'),
      variant: 'success',
    });

    click(button('Open the history of deploy'));
    await settle();
    expect(document.querySelector('#skill-page-title').textContent.trim()).toBe(
      'deploy',
    );
    expect(
      document
        .querySelector('[role="tab"][aria-selected="true"]')
        .textContent.trim(),
    ).toBe('History');
    expect(calls('skill.history')).toEqual([
      { scope: 'agent:main', name: 'deploy', limit: 50 },
    ]);
    click(button('Back to Main'));
    await settle();

    click(button('Open the history of deploy (reviewer)'));
    await settle();
    expect(calls('skill.history').at(-1)).toEqual({
      scope: 'agent:reviewer',
      name: 'deploy',
      limit: 50,
    });
    click(button('Back to Main'));
    await settle();

    click(button('Show old-deploy in Archived'));
    await settle();
    expect(
      [...document.querySelectorAll('[data-archive-key]')].map(
        (row) => row.dataset.archiveKey,
      ),
    ).toEqual(['agent:main/old-deploy_01']);
    expect(document.querySelector('input[type="search"]').value).toBe(
      'old-deploy',
    );
    input(document.querySelector('input[type="search"]'), '');

    collection('Main');
    await settle();
    click(button('Run now', section()));
    await settle();
    expect(calls('librarian.run')).toEqual([{ agent_id: 'main' }]);
    expect(onToast).toHaveBeenCalledWith({
      title: t('skills.librarian.started', { name: 'Main' }),
      variant: 'success',
    });
    expect(facts()).toContainEqual(['Now', expect.stringContaining('Running')]);
    // The running pass's Session opens while the Librarian works in it.
    const [nowIndex] = facts()
      .map(([label], index) => (label === 'Now' ? index : -1))
      .filter((index) => index >= 0);
    expect(facts()[nowIndex + 1]).toEqual(['Session', 'Open session']);
    onOpenSession.mockClear();
    click(button('Open session', section()));
    expect(onOpenSession).toHaveBeenCalledWith('librarian', 'lib-2');
    // A pass that stopped early says so; a completed one shows no result row.
    expect(facts()).toContainEqual([
      'Result',
      t('skills.librarian.resultInterrupted'),
    ]);
    expect(section().textContent).toContain(
      t('skills.librarian.incompleteHistory'),
    );
    expect(section().textContent).not.toContain(
      t('skills.librarian.noChanges'),
    );
    expect(button('Run now', section()).disabled).toBe(true);

    // The pass can already have finished by the time the start response
    // arrives. A newer status must win, and the action stays with its Agent.
    notifySkillsChanged();
    await settle();
    let finishStart;
    const start = () => {
      rpcMock.mockImplementationOnce(
        () => new Promise((resolve) => (finishStart = resolve)),
      );
      click(button('Run now', section()));
    };
    start();
    notifySkillsChanged();
    await settle();
    finishStart({ ...mainStatus, running: true });
    await settle();
    expect(button('Run now', section()).disabled).toBe(false);
    start();

    // Another Agent with no pass yet; its Run is refused while it works.
    collection('Reviewer');
    await settle();
    finishStart({ ...mainStatus, running: true });
    await settle();
    expect(onToast).toHaveBeenLastCalledWith({
      title: t('skills.librarian.started', { name: 'Main' }),
      variant: 'success',
    });
    expect(section().textContent).toContain('No pass has run yet.');
    click(button('Run now', section()));
    await settle();
    expect(onToast).toHaveBeenCalledWith({
      title: t('skills.librarian.busy'),
      variant: 'warn',
    });

    // An Agent without scheduled passes shows the one reason the status
    // names; all but the schedule switch also block Run now.
    const offInSettings = [['Schedule', t('skills.librarian.scheduleOff')]];
    for (const [reason, note, shownFacts] of [
      ['agent_disabled', t('skills.librarian.agentOff'), []],
      ['no_skills', t('skills.librarian.noSkills'), []],
      [
        'librarian_unavailable',
        t('skills.librarian.unavailable', {
          problem: t('librarian.problem.agentIdTaken'),
        }),
        [],
      ],
      ['schedule_disabled', null, offInSettings],
    ]) {
      otherStatus = {
        settings: { ...mainStatus.settings, enabled: false },
        available: reason === 'schedule_disabled',
        unscheduled_reason: reason,
        librarian_problem:
          reason === 'librarian_unavailable' ? 'agent_id_taken' : null,
        next_due_at: null,
      };
      collection('Main');
      await settle();
      collection('Reviewer');
      await settle();
      expect(texts('.skills-librarian .skills-page-note')).toEqual([
        ...(note ? [note] : []),
        t('skills.librarian.never'),
      ]);
      expect(facts()).toEqual(shownFacts);
      expect(button('Run now', section()).disabled).toBe(note !== null);
    }
  });

  it('keeps readable archives and distinguishes unknown history from a deletion', async () => {
    archived = [
      {
        scope: 'global',
        name: 'demo',
        archive_id: 'demo_01',
        archived_at: null,
        reason: null,
      },
    ];
    rpcMock.mockImplementation(async (method, params) =>
      method === 'skill.inventory'
        ? { ...snapshot(), unavailable_archives: ['agent:unreadable'] }
        : defaultRpc(method, params),
    );
    await render();
    collection('Archived');
    const list = document.querySelector('.skills-list');
    expect(list.textContent).toContain('agent:unreadable');
    expect(list.querySelector('[data-archive-key]').textContent).toContain(
      'demo',
    );
    expect(list.textContent).not.toContain('Deleted');
  });

  it('lists archived Skills newest first and restores or permanently deletes them from their row', async () => {
    archived = [
      {
        scope: 'agent:main',
        archive_id: 'old_01',
        name: 'old',
        archived_at: '2026-09-29T08:00:00.000000Z',
        reason: 'deleted',
        absorbed_into: null,
        archived_by: 'human',
        description: 'Purpose of old',
      },
      {
        scope: 'global',
        archive_id: 'merged_01',
        name: 'merged',
        archived_at: '2026-09-30T08:00:00.000000Z',
        reason: 'absorbed',
        absorbed_into: 'deploy',
        archived_by: 'reflection',
        description: 'Purpose of merged',
      },
    ];
    const archivedRows = () => [
      ...document.querySelectorAll('[data-archive-key]'),
    ];
    await render();
    collection('Archived');
    expect(
      archivedRows().map((row) => [
        row.dataset.archiveKey,
        row.querySelector('.skills-row-source').textContent,
        row.querySelector('.skills-row-summary').textContent,
      ]),
    ).toEqual([
      [
        'global/merged_01',
        'Global',
        expect.stringContaining('Merged into deploy on'),
      ],
      ['agent:main/old_01', 'Private', expect.stringContaining('Deleted on')],
    ]);
    // As in every Skill list, the description shows only in the tooltip.
    expect(document.querySelector('.skills-list').textContent).not.toContain(
      'Purpose of',
    );
    input(document.querySelector('input[type="search"]'), 'main');
    expect(archivedRows().map((row) => row.dataset.archiveKey)).toEqual([
      'agent:main/old_01',
    ]);
    input(document.querySelector('input[type="search"]'), '');

    // A row opens its actions; an archived package has no page.
    click(archivedRows()[0]);
    expect(menu()).toEqual([
      'Restore',
      'Copy name',
      '|',
      'Delete permanently…',
    ]);
    pick('Restore');
    await settle();
    expect(calls('skill.restore')).toEqual([
      { scope: 'global', archive_id: 'merged_01' },
    ]);
    expect(onToast).toHaveBeenCalledWith({
      title: 'Skill “merged” restored.',
      variant: 'success',
    });

    // Restore and Delete permanently also stay visible on every row.
    const row = archivedRows()[1].closest('.skills-row');
    expect(
      [...row.querySelectorAll('.skills-row-actions button')].map(
        (control) => control.textContent.trim() || control.ariaLabel,
      ),
    ).toEqual([
      'Restore',
      `Delete ${archivedRows()[1].querySelector('.skills-row-name').textContent} permanently`,
    ]);
    click(row.querySelector('.skills-row-delete'));
    const dialog = document.querySelector('[role="dialog"]');
    expect(calls('skill.purge')).toEqual([]);
    click(button('Delete permanently', dialog));
    await settle();
    expect(calls('skill.purge')).toEqual([
      { scope: 'agent:main', archive_id: 'old_01' },
    ]);
  });

  it('opens a Skill page with its source, description, keyboard content tabs, and focus return', async () => {
    await render();
    choose('private');
    await settle();
    const detail = document.querySelector('.skills-page');
    expect(document.activeElement).toBe(detail);
    expect(button('Delete deploy', detail)).toBeTruthy();
    expect(button('Turn this skill off', detail)).toBeTruthy();
    expect(detail.querySelector('.skills-page-source').textContent.trim()).toBe(
      'Private skill of Main',
    );
    // The package page is the one place showing the description as content.
    expect(
      detail.querySelector('.skills-page-description').textContent.trim(),
    ).toBe('Purpose of deploy');

    const tab = document.querySelector('[role="tab"]');
    tab.focus();
    key(tab, 'ArrowRight');
    expect(
      document
        .querySelector('[role="tab"][aria-selected="true"]')
        .textContent.trim(),
    ).toBe(t('skills.original'));
    click(button('Back to All skills'));
    await settle();
    expect(document.activeElement.dataset.skillId).toBe('private');

    // A read-only package says why it cannot be edited.
    choose('bundled');
    await settle();
    document
      .querySelector('.skills-page-meta .tooltip-anchor')
      .dispatchEvent(new MouseEvent('pointerenter'));
    await vi.waitFor(() =>
      expect(document.getElementById('app-tooltip').textContent).toBe(
        t('skills.readOnlyReason.bundled'),
      ),
    );
  });
  it('shows the catalog before usage and ignores superseded usage, retaining the list on failure', async () => {
    const pending = [];
    rpcMock.mockImplementation(async (method, params) =>
      method === 'skill.usage'
        ? new Promise((resolve, reject) => pending.push({ resolve, reject }))
        : defaultRpc(method, params),
    );
    await render();
    expect(rows()).toHaveLength(4);
    expect(calls('skill.inventory')).toEqual([{ include_usage: false }]);
    choose('private');
    await settle();
    expect(document.querySelector('[data-fact="used"]')).toBeNull();

    notifySkillsChanged();
    await settle();
    expect(pending).toHaveLength(2);
    const use = (uses) => ({
      usage: [
        {
          id: 'private',
          uses,
          last_used_at: '2026-10-01T08:00:00.000000Z',
        },
      ],
    });
    pending[0].resolve(use(99));
    await settle();
    expect(document.querySelector('[data-fact="used"]')).toBeNull();
    pending[1].reject(new Error('usage-sentinel'));
    await settle();
    expect(document.querySelector('[role="alert"]').textContent).toContain(
      t('skills.usageError'),
    );
    expect(document.querySelector('[data-fact="used"]')).toBeNull();
    expect(button('Edit instructions').disabled).toBe(false);
    click(button('Back to All skills'));
    await settle();
    expect(rows()).toHaveLength(4);
    click(button('Retry'));
    await settle();
    pending[2].resolve(use(3));
    await settle();
    expect(calls('skill.inventory')).toHaveLength(2);
    expect(document.querySelector('[role="alert"]')).toBeNull();
    choose('private');
    await settle();
    expect(document.querySelector('[data-fact="used"]').textContent).toContain(
      '3 sessions',
    );
    notifySkillsChanged();
    await settle();
    expect(document.querySelector('[data-fact="used"]')).toBeNull();
    pending[3].reject(new Error('usage-unavailable'));
    await settle();
    expect(document.querySelector('[data-fact="used"]')).toBeNull();
  });
  it('shows a revisited view its last inventory at once and replaces it with the fresh read', async () => {
    const memory = createViewMemory();
    const revisit = (place = ['all']) => {
      component = mount(ViewMemoryHost, {
        target: document.body,
        props: {
          component: SkillsView,
          memory,
          componentProps: {
            navigation: createStandaloneNavigation(place),
            settings: {},
            onToast,
            skillsRefreshToken: 0,
          },
        },
      });
      flushSync();
    };
    revisit();
    await settle();
    expect(rows()).toHaveLength(4);
    await unmount(component);

    const pending = [];
    rpcMock.mockImplementation(async (method, params) =>
      method === 'skill.inventory'
        ? new Promise((resolve) => pending.push(resolve))
        : defaultRpc(method, params),
    );
    revisit(['all', 'arrived']);
    expect(rows()).toHaveLength(4);
    expect(texts('.skills-collection-name')).toContain('Main');
    expect(document.querySelector('.banner')).toBeNull();
    await settle();
    expect(pending).toHaveLength(1);
    inventory = [...inventory, entry('arrived', 'new-skill')];
    pending[0](snapshot());
    await settle();
    expect(rows()).toHaveLength(5);
    expect(document.querySelector('.skills-content').textContent).toContain(
      'content-arrived',
    );
  });
  it('keeps the inventory visible after refresh failure and supports retry', async () => {
    await render();
    rpcMock.mockImplementation(async (method) => {
      if (method === 'skill.inventory') throw new Error('refresh-sentinel');
      return {};
    });
    notifySkillsChanged();
    await settle();
    expect(rows()).toHaveLength(4);
    expect(document.querySelector('[role="alert"]')).not.toBeNull();
    expect(button('Retry')).toBeTruthy();
    inventory = [...inventory, entry('arrived', 'new-skill')];
    rpcMock.mockImplementation(async (method, params) =>
      defaultRpc(method, params),
    );
    click(button('Retry'));
    await settle();
    expect(document.querySelector('[role="alert"]')).toBeNull();
    expect(rows()).toHaveLength(5);
  });
  it('shows a retryable content error without opening an empty editor', async () => {
    await render();
    rpcMock.mockImplementation(async (method) => {
      if (method === 'skill.inspect') throw new Error('inspect-sentinel');
      return {};
    });
    choose('private');
    await settle();
    expect(button('Edit instructions').disabled).toBe(true);
    expect(
      document.querySelector('.skills-content [role="alert"]').textContent,
    ).toContain('inspect-sentinel');
    rpcMock.mockImplementation(async (method, params) =>
      defaultRpc(method, params),
    );
    click(button('Retry'));
    await settle();
    click(button('Edit instructions'));
    const textarea = document.querySelector('[role="dialog"] textarea');
    input(textarea, 'unsaved-draft');
    rpcMock.mockImplementation(async (method, params) =>
      method === 'skill.inspect'
        ? { id: params.id, content: 'new-server-text' }
        : defaultRpc(method, params),
    );
    notifySkillsChanged();
    await settle();
    expect(textarea.value).toBe('unsaved-draft');
    click(button('Cancel', document.querySelector('[role="dialog"]')));
    await settle();
    expect(document.querySelector('.skills-content').textContent).toContain(
      'new-server-text',
    );

    rpcMock.mockImplementation(async (method, params) => {
      if (method === 'skill.inspect') throw new Error('refresh-failed');
      return defaultRpc(method, params);
    });
    notifySkillsChanged();
    await settle();
    expect(button('Edit instructions').disabled).toBe(true);
    expect(
      document.querySelector('.skills-content [role="alert"]').textContent,
    ).toContain('refresh-failed');
  });
});

describe('skill projections', () => {
  it('joins server use by exact package id and leaves missing evidence unknown', () => {
    const packages = [
      entry('owned', 'deploy', { shared_with: ['reviewer', 'receiver'] }),
      entry('other-owner', 'deploy', { owner_id: 'reviewer' }),
      entry('global', 'deploy', { owner_id: null }),
      entry('bundled', 'deploy', { owner_id: null }),
      entry('unused', 'teach', { owner_id: null }),
      entry('arrived', 'deploy', { owner_id: null }),
    ];
    const counted = withSkillUsage(packages, [
      {
        id: 'owned',
        uses: 2,
        last_used_at: '2026-10-01T00:00:00Z',
      },
      {
        id: 'other-owner',
        uses: 3,
        last_used_at: '2026-10-03T00:00:00Z',
      },
      {
        id: 'global',
        uses: 7,
        last_used_at: '2026-10-02T00:00:00Z',
      },
      {
        id: 'bundled',
        uses: 9,
        last_used_at: '2026-10-04T00:00:00Z',
      },
      { id: 'unused', uses: 0, last_used_at: null },
      { id: 'removed', uses: 99, last_used_at: '2026-10-04T00:00:00Z' },
    ]);
    expect(
      counted.map(({ uses, last_used_at }) => [uses, last_used_at]),
    ).toEqual([
      [2, '2026-10-01T00:00:00Z'],
      [3, '2026-10-03T00:00:00Z'],
      [7, '2026-10-02T00:00:00Z'],
      [9, '2026-10-04T00:00:00Z'],
      [0, null],
      [undefined, undefined],
    ]);
    expect(packages.every((item) => !('uses' in item))).toBe(true);
  });
  it('combines owner words, scope and diagnostics without mistaking sharing for ownership', () => {
    const entries = base();
    expect(
      filterSkills(entries, 'main deploy', 'all', 'all', [
        { id: 'main', name: 'Main' },
      ]).map((item) => item.id),
    ).toEqual(['private']);
    expect(
      filterSkills(entries, '', 'all', 'attention').map((item) => item.id),
    ).toEqual(['disabled']);
    expect(filterSkills(entries, '', 'shared').map((item) => item.id)).toEqual([
      'shared',
    ]);
  });
  it.each([
    ['a private package', {}, 'Private'],
    [
      'a Project package',
      { owner_id: null, origin: 'project:Repo sentinel' },
      'Project',
    ],
    ['a bundled package', { owner_id: null, origin: 'bundled' }, 'Bundled'],
    [
      'an added folder or Extension',
      { owner_id: null, origin: 'global', source_label: 'computer_use' },
      'Computer use',
    ],
    ['the global folder', { owner_id: null, origin: 'global' }, 'Global'],
  ])('labels %s by where it lives', (_label, extra, text) => {
    expect(skillSourceLabel(entry('a', 'a', extra))).toBe(text);
  });
  it('omits only a complete frontmatter block for presentation', () => {
    expect(skillInstructionBody('---\nname: x\n---\n# Body')).toBe('# Body');
    expect(skillInstructionBody('---\nno-closing-marker')).toBe(
      '---\nno-closing-marker',
    );
  });
});
