// @vitest-environment jsdom

import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { flushSync, mount, unmount } from 'svelte';
import { waitForCondition } from './render.support.js';

import { init } from '../../lib/i18n.js';
import { rpcBackedApiMock } from './apiMock.support.js';
import { reactiveProps } from './reactiveProps.support.svelte.js';

const rpcMock = vi.fn();

vi.mock('svelte', async () => {
  return import('../../../node_modules/svelte/src/index-client.js');
});

vi.mock('$lib/api.js', () =>
  rpcBackedApiMock(rpcMock, {
    listTaskModelTargets: (taskType) =>
      rpcMock('task_model.list_targets', { task_type: taskType }),
    getTaskModelOptions: (taskType, target) =>
      rpcMock('task_model.options', { task_type: taskType, target }),
    updateTaskModelSettings: (modelTasks) =>
      rpcMock('task_model.update', { model_tasks: modelTasks }),
  }),
);

const { default: SettingsLiveVoicePanel } =
  await import('../settings/SettingsLiveVoicePanel.svelte');

const LIVE_TOOLS = ['send_message', 'end_call'];
const TOOLS = [
  { name: 'web_search', family: 'web', activation: 'configurable' },
  { name: 'memory', family: null, activation: 'memory_mode' },
  ...LIVE_TOOLS.map((name) => ({
    name,
    family: 'live',
    activation: 'configurable',
    constraints: ['live_call'],
  })),
];
const LIVE_POLICY = Object.freeze({
  mode: 'selected',
  allowed: LIVE_TOOLS,
  granted: LIVE_TOOLS,
});
const AGENTS = Object.freeze({
  'live-voice': {
    id: 'live-voice',
    name: 'Live voice',
    builtin: 'live_voice',
    tool_access: LIVE_POLICY,
    effective: {},
  },
  'live-backend': {
    id: 'live-backend',
    name: 'Live backend',
    builtin: 'live_backend',
    tool_access: LIVE_POLICY,
    effective: {},
  },
});

const subscription = 'openai/chatgpt-live::subscription';
const apiKey = 'openai/gpt-live-1.2::api-key';
const google = 'google/gemini-live-1::api-key';
const targets = [
  {
    id: subscription,
    label: 'GPT-Live (ChatGPT default)',
    provider_id: 'openai',
  },
  { id: apiKey, label: 'GPT-Live 1.2', provider_id: 'openai' },
  { id: google, label: 'Gemini', provider_id: 'google' },
];

function selectField(name, ...choices) {
  return {
    name,
    label: name,
    type: 'select',
    default: choices[0],
    options: choices.map((value) => ({ value, label: value })),
  };
}

function serve({ sessions = [] } = {}) {
  rpcMock.mockImplementation(async (method, params) => {
    if (method === 'model.list') return { models: [] };
    if (method === 'connection.list') return { connections: [] };
    if (method === 'tool.list') return { tools: TOOLS };
    if (method === 'agent.get') return AGENTS[params.id];
    if (method === 'agent.update') return { ...AGENTS[params.id], ...params };
    if (method === 'session.list') return { sessions, next_cursor: null };
    if (method === 'task_model.list_targets') return { targets };
    if (method === 'task_model.options') {
      if (params.target === subscription)
        return {
          fields: [
            selectField('voice', 'auto', 'maple'),
            selectField('backend', 'vbot'),
          ],
        };
      if (params.target === google)
        return { fields: [selectField('backend', 'none', 'vbot')] };
      return {
        fields: [
          selectField('voice', 'marin', 'willow'),
          selectField('backend', 'vbot', 'openai'),
          selectField('openai_backend_model', 'gpt-6-luna', 'gpt-6-sol'),
        ],
      };
    }
    if (method === 'task_model.update') return params;
    throw new Error(`Unexpected RPC method: ${method}`);
  });
}

describe('SettingsLiveVoicePanel', () => {
  let mountedComponent;

  beforeEach(() => {
    document.body.innerHTML = '';
    init('en');
    rpcMock.mockReset();
    mountedComponent = null;
  });

  afterEach(async () => {
    if (mountedComponent) {
      await unmount(mountedComponent);
      mountedComponent = null;
    }
    document.body.innerHTML = '';
  });

  function render(props = {}) {
    const state = reactiveProps({ settings: { model_tasks: {} }, ...props });
    mountedComponent = mount(SettingsLiveVoicePanel, {
      target: document.body,
      props: state,
    });
    flushSync();
    return state;
  }

  const calls = (method) =>
    rpcMock.mock.calls
      .filter(([name]) => name === method)
      .map(([, params]) => params);

  it('saves only the chosen Chat Agent and queues Session edits behind that save', async () => {
    serve();
    const backend = rpcMock.getMockImplementation();
    const first = Promise.withResolvers();
    rpcMock.mockImplementation(async (method, params) => {
      if (method !== 'settings.update') return backend(method, params);
      if (calls(method).length === 1) await first.promise;
      return {
        ...props.settings,
        live_assistant: {
          ...params.base.live_assistant,
          ...params.live_assistant,
        },
      };
    });
    const onCommit = vi.fn((next) => (props.settings = next));
    const props = render({
      onCommit,
      agents: [
        { id: 'alex', name: 'Alex', placement: { kind: 'chat' } },
        { id: 'helper', placement: { kind: 'helper' } },
        { id: 'extension', extension_owner: 'factory' },
        { id: 'private', placement: { kind: 'private', owner_id: 'alex' } },
        ...Object.values(AGENTS),
      ],
    });
    const mode = document.getElementById('settings-live-session-mode');
    const picker = document.getElementById('settings-live-assistant');
    const operator = document.querySelector('[data-live-tools="voice"]');
    const requests = document.querySelector('[data-live-backend]');
    expect(mode.closest('.s-row').hidden).toBe(true);
    expect(calls('settings.update')).toEqual([]);
    function choices() {
      picker.click();
      flushSync();
      return document.querySelectorAll(
        '#settings-live-assistant-listbox [role="option"]',
      );
    }
    const options = choices();
    expect(options).toHaveLength(2);
    expect(options[1].textContent).toContain('Alex');
    options[1].click();
    flushSync();
    expect(mode.closest('.s-row').hidden).toBe(false);
    expect(mode.querySelector('[aria-checked="true"]').dataset.value).toBe(
      'fixed',
    );
    expect(operator.hidden && requests.hidden).toBe(true);
    mode.querySelector('[data-value="active"]').click();
    flushSync();
    expect(calls('settings.update')).toHaveLength(1);
    first.resolve();
    await waitForCondition(() => onCommit.mock.calls.length === 2);
    expect(calls('settings.update')).toEqual([
      {
        live_assistant: { agent_id: 'alex' },
        base: { live_assistant: { agent_id: '', session_mode: 'fixed' } },
      },
      {
        live_assistant: { session_mode: 'active' },
        base: { live_assistant: { agent_id: 'alex', session_mode: 'fixed' } },
      },
    ]);
    expect(onCommit.mock.calls.map(([, section]) => section)).toEqual([
      'live_assistant',
      'live_assistant',
    ]);

    // A partial Agent roster must never clear or replace a saved assistant.
    props.agents = [];
    flushSync();
    expect(picker.textContent).toContain('alex');
    expect(mode.querySelector('[data-value="active"]').disabled).toBe(true);
    const missing = choices();
    expect(missing[1].disabled).toBe(true);
    missing[0].click();
    await waitForCondition(() => onCommit.mock.calls.length === 3);
    expect(props.settings.live_assistant).toEqual({
      agent_id: '',
      session_mode: 'active',
    });
    expect(operator.hidden || requests.hidden).toBe(false);
    expect(calls('agent.update')).toEqual([]);
    expect(calls('task_model.update')).toEqual([]);
  });

  it('shows the built-in editors used by the chosen Backend and any fallback', async () => {
    serve();
    const binding = { target: apiKey, options: {} };
    const props = render({
      settings: { model_tasks: { live_voice: binding } },
    });
    const voice = document.querySelector('[data-live-tools="voice"]');
    const backend = document.querySelector('[data-live-backend]');
    const picker = () =>
      document.getElementById('task-model-live_voice-backend');
    await waitForCondition(() => picker() && voice.hidden);
    expect(backend.hidden).toBe(false);
    // Changing the draft affects the controls before autosave settles.
    picker().click();
    flushSync();
    document.querySelectorAll('[role="option"]')[1].click();
    flushSync();
    expect(voice.hidden).toBe(false);
    expect(backend.hidden).toBe(true);
    picker().click();
    flushSync();
    document.querySelectorAll('[role="option"]')[0].click();
    flushSync();
    expect(voice.hidden).toBe(true);

    props.settings = {
      model_tasks: {
        live_voice: {
          ...binding,
          fallbacks: [{ target: google, options: {} }],
        },
      },
    };
    await waitForCondition(() =>
      document.getElementById(
        `task-model-live_voice::fallback::${google}-backend`,
      ),
    );
    expect(voice.hidden).toBe(false);
    expect(backend.hidden).toBe(false);
  });

  it('keeps Backend options for every target when resetting the personal assistant’s voice', async () => {
    serve();
    const target = apiKey;
    const backup = subscription;
    const fallback = { target: backup, options: { backend: 'vbot' } };
    const routing = { backend: 'openai', openai_backend_model: 'gpt-6-sol' };
    const model_tasks = {
      live_voice: {
        target,
        options: { ...routing, voice: 'willow' },
        fallbacks: [fallback],
      },
    };
    const onCommit = vi.fn(
      (next) => (props.settings = { ...props.settings, ...next }),
    );
    const props = render({
      onCommit,
      settings: { model_tasks },
      agents: [{ id: 'alex' }],
    });
    const field = (name) =>
      document.getElementById(`task-model-live_voice-${name}`);
    const fallbackBackend = () =>
      document.getElementById(
        `task-model-live_voice::fallback::${backup}-backend`,
      );
    await waitForCondition(() => field('backend') && fallbackBackend());
    expect(
      document.querySelector('.s-task-model-fallbacks').textContent,
    ).toContain('GPT-Live (ChatGPT default)');
    props.settings = {
      model_tasks,
      live_assistant: { agent_id: 'alex', session_mode: 'new' },
    };
    flushSync();
    expect(field('backend')).toBeNull();
    expect(field('openai_backend_model')).toBeNull();
    expect(fallbackBackend()).toBeNull();
    expect(field('voice')).toBeTruthy();
    expect(calls('task_model.update')).toEqual([]);
    document.querySelector('.s-task-model-reset').click();
    flushSync();
    expect(document.querySelector('.s-task-model-reset')).toBeNull();
    document.querySelector('.save-status button').click();
    await waitForCondition(() => onCommit.mock.calls.length === 1);
    expect(onCommit.mock.calls[0][1]).toBe('model_tasks.live_voice');
    expect(calls('task_model.update')).toEqual([
      {
        model_tasks: {
          live_voice: { target, options: routing, fallbacks: [fallback] },
        },
      },
    ]);
    expect(calls('settings.update')).toEqual([]);
  });

  it('keeps newer catalogs when superseded Model and Tool reads finish later', async () => {
    serve();
    const backend = rpcMock.getMockImplementation();
    const firstModels = Promise.withResolvers();
    const firstTools = Promise.withResolvers();
    rpcMock.mockImplementation((method, params) => {
      if (method === 'model.list' && calls(method).length === 1)
        return firstModels.promise;
      if (method === 'tool.list' && calls(method).length === 1)
        return firstTools.promise;
      return backend(method, params);
    });
    const onError = vi.fn();
    const props = render({
      modelsRefreshToken: 0,
      agentsRefreshToken: 0,
      onError,
    });
    props.modelsRefreshToken++;
    props.agentsRefreshToken++;
    flushSync();
    const tool = () => document.querySelector('[data-tool-name="web_search"]');
    await waitForCondition(tool);
    firstModels.reject(new Error('superseded catalog failure'));
    firstTools.resolve({ tools: [] });
    await Promise.allSettled([firstModels.promise, firstTools.promise]);
    flushSync();
    expect(tool()).toBeTruthy();
    expect(onError.mock.calls.filter(([message]) => message)).toEqual([]);
  });

  it('saves the Tools of the voice and backend Agents with agent.update', async () => {
    serve();
    render();
    const editors = () => [
      ...document.body.querySelectorAll('.tool-access-editor'),
    ];
    await waitForCondition(() => editors().length === 2);
    const [voiceTools, backendTools] = editors();
    const chip = (editor, name) =>
      editor.querySelector(`[data-tool-name="${name}"]`);

    // A Live Agent lists the Live call Tools but no automatic Tool.
    expect(chip(voiceTools, 'send_message')).not.toBeNull();
    expect(chip(voiceTools, 'memory')).toBeNull();
    // The backend Agent's Model is set here too.
    expect(
      document.getElementById('settings-live-backend-model'),
    ).not.toBeNull();

    chip(voiceTools, 'end_call').click();
    chip(backendTools, 'web_search').click();
    flushSync();
    document.body.querySelector('.save-status button').click();
    await waitForCondition(() => calls('agent.update').length === 2);

    expect(calls('agent.update')).toEqual([
      {
        tool_access: {
          mode: 'selected',
          allowed: ['send_message'],
          granted: ['send_message'],
        },
        id: 'live-voice',
      },
      {
        tool_access: {
          mode: 'selected',
          allowed: [...LIVE_TOOLS, 'web_search'],
          granted: LIVE_TOOLS,
        },
        id: 'live-backend',
      },
    ]);
  });

  it('opens the voice recording and the linked backend Session of a recent call', async () => {
    serve({
      sessions: [
        { id: 'call-2', title: 'Live call · 2026-10-07 09:30' },
        {
          id: 'call-1',
          auto_title: 'Live call · 2026-10-06 18:00',
          live_backend_session_id: 'backend-1',
        },
      ],
    });
    const onOpenSession = vi.fn();
    render({ onOpenSession });
    await waitForCondition(
      () => document.body.querySelectorAll('[data-live-call]').length === 2,
    );

    expect(calls('session.list')).toEqual([
      { agent_id: 'live-voice', limit: 10 },
    ]);
    const row = document.body.querySelector('[data-live-call="call-1"]');
    expect(row.querySelector('.s-row-label').textContent).toBe(
      'Live call · 2026-10-06 18:00',
    );
    row.querySelector('button').click();
    expect(onOpenSession).toHaveBeenCalledWith('live-voice', 'call-1');
    row.querySelectorAll('button')[1].click();
    expect(onOpenSession).toHaveBeenCalledWith('live-backend', 'backend-1');
    expect(
      document.body.querySelectorAll('[data-live-call="call-2"] button'),
    ).toHaveLength(1);
  });
});
