// @vitest-environment jsdom

import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { flushSync, mount, unmount } from 'svelte';

import { init, t } from '../../lib/i18n.js';
import { reactiveProps } from './reactiveProps.support.svelte.js';
import { rpcBackedApiMock } from './apiMock.support.js';
import {
  rpcMock,
  modelListCallCount,
  connectionListCallCount,
  modelTriggerLabel,
  fallbackTriggerLabel,
  thinkingTriggerLabel,
  openSearchableDropdown,
  setSearchableFilter,
  selectSearchableOption,
  searchableOptionLabels,
  getSearchableRoot,
  getSearchableTrigger,
  getSearchablePanel,
  chooseSegment,
  segmentLabels,
  segmentOptions,
  setTextInputValue,
  getButton,
  getButtonByAriaLabel,
  submitAgentForm,
  temperatureInput,
  getAgentUpdateCalls,
  flushAsyncUpdates,
  createAgentsRpcMock,
  usableConnection,
  openaiModel,
  anthropicModel,
  baseAgent,
  waitForCondition,
} from './AgentsView.support.js';

vi.mock('svelte', async () => {
  return import('../../../node_modules/svelte/src/index-client.js');
});

vi.mock('$lib/api.js', () => rpcBackedApiMock(rpcMock));

const { default: AgentsView } = await import('../AgentsView.svelte');

const ANTHROPIC_MODEL = 'anthropic/claude-sonnet-4-20250219';
// The segment of the inherited level (the shared default in the fixture).
const DEFAULT_LEVEL = (name) =>
  t('common.defaultOption', { label: t(`agents.form.effortLevel.${name}`) });

function reasoningModel(reasoning) {
  return {
    ...openaiModel(),
    capabilities: { tools: true, reasoning },
  };
}

async function submitAndReadUpdate() {
  submitAgentForm();
  await waitForCondition(() => getAgentUpdateCalls().length === 1, 100);
  return getAgentUpdateCalls()[0][1];
}

describe('AgentsView models', () => {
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

  it('renders each model field once without a duplicate fallback status', async () => {
    rpcMock.mockImplementation(createAgentsRpcMock());

    mountedComponent = mount(AgentsView, { target: document.body });
    flushSync();

    await waitForCondition(() => modelTriggerLabel() === 'openai/gpt-5.2', 100);

    // The Model card holds Model and thinking effort; fallbacks and sampling
    // sit in its closed details.
    // A label's own text, without its "?".
    const labelsOf = (selector) =>
      Array.from(document.body.querySelectorAll(selector), (label) =>
        label.childNodes[0].textContent.trim(),
      );
    expect(labelsOf('#agent-detail-panel-overview .cfg-label')).toEqual([
      t('agents.form.model'),
      t('agents.form.thinkingEffort'),
    ]);
    expect(labelsOf('#agent-model-details .s-row-label')).toEqual([
      t('agents.form.fallbackModels'),
      t('sampling.temperature'),
      t('sampling.topP'),
    ]);
    expect(document.getElementById('agent-model-details').hidden).toBe(true);
    expect(document.querySelectorAll('#agent-model')).toHaveLength(1);
    // The trigger's card splits the choice into Model and Connection.
    document.body.dispatchEvent(
      new KeyboardEvent('keydown', { key: 'Tab', bubbles: true }),
    );
    getSearchableTrigger('agent-model').focus();
    const card = document.getElementById('app-tooltip');
    expect(
      [...card.querySelectorAll('dd')].map((value) => value.textContent),
    ).toEqual(['openai/gpt-5.2', 'API Key']);
    getSearchableTrigger('agent-model').blur();
    // An empty chain renders no row dropdowns, only the single add affordance.
    expect(
      document.querySelectorAll('[id^="agent-fallback-model-"]'),
    ).toHaveLength(0);
    expect(
      document.querySelectorAll('.agent-model-settings__fallback-add'),
    ).toHaveLength(1);
    expect(document.querySelectorAll('#agent-thinking-effort')).toHaveLength(1);
    expect(document.querySelectorAll('#agent-temperature')).toHaveLength(1);
    expect(document.querySelectorAll('#agent-top-p')).toHaveLength(1);
  });

  it('opens advanced sampling and focuses an invalid field when saving the continuous page', async () => {
    rpcMock.mockImplementation(createAgentsRpcMock());
    mountedComponent = mount(AgentsView, { target: document.body });
    flushSync();
    await waitForCondition(() => document.querySelector('#agent-temperature'));
    const temperature = document.querySelector('#agent-temperature');
    const options = document.querySelector('#agent-model-details');
    expect(options.contains(temperature)).toBe(true);
    const details = document.querySelector(
      '[aria-controls="agent-model-details"]',
    );
    expect(details.getAttribute('aria-expanded')).toBe('false');
    expect(options.hidden).toBe(true);
    details.click();
    flushSync();
    expect(details.getAttribute('aria-expanded')).toBe('true');
    expect(options.hidden).toBe(false);
    setTextInputValue('agent-temperature', 'invalid');
    details.click();
    flushSync();
    expect(options.hidden).toBe(true);
    getButton(t('common.save')).click();
    await waitForCondition(() => document.activeElement === temperature);
    expect(details.getAttribute('aria-expanded')).toBe('true');
    expect(options.hidden).toBe(false);
    expect(temperature.getAttribute('aria-invalid')).toBe('true');

    // Correcting to the saved value needs no RPC, but clears stale feedback.
    setTextInputValue('agent-temperature', '0,10');
    flushSync();
    expect(
      document.querySelector('.agent-detail-footer .save-status button'),
    ).toBeNull();
    expect(temperature.getAttribute('aria-invalid')).not.toBe('true');
    expect(
      document.querySelector('.agent-detail-pane [role="alert"]'),
    ).toBeNull();
    expect(getAgentUpdateCalls()).toHaveLength(0);

    setTextInputValue('agent-temperature', '3');
    submitAgentForm();
    await waitForCondition(
      () => temperature.getAttribute('aria-invalid') === 'true',
    );
    vi.useFakeTimers();
    setTextInputValue('agent-temperature', '0.7');
    temperature.blur();
    await vi.advanceTimersByTimeAsync(800);
    flushSync();
    expect(getAgentUpdateCalls()).toHaveLength(1);
    expect(getAgentUpdateCalls()[0][1].temperature).toBe(0.7);
    expect(temperature.getAttribute('aria-invalid')).not.toBe('true');
    expect(
      document.querySelector('.agent-detail-pane [role="alert"]'),
    ).toBeNull();
  });

  it('lists canonical model ids without a suffix when each Provider has one usable connection', async () => {
    const go = {
      id: 'opencode-go/minimax-m3',
      provider_id: 'opencode-go',
      capabilities: { tools: true },
      context_window: 128000,
      available_accounts: { 'api-key': ['default'] },
    };
    rpcMock.mockImplementation(
      createAgentsRpcMock({
        models: [openaiModel(), anthropicModel(), go],
        agents: [
          { ...baseAgent(), fallback_models: [`${ANTHROPIC_MODEL}::api-key`] },
        ],
        connections: [
          usableConnection('anthropic:api-key', 'anthropic', 'API Key'),
          usableConnection('openai:api-key', 'openai', 'API Key'),
          {
            ...usableConnection(
              'opencode-go:api-key',
              go.provider_id,
              'API Key',
            ),
            accounts: [{ id: 'default', usable: true }],
          },
        ],
      }),
    );

    mountedComponent = mount(AgentsView, { target: document.body });
    flushSync();

    await waitForCondition(
      () =>
        modelTriggerLabel() === 'openai/gpt-5.2' &&
        fallbackTriggerLabel() === ANTHROPIC_MODEL,
      100,
    );
    expect(rpcMock).toHaveBeenCalledWith('model.list');

    await openSearchableDropdown('agent-model');
    const modelOptionLabels = searchableOptionLabels('agent-model');
    await openSearchableDropdown('agent-fallback-model-0');
    const fallbackOptionLabels = searchableOptionLabels(
      'agent-fallback-model-0',
    );

    for (const labels of [modelOptionLabels, fallbackOptionLabels]) {
      expect(labels.filter((label) => label.startsWith(go.id))).toEqual([
        go.id,
      ]);
      expect(labels).toContain('openai/gpt-5.2');
      expect(labels).toContain(ANTHROPIC_MODEL);
      expect(labels).not.toContain('openai/gpt-5.2 (API Key)');
      expect(labels).not.toContain('openai / GPT-5.2');
    }
  });

  it('hides unsuitable models behind the show-all toggle and badges them', async () => {
    rpcMock.mockImplementation(
      createAgentsRpcMock({
        models: [
          openaiModel(),
          {
            id: 'ollama/tiny',
            provider_id: 'ollama',
            model_id: 'tiny',
            name: 'Tiny',
            capabilities: { tools: false },
            context_window: 262144,
            effective_context_window: 16384,
            local: true,
          },
        ],
        connections: [
          usableConnection('openai:api-key', 'openai', 'API Key'),
          usableConnection('ollama:local', 'ollama', 'Local'),
        ],
      }),
    );

    mountedComponent = mount(AgentsView, { target: document.body });
    flushSync();

    await waitForCondition(() => modelTriggerLabel() !== '', 100);

    // Default view: the unsuitable local model is hidden.
    await openSearchableDropdown('agent-model');
    expect(searchableOptionLabels('agent-model')).not.toContain('ollama/tiny');

    // The footer toggle reveals it with an honest badge.
    const footer = getSearchablePanel('agent-model').querySelector(
      '.searchable-dropdown__footer',
    );
    expect(footer).toBeTruthy();
    footer.dispatchEvent(new MouseEvent('click', { bubbles: true }));
    flushSync();

    const revealed = Array.from(
      getSearchablePanel('agent-model').querySelectorAll(
        '.searchable-dropdown__option',
      ),
    ).find((option) => option.textContent.includes('ollama/tiny'));
    expect(revealed).toBeTruthy();
    expect(
      revealed.querySelector('.searchable-dropdown__option-meta'),
    ).toBeTruthy();
  });

  it('preserves a saved unavailable model value in the searchable dropdown', async () => {
    const unavailable = t('agents.form.modelUnavailableOption', {
      model: 'legacy/custom-model',
    });
    rpcMock.mockImplementation(
      createAgentsRpcMock({
        agents: [{ ...baseAgent(), model: 'legacy/custom-model' }],
        models: [openaiModel()],
      }),
    );

    mountedComponent = mount(AgentsView, { target: document.body });
    flushSync();

    await waitForCondition(() => modelTriggerLabel() === unavailable, 100);

    await openSearchableDropdown('agent-model');
    const modelOptionLabels = searchableOptionLabels('agent-model');
    expect(modelOptionLabels).toContain(unavailable);
    expect(modelOptionLabels).toContain('openai/gpt-5.2');
  });

  it('keeps a saved unsuffixed model available and omits unchanged resolved fields on save', async () => {
    rpcMock.mockImplementation(
      createAgentsRpcMock({
        agents: [
          {
            ...baseAgent(),
            model: 'openai/gpt-5.2',
            fallback_models: ['openai/gpt-5.2-mini'],
            temperature: '0.6',
            thinking_effort: 'high',
          },
        ],
        connections: [
          usableConnection('openai:subscription', 'openai', 'ChatGPT Plus/Pro'),
          usableConnection('openai:api-key', 'openai', 'API Key'),
        ],
      }),
    );

    mountedComponent = mount(AgentsView, { target: document.body });
    flushSync();

    await waitForCondition(() => modelTriggerLabel() === 'openai/gpt-5.2', 100);

    await openSearchableDropdown('agent-model');
    const modelOptionLabels = searchableOptionLabels('agent-model');
    expect(modelOptionLabels).toContain('openai/gpt-5.2');
    expect(modelOptionLabels).toContain('openai/gpt-5.2 (ChatGPT Plus/Pro)');
    expect(modelOptionLabels).toContain('openai/gpt-5.2 (API Key)');
    expect(modelOptionLabels).not.toContain(
      t('agents.form.modelUnavailableOption', {
        model: 'openai/gpt-5.2',
      }),
    );

    setTextInputValue('agent-name', 'Alpha Prime');

    expect(await submitAndReadUpdate()).toEqual({
      id: 'alpha',
      expected_incarnation: baseAgent().created_at,
      name: 'Alpha Prime',
    });
  });

  it('filters searchable options and sends the selected model and fallback with connection suffixes', async () => {
    rpcMock.mockImplementation(
      createAgentsRpcMock({
        connections: [
          usableConnection('openai:subscription', 'openai', 'ChatGPT Plus/Pro'),
          usableConnection('openai:api-key', 'openai', 'API Key'),
          usableConnection('anthropic:api-key', 'anthropic', 'API Key'),
        ],
      }),
    );

    mountedComponent = mount(AgentsView, { target: document.body });
    flushSync();

    // The connection suffix appears once both the Agent and the connection
    // catalog have loaded.
    await waitForCondition(
      () => modelTriggerLabel() === 'openai/gpt-5.2 (API Key)',
      100,
    );

    await openSearchableDropdown('agent-model');
    setSearchableFilter('agent-model', 'Plus');
    expect(searchableOptionLabels('agent-model')).toEqual([
      'openai/gpt-5.2 (ChatGPT Plus/Pro)',
    ]);
    selectSearchableOption('agent-model', 'openai/gpt-5.2 (ChatGPT Plus/Pro)');
    await waitForCondition(
      () => modelTriggerLabel() === 'openai/gpt-5.2 (ChatGPT Plus/Pro)',
      100,
    );

    // The chain starts empty: add a row, then pick the fallback model.
    document.body
      .querySelector('.agent-model-settings__fallback-add')
      .dispatchEvent(new MouseEvent('click', { bubbles: true }));
    flushSync();

    await openSearchableDropdown('agent-fallback-model-0');
    setSearchableFilter('agent-fallback-model-0', 'anthropic');
    selectSearchableOption('agent-fallback-model-0', ANTHROPIC_MODEL);
    await waitForCondition(
      () => fallbackTriggerLabel() === ANTHROPIC_MODEL,
      100,
    );

    expect(await submitAndReadUpdate()).toMatchObject({
      id: 'alpha',
      model: 'openai/gpt-5.2::subscription',
      fallback_models: [`${ANTHROPIC_MODEL}::api-key`],
    });
  });

  it('sends empty values after clearing model, fallback rows, temperature and thinking effort', async () => {
    rpcMock.mockImplementation(
      createAgentsRpcMock({
        agents: [
          {
            ...baseAgent(),
            thinking_effort: 'high',
            fallback_models: [`${ANTHROPIC_MODEL}::api-key`],
          },
        ],
        connections: [
          usableConnection('openai:api-key', 'openai', 'API Key'),
          usableConnection('anthropic:api-key', 'anthropic', 'API Key'),
        ],
      }),
    );

    mountedComponent = mount(AgentsView, { target: document.body });
    flushSync();

    await waitForCondition(
      () =>
        modelTriggerLabel() === 'openai/gpt-5.2' &&
        fallbackTriggerLabel() === ANTHROPIC_MODEL &&
        thinkingTriggerLabel() === t('agents.form.effortLevel.high'),
      100,
    );

    const temperature = temperatureInput();
    temperature.value = '';
    temperature.dispatchEvent(new Event('input', { bubbles: true }));
    flushSync();

    chooseSegment('agent-thinking-effort', DEFAULT_LEVEL('medium'));

    const notConfigured = t('inherit.optionNotConfigured');
    await openSearchableDropdown('agent-model');
    selectSearchableOption('agent-model', notConfigured);
    await waitForCondition(() => modelTriggerLabel() === notConfigured, 100);

    // Removing the only chain row clears the fallback list.
    document.querySelector('[aria-controls="agent-model-details"]').click();
    flushSync();
    document.body
      .querySelector('.agent-model-settings__fallback-remove')
      .dispatchEvent(new MouseEvent('click', { bubbles: true }));
    flushSync();

    expect(await submitAndReadUpdate()).toMatchObject({
      id: 'alpha',
      model: '',
      fallback_models: [],
      temperature: null,
      thinking_effort: null,
    });
  });

  it('replaces the thinking effort with a note for a non-reasoning model', async () => {
    rpcMock.mockImplementation(
      createAgentsRpcMock({
        agents: [
          { ...baseAgent(), model: 'openai/gpt-5.2', thinking_effort: '' },
        ],
        models: [reasoningModel({ supported: false, levels: [] })],
      }),
    );

    mountedComponent = mount(AgentsView, { target: document.body });
    flushSync();

    await waitForCondition(() => modelTriggerLabel() === 'openai/gpt-5.2', 100);

    expect(segmentOptions('agent-thinking-effort')).toHaveLength(0);
    expect(
      document.body.querySelector('#agent-thinking-effort').textContent,
    ).toContain(t('agents.form.thinkingEffortNone'));
  });

  it('offers the model ladder and saves the nearest effort when switching models', async () => {
    rpcMock.mockImplementation(
      createAgentsRpcMock({
        agents: [
          { ...baseAgent(), model: ANTHROPIC_MODEL, thinking_effort: 'medium' },
        ],
        models: [
          reasoningModel({ supported: true, levels: ['high', 'xhigh'] }),
          anthropicModel(),
        ],
      }),
    );

    mountedComponent = mount(AgentsView, { target: document.body });
    flushSync();

    await waitForCondition(() => modelTriggerLabel() === ANTHROPIC_MODEL, 100);
    const level = (name) => t(`agents.form.effortLevel.${name}`);
    // The own level equals the inherited one, so the marked option shows it.
    expect(thinkingTriggerLabel()).toBe(DEFAULT_LEVEL('medium'));
    await openSearchableDropdown('agent-model');
    selectSearchableOption('agent-model', 'openai/gpt-5.2');
    await flushAsyncUpdates();
    // The effort snaps to the nearest offered level and says so.
    expect(thinkingTriggerLabel()).toBe(DEFAULT_LEVEL('high'));
    expect(document.querySelector('.cfg-note[role="status"]')).not.toBeNull();

    // "none" always applies; the rest are exactly the ladder, the inherited
    // level (medium, snapped to high) marked "(default)".
    expect(segmentLabels('agent-thinking-effort')).toEqual([
      level('none'),
      DEFAULT_LEVEL('high'),
      level('xhigh'),
    ]);

    const update = await submitAndReadUpdate();
    expect(update).toMatchObject({
      model: 'openai/gpt-5.2::api-key',
      thinking_effort: 'high',
    });
  });

  it.each(['', 'openai/gpt-5.2::api-key'])(
    'marks the lowest mandatory effort when %j is the own Model and the default is none',
    async (ownModel) => {
      rpcMock.mockImplementation(
        createAgentsRpcMock({
          models: [
            reasoningModel({
              supported: true,
              mandatory: true,
              levels: ['xhigh', 'high'],
            }),
          ],
          agents: [
            {
              ...baseAgent(),
              config: {
                model: ownModel,
                fallback_models: [],
                temperature: null,
                thinking_effort: null,
              },
              effective: {
                model: {
                  value: 'openai/gpt-5.2',
                  source: ownModel ? 'agent' : 'global_default',
                  inherited: 'openai/gpt-5.2',
                },
                fallback_models: { value: null, source: null },
                temperature: { value: 0.7, source: 'global_default' },
                thinking_effort: {
                  value: 'none',
                  source: 'global_default',
                  inherited: 'none',
                },
              },
            },
          ],
        }),
      );
      mountedComponent = mount(AgentsView, { target: document.body });
      flushSync();

      const modelLabel = ownModel
        ? 'openai/gpt-5.2'
        : t('common.defaultOption', { label: 'openai/gpt-5.2' });
      await waitForCondition(() => modelTriggerLabel() === modelLabel, 100);
      expect(segmentLabels('agent-thinking-effort')).toEqual([
        DEFAULT_LEVEL('high'),
        t('agents.form.effortLevel.xhigh'),
      ]);
      expect(thinkingTriggerLabel()).toBe(DEFAULT_LEVEL('high'));
      expect(getAgentUpdateCalls()).toHaveLength(0);
    },
  );

  it('shows the sampling inherit hint, the Model recommendation and a reset affordance', async () => {
    rpcMock.mockImplementation(
      createAgentsRpcMock({
        models: [{ ...openaiModel(), recommended_top_p: 0.95 }],
        agents: [
          {
            ...baseAgent(),
            temperature: '0.9',
            config: {
              model: 'openai/gpt-5.2::api-key',
              fallback_models: [],
              temperature: 0.9,
              thinking_effort: null,
            },
            effective: {
              model: { value: 'openai/gpt-5.2', source: 'agent' },
              fallback_models: { value: null, source: null },
              temperature: { value: 0.9, source: 'agent' },
              thinking_effort: {
                value: 0.5,
                source: 'global_default',
              },
            },
          },
        ],
      }),
    );

    mountedComponent = mount(AgentsView, { target: document.body });
    flushSync();

    await waitForCondition(() => temperatureInput()?.value === '0.9', 100);

    // While a value is typed, a reset-to-inherit affordance is present and the
    // inherit hint is hidden.
    const resetButton = getButtonByAriaLabel('Reset to inherited value');
    expect(document.querySelector('#agent-temperature-help')).toBeNull();

    resetButton.click();
    flushSync();

    // Clearing the field switches to the inherit state: hint appears, reset gone.
    await waitForCondition(() => temperatureInput()?.value === '', 100);
    expect(
      document.body.querySelector('[aria-label="Reset to inherited value"]'),
    ).toBeNull();
    expect(document.querySelector('#agent-temperature-help')).toBeTruthy();

    // The selected Model's recommendation fills the field only on request.
    const topP = document.querySelector('#agent-top-p');
    expect(topP.value).toBe('');
    getButton(t('sampling.useRecommendation', { value: 0.95 })).click();
    flushSync();
    expect(topP.value).toBe('0.95');
    expect(await submitAndReadUpdate()).toEqual({
      id: 'alpha',
      expected_incarnation: baseAgent().created_at,
      temperature: null,
      top_p: 0.95,
    });
  });

  it('reloads the catalog on modelsRefreshToken and defers the option swap while a picker is open', async () => {
    let models = [openaiModel()];
    const handler = createAgentsRpcMock({
      connections: [
        usableConnection('openai:api-key', 'openai', 'API Key'),
        usableConnection('anthropic:api-key', 'anthropic', 'API Key'),
      ],
    });
    rpcMock.mockImplementation(async (method, params) =>
      method === 'model.list' ? { models } : handler(method, params),
    );
    const refreshCatalog = async (nextModels, token) => {
      const modelListBefore = modelListCallCount();
      const connectionListBefore = connectionListCallCount();
      models = nextModels;
      props.modelsRefreshToken = token;
      flushSync();
      await waitForCondition(() => modelListCallCount() > modelListBefore);
      await flushAsyncUpdates(6);
      expect(connectionListCallCount()).toBeGreaterThan(connectionListBefore);
    };

    const props = reactiveProps({ modelsRefreshToken: 0 });
    mountedComponent = mount(AgentsView, { target: document.body, props });
    flushSync();
    await waitForCondition(() => modelTriggerLabel() === 'openai/gpt-5.2');

    // A model DB refresh elsewhere bumps the token; with every picker closed
    // the new catalog applies at once, without a remount.
    await refreshCatalog([openaiModel(), anthropicModel()], 1);
    await openSearchableDropdown('agent-model');
    expect(searchableOptionLabels('agent-model')).toContain(ANTHROPIC_MODEL);

    // A reload that arrives while the picker is open must not change the open
    // option list underfoot.
    await refreshCatalog([openaiModel()], 2);
    expect(getSearchableRoot('agent-model').dataset.state).toBe('open');
    expect(searchableOptionLabels('agent-model')).toContain(ANTHROPIC_MODEL);

    // Closing the picker applies the deferred swap.
    getSearchableTrigger('agent-model').dispatchEvent(
      new MouseEvent('click', { bubbles: true }),
    );
    flushSync();
    await openSearchableDropdown('agent-model');
    expect(searchableOptionLabels('agent-model')).not.toContain(
      ANTHROPIC_MODEL,
    );
  });
});
