// @vitest-environment jsdom

import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { flushSync, mount, unmount } from 'svelte';

import { init, t } from '../../lib/i18n.js';
import { rpcBackedApiMock } from './apiMock.support.js';
import { reactiveProps } from './reactiveProps.support.svelte.js';
import {
  rpcMock,
  chooseSegment,
  segmentLabels,
  getButton,
  getDialog,
  getButtonByAriaLabel,
  submitAgentForm,
  openSearchableDropdownSync,
  selectSearchableOption,
  getAgentUpdateCalls,
  flushAsyncUpdates,
  createAgentsRpcMock,
  baseAgent,
  waitForCondition,
  waitForText,
} from './AgentsView.support.js';

vi.mock('svelte', async () => {
  return import('../../../node_modules/svelte/src/index-client.js');
});

vi.mock('$lib/api.js', () => rpcBackedApiMock(rpcMock));

const { default: AgentsView } = await import('../AgentsView.svelte');

const AGENT_MEMORY = () => t('memory.scope.agent');
const USER_PROFILE = () => t('memory.scope.user');
const ADD_MEMORY = () => t('memory.add');

function toolAccessToggle(name) {
  const button = document.body.querySelector(
    `[data-tool-name="${name}"][data-tool-access-toggle]`,
  );
  expect(button).toBeTruthy();
  return button;
}

function waitForElement(selector) {
  return waitForCondition(() => document.body.querySelector(selector), 100);
}

function memoryScopeNamed(name) {
  const scope = Array.from(
    document.body.querySelectorAll('.agents-view__memory-scope'),
  ).find(
    (candidate) => candidate.querySelector('h4')?.textContent.trim() === name,
  );
  expect(scope).toBeTruthy();
  return scope;
}

function getButtonWithin(container, label) {
  const button = Array.from(container.querySelectorAll('button')).find(
    (candidate) => candidate.textContent.trim() === label,
  );
  expect(button).toBeTruthy();
  return button;
}

function typeInto(textarea, value) {
  textarea.value = value;
  textarea.dispatchEvent(new Event('input', { bubbles: true }));
  flushSync();
}

function rpcParams(method) {
  return rpcMock.mock.calls.find((call) => call[0] === method)[1];
}

async function advanceAutosave() {
  await vi.advanceTimersByTimeAsync(800);
  await flushAsyncUpdates();
}

function agentGroupsFixture(allowed) {
  return {
    agents: [
      {
        ...baseAgent(),
        tools: {
          bash: { allowed_env: ['TEST_GROUP_ACCESS'] },
          subagent: { allowed_agents: allowed },
        },
      },
      { ...baseAgent(), id: 'worker' },
      { ...baseAgent(), id: 'helper' },
    ],
    projects: ['vbot', 'demo'].map((project_id) => ({
      project_id,
      display_name: project_id,
      scan: { team: [{ agent_id: 'builder', display_name: 'Builder' }] },
    })),
  };
}

describe('AgentsView behavior and access', () => {
  let mountedComponent;

  beforeEach(() => {
    document.body.innerHTML = '';
    init('en');
    rpcMock.mockReset();
    mountedComponent = null;
    window.innerWidth = 1280;
    window.innerHeight = 900;
  });

  afterEach(async () => {
    if (mountedComponent) {
      await unmount(mountedComponent);
      mountedComponent = null;
    }

    document.body.innerHTML = '';
    vi.useRealTimers();
  });

  it('separates automatic Private targets and literal Helpers while preserving a wildcard', async () => {
    const agents = [
      baseAgent(),
      {
        ...baseAgent(),
        id: 'child',
        placement: { kind: 'private', owner_id: 'alpha', orphaned: false },
      },
      { ...baseAgent(), id: 'helper', placement: { kind: 'helper' } },
      { ...baseAgent(), id: 'outsider' },
      {
        ...baseAgent(),
        id: 'private-elsewhere',
        placement: { kind: 'private', owner_id: 'outsider', orphaned: false },
      },
      {
        ...baseAgent(),
        id: 'orphan',
        placement: { kind: 'private', owner_id: 'missing', orphaned: true },
      },
    ];
    rpcMock.mockImplementation(createAgentsRpcMock({ agents }));
    mountedComponent = mount(AgentsView, { target: document.body });
    await waitForElement('#agent-helper-targets');
    const access = document.getElementById('agent-detail-panel-access');
    const automatic = access.querySelector(
      '[aria-labelledby="agent-automatic-targets-label"]',
    );
    expect(automatic.textContent).toContain('child');
    expect(automatic.querySelector('[role="checkbox"]').disabled).toBe(true);
    expect(access.textContent).not.toContain('private-elsewhere');
    expect(access.textContent).not.toContain('orphan');
    const helperToggle = getButtonByAriaLabel('Toggle agent helper');
    expect(helperToggle.getAttribute('aria-checked')).toBe('false');
    vi.useFakeTimers();
    helperToggle.click();
    flushSync();
    await advanceAutosave();
    expect(helperToggle.getAttribute('aria-checked')).toBe('true');
    expect(getAgentUpdateCalls()[0][1].subagent_allow).toEqual(['*', 'helper']);
  });

  it('sends custom system prompt toggle changes from the agent detail pane', async () => {
    rpcMock.mockImplementation(createAgentsRpcMock());

    mountedComponent = mount(AgentsView, { target: document.body });
    flushSync();
    await waitForElement('button[aria-label="Custom system prompt"]');

    const toggle = getButtonByAriaLabel('Custom system prompt');
    expect(toggle.getAttribute('aria-checked')).toBe('false');
    toggle.click();
    flushSync();

    submitAgentForm();
    await waitForCondition(() => getAgentUpdateCalls().length === 1, 100);

    expect(getAgentUpdateCalls()[0][1]).toEqual({
      id: 'alpha',
      expected_incarnation: baseAgent().created_at,
      custom_system_prompt_enabled: true,
    });
  });

  it.each([
    [true, 'confirms first'],
    [false, 'switches off directly'],
  ])(
    'disabling a custom prompt with has_customizations=%s %s',
    async (hasCustomizations) => {
      rpcMock.mockImplementation(
        createAgentsRpcMock({
          agents: [{ ...baseAgent(), custom_system_prompt_enabled: true }],
          scopes: [
            { type: 'default', label: 'Default' },
            {
              type: 'agent',
              agent_id: 'alpha',
              label: 'Alpha',
              has_customizations: hasCustomizations,
            },
          ],
        }),
      );
      const toggleState = () =>
        getButtonByAriaLabel('Custom system prompt').getAttribute(
          'aria-checked',
        );

      mountedComponent = mount(AgentsView, { target: document.body });
      flushSync();
      await waitForElement('button[aria-label="Custom system prompt"]');
      expect(toggleState()).toBe('true');

      getButtonByAriaLabel('Custom system prompt').click();
      flushSync();
      await flushAsyncUpdates();

      if (hasCustomizations) {
        // The toggle only flips once the dialog is confirmed.
        const dialog = getDialog(t('agents.confirmDisableCustomPrompt.title'));
        expect(toggleState()).toBe('true');
        getButtonWithin(
          dialog,
          t('agents.confirmDisableCustomPrompt.confirm'),
        ).click();
        flushSync();
        await flushAsyncUpdates();
      } else {
        expect(document.body.querySelector('[role="dialog"]')).toBeNull();
      }

      expect(toggleState()).toBe('false');
    },
  );

  it('sends personal Memory, Project Memory and Librarian choices independently', async () => {
    rpcMock.mockImplementation(createAgentsRpcMock());

    mountedComponent = mount(AgentsView, { target: document.body });
    flushSync();
    await waitForElement('#agent-memory-prompt-mode [role="radio"]');

    const modeLabel = (mode) => t(`agents.form.memoryModeShort.${mode}`);
    expect(segmentLabels('agent-memory-prompt-mode')).toEqual(
      ['agent_user', 'agent', 'off'].map(modeLabel),
    );

    chooseSegment('agent-memory-prompt-mode', modeLabel('agent'));
    // An Agent saved before the switch existed has the Librarian on.
    const librarianToggle = document.body.querySelector(
      '.agents-view__librarian-toggle',
    );
    expect(librarianToggle.getAttribute('aria-checked')).toBe('true');
    librarianToggle.click();
    getButtonByAriaLabel(t('memory.projectUsage')).click();
    flushSync();
    submitAgentForm();
    await waitForCondition(() => getAgentUpdateCalls().length === 1, 100);

    expect(getAgentUpdateCalls()[0][1]).toEqual({
      id: 'alpha',
      expected_incarnation: baseAgent().created_at,
      memory_prompt_mode: 'agent',
      librarian_enabled: false,
      project_memory_enabled: false,
    });
  });

  it('shows both empty Memory categories while they are inactive and keeps adding available', async () => {
    rpcMock.mockImplementation(
      createAgentsRpcMock({
        agents: [{ ...baseAgent(), memory_prompt_mode: 'off' }],
        memories: { agent: [], user: [] },
      }),
    );

    mountedComponent = mount(AgentsView, { target: document.body });
    flushSync();
    await waitForElement('button[aria-label="Manage Memory entries"]');

    getButtonByAriaLabel('Manage Memory entries').click();
    flushSync();
    await waitForText(t('memory.emptyTitle'));
    expect(rpcParams('memory.list')).toEqual({ agent_id: 'alpha' });

    const scopes = Array.from(
      document.body.querySelectorAll('.agents-view__memory-scope'),
    );
    expect(scopes).toHaveLength(2);
    expect(
      scopes.every((scope) =>
        scope.classList.contains('agents-view__memory-scope--inactive'),
      ),
    ).toBe(true);
    expect(
      document.body.querySelectorAll('.agents-view__memory-empty'),
    ).toHaveLength(2);
    expect(getButton(ADD_MEMORY()).disabled).toBe(true);

    const agentScope = memoryScopeNamed(AGENT_MEMORY());
    const userScope = memoryScopeNamed(USER_PROFILE());
    typeInto(userScope.querySelector('textarea'), 'Profile draft');
    const addProfile = getButtonWithin(userScope, ADD_MEMORY());
    typeInto(
      agentScope.querySelector('textarea[aria-label="New Agent Memory entry"]'),
      'Still editable while inactive.',
    );
    const addButton = getButtonWithin(agentScope, ADD_MEMORY());
    expect(addButton.disabled).toBe(false);
    addButton.click();
    flushSync();
    expect(addProfile.disabled).toBe(true);
    await waitForText('Still editable while inactive.');
    expect(addProfile.disabled).toBe(false);
    expect(userScope.querySelector('textarea').value).toBe('Profile draft');
    expect(rpcParams('memory.add')).toEqual({
      agent_id: 'alpha',
      scope: 'agent',
      content: 'Still editable while inactive.',
    });
  });

  it('keeps a Memory draft accessible when a rename reveals the entry was removed', async () => {
    const original = createAgentsRpcMock({
      memories: { agent: [{ id: 1, content: 'Original entry' }], user: [] },
    });
    rpcMock.mockImplementation((method, params) =>
      method === 'memory.list' && params.agent_id === 'renamed'
        ? {
            agent_id: 'renamed',
            scope_versions: { agent: 'removed', user: 'initial' },
            scopes: { agent: [], user: [] },
          }
        : original(method, params),
    );
    let notifyRename;
    mountedComponent = mount(AgentsView, {
      target: document.body,
      props: {
        subscribeAgentRenames: (listener) => {
          notifyRename = listener;
        },
      },
    });
    await waitForElement('button[aria-label="Manage Memory entries"]');
    getButtonByAriaLabel(t('memory.manage')).click();
    await waitForText('Original entry');
    const scope = memoryScopeNamed(AGENT_MEMORY());
    getButtonWithin(scope, t('common.edit')).click();
    flushSync();
    const draft = scope.querySelector(
      'textarea[aria-label="Edit Memory entry"]',
    );
    typeInto(draft, 'Unsaved draft');
    const add = scope.querySelector(
      'textarea[aria-label="New Agent Memory entry"]',
    );
    typeInto(add, 'New entry');

    notifyRename('alpha', 'renamed');
    await flushAsyncUpdates();
    expect(draft.isConnected).toBe(true);
    expect(draft.value).toBe('Unsaved draft');
    expect(getButtonWithin(scope, t('common.save')).disabled).toBe(true);
    getButtonWithin(scope, t('common.cancel')).click();
    flushSync();
    expect(scope.querySelector('.agents-view__memory-entry')).toBeNull();
    expect(add.isConnected).toBe(true);
    expect(add.value).toBe('New entry');
    expect(getButtonWithin(scope, ADD_MEMORY()).disabled).toBe(false);
  });

  it('adds, edits, and deletes Memory entries from the expanded Agent editor', async () => {
    rpcMock.mockImplementation(
      createAgentsRpcMock({
        memories: {
          agent: [{ id: 1, scope: 'agent', content: 'Keep releases small.' }],
          user: [],
        },
      }),
    );

    mountedComponent = mount(AgentsView, { target: document.body });
    flushSync();
    await waitForElement('button[aria-label="Manage Memory entries"]');
    getButtonByAriaLabel('Manage Memory entries').click();
    await waitForText('Keep releases small.');

    const agentScope = memoryScopeNamed(AGENT_MEMORY());
    getButtonWithin(agentScope, t('common.edit')).click();
    flushSync();
    typeInto(
      agentScope.querySelector('textarea[aria-label="Edit Memory entry"]'),
      'Keep releases focused.',
    );
    rpcMock.mockRejectedValueOnce(new Error('Write interrupted'));
    getButtonWithin(agentScope, t('common.save')).click();
    await waitForText(t('memory.reload'));
    getButton(t('memory.reload')).click();
    await flushAsyncUpdates();
    expect(
      agentScope.querySelector('textarea[aria-label="Edit Memory entry"]')
        .value,
    ).toBe('Keep releases focused.');
    expect(
      rpcMock.mock.calls.filter(([method]) => method === 'memory.replace'),
    ).toHaveLength(1);
    getButtonWithin(agentScope, t('common.save')).click();
    await waitForText('Keep releases focused.');

    const userScope = memoryScopeNamed(USER_PROFILE());
    typeInto(
      userScope.querySelector('textarea[aria-label="New User profile entry"]'),
      'Prefers concise answers.',
    );
    getButtonWithin(userScope, ADD_MEMORY()).click();
    await waitForText('Prefers concise answers.');

    getButtonWithin(
      memoryScopeNamed(AGENT_MEMORY()),
      t('common.delete'),
    ).click();
    flushSync();
    const remove = rpcMock.getMockImplementation();
    rpcMock.mockImplementationOnce(async (...args) => {
      await remove(...args);
      return { refresh_required: true };
    });
    getButton(t('memory.deleteConfirmAction')).click();
    await waitForText(t('memory.savedReloadRequired'));
    expect(document.querySelector('.agents-view__memory-scope')).toBeNull();
    getButton(t('memory.reload')).click();
    await waitForText('Prefers concise answers.');
    expect(
      rpcMock.mock.calls.filter(([method]) => method === 'memory.remove'),
    ).toHaveLength(1);
    await waitForCondition(
      () => !document.body.textContent.includes('Keep releases focused.'),
      100,
    );

    expect(rpcParams('memory.replace')).toEqual({
      agent_id: 'alpha',
      expected_incarnation: baseAgent().created_at,
      scope: 'agent',
      entry_id: 1,
      content: 'Keep releases focused.',
      expected_scope_version: 'initial',
    });
    expect(rpcParams('memory.add')).toEqual({
      agent_id: 'alpha',
      scope: 'user',
      content: 'Prefers concise answers.',
    });
    expect(rpcParams('memory.remove')).toEqual({
      agent_id: 'alpha',
      expected_incarnation: baseAgent().created_at,
      scope: 'agent',
      entry_id: 1,
      expected_scope_version: 'after-edit',
    });
  });

  it('starts an Agent Compaction Policy from the effective policy and edits it as rows', async () => {
    const effectivePolicy = {
      enabled: true,
      trigger: { type: 'context_ratio', threshold: 0.7 },
      strategy: { type: 'continuation' },
    };
    rpcMock.mockImplementation(
      createAgentsRpcMock({
        agents: [
          {
            ...baseAgent(),
            compaction_policy: null,
            effective_compaction_policy: effectivePolicy,
          },
        ],
      }),
    );

    mountedComponent = mount(AgentsView, { target: document.body });
    flushSync();
    await waitForElement('button[aria-label="Use an Agent Policy"]');

    const group = document.getElementById('agent-detail-panel-behavior');
    expect(
      group.querySelector('[data-testid="agent-compaction-editor"]'),
    ).toBeNull();
    vi.useFakeTimers();
    getButtonByAriaLabel('Use an Agent Policy').click();
    flushSync();

    const editor = group.querySelector(
      '[data-testid="agent-compaction-editor"]',
    );
    expect(editor.classList.contains('s-row')).toBe(true);
    expect(
      group.querySelector('input[name="agent-compaction-strategy"]:checked')
        .value,
    ).toBe('continuation');
    await advanceAutosave();
    expect(getAgentUpdateCalls()).toHaveLength(1);
    expect(getAgentUpdateCalls()[0][1]).toEqual({
      id: 'alpha',
      expected_incarnation: baseAgent().created_at,
      compaction_policy: effectivePolicy,
    });

    group
      .querySelector(
        'input[name="agent-compaction-strategy"][value="summary_tail"]',
      )
      .click();
    flushSync();
    openSearchableDropdownSync('agent-compaction-summary-model');
    selectSearchableOption('agent-compaction-summary-model', 'openai/gpt-5.2');
    await advanceAutosave();
    expect(getAgentUpdateCalls().at(-1)[1]).toMatchObject({
      compaction_policy: {
        strategy: {
          type: 'summary_tail',
          summary_model: 'openai/gpt-5.2::api-key',
        },
      },
    });
  });

  it('auto-saves a Tool denial without clearing the Sub-Agent settings of the denied Tool', async () => {
    rpcMock.mockImplementation(
      createAgentsRpcMock({
        agents: [
          {
            ...baseAgent(),
            tools: { subagent: { allowed_agents: ['worker'] } },
          },
        ],
        tools: [
          { name: 'bash', description: 'Run shell commands.' },
          { name: 'subagent', description: 'Delegate work.' },
        ],
      }),
    );

    mountedComponent = mount(AgentsView, { target: document.body });
    await waitForText(t('agents.form.subagentTargets'));

    vi.useFakeTimers();
    toolAccessToggle('subagent').click();
    flushSync();
    await advanceAutosave();

    expect(getAgentUpdateCalls()).toHaveLength(1);
    expect(getAgentUpdateCalls()[0][1]).toEqual({
      id: 'alpha',
      expected_incarnation: baseAgent().created_at,
      tool_access: { mode: 'all', denied: ['subagent'] },
    });
  });

  // The Agent sets nothing itself and inherits the shared default; its first
  // change writes the whole list as its own and leaves the switch inherited.
  it('auto-saves an Always loaded change as the own whole list of the Agent', async () => {
    const shared = { on_demand: true, always_loaded: ['bash'] };
    rpcMock.mockImplementation(
      createAgentsRpcMock({
        agents: [
          {
            ...baseAgent(),
            tool_loading: shared,
            tool_loading_default: shared,
            config: { tool_loading: null },
          },
        ],
        tools: [
          { name: 'bash', loaded_by_default: true },
          { name: 'subagent', loaded_by_default: false },
        ],
      }),
    );

    mountedComponent = mount(AgentsView, { target: document.body });
    const selector = '[data-tool-always-loaded="subagent"]';
    await waitForElement(selector);
    const pin = document.body.querySelector(selector);
    expect(pin.getAttribute('aria-pressed')).toBe('false');

    vi.useFakeTimers();
    pin.click();
    flushSync();
    await advanceAutosave();

    expect(getAgentUpdateCalls()).toHaveLength(1);
    expect(getAgentUpdateCalls()[0][1]).toEqual({
      id: 'alpha',
      expected_incarnation: baseAgent().created_at,
      tool_loading: { always_loaded: ['bash', 'subagent'] },
    });
  });

  it('leads Access with the permission profile, then Tools, Skills and Sub-Agents under their toolbars', async () => {
    rpcMock.mockImplementation(
      createAgentsRpcMock({
        agents: [baseAgent(), { ...baseAgent(), id: 'worker' }],
        tools: [{ name: 'subagent', description: 'Delegate work.' }],
      }),
    );

    mountedComponent = mount(AgentsView, { target: document.body });
    await waitForElement('button[aria-label="Toggle agent worker"]');

    const panel = document.querySelector('#agent-detail-panel-access');
    const body = panel.querySelector('.s-section__body');
    expect(body.firstElementChild.matches('[data-permission-profile]')).toBe(
      true,
    );
    const parts = Array.from(body.querySelectorAll('.agents-access-list'));
    expect(parts).toHaveLength(3);
    expect(parts[0].contains(toolAccessToggle('subagent'))).toBe(true);
    expect(
      parts[1].contains(getButtonByAriaLabel('Toggle skill sample-skill')),
    ).toBe(true);
    expect(parts[2].contains(getButtonByAriaLabel('Toggle agent worker'))).toBe(
      true,
    );
    expect(
      parts.map((part) =>
        part
          .querySelector('.cfg-toolbar__title')
          .childNodes[0].textContent.trim(),
      ),
    ).toEqual([
      t('agents.form.toolAccess'),
      t('agents.form.skills'),
      t('agents.form.subagentTargets'),
    ]);
    // The count sits in the panel head, with All / None.
    expect(
      parts[2]
        .querySelector('.s-check-panel__head .s-check-panel__meta')
        .textContent.trim(),
    ).toBe(t('toolAccess.selectionCount', { enabled: 1, total: 1 }));
    expect(
      parts.map((part) =>
        Boolean(part.querySelector('.s-check-panel__head [data-select-all]')),
      ),
    ).toEqual([true, true, true]);
  });

  it('hides Sub-Agent settings when neither Sub-Agent tool is allowed', async () => {
    rpcMock.mockImplementation(
      createAgentsRpcMock({
        agents: [
          {
            ...baseAgent(),
            tool_access: { mode: 'selected', allowed: ['bash'] },
            tools: { subagent: { allowed_agents: ['worker'] } },
          },
        ],
      }),
    );

    mountedComponent = mount(AgentsView, { target: document.body });
    const accessSections = () =>
      document.body.querySelectorAll(
        '#agent-detail-panel-access .agents-access-list',
      );
    await waitForCondition(() => accessSections().length === 2, 100);

    expect(document.body.textContent).not.toContain(
      t('agents.form.subagentTargets'),
    );
  });

  it('auto-saves Identity and qualified Project Agent target access', async () => {
    const worker = { ...baseAgent(), id: 'worker', name: 'Worker' };
    rpcMock.mockImplementation(
      createAgentsRpcMock({
        agents: [{ ...baseAgent(), root_project_id: 'vbot' }, worker],
        projects: [
          {
            project_id: 'vbot',
            display_name: 'vBot',
            cwd: 'C:/repos/vbot',
            scan: {
              team: [{ agent_id: 'builder', display_name: 'Builder' }],
            },
          },
        ],
      }),
    );

    mountedComponent = mount(AgentsView, { target: document.body });
    flushSync();
    await waitForText('builder@vbot');
    expect(
      document.body.querySelector('button[aria-label="Toggle agent alpha"]'),
    ).toBeNull();

    // A target's card leads with its display name; a Project target adds
    // its Project.
    document.body.dispatchEvent(
      new KeyboardEvent('keydown', { key: 'Tab', bubbles: true }),
    );
    getButtonByAriaLabel('Toggle agent builder@vbot').focus();
    const card = document.getElementById('app-tooltip');
    expect(card.querySelector('.app-tooltip__title').textContent).toBe(
      'Builder',
    );
    expect(card.querySelector('dt').textContent).toBe(
      t('agents.access.project'),
    );
    expect(card.querySelector('dd').textContent).toBe('vBot');
    getButtonByAriaLabel('Toggle agent builder@vbot').blur();

    vi.useFakeTimers();
    getButtonByAriaLabel('Toggle agent worker').click();
    flushSync();
    await advanceAutosave();

    expect(getAgentUpdateCalls()).toHaveLength(1);
    expect(getAgentUpdateCalls()[0][1]).toEqual({
      id: 'alpha',
      expected_incarnation: baseAgent().created_at,
      subagent_allow: ['builder@vbot'],
    });
  });

  it.each([
    ['identity', ['*'], 'true', 1, ['builder@vbot', 'builder@demo']],
    ['project', ['*'], 'true', 1, ['worker', 'helper']],
    [
      'identity',
      ['builder@vbot'],
      'false',
      1,
      ['builder@vbot', 'worker', 'helper'],
    ],
    [
      'project',
      ['worker'],
      'false',
      1,
      ['worker', 'builder@vbot', 'builder@demo'],
    ],
    // A mixed group checkbox selects the whole group first; a second click
    // clears it.
    ['identity', ['worker', 'builder@vbot'], 'mixed', 2, ['builder@vbot']],
    ['project', ['worker', 'builder@vbot'], 'mixed', 2, ['worker']],
  ])(
    'sets %s Agents with the group checkbox while preserving the other group (%j)',
    async (group, allowed, initialState, clicks, expected) => {
      rpcMock.mockImplementation(
        createAgentsRpcMock(agentGroupsFixture(allowed)),
      );
      mountedComponent = mount(AgentsView, { target: document.body });
      await waitForText('builder@demo');
      flushSync();
      vi.useFakeTimers();
      const groupCheckbox = getButtonByAriaLabel(
        group === 'identity' ? 'All Identity Agents' : 'All Project Agents',
      );
      expect(groupCheckbox.getAttribute('role')).toBe('checkbox');
      expect(groupCheckbox.getAttribute('aria-checked')).toBe(initialState);
      for (let click = 0; click < clicks; click += 1) {
        groupCheckbox.click();
        flushSync();
      }
      await advanceAutosave();
      expect(getAgentUpdateCalls()).toHaveLength(1);
      expect(getAgentUpdateCalls()[0][1]).toEqual({
        id: 'alpha',
        expected_incarnation: baseAgent().created_at,
        subagent_allow: expected,
      });
    },
  );

  it('keeps the full Project Agent selection count through filtering and toggles', async () => {
    rpcMock.mockImplementation(
      createAgentsRpcMock(agentGroupsFixture(['worker', 'builder@vbot'])),
    );
    mountedComponent = mount(AgentsView, { target: document.body });
    await waitForText('builder@demo');
    const count = document.querySelector(
      '[aria-labelledby="agent-project-targets-label"] .cfg-count',
    );
    const content = document.getElementById('agent-project-targets');
    expect(count.textContent).toContain('1/2');
    expect(
      document
        .querySelector('[aria-labelledby="agent-identity-targets-label"]')
        .contains(getButtonByAriaLabel('Toggle agent builder@vbot')),
    ).toBe(false);

    const search = document.querySelector(
      '#agent-detail-panel-access input[type="search"][aria-label="Filter Agents"]',
    );
    expect(content.contains(search)).toBe(false);
    search.value = 'demo';
    search.dispatchEvent(new Event('input', { bubbles: true }));
    flushSync();
    expect(content.querySelectorAll('[role="checkbox"]')).toHaveLength(1);
    expect(count.textContent).toContain('1/2');
    vi.useFakeTimers();
    getButtonByAriaLabel('Toggle agent builder@demo').click();
    flushSync();
    expect(count.textContent).toContain('2/2');
    await advanceAutosave();
    expect(getAgentUpdateCalls()[0][1].subagent_allow).toEqual([
      'worker',
      'builder@vbot',
      'builder@demo',
    ]);
  });

  it('preserves unavailable targets in their respective groups', async () => {
    rpcMock.mockImplementation(
      createAgentsRpcMock(
        agentGroupsFixture(['missing-identity', 'missing@retired']),
      ),
    );
    mountedComponent = mount(AgentsView, { target: document.body });
    await waitForText('builder@demo');
    const identity = document.querySelector(
      '[aria-labelledby="agent-identity-targets-label"]',
    );
    const project = document.getElementById('agent-project-targets');
    expect(
      identity.contains(getButtonByAriaLabel('Toggle agent missing-identity')),
    ).toBe(true);
    expect(
      project.contains(getButtonByAriaLabel('Toggle agent missing@retired')),
    ).toBe(true);
    expect(
      document.querySelector(
        '[aria-labelledby="agent-project-targets-label"] .cfg-count',
      ).textContent,
    ).toContain('1/3');
    vi.useFakeTimers();
    // The mixed Identity group selects everything first, then clears.
    const identityAll = getButtonByAriaLabel('All Identity Agents');
    expect(identity.contains(identityAll)).toBe(true);
    identityAll.click();
    flushSync();
    identityAll.click();
    flushSync();
    await advanceAutosave();
    expect(getAgentUpdateCalls()[0][1].subagent_allow).toEqual([
      'missing@retired',
    ]);
  });

  it('shows an existing wildcard as a full group and keeps new complete selections explicit', async () => {
    rpcMock.mockImplementation(createAgentsRpcMock(agentGroupsFixture(['*'])));
    mountedComponent = mount(AgentsView, { target: document.body });
    await waitForText('builder@demo');
    vi.useFakeTimers();
    const identityAll = getButtonByAriaLabel('All Identity Agents');
    expect(identityAll.getAttribute('aria-checked')).toBe('true');
    expect(
      getButtonByAriaLabel('All Project Agents').getAttribute('aria-checked'),
    ).toBe('true');

    identityAll.click();
    flushSync();
    expect(identityAll.getAttribute('aria-checked')).toBe('false');
    identityAll.click();
    flushSync();
    await advanceAutosave();
    expect(getAgentUpdateCalls()[0][1].subagent_allow).toEqual([
      'builder@vbot',
      'builder@demo',
      'worker',
      'helper',
    ]);
  });

  it.each([
    ['agent_user', () => t('toolAccess.activation.memoryOn')],
    ['off', () => t('toolAccess.activation.memoryOff')],
  ])(
    'passes Memory mode %s to the automatic memory Tool while keeping its block control',
    async (memoryPromptMode, activationNote) => {
      rpcMock.mockImplementation(
        createAgentsRpcMock({
          agents: [{ ...baseAgent(), memory_prompt_mode: memoryPromptMode }],
          tools: [
            { name: 'bash', description: 'Run shell commands.' },
            {
              name: 'memory',
              description: 'Manage pinned memory.',
              activation: 'memory_mode',
            },
          ],
        }),
      );

      mountedComponent = mount(AgentsView, { target: document.body });
      flushSync();
      await waitForElement(
        '[data-tool-name="memory"][data-tool-access-toggle]',
      );

      const memoryChip = toolAccessToggle('memory');
      expect(memoryChip.getAttribute('aria-label')).toBe('memory');
      expect(memoryChip.getAttribute('aria-checked')).toBe('true');
      expect(memoryChip.disabled).toBe(false);
      expect(memoryChip.textContent).toContain(t('toolAccess.automatic'));
      expect(document.body.textContent).toContain(activationNote());
    },
  );

  it('shows skill descriptions only as tooltips, unmet requirements and invalid packages and excludes unticked Skills', async () => {
    rpcMock.mockImplementation(createAgentsRpcMock());

    mountedComponent = mount(AgentsView, { target: document.body });
    flushSync();

    await waitForText('sample-skill');

    // Explicit user requirement: skill rows never show descriptions inline.
    expect(
      document.querySelector('.skills-selection').textContent,
    ).not.toContain('A loadable sample skill.');
    document.body.dispatchEvent(
      new KeyboardEvent('keydown', { key: 'Tab', bubbles: true }),
    );
    getButtonByAriaLabel('Toggle skill sample-skill').focus();
    // The card heads with the complete name and holds the description.
    const card = document.getElementById('app-tooltip');
    expect(card.querySelector('.app-tooltip__title').textContent).toBe(
      'sample-skill',
    );
    expect(card.querySelector('.app-tooltip__text').textContent).toBe(
      'A loadable sample skill.',
    );
    const skillToggle = getButtonByAriaLabel('Toggle skill warning-skill');
    const stateId = skillToggle.getAttribute('aria-describedby');
    expect(document.getElementById(stateId).textContent).toBe(
      'env:WARNING_TOKEN',
    );
    const invalidSkills = document.querySelector(
      '.agents-view__invalid-skills',
    );
    expect(invalidSkills.textContent).toContain('broken-skill');
    expect(invalidSkills.textContent).toContain('missing description');
    expect(skillToggle.getAttribute('aria-checked')).toBe('true');

    skillToggle.click();
    flushSync();

    submitAgentForm();
    await waitForCondition(() => getAgentUpdateCalls().length === 1, 100);
    expect(getAgentUpdateCalls()[0][1]).toEqual({
      id: 'alpha',
      expected_incarnation: baseAgent().created_at,
      excluded_skills: ['warning-skill'],
    });
  });

  it('keeps saved Skill names the catalog no longer lists', async () => {
    rpcMock.mockImplementation(
      createAgentsRpcMock({
        agents: [
          {
            ...baseAgent(),
            allowed_skills: ['sample-skill', 'retired-skill'],
          },
        ],
      }),
    );

    mountedComponent = mount(AgentsView, { target: document.body });
    flushSync();

    await waitForText('retired-skill');
    expect(document.body.textContent).toContain('Saved but not found');
    getButtonByAriaLabel('Toggle skill sample-skill').click();
    flushSync();

    submitAgentForm();
    await waitForCondition(() => getAgentUpdateCalls().length === 1, 100);
    expect(getAgentUpdateCalls()[0][1]).toEqual({
      id: 'alpha',
      expected_incarnation: baseAgent().created_at,
      allowed_skills: ['retired-skill'],
    });
  });

  function skillMenuInventory() {
    const own = {
      id: 'pkg-own',
      name: 'notes',
      description: '',
      origin: 'agent',
      owner_id: 'alpha',
      project_id: null,
      editable_scope: 'agent:alpha',
      shared: false,
      shared_with: [],
      disabled: false,
      status: 'available',
      missing: [],
      optional_missing: [],
      warnings: [],
    };
    const global = {
      ...own,
      id: 'pkg-sample',
      name: 'sample-skill',
      origin: 'global',
      owner_id: null,
      editable_scope: 'global',
    };
    const shared = {
      ...own,
      id: 'pkg-shared',
      name: 'deploy',
      owner_id: 'beta',
      editable_scope: 'agent:beta',
      shared: true,
      shared_with: ['alpha'],
    };
    const grant = (entry, kind) => ({
      name: entry.name,
      package_id: entry.id,
      own: kind === 'own',
      grant: kind,
      available: true,
    });
    const inventory = {
      skills: [own, global, shared],
      agents: [
        {
          id: 'alpha',
          name: 'Alpha',
          root_project_id: null,
          allowed_skills: ['*'],
          excluded_skills: [],
          mode: 'all',
          incarnation: 'different-alpha',
          skills: [
            grant(own, 'own'),
            grant(global, 'allowed'),
            grant(shared, 'allowed'),
          ],
        },
        {
          id: 'beta',
          name: 'Beta',
          incarnation: 'beta-first',
          skills: [grant(shared, 'own')],
        },
      ],
      projects: [],
      stale_shared: [],
      policy_diagnostics: [],
    };
    return { inventory, shared };
  }

  async function pickSkillAction(label) {
    [...document.querySelectorAll('.context-menu [role="menuitem"]')]
      .find(
        (item) =>
          item.querySelector('.context-menu__label').textContent === label,
      )
      .click();
    await flushAsyncUpdates(8);
  }

  it('keeps a shared Skill menu bound when the editor follows a rename to the owner id', async () => {
    const { inventory, shared } = skillMenuInventory();
    const original = createAgentsRpcMock({ skills: inventory });
    rpcMock.mockImplementation((method, params) =>
      method === 'skill.set_disabled' ? {} : original(method, params),
    );
    let notifyRename;
    mountedComponent = mount(AgentsView, {
      target: document.body,
      props: {
        subscribeAgentRenames: (listener) => {
          notifyRename = listener;
        },
      },
    });
    await waitForText('deploy');
    getButtonByAriaLabel('Actions for deploy').click();
    flushSync();
    notifyRename('beta', 'gamma');
    notifyRename('alpha', 'beta');
    await flushAsyncUpdates();
    await pickSkillAction('Turn this skill off');
    expect(rpcParams('skill.set_disabled')).toEqual({
      id: shared.id,
      disabled: true,
      expected_incarnation: 'beta-first',
    });
  });

  it('binds row actions to the profile for own Skills and the displayed owner for shared Skills', async () => {
    const profile = {
      agentId: 'alpha',
      expectedIncarnation: baseAgent().created_at,
    };
    const binding = { expected_incarnation: profile.expectedIncarnation };
    const { inventory, shared } = skillMenuInventory();
    const agentsRpc = createAgentsRpcMock({ skills: inventory });
    rpcMock.mockImplementation(async (method, params) => {
      if (method === 'agent.get') return baseAgent();
      if (method === 'skill.inspect')
        return { id: params.id, content: 'content-sentinel' };
      if (
        ['skill.update', 'skill.delete', 'skill.set_disabled'].includes(method)
      )
        return {};
      return agentsRpc(method, params);
    });
    const onOpenSkill = vi.fn();
    const dialogButton = (dialog, label) =>
      [...dialog.querySelectorAll('button')].find(
        (item) => item.textContent.trim() === label,
      );
    const calls = (method) =>
      rpcMock.mock.calls.filter(([name]) => name === method).map(([, p]) => p);
    const menuLabels = () =>
      [...document.querySelectorAll('.context-menu [role="menuitem"]')].map(
        (item) => item.querySelector('.context-menu__label').textContent,
      );

    const props = reactiveProps({
      onOpenSkill,
      profile,
      skillsRefreshToken: 0,
    });
    const replaceOwner = async (incarnation) => {
      inventory.agents[1] = { ...inventory.agents[1], incarnation };
      props.skillsRefreshToken++;
      await flushAsyncUpdates(8);
    };
    mountedComponent = mount(AgentsView, {
      target: document.body,
      props,
    });
    flushSync();
    await waitForText('notes');

    getButtonByAriaLabel('Actions for notes').click();
    flushSync();
    expect(menuLabels()).toEqual([
      'Turn off for Alpha',
      'Open skill',
      'Edit instructions',
      'Copy name',
      'Turn this skill off',
      'Delete…',
    ]);

    // Edit reads the Skill and saves it at once.
    await pickSkillAction('Edit instructions');
    expect(calls('skill.inspect')).toEqual([{ id: 'pkg-own', ...binding }]);
    const editor = getDialog('Edit notes');
    const textarea = editor.querySelector('textarea');
    expect(textarea.value).toBe('content-sentinel');
    textarea.value = 'content-changed';
    textarea.dispatchEvent(new Event('input', { bubbles: true }));
    flushSync();
    dialogButton(editor, 'Save').click();
    await flushAsyncUpdates(8);
    expect(calls('skill.update')).toEqual([
      {
        scope: 'agent:alpha',
        name: 'notes',
        content: 'content-changed',
        ...binding,
      },
    ]);

    // Turning it off edits the Agent draft like the row's checkbox.
    getButtonByAriaLabel('Actions for notes').click();
    flushSync();
    await pickSkillAction('Turn off for Alpha');
    submitAgentForm();
    await waitForCondition(() => getAgentUpdateCalls().length === 1, 100);
    expect(getAgentUpdateCalls()[0][1]).toEqual({
      id: 'alpha',
      excluded_skills: ['notes'],
      ...binding,
    });

    // Delete asks first.
    getButtonByAriaLabel('Actions for notes').click();
    flushSync();
    await pickSkillAction('Delete…');
    expect(calls('skill.delete')).toEqual([]);
    dialogButton(document.querySelector('[role="dialog"]'), 'Delete').click();
    await flushAsyncUpdates(8);
    expect(calls('skill.delete')).toEqual([
      { scope: 'agent:alpha', name: 'notes', ...binding },
    ]);

    // Open skill leads to the Skill's page in the Skills manager.
    getButtonByAriaLabel('Actions for notes').click();
    flushSync();
    await pickSkillAction('Open skill');
    expect(onOpenSkill).toHaveBeenCalledWith('alpha', 'pkg-own');

    // Every row has the "⋯" button, and Edit and Delete act on the package,
    // so a global Skill is managed here too.
    getButtonByAriaLabel('Actions for sample-skill').click();
    flushSync();
    await pickSkillAction('Delete…');
    dialogButton(document.querySelector('[role="dialog"]'), 'Delete').click();
    await flushAsyncUpdates(8);
    expect(calls('skill.delete')).toEqual([
      { scope: 'agent:alpha', name: 'notes', ...binding },
      { scope: 'global', name: 'sample-skill' },
    ]);

    // Reusing the owner's id cannot redirect an open draft, menu or confirmation.
    getButtonByAriaLabel('Actions for deploy').click();
    await flushAsyncUpdates();
    await pickSkillAction('Edit instructions');
    expect(calls('skill.inspect').at(-1)).toEqual({
      id: shared.id,
      expected_incarnation: 'beta-first',
    });
    const sharedEditor = getDialog('Edit deploy');
    typeInto(sharedEditor.querySelector('textarea'), 'new content');
    await replaceOwner('beta-second');
    dialogButton(sharedEditor, 'Save').click();
    await flushAsyncUpdates(8);
    expect(calls('skill.update').at(-1)).toEqual({
      scope: 'agent:beta',
      name: 'deploy',
      content: 'new content',
      expected_incarnation: 'beta-first',
    });

    getButtonByAriaLabel('Actions for deploy').click();
    flushSync();
    await replaceOwner('beta-third');
    await pickSkillAction('Turn this skill off');
    expect(calls('skill.set_disabled')).toEqual([
      { id: shared.id, disabled: true, expected_incarnation: 'beta-second' },
    ]);

    getButtonByAriaLabel('Actions for deploy').click();
    flushSync();
    await pickSkillAction('Delete…');
    await replaceOwner('beta-fourth');
    dialogButton(document.querySelector('[role="dialog"]'), 'Delete').click();
    await flushAsyncUpdates(8);
    expect(calls('skill.delete').at(-1)).toEqual({
      scope: 'agent:beta',
      name: 'deploy',
      expected_incarnation: 'beta-third',
    });
  });

  it('renders a not-ready tool with a visible status, verbatim hint, and extensions link', async () => {
    const navigateMock = vi.fn();
    rpcMock.mockImplementation(
      createAgentsRpcMock({
        tools: [
          { name: 'bash', description: 'Run shell commands.', ready: true },
          {
            name: 'home_assistant',
            description: 'Control Home Assistant.',
            ready: false,
            readiness_hint: 'Set the Home Assistant token first.',
            extension: 'homeassistant',
          },
        ],
      }),
    );

    mountedComponent = mount(AgentsView, {
      target: document.body,
      props: { onNavigateToSettingsPanel: navigateMock },
    });
    flushSync();

    await waitForText('home_assistant');

    // The server-delivered hint renders verbatim.
    expect(document.body.textContent).toContain(
      'Set the Home Assistant token first.',
    );

    // Policy controls stay editable because access is independent of readiness.
    const toolToggle = toolAccessToggle('home_assistant');
    expect(toolToggle.disabled).toBe(false);
    expect(
      toolToggle
        .closest('.tool-access-chip-wrap')
        .classList.contains('is-unavailable'),
    ).toBe(true);

    getButton(t('agents.tools.openExtensions')).click();
    flushSync();
    expect(navigateMock).toHaveBeenCalledWith('extensions');
  });
});
