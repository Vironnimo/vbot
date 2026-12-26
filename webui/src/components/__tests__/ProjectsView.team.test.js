// @vitest-environment jsdom
import { describe, expect, it, vi } from 'vitest';

import { t } from '../../lib/i18n.js';

import {
  flushSync,
  setOverrideMock,
  clearOverrideMock,
  listProjectsMock,
  showProjectMock,
  createStandaloneNavigation,
  runThroughAutosave,
  project,
  member,
  cleanScan,
  serveProject,
  mockCatalogs,
  buttonByTestId,
  buttonWithTextContent,
  inputById,
  optionByText,
  optionLabels,
  setInputValue,
  waitForCondition,
  selectDemo,
  expandMember,
  setupProjectsViewSuite,
} from './ProjectsView.support.js';

const { createAutosaveCoordinator } = await import('../../lib/autosave.js');

function effective(model, temperature, thinkingEffort, topP) {
  return {
    model: model ?? { value: null, source: null },
    temperature: temperature ?? { value: null, source: null },
    top_p: topP ?? { value: null, source: null },
    thinking_effort: thinkingEffort ?? { value: null, source: null },
  };
}

function memberDetail(agentId) {
  return document.querySelector(
    `[data-testid="project-team-member-${agentId}"] .projects-team-detail`,
  );
}

describe('ProjectsView Team', () => {
  const view = setupProjectsViewSuite();

  it('shows every shadowed definition from one file, even without an active Team', async () => {
    const profile = (display_name) =>
      member({
        agent_id: 'review',
        display_name,
        source_path: 'opencode.json',
      });
    const shadowed = [profile('Review'), profile('REVIEW')];
    const project = serveProject({}, { team: [profile('review')], shadowed });
    view.mount();
    const rows = () =>
      document.querySelectorAll('#project-detail-panel-team details ul li');
    await waitForCondition(() => rows().length === 2);
    expect(rows()[0].textContent).toContain('Review');
    expect(rows()[1].textContent).toContain('REVIEW');

    // A Source restricted to other paths keeps all its profiles shadowed.
    showProjectMock.mockResolvedValue({
      project,
      scan: cleanScan({ shadowed: [profile('review'), ...shadowed] }),
    });
    buttonByTestId('project-repository-rescan').click();
    await waitForCondition(() => rows().length === 3);
    expect(document.querySelector('.projects-team-member')).toBeNull();
  });

  it('shows effective values with their provenance and unset values as muted', async () => {
    serveProject(
      {},
      {
        team: [
          member({
            agent_id: 'builder',
            display_name: 'Builder',
            description: 'Builds things',
            source: 'opencode',
            sources: [],
            model_mappings: {},
            source_path: '.opencode/agents/builder.md',
            effective: effective(
              { value: 'openai/gpt-mini', source: 'override' },
              { value: 0.2, source: 'agent' },
              { value: 'high', source: 'project_default' },
              { value: 0.9, source: 'override' },
            ),
            overrides: { model: 'openai/gpt-mini', top_p: 0.9 },
          }),
          member({
            agent_id: 'planner',
            display_name: 'Planner',
            effective: effective(null, {
              value: 0.5,
              source: 'global_default',
            }),
          }),
        ],
      },
    );
    const navigation = createStandaloneNavigation(['demo']);
    view.mount({ navigation });
    await selectDemo();

    // Collapsed rows show the effective Model; the description is hover help.
    await waitForCondition(() =>
      document.querySelector('[data-testid="project-team-toggle-builder"]'),
    );
    const header = buttonByTestId('project-team-toggle-builder');
    expect(header.textContent).not.toContain('Builds things');
    expect(header.textContent).toContain('openai/gpt-mini');
    expect(header.getAttribute('aria-expanded')).toBe('false');
    header.focus();
    await vi.waitFor(() => {
      expect(document.querySelector('[role="tooltip"]').textContent).toContain(
        'Builds things',
      );
    });
    // The card adds the address, every effective value with its source, and
    // the defining file.
    const card = document.getElementById('app-tooltip');
    expect(card.querySelector('.app-tooltip__title').textContent).toBe(
      'Builder',
    );
    const rows = Object.fromEntries(
      [...card.querySelectorAll('dt')].map((term) => [
        term.textContent,
        term.nextElementSibling.textContent,
      ]),
    );
    expect(rows[t('projects.team.address')]).toBe('builder@demo');
    expect(rows[t('projects.team.effectiveTemperature')]).toBe(
      t('projects.team.valueWithSource', {
        value: '0.2',
        source: t('projects.team.sourceAgentFile'),
      }),
    );
    expect(rows[t('projects.team.sourceFileLabel')]).toBe(
      '.opencode/agents/builder.md',
    );
    header.blur();

    navigation.navigate(['demo', 'team', 'builder']);
    await waitForCondition(
      () => header.getAttribute('aria-expanded') === 'true',
    );
    expect(document.activeElement).toBe(header);
    const builder = document.querySelector(
      '[data-testid="project-team-member-builder"]',
    );
    expect(builder.classList.contains('projects-team-member--expanded')).toBe(
      true,
    );
    expect(builder.querySelector('.projects-team-chevron--open')).toBeTruthy();
    expect(
      builder.querySelector('.projects-override-row--policy'),
    ).toBeTruthy();
    const builderDetail = memberDetail('builder');
    expect(
      builderDetail.querySelectorAll('.projects-effective-row'),
    ).toHaveLength(4);
    expect(
      builderDetail.querySelectorAll('.projects-effective-source'),
    ).toHaveLength(4);
    // The collapsed sampling block names the member's own override only.
    expect(
      builderDetail
        .querySelector('#project-override-builder-sampling-toggle')
        .textContent.trim(),
    ).toBe(
      `${t('sampling.title')} ${t('sampling.summaryTopP', { value: '0.9' })}`,
    );
    expect(builderDetail.textContent).toContain('openai/gpt-mini');
    expect(builderDetail.textContent).toContain('.opencode/agents/builder.md');
    expect(builderDetail.textContent).toContain('opencode');

    // A global default carries its source; unset values render muted.
    await expandMember('planner');
    const plannerDetail = memberDetail('planner');
    expect(
      plannerDetail.querySelectorAll('.projects-effective-row'),
    ).toHaveLength(4);
    expect(
      plannerDetail.querySelectorAll('.projects-effective-value--muted'),
    ).toHaveLength(3);
    const sources = plannerDetail.querySelectorAll(
      '.projects-effective-source',
    );
    expect(sources).toHaveLength(1);
    expect(sources[0].closest('li').textContent).toContain('0.5');
  });

  it('sets a model override through project.set_override and refreshes from the scan', async () => {
    serveProject(
      {},
      {
        team: [
          member({
            agent_id: 'builder',
            display_name: 'Builder',
            effective: effective({ value: 'openai/gpt-5.2', source: 'agent' }),
          }),
        ],
      },
    );
    mockCatalogs({
      models: [
        {
          id: 'openai/gpt-5.2',
          name: 'GPT-5.2',
          provider_id: 'openai',
          zdr: true,
          capabilities: {},
        },
        {
          id: 'openai/gpt-mini',
          name: 'GPT-mini',
          provider_id: 'openai',
          zdr: true,
          capabilities: { tools: true },
          context_window: 128000,
        },
      ],
      connections: [
        { id: 'openai:api-key', provider_id: 'openai', usable: true },
      ],
    });
    setOverrideMock.mockResolvedValue({
      project: project({ project_id: 'demo' }),
      scan: cleanScan({
        team: [
          member({
            agent_id: 'builder',
            display_name: 'Builder',
            overrides: { model: 'openai/gpt-mini::api-key' },
            effective: effective({
              value: 'openai/gpt-mini::api-key',
              source: 'override',
            }),
          }),
        ],
      }),
    });
    view.mount();
    await selectDemo();
    await expandMember('builder');

    expect(setOverrideMock).not.toHaveBeenCalled();
    function openAndInspectInheritance() {
      inputById('project-override-model-builder').click();
      flushSync();
      document.dispatchEvent(
        new KeyboardEvent('keydown', { key: 'Tab', bubbles: true }),
      );
      optionByText(t('projects.team.overrideModelPlaceholder')).focus();
      return (
        document.querySelector('#app-tooltip[data-floating-open="true"]')
          ?.textContent ?? ''
      );
    }
    expect(openAndInspectInheritance()).toContain(t('models.zdr'));
    const option = Array.from(
      document.querySelectorAll('[role="option"]'),
    ).find((node) => node.textContent.includes('gpt-mini'));
    expect(option).toBeTruthy();
    await runThroughAutosave(() => option.click());

    expect(setOverrideMock).toHaveBeenCalledWith(
      'demo',
      'builder',
      'model',
      'openai/gpt-mini::api-key',
    );
    await waitForCondition(() =>
      document.querySelector(
        '[data-testid="project-override-clear-model-builder"]',
      ),
    );
    // Once an override wins, the scan no longer identifies the inherited route.
    expect(openAndInspectInheritance()).not.toContain(t('models.zdr'));
  });

  it('clears an override through project.clear_override', async () => {
    serveProject(
      {},
      {
        team: [
          member({
            agent_id: 'builder',
            display_name: 'Builder',
            overrides: { model: 'openai/gpt-mini' },
            effective: effective({
              value: 'openai/gpt-mini',
              source: 'override',
            }),
          }),
        ],
      },
    );
    clearOverrideMock.mockResolvedValue({
      project: project({ project_id: 'demo' }),
      scan: cleanScan({
        team: [
          member({
            agent_id: 'builder',
            display_name: 'Builder',
            effective: effective({ value: 'openai/gpt-5.2', source: 'agent' }),
          }),
        ],
      }),
    });
    setOverrideMock.mockResolvedValue({
      project: project({ project_id: 'demo' }),
      scan: cleanScan({
        team: [
          member({
            agent_id: 'builder',
            display_name: 'Builder',
            overrides: { top_p: 0.9 },
            effective: effective(
              { value: 'openai/gpt-5.2', source: 'agent' },
              null,
              null,
              { value: 0.9, source: 'override' },
            ),
          }),
        ],
      }),
    });
    view.mount();
    await selectDemo();
    await expandMember('builder');

    setInputValue('project-override-builder-top-p', '0,9');
    buttonByTestId('project-override-clear-model-builder').click();
    await waitForCondition(() => clearOverrideMock.mock.calls.length === 1);
    expect(clearOverrideMock).toHaveBeenCalledWith('demo', 'builder', 'model');
    // The refreshed scan drops the override, and with it the Clear control.
    await waitForCondition(
      () =>
        !document.querySelector(
          '[data-testid="project-override-clear-model-builder"]',
        ),
    );
    // The same tracked operation also saves the other field's draft.
    await waitForCondition(() => setOverrideMock.mock.calls.length === 1);
    expect(setOverrideMock).toHaveBeenCalledWith(
      'demo',
      'builder',
      'top_p',
      0.9,
    );
    expect(inputById('project-override-builder-top-p').value).toBe('0.9');
  });

  it.each([false, true])(
    'saves input made during a reset before changing Projects (retry: %s)',
    async (retry) => {
      const onToast = vi.fn();
      const scan = (temperature) =>
        cleanScan({
          team: [
            member({
              agent_id: 'builder',
              display_name: 'Builder',
              overrides: temperature === null ? {} : { temperature },
              effective: effective(null, {
                value: temperature ?? 0.2,
                source: temperature === null ? 'project_default' : 'override',
              }),
            }),
          ],
        });
      const demo = project({ project_id: 'demo', display_name: 'Demo' });
      const other = project({ project_id: 'other', display_name: 'Other' });
      listProjectsMock.mockResolvedValue({ projects: [demo, other] });
      showProjectMock.mockImplementation(async (projectId) => ({
        project: projectId === 'demo' ? demo : other,
        scan:
          projectId === 'demo'
            ? scan(0.3)
            : cleanScan({ team: [member({ agent_id: 'other-agent' })] }),
      }));
      let finishReset;
      const resetResponse = new Promise((resolve) => {
        finishReset = resolve;
      });
      if (retry)
        clearOverrideMock.mockRejectedValueOnce(new Error('reset failed'));
      clearOverrideMock.mockImplementation(() => resetResponse);
      let finishSave;
      const saveResponse = new Promise((resolve) => {
        finishSave = resolve;
      });
      setOverrideMock.mockImplementation(() => saveResponse);

      const coordinator = createAutosaveCoordinator();
      const navigation = createStandaloneNavigation(['demo']);
      const navigate = navigation.navigate;
      let transition;
      navigation.navigate = (...args) => {
        transition = coordinator
          .flushPending()
          .then((saved) => (saved ? navigate(...args) : false));
        return transition;
      };
      view.mount({ navigation, onToast }, coordinator);
      await expandMember('builder');
      inputById('project-override-builder-sampling-toggle').click();
      flushSync();
      vi.useFakeTimers();
      const temperature = inputById('project-override-builder-temperature');
      temperature.closest('.s-row-control').querySelector('button').click();
      await vi.advanceTimersByTimeAsync(0);
      flushSync();
      expect(clearOverrideMock).toHaveBeenCalledTimes(1);
      expect(coordinator.hasPending()).toBe(true);
      if (retry) {
        expect(onToast).toHaveBeenCalledWith(
          expect.objectContaining({ variant: 'error' }),
        );
        buttonWithTextContent(
          t('common.save'),
          document.querySelector('.save-status'),
        ).click();
        await vi.advanceTimersByTimeAsync(0);
        flushSync();
        expect(clearOverrideMock).toHaveBeenCalledTimes(2);
      }

      setInputValue('project-override-builder-temperature', '0.8');
      await vi.advanceTimersByTimeAsync(1600);
      flushSync();
      expect(temperature.disabled).toBe(false);
      expect(setOverrideMock).not.toHaveBeenCalled();
      buttonByTestId('project-toggle-other').click();
      await vi.advanceTimersByTimeAsync(0);
      flushSync();
      expect(navigation.place).toEqual(['demo']);
      expect(document.querySelector('[role="alert"]')).toBeNull();

      finishReset({ project: demo, scan: scan(null) });
      await vi.advanceTimersByTimeAsync(0);
      flushSync();
      expect(setOverrideMock).toHaveBeenCalledExactlyOnceWith(
        'demo',
        'builder',
        'temperature',
        0.8,
      );
      expect(temperature.value).toBe('0.8');
      expect(navigation.place).toEqual(['demo']);

      finishSave({ project: demo, scan: scan(0.8) });
      await expect(transition).resolves.toBe(true);
      await vi.advanceTimersByTimeAsync(0);
      flushSync();
      expect(navigation.place).toEqual(['other']);
      expect(
        document.querySelector(
          '[data-testid="project-team-member-other-agent"]',
        ),
      ).toBeTruthy();
      expect(coordinator.hasPending()).toBe(false);
    },
  );

  it('replaces local Team rules with a linked profile in one write', async () => {
    const localMember = member({
      agent_id: 'builder',
      overrides: { permission_rules: { deny: ['Read(.env)'] } },
    });
    serveProject({}, { team: [localMember] });
    setOverrideMock.mockResolvedValue({
      scan: cleanScan({
        team: [
          {
            ...localMember,
            overrides: { permission_profile: 'Reference desk' },
          },
        ],
      }),
    });
    view.mount();
    await selectDemo();
    await expandMember('builder');
    inputById('project-permission-rules-builder-profile').click();
    flushSync();
    await runThroughAutosave(() => optionByText('Reference desk').click());
    expect(setOverrideMock).toHaveBeenCalledExactlyOnceWith(
      'demo',
      'builder',
      'permission_profile',
      'Reference desk',
    );
    expect(clearOverrideMock).not.toHaveBeenCalled();
    expect(
      memberDetail('builder').querySelector('[data-permission-list]'),
    ).toBeNull();
  });

  it('keeps incomplete Permission Rules pending until completed or discarded', async () => {
    const rules = { deny: ['Read(.env)'] };
    const demo = serveProject(
      {},
      {
        team: [
          member({
            agent_id: 'builder',
            overrides: { permission_rules: rules },
          }),
        ],
      },
    );
    const other = project({ project_id: 'other', display_name: 'Other' });
    listProjectsMock.mockResolvedValue({ projects: [demo, other] });
    const coordinator = createAutosaveCoordinator();
    const navigation = createStandaloneNavigation(['demo']);
    const navigate = navigation.navigate;
    let transition;
    navigation.navigate = (...args) => {
      transition = coordinator
        .flushPending()
        .then((saved) => (saved ? navigate(...args) : false));
      return transition;
    };
    view.mount({ navigation }, coordinator);
    await expandMember('builder');
    vi.useFakeTimers();
    const pattern = memberDetail('builder').querySelector(
      '[data-permission-list="deny"] input',
    );
    expect(pattern.value).toBe('.env');
    pattern.value = '';
    pattern.dispatchEvent(new Event('input', { bubbles: true }));
    flushSync();

    await vi.advanceTimersByTimeAsync(1000);
    flushSync();
    expect(setOverrideMock).not.toHaveBeenCalled();
    expect(coordinator.hasPending()).toBe(true);
    buttonByTestId('project-toggle-other').click();
    await expect(transition).resolves.toBe(false);
    flushSync();
    expect(navigation.place).toEqual(['demo']);
    expect(pattern.isConnected).toBe(true);
    expect(pattern.value).toBe('');
    expect(setOverrideMock).not.toHaveBeenCalled();

    // Returning to the saved rule clears the draft and permits navigation.
    pattern.value = '.env';
    pattern.dispatchEvent(new Event('input', { bubbles: true }));
    flushSync();
    buttonByTestId('project-toggle-other').click();
    await expect(transition).resolves.toBe(true);
    flushSync();
    expect(navigation.place).toEqual(['other']);
    expect(setOverrideMock).not.toHaveBeenCalled();
  });

  it('sets a sampling override with the comma-tolerant value', async () => {
    serveProject(
      {},
      { team: [member({ agent_id: 'builder', display_name: 'Builder' })] },
    );
    view.mount();
    await selectDemo();
    await expandMember('builder');

    await runThroughAutosave(() =>
      setInputValue('project-override-builder-top-p', '0,9'),
    );
    await waitForCondition(() => setOverrideMock.mock.calls.length === 1);
    expect(setOverrideMock).toHaveBeenCalledWith(
      'demo',
      'builder',
      'top_p',
      0.9,
    );
  });

  it('surfaces a sticky error toast when an override cannot be saved', async () => {
    const onToast = vi.fn();
    serveProject(
      {},
      {
        team: [
          member({
            agent_id: 'builder',
            display_name: 'Builder',
            effective: effective({ value: 'openai/gpt-5.2', source: 'agent' }),
          }),
        ],
      },
    );
    setOverrideMock.mockRejectedValue({ message: 'model not usable' });
    view.mount({ onToast });
    await selectDemo();
    await expandMember('builder');

    await runThroughAutosave(() =>
      setInputValue('project-override-builder-temperature', '0.3'),
    );
    await waitForCondition(() =>
      onToast.mock.calls.some((call) => call[0]?.variant === 'error'),
    );
    expect(onToast).toHaveBeenCalledWith({
      title: `${t('projects.team.overrideError')} model not usable`,
      variant: 'error',
      sticky: true,
    });
  });

  it('gates the effort options and snaps the override when the model changes', async () => {
    const coordinator = createAutosaveCoordinator();
    const savedOverrides = {};
    setOverrideMock.mockImplementation(
      async (_project, _agent, field, value) => {
        savedOverrides[field] = value;
        return {
          project: project({ project_id: 'demo' }),
          scan: cleanScan({
            team: [
              member({
                agent_id: 'builder',
                overrides: { ...savedOverrides },
                effective: effective(
                  { value: savedOverrides.model, source: 'override' },
                  null,
                  {
                    value: savedOverrides.thinking_effort ?? 'medium',
                    source: savedOverrides.thinking_effort
                      ? 'override'
                      : 'agent',
                  },
                ),
              }),
            ],
          }),
        };
      },
    );
    serveProject(
      {},
      {
        team: [
          member({
            agent_id: 'builder',
            display_name: 'Builder',
            effective: effective(
              { value: 'openai/previous', source: 'agent' },
              null,
              { value: 'medium', source: 'agent' },
            ),
          }),
        ],
      },
    );
    mockCatalogs({
      models: [
        {
          id: 'openai/reasoner',
          provider_id: 'openai',
          name: 'Reasoner',
          context_window: 200000,
          capabilities: {
            tools: true,
            reasoning: { supported: true, levels: ['low', 'high'] },
          },
        },
      ],
      connections: [
        { id: 'openai:api-key', provider_id: 'openai', usable: true },
      ],
    });
    view.mount({}, coordinator);
    await selectDemo();
    await expandMember('builder');

    inputById('project-override-model-builder').click();
    flushSync();
    await waitForCondition(() => optionByText('openai/reasoner'));
    optionByText('openai/reasoner').click();
    flushSync();
    expect(
      inputById('project-override-thinking-builder').textContent.trim(),
    ).toBe('low');
    inputById('project-override-thinking-builder').click();
    flushSync();
    await waitForCondition(() => optionByText('low'));
    // The model's ladder is low/high: medium/max are gated out; the provider
    // default ('') and none always apply.
    const labels = optionLabels();
    expect(labels).toEqual(expect.arrayContaining(['low', 'high', 'none']));
    expect(labels).not.toContain('medium');
    expect(labels).not.toContain('max');
    inputById('project-override-thinking-builder').click();
    flushSync();
    await expect(coordinator.flushPending()).resolves.toBe(true);
    expect(savedOverrides).toEqual({
      model: 'openai/reasoner::api-key',
      thinking_effort: 'low',
    });
  });

  it('starts a member Compaction Policy override from the global policy', async () => {
    const globalPolicy = {
      enabled: true,
      trigger: { type: 'context_ratio', threshold: 0.7 },
      strategy: { type: 'continuation' },
    };
    mockCatalogs({
      settings: { defaults: { agent: {} }, compaction: globalPolicy },
    });
    serveProject(
      {},
      { team: [member({ agent_id: 'builder', display_name: 'Builder' })] },
    );
    view.mount();
    await selectDemo();
    await expandMember('builder');

    await runThroughAutosave(() => {
      buttonWithTextContent(
        'Customize for this agent',
        document.querySelector('[data-testid="project-team-member-builder"]'),
      ).click();
      flushSync();
      const editor = document.querySelector(
        '[data-testid="project-compaction-builder-editor"]',
      );
      expect(
        editor.querySelector(
          'input[name="project-compaction-builder-strategy"]:checked',
        ).value,
      ).toBe('continuation');
    });

    await waitForCondition(() => setOverrideMock.mock.calls.length === 1);
    expect(setOverrideMock).toHaveBeenCalledWith(
      'demo',
      'builder',
      'compaction_policy',
      globalPolicy,
    );
  });

  it('sets an exact Project Agent Tool override and resets to the repository policy', async () => {
    const toolMember = (overrides) =>
      member({
        agent_id: 'builder',
        display_name: 'Builder',
        denied_tools: ['read'],
        ...overrides,
      });
    serveProject(
      {},
      {
        team: [
          toolMember({
            effective: {
              ...effective(),
              tool_access: {
                value: {
                  mode: 'selected',
                  allowed: ['bash'],
                  denied: ['read'],
                },
                source: 'agent',
              },
            },
          }),
        ],
      },
    );
    mockCatalogs({
      // An override never names a Tool Projects cannot configure.
      tools: ['bash', 'read', { name: 'memory', project_configurable: false }],
    });
    setOverrideMock.mockResolvedValue({
      project: project({ project_id: 'demo' }),
      scan: cleanScan({
        team: [
          toolMember({
            overrides: { tool_access: { mode: 'selected', allowed: ['read'] } },
            effective: {
              ...effective(),
              tool_access: {
                value: { mode: 'selected', allowed: ['read'] },
                source: 'override',
              },
            },
          }),
        ],
      }),
    });
    view.mount();
    await selectDemo();
    await expandMember('builder');

    await waitForCondition(() =>
      document.querySelector(
        '[data-tool-name="read"][data-tool-access-toggle]',
      ),
    );
    expect(document.querySelector('[data-tool-name="memory"]')).toBeNull();
    await runThroughAutosave(() => {
      document.querySelector('[data-tool-name="bash"]').click();
      flushSync();
      document.querySelector('[data-tool-name="read"]').click();
    });
    await waitForCondition(() => setOverrideMock.mock.calls.length === 1);
    expect(setOverrideMock).toHaveBeenCalledWith(
      'demo',
      'builder',
      'tool_access',
      {
        mode: 'selected',
        allowed: ['read'],
      },
    );
    await waitForCondition(() =>
      document.body.textContent.includes(t('projects.team.toolOverrideActive')),
    );

    buttonWithTextContent('Reset to repository policy').click();
    await waitForCondition(() => clearOverrideMock.mock.calls.length === 1);
    expect(clearOverrideMock).toHaveBeenCalledWith(
      'demo',
      'builder',
      'tool_access',
    );
  });

  // The member follows the shared default until it chooses; choosing keeps an
  // own Always loaded list.
  // Off is the Team default here, so choosing it drops the member's choice.
  it.each([
    [null, 'on', { on_demand: true }],
    [
      { on_demand: true, always_loaded: ['read'] },
      'default',
      { always_loaded: ['read'] },
    ],
  ])(
    'sets the On-demand Tools override %j from the member choice %s to %j',
    async (stored, choice, sent) => {
      serveProject(
        {},
        {
          team: [
            member({
              agent_id: 'builder',
              display_name: 'Builder',
              overrides: stored ? { tool_loading: stored } : null,
              tool_loading_default: { on_demand: false, always_loaded: [] },
            }),
          ],
        },
      );
      mockCatalogs({
        tools: [{ name: 'bash', loaded_by_default: true }, 'read'],
      });
      view.mount();
      await selectDemo();
      await expandMember('builder');

      const offDefault = t('common.defaultOption', {
        label: t('toolAccess.onDemand.off'),
      });
      const loadingOptions = () => [
        ...(memberDetail('builder')?.querySelectorAll(
          '.tool-loading-line [role="radio"]',
        ) ?? []),
      ];
      await waitForCondition(() => loadingOptions().length > 0);
      expect(
        loadingOptions()
          .find((option) => option.getAttribute('aria-checked') === 'true')
          .textContent.trim(),
      ).toBe(stored ? t('toolAccess.onDemand.on') : offDefault);
      const label =
        choice === 'default' ? offDefault : t(`toolAccess.onDemand.${choice}`);
      await runThroughAutosave(() =>
        loadingOptions()
          .find((option) => option.textContent.trim() === label)
          .click(),
      );
      await waitForCondition(() => setOverrideMock.mock.calls.length === 1);
      expect(setOverrideMock).toHaveBeenCalledWith(
        'demo',
        'builder',
        'tool_loading',
        sent,
      );
      expect(clearOverrideMock).not.toHaveBeenCalled();
    },
  );

  it('shows each member repository-owned Sub-Agent targets and denied tools', async () => {
    serveProject(
      {},
      {
        team: [
          member({
            agent_id: 'restricted',
            denied_tools: ['bash', 'process'],
            tools: { subagent: { allowed_agents: ['open'] } },
          }),
          member({
            agent_id: 'open',
            tools: {
              subagent: { allowed_agents: ['restricted', 'observer', 'solo'] },
            },
          }),
          member({
            agent_id: 'observer',
            tools: { subagent: { allowed_agents: ['observer'] } },
          }),
          member({ agent_id: 'solo', tools: {} }),
        ],
      },
    );
    view.mount();
    await selectDemo();
    for (const agentId of ['restricted', 'open', 'observer', 'solo']) {
      await expandMember(agentId);
    }

    const lines = (agentId) =>
      [...memberDetail(agentId).querySelectorAll('.projects-tools-line')].map(
        (line) => line.textContent.trim(),
      );
    // The calling Agent is implicit; the list names only the other members.
    expect(lines('restricted')).toEqual([
      t('projects.team.agentTargetsLimited', {
        agents: 'open',
      }),
      t('projects.team.deniedToolsBaseline', {
        tools: 'bash, process',
      }),
    ]);
    expect(lines('open')).toEqual([t('projects.team.agentTargetsAll')]);
    expect(lines('observer')).toEqual([t('projects.team.agentTargetsSelf')]);
    expect(lines('solo')).toEqual([t('projects.team.agentTargetsUnavailable')]);
  });
});
