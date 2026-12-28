// @vitest-environment jsdom

// Provider credentials in Settings: API keys per account and the OAuth device
// flow. Each test swaps `currentSettings` to what the server reports after
// the credential RPC, as the real backend does.

import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { flushSync, mount } from 'svelte';

import { t } from '../../lib/i18n.js';
import {
  buttonByText,
  cleanupSettingsViewHarness,
  createSettingsRpcMock,
  openProvidersPanel,
  providerRow,
  resetSettingsViewHarness,
  rpcMock,
  setInputValue,
  settingsPayload,
  waitForCondition,
} from './SettingsView.support.js';

vi.mock('svelte', async () => {
  return import('../../../node_modules/svelte/src/index-client.js');
});

const { default: SettingsView } = await import('../SettingsView.svelte');

const COPILOT = {
  provider_id: 'github-copilot',
  connection_id: 'github-copilot:oauth',
};
const OPENROUTER_KEY = {
  provider_id: 'openrouter',
  connection_id: 'openrouter:api-key',
};
const USER_CODE = 'ABCD-1234';
const ACCOUNT_INPUT = '.provider-connect-modal input[type="text"]';

function account(id, source, credentialKey, usable = true) {
  return { id, usable, source, credential_key: credentialKey };
}

function apiKeyProvider(id, name, accounts) {
  const configured = accounts.length > 0;
  return {
    id,
    name,
    base_url: `https://${id}.example.test`,
    models_endpoint: null,
    credentials_configured: configured,
    status: configured ? 'configured' : 'missing_credentials',
    model_count: 1,
    connections: [
      {
        id: `${id}:api-key`,
        type: 'api_key',
        label: 'API Key',
        configured,
        credential_key: `${id.toUpperCase()}_API_KEY`,
        accounts,
      },
    ],
  };
}

function credentialSettings({
  copilot = false,
  anthropic = false,
  openrouterAccounts = [account('default', 'data_dir', 'OPENROUTER_API_KEY')],
} = {}) {
  const settings = settingsPayload();
  settings.providers.items = [
    {
      id: 'github-copilot',
      name: 'GitHub Copilot',
      base_url: 'https://api.githubcopilot.com',
      models_endpoint: '/models',
      credentials_configured: copilot,
      status: copilot ? 'configured' : 'missing_credentials',
      model_count: 4,
      connections: [
        {
          id: 'github-copilot:oauth',
          type: 'oauth',
          label: 'Sign in with GitHub',
          configured: copilot,
          connectable: true,
          accounts: copilot ? [account('default', 'oauth', '')] : [],
        },
      ],
    },
    apiKeyProvider(
      'anthropic',
      'Anthropic',
      anthropic ? [account('default', 'data_dir', 'ANTHROPIC_API_KEY')] : [],
    ),
    apiKeyProvider('openrouter', 'OpenRouter', openrouterAccounts),
  ];
  return settings;
}

function modalRoot() {
  return document.body.querySelector('.provider-connect-modal') ?? undefined;
}

function rowButton(providerName, label) {
  const button = Array.from(
    providerRow(providerName).querySelectorAll('button'),
  ).find((candidate) => candidate.textContent.trim() === label);
  expect(button, `${label} in ${providerName}`).toBeTruthy();
  return button;
}

function successToasts(toastMock) {
  return toastMock.mock.calls.filter(([toast]) => toast?.variant === 'success');
}

describe('SettingsView provider credentials', () => {
  let mountedComponent;
  let currentSettings;
  let unsetKeyResult;
  let toastMock;
  let flowStatus;

  beforeEach(() => {
    resetSettingsViewHarness();
    Object.assign(navigator, {
      clipboard: { writeText: vi.fn().mockResolvedValue(undefined) },
    });
    toastMock = vi.fn();
    currentSettings = credentialSettings();
    flowStatus = { flow_active: true, flow_succeeded: null };
    unsetKeyResult = {
      ...OPENROUTER_KEY,
      account: 'default',
      credential_key: 'OPENROUTER_API_KEY',
      removed: true,
      configured: false,
    };
    const backend = createSettingsRpcMock();
    rpcMock.mockImplementation(async (method, params) => {
      switch (method) {
        case 'settings.get':
          return structuredClone(currentSettings);
        case 'provider.connect':
          return {
            user_code: USER_CODE,
            verification_uri: 'https://github.com/login/device',
            expires_in: 900,
            account: params.account,
          };
        case 'provider.connection_status':
          return { ...params, ...flowStatus };
        case 'provider.disconnect':
          return { ...params, status: 'disconnected' };
        case 'provider.set_key':
          if (params.value === 'invalid') return { verification: 'rejected' };
          return {
            ...params,
            credential_key: 'KEY',
            configured: true,
            verification: 'verified',
          };
        case 'provider.unset_key':
          return unsetKeyResult;
        default:
          return backend(method, params);
      }
    });
    mountedComponent = null;
  });

  afterEach(async () => {
    mountedComponent = await cleanupSettingsViewHarness(mountedComponent);
  });

  async function openProviders() {
    mountedComponent = mount(SettingsView, {
      target: document.body,
      props: { onToast: toastMock },
    });
    flushSync();
    await openProvidersPanel();
  }

  describe('API keys', () => {
    it('shows only connected providers with per-connection actions', async () => {
      await openProviders();

      expect(document.querySelectorAll('.s-provider-card')).toHaveLength(1);
      expect(providerRow('OpenRouter').textContent).toContain(
        'API key configured',
      );
      expect(rowButton('OpenRouter', 'Replace key…')).toBeTruthy();
      expect(rowButton('OpenRouter', 'Remove')).toBeTruthy();
    });

    it('saves a new provider API key through the add modal', async () => {
      await openProviders();
      buttonByText('Add provider').click();
      flushSync();
      Array.from(modalRoot().querySelectorAll('button'))
        .find((button) => button.textContent.includes('Anthropic'))
        .click();
      flushSync();

      setInputValue('.provider-connect-modal input', 'invalid');
      buttonByText('Save key').click();
      await waitForCondition(() =>
        modalRoot()
          ?.querySelector('[role="alert"]')
          ?.textContent.includes('rejected'),
      );
      expect(successToasts(toastMock)).toHaveLength(0);
      currentSettings = credentialSettings({ anthropic: true });
      setInputValue('.provider-connect-modal input', 'sk-ant-test');
      buttonByText('Save key').click();
      await waitForCondition(() =>
        modalRoot()
          ?.querySelector('[role="status"]')
          ?.textContent.includes('accepted the API key'),
      );
      modalRoot().querySelector('.modal-footer .btn-primary').click();

      expect(rpcMock).toHaveBeenCalledWith('provider.set_key', {
        verify: true,
        provider_id: 'anthropic',
        connection_id: 'anthropic:api-key',
        account: 'default',
        value: 'sk-ant-test',
      });
      await waitForCondition(() =>
        document.body.textContent.includes('Anthropic'),
      );
      expect(providerRow('Anthropic')).toBeTruthy();
      expect(modalRoot()).toBeUndefined();
    });

    it('replaces an existing API key through the account-scoped modal', async () => {
      await openProviders();
      rowButton('OpenRouter', 'Replace key…').click();
      flushSync();

      setInputValue('.provider-connect-modal input', 'sk-or-replacement');
      const accountInput = document.body.querySelector(ACCOUNT_INPUT);
      expect(accountInput.value).toBe('default');
      expect(accountInput.disabled).toBe(true);
      buttonByText('Save key').click();
      await waitForCondition(() =>
        rpcMock.mock.calls.some((call) => call[0] === 'provider.set_key'),
      );

      expect(rpcMock).toHaveBeenCalledWith('provider.set_key', {
        verify: true,
        ...OPENROUTER_KEY,
        account: 'default',
        value: 'sk-or-replacement',
      });
    });

    it.each([
      ['removes the key and reloads settings', true, 'success'],
      ['warns when the process environment still provides it', false, 'warn'],
    ])('%s', async (_label, removed, variant) => {
      unsetKeyResult = { ...unsetKeyResult, removed, configured: !removed };
      await openProviders();
      if (removed) {
        currentSettings = credentialSettings({ openrouterAccounts: [] });
      }

      rowButton('OpenRouter', 'Remove').click();
      await waitForCondition(() => toastMock.mock.calls.length > 0);

      expect(rpcMock).toHaveBeenCalledWith('provider.unset_key', {
        ...OPENROUTER_KEY,
        account: 'default',
      });
      expect(toastMock).toHaveBeenCalledWith(
        expect.objectContaining({ variant }),
      );
      if (removed) {
        await waitForCondition(
          () => !document.body.textContent.includes('OpenRouter'),
        );
      }
    });

    it('renders accounts with status, source and actions, and removes a named account', async () => {
      currentSettings = credentialSettings({
        openrouterAccounts: [
          account('default', 'process_env', 'OPENROUTER_API_KEY'),
          account('work', 'data_dir', 'OPENROUTER_API_KEY__WORK', false),
        ],
      });
      unsetKeyResult = { ...unsetKeyResult, account: 'work' };
      await openProviders();

      const rows = Array.from(
        providerRow('OpenRouter').querySelectorAll('.s-connection-account-row'),
      );
      expect(rows).toHaveLength(2);
      const [defaultRow, workRow] = rows;
      expect(
        defaultRow.querySelector('.s-connection-account-id').textContent,
      ).toContain('Default');
      // Only an Account that needs attention carries a status chip.
      expect(defaultRow.querySelector('.chip')).toBeNull();
      expect(
        workRow.querySelector('.s-connection-account-id').textContent,
      ).toContain('work');
      expect(workRow.querySelector('.chip.warn')).toBeTruthy();
      for (const row of rows) {
        expect(row.querySelector('.s-connection-account-source')).toBeTruthy();
      }
      expect(rowButton('OpenRouter', 'Add account…')).toBeTruthy();

      // The process-env account cannot be removed; the data-dir one can.
      const removeButton = (row) =>
        Array.from(row.querySelectorAll('button')).find(
          (button) => button.textContent.trim() === 'Remove',
        );
      expect(removeButton(defaultRow).disabled).toBe(true);
      expect(removeButton(workRow).disabled).toBe(false);
      removeButton(workRow).click();
      await waitForCondition(() =>
        rpcMock.mock.calls.some((call) => call[0] === 'provider.unset_key'),
      );
      expect(rpcMock).toHaveBeenCalledWith('provider.unset_key', {
        ...OPENROUTER_KEY,
        account: 'work',
      });
    });

    it('adds a named account after rejecting an invalid account name', async () => {
      await openProviders();
      rowButton('OpenRouter', 'Add account…').click();
      flushSync();

      setInputValue(
        '.provider-connect-modal input[type="password"]',
        'sk-or-second',
      );
      setInputValue(ACCOUNT_INPUT, 'Not Valid');
      expect(
        document.querySelector(ACCOUNT_INPUT).getAttribute('aria-invalid'),
      ).toBe('true');
      expect(buttonByText('Save key').disabled).toBe(true);

      setInputValue(ACCOUNT_INPUT, 'work');
      // The stored-key hint previews the account-derived credential key.
      expect(modalRoot().textContent).toContain('OPENROUTER_API_KEY__WORK');
      buttonByText('Save key').click();
      await waitForCondition(() =>
        rpcMock.mock.calls.some((call) => call[0] === 'provider.set_key'),
      );
      expect(rpcMock).toHaveBeenCalledWith('provider.set_key', {
        verify: true,
        ...OPENROUTER_KEY,
        account: 'work',
        value: 'sk-or-second',
      });
    });
  });

  describe('OAuth device flow', () => {
    function completeAuth(accountId, success) {
      mountedComponent.handleProviderAuthCompleted({
        type: 'provider_auth_completed',
        payload: { ...COPILOT, account: accountId, success },
      });
      flushSync();
    }

    async function startDeviceFlowFromAddModal() {
      await openProviders();
      buttonByText('Add provider').click();
      flushSync();
      Array.from(modalRoot().querySelectorAll('button'))
        .find((button) => button.textContent.includes('GitHub Copilot'))
        .click();
      await waitForCondition(() =>
        document.body.textContent.includes(USER_CODE),
      );
    }

    it('hides disconnected OAuth providers and offers them in the add modal', async () => {
      currentSettings.providers.items.push(
        apiKeyProvider('openai', 'OpenAI', []),
      );
      await openProviders();

      expect(document.body.textContent).not.toContain('GitHub Copilot');
      expect(providerRow('OpenRouter').textContent).toContain(
        'API key configured',
      );
      buttonByText('Add provider').click();
      flushSync();
      expect(modalRoot().textContent).toContain('GitHub Copilot');
      expect(modalRoot().textContent).not.toContain('OpenRouter');

      // Two visible providers and five pixels of the third.
      const list = modalRoot().querySelector('[role="list"]');
      Object.defineProperties(list, {
        clientHeight: { value: 125 },
        scrollHeight: { value: 180 },
      });
      Array.from(list.children).forEach((row, i) => {
        row.getBoundingClientRect = () => ({
          top: i * 60 - list.scrollTop,
          height: 60,
        });
      });
      list.dispatchEvent(new Event('scroll'));
      flushSync();
      expect(modalRoot().textContent).toContain('1–2 of 3 providers');
      list.scrollTop = 55;
      list.dispatchEvent(new Event('scroll'));
      flushSync();
      expect(modalRoot().textContent).toContain('2–3 of 3 providers');
    });

    it.each(['browser', 'desktop'])(
      'starts provider.connect and copies the device code through the %s clipboard',
      async (accessor) => {
        await startDeviceFlowFromAddModal();
        const writeText = vi.fn().mockResolvedValue(undefined);
        if (accessor === 'desktop') {
          window.history.replaceState({}, '', '/?accessor=desktop');
          window.pywebview = { api: { setClipboardText: writeText } };
          navigator.clipboard = undefined;
        } else {
          navigator.clipboard.writeText = writeText;
        }

        expect(rpcMock).toHaveBeenCalledWith('provider.connect', {
          ...COPILOT,
          account: 'default',
        });
        expect(document.body.textContent).toContain(
          t('settings.providers.device_flow.title', {
            provider: 'GitHub Copilot',
          }),
        );
        expect(document.body.textContent).toContain(
          'https://github.com/login/device',
        );

        const opened = vi.fn((event) => event.preventDefault());
        modalRoot().querySelector('a').addEventListener('click', opened);
        buttonByText('Copy code and open page').click();
        await waitForCondition(() => opened.mock.calls.length > 0);
        expect(writeText).toHaveBeenCalledWith(USER_CODE);
        expect(buttonByText('Copied')).toBeTruthy();
      },
    );

    it('closes the modal and shows a success toast after auth completion', async () => {
      await startDeviceFlowFromAddModal();
      currentSettings = credentialSettings({ copilot: true });

      completeAuth('default', true);
      await waitForCondition(() => successToasts(toastMock).length > 0);
      await waitForCondition(
        () => !document.body.textContent.includes(USER_CODE),
      );
      await waitForCondition(() =>
        providerRow('GitHub Copilot').textContent.includes('Disconnect'),
      );
    });

    it('keeps the modal open after auth failure and retries with a new code', async () => {
      await startDeviceFlowFromAddModal();

      completeAuth('default', false);
      await waitForCondition(() =>
        modalRoot()?.querySelector('[role="alert"]'),
      );
      expect(document.body.textContent).not.toContain(USER_CODE);
      buttonByText('Try again').click();
      await waitForCondition(() =>
        document.body.textContent.includes(USER_CODE),
      );
      expect(modalRoot().querySelector('[role="alert"]')).toBeNull();
    });

    it.each([true, null])(
      'finds a result whose event was missed (flow_succeeded %s)',
      async (succeeded) => {
        await startDeviceFlowFromAddModal();
        window.dispatchEvent(new Event('focus'));
        await waitForCondition(() =>
          rpcMock.mock.calls.some(
            ([method]) => method === 'provider.connection_status',
          ),
        );
        expect(document.body.textContent).toContain(USER_CODE);

        flowStatus = { flow_active: false, flow_succeeded: succeeded };
        window.dispatchEvent(new Event('focus'));
        await waitForCondition(
          () => !document.body.textContent.includes(USER_CODE),
        );
        expect(rpcMock).toHaveBeenLastCalledWith(
          succeeded ? 'settings.get' : 'provider.connection_status',
          ...(succeeded ? [] : [{ ...COPILOT, account: 'default' }]),
        );
        expect(successToasts(toastMock)).toHaveLength(succeeded ? 1 : 0);
        expect(Boolean(buttonByText('Try again'))).toBe(!succeeded);
      },
    );

    it('keeps a newer connection dialog open when an earlier OAuth refresh finishes', async () => {
      await startDeviceFlowFromAddModal();
      const backend = rpcMock.getMockImplementation();
      let finishRefresh;
      rpcMock.mockImplementation((method, params) =>
        method === 'settings.get'
          ? new Promise((resolve) => (finishRefresh = resolve))
          : backend(method, params),
      );
      completeAuth('default', true);
      await waitForCondition(() => finishRefresh);
      buttonByText('Cancel').click();
      flushSync();
      buttonByText('Add provider').click();
      flushSync();
      [...modalRoot().querySelectorAll('button')]
        .find((button) => button.textContent.includes('Anthropic'))
        .click();
      flushSync();
      setInputValue('.provider-connect-modal input', 'new-dialog-draft');
      finishRefresh(credentialSettings({ copilot: true }));
      await waitForCondition(() => providerRow('GitHub Copilot'));
      expect(modalRoot()?.querySelector('input').value).toBe(
        'new-dialog-draft',
      );
    });

    it('cancels an active device flow without disconnecting the account', async () => {
      await startDeviceFlowFromAddModal();

      Array.from(modalRoot().querySelectorAll('button'))
        .find((button) => button.textContent.trim() === 'Cancel')
        .click();
      await waitForCondition(
        () => !document.body.textContent.includes(USER_CODE),
      );
      expect(rpcMock).not.toHaveBeenCalledWith(
        'provider.disconnect',
        expect.anything(),
      );
      expect(modalRoot()).toBeUndefined();
    });

    it('disconnects a connected OAuth connection and refreshes settings', async () => {
      currentSettings = credentialSettings({ copilot: true });
      await openProviders();

      currentSettings = credentialSettings();
      rowButton('GitHub Copilot', 'Disconnect').click();
      await waitForCondition(
        () => !document.body.textContent.includes('GitHub Copilot'),
      );
      expect(rpcMock).toHaveBeenCalledWith('provider.disconnect', {
        ...COPILOT,
        account: 'default',
      });
      expect(
        rpcMock.mock.calls.filter((call) => call[0] === 'settings.get'),
      ).toHaveLength(2);
      buttonByText('Add provider').click();
      flushSync();
      expect(modalRoot().textContent).toContain('GitHub Copilot');
    });

    it('validates the account name, then completes only on the account that started the flow', async () => {
      currentSettings = credentialSettings({ copilot: true });
      await openProviders();
      rowButton('GitHub Copilot', 'Add account…').click();
      flushSync();
      await waitForCondition(() => buttonByText('Connect'));

      // An empty name means the Account that is already connected.
      expect(modalRoot().textContent).toContain('will be replaced');
      setInputValue(ACCOUNT_INPUT, 'Not Valid');
      expect(
        document.querySelector(ACCOUNT_INPUT).getAttribute('aria-invalid'),
      ).toBe('true');
      expect(buttonByText('Connect').disabled).toBe(true);

      setInputValue(ACCOUNT_INPUT, 'work');
      expect(modalRoot().textContent).not.toContain('will be replaced');
      buttonByText('Connect').click();
      await waitForCondition(() =>
        document.body.textContent.includes(USER_CODE),
      );
      expect(
        rpcMock.mock.calls.filter((call) => call[0] === 'provider.connect'),
      ).toEqual([['provider.connect', { ...COPILOT, account: 'work' }]]);

      // The event for another account must not complete this flow.
      completeAuth('default', true);
      expect(document.body.textContent).toContain(USER_CODE);
      expect(successToasts(toastMock)).toHaveLength(0);

      completeAuth('work', true);
      await waitForCondition(() => successToasts(toastMock).length > 0);
      await waitForCondition(
        () => !document.body.textContent.includes(USER_CODE),
      );
    });
  });
});
