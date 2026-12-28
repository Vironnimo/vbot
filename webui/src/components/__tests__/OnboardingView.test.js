// @vitest-environment jsdom

import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { flushSync, mount, unmount } from 'svelte';

import { init, t } from '../../lib/i18n.js';
import { rpcBackedApiMock } from './apiMock.support.js';
import { reactiveProps } from './reactiveProps.support.svelte.js';

const rpcMock = vi.fn();

vi.mock('svelte', async () => {
  return import('../../../node_modules/svelte/src/index-client.js');
});

vi.mock('$lib/api.js', () => rpcBackedApiMock(rpcMock));

const { default: OnboardingView } = await import('../OnboardingView.svelte');

// A `settings.get` payload for a fresh install; OpenRouter flips to configured
// once a key is set.
function settingsPayload(connected) {
  return {
    providers: {
      items: [
        {
          id: 'openrouter',
          name: 'OpenRouter',
          connections: [
            {
              id: 'openrouter:api-key',
              type: 'api_key',
              label: 'API Key',
              configured: connected,
              enabled: true,
              usable: connected,
              credential_key: 'OPENROUTER_API_KEY',
              accounts: connected
                ? [{ id: 'default', usable: true, source: 'data_dir' }]
                : [],
            },
          ],
        },
        {
          id: 'openai',
          name: 'OpenAI',
          connections: [
            {
              id: 'openai:api-key',
              type: 'api_key',
              label: 'API Key',
              configured: false,
              credential_key: 'OPENAI_API_KEY',
              accounts: [],
            },
            {
              id: 'openai:subscription',
              type: 'oauth',
              label: 'ChatGPT Plus/Pro',
              configured: false,
              connectable: true,
              accounts: [],
            },
          ],
        },
        {
          id: 'ollama',
          name: 'Ollama',
          connections: [
            {
              id: 'ollama:local',
              type: 'none',
              label: 'Local',
              configured: true,
              enabled: false,
              usable: false,
              accounts: [{ id: 'default', usable: true, source: 'none' }],
            },
          ],
        },
      ],
    },
  };
}

function openrouterModels() {
  return [
    {
      id: 'openrouter/anthropic/claude-sonnet-4',
      provider_id: 'openrouter',
      model_id: 'anthropic/claude-sonnet-4',
      name: 'Claude Sonnet 4',
      capabilities: { tools: true },
      context_window: 200000,
      effective_context_window: 200000,
      connections: [],
    },
    {
      id: 'openrouter/meta/llama-3-8b:free',
      provider_id: 'openrouter',
      model_id: 'meta/llama-3-8b:free',
      name: 'Llama 3 8B (free)',
      capabilities: { tools: true },
      context_window: 131072,
      effective_context_window: 131072,
      connections: [],
    },
  ];
}

function openrouterConnections(connected) {
  return [
    {
      id: 'openrouter:api-key',
      provider_id: 'openrouter',
      label: 'API Key',
      usable: connected,
      accounts: [{ id: 'default', usable: connected }],
    },
  ];
}

function mainAgent() {
  return {
    id: 'main',
    name: 'Main',
    model: '',
    fallback_models: [],
    workspace: '/data/workspace-main',
    temperature: null,
    thinking_effort: '',
    memory_prompt_mode: 'agent_user',
    tool_access: { mode: 'all' },
    allowed_skills: ['*'],
    custom_system_prompt_enabled: false,
    current_session_id: '',
  };
}

// One mutable server-ish fixture so a test can flip credential/model state as
// the flow progresses.
function createServer({ modelsAvailable = true } = {}) {
  const state = {
    connected: false,
    connectedConnections: new Set(),
    modelsAvailable,
    lastAgentUpdate: null,
    setup: {
      status: 'pending',
      step: 'provider',
      agent_id: 'main',
      auto_show: true,
    },
  };
  const rpc = (method, params) => {
    switch (method) {
      case 'setup.get':
        return Promise.resolve(state.setup);
      case 'setup.update':
        state.setup = { ...state.setup, step: params.step };
        return Promise.resolve(state.setup);
      case 'setup.finish':
        state.setup = {
          ...state.setup,
          status: state.lastAgentUpdate ? 'completed' : 'skipped',
          auto_show: false,
        };
        return Promise.resolve(state.setup);
      case 'managed_service.get':
        return Promise.resolve({
          id: 'searxng',
          name: 'SearXNG',
          available: false,
          state: 'idle',
        });
      case 'skill.inventory':
        return Promise.resolve({ skills: [] });
      case 'extensions.list':
        return Promise.resolve({
          extensions: [],
          settings: { disabled: [], config: {} },
        });
      case 'settings.get': {
        const settings = settingsPayload(state.connected);
        for (const provider of settings.providers.items) {
          for (const connection of provider.connections) {
            if (state.connectedConnections.has(connection.id)) {
              Object.assign(connection, {
                configured: true,
                added: true,
                enabled: true,
                usable: true,
                accounts: [{ id: 'default', usable: true }],
              });
            }
          }
        }
        return Promise.resolve(settings);
      }
      case 'provider.set_key':
        state.connectedConnections.add(params.connection_id);
        if (params.provider_id === 'openrouter') state.connected = true;
        return Promise.resolve({ verification: 'verified' });
      case 'model.refresh_db':
        return Promise.resolve({ providers: [], model_count: 0 });
      case 'model.list':
        return Promise.resolve({
          models: state.modelsAvailable ? openrouterModels() : [],
        });
      case 'connection.list':
        return Promise.resolve({
          connections: openrouterConnections(state.connected),
        });
      case 'agent.get':
        return Promise.resolve(mainAgent());
      case 'agent.update':
        state.lastAgentUpdate = params;
        return Promise.resolve({ ...mainAgent(), model: params.model });
      default:
        return Promise.resolve({});
    }
  };
  return { state, rpc };
}

async function waitFor(assertion, { timeout = 1500 } = {}) {
  const start = Date.now();
  for (;;) {
    try {
      flushSync();
      assertion();
      return;
    } catch (error) {
      if (Date.now() - start > timeout) {
        throw error;
      }
      await new Promise((resolve) => setTimeout(resolve, 5));
    }
  }
}

function byText(selector, text) {
  return Array.from(document.querySelectorAll(selector)).find((element) =>
    element.textContent.includes(text),
  );
}

// Select a Provider and submit its single API-key method.
async function connectProvider() {
  await waitFor(() => {
    expect(byText('.onboarding-provider-row', 'OpenRouter')).toBeTruthy();
  });
  byText('.onboarding-provider-row', 'OpenRouter').click();
  flushSync();

  await waitFor(() => {
    expect(
      document.querySelector('#provider-connect-key-form input'),
    ).toBeTruthy();
  });
  const keyInput = document.querySelector('#provider-connect-key-form input');
  keyInput.value = 'sk-test-key';
  keyInput.dispatchEvent(new Event('input', { bubbles: true }));
  flushSync();

  const form = document.querySelector('#provider-connect-key-form');
  form.dispatchEvent(new Event('submit', { bubbles: true, cancelable: true }));
  await acceptVerifiedKey();
}

async function acceptVerifiedKey() {
  await waitFor(() =>
    expect(
      document.querySelector('.provider-connect-modal [role="status"]')
        ?.textContent,
    ).toContain('accepted the API key'),
  );
  byText('.provider-connect-modal button', t('common.next')).click();
  flushSync();
}

async function openModelPicker() {
  await waitFor(() =>
    expect(document.querySelector('#onboarding-model')).toBeTruthy(),
  );
  document.querySelector('#onboarding-model').click();
  flushSync();
}

function connectedCount(count) {
  return t('onboarding.service.connectedCount', {
    count,
  });
}

async function continueToModels() {
  if (document.querySelector('.onboarding-model-body')) return;
  await waitFor(() =>
    expect(document.querySelector('.onboarding-continue')?.disabled).toBe(
      false,
    ),
  );
  document.querySelector('.onboarding-continue').click();
  await waitFor(() =>
    expect(document.querySelector('.onboarding-model-body')).toBeTruthy(),
  );
}

describe('OnboardingView', () => {
  let mountedComponent;
  let server;

  beforeEach(() => {
    vi.stubGlobal(
      'ResizeObserver',
      class {
        observe() {}
        unobserve() {}
        disconnect() {}
      },
    );
    document.body.innerHTML = '';
    init('en');
    mountedComponent = null;
    server = createServer();
    rpcMock.mockReset();
    rpcMock.mockImplementation((...args) => server.rpc(...args));
  });

  afterEach(async () => {
    if (mountedComponent) {
      await unmount(mountedComponent);
      mountedComponent = null;
    }
    document.body.innerHTML = '';
    rpcMock.mockReset();
    vi.useRealTimers();
    vi.restoreAllMocks();
    vi.unstubAllGlobals();
  });

  it('auto-advances after the first Provider, preselects a Model, and stays on Providers when adding another', async () => {
    mountedComponent = mount(OnboardingView, {
      target: document.body,
      props: { onComplete: vi.fn(), onDismiss: vi.fn(), onToast: vi.fn() },
    });
    flushSync();

    await connectProvider();
    await waitFor(() => {
      expect(document.querySelector('.onboarding-model-body')).toBeTruthy();
      expect(
        document.querySelector(
          '.onboarding-progress li:nth-child(2) [aria-current="step"]',
        ),
      ).toBeTruthy();
      expect(
        document.querySelector('.onboarding-selection')?.textContent,
      ).toContain('Claude Sonnet 4');
      expect(byText('button', 'Start chatting').disabled).toBe(false);
    });
    expect(rpcMock).toHaveBeenCalledWith(
      'provider.set_key',
      expect.objectContaining({
        provider_id: 'openrouter',
        value: 'sk-test-key',
      }),
    );
    expect(rpcMock).toHaveBeenCalledWith('model.list');

    // Clicking the current step must leave the Model untouched.
    document
      .querySelector('.onboarding-progress [aria-current="step"]')
      .click();
    flushSync();
    expect(byText('button', t('onboarding.model.back')).disabled).toBe(false);

    // Adding another Provider keeps the user on the Provider step after connecting.
    byText('button', t('onboarding.model.back')).click();
    await waitFor(() =>
      expect(byText('.onboarding-provider-row', 'OpenAI')).toBeTruthy(),
    );
    expect(server.state.lastAgentUpdate).toBeNull();
    byText('.onboarding-provider-row', 'OpenAI').click();
    flushSync();
    byText('.provider-pick-item', 'API Key').click();
    flushSync();
    const keyInput = document.querySelector('#provider-api-key');
    keyInput.value = 'sk-openai-key';
    keyInput.dispatchEvent(new Event('input', { bubbles: true }));
    document
      .querySelector('#provider-connect-key-form')
      .dispatchEvent(new Event('submit', { bubbles: true, cancelable: true }));
    await acceptVerifiedKey();
    await waitFor(() => {
      expect(document.querySelector('[role="dialog"]')).toBeNull();
      expect(document.querySelector('.onboarding-model-body')).toBeNull();
      expect(
        document.querySelector('.onboarding-connected-summary').textContent,
      ).toContain(connectedCount(2));
    });
  });

  it('starts with an unfiltered Model search and offers a reversible free filter that clears a paid selection', async () => {
    server.state.connected = true;
    mountedComponent = mount(OnboardingView, { target: document.body });
    await continueToModels();
    await openModelPicker();
    await waitFor(() => {
      const search = document.querySelector('.s-dropdown-search input');
      expect(search).toBeTruthy();
      expect(search.value).toBe('');
      expect(byText('.s-dropdown-opt', 'Claude Sonnet')).toBeTruthy();
    });
    byText('.s-dropdown-opt', 'Claude Sonnet').click();
    flushSync();
    expect(byText('button', 'Start chatting').disabled).toBe(false);

    const freeFilter = document.querySelector('.onboarding-free-filter');
    freeFilter.click();
    flushSync();
    expect(freeFilter.getAttribute('aria-pressed')).toBe('true');
    expect(byText('button', 'Start chatting').disabled).toBe(true);
    expect(document.querySelector('.onboarding-selection')).toBeNull();
    await openModelPicker();
    await waitFor(() => {
      expect(byText('.s-dropdown-opt', ':free')).toBeTruthy();
      expect(byText('.s-dropdown-opt', 'Claude Sonnet')).toBeFalsy();
    });
    document
      .querySelector('.s-dropdown-search input')
      .dispatchEvent(
        new KeyboardEvent('keydown', { key: 'Escape', bubbles: true }),
      );
    flushSync();

    freeFilter.click();
    flushSync();
    expect(freeFilter.getAttribute('aria-pressed')).toBe('false');
    await openModelPicker();
    await waitFor(() =>
      expect(byText('.s-dropdown-opt', 'Claude Sonnet')).toBeTruthy(),
    );
  });

  it.each([
    { layout: 'wide', width: 760, previewCount: 10 },
    { layout: 'narrow', width: 320, previewCount: 3 },
  ])(
    'expands a $layout catalog and searches every Provider regardless of the preview',
    async ({ width, previewCount }) => {
      vi.spyOn(HTMLElement.prototype, 'clientWidth', 'get').mockReturnValue(
        width,
      );
      rpcMock.mockImplementation(async (method, params) => {
        const result = await server.rpc(method, params);
        if (method === 'settings.get') {
          for (let index = 0; index < 60; index += 1) {
            result.providers.items.push({
              id: `extra-${index}`,
              name: `Extra ${index}`,
              connections: [{ id: `extra-${index}:key`, type: 'api_key' }],
            });
          }
        }
        return result;
      });
      mountedComponent = mount(OnboardingView, { target: document.body });
      await waitFor(() =>
        expect(
          document.querySelectorAll('.onboarding-provider-row'),
        ).toHaveLength(previewCount),
      );
      expect(byText('button', 'Continue to Model').disabled).toBe(true);
      const expand = byText('button', 'Show all 63 Providers');
      expect(expand.getAttribute('aria-expanded')).toBe('false');
      const previewRows = Array.from(
        document.querySelectorAll('.onboarding-provider-row'),
      );
      expand.click();
      await waitFor(() => {
        expect(document.activeElement.classList).toContain(
          'onboarding-provider-row',
        );
        expect(previewRows).not.toContain(document.activeElement);
      });
      expect(expand.getAttribute('aria-expanded')).toBe('true');
      expect(
        document.querySelectorAll('.onboarding-provider-row'),
      ).toHaveLength(63);
      expect(byText('.onboarding-provider-row', 'OpenRouter')).toBeTruthy();
      byText('button', 'Show fewer Providers').click();
      flushSync();
      expect(byText('.onboarding-provider-row', 'OpenAI')).toBeFalsy();
      const search = document.querySelector('#onboarding-provider-search');
      search.value = 'chatGPT';
      search.dispatchEvent(new Event('input', { bubbles: true }));
      flushSync();
      expect(
        document.querySelectorAll('.onboarding-provider-row'),
      ).toHaveLength(1);
      expect(byText('button', 'Show all')).toBeFalsy();
      byText('.onboarding-provider-row', 'OpenAI').click();
      flushSync();
      expect(byText('.provider-pick-item', 'API Key')).toBeTruthy();
      expect(byText('.provider-pick-item', 'ChatGPT Plus/Pro')).toBeTruthy();
      expect(document.querySelector('#provider-api-key')).toBeNull();
      byText('[role="dialog"] button', 'Cancel').click();
      flushSync();
      expect(search.value).toBe('chatGPT');
      search.value = 'Extra';
      search.dispatchEvent(new Event('input', { bubbles: true }));
      flushSync();
      expect(
        document.querySelectorAll('.onboarding-provider-row'),
      ).toHaveLength(60);
      search.value = 'no-such-provider';
      search.dispatchEvent(new Event('input', { bubbles: true }));
      flushSync();
      expect(document.querySelector('.onboarding-provider-empty')).toBeTruthy();
      byText('button', 'Clear').click();
      flushSync();
      expect(
        document.querySelectorAll('.onboarding-provider-row'),
      ).toHaveLength(previewCount);
      expect(byText('button', 'Show all 63 Providers')).toBeTruthy();
    },
  );

  it('connects multiple Providers and both sign-in and API-key methods after returning to Providers', async () => {
    const props = reactiveProps({
      providerAuthEvent: null,
      modelsRefreshToken: 0,
    });
    mountedComponent = mount(OnboardingView, { target: document.body, props });
    await waitFor(() =>
      expect(byText('.onboarding-provider-row', 'OpenAI')).toBeTruthy(),
    );
    byText('.onboarding-provider-row', 'OpenAI').click();
    flushSync();
    byText('.provider-pick-item', 'ChatGPT Plus/Pro').click();
    flushSync();
    expect(document.querySelector('#provider-account-name')).toBeNull();
    await waitFor(() =>
      expect(rpcMock).toHaveBeenCalledWith('provider.connect', {
        provider_id: 'openai',
        connection_id: 'openai:subscription',
        account: 'default',
      }),
    );
    server.state.connectedConnections.add('openai:subscription');
    props.providerAuthEvent = {
      provider_id: 'openai',
      connection_id: 'openai:subscription',
      account: 'default',
      success: true,
    };
    flushSync();
    // The announced credential replaces the dialog's own Settings read, and
    // its slower reply is the one that knows the new Provider.
    const backend = rpcMock.getMockImplementation();
    rpcMock.mockImplementation(async (method, params) => {
      if (method === 'settings.get')
        await new Promise((resolve) => setTimeout(resolve, 5));
      return backend(method, params);
    });
    props.modelsRefreshToken += 1;
    flushSync();
    rpcMock.mockImplementation(backend);
    await waitFor(() => {
      expect(document.querySelector('[role="dialog"]')).toBeNull();
      expect(document.querySelector('.onboarding-model-body')).toBeTruthy();
    });
    byText('button', t('onboarding.model.back')).click();
    await waitFor(() =>
      expect(
        byText('.onboarding-provider-row--connected', 'OpenAI'),
      ).toBeTruthy(),
    );
    byText('.onboarding-provider-row', 'OpenAI').click();
    flushSync();
    // The one remaining method opens directly and keeps the original sign-in.
    const key = document.querySelector('#provider-api-key');
    expect(key).toBeTruthy();
    key.value = 'second-method-key';
    key.dispatchEvent(new Event('input', { bubbles: true }));
    document
      .querySelector('#provider-connect-key-form')
      .dispatchEvent(new Event('submit', { bubbles: true, cancelable: true }));
    await acceptVerifiedKey();
    await waitFor(() =>
      expect(document.querySelector('[role="dialog"]')).toBeNull(),
    );
    expect(byText('.onboarding-provider-row', 'OpenAI').disabled).toBe(true);
    expect(
      document.querySelector('.onboarding-connected-summary').textContent,
    ).toContain(connectedCount(1));
    await connectProvider();
    await waitFor(() => {
      expect(
        document.querySelector('.onboarding-connected-summary').textContent,
      ).toContain(connectedCount(2));
      expect(
        document.querySelectorAll('.onboarding-provider-row'),
      ).toHaveLength(3);
      expect(document.querySelector('#onboarding-provider-search')).toBe(
        document.activeElement,
      );
    });
    expect(server.state.connectedConnections.has('openai:subscription')).toBe(
      true,
    );
    expect(server.state.connectedConnections.has('openai:api-key')).toBe(true);
    await continueToModels();
    expect(document.querySelector('#onboarding-model-provider')).toBeTruthy();
  });

  it('shows a retry affordance when the model list is empty', async () => {
    server.state.connected = true;
    server.state.modelsAvailable = false;
    mountedComponent = mount(OnboardingView, { target: document.body });
    await continueToModels();

    await waitFor(() => {
      expect(document.querySelector('.empty-state--compact')).toBeTruthy();
      expect(byText('.btn-secondary', 'Try again')).toBeTruthy();
      expect(byText('button', t('onboarding.model.back'))).toBeTruthy();
      expect(byText('button', 'Start chatting').disabled).toBe(true);
    });

    // Models arrive; retrying reveals the dropdown.
    server.state.modelsAvailable = true;
    byText('.btn-secondary', 'Try again').click();
    flushSync();

    await waitFor(() => {
      expect(document.querySelector('#onboarding-model')).toBeTruthy();
    });
  });

  it('shows a loading state, then recovers from an initial settings failure without a blank setup page', async () => {
    let failSettings;
    rpcMock.mockImplementationOnce(
      () =>
        new Promise((_resolve, reject) => {
          failSettings = reject;
        }),
    );
    mountedComponent = mount(OnboardingView, { target: document.body });
    flushSync();
    expect(document.querySelector('[role="status"]')).toBeTruthy();
    expect(byText('.onboarding-provider-row', 'OpenRouter')).toBeFalsy();

    failSettings(new Error('offline'));
    await waitFor(() =>
      expect(document.querySelector('[role="alert"]')).toBeTruthy(),
    );
    byText('button', 'Try again').click();
    await waitFor(() =>
      expect(byText('.onboarding-provider-row', 'OpenRouter')).toBeTruthy(),
    );
    expect(document.querySelector('[role="alert"]')).toBeNull();
  });

  it('guides key entry without optional account and storage details, and offers local setup without a key', async () => {
    mountedComponent = mount(OnboardingView, { target: document.body });
    await waitFor(() =>
      expect(byText('.onboarding-provider-row', 'OpenRouter')).toBeTruthy(),
    );
    byText('.onboarding-provider-row', 'OpenRouter').click();
    flushSync();
    expect(document.querySelector('#provider-api-key')).toBeTruthy();
    expect(document.querySelector('#provider-account-name')).toBeNull();
    expect(
      document.querySelector('a[href="https://openrouter.ai/settings/keys"]'),
    ).toBeTruthy();
    expect(document.querySelector('[role="dialog"]').textContent).not.toContain(
      'OPENROUTER_API_KEY',
    );
    byText('[role="dialog"] button', 'Cancel').click();
    flushSync();

    byText('.onboarding-provider-row', 'Ollama').click();
    flushSync();
    expect(document.querySelector('[role="dialog"]')).toBeTruthy();
    expect(document.querySelector('#provider-api-key')).toBeNull();
    expect(byText('[role="dialog"] button', 'Add provider')).toBeTruthy();
  });

  it.each([
    ['claude-agent', 'reopen'],
    ['external-login', 'retry'],
  ])(
    'keeps %s setup open until the login check succeeds (%s)',
    async (providerId, action) => {
      const connection = {
        id: providerId + ':subscription',
        provider_id: providerId,
        type: 'external',
        label: 'External login',
        added: false,
        usable: false,
        accounts: [{ id: 'default', usable: true }],
      };
      const checks = [];
      rpcMock.mockImplementation(async (method, params) => {
        if (
          method === 'provider.connect' ||
          method === 'provider.connection_status'
        ) {
          checks.push(method);
          connection.added = true;
          connection.usable = true;
          connection.external_auth =
            checks.length === 1
              ? { connected: false, status: 'logged_out' }
              : { connected: true, status: 'ready' };
          return connection.external_auth;
        }
        const result = await server.rpc(method, params);
        if (method === 'settings.get') {
          result.providers.items = [
            {
              id: providerId,
              name: connection.added ? 'External (added)' : 'External',
              connections: [{ ...connection }],
            },
          ];
        } else if (method === 'connection.list') {
          result.connections = [{ ...connection }];
        } else if (method === 'model.list') {
          result.models = [
            {
              ...openrouterModels()[0],
              id: providerId + '/chat',
              provider_id: providerId,
              model_id: 'chat',
            },
          ];
        }
        return result;
      });
      const props = reactiveProps({ modelsRefreshToken: 0 });
      mountedComponent = mount(OnboardingView, {
        target: document.body,
        props,
      });
      await waitFor(() =>
        expect(byText('.onboarding-provider-row', 'External')).toBeTruthy(),
      );
      byText('.onboarding-provider-row', 'External').click();
      flushSync();
      const check = () =>
        byText(
          '[role="dialog"] button',
          t('settings.providers.external.checkLogin'),
        );
      check().click();
      const feedback =
        providerId === 'claude-agent'
          ? '.claude-code-login [role="status"]'
          : '[role="dialog"] [role="alert"]';
      await waitFor(() =>
        expect(document.querySelector(feedback)).toBeTruthy(),
      );
      props.modelsRefreshToken += 1;
      await waitFor(() =>
        expect(
          byText('.onboarding-provider-row', 'External (added)'),
        ).toBeTruthy(),
      );
      expect(server.state.setup.step).toBe('provider');
      expect(document.querySelector(feedback)).toBeTruthy();
      if (action === 'reopen') {
        byText('[role="dialog"] button', t('common.cancel')).click();
        await waitFor(() =>
          expect(document.querySelector('[role="dialog"]')).toBeNull(),
        );
        expect(
          document.querySelector('.onboarding-provider-row--connected'),
        ).toBeNull();
        expect(document.querySelector('.onboarding-continue').disabled).toBe(
          true,
        );
        const row = byText('.onboarding-provider-row', 'External');
        expect(row.disabled).toBe(false);
        row.click();
        flushSync();
      }
      expect(check().disabled).toBe(false);
      check().click();
      await waitFor(() =>
        expect(byText('button', 'Start chatting').disabled).toBe(false),
      );
      expect(server.state.setup.step).toBe('model');
      expect(document.querySelector('[role="dialog"]')).toBeNull();
      expect(checks).toEqual([
        'provider.connect',
        providerId === 'claude-agent'
          ? 'provider.connection_status'
          : 'provider.connect',
      ]);
    },
  );

  it.each(['settings.get', 'connection.list'])(
    'excludes cached Models requiring an external login rejected by %s even with another ready Connection',
    async (rejected) => {
      server.state.connected = true;
      rpcMock.mockImplementation(async (method, params) => {
        const result = await server.rpc(method, params);
        const external = {
          id: 'openrouter:external',
          provider_id: 'openrouter',
          type: 'external',
          added: true,
          usable: true,
          accounts: [{ id: 'default', usable: true }],
          external_auth: { connected: method !== rejected },
        };
        if (method === 'settings.get')
          result.providers.items[0].connections.push(external);
        if (method === 'connection.list') result.connections.push(external);
        if (method === 'model.list') {
          for (const model of result.models) model.connections = ['external'];
        }
        return result;
      });
      mountedComponent = mount(OnboardingView, { target: document.body });
      await continueToModels();
      await waitFor(() =>
        expect(document.body.textContent).toContain(
          t('onboarding.model.emptyTitle'),
        ),
      );
      expect(byText('button', 'Start chatting').disabled).toBe(true);
    },
  );

  it.each(['model.list', 'agent.get'])(
    'starts at Providers even with an existing connection and keeps Back available on a %s error',
    async (failure) => {
      server.state.connected = true;
      rpcMock.mockImplementation((method, params) =>
        method === failure
          ? Promise.reject(new Error('offline'))
          : server.rpc(method, params),
      );
      mountedComponent = mount(OnboardingView, { target: document.body });
      await continueToModels();
      await waitFor(() =>
        expect(document.querySelector('[role="alert"]')).toBeTruthy(),
      );
      expect(byText('button', 'Start chatting').disabled).toBe(true);
      byText('button', t('onboarding.model.back')).click();
      await waitFor(() =>
        expect(
          document.querySelector('.onboarding-provider-row--connected'),
        ).toBeTruthy(),
      );
      expect(document.activeElement).toBe(
        document.querySelector('.onboarding-step-title'),
      );
    },
  );

  it.each(['retry', 'saved-settings'])(
    'keeps the selected Model after a failed save and allows %s',
    async (exit) => {
      const onComplete = vi.fn();
      const onDismiss = vi.fn();
      server.state.connected = true;
      let failSave = true;
      rpcMock.mockImplementation((method, params) =>
        method === 'agent.update' && failSave
          ? Promise.reject(new Error('offline'))
          : server.rpc(method, params),
      );
      mountedComponent = mount(OnboardingView, {
        target: document.body,
        props: { onComplete, onDismiss },
      });
      await continueToModels();
      await openModelPicker();
      byText('.s-dropdown-opt', ':free').click();
      flushSync();
      byText('button', 'Start chatting').click();
      await waitFor(() =>
        expect(document.querySelector('[role="alert"]')).toBeTruthy(),
      );
      expect(onComplete).not.toHaveBeenCalled();
      expect(document.querySelector('.onboarding-selection')).toBeTruthy();
      if (exit === 'saved-settings') {
        const writes = rpcMock.mock.calls.filter(
          ([method]) => method === 'agent.update',
        ).length;
        byText('button', t('onboarding.model.finishSaved')).click();
        await waitFor(() => expect(onDismiss).toHaveBeenCalledTimes(1));
        expect(onComplete).not.toHaveBeenCalled();
        expect(server.state.lastAgentUpdate).toBeNull();
        expect(server.state.setup.status).toBe('skipped');
        expect(
          rpcMock.mock.calls.filter(([method]) => method === 'agent.update'),
        ).toHaveLength(writes);
        expect(rpcMock).toHaveBeenCalledWith('setup.finish');
        return;
      }
      failSave = false;
      byText('button', 'Start chatting').click();
      await waitFor(() => expect(onComplete).toHaveBeenCalledTimes(1));
      expect(server.state.lastAgentUpdate).toEqual({
        id: 'main',
        model: 'openrouter/meta/llama-3-8b:free::api-key',
      });
    },
  );

  it.each([
    'multiple Accounts',
    'only work usable',
    'only work allowed',
    'inherited Model',
  ])(
    'keeps the saved Account when finishing setup with %s',
    async (scenario) => {
      server.state.connected = true;
      const saved = 'openai/chat::api-key:work';
      const lateSettings =
        scenario === 'only work allowed' ? Promise.withResolvers() : null;
      server.state.setup.agent_id = 'other';
      if (scenario !== 'multiple Accounts') server.state.setup.step = 'model';
      server.state.connectedConnections.add('openai:api-key');
      rpcMock.mockImplementation(async (method, params) => {
        const result = await server.rpc(method, params);
        if (method === 'settings.get' && lateSettings)
          await lateSettings.promise;
        if (method === 'agent.get' && params.id === 'other') {
          result.model = saved;
          if (scenario === 'inherited Model') result.config = { model: '' };
          result.id = 'other';
        }
        if (method === 'connection.list') {
          result.connections.push({
            id: 'openai:api-key',
            provider_id: 'openai',
            usable: true,
            accounts: [
              { id: 'default', usable: scenario !== 'only work usable' },
              { id: 'work', usable: true },
            ],
          });
        }
        if (method === 'model.list') {
          result.models.push({
            ...openrouterModels()[0],
            id: 'openai/chat',
            model_id: 'chat',
            provider_id: 'openai',
            name: 'Saved Model',
            available_accounts:
              scenario === 'only work allowed'
                ? { 'api-key': ['work'] }
                : undefined,
          });
        }
        return result;
      });
      mountedComponent = mount(OnboardingView, { target: document.body });
      if (server.state.setup.step === 'provider') await continueToModels();
      if (lateSettings) {
        await waitFor(() =>
          expect(rpcMock).toHaveBeenCalledWith('agent.get', { id: 'other' }),
        );
        lateSettings.resolve();
      }
      await waitFor(() =>
        expect(byText('button', 'Start chatting').disabled).toBe(false),
      );
      expect(
        document.querySelector('.onboarding-selection').textContent,
      ).toContain('Saved Model');
      byText('button', 'Start chatting').click();
      await waitFor(() => expect(server.state.setup.status).toBe('completed'));
      // The Agent form omits an unchanged Model.
      expect(server.state.lastAgentUpdate).toEqual({ id: 'other' });
    },
  );

  it.each(['Agent', 'Model'])(
    'asks for review when another client replaces the %s before saving',
    async (changed) => {
      vi.useFakeTimers();
      server.state.setup.step = 'model';
      server.state.connected = true;
      const agent = { ...mainAgent(), created_at: 'original' };
      rpcMock.mockImplementation((method, params) =>
        method === 'agent.get'
          ? Promise.resolve({ ...agent })
          : server.rpc(method, params),
      );
      mountedComponent = mount(OnboardingView, { target: document.body });
      await vi.advanceTimersByTimeAsync(0);
      const start = () => byText('button', t('onboarding.model.start'));
      expect(start().disabled).toBe(false);
      if (changed === 'Agent') agent.created_at = 'replacement';
      else agent.model = 'openrouter/meta/llama-3-8b:free::api-key';
      start().click();
      await vi.advanceTimersByTimeAsync(0);
      expect(server.state.lastAgentUpdate).toBeNull();
      expect(document.querySelector('[role="alert"]')).toBeTruthy();
      if (changed === 'Agent') {
        expect(start().disabled).toBe(true);
        await openModelPicker();
        byText('.s-dropdown-opt', ':free').click();
        flushSync();
      }
      expect(byText('.onboarding-selection', 'Llama 3')).toBeTruthy();
      start().click();
      await vi.advanceTimersByTimeAsync(0);
      expect(server.state.lastAgentUpdate).toEqual({
        id: 'main',
        expected_incarnation: agent.created_at,
        ...(changed === 'Agent' && {
          model: 'openrouter/meta/llama-3-8b:free::api-key',
        }),
      });
    },
  );

  it.each(['success', 'failure'])(
    'ignores a superseded Agent read after refreshing the Model catalog (%s)',
    async (outcome) => {
      server.state.connected = true;
      const firstAgent = Promise.withResolvers();
      let first = true;
      rpcMock.mockImplementation(async (method, params) => {
        const result = await server.rpc(method, params);
        if (method === 'connection.list' && !first) {
          result.connections[0].accounts.push({ id: 'work', usable: true });
        }
        if (method === 'agent.get') {
          if (first) return firstAgent.promise;
          result.model = 'openrouter/anthropic/claude-sonnet-4::api-key:work';
        }
        return result;
      });
      const props = reactiveProps({ modelsRefreshToken: 0 });
      mountedComponent = mount(OnboardingView, {
        target: document.body,
        props,
      });
      await continueToModels();
      await waitFor(() =>
        expect(rpcMock).toHaveBeenCalledWith('agent.get', { id: 'main' }),
      );
      first = false;
      props.modelsRefreshToken += 1;
      const selected = () =>
        document.querySelector('.onboarding-selection')?.textContent;
      await waitFor(() => expect(selected()).toContain('work'));
      if (outcome === 'success') firstAgent.resolve(mainAgent());
      else firstAgent.reject(new Error('stale'));
      await new Promise((resolve) => setTimeout(resolve, 0));
      flushSync();
      expect(document.querySelector('[role="alert"]')).toBeNull();
      expect(selected()).toContain('work');
      byText('button', 'Start chatting').click();
      await waitFor(() => expect(server.state.setup.status).toBe('completed'));
      expect(server.state.lastAgentUpdate).toEqual({ id: 'main' });
    },
  );

  it('keeps a selection across a catalog reload and invalidates it when its Connection is removed', async () => {
    server.state.connected = true;
    const props = reactiveProps({ modelsRefreshToken: 0 });
    mountedComponent = mount(OnboardingView, { target: document.body, props });
    await continueToModels();
    await openModelPicker();
    byText('.s-dropdown-opt', ':free').click();
    flushSync();
    expect(byText('button', 'Start chatting').disabled).toBe(false);

    const modelReads = () =>
      rpcMock.mock.calls.filter(([method]) => method === 'model.list').length;
    const readsBefore = modelReads();
    await openModelPicker();
    rpcMock.mockImplementation(async (method, params) => {
      const result = await server.rpc(method, params);
      if (method === 'model.list') result.models[1].name = 'Renamed free Model';
      return result;
    });
    props.modelsRefreshToken += 1;
    flushSync();
    await waitFor(() => expect(modelReads()).toBeGreaterThan(readsBefore));
    await waitFor(() =>
      expect(byText('button', 'Start chatting').disabled).toBe(false),
    );
    expect(byText('.s-dropdown-opt', 'Llama 3')).toBeTruthy();
    document.querySelector('#onboarding-model').click();
    flushSync();
    expect(byText('.onboarding-selection', 'Renamed free Model')).toBeTruthy();

    await openModelPicker();
    const beforeRemoval = modelReads();
    rpcMock.mockImplementation(async (method, params) => {
      const result = await server.rpc(method, params);
      if (method === 'model.list') result.models.shift();
      return result;
    });
    props.modelsRefreshToken++;
    flushSync();
    await waitFor(() => expect(modelReads()).toBeGreaterThan(beforeRemoval));
    await waitFor(() =>
      expect(byText('button', 'Start chatting').disabled).toBe(false),
    );
    byText('.s-dropdown-opt', 'Claude Sonnet 4').click();
    flushSync();
    expect(document.querySelector('.onboarding-selection')).toBeNull();
    expect(byText('button', 'Start chatting').disabled).toBe(true);
    await openModelPicker();
    byText('.s-dropdown-opt', ':free').click();
    flushSync();
    expect(byText('button', 'Start chatting').disabled).toBe(false);

    server.state.connected = false;
    props.modelsRefreshToken += 1;
    flushSync();
    await waitFor(() => {
      expect(byText('button', 'Start chatting').disabled).toBe(true);
      expect(document.querySelector('.onboarding-selection')).toBeNull();
    });
  });

  it.each([
    ['agent.get', 'dismiss'],
    ['settings.get', 'model.customize'],
    ['pending', 'model.customize'],
  ])(
    'does not save a stale Model after a %s refresh on %s',
    async (refresh, action) => {
      server.state.connected = true;
      const props = reactiveProps({ modelsRefreshToken: 0 });
      mountedComponent = mount(OnboardingView, {
        target: document.body,
        props,
      });
      await continueToModels();
      await waitFor(() =>
        expect(byText('button', 'Start chatting').disabled).toBe(false),
      );

      // Another client set a work Account while setup still shows the default.
      const current = {
        ...mainAgent(),
        model: 'openrouter/anthropic/claude-sonnet-4::api-key:work',
      };
      const pending = Promise.withResolvers();
      let refetching = true;
      rpcMock.mockImplementation(async (method, params) => {
        if (
          refetching &&
          (method === refresh ||
            (refresh === 'pending' && method === 'agent.get'))
        ) {
          refetching = false;
          if (refresh === 'pending') return pending.promise;
          throw new Error('offline');
        }
        if (method === 'agent.get') return current;
        return server.rpc(method, params);
      });
      props.modelsRefreshToken += 1;
      await waitFor(() => {
        expect(refetching).toBe(false);
        if (refresh !== 'pending')
          expect(document.querySelector('[role="alert"]')).toBeTruthy();
        expect(byText('button', 'Start chatting').disabled).toBe(true);
      });
      byText('button', t('onboarding.' + action)).click();
      await waitFor(() => {
        if (action === 'dismiss')
          expect(server.state.setup.auto_show).toBe(false);
        else expect(server.state.setup.step).toBe('components');
      });
      expect(server.state.lastAgentUpdate).toBeNull();
      pending.resolve(current);
    },
  );

  it('asks the user to review a Model save interrupted by a refresh and allows retry', async () => {
    server.state.connected = true;
    const props = reactiveProps({ modelsRefreshToken: 0 });
    mountedComponent = mount(OnboardingView, { target: document.body, props });
    await continueToModels();
    const start = () => byText('button', t('onboarding.model.start'));
    await waitFor(() => expect(start().disabled).toBe(false));

    const agent = Promise.withResolvers();
    const settings = Promise.withResolvers();
    rpcMock
      .mockClear()
      .mockReturnValueOnce(agent.promise)
      .mockReturnValueOnce(settings.promise);
    start().click();
    await waitFor(() =>
      expect(rpcMock).toHaveBeenLastCalledWith('agent.get', { id: 'main' }),
    );
    props.modelsRefreshToken += 1;
    await waitFor(() =>
      expect(rpcMock).toHaveBeenLastCalledWith('settings.get'),
    );
    agent.resolve(mainAgent());
    await waitFor(() =>
      expect(document.querySelector('[role="alert"]')).toBeTruthy(),
    );
    expect(server.state.lastAgentUpdate).toBeNull();
    expect(server.state.setup.status).toBe('pending');
    settings.resolve(settingsPayload(true));
    await waitFor(() => expect(start().disabled).toBe(false));
    start().click();
    await waitFor(() => expect(server.state.setup.status).toBe('completed'));
    expect(document.querySelector('[role="alert"]')).toBeNull();
  });

  it.each(['picker', 'disconnection'])(
    'switches the Model Provider via %s without retaining the old Provider filter',
    async (change) => {
      server.state.connected = true;
      rpcMock.mockImplementation(async (method, params) => {
        const result = await server.rpc(method, params);
        if (method === 'settings.get') {
          result.providers.items[1].connections[0].usable = true;
        }
        if (method === 'connection.list') {
          result.connections.push({
            id: 'openai:api-key',
            provider_id: 'openai',
            usable: true,
            accounts: [{ id: 'default', usable: true }],
          });
        }
        if (method === 'model.list') {
          result.models.push({
            ...openrouterModels()[0],
            id: 'openai/test-model',
            model_id: 'test-model',
            provider_id: 'openai',
            name: 'Other Model',
          });
        }
        return result;
      });
      const props = reactiveProps({ modelsRefreshToken: 0 });
      mountedComponent = mount(OnboardingView, {
        target: document.body,
        props,
      });
      await continueToModels();
      await openModelPicker();
      byText('.s-dropdown-opt', 'Claude Sonnet').click();
      flushSync();
      expect(byText('button', 'Start chatting').disabled).toBe(false);
      if (change === 'picker') {
        document.querySelector('#onboarding-model-provider').click();
        flushSync();
        byText('.s-dropdown-opt', 'OpenAI').click();
        flushSync();
        expect(
          document.querySelector('.onboarding-selection')?.textContent,
        ).toContain('Other Model');
        expect(byText('button', 'Start chatting').disabled).toBe(false);
      } else {
        document.querySelector('.onboarding-free-filter').click();
        flushSync();
        server.state.connected = false;
        props.modelsRefreshToken++;
        await waitFor(() =>
          expect(document.querySelector('.onboarding-free-filter')).toBeNull(),
        );
      }
      document.querySelector('#onboarding-model').click();
      flushSync();
      expect(byText('.s-dropdown-opt', 'Other Model')).toBeTruthy();
      expect(byText('.s-dropdown-opt', 'Claude Sonnet')).toBeFalsy();
      expect(document.querySelector('.onboarding-free-filter')).toBeNull();
    },
  );

  it('lets users leave while a catalog read is pending and ignores its late result', async () => {
    server.state.connected = true;
    let resolveModels;
    rpcMock.mockImplementation((method, params) =>
      method === 'model.list'
        ? new Promise((resolve) => {
            resolveModels = resolve;
          })
        : server.rpc(method, params),
    );
    mountedComponent = mount(OnboardingView, { target: document.body });
    await continueToModels();
    await waitFor(() => expect(resolveModels).toBeTypeOf('function'));
    expect(byText('button', t('onboarding.model.back'))).toBeTruthy();
    await unmount(mountedComponent);
    mountedComponent = null;
    resolveModels({ models: openrouterModels() });
    await Promise.resolve();
    flushSync();
    expect(document.querySelector('.onboarding-view')).toBeNull();
    expect(
      rpcMock.mock.calls.some(([method]) => method === 'agent.update'),
    ).toBe(false);
  });
  it.each(['provider', 'model', 'components', 'services'])(
    'resumes %s and can finish without configuring the remaining steps',
    async (step) => {
      server.state.setup.step = step;
      const onDismiss = vi.fn();
      mountedComponent = mount(OnboardingView, {
        target: document.body,
        props: { onDismiss },
      });
      await waitFor(() =>
        expect(
          document.querySelector('[aria-current="step"]')?.textContent,
        ).toContain(
          step === 'provider'
            ? t('onboarding.progress.service')
            : step === 'model'
              ? t('onboarding.progress.model')
              : t('onboarding.optional.badge'),
        ),
      );
      byText('button', t('onboarding.dismiss')).click();
      await waitFor(() => expect(onDismiss).toHaveBeenCalledTimes(1));
      expect(server.state.setup.status).toBe('skipped');
      expect(server.state.lastAgentUpdate).toBeNull();
      expect(
        rpcMock.mock.calls.some(
          ([method]) =>
            method === 'settings.update' ||
            method === 'skill.set_disabled' ||
            method === 'managed_service.apply',
        ),
      ).toBe(false);
    },
  );

  it('keeps the chosen Model when finishing from the header and can continue with optional components', async () => {
    server.state.connected = true;
    const onComplete = vi.fn();
    mountedComponent = mount(OnboardingView, {
      target: document.body,
      props: { onComplete },
    });
    await continueToModels();
    await openModelPicker();
    byText('.s-dropdown-opt', ':free').click();
    flushSync();
    byText('button', t('onboarding.model.customize')).click();
    await waitFor(() =>
      expect(document.querySelector('.onboarding-components')).toBeTruthy(),
    );
    expect(server.state.lastAgentUpdate.model).toBe(
      'openrouter/meta/llama-3-8b:free::api-key',
    );
    expect(server.state.setup.step).toBe('components');
    expect(onComplete).not.toHaveBeenCalled();
    const footer = document.querySelector('.onboarding-footer');
    [...footer.querySelectorAll('button')]
      .find((button) => button.textContent.includes(t('onboarding.finish')))
      .click();
    await waitFor(() => expect(onComplete).toHaveBeenCalledTimes(1));
    expect(server.state.setup.status).toBe('completed');
  });
  it.each(['setup.update', 'agent.update', 'setup.finish'])(
    'opens the last requested menu destination after a pending %s',
    async (pendingMethod) => {
      const pending = Promise.withResolvers();
      const onComplete = vi.fn();
      const onDismiss = vi.fn();
      const first = vi.fn();
      const latest = vi.fn();
      server.state.connected = true;
      server.state.setup.step = 'model';
      rpcMock.mockImplementation(async (method, params) => {
        if (method === pendingMethod) await pending.promise;
        return server.rpc(method, params);
      });
      mountedComponent = mount(OnboardingView, {
        target: document.body,
        props: { onComplete, onDismiss },
      });
      const start = () => byText('button', t('onboarding.model.start'));
      await waitFor(() => expect(start()?.disabled).toBe(false));
      const action =
        pendingMethod === 'setup.update'
          ? byText('button', t('onboarding.model.customize'))
          : start();
      action.click();
      await waitFor(() =>
        expect(
          rpcMock.mock.calls.some(([method]) => method === pendingMethod),
        ).toBe(true),
      );
      mountedComponent.leaveFor(first);
      mountedComponent.leaveFor(latest);
      expect(latest).not.toHaveBeenCalled();
      pending.resolve();
      await waitFor(() => expect(latest).toHaveBeenCalledTimes(1));
      expect(first).not.toHaveBeenCalled();
      expect(onComplete).not.toHaveBeenCalled();
      expect(onDismiss).toHaveBeenCalledTimes(1);
      expect(
        rpcMock.mock.calls.filter(([method]) => method === 'setup.finish'),
      ).toHaveLength(1);
    },
  );

  it('changes only selected bundled packages and Extension enablement', async () => {
    server.state.setup.step = 'components';
    let disabledSkill = false;
    let extensions = {
      disabled: ['other'],
      config: { other: { keep: 'sentinel' } },
    };
    rpcMock.mockImplementation((method, params) => {
      if (method === 'skill.inventory')
        return Promise.resolve({
          skills: [
            {
              id: 'bundle-one',
              name: 'Bundled one',
              description: 'Bundle purpose',
              source_kind: 'bundled',
              disabled: disabledSkill,
            },
            {
              id: 'global-one',
              name: 'User skill',
              source_kind: 'global',
              disabled: false,
            },
          ],
        });
      if (method === 'skill.set_disabled') {
        disabledSkill = params.disabled;
        return Promise.resolve({});
      }
      if (method === 'extensions.list')
        return Promise.resolve({
          extensions: [
            {
              name: 'fixture-extension',
              display_name: 'Fixture Extension',
              disabled: extensions.disabled.includes('fixture-extension'),
              status: 'loaded',
            },
          ],
          settings: extensions,
        });
      if (method === 'settings.update') {
        extensions = params.extensions;
        return Promise.resolve({});
      }
      return server.rpc(method, params);
    });
    mountedComponent = mount(OnboardingView, { target: document.body });
    await waitFor(() =>
      expect(
        document.querySelector('[data-setup-skill="bundle-one"]'),
      ).toBeTruthy(),
    );
    expect(
      document.querySelector('[data-setup-skill="global-one"]'),
    ).toBeNull();
    document
      .querySelector('[data-setup-skill="bundle-one"] [role="switch"]')
      .click();
    await waitFor(() =>
      expect(
        document
          .querySelector('[data-setup-skill="bundle-one"] [role="switch"]')
          .getAttribute('aria-checked'),
      ).toBe('false'),
    );
    expect(rpcMock).toHaveBeenCalledWith('skill.set_disabled', {
      id: 'bundle-one',
      disabled: true,
    });
    document
      .querySelector(
        '[data-setup-extension="fixture-extension"] [role="switch"]',
      )
      .click();
    await waitFor(() =>
      expect(extensions.disabled).toEqual(['other', 'fixture-extension']),
    );
    expect(extensions.config).toEqual({ other: { keep: 'sentinel' } });
    expect(rpcMock).toHaveBeenCalledWith(
      'settings.update',
      expect.objectContaining({
        base: {
          extensions: {
            disabled: ['other'],
            config: { other: { keep: 'sentinel' } },
          },
        },
      }),
    );
  });

  it('requires explicit prerequisite consent for managed installation and can finish while it runs', async () => {
    server.state.setup.step = 'services';
    const onDismiss = vi.fn();
    let managed = {
      id: 'searxng',
      name: 'SearXNG',
      available: true,
      installed: false,
      state: 'idle',
      actions: [],
      plan: {
        id: 'plan-sentinel',
        can_install: true,
        requires_prerequisites: true,
        steps: [{ id: 'runtime', label: 'Runtime prerequisite sentinel' }],
      },
    };
    rpcMock.mockImplementation((method, params) => {
      if (method === 'managed_service.get') return Promise.resolve(managed);
      if (method === 'managed_service.apply') {
        managed = {
          ...managed,
          state: 'running',
          phase: 'installation-sentinel',
        };
        return Promise.resolve(managed);
      }
      return server.rpc(method, params);
    });
    mountedComponent = mount(OnboardingView, {
      target: document.body,
      props: { onDismiss },
    });
    await waitFor(() =>
      expect(byText('button', t('onboarding.services.install'))).toBeTruthy(),
    );
    expect(byText('button', t('onboarding.services.install')).disabled).toBe(
      true,
    );
    expect(document.body.textContent).toContain(
      'Runtime prerequisite sentinel',
    );
    document
      .querySelector('.onboarding-prerequisites[role="checkbox"]')
      .click();
    flushSync();
    byText('button', t('onboarding.services.install')).click();
    await waitFor(() =>
      expect(rpcMock).toHaveBeenCalledWith('managed_service.apply', {
        id: 'searxng',
        action: 'install',
        plan_id: 'plan-sentinel',
        allow_prerequisites: true,
      }),
    );
    byText('button', t('onboarding.dismiss')).click();
    await waitFor(() => expect(onDismiss).toHaveBeenCalledOnce());
  });

  it('keeps only the latest service poll and stops polling after leaving setup', async () => {
    vi.useFakeTimers();
    server.state.setup.step = 'services';
    const old = Promise.withResolvers();
    const latest = Promise.withResolvers();
    const read = vi
      .fn()
      .mockRejectedValueOnce(new Error('retry-sentinel'))
      .mockReturnValueOnce(old.promise)
      .mockReturnValueOnce(latest.promise);
    rpcMock.mockImplementation((method, params) =>
      method === 'managed_service.get' ? read() : server.rpc(method, params),
    );
    mountedComponent = mount(OnboardingView, { target: document.body });
    await vi.advanceTimersByTimeAsync(0);
    const retry = byText('.onboarding-services button', t('onboarding.retry'));
    retry.click();
    retry.click();
    latest.resolve({ state: 'running', phase: 'latest-phase' });
    await vi.advanceTimersByTimeAsync(0);
    old.resolve({ state: 'running', phase: 'old-phase' });
    await vi.advanceTimersByTimeAsync(0);
    expect(document.body.textContent).toContain('latest-phase');
    expect(vi.getTimerCount()).toBe(1);

    await unmount(mountedComponent);
    mountedComponent = null;
    expect(vi.getTimerCount()).toBe(0);
    await vi.advanceTimersByTimeAsync(1500);
    expect(read).toHaveBeenCalledTimes(3);
  });

  it('keeps Web Search saves made while a service poll is waiting', async () => {
    vi.useFakeTimers();
    server.state.setup.step = 'services';
    const poll = Promise.withResolvers();
    const read = vi
      .fn()
      .mockResolvedValueOnce({ state: 'running', phase: 'initial-phase' })
      .mockReturnValueOnce(poll.promise)
      .mockResolvedValueOnce({ state: 'idle', message: 'service-ready' });
    let settings = {
      ...settingsPayload(false),
      web_search: { default_count: 8 },
    };
    rpcMock.mockImplementation((method, params) => {
      if (method === 'managed_service.get') return read();
      if (method === 'settings.get')
        return Promise.resolve(structuredClone(settings));
      if (method === 'settings.update') {
        settings = { ...settings, web_search: params.web_search };
        return Promise.resolve(settings);
      }
      return server.rpc(method, params);
    });
    mountedComponent = mount(OnboardingView, { target: document.body });
    await vi.advanceTimersByTimeAsync(1500);
    expect(read).toHaveBeenCalledTimes(2);
    const count = document.getElementById('settings-web-search-default-count');
    count.value = '15';
    count.dispatchEvent(new Event('input', { bubbles: true }));
    await vi.advanceTimersByTimeAsync(850);
    expect(settings.web_search.default_count).toBe(15);

    poll.resolve({ state: 'running', phase: 'next-phase' });
    await vi.advanceTimersByTimeAsync(0);
    expect(document.body.textContent).toContain('next-phase');
    expect(count.value).toBe('15');
    await vi.advanceTimersByTimeAsync(1500);
    expect(document.body.textContent).toContain('service-ready');
  });

  it('follows shared progress without resetting a completed setup', async () => {
    const props = reactiveProps({
      initialSetup: {
        status: 'completed',
        step: 'components',
        agent_id: 'main',
        auto_show: false,
      },
    });
    mountedComponent = mount(OnboardingView, { target: document.body, props });
    await waitFor(() =>
      expect(document.querySelector('.onboarding-components')).toBeTruthy(),
    );
    props.initialSetup = { ...props.initialSetup, step: 'services' };
    await waitFor(() =>
      expect(document.querySelector('.onboarding-services')).toBeTruthy(),
    );
    expect(
      rpcMock.mock.calls.some(
        ([method]) => method === 'setup.update' || method === 'setup.finish',
      ),
    ).toBe(false);
  });

  it.each(['retry', 'shared'])(
    'recovers the saved step after an initial setup read failure via %s',
    async (source) => {
      const props = reactiveProps({ initialSetup: null });
      server.state.setup.step = 'components';
      let fail = true;
      rpcMock.mockImplementation((method, params) =>
        method === 'setup.get' && fail
          ? Promise.reject(new Error('setup-read-failure'))
          : server.rpc(method, params),
      );
      mountedComponent = mount(OnboardingView, {
        target: document.body,
        props,
      });
      const retry = () =>
        byText('[role="alert"] button', t('onboarding.retry'));
      await waitFor(() => expect(retry()).toBeTruthy());
      fail = false;
      if (source === 'retry') retry().click();
      else props.initialSetup = server.state.setup;
      await waitFor(() =>
        expect(document.querySelector('.onboarding-components')).toBeTruthy(),
      );
      expect(document.querySelector('[role="alert"]')).toBeNull();
    },
  );

  it.each(['local', 'shared'])(
    'keeps newer %s setup progress when the initial read answers late',
    async (source) => {
      const initialRead = Promise.withResolvers();
      rpcMock.mockImplementation((method, params) =>
        method === 'setup.get'
          ? initialRead.promise
          : server.rpc(method, params),
      );
      const props = reactiveProps({ initialSetup: null });
      mountedComponent = mount(OnboardingView, {
        target: document.body,
        props,
      });
      await waitFor(() => expect(rpcMock).toHaveBeenCalledWith('setup.get'));

      if (source === 'local') {
        server.state.connected = true;
        server.state.setup.step = 'model';
        props.initialSetup = { ...server.state.setup };
        await waitFor(() =>
          expect(
            byText('button', t('onboarding.model.customize')),
          ).toBeTruthy(),
        );
        byText('button', t('onboarding.model.customize')).click();
      } else {
        props.initialSetup = { ...server.state.setup, step: 'components' };
      }
      const components = () => document.querySelector('.onboarding-components');
      await waitFor(() => expect(components()).toBeTruthy());
      initialRead.resolve({ ...server.state.setup, step: 'provider' });
      await initialRead.promise;
      flushSync();
      expect(components()).toBeTruthy();
    },
  );
});
