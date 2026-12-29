// @vitest-environment jsdom

import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { flushSync, mount, unmount } from 'svelte';

import { createAutosaveCoordinator } from '../../lib/autosave.js';
import { init, t } from '../../lib/i18n.js';
import { createStandaloneNavigation } from '../../lib/navigation.svelte.js';
import { rpcBackedApiMock } from './apiMock.support.js';
import { reactiveProps } from './reactiveProps.support.svelte.js';
import {
  rpcMock,
  modelTriggerLabel,
  triggerTextContent,
  openSearchableDropdown,
  openSearchableDropdownSync,
  selectSearchableOption,
  searchableOptionLabels,
  getSearchableTrigger,
  openSimpleDropdown,
  selectSimpleOption,
  simpleOptionLabels,
  getSimpleRoot,
  setTextInputValue,
  getButton,
  getButtonByAriaLabel,
  getDialog,
  getAgentButton,
  setTextInputValueWithin,
  submitAgentForm,
  findSetToDefaultButton,
  getAgentUpdateCalls,
  flushAsyncUpdates,
  textInputValue,
  createAgentsRpcMock,
  usableConnection,
  baseAgent,
  waitForCondition,
  chooseSegment,
} from './AgentsView.support.js';

vi.mock('svelte', async () => {
  return import('../../../node_modules/svelte/src/index-client.js');
});

vi.mock('$lib/api.js', () => rpcBackedApiMock(rpcMock));

const { default: AgentsView } = await import('../AgentsView.svelte');
const { default: AutosaveContextHost } =
  await import('./AutosaveContextHost.support.svelte');

function listedAgentIds() {
  return Array.from(
    document.body.querySelectorAll('.agent-list [data-sortable-key]'),
  ).map((row) => row.dataset.sortableKey);
}

function agentButton(agentId) {
  return document.body.querySelector(
    `.agent-list [data-sortable-key="${agentId}"] button.agent-item`,
  );
}

function openRowMenu(row) {
  const event = new MouseEvent('contextmenu', {
    bubbles: true,
    cancelable: true,
    clientX: 40,
    clientY: 80,
  });
  row.dispatchEvent(event);
  flushSync();
  expect(event.defaultPrevented).toBe(true);
  return [...document.body.querySelectorAll('[role="menuitem"]')];
}

function menuLabels(items) {
  return items.map(
    (item) => item.querySelector('.context-menu__label').textContent,
  );
}

function pressMoveUp(target) {
  target.focus();
  target.dispatchEvent(
    new KeyboardEvent('keydown', {
      key: 'ArrowUp',
      altKey: true,
      bubbles: true,
      cancelable: true,
    }),
  );
}

function isBefore(first, second) {
  return Boolean(
    first.compareDocumentPosition(second) & Node.DOCUMENT_POSITION_FOLLOWING,
  );
}

// Mounted under an explicit coordinator, whose flush is what leaving the
// editor runs.
function mountUnderCoordinator() {
  const coordinator = createAutosaveCoordinator();
  const component = mount(AutosaveContextHost, {
    target: document.body,
    props: { component: AgentsView, coordinator },
  });
  flushSync();
  return { component, coordinator };
}

function hasButton(label) {
  return Array.from(document.body.querySelectorAll('button')).some(
    (button) => button.textContent.trim() === label,
  );
}

function setWorkspace(value) {
  const input = document.body.querySelector('#agent-workspace');
  input.value = value;
  input.dispatchEvent(new Event('input', { bubbles: true }));
  flushSync();
}

describe('AgentsView', () => {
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

  it('edits an explicitly bound profile outside the personal roster and never falls back to another Agent', async () => {
    const personal = baseAgent();
    let member = {
      ...personal,
      id: 'member',
      name: 'Reviewer',
      extension_owner: 'factory',
    };
    const expected = { id: member.id, expected_incarnation: member.created_at };
    const fallback = createAgentsRpcMock({ agents: [personal] });
    rpcMock.mockImplementation(async (method, params) => {
      if (method === 'agent.get') return { ...member };
      if (method === 'agent.update') {
        member = { ...member, name: params.name };
        return { ...member };
      }
      return fallback(method, params);
    });
    const readRelatedAgents = vi.fn(async (after) =>
      after
        ? {
            agents: [
              { id: 'worker', name: 'Worker', placement: { kind: 'helper' } },
            ],
            next_after: null,
          }
        : { agents: [], next_after: 'page-two' },
    );
    const props = reactiveProps({
      profile: {
        agentId: member.id,
        expectedIncarnation: member.created_at,
        readRelatedAgents,
      },
      agentsRefreshToken: 0,
      onAgentSelected: vi.fn(),
    });
    mountedComponent = mount(AgentsView, { target: document.body, props });
    await waitForCondition(
      () => document.querySelector('#agent-name')?.value === 'Reviewer',
    );
    expect(rpcMock).toHaveBeenCalledWith('agent.get', expected);
    expect(readRelatedAgents.mock.calls).toEqual([[null], ['page-two']]);
    await waitForCondition(() =>
      rpcMock.mock.calls.some(([method]) => method === 'agent.soul.get'),
    );
    expect(rpcMock).toHaveBeenCalledWith('agent.soul.get', expected);
    expect(document.querySelector('.agent-list')).toBeNull();
    expect(document.querySelector('#agent-placement')).toBeNull();
    expect(document.querySelector('#agent-model')).toBeTruthy();
    expect(hasButton(t('agents.rename.action'))).toBe(false);
    expect(hasButton(t('agents.delete'))).toBe(false);
    expect(props.onAgentSelected).not.toHaveBeenCalled();
    setTextInputValue('agent-name', 'Reviewer updated');
    await submitAgentForm();
    expect(getAgentUpdateCalls().at(-1)[1]).toMatchObject({
      ...expected,
      name: 'Reviewer updated',
    });
    member = { ...member, created_at: 'replacement' };
    props.agentsRefreshToken++;
    await waitForCondition(() =>
      document
        .querySelector('[role="alert"]')
        ?.textContent.includes(t('agents.profile.unavailable')),
    );
    expect(document.querySelector('#agent-name')).toBeNull();
    expect(document.querySelector('form.agent-detail-pane')).toBeNull();
  });

  it('shows the placement tree, reorders private siblings only, and names them before deleting the owner', async () => {
    localStorage.clear();
    const agents = [
      baseAgent(),
      {
        ...baseAgent(),
        id: 'child',
        name: 'Child',
        placement: { kind: 'private', owner_id: 'alpha', orphaned: false },
      },
      { ...baseAgent(), id: 'bravo', name: 'Bravo' },
      {
        ...baseAgent(),
        id: 'sibling',
        name: 'Sibling',
        placement: { kind: 'private', owner_id: 'alpha', orphaned: false },
      },
      {
        ...baseAgent(),
        id: 'helper',
        name: 'Helper',
        placement: { kind: 'helper' },
      },
      {
        ...baseAgent(),
        id: 'personal-child',
        name: 'Personal child',
        placement: {
          kind: 'private',
          owner_id: 'factory-leader',
          orphaned: false,
        },
      },
    ];
    rpcMock.mockImplementation(createAgentsRpcMock({ agents }));
    mountedComponent = mount(AgentsView, {
      target: document.body,
      props: { sharedSelectedAgentId: 'child' },
    });
    await waitForCondition(() => agentButton('sibling'));
    expect(listedAgentIds()).toEqual(['alpha', 'child', 'sibling', 'bravo']);
    expect(agentButton('helper')).toBeNull();
    pressMoveUp(agentButton('sibling'));
    await waitForCondition(() =>
      rpcMock.mock.calls.some(([method]) => method === 'agent.reorder'),
    );
    expect(
      rpcMock.mock.calls.filter(([method]) => method === 'agent.reorder'),
    ).toHaveLength(1);
    expect(
      rpcMock.mock.calls.find(([method]) => method === 'agent.reorder')[1]
        .agent_ids,
    ).toEqual([
      'alpha',
      'sibling',
      'bravo',
      'child',
      'helper',
      'personal-child',
    ]);
    document.querySelector('.agent-placement-helper-toggle').click();
    await waitForCondition(() =>
      expect(agentButton('personal-child')).toBeTruthy(),
    );
    agentButton('personal-child').click();
    await waitForCondition(() =>
      expect(agentButton('personal-child').classList.contains('active')).toBe(
        true,
      ),
    );
    expect(agentButton('factory-leader')).toBeNull();
    const menu = openRowMenu(agentButton('alpha'));
    menu
      .find((item) => item.textContent.includes(t('agents.menu.delete')))
      .click();
    flushSync();
    const dialog = getDialog(t('agents.deleteConfirmTitle', { name: 'Alpha' }));
    expect(dialog.textContent).toContain('Child');
    expect(dialog.textContent).toContain('Sibling');
  });

  it('locks all Used by chips while writing a Helper grant and keeps the caller wildcard', async () => {
    const agents = [
      baseAgent(),
      { ...baseAgent(), id: 'bravo', name: 'Bravo' },
      {
        ...baseAgent(),
        id: 'helper',
        name: 'Helper',
        placement: { kind: 'helper' },
      },
    ];
    const write = Promise.withResolvers();
    rpcMock.mockImplementation(
      createAgentsRpcMock({
        agents,
        agentUpdate: async (params) => {
          await write.promise;
          const index = agents.findIndex((agent) => agent.id === params.id);
          agents[index] = {
            ...agents[index],
            tools: { subagent: { allowed_agents: params.subagent_allow } },
          };
          return agents[index];
        },
      }),
    );
    mountedComponent = mount(AgentsView, {
      target: document.body,
      props: { sharedSelectedAgentId: 'helper' },
    });
    await waitForCondition(() =>
      document.querySelector('[aria-labelledby="agent-used-by-group"]'),
    );
    // The header names a non-chat Placement as a chip.
    expect(
      document.querySelector('[data-testid="agent-placement-chip"]')
        .textContent,
    ).toContain(t('agents.placement.helper'));
    const group = document.querySelector(
      '[aria-labelledby="agent-used-by-group"]',
    );
    const [alpha, bravo] = group.querySelectorAll('[role="checkbox"]');
    alpha.click();
    try {
      await waitForCondition(() => getAgentUpdateCalls().length === 1);
      expect(alpha.disabled).toBe(true);
      expect(bravo.disabled).toBe(true);
      bravo.click();
      expect(getAgentUpdateCalls()).toHaveLength(1);
      expect(getAgentUpdateCalls()[0][1]).toEqual({
        id: 'alpha',
        expected_incarnation: baseAgent().created_at,
        subagent_allow: ['*', 'helper'],
      });
    } finally {
      write.resolve();
    }
    await waitForCondition(() => !alpha.disabled);
    expect(bravo.disabled).toBe(false);
    expect(alpha.getAttribute('aria-checked')).toBe('true');
  });

  it('confirms lost literal grants before moving an Agent to Private', async () => {
    const agents = [
      baseAgent(),
      { ...baseAgent(), id: 'bravo', name: 'Bravo' },
      {
        ...baseAgent(),
        id: 'charlie',
        name: 'Charlie',
        tools: { subagent: { allowed_agents: ['alpha'] } },
      },
    ];
    rpcMock.mockImplementation(
      createAgentsRpcMock({
        agents,
        agentUpdate: (params) => {
          const index = agents.findIndex((agent) => agent.id === params.id);
          agents[index] = { ...agents[index], ...params };
          return agents[index];
        },
      }),
    );
    mountedComponent = mount(AgentsView, { target: document.body });
    // Placement is a row of the closed Workspace & advanced block; an
    // In chat Agent shows no chip in the header.
    await waitForCondition(() =>
      document.querySelector('.agents-view__advanced .s-disclosure-btn'),
    );
    expect(
      document.querySelector('[data-testid="agent-placement-chip"]'),
    ).toBeNull();
    expect(document.getElementById('agent-detail-advanced-block').hidden).toBe(
      true,
    );
    document.querySelector('.agents-view__advanced .s-disclosure-btn').click();
    await waitForCondition(() => document.getElementById('agent-placement'));
    chooseSegment('agent-placement', t('agents.placement.privateShort'));
    await flushAsyncUpdates();
    expect(getAgentUpdateCalls()).toHaveLength(0);
    const dialog = document.querySelector('[role="dialog"]');
    expect(dialog.textContent).toContain('Charlie');
    getButton(t('common.confirm')).click();
    await waitForCondition(() => getAgentUpdateCalls().length === 1);
    expect(getAgentUpdateCalls()[0][1]).toEqual({
      id: 'alpha',
      expected_incarnation: baseAgent().created_at,
      placement: { kind: 'private', owner_id: 'bravo' },
    });
  });

  it('places shared defaults before the roster and returns from them to the same mounted Agent editor', async () => {
    rpcMock.mockImplementation(createAgentsRpcMock());
    mountedComponent = mount(AgentsView, { target: document.body });
    flushSync();
    await waitForCondition(() => document.querySelector('#agent-name'));
    const model = document.querySelector('#agent-model');
    expect(isBefore(document.querySelector('#agent-name'), model)).toBe(true);

    const entry = document.querySelector('.agent-list-defaults button');
    expect(isBefore(entry, document.querySelector('.agent-list-scroll'))).toBe(
      true,
    );
    entry.click();
    flushSync();
    await waitForCondition(
      () =>
        document.querySelector('#settings-defaults-model') &&
        document.querySelector('#agent-shared-compaction'),
    );
    expect(document.querySelector('.agent-editor-host').hidden).toBe(true);
    expect(document.querySelector('.agent-shared-pane').hidden).toBe(false);
    expect(
      document
        .querySelector('.agent-shared-content')
        .contains(document.querySelector('.agent-shared-title')),
    ).toBe(true);
    // Compaction modes are rows of the open section, not behind a disclosure.
    const compaction = document.querySelector('#agent-shared-compaction');
    expect(compaction.closest('[hidden]')).toBeNull();
    const modes = compaction.querySelectorAll('input[type="radio"]');
    expect(Array.from(modes, (input) => input.value)).toEqual([
      'continuation',
      'summary_tail',
    ]);
    expect(
      isBefore(modes[0], compaction.querySelector('[role="switch"]')),
    ).toBe(true);

    document.querySelector('.agent-item').click();
    flushSync();
    expect(document.querySelector('.agent-editor-host').hidden).toBe(false);
    expect(document.querySelector('#agent-model')).toBe(model);
  });

  it('keeps an invalid shared Compaction limit pending until it is cleared', async () => {
    const handler = createAgentsRpcMock();
    const settings = {
      compaction: {
        enabled: true,
        trigger: { type: 'context_ratio', threshold: 0.8, tokens: 20000 },
        strategy: { type: 'continuation' },
      },
    };
    rpcMock.mockImplementation((method, params) => {
      if (method === 'settings.get') return settings;
      if (method === 'settings.update')
        return { compaction: params.compaction };
      return handler(method, params);
    });
    mountedComponent = mount(AgentsView, {
      target: document.body,
      props: { navigation: createStandaloneNavigation(['~defaults']) },
    });
    const selector = '#settings-compaction-max-tokens';
    await waitForCondition(() => document.querySelector(selector));
    const input = document.querySelector(selector);
    expect(input.value).toBe('20000');
    vi.useFakeTimers();
    async function edit(value) {
      input.value = value;
      input.dispatchEvent(new Event('input', { bubbles: true }));
      flushSync();
      await vi.advanceTimersByTimeAsync(800);
      return rpcMock.mock.calls.filter(
        ([method]) => method === 'settings.update',
      );
    }
    expect(await edit('0')).toEqual([]);
    const calls = await edit('');
    expect(calls).toHaveLength(1);
    expect(calls[0][1].compaction.trigger).toEqual({
      type: 'context_ratio',
      threshold: 0.8,
    });
  });

  it('saves the shared approval default only when the switch stays changed', async () => {
    const handler = createAgentsRpcMock();
    const settings = { permissions: { refuse_approvals: true } };
    rpcMock.mockImplementation((method, params) => {
      if (method === 'settings.get') return settings;
      if (method === 'settings.update')
        return { permissions: params.permissions };
      return handler(method, params);
    });
    mountedComponent = mount(AgentsView, {
      target: document.body,
      props: { navigation: createStandaloneNavigation(['~defaults']) },
    });
    const selector = `[role="switch"][aria-label="${t('permissions.refuseApprovals.default')}"]`;
    await waitForCondition(() => document.querySelector(selector));
    const toggle = document.querySelector(selector);
    expect(toggle.getAttribute('aria-checked')).toBe('true');
    vi.useFakeTimers();
    toggle.click();
    flushSync();
    toggle.click();
    flushSync();
    await vi.advanceTimersByTimeAsync(800);
    expect(
      rpcMock.mock.calls.filter(([method]) => method === 'settings.update'),
    ).toEqual([]);
    toggle.click();
    flushSync();
    await vi.advanceTimersByTimeAsync(800);
    expect(
      rpcMock.mock.calls.filter(([method]) => method === 'settings.update'),
    ).toEqual([
      [
        'settings.update',
        { permissions: { refuse_approvals: false }, base: settings },
      ],
    ]);
  });

  it('reloads authoritative inherited values after saving shared defaults without changing Agent overrides', async () => {
    const handler = createAgentsRpcMock();
    let savedTemperature = 0.4;
    rpcMock.mockImplementation(async (method, params) => {
      if (method === 'settings.get')
        return { defaults: { agent: { temperature: savedTemperature } } };
      if (method === 'settings.update') {
        savedTemperature = params.defaults.agent.temperature;
        return { defaults: { agent: params.defaults.agent } };
      }
      if (method === 'agent.list')
        return {
          agents: [
            {
              ...baseAgent(),
              temperature: null,
              effective: {
                temperature: {
                  value: savedTemperature,
                  source: 'global_default',
                },
              },
            },
          ],
        };
      return handler(method, params);
    });
    mountedComponent = mount(AgentsView, { target: document.body });
    flushSync();
    await waitForCondition(() => document.querySelector('#agent-name'));
    document.querySelector('.agent-list-defaults button').click();
    flushSync();
    await waitForCondition(() =>
      document.querySelector('#settings-defaults-temperature'),
    );
    const temperature = document.querySelector(
      '#settings-defaults-temperature',
    );
    temperature.value = '0.73';
    temperature.dispatchEvent(new Event('input', { bubbles: true }));
    flushSync();
    document
      .querySelector('[data-settings-section="defaults"] .save-status button')
      .click();
    await waitForCondition(() => savedTemperature === 0.73);
    await flushAsyncUpdates();
    document.querySelector('.agent-item').click();
    flushSync();
    expect(document.querySelector('#agent-temperature').value).toBe('');
    expect(document.querySelector('#agent-sampling').textContent).toContain(
      '0.73',
    );
    expect(getAgentUpdateCalls()).toHaveLength(0);
  });

  it('preserves independently saved shared defaults when save responses arrive out of order', async () => {
    const handler = createAgentsRpcMock();
    const settings = {
      defaults: { agent: { temperature: 0.4, allowed_skills: ['*'] } },
    };
    let finishModelSave;
    let skillsSaved = false;
    rpcMock.mockImplementation(async (method, params) => {
      if (method === 'settings.get') return structuredClone(settings);
      if (method !== 'settings.update') return handler(method, params);
      Object.assign(settings.defaults.agent, params.defaults.agent);
      const saved = structuredClone(settings);
      if ('temperature' in params.defaults.agent)
        await new Promise((resolve) => (finishModelSave = resolve));
      else skillsSaved = true;
      return saved;
    });
    mountedComponent = mount(AgentsView, {
      target: document.body,
      props: { navigation: createStandaloneNavigation(['~defaults']) },
    });
    flushSync();
    await waitForCondition(() =>
      document.querySelector('#settings-defaults-temperature'),
    );

    setTextInputValue('settings-defaults-temperature', '0.73');
    document
      .querySelector('[data-settings-section="defaults"] .save-status button')
      .click();
    await waitForCondition(() => finishModelSave);
    openSimpleDropdown('agent-access-defaults-skills');
    const noSkills = t('agents.shared.skillsNone');
    selectSimpleOption('agent-access-defaults-skills', noSkills);
    document
      .querySelector(
        '[data-settings-section="tool_access"] .save-status button',
      )
      .click();
    await waitForCondition(() => skillsSaved);
    await flushAsyncUpdates();
    finishModelSave();
    await flushAsyncUpdates();

    expect(getSimpleRoot('agent-access-defaults-skills').textContent).toContain(
      noSkills,
    );
    expect(textInputValue('settings-defaults-temperature')).toBe('0.73');
    expect(
      rpcMock.mock.calls.filter(([method]) => method === 'settings.update'),
    ).toHaveLength(2);
  });

  it('saves pending access defaults, previews changed personal Agents, and applies to checked ones', async () => {
    const targetAccess = { mode: 'selected', allowed: ['bash'] };
    const settings = {
      defaults: {
        agent: {
          tool_access: { mode: 'selected', allowed: ['bash', 'read'] },
          allowed_skills: ['*'],
        },
      },
    };
    const agents = [
      {
        ...baseAgent(),
        id: 'alpha',
        name: 'Alpha',
        tool_access: { mode: 'selected', allowed: ['bash'], denied: ['read'] },
        allowed_skills: [],
      },
      {
        ...baseAgent(),
        id: 'beta',
        name: 'Beta',
        tool_access: { mode: 'all' },
        allowed_skills: ['*'],
      },
      {
        ...baseAgent(),
        id: 'same',
        name: 'Same',
        tool_access: targetAccess,
        allowed_skills: [],
      },
      {
        ...baseAgent(),
        id: 'librarian',
        name: 'Librarian',
        builtin: 'librarian',
        tool_access: { mode: 'selected', allowed: ['read'] },
        allowed_skills: [],
      },
    ];
    const handler = createAgentsRpcMock({
      agents,
      tools: [
        { name: 'bash', description: 'Run shell.' },
        { name: 'read', description: 'Read files.' },
      ],
    });
    rpcMock.mockImplementation(async (method, params) => {
      if (method === 'settings.get') return structuredClone(settings);
      if (method === 'settings.update') {
        Object.assign(settings.defaults.agent, params.defaults.agent);
        return structuredClone(settings);
      }
      if (method === 'agent.apply_access_defaults') {
        return { updated: params.agent_ids.map((id) => ({ id })) };
      }
      return handler(method, params);
    });

    mountedComponent = mount(AgentsView, {
      target: document.body,
      props: { navigation: createStandaloneNavigation(['~defaults']) },
    });
    flushSync();
    await waitForCondition(() =>
      document.querySelector(
        '[data-settings-section="tool_access"] [data-tool-name="read"][data-tool-access-toggle]',
      ),
    );

    // Edit both Tools and Skills without manually saving first.
    document
      .querySelector(
        '[data-settings-section="tool_access"] [data-tool-name="read"][data-tool-access-toggle]',
      )
      .click();
    flushSync();
    openSimpleDropdown('agent-access-defaults-skills');
    selectSimpleOption(
      'agent-access-defaults-skills',
      t('agents.shared.skillsNone'),
    );

    getButton(t('agents.shared.applyToAgents')).click();
    flushSync();
    await waitForCondition(() =>
      document.body.querySelector('.apply-agent-access__list'),
    );

    // Pending defaults were saved before previewing.
    expect(
      rpcMock.mock.calls.filter(([method]) => method === 'settings.update'),
    ).toHaveLength(1);

    const dialog = document.body.querySelector('[role="dialog"]');
    const items = [...dialog.querySelectorAll('.apply-agent-access__item')];
    expect(items).toHaveLength(2);
    expect(
      items[0].querySelector('.apply-agent-access__diff').textContent.trim(),
    ).toBe(
      t('agents.shared.applyToolsDelta', {
        changes: t('agents.shared.applyToolDenialsRemoved', { tools: 'read' }),
      }),
    );
    expect(dialog.textContent).toContain('Alpha');
    expect(dialog.textContent).toContain('Beta');
    expect(dialog.textContent).not.toContain('Same');
    expect(dialog.textContent).not.toContain('Librarian');
    expect(dialog.textContent).toContain(t('agents.shared.applyUnchangedOne'));

    // Uncheck Beta and apply only to Alpha.
    items[1].querySelector('[role="checkbox"]').click();
    flushSync();
    getButton(t('agents.shared.applyConfirmOne')).click();
    flushSync();
    await waitForCondition(() =>
      rpcMock.mock.calls.some(
        ([method]) => method === 'agent.apply_access_defaults',
      ),
    );
    await flushAsyncUpdates();

    expect(
      rpcMock.mock.calls.find(
        ([method]) => method === 'agent.apply_access_defaults',
      )[1],
    ).toEqual({
      agent_ids: ['alpha'],
      tool_access: targetAccess,
      allowed_skills: [],
    });
    expect(document.body.querySelector('[role="dialog"]')).toBeNull();
  });

  it('opens shared defaults at the Compaction section its place names', async () => {
    rpcMock.mockImplementation(createAgentsRpcMock());
    // jsdom has no layout, so the scroll target is recorded instead.
    const scrolled = [];
    Element.prototype.scrollIntoView = function () {
      scrolled.push(this);
    };
    try {
      mountedComponent = mount(AgentsView, {
        target: document.body,
        props: {
          navigation: createStandaloneNavigation(['~defaults', 'compaction']),
        },
      });
      flushSync();
      await waitForCondition(() => scrolled.length > 0);
      expect(document.querySelector('.agent-shared-pane').hidden).toBe(false);
      expect(scrolled).toEqual([
        document.querySelector('[data-settings-section="compaction"]'),
      ]);
    } finally {
      delete Element.prototype.scrollIntoView;
    }
  });

  it('shows the Agent its place names, steps on list choices and corrects an unknown place', async () => {
    const agents = [
      baseAgent(),
      { ...baseAgent(), id: 'bravo', name: 'Bravo' },
    ];
    rpcMock.mockImplementation(createAgentsRpcMock({ agents }));
    const onAgentSelected = vi.fn();
    const navigation = createStandaloneNavigation();
    mountedComponent = mount(AgentsView, {
      target: document.body,
      props: { navigation, onAgentSelected, sharedSelectedAgentId: 'bravo' },
    });
    flushSync();

    // The empty place shows the shared selected Agent and names it.
    await waitForCondition(() => navigation.place[0] === 'bravo', 100);
    expect(textInputValue('agent-id')).toBe('bravo');
    expect(onAgentSelected).toHaveBeenLastCalledWith(
      expect.objectContaining({ id: 'bravo' }),
    );

    getAgentButton('Alpha').click();
    flushSync();
    expect(navigation.place).toEqual(['alpha']);
    expect(textInputValue('agent-id')).toBe('alpha');
    expect(onAgentSelected).toHaveBeenLastCalledWith(
      expect.objectContaining({ id: 'alpha' }),
    );

    document.querySelector('.agent-list-defaults button').click();
    flushSync();
    expect(navigation.place).toEqual(['~defaults']);
    await waitForCondition(() => document.querySelector('.agent-shared-title'));
    getButton(t('agents.shared.back')).click();
    flushSync();
    expect(navigation.place).toEqual(['alpha']);
    expect(document.querySelector('.agent-editor-host').hidden).toBe(false);

    // The System Prompt row shows the System Prompt editor in place of the
    // Agent; a list choice returns to that Agent.
    getButton(t('systemPrompt.title')).click();
    flushSync();
    expect(navigation.place[0]).toBe('~system-prompt');
    expect(document.querySelector('.agent-editor-host').hidden).toBe(true);
    await vi.dynamicImportSettled();
    flushSync();
    expect(document.querySelector('.agent-shared-pane .sp-view')).toBeTruthy();
    getAgentButton('Alpha').click();
    flushSync();
    expect(navigation.place).toEqual(['alpha']);
    expect(document.querySelector('.sp-view')).toBeNull();
    expect(document.querySelector('.agent-editor-host').hidden).toBe(false);

    // A place naming an Agent the roster does not know yet (the App remaps
    // the place after a rename elsewhere) is read once more and shown.
    const rosterReads = () =>
      rpcMock.mock.calls.filter(([method]) => method === 'agent.list').length;
    let readsBefore = rosterReads();
    agents[0] = { ...agents[0], id: 'researcher' };
    navigation.replace(['researcher']);
    flushSync();
    await waitForCondition(() => textInputValue('agent-id') === 'researcher');
    expect(navigation.place).toEqual(['researcher']);
    expect(rosterReads()).toBe(readsBefore + 1);

    // An Agent the read does not find leaves the shown one and corrects the
    // entry.
    readsBefore = rosterReads();
    navigation.navigate(['ghost']);
    flushSync();
    await waitForCondition(() => navigation.place[0] === 'researcher', 100);
    expect(rosterReads()).toBe(readsBefore + 1);
    expect(textInputValue('agent-id')).toBe('researcher');
  });

  it('keeps the Agent on one page while local disclosures preserve edited fields', async () => {
    rpcMock.mockImplementation(createAgentsRpcMock());
    mountedComponent = mount(AgentsView, { target: document.body });
    flushSync();
    await waitForCondition(() => document.querySelector('#agent-name'));
    const name = document.querySelector('#agent-name');
    setTextInputValue('agent-name', 'Draft name');
    expect(document.querySelector('[role="tablist"]')).toBeNull();
    for (const topic of ['overview', 'behavior', 'access']) {
      expect(
        document.querySelector('#agent-detail-panel-' + topic).hidden,
      ).toBe(false);
    }
    const advanced = document.querySelector('#agent-detail-advanced-block');
    expect(advanced.hidden).toBe(true);
    document
      .querySelector('[aria-controls="agent-detail-advanced-block"]')
      .click();
    flushSync();
    expect(advanced.hidden).toBe(false);
    expect(document.querySelector('#agent-name')).toBe(name);
    expect(name.value).toBe('Draft name');
    expect(
      document.querySelector('.agent-detail-scroll .agent-identity'),
    ).not.toBeNull();
  });

  it('reports model and Project catalog load failures in their sections', async () => {
    const handler = createAgentsRpcMock({ tools: [{ name: 'records' }] });
    rpcMock.mockImplementation(async (method, params) => {
      if (method === 'connection.list') {
        throw new Error('connection catalog failed');
      }
      if (method === 'project.list') {
        throw new Error('projects offline');
      }
      return handler(method, params);
    });

    mountedComponent = mount(AgentsView, { target: document.body });
    flushSync();

    await waitForCondition(
      () =>
        document.body.textContent.includes('connection catalog failed') &&
        document.querySelector('.agents-view__catalog-error'),
      100,
    );
    expect(
      document.querySelector('.agents-view__catalog-error').textContent,
    ).toContain('projects offline');
    expect(
      document.querySelector(
        '[data-tool-name="records"][data-tool-access-toggle]',
      ),
    ).toBeTruthy();
    await openSearchableDropdown('agent-model');
    expect(searchableOptionLabels('agent-model')).not.toContain(
      'openai/gpt-5.2',
    );
  });

  it.each(['tool.list', 'skill.inventory', 'model.list'])(
    'retries only the failed %s catalog and keeps the others usable',
    async (failed) => {
      const handler = createAgentsRpcMock({ tools: [{ name: 'records' }] });
      let reject = true;
      rpcMock.mockImplementation(async (method, params) => {
        if (method === failed && reject) throw new Error('catalog offline');
        return handler(method, params);
      });
      mountedComponent = mount(AgentsView, { target: document.body });
      const tools = () =>
        document.querySelector(
          '[data-tool-name="records"][data-tool-access-toggle]',
        );
      await waitForCondition(() =>
        document.body.textContent.includes('catalog offline'),
      );
      expect(Boolean(tools())).toBe(failed !== 'tool.list');
      const before = rpcMock.mock.calls.length;
      reject = false;
      getButton(t('common.retry')).click();
      await waitForCondition(
        () => !document.body.textContent.includes('catalog offline'),
      );
      expect(tools()).toBeTruthy();
      expect(
        rpcMock.mock.calls
          .slice(before)
          .map(([method]) => method)
          .filter((method) =>
            ['model.list', 'tool.list', 'skill.inventory'].includes(method),
          ),
      ).toEqual([failed]);
      expect(getAgentUpdateCalls()).toHaveLength(0);
    },
  );

  it('shows only the model name in the inset agent list row', async () => {
    rpcMock.mockImplementation(createAgentsRpcMock());

    mountedComponent = mount(AgentsView, { target: document.body });
    flushSync();

    await waitForCondition(() => listedAgentIds().includes('alpha'), 100);

    const agentItem = document.body.querySelector('button.agent-item');
    expect(agentItem.classList.contains('secondary-list__item')).toBe(true);
    expect(agentItem.querySelector('.agent-item-sub').textContent.trim()).toBe(
      'gpt-5.2',
    );
    expect(
      agentItem.closest('.agent-list-row').querySelector('.agent-item'),
    ).toBe(agentItem);

    // The row's details card gives the complete Model and the id.
    document.body.dispatchEvent(
      new KeyboardEvent('keydown', { key: 'Tab', bubbles: true }),
    );
    agentItem.focus();
    const card = document.getElementById('app-tooltip');
    expect(card.querySelector('.app-tooltip__title').textContent).toBe('Alpha');
    const rows = Object.fromEntries(
      [...card.querySelectorAll('dt')].map((term) => [
        term.textContent,
        term.nextElementSibling.textContent,
      ]),
    );
    expect(rows[t('agents.form.model')]).toBe('openai/gpt-5.2');
    expect(rows[t('agents.details.id')]).toBe('alpha');
    expect(card.dataset.floatingSide).toBe('right');
  });

  it('edits SOUL.md in its own dialog and offers the current file after a conflicting change', async () => {
    const souls = new Map();
    rpcMock.mockImplementation(
      createAgentsRpcMock({ soul: '# Alpha\n\nCalm and precise.\n', souls }),
    );
    const props = reactiveProps({ agentsRefreshToken: 0 });
    mountedComponent = mount(AgentsView, { target: document.body, props });
    flushSync();

    const soulRow = () => document.body.querySelector('.agent-soul');
    const stats = () => soulRow()?.querySelector('.agent-soul__stats');
    await waitForCondition(() => stats()?.textContent.includes('3 lines'), 100);

    const editSoul = async () => {
      const reads = () =>
        rpcMock.mock.calls.filter(([method]) => method === 'agent.soul.get')
          .length;
      const before = reads();
      const edit = soulRow().querySelector('button:not(.info-hint)');
      edit.click();
      edit.click();
      await waitForCondition(
        () => document.getElementById('agent-soul-content'),
        100,
      );
      expect(reads()).toBe(before + 1);
    };
    const save = () =>
      getDialog(t('agents.soul.editorTitle', { name: 'Alpha' }))
        .querySelector('.btn-primary')
        .click();

    await editSoul();
    setTextInputValue('agent-soul-content', '# Alpha\n\nCurious.\nBrief.\n');
    save();
    await waitForCondition(
      () => !document.getElementById('agent-soul-content'),
      100,
    );
    expect(rpcMock).toHaveBeenCalledWith('agent.soul.set', {
      id: 'alpha',
      expected_incarnation: baseAgent().created_at,
      content: '# Alpha\n\nCurious.\nBrief.\n',
      revision: 'r1',
    });
    expect(stats().textContent).toContain('4 lines');

    // The Agent rewrites its SOUL.md while the user edits it.
    await editSoul();
    souls.set('alpha', { content: 'Written by Alpha.', revision: 'r9' });
    setTextInputValue('agent-soul-content', 'Stale edit');
    save();
    await waitForCondition(() => hasButton(t('agents.soul.conflictLoad')), 100);
    expect(souls.get('alpha').content).toBe('Written by Alpha.');
    expect(stats().textContent).toContain('1 line');
    // A shortcut cannot resubmit a stale revision during conflict resolution.
    const beforeShortcut = rpcMock.mock.calls.length;
    document.getElementById('agent-soul-content').dispatchEvent(
      new KeyboardEvent('keydown', {
        key: 's',
        ctrlKey: true,
        bubbles: true,
      }),
    );
    expect(rpcMock.mock.calls).toHaveLength(beforeShortcut);

    getButton(t('agents.soul.conflictLoad')).click();
    flushSync();
    expect(document.getElementById('agent-soul-content').value).toBe(
      'Written by Alpha.',
    );
    expect(hasButton(t('agents.soul.conflictLoad'))).toBe(false);

    // An outside change while the sheet is open refreshes the row on close.
    souls.set('alpha', { content: 'Later\nversion', revision: 'r10' });
    props.agentsRefreshToken++;
    await flushAsyncUpdates();
    expect(textInputValue('agent-soul-content')).toBe('Written by Alpha.');
    getDialog(t('agents.soul.editorTitle', { name: 'Alpha' }))
      .querySelector('.modal-footer .btn-secondary')
      .click();
    await waitForCondition(() => stats().textContent.includes('2 lines'), 100);
  });

  it('opens Add as a compact modal and sends selected create payload', async () => {
    const agents = [
      baseAgent(),
      { ...baseAgent(), id: 'charlie', name: 'Charlie' },
    ];

    rpcMock.mockImplementation(
      createAgentsRpcMock({
        agents,
        connections: [
          usableConnection('openai:subscription', 'openai', 'ChatGPT Plus/Pro'),
          usableConnection('openai:api-key', 'openai', 'API Key'),
          usableConnection('anthropic:api-key', 'anthropic', 'API Key'),
        ],
        agentUpdate: (params, method) => {
          if (method === 'agent.create') {
            const createdAgent = {
              ...baseAgent(),
              ...params,
              current_session_id: 'session-saved',
            };
            agents.push(createdAgent);
            return createdAgent;
          }

          return { ...baseAgent(), ...params };
        },
      }),
    );

    const navigation = createStandaloneNavigation();
    mountedComponent = mount(AgentsView, {
      target: document.body,
      props: { navigation },
    });
    flushSync();

    await waitForCondition(() => listedAgentIds().includes('alpha'), 100);

    getButtonByAriaLabel('Create agent').click();
    flushSync();

    const modal = getDialog(t('agents.create'));
    expect(modal.querySelector('#agent-create-id')).toBeTruthy();
    expect(modal.querySelector('#agent-create-name')).toBeTruthy();
    expect(modal.querySelector('#agent-create-model')).toBeTruthy();
    expect(modal.querySelector('#agent-create-thinking-effort')).toBeTruthy();
    const placementTrigger = modal.querySelector('#agent-create-placement');
    expect(
      document
        .getElementById('agent-create-placement-label')
        .textContent.trim(),
    ).toBe(t('agents.placement.title'));
    expect(placementTrigger.getAttribute('aria-labelledby')).toContain(
      'agent-create-placement-label',
    );
    openSimpleDropdown('agent-create-placement');
    selectSimpleOption('agent-create-placement', t('agents.placement.private'));
    const ownerTrigger = modal.querySelector('#agent-create-owner');
    expect(
      document.getElementById('agent-create-owner-label').textContent.trim(),
    ).toBe(t('agents.placement.owner'));
    expect(ownerTrigger.getAttribute('aria-labelledby')).toContain(
      'agent-create-owner-label',
    );
    openSimpleDropdown('agent-create-owner');
    selectSimpleOption('agent-create-owner', 'Charlie');
    openSimpleDropdown('agent-create-placement');
    selectSimpleOption('agent-create-placement', t('agents.placement.private'));
    expect(ownerTrigger.textContent).toContain('Charlie');

    // Sampling stays with the inherited values; it is set in the editor.
    expect(modal.querySelector('input[inputmode="decimal"]')).toBeNull();
    expect(modal.querySelector('#agent-fallback-model')).toBeNull();
    expect(modal.querySelector('[aria-label^="Toggle tool "]')).toBeNull();
    expect(
      modal.querySelector('label[for="agent-create-id"] .form-field__required'),
    ).toBeTruthy();
    expect(
      modal.querySelector(
        'label[for="agent-create-name"] .form-field__required',
      ),
    ).toBeNull();

    setTextInputValueWithin(modal, 0, 'bravo');
    setTextInputValueWithin(modal, 1, 'Bravo');

    await openSearchableDropdown('agent-create-model');
    selectSearchableOption('agent-create-model', 'openai/gpt-5.2 (API Key)');

    openSimpleDropdown('agent-create-thinking-effort');
    selectSimpleOption('agent-create-thinking-effort', 'high');

    modal
      .querySelector('form')
      .dispatchEvent(new Event('submit', { bubbles: true, cancelable: true }));
    flushSync();
    expect(placementTrigger.disabled).toBe(true);
    expect(ownerTrigger.disabled).toBe(true);
    await waitForCondition(
      () => rpcMock.mock.calls.some((call) => call[0] === 'agent.create'),
      100,
    );

    const createCall = rpcMock.mock.calls.find(
      (call) => call[0] === 'agent.create',
    );
    expect(createCall[1]).toMatchObject({
      id: 'bravo',
      name: 'Bravo',
      placement: { kind: 'private', owner_id: 'charlie' },
      model: 'openai/gpt-5.2::api-key',
      thinking_effort: 'high',
    });
    expect(createCall[1]).not.toHaveProperty('temperature');
    expect(createCall[1]).not.toHaveProperty('top_p');

    await waitForCondition(() => listedAgentIds().includes('bravo'), 100);
    expect(document.body.querySelector('[role="dialog"]')).toBeNull();
    // Showing the created Agent is a step to its place.
    expect(navigation.place).toEqual(['bravo']);
    await waitForCondition(() => textInputValue('agent-id') === 'bravo', 100);
  });

  it('creates an Agent with full access over a restrictive shared default', async () => {
    const restrictive = { read: 'work_area', write: 'work_area' };
    rpcMock.mockImplementation(
      createAgentsRpcMock({
        permissionRulesDefault: restrictive,
        permissionRulesDefaultPreset: 'work_dir',
        settingsDefaults: { permission_rules: restrictive },
        agentUpdate: (params) => ({ ...baseAgent(), ...params }),
      }),
    );

    mountedComponent = mount(AgentsView, { target: document.body });
    flushSync();
    await waitForCondition(() => listedAgentIds().includes('alpha'), 100);

    getButtonByAriaLabel('Create agent').click();
    flushSync();
    await flushAsyncUpdates();

    const modal = getDialog(t('agents.create'));
    const preset = 'agent-create-permissions-profile';
    // Without a choice the new Agent uses the shared default.
    await waitForCondition(
      () =>
        triggerTextContent(getSimpleRoot(preset)) ===
        t('common.defaultOption', {
          label: t('permissions.profile.inherited'),
        }),
      100,
    );

    openSimpleDropdown(preset);
    selectSimpleOption(preset, t('permissions.preset.full_access'));
    await flushAsyncUpdates();
    expect(modal.textContent).toContain(t('permissions.preset.ignoresDefault'));

    setTextInputValueWithin(modal, 0, 'bravo');
    modal
      .querySelector('form')
      .dispatchEvent(new Event('submit', { bubbles: true, cancelable: true }));
    await waitForCondition(
      () => rpcMock.mock.calls.some((call) => call[0] === 'agent.create'),
      100,
    );

    const createCall = rpcMock.mock.calls.find(
      (call) => call[0] === 'agent.create',
    );
    expect(createCall[1].permission_profile).toBe('full_access');
    expect(createCall[1]).not.toHaveProperty('permission_rules');
  });

  it('keeps the current Agent selected while the Add modal is open and after cancelling it', async () => {
    rpcMock.mockImplementation(
      createAgentsRpcMock({
        agents: [baseAgent(), { ...baseAgent(), id: 'bravo', name: 'Bravo' }],
      }),
    );

    mountedComponent = mount(AgentsView, {
      target: document.body,
      props: { sharedSelectedAgentId: 'alpha' },
    });
    flushSync();

    await waitForCondition(() => textInputValue('agent-id') === 'alpha', 100);

    getButtonByAriaLabel('Create agent').click();
    flushSync();
    await flushAsyncUpdates(1);

    getDialog(t('agents.create'));
    expect(
      document.body.querySelector('button.agent-item.active').textContent,
    ).toContain('Alpha');
    expect(textInputValue('agent-id')).toBe('alpha');
    expect(textInputValue('agent-name')).toBe('Alpha');

    getButton(t('common.cancel')).click();
    flushSync();
    expect(document.body.querySelector('[role="dialog"]')).toBeNull();

    getAgentButton('Bravo').click();
    flushSync();
    await waitForCondition(() => textInputValue('agent-id') === 'bravo', 100);
    expect(textInputValue('agent-name')).toBe('Bravo');
  });

  it('uses the inherited Model ladder in the create modal and saves explicit levels', async () => {
    rpcMock.mockImplementation(
      createAgentsRpcMock({
        models: [
          {
            id: 'openai/gpt-5.2',
            provider_id: 'openai',
            model_id: 'gpt-5.2',
            name: 'GPT-5.2',
            capabilities: {
              tools: true,
              reasoning: {
                supported: true,
                mandatory: true,
                levels: ['high', 'xhigh'],
              },
            },
            context_window: 256000,
            effective_context_window: 256000,
          },
        ],
        settingsDefaults: { model: 'openai/gpt-5.2', thinking_effort: 'none' },
      }),
    );

    mountedComponent = mount(AgentsView, { target: document.body });
    flushSync();

    await waitForCondition(() => listedAgentIds().includes('alpha'), 100);

    getButtonByAriaLabel('Create agent').click();
    flushSync();
    await flushAsyncUpdates();

    // The three run fields default to the inherit state. The model inherit
    // option shows the global default fetched on open, marked "(default)".
    await waitForCondition(
      () =>
        triggerTextContent(getSearchableTrigger('agent-create-model')) ===
        t('common.defaultOption', { label: 'openai/gpt-5.2' }),
      100,
    );

    const defaultEffort = t('common.defaultOption', { label: 'high' });
    expect(
      document
        .getElementById('agent-create-thinking-effort')
        .textContent.trim(),
    ).toBe(defaultEffort);

    await openSearchableDropdown('agent-create-model');
    selectSearchableOption('agent-create-model', 'openai/gpt-5.2');
    await flushAsyncUpdates();
    openSimpleDropdown('agent-create-thinking-effort');
    expect(simpleOptionLabels('agent-create-thinking-effort')).toEqual([
      defaultEffort,
      'xhigh',
    ]);
    selectSimpleOption('agent-create-thinking-effort', 'xhigh');
    const modal = getDialog(t('agents.create'));
    setTextInputValueWithin(modal, 0, 'bravo');
    modal
      .querySelector('form')
      .dispatchEvent(new Event('submit', { bubbles: true, cancelable: true }));
    await waitForCondition(
      () => rpcMock.mock.calls.some(([method]) => method === 'agent.create'),
      100,
    );
    expect(
      rpcMock.mock.calls.find(([method]) => method === 'agent.create')[1],
    ).toMatchObject({
      model: 'openai/gpt-5.2::api-key',
      thinking_effort: 'xhigh',
    });
  });

  it('reorders agents with Alt+Arrow keys, keeps focus and persists the roster revision', async () => {
    const agents = [
      baseAgent(),
      { ...baseAgent(), id: 'bravo', name: 'Bravo' },
      { ...baseAgent(), id: 'charlie', name: 'Charlie' },
    ];
    rpcMock.mockImplementation(
      createAgentsRpcMock({ agents, orderRevision: 7 }),
    );

    mountedComponent = mount(AgentsView, {
      target: document.body,
      props: { sharedSelectedAgentId: 'alpha' },
    });
    flushSync();
    await waitForCondition(() => listedAgentIds().length === 3, 100);

    pressMoveUp(agentButton('charlie'));
    flushSync();

    await waitForCondition(
      () => rpcMock.mock.calls.some(([method]) => method === 'agent.reorder'),
      100,
    );
    expect(listedAgentIds()).toEqual(['alpha', 'charlie', 'bravo']);
    expect(
      rpcMock.mock.calls.find(([method]) => method === 'agent.reorder')[1],
    ).toEqual({
      agent_ids: ['alpha', 'charlie', 'bravo'],
      expected_revision: 7,
    });
    await waitForCondition(
      () => document.activeElement === agentButton('charlie'),
      100,
    );
  });

  it('reloads authoritative order and reports a failed reorder', async () => {
    const onToast = vi.fn();
    rpcMock.mockImplementation(
      createAgentsRpcMock({
        agents: [baseAgent(), { ...baseAgent(), id: 'bravo', name: 'Bravo' }],
        agentReorder: () => {
          throw new Error('Order changed in another window');
        },
      }),
    );

    mountedComponent = mount(AgentsView, {
      target: document.body,
      props: { onToast },
    });
    flushSync();
    await waitForCondition(() => listedAgentIds().length === 2, 100);

    pressMoveUp(agentButton('bravo'));
    flushSync();

    await waitForCondition(
      () =>
        onToast.mock.calls.length === 1 &&
        listedAgentIds().join(',') === 'alpha,bravo',
      100,
    );
    expect(onToast).toHaveBeenCalledWith({
      title: 'Order changed in another window',
      variant: 'error',
    });
  });

  it('keeps the confirmed Agent order after an older roster read finishes', async () => {
    const agents = [
      baseAgent(),
      { ...baseAgent(), id: 'bravo', name: 'Bravo' },
    ];
    const before = { agents, order_revision: 7 };
    const after = { agents: agents.toReversed(), order_revision: 8 };
    const staleRead = Promise.withResolvers();
    const roster = vi
      .fn()
      .mockResolvedValueOnce(before)
      .mockReturnValueOnce(staleRead.promise)
      .mockResolvedValue(after);
    const fallback = createAgentsRpcMock({ agentReorder: () => after });
    rpcMock.mockImplementation((method, params) =>
      method === 'agent.list' ? roster() : fallback(method, params),
    );
    const props = reactiveProps({ agentsRefreshToken: 0 });
    mountedComponent = mount(AgentsView, { target: document.body, props });
    await waitForCondition(() => listedAgentIds().length === 2);

    props.agentsRefreshToken += 1;
    await waitForCondition(() => roster.mock.calls.length === 2);
    pressMoveUp(agentButton('bravo'));
    await waitForCondition(() =>
      rpcMock.mock.calls.some(([method]) => method === 'agent.reorder'),
    );
    await flushAsyncUpdates();
    staleRead.resolve(before);
    await flushAsyncUpdates();

    expect(listedAgentIds()).toEqual(['bravo', 'alpha']);
    expect(roster).toHaveBeenCalledTimes(3);
  });

  it('keeps an Agent save when the reorder response still contains the old row', async () => {
    const alpha = baseAgent();
    const bravo = { ...alpha, id: 'bravo', name: 'Bravo' };
    const agents = [alpha, bravo];
    const reordered = Promise.withResolvers();
    rpcMock.mockImplementation(
      createAgentsRpcMock({
        agents,
        agentReorder: () => reordered.promise,
        agentUpdate: (params) => {
          const saved = { ...alpha, name: params.name };
          agents.splice(0, 2, bravo, saved);
          return saved;
        },
      }),
    );
    mountedComponent = mount(AgentsView, { target: document.body });
    await waitForCondition(() => listedAgentIds().length === 2);
    pressMoveUp(agentButton('bravo'));
    await waitForCondition(() =>
      rpcMock.mock.calls.some(([method]) => method === 'agent.reorder'),
    );
    setTextInputValue('agent-name', 'Updated');
    submitAgentForm();
    await waitForCondition(() =>
      agentButton('alpha').textContent.includes('Updated'),
    );
    reordered.resolve({ agents: [bravo, alpha], order_revision: 2 });
    await flushAsyncUpdates(12);
    expect(listedAgentIds()).toEqual(['bravo', 'alpha']);
    expect(textInputValue('agent-name')).toBe('Updated');
  });

  it('offers Open chat, Open in split view, Copy ID and a confirmed Delete on another Agent row', async () => {
    const onOpenChat = vi.fn();
    const onOpenInSplit = vi.fn();
    const onToast = vi.fn();
    const writeText = vi.fn().mockResolvedValue(undefined);
    Object.defineProperty(navigator, 'clipboard', {
      value: { writeText },
      configurable: true,
    });
    const navigation = createStandaloneNavigation(['alpha']);
    const agents = [
      baseAgent(),
      { ...baseAgent(), id: 'bravo', name: 'Bravo' },
    ];
    rpcMock.mockImplementation(createAgentsRpcMock({ agents }));
    const props = reactiveProps({
      navigation,
      onOpenChat,
      onOpenInSplit,
      onToast,
      agentsRefreshToken: 0,
    });
    mountedComponent = mount(AgentsView, {
      target: document.body,
      props,
    });
    flushSync();
    await waitForCondition(() => listedAgentIds().length === 2, 100);

    const more = agentButton('bravo').parentElement.querySelector(
      '[aria-haspopup="menu"]',
    );
    expect(more.getAttribute('aria-expanded')).toBe('false');
    more.click();
    flushSync();
    expect(more.getAttribute('aria-expanded')).toBe('true');
    let items = [...document.querySelectorAll('[role="menuitem"]')];
    expect(menuLabels(items)).toEqual([
      'Open chat',
      'Open in split view',
      'Copy ID',
      'New private Agent',
      'Delete…',
    ]);
    items[0].click();
    flushSync();
    expect(more.getAttribute('aria-expanded')).toBe('false');
    expect(onOpenChat).toHaveBeenCalledWith('bravo');
    items = openRowMenu(agentButton('bravo'));
    expect(more.getAttribute('aria-expanded')).toBe('true');
    items[1].click();
    expect(onOpenInSplit).toHaveBeenCalledWith('bravo');

    openRowMenu(agentButton('bravo'))[2].click();
    await waitForCondition(() => onToast.mock.calls.length === 1);
    expect(writeText).toHaveBeenCalledWith('bravo');
    expect(onToast).toHaveBeenCalledWith(
      expect.objectContaining({ variant: 'success' }),
    );

    // Cancelling the confirmation deletes nothing.
    openRowMenu(agentButton('bravo'))
      .find((item) => item.textContent.includes(t('agents.menu.delete')))
      .click();
    flushSync();
    getButton(t('common.cancel')).click();
    flushSync();
    expect(document.body.querySelector('[role="dialog"]')).toBeNull();

    openRowMenu(agentButton('bravo'))
      .find((item) => item.textContent.includes(t('agents.menu.delete')))
      .click();
    flushSync();
    getDialog(t('agents.deleteConfirmTitle', { name: 'Bravo' }));
    agents[1] = { ...agents[1], created_at: 'replacement' };
    props.agentsRefreshToken++;
    await waitForCondition(
      () => !document.body.querySelector('[role="dialog"]'),
    );
    openRowMenu(agentButton('bravo'))
      .find((item) => item.textContent.includes(t('agents.menu.delete')))
      .click();
    flushSync();
    getButton(t('common.delete')).click();
    await waitForCondition(() => listedAgentIds().join() === 'alpha', 100);
    expect(
      rpcMock.mock.calls.filter(([method]) => method === 'agent.delete'),
    ).toEqual([
      ['agent.delete', { id: 'bravo', expected_incarnation: 'replacement' }],
    ]);
    // The shown Agent keeps its editor.
    expect(navigation.place).toEqual(['alpha']);
    expect(textInputValue('agent-name')).toBe('Alpha');

    items = openRowMenu(agentButton('alpha'));
    const lastDelete = items.find((item) =>
      item.textContent.includes(t('agents.menu.delete')),
    );
    expect(lastDelete.disabled).toBe(true);
    expect(lastDelete.textContent).toContain(t('agents.menu.lastAgent'));
  });

  it('confirms deleting the shown Agent from its editor, reports a refusal and then shows another Agent', async () => {
    const onToast = vi.fn();
    const navigation = createStandaloneNavigation(['alpha']);
    const agentDelete = vi.fn().mockRejectedValueOnce(
      Object.assign(new Error('cannot delete agent referenced by cron:c1'), {
        code: 'agent_in_use',
      }),
    );
    rpcMock.mockImplementation(
      createAgentsRpcMock({
        agents: [baseAgent(), { ...baseAgent(), id: 'bravo', name: 'Bravo' }],
        agentDelete,
      }),
    );
    mountedComponent = mount(AgentsView, {
      target: document.body,
      props: { navigation, onToast },
    });
    flushSync();
    await waitForCondition(() => textInputValue('agent-name') === 'Alpha', 100);

    const deleteFromEditor = async () => {
      getButton(t('agents.delete')).click();
      flushSync();
      getDialog(t('agents.deleteConfirmTitle', { name: 'Alpha' }));
      getButton(t('common.delete')).click();
      await flushAsyncUpdates();
    };

    await deleteFromEditor();
    await waitForCondition(() => onToast.mock.calls.length === 1);
    expect(onToast).toHaveBeenCalledWith({
      title: t('agents.deleteError'),
      message: t('agents.deleteInUse'),
      variant: 'error',
    });
    expect(listedAgentIds()).toEqual(['alpha', 'bravo']);

    // The dialog's permanent option skips the Archive.
    getButton(t('agents.delete')).click();
    flushSync();
    const dialog = getDialog(t('agents.deleteConfirmTitle', { name: 'Alpha' }));
    expect(dialog.textContent).toContain(t('archive.deleteNotice.kept'));
    [...dialog.querySelectorAll('[role="checkbox"]')]
      .find((box) =>
        box.textContent.includes(t('archive.deleteOption.permanent')),
      )
      .click();
    flushSync();
    expect(dialog.textContent).toContain(
      t('agents.deletePermanentConfirmTitle', { name: 'Alpha' }),
    );
    expect(dialog.textContent).toContain(t('agents.deletePermanentConfirm'));
    getButton(t('archive.deletePermanently')).click();
    await waitForCondition(() => navigation.place[0] === 'bravo', 100);
    expect(agentDelete).toHaveBeenLastCalledWith({
      id: 'alpha',
      expected_incarnation: baseAgent().created_at,
      permanent: true,
    });
    expect(onToast).toHaveBeenLastCalledWith({
      title: t('agents.deletedPermanently'),
      variant: 'success',
    });
    expect(listedAgentIds()).toEqual(['bravo']);
    expect(textInputValue('agent-name')).toBe('Bravo');
  });

  it('renames through an explicit confirmation flow and keeps the renamed Agent selected', async () => {
    const onAgentSelected = vi.fn();
    const onAgentsChanged = vi.fn();
    const navigation = createStandaloneNavigation(['alpha']);
    rpcMock.mockImplementation(createAgentsRpcMock());

    mountedComponent = mount(AgentsView, {
      target: document.body,
      props: { navigation, onAgentSelected, onAgentsChanged },
    });
    flushSync();
    await waitForCondition(() => textInputValue('agent-name') === 'Alpha', 100);
    onAgentSelected.mockClear();
    onAgentsChanged.mockClear();

    getButton(t('agents.rename.action')).click();
    flushSync();
    const dialog = getDialog(t('agents.rename.title'));
    setTextInputValueWithin(dialog, 0, 'researcher');
    dialog
      .querySelector('form')
      .dispatchEvent(new Event('submit', { bubbles: true, cancelable: true }));
    await flushAsyncUpdates();

    expect(rpcMock).toHaveBeenCalledWith('agent.rename', {
      id: 'alpha',
      new_id: 'researcher',
    });
    expect(textInputValue('agent-id')).toBe('researcher');
    expect(navigation.place).toEqual(['researcher']);
    expect(onAgentSelected).toHaveBeenCalledWith(
      expect.objectContaining({ id: 'researcher' }),
    );
    expect(onAgentsChanged).toHaveBeenCalledWith(
      [expect.objectContaining({ id: 'researcher' })],
      false,
    );
  });

  // Leaving the editor saves the change too, once the decision is made.
  it.each([
    ['saving', t('agents.workspaceMove.dontCopy'), false],
    ['leaving the editor', t('agents.workspaceMove.copy'), true],
  ])(
    'on %s, saves a Workspace change only after the "%s" decision',
    async (trigger, decision, copyIdentityFiles) => {
      const write = Promise.withResolvers();
      rpcMock.mockImplementation(
        createAgentsRpcMock({
          agentUpdate: async (params) => {
            await write.promise;
            return { ...baseAgent(), ...params };
          },
        }),
      );
      const mounted = mountUnderCoordinator();
      mountedComponent = mounted.component;
      await waitForCondition(
        () =>
          document.body.querySelector('#agent-workspace')?.value ===
          'C:/agents/alpha',
        100,
      );
      expect(
        document.body.querySelectorAll(
          '.agent-detail-pane label[for="agent-workspace"]',
        ),
      ).toHaveLength(1);

      setWorkspace('D:/agents/moved');
      expect(mounted.coordinator.hasPending()).toBe(true);
      let leaving = null;
      if (trigger === 'saving') {
        submitAgentForm();
      } else {
        leaving = mounted.coordinator.flushPending();
      }
      await waitForCondition(() => hasButton(decision));
      expect(getAgentUpdateCalls()).toHaveLength(0);

      getButton(decision).click();
      flushSync();
      await waitForCondition(() => getAgentUpdateCalls().length === 1, 100);
      expect(getAgentUpdateCalls()[0][1]).toEqual({
        id: 'alpha',
        expected_incarnation: baseAgent().created_at,
        workspace: 'D:/agents/moved',
        copy_workspace_identity_files: copyIdentityFiles,
      });
      // Leaving after a manual confirmation must await its admitted write.
      leaving ??= mounted.coordinator.flushPending();
      write.resolve();
      await expect(leaving).resolves.toBe(true);
      expect(getAgentUpdateCalls()).toHaveLength(1);
    },
  );

  // Cancel on leaving fails the save, which keeps the editor shown.
  it.each(['saving', 'leaving the editor'])(
    'cancels a Workspace save on %s without discarding the draft',
    async (trigger) => {
      rpcMock.mockImplementation(createAgentsRpcMock());
      const mounted = mountUnderCoordinator();
      mountedComponent = mounted.component;
      await waitForCondition(() =>
        document.body.querySelector('#agent-workspace'),
      );

      setWorkspace('D:/agents/draft');
      let leaving = null;
      if (trigger === 'saving') {
        submitAgentForm();
      } else {
        leaving = mounted.coordinator.flushPending();
      }
      await waitForCondition(() => hasButton(t('common.cancel')));
      getButton(t('common.cancel')).click();
      flushSync();

      if (leaving) {
        await expect(leaving).resolves.toBe(false);
      }
      expect(getAgentUpdateCalls()).toHaveLength(0);
      expect(document.body.querySelector('#agent-workspace').value).toBe(
        'D:/agents/draft',
      );
      expect(mounted.coordinator.hasPending()).toBe(true);
    },
  );

  it('resets a custom workspace to the default and hides the action once the default is saved', async () => {
    const defaultWorkspace = 'C:/data/agents/alpha/workspace';
    rpcMock.mockImplementation(
      createAgentsRpcMock({
        agents: [
          {
            ...baseAgent(),
            workspace: 'C:/custom/rooted-repo',
            default_workspace: defaultWorkspace,
          },
        ],
        agentUpdate: (params) => ({
          ...baseAgent(),
          ...params,
          default_workspace: defaultWorkspace,
        }),
      }),
    );

    mountedComponent = mount(AgentsView, { target: document.body });
    flushSync();

    await waitForCondition(
      () =>
        document.body.querySelector('#agent-workspace')?.value ===
        'C:/custom/rooted-repo',
      100,
    );

    findSetToDefaultButton().click();
    flushSync();

    getButton(t('agents.workspaceMove.dontCopy')).click();
    flushSync();

    await waitForCondition(() => getAgentUpdateCalls().length === 1, 100);

    expect(getAgentUpdateCalls()[0][1]).toEqual({
      id: 'alpha',
      expected_incarnation: baseAgent().created_at,
      workspace: defaultWorkspace,
      copy_workspace_identity_files: false,
    });
    // The saved Agent now uses its default Workspace, so the action disappears.
    await waitForCondition(() => findSetToDefaultButton() === undefined, 100);
  });

  // A Project change saves explicitly or on leaving, never automatically,
  // and holds back the edits made with it.
  it('saves a Project selection and the edits made with it on leaving', async () => {
    rpcMock.mockImplementation(
      createAgentsRpcMock({
        projects: [
          { project_id: 'demo', display_name: 'Demo', cwd: 'C:/repos/demo' },
        ],
      }),
    );
    const mounted = mountUnderCoordinator();
    mountedComponent = mounted.component;
    await waitForCondition(() => document.body.querySelector('#agent-project'));
    // The selection is where new Sessions work; existing ones keep theirs.
    const projectField = document
      .querySelector('#agent-project')
      .closest('.agent-identity__field');
    expect(
      projectField.querySelector('.info-hint').getAttribute('data-help-text'),
    ).toContain('Existing sessions keep the project they started in.');

    vi.useFakeTimers();
    try {
      openSimpleDropdown('agent-project');
      selectSimpleOption('agent-project', 'Demo');
      setTextInputValue('agent-name', 'Alpha Prime');
      await vi.advanceTimersByTimeAsync(800);
      await flushAsyncUpdates();
    } finally {
      vi.useRealTimers();
    }
    expect(getAgentUpdateCalls()).toHaveLength(0);
    expect(mounted.coordinator.hasPending()).toBe(true);

    await expect(mounted.coordinator.flushPending()).resolves.toBe(true);
    expect(getAgentUpdateCalls()).toHaveLength(1);
    expect(getAgentUpdateCalls()[0][1]).toEqual({
      id: 'alpha',
      expected_incarnation: baseAgent().created_at,
      name: 'Alpha Prime',
      root_project_id: 'demo',
    });
  });

  it('auto-saves 800 ms after the last edit and confirms it in the save state', async () => {
    const toastMock = vi.fn();
    rpcMock.mockImplementation(
      createAgentsRpcMock({
        connections: [
          usableConnection('openai:subscription', 'openai', 'ChatGPT Plus/Pro'),
          usableConnection('openai:api-key', 'openai', 'API Key'),
        ],
      }),
    );

    mountedComponent = mount(AgentsView, {
      target: document.body,
      props: { onToast: toastMock },
    });
    flushSync();

    await waitForCondition(
      () => modelTriggerLabel() === 'openai/gpt-5.2 (API Key)',
      100,
    );

    vi.useFakeTimers();

    openSearchableDropdownSync('agent-model');
    selectSearchableOption('agent-model', 'openai/gpt-5.2 (ChatGPT Plus/Pro)');

    await vi.advanceTimersByTimeAsync(799);
    await flushAsyncUpdates();
    expect(getAgentUpdateCalls()).toHaveLength(0);

    await vi.advanceTimersByTimeAsync(1);
    await flushAsyncUpdates();

    expect(getAgentUpdateCalls()).toHaveLength(1);
    expect(getAgentUpdateCalls()[0][1]).toEqual({
      id: 'alpha',
      expected_incarnation: baseAgent().created_at,
      model: 'openai/gpt-5.2::subscription',
    });
    expect(toastMock).not.toHaveBeenCalled();
    expect(document.querySelector('.save-status button')).toBeNull();
    expect(
      document.querySelector('.save-status [role="status"]').textContent.trim(),
    ).toBe(t('common.saved'));
  });

  it('manual save cancels a pending agent autosave', async () => {
    rpcMock.mockImplementation(createAgentsRpcMock());

    mountedComponent = mount(AgentsView, { target: document.body });
    flushSync();

    await waitForCondition(() => textInputValue('agent-name') === 'Alpha', 100);

    vi.useFakeTimers();

    setTextInputValue('agent-name', 'Alpha Manual');
    submitAgentForm();
    await flushAsyncUpdates();

    expect(getAgentUpdateCalls()).toHaveLength(1);
    expect(getAgentUpdateCalls()[0][1]).toEqual({
      id: 'alpha',
      expected_incarnation: baseAgent().created_at,
      name: 'Alpha Manual',
    });

    await vi.advanceTimersByTimeAsync(800);
    await flushAsyncUpdates();

    expect(getAgentUpdateCalls()).toHaveLength(1);
  });

  it('rebases a newer draft on the saved Agent response field by field', async () => {
    const write = Promise.withResolvers();
    const agents = [baseAgent()];
    const current = {
      ...baseAgent(),
      name: 'Alpha edited',
      workspace: 'D:/other-writer',
    };
    rpcMock.mockImplementation(
      createAgentsRpcMock({
        agents,
        agentUpdate: async (params) => {
          await write.promise;
          return { ...current, ...params };
        },
      }),
    );
    const props = reactiveProps({ agentsRefreshToken: 0 });
    mountedComponent = mount(AgentsView, { target: document.body, props });
    await waitForCondition(() => textInputValue('agent-name') === 'Alpha');
    setTextInputValue('agent-name', 'Alpha edited');
    submitAgentForm();
    await waitForCondition(() => getAgentUpdateCalls().length === 1);

    setTextInputValue('agent-description', 'A newer edit');
    // Undo the name while the roster echoes the pending write before its reply.
    setTextInputValue('agent-name', 'Alpha');
    agents[0] = current;
    props.agentsRefreshToken++;
    await flushAsyncUpdates(8);
    write.resolve();
    await waitForCondition(
      () => textInputValue('agent-workspace') === 'D:/other-writer',
    );
    expect(textInputValue('agent-description')).toBe('A newer edit');
    expect(textInputValue('agent-name')).toBe('Alpha');
    submitAgentForm();
    await waitForCondition(() => getAgentUpdateCalls().length === 2);
    expect(getAgentUpdateCalls()[1][1]).toEqual({
      id: 'alpha',
      expected_incarnation: baseAgent().created_at,
      name: 'Alpha',
      description: 'A newer edit',
    });
  });

  it('supersedes a pending roster response when its Agent saves', async () => {
    const stale = Promise.withResolvers();
    const current = Promise.withResolvers();
    const saved = { ...baseAgent(), name: 'Alpha saved' };
    const roster = vi
      .fn()
      .mockResolvedValueOnce({ agents: [baseAgent()] })
      .mockReturnValueOnce(stale.promise)
      .mockReturnValueOnce(current.promise);
    const fallback = createAgentsRpcMock({ agentUpdate: () => saved });
    rpcMock.mockImplementation((method, params) =>
      method === 'agent.list' ? roster() : fallback(method, params),
    );
    const props = reactiveProps({ agentsRefreshToken: 0 });
    mountedComponent = mount(AgentsView, { target: document.body, props });
    await waitForCondition(() => textInputValue('agent-name') === 'Alpha');
    props.agentsRefreshToken += 1;
    flushSync();
    expect(roster).toHaveBeenCalledTimes(2);

    setTextInputValue('agent-name', saved.name);
    submitAgentForm();
    await waitForCondition(() => roster.mock.calls.length === 3);
    stale.resolve({ agents: [baseAgent()] });
    await flushAsyncUpdates();
    expect(textInputValue('agent-name')).toBe(saved.name);
    current.resolve({ agents: [saved] });
    await flushAsyncUpdates();
    expect(textInputValue('agent-name')).toBe(saved.name);
  });

  it('does not apply an in-flight autosave to a newly selected agent', async () => {
    let resolveAgentUpdate;
    const agentUpdateReleased = new Promise((resolve) => {
      resolveAgentUpdate = resolve;
    });

    rpcMock.mockImplementation(
      createAgentsRpcMock({
        agents: [
          baseAgent(),
          {
            ...baseAgent(),
            id: 'bravo',
            name: 'Bravo',
            model: 'anthropic/claude-sonnet-4-20250219::api-key',
          },
        ],
        agentUpdate: async (params) => {
          await agentUpdateReleased;
          return { ...baseAgent(), ...params };
        },
      }),
    );

    mountedComponent = mount(AgentsView, { target: document.body });
    flushSync();

    await waitForCondition(() => textInputValue('agent-name') === 'Alpha', 100);

    vi.useFakeTimers();

    setTextInputValue('agent-name', 'Alpha Autosaved');

    await vi.advanceTimersByTimeAsync(800);
    await flushAsyncUpdates();

    expect(getAgentUpdateCalls()).toHaveLength(1);

    getAgentButton('Bravo').click();
    flushSync();

    expect(textInputValue('agent-name')).toBe('Bravo');

    resolveAgentUpdate();
    await flushAsyncUpdates();

    expect(textInputValue('agent-name')).toBe('Bravo');
  });

  it('shows a change saved elsewhere in unedited fields and keeps edited ones', async () => {
    const agents = [baseAgent()];
    rpcMock.mockImplementation(createAgentsRpcMock({ agents }));
    const props = reactiveProps({ agentsRefreshToken: 0 });
    mountedComponent = mount(AgentsView, { target: document.body, props });
    flushSync();
    await waitForCondition(() => textInputValue('agent-name') === 'Alpha', 100);

    // No automatic save may land meanwhile; it would rebase the form itself.
    vi.useFakeTimers();
    // Formatting alone must not turn an external change into an edit.
    setTextInputValue('agent-name', 'Alpha ');
    chooseSegment(
      'agent-memory-prompt-mode',
      t('agents.form.memoryModeShort.off'),
    );

    // The Agent renames itself while another window changes the Memory
    // setting the user is editing here.
    agents[0] = {
      ...baseAgent(),
      name: 'Alpha Prime',
      memory_prompt_mode: 'agent',
    };
    props.agentsRefreshToken += 1;
    await flushAsyncUpdates(8);
    expect(textInputValue('agent-name')).toBe('Alpha Prime');

    submitAgentForm();
    await flushAsyncUpdates();
    expect(getAgentUpdateCalls()).toHaveLength(1);
    expect(getAgentUpdateCalls()[0][1]).toEqual({
      id: 'alpha',
      expected_incarnation: baseAgent().created_at,
      memory_prompt_mode: 'off',
    });
  });

  it('keeps a draft across incomplete reads but never gives it to a replacement at the same id', async () => {
    let roster = { agents: [baseAgent()] };
    const write = Promise.withResolvers();
    const fallback = createAgentsRpcMock({ agentUpdate: () => write.promise });
    rpcMock.mockImplementation((method, params) =>
      method === 'agent.list' ? roster : fallback(method, params),
    );
    const props = reactiveProps({ agentsRefreshToken: 0 });
    mountedComponent = mount(AgentsView, { target: document.body, props });
    await waitForCondition(() => textInputValue('agent-name') === 'Alpha');
    vi.useFakeTimers();
    setTextInputValue('agent-name', 'Draft');
    roster = { agents: [], complete: false };
    props.agentsRefreshToken++;
    await vi.advanceTimersByTimeAsync(800);
    expect(getAgentUpdateCalls()).toHaveLength(0);
    roster = { agents: [baseAgent()] };
    props.agentsRefreshToken++;
    await flushAsyncUpdates(8);
    expect(textInputValue('agent-name')).toBe('Draft');
    submitAgentForm();
    await flushAsyncUpdates();
    expect(getAgentUpdateCalls()[0][1].expected_incarnation).toBe(
      baseAgent().created_at,
    );
    setTextInputValue('agent-name', 'Another edit');
    roster = {
      agents: [
        { ...baseAgent(), created_at: 'replacement', name: 'Replacement' },
      ],
    };
    props.agentsRefreshToken++;
    await flushAsyncUpdates(8);
    write.resolve({ ...baseAgent(), name: 'Draft' });
    await vi.advanceTimersByTimeAsync(800);
    expect(textInputValue('agent-name')).toBe('Replacement');
    expect(getAgentUpdateCalls()).toHaveLength(1);
  });

  it('keeps a description typed while the Model suggestion is pending', async () => {
    const suggestion = Promise.withResolvers();
    const fallback = createAgentsRpcMock();
    rpcMock.mockImplementation((method, params) =>
      method === 'agent.suggest_description'
        ? suggestion.promise
        : fallback(method, params),
    );
    mountedComponent = mount(AgentsView, { target: document.body });
    await waitForCondition(() => textInputValue('agent-name') === 'Alpha');
    vi.useFakeTimers();
    getButton(t('agents.form.descriptionSuggest')).click();
    flushSync();
    setTextInputValue('agent-description', 'Typed by the user');
    suggestion.resolve({ description: 'Late suggestion' });
    await vi.advanceTimersByTimeAsync(800);
    expect(getAgentUpdateCalls()[0][1].description).toBe('Typed by the user');
    expect(textInputValue('agent-description')).toBe('Typed by the user');
  });

  it('keeps the open editor and its draft when the shown Agent is renamed elsewhere', async () => {
    const agents = [baseAgent()];
    rpcMock.mockImplementation(createAgentsRpcMock({ agents }));
    let notifyRename = () => {};
    const props = reactiveProps({
      agentsRefreshToken: 0,
      subscribeAgentRenames: (listener) => {
        notifyRename = listener;
        return () => {};
      },
    });
    mountedComponent = mount(AgentsView, { target: document.body, props });
    flushSync();
    await waitForCondition(() => textInputValue('agent-name') === 'Alpha', 100);

    // No automatic save may land meanwhile; the draft must survive unsaved.
    vi.useFakeTimers();
    setTextInputValue('agent-name', 'Alpha Draft');

    agents[0] = { ...baseAgent(), id: 'alpha-2' };
    notifyRename('alpha', 'alpha-2');
    props.agentsRefreshToken += 1;
    await flushAsyncUpdates(8);
    expect(textInputValue('agent-name')).toBe('Alpha Draft');

    submitAgentForm();
    await flushAsyncUpdates();
    expect(getAgentUpdateCalls()).toHaveLength(1);
    expect(getAgentUpdateCalls()[0][1]).toEqual({
      id: 'alpha-2',
      expected_incarnation: baseAgent().created_at,
      name: 'Alpha Draft',
    });
  });
});
