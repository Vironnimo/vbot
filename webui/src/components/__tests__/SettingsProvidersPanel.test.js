// @vitest-environment jsdom

import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { flushSync, mount, unmount } from 'svelte';
import { waitForCondition } from './render.support.js';

import {
  createAutosaveCoordinator,
  createAutosaveParticipant,
} from '../../lib/autosave.js';
import { init, t } from '../../lib/i18n.js';
import { CLAUDE_CODE_LOGIN_CONTEXT } from '../../lib/claudeCodeLogin.js';
import { SETTINGS_CONFLICT_CODE } from '../../lib/settingsSave.js';
import { ApiClientError, RPC_ERROR_NETWORK } from '../../lib/apiErrors.js';
import { reactiveProps } from './reactiveProps.support.svelte.js';
import { rpcBackedApiMock } from './apiMock.support.js';

const rpcMock = vi.fn();
const onRefreshProviderSettingsMock = vi.fn();

vi.mock('svelte', async () => {
  return import('../../../node_modules/svelte/src/index-client.js');
});

vi.mock('$lib/api.js', () => rpcBackedApiMock(rpcMock));

const { default: SettingsProvidersPanel } =
  await import('../settings/SettingsProvidersPanel.svelte');
const { default: AutosaveContextHost } =
  await import('./AutosaveContextHost.support.svelte');

function claudeSettings(executable_path) {
  return { providers: { items: [{ id: 'claude-agent', executable_path }] } };
}

function settingsConflict() {
  return Object.assign(new Error('changed elsewhere'), {
    code: SETTINGS_CONFLICT_CODE,
  });
}

describe('SettingsProvidersPanel', () => {
  let mountedComponent;

  beforeEach(() => {
    document.body.innerHTML = '';
    init('en');
    rpcMock.mockReset();
    rpcMock.mockResolvedValue({ verification: 'verified' });
    onRefreshProviderSettingsMock.mockReset();
    onRefreshProviderSettingsMock.mockResolvedValue(undefined);
    mountedComponent = null;
  });

  afterEach(async () => {
    if (mountedComponent) {
      await unmount(mountedComponent);
      mountedComponent = null;
    }
    document.body.innerHTML = '';
    vi.unstubAllGlobals();
    vi.useRealTimers();
  });

  it('opens key verification for the newly saved Custom Provider without waiting for catalog publication', async () => {
    rpcMock.mockImplementation(async (method, params) => {
      if (method === 'provider.custom_save') {
        return {
          provider: {
            ...params.provider,
            connection_id: 'local-ai:default',
            credentials_configured: false,
          },
        };
      }
      return {};
    });
    mountedComponent = mount(SettingsProvidersPanel, {
      target: document.body,
      props: {
        settings: { providers: { items: [] } },
        visible: true,
        onRefreshProviderSettings: onRefreshProviderSettingsMock,
      },
    });
    flushSync();
    findButton(t('settings.providers.custom.addButton')).click();
    flushSync();
    for (const [id, value] of [
      ['id', 'local-ai'],
      ['name', 'Local AI'],
      ['base-url', 'http://127.0.0.1:8080/v1'],
    ]) {
      const input = document.getElementById('custom-provider-' + id);
      input.value = value;
      input.dispatchEvent(new Event('input', { bubbles: true }));
    }
    document.getElementById('custom-provider-form').requestSubmit();
    await waitForCondition(() =>
      document.querySelector('.provider-connect-modal input[type="password"]'),
    );
    expect(
      document.querySelector('.provider-connect-modal').textContent,
    ).toContain('Local AI');
    expect(document.querySelector('#provider-account-name').value).toBe(
      'default',
    );
  });

  it('explains shared OpenCode edits and removes the selected shared Account', async () => {
    const items = ['opencode-go', 'opencode-zen'].map((id) => ({
      id,
      name: id === 'opencode-go' ? 'OpenCode Go' : 'OpenCode Zen',
      connections: [
        {
          id: `${id}:api-key`,
          type: 'api_key',
          label: 'API Key',
          credential_key: 'OPENCODE_API_KEY',
          configured: true,
          usable: true,
          accounts: [{ id: 'work', usable: true, source: 'data_dir' }],
        },
      ],
    }));
    const coordinator = createAutosaveCoordinator();
    mountedComponent = mount(AutosaveContextHost, {
      target: document.body,
      props: {
        component: SettingsProvidersPanel,
        componentProps: {
          settings: { providers: { items } },
          visible: true,
          onRefreshProviderSettings: onRefreshProviderSettingsMock,
        },
        coordinator,
      },
    });
    flushSync();
    expect(document.querySelectorAll('.s-provider-card')).toHaveLength(2);
    // Each OpenCode row keeps its billing note behind a "?" hint.
    for (const name of ['OpenCode Go', 'OpenCode Zen']) {
      expect(
        document.querySelector(
          `.s-provider-head .info-hint[aria-label="Billing for ${name}"]`,
        ),
      ).toBeTruthy();
    }
    findButton('Replace key…').click();
    flushSync();
    const note = document.querySelector(
      '.provider-connect-modal [role="note"]',
    );
    expect(note?.textContent).toContain('OpenCode Go');
    expect(note?.textContent).toContain('Zen');
    const input = document.querySelector('#provider-api-key');
    input.value = 'replacement-test';
    input.dispatchEvent(new Event('input', { bubbles: true }));
    flushSync();
    findButton('Save key').click();
    await waitForCondition(() =>
      document
        .querySelector('.provider-connect-modal [role="status"]')
        ?.textContent.includes('accepted'),
    );
    document.querySelector('.provider-connect-modal .btn-primary').click();
    await waitForCondition(
      () => onRefreshProviderSettingsMock.mock.calls.length > 0,
    );
    expect(rpcMock).toHaveBeenCalledWith('provider.set_key', {
      verify: true,
      provider_id: 'opencode-go',
      connection_id: 'opencode-go:api-key',
      account: 'work',
      value: 'replacement-test',
    });
    // Removing a key can disconnect its Provider and with it remove an
    // editor in its row, so pending edits save first.
    let pendingEdit = true;
    coordinator.register(
      createAutosaveParticipant({
        getSnapshot: () => pendingEdit,
        hasChanges: () => pendingEdit,
        save: async () => {
          expect(rpcMock).not.toHaveBeenCalledWith(
            'provider.unset_key',
            expect.anything(),
          );
          pendingEdit = false;
          return true;
        },
      }),
    );
    findButton('Remove shared key').click();
    await waitForCondition(() =>
      rpcMock.mock.calls.some(([method]) => method === 'provider.unset_key'),
    );
    expect(pendingEdit).toBe(false);
    expect(rpcMock).toHaveBeenCalledWith('provider.unset_key', {
      provider_id: 'opencode-go',
      connection_id: 'opencode-go:api-key',
      account: 'work',
    });
  });

  function localProvider() {
    const model = {
      id: 'ollama/local',
      model_id: 'local',
      provider_id: 'ollama',
      local: true,
      capabilities: { tools: true },
      context_window: 131072,
    };
    const settings = {
      providers: {
        items: [
          {
            id: 'ollama',
            name: 'Ollama',
            connections: [
              {
                id: 'ollama:local',
                type: 'none',
                added: true,
                configured: true,
                enabled: true,
                accounts: [{ id: 'default', usable: true, source: 'none' }],
              },
            ],
          },
        ],
      },
      local_models: { context_windows: {} },
    };
    return { modelId: model.id, model, settings };
  }

  it('tracks raw local Context input, waits for number completion, and preserves newer edits through failure and retry', async () => {
    vi.useFakeTimers();
    try {
      const { modelId, model, settings } = localProvider();
      let releaseFirst;
      const firstWrite = new Promise((resolve) => {
        releaseFirst = resolve;
      });
      let serverWindows = {};
      const writes = [];
      const slowCatalog = Promise.withResolvers();
      let catalogReads = 0;
      const props = reactiveProps({
        settings,
        visible: true,
        onCommitProviderSettings: (next) => {
          props.settings = next;
        },
      });
      rpcMock.mockImplementation(async (method, params) => {
        if (method === 'model.list')
          return ++catalogReads === 2
            ? slowCatalog.promise
            : { models: [model] };
        if (method === 'settings.update') {
          writes.push(params);
          if (writes.length === 1) await firstWrite;
          if (writes.length === 2) throw new Error('test-write-refused');
          serverWindows = {
            ...serverWindows,
            ...params.local_models.context_windows,
          };
          return {
            ...settings,
            local_models: { context_windows: serverWindows },
          };
        }
        return {};
      });
      const coordinator = createAutosaveCoordinator();
      mountedComponent = mount(AutosaveContextHost, {
        target: document.body,
        props: {
          component: SettingsProvidersPanel,
          componentProps: props,
          coordinator,
        },
      });
      const settle = async () => {
        for (let index = 0; index < 30; index += 1) {
          await Promise.resolve();
          flushSync();
        }
      };
      await settle();
      const input = document.querySelector('.s-local-context-input');
      input.focus();
      const edit = (value) => {
        input.value = value;
        input.dispatchEvent(new Event('input', { bubbles: true }));
        flushSync();
      };
      edit('8192');
      await vi.advanceTimersByTimeAsync(800);
      // A second window sets a limit while the user is typing. Clearing
      // the field now removes that limit, even though it started empty.
      props.settings = {
        ...settings,
        local_models: { context_windows: { [modelId]: 4096 } },
      };
      flushSync();
      expect(input.value).toBe('8192');
      edit('');
      expect(coordinator.hasPending()).toBe(true);
      edit('16384');
      await vi.advanceTimersByTimeAsync(800);
      expect(writes).toHaveLength(0);
      expect(coordinator.hasPending()).toBe(true);
      input.blur();
      await settle();
      expect(writes[0]).toEqual({
        local_models: { context_windows: { [modelId]: 16384 } },
      });
      expect(input.disabled).toBe(false);
      edit('32768');
      const flushing = coordinator.flushPending();
      props.settings = {
        ...props.settings,
        local_models: { context_windows: { 'ollama/other': 4096 } },
      };
      releaseFirst();
      expect(await flushing).toBe(false);
      await settle();
      expect(document.querySelector('.s-local-context-input')).toBe(input);
      expect(input.value).toBe('32768');
      expect(coordinator.hasPending()).toBe(true);
      await vi.advanceTimersByTimeAsync(1600);
      expect(writes).toHaveLength(2);
      document.querySelector('.save-status button').click();
      await settle();
      expect(writes).toHaveLength(3);
      expect(writes[2]).toEqual({
        local_models: { context_windows: { [modelId]: 32768 } },
      });
      expect(coordinator.hasPending()).toBe(false);
      expect(input.value).toBe('32768');
      expect(props.settings.local_models.context_windows).toEqual({
        'ollama/other': 4096,
        [modelId]: 32768,
      });
      slowCatalog.resolve({ models: [] });
      await settle();
      expect(document.querySelector('.s-local-context-input')).toBe(input);
      edit('');
      document.querySelector('.save-status button').click();
      await settle();
      expect(props.settings.local_models.context_windows).toEqual({
        'ollama/other': 4096,
      });
    } finally {
      vi.useRealTimers();
    }
  });

  it.each([true, false])(
    'reconciles a reverted local Context limit after a lost reply (committed: %s)',
    async (committed) => {
      const { modelId, model, settings } = localProvider();
      const response = Promise.withResolvers();
      const writes = [];
      const saved = {
        ...settings,
        local_models: { context_windows: { [modelId]: 8192 } },
      };
      rpcMock.mockImplementation((method, params) => {
        if (method === 'model.list') return { models: [model] };
        if (method === 'settings.get') return committed ? saved : settings;
        if (method === 'settings.update') {
          writes.push(params.local_models.context_windows);
          return writes.length === 1 ? response.promise : settings;
        }
        return {};
      });
      const props = reactiveProps({
        settings,
        visible: true,
        onCommitProviderSettings: (next) => (props.settings = next),
      });
      const coordinator = createAutosaveCoordinator();
      mountedComponent = mount(AutosaveContextHost, {
        target: document.body,
        props: {
          component: SettingsProvidersPanel,
          componentProps: props,
          coordinator,
        },
      });
      await waitForCondition(() =>
        document.querySelector('.s-local-context-input'),
      );
      const input = document.querySelector('.s-local-context-input');
      const edit = (raw) => {
        input.value = raw;
        input.dispatchEvent(new Event('input', { bubbles: true }));
        flushSync();
      };
      edit('8192');
      document.querySelector('.save-status button').click();
      const initial = coordinator.flushPending();
      edit('');
      response.reject(
        Object.assign(new Error('offline'), { code: 'network_error' }),
      );
      expect(await initial).toBe(false);
      if (committed) props.settings = saved;
      flushSync();
      expect(input.value).toBe('');
      expect(coordinator.hasPending()).toBe(true);

      expect(await coordinator.flushPending()).toBe(true);
      expect(writes).toEqual([
        { [modelId]: 8192 },
        ...(committed ? [{ [modelId]: null }] : []),
      ]);
      expect(props.settings.local_models.context_windows).toEqual({});
      expect(coordinator.hasPending()).toBe(false);
    },
  );

  it.each(['success', 'failure'])(
    'settles a released local Context save after unmount without updating the next view (%s)',
    async (outcome) => {
      const { model, settings } = localProvider();
      const response = Promise.withResolvers();
      const onCommitProviderSettings = vi.fn();
      const onToast = vi.fn();
      const coordinator = createAutosaveCoordinator();
      rpcMock.mockImplementation((method) => {
        if (method === 'model.list') return { models: [model] };
        if (method === 'settings.update') return response.promise;
        return {};
      });
      mountedComponent = mount(AutosaveContextHost, {
        target: document.body,
        props: {
          component: SettingsProvidersPanel,
          componentProps: {
            settings,
            visible: true,
            onCommitProviderSettings,
            onToast,
          },
          coordinator,
        },
      });
      await waitForCondition(() =>
        document.querySelector('.s-local-context-input'),
      );
      const input = document.querySelector('.s-local-context-input');
      input.value = '8192';
      input.dispatchEvent(new Event('input', { bubbles: true }));
      flushSync();
      document.querySelector('.save-status button').click();
      const flushing = coordinator.flushPending();
      await waitForCondition(() =>
        rpcMock.mock.calls.some(([method]) => method === 'settings.update'),
      );
      coordinator.releaseRunningSaves();
      await unmount(mountedComponent);
      mountedComponent = null;
      if (outcome === 'success') {
        response.resolve({
          ...settings,
          local_models: { context_windows: { [model.id]: 8192 } },
        });
      } else {
        response.reject(new Error('released save failed'));
      }
      await flushing;
      expect(onCommitProviderSettings).not.toHaveBeenCalled();
      expect(onToast).not.toHaveBeenCalled();
      expect(rpcMock.mock.calls.map(([method]) => method)).toEqual([
        'model.list',
        'settings.update',
      ]);
    },
  );

  it('reflects a provider change via a settings reload when modelsRefreshToken changes', async () => {
    const props = reactiveProps({
      settings: { providers: { items: [] } },
      visible: true,
      onRefreshProviderSettings: onRefreshProviderSettingsMock,
      modelsRefreshToken: 0,
    });
    mountedComponent = mount(SettingsProvidersPanel, {
      target: document.body,
      props,
    });
    flushSync();

    // The panel reads its display from the settings prop, so mount alone must
    // not trigger a reload.
    expect(onRefreshProviderSettingsMock).not.toHaveBeenCalled();

    props.modelsRefreshToken = 1;
    flushSync();
    await waitForCondition(
      () => onRefreshProviderSettingsMock.mock.calls.length >= 1,
    );
  });

  it('toggles provider details from the whole row without double-toggling the button', () => {
    mountedComponent = mount(SettingsProvidersPanel, {
      target: document.body,
      props: {
        settings: {
          providers: {
            items: [
              {
                id: 'constructor',
                name: 'Local AI',
                adapter: 'openai_compatible',
                base_url: 'http://127.0.0.1:8080/v1',
                auth: 'api_key',
                custom: true,
                editable: true,
                credentials_configured: false,
                usable: false,
                model_count: 0,
                connections: [],
              },
            ],
          },
        },
        visible: true,
        onRefreshProviderSettings: onRefreshProviderSettingsMock,
      },
    });
    flushSync();

    const details = findButton('Details for constructor', true);
    const sub = document.querySelector('.s-disclosure-sub');
    expect(sub.querySelector('.s-provider-local-context')).toBeNull();
    expect(details.getAttribute('aria-expanded')).toBe('false');
    expect(sub.hidden).toBe(true);

    document.querySelector('.s-provider-head .s-row-label').click();
    flushSync();
    expect(details.getAttribute('aria-expanded')).toBe('true');
    expect(sub.hidden).toBe(false);

    details.click();
    flushSync();
    expect(details.getAttribute('aria-expanded')).toBe('false');
    expect(sub.hidden).toBe(true);
  });

  it('keeps an unconfigured Custom Provider visible and deletes it through RPC', async () => {
    const deletion = Promise.withResolvers();
    rpcMock.mockImplementationOnce(() => deletion.promise);
    const onError = vi.fn();
    const customSettings = {
      id: 'local-ai',
      revision: 'r1',
      name: 'Local AI',
      adapter: 'openai_compatible',
      base_url: 'http://127.0.0.1:8080/v1',
      auth: 'api_key',
      models_endpoint: '/models',
      defaults: {},
      models: {},
      credentials_configured: false,
      usable: false,
      model_count: 0,
    };
    const props = reactiveProps({
      settings: {
        providers: {
          items: [
            {
              ...customSettings,
              custom: true,
              editable: true,
              connections: [
                {
                  id: 'local-ai:default',
                  type: 'api_key',
                  label: 'Default',
                  configured: false,
                  usable: false,
                  accounts: [],
                },
              ],
            },
          ],
          custom_endpoints: {
            supported: true,
            items: [customSettings],
          },
        },
      },
      visible: true,
      onError,
      onRefreshProviderSettings: onRefreshProviderSettingsMock,
    });
    mountedComponent = mount(SettingsProvidersPanel, {
      target: document.body,
      props,
    });
    flushSync();

    expect(document.body.textContent).toContain('Local AI');
    findButton('Details for local-ai', true).click();
    flushSync();
    findButton('Delete').click();
    flushSync();
    // A replacement under the same id needs its own confirmation.
    props.settings = {
      providers: {
        ...props.settings.providers,
        custom_endpoints: {
          supported: true,
          items: [{ ...customSettings, revision: 'r2' }],
        },
      },
    };
    flushSync();
    expect(document.querySelector('.confirm-dialog')).toBeNull();
    findButton('Delete').click();
    flushSync();
    const deleteButtons = [...document.querySelectorAll('button')].filter(
      (element) => element.textContent.trim() === 'Delete',
    );
    const confirm = deleteButtons.at(-1);
    confirm.click();
    flushSync();
    expect(confirm.disabled).toBe(true);
    confirm.click();
    expect(rpcMock).toHaveBeenCalledTimes(1);
    deletion.reject(new Error('Provider in use'));
    await waitForCondition(() =>
      document
        .querySelector('.confirm-dialog [role="alert"]')
        ?.textContent.includes('Provider in use'),
    );
    rpcMock.mockRejectedValueOnce(settingsConflict());
    confirm.click();
    await waitForCondition(
      () => onRefreshProviderSettingsMock.mock.calls.length,
    );
    expect(onError).toHaveBeenCalledWith(
      t('settings.providers.custom.deleteConflict'),
    );
    expect(document.querySelector('.confirm-dialog')).toBeNull();
    findButton('Delete').click();
    flushSync();
    document.querySelector('.confirm-dialog .btn-danger').click();
    await waitForCondition(
      () => onRefreshProviderSettingsMock.mock.calls.length === 2,
    );
    expect(rpcMock).toHaveBeenLastCalledWith('provider.custom_delete', {
      provider_id: 'local-ai',
      expected_revision: 'r2',
    });
    expect(document.querySelector('.confirm-dialog')).toBeNull();
  });

  it('connects an external program login without exposing API key or OAuth controls', async () => {
    const connection = {
      id: 'claude-agent:subscription',
      type: 'external',
      label: 'Claude Code login',
      added: false,
      configured: false,
      enabled: false,
      usable: false,
      accounts: [],
      setup_command: 'claude auth login',
      setup_url: 'https://example.test/setup',
      external_auth: { connected: false, status: 'missing' },
    };
    rpcMock.mockImplementation(async (method, params) => {
      if (method === 'settings.update')
        return claudeSettings(params.providers.claude_agent.executable_path);
      if (method === 'provider.connect')
        return { connected: false, status: 'logged_out' };
      if (method === 'provider.connection_status')
        return { connected: true, status: 'ready' };
      return {};
    });
    mountedComponent = mount(SettingsProvidersPanel, {
      target: document.body,
      props: {
        settings: {
          providers: {
            items: [
              {
                id: 'claude-agent',
                name: 'Claude Agent',
                connections: [connection],
              },
            ],
          },
        },
        visible: true,
        onRefreshProviderSettings: onRefreshProviderSettingsMock,
      },
    });
    flushSync();
    [...document.querySelectorAll('button')]
      .filter((button) => button.textContent.trim() === 'Add provider')
      .at(-1)
      .click();
    flushSync();
    [...document.querySelectorAll('button')]
      .find((button) => button.textContent.includes('Claude Agent'))
      .click();
    flushSync();
    expect(document.body.textContent).toContain('claude auth login');
    expect(
      document.querySelector('a[href="https://example.test/setup"]'),
    ).toBeTruthy();
    expect(document.querySelector('#provider-api-key')).toBeNull();
    expect(document.querySelector('#provider-account-name')).toBeNull();
    const executable = document.querySelector('#claude-executable-connect');
    executable.value = 'C:/native/claude.exe';
    executable.dispatchEvent(new Event('input', { bubbles: true }));
    flushSync();
    findButton('Check login and connect').click();
    await waitForCondition(
      () => onRefreshProviderSettingsMock.mock.calls.length > 0,
    );
    expect(rpcMock).toHaveBeenCalledWith('provider.connect', {
      provider_id: 'claude-agent',
      connection_id: 'claude-agent:subscription',
      account: 'default',
    });
    expect(rpcMock).toHaveBeenCalledWith('settings.update', {
      providers: { claude_agent: { executable_path: 'C:/native/claude.exe' } },
      base: { providers: { claude_agent: { executable_path: '' } } },
    });
    expect(
      rpcMock.mock.calls.findIndex(([method]) => method === 'settings.update'),
    ).toBeLessThan(
      rpcMock.mock.calls.findIndex(([method]) => method === 'provider.connect'),
    );
    // Enrollment refreshes Settings even if the native login still needs a retry.
    await waitForCondition(() =>
      document.querySelector('.claude-code-login [role="status"]'),
    );
    expect(onRefreshProviderSettingsMock).toHaveBeenCalledTimes(1);
    findButton('Check login and connect').click();
    await waitForCondition(
      () => onRefreshProviderSettingsMock.mock.calls.length === 2,
    );
    expect(document.querySelector('.provider-connect-modal')).toBeNull();
  });

  it.each(['launch', 'check'])(
    'requires another explicit action after a Claude executable conflict on %s',
    async (action) => {
      const launch = vi.fn(async () => ({ started: true }));
      vi.stubGlobal('pywebview', { api: { startClaudeCodeLogin: launch } });
      const remote = 'C:/remote/claude.exe';
      const local = 'C:/local/claude.exe';
      const provider = {
        id: 'claude-agent',
        name: 'Claude Agent',
        connections: [
          {
            id: 'claude-agent:subscription',
            type: 'external',
            added: false,
            accounts: [],
          },
        ],
      };
      const update = vi
        .fn()
        .mockRejectedValueOnce(settingsConflict())
        .mockResolvedValue(claudeSettings(local));
      rpcMock.mockImplementation(async (method, params) => {
        if (method === 'settings.update') return update(params);
        if (method === 'settings.get') return claudeSettings(remote);
        if (method === 'provider.connect')
          return { connected: true, status: 'ready' };
        return {};
      });
      mountedComponent = mount(SettingsProvidersPanel, {
        target: document.body,
        context: new Map([
          [CLAUDE_CODE_LOGIN_CONTEXT, { nativeAvailable: () => true }],
        ]),
        props: {
          visible: true,
          settings: { providers: { items: [provider] } },
          onRefreshProviderSettings: onRefreshProviderSettingsMock,
        },
      });
      flushSync();
      findButton('Add provider').click();
      flushSync();
      [...document.querySelectorAll('button')]
        .find((button) => button.textContent.includes(provider.name))
        .click();
      flushSync();
      const executable = document.querySelector('#claude-executable-connect');
      const edit = () => {
        executable.value = local;
        executable.dispatchEvent(new Event('input', { bubbles: true }));
        flushSync();
      };
      edit();
      findButton(
        action === 'check'
          ? t('settings.providers.external.checkLogin')
          : t('claudeCodeLogin.launch'),
      ).click();
      await waitForCondition(
        () =>
          executable.value === remote &&
          document.querySelector('.claude-code-login [role="status"]'),
      );
      window.dispatchEvent(new Event('focus'));
      await Promise.resolve();
      expect(launch).not.toHaveBeenCalled();
      expect(rpcMock.mock.calls.map(([method]) => method)).not.toContain(
        'provider.connect',
      );
      expect(rpcMock.mock.calls.map(([method]) => method)).not.toContain(
        'provider.connection_status',
      );
      expect(onRefreshProviderSettingsMock).not.toHaveBeenCalled();
      expect(update).toHaveBeenCalledOnce();
      if (action === 'check') edit();
      findButton(t('settings.providers.external.checkLogin')).click();
      await waitForCondition(
        () => onRefreshProviderSettingsMock.mock.calls.length > 0,
      );
      if (action === 'check') {
        expect(update).toHaveBeenLastCalledWith({
          providers: { claude_agent: { executable_path: local } },
          base: { providers: { claude_agent: { executable_path: remote } } },
        });
      } else expect(update).toHaveBeenCalledOnce();
    },
  );

  it('keeps unchecked external setup editable and localizes readiness', async () => {
    vi.useFakeTimers({ toFake: ['setInterval', 'clearInterval'] });
    const writes = [];
    rpcMock.mockImplementation(async (method, params) => {
      if (method === 'settings.get')
        return claudeSettings('C:/other/claude.exe');
      if (method !== 'settings.update') return {};
      const write = Promise.withResolvers();
      writes.push(write);
      await write.promise;
      return claudeSettings(params.providers.claude_agent.executable_path);
    });
    const props = reactiveProps({
      visible: true,
      settings: {
        providers: {
          items: [
            {
              id: 'claude-agent',
              name: 'Claude Agent',
              connections: [
                {
                  id: 'claude-agent:subscription',
                  type: 'external',
                  label: 'Subscription',
                  added: true,
                  configured: true,
                  enabled: true,
                  usable: true,
                  accounts: [],
                  external_auth: {
                    status: 'not_checked',
                    connected: false,
                    message: 'RAW_SERVER_DIAGNOSTIC',
                  },
                },
              ],
            },
          ],
        },
      },
    });
    mountedComponent = mount(SettingsProvidersPanel, {
      target: document.body,
      props,
    });
    flushSync();
    expect(document.body.textContent).toContain('Not checked');
    expect(document.body.textContent).not.toContain('RAW_SERVER_DIAGNOSTIC');
    expect(document.body.textContent).not.toContain('Not usable');
    findButton('Details for claude-agent', true).click();
    flushSync();
    const executable = document.querySelector(
      'input[aria-label="Claude Code executable"]',
    );
    executable.value = 'C:/native/claude.exe';
    executable.dispatchEvent(new Event('input', { bubbles: true }));
    flushSync();
    findButton('Save').click();
    await waitForCondition(() =>
      rpcMock.mock.calls.some(([method]) => method === 'settings.update'),
    );
    expect(rpcMock).toHaveBeenCalledWith('settings.update', {
      providers: { claude_agent: { executable_path: 'C:/native/claude.exe' } },
      base: { providers: { claude_agent: { executable_path: '' } } },
    });
    const settled = () =>
      !document.body.textContent.includes(t('common.saving'));
    writes[0].resolve();
    await waitForCondition(settled);
    // Unchanged pre-save props must not roll back a successful local save.
    expect(executable.value).toBe('C:/native/claude.exe');

    executable.value = 'C:/native/newer.exe';
    executable.dispatchEvent(new Event('input', { bubbles: true }));
    flushSync();
    findButton('Save').click();
    await waitForCondition(() => writes.length === 2);
    props.settings.providers.items[0].executable_path = 'C:/remote/current.exe';
    flushSync();
    expect(executable.value).toBe('C:/native/newer.exe');
    writes[1].resolve();
    await waitForCondition(settled);
    expect(executable.value).toBe('C:/remote/current.exe');

    executable.value = 'C:/native/third.exe';
    executable.dispatchEvent(new Event('input', { bubbles: true }));
    flushSync();
    findButton('Save').click();
    await waitForCondition(() => writes.length === 3);
    props.settings.providers.items[0].executable_path = 'C:/native/third.exe';
    executable.value = 'C:/native/unsaved.exe';
    executable.dispatchEvent(new Event('input', { bubbles: true }));
    flushSync();
    writes[2].resolve();
    await waitForCondition(settled);
    // A newer local draft retains its base/conflict protection.
    expect(executable.value).toBe('C:/native/unsaved.exe');
    findButton('Save').click();
    await waitForCondition(() => writes.length === 4);
    writes[3].resolve();
    await waitForCondition(settled);
    // A prior acknowledgement must not roll back the following successful save.
    expect(executable.value).toBe('C:/native/unsaved.exe');

    const retry = (value = 'C:/native/retry.exe') => {
      executable.value = value;
      executable.dispatchEvent(new Event('input', { bubbles: true }));
      flushSync();
      findButton('Save').click();
    };
    retry();
    await waitForCondition(() => writes.length === 5);
    writes[4].reject(settingsConflict());
    await waitForCondition(() => executable.value === 'C:/other/claude.exe');
    expect(document.body.textContent).toContain(t('settings.saveConflict'));
    const checks = () =>
      rpcMock.mock.calls.filter(
        ([method]) => method === 'provider.connection_status',
      ).length;
    const previousChecks = checks();
    window.dispatchEvent(new Event('focus'));
    expect(checks()).toBe(previousChecks);
    const checkLogin = () => findButton(t('claudeCodeLogin.check'));
    checkLogin().click();
    await waitForCondition(
      () => checks() === previousChecks + 1 && !checkLogin()?.disabled,
    );
    window.dispatchEvent(new Event('focus'));
    expect(checks()).toBe(previousChecks + 2);
    retry();
    await waitForCondition(() => writes.length === 6);
    expect(rpcMock).toHaveBeenCalledWith('settings.update', {
      providers: { claude_agent: { executable_path: 'C:/native/retry.exe' } },
      base: {
        providers: { claude_agent: { executable_path: 'C:/other/claude.exe' } },
      },
    });
    writes[5].resolve();
    await waitForCondition(settled);
    expect(executable.value).toBe('C:/native/retry.exe');

    // A lost reply can reveal the same conflict only during reconciliation.
    retry('C:/native/offline.exe');
    await waitForCondition(() => writes.length === 7);
    writes[6].reject(new ApiClientError(RPC_ERROR_NETWORK, 'lost reply'));
    await waitForCondition(() => settled() && findButton('Save'));
    findButton('Save').click();
    await waitForCondition(() => executable.value === 'C:/other/claude.exe');
    expect(document.body.textContent).toContain(t('settings.saveConflict'));
    const beforeFocus = checks();
    window.dispatchEvent(new Event('focus'));
    await vi.advanceTimersByTimeAsync(15_000);
    expect(checks()).toBe(beforeFocus);
  });

  it('adds a fresh keyless local provider through Add provider', async () => {
    const onToast = vi.fn();
    rpcMock.mockImplementation((method) => {
      if (method === 'connection.set_enabled') {
        return Promise.resolve({ added: true, enabled: true, reachable: true });
      }
      if (method === 'model.list') {
        return Promise.resolve({ models: [] });
      }
      return Promise.resolve({});
    });
    mountedComponent = mount(SettingsProvidersPanel, {
      target: document.body,
      props: {
        settings: {
          providers: {
            items: [
              {
                id: 'lmstudio',
                name: 'LM Studio',
                base_url: 'http://localhost:1234',
                connections: [
                  {
                    id: 'lmstudio:local',
                    type: 'none',
                    label: 'Local',
                    added: false,
                    configured: true,
                    enabled: false,
                    usable: false,
                    accounts: [{ id: 'default', usable: true, source: 'none' }],
                  },
                ],
              },
            ],
          },
        },
        visible: true,
        onRefreshProviderSettings: onRefreshProviderSettingsMock,
        onToast,
      },
    });
    flushSync();

    expect(document.body.textContent).not.toContain('LM Studio');
    [...document.querySelectorAll('button')]
      .filter((button) => button.textContent.trim() === 'Add provider')
      .at(-1)
      .click();
    flushSync();
    [...document.querySelectorAll('button')]
      .find((button) => button.textContent.includes('LM Studio'))
      .click();
    flushSync();
    expect(document.body.textContent).toContain(
      'Models are discovered now and loaded only when used.',
    );
    [...document.querySelectorAll('button')]
      .filter((button) => button.textContent.trim() === 'Add provider')
      .at(-1)
      .click();

    await waitForCondition(() =>
      rpcMock.mock.calls.some(
        ([method]) => method === 'connection.set_enabled',
      ),
    );
    expect(rpcMock).toHaveBeenCalledWith('connection.set_enabled', {
      provider_id: 'lmstudio',
      connection_id: 'lmstudio:local',
      enabled: true,
    });
    expect(onRefreshProviderSettingsMock).toHaveBeenCalled();
    expect(onToast).toHaveBeenCalledWith(
      expect.objectContaining({
        variant: 'success',
      }),
    );
  });
});

function findButton(label, aria = false) {
  return [...document.querySelectorAll('button')].find((element) =>
    aria
      ? element.getAttribute('aria-label') === label
      : element.textContent.trim() === label,
  );
}
