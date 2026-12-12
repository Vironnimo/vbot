// @vitest-environment jsdom

import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { flushSync, mount } from 'svelte';

import { ApiClientError } from '../../lib/apiErrors.js';
import { t } from '../../lib/i18n.js';
import { reactiveProps } from './reactiveProps.support.svelte.js';
import {
  buttonByAriaLabel,
  buttonByText,
  channelConfig,
  cleanupSettingsViewHarness,
  createSettingsRpcMock,
  openChannelsPanel,
  openSimpleDropdown,
  resetSettingsViewHarness,
  rpcMock,
  selectSimpleOption,
  setInputValue,
  submitChannelForm,
  waitForCondition,
} from './SettingsView.support.js';

vi.mock('svelte', async () => {
  return import('../../../node_modules/svelte/src/index-client.js');
});

const { default: SettingsView } = await import('../SettingsView.svelte');

const FIRST_CHAT = '-1009007199254740993';
const SECOND_CHAT = '45678';
const NEW_CHAT = '54321';
const AGENT = 'Assistant Work';

function grantCheckbox(chatId) {
  return buttonByAriaLabel(
    t('settings.channels.telegram.grants.chat', { agent: AGENT, chatId }),
  );
}

function grantUpdates() {
  return rpcMock.mock.calls
    .filter(([method]) => method === 'channel.update')
    .map(([, params]) => params);
}

function makeTelegramBackend(channelStatuses = {}) {
  const backend = createSettingsRpcMock({
    channelStatuses,
    channels: [
      channelConfig('test-bot', {
        allowed_chat_ids: [FIRST_CHAT, SECOND_CHAT],
        enabled: false,
        telegram_grants_basis: 'a'.repeat(64),
      }),
      channelConfig('other-channel', { platform: 'discord', enabled: false }),
    ],
  });
  let revision = 10;

  return async (method, params = {}) => {
    if (method !== 'channel.update' || params.id !== 'test-bot') {
      return backend(method, params);
    }

    const { channels } = await backend('channel.list');
    const current = channels.find((channel) => channel.id === params.id);
    const { telegram_grants_basis: basis, ...patch } = params;
    if (patch.telegram_grants && basis !== current.telegram_grants_basis) {
      throw new ApiClientError(
        'channel_telegram_grants_conflict',
        'Test grant conflict',
      );
    }
    const allowedChatIds = patch.allowed_chat_ids ?? current.allowed_chat_ids;
    const grants = patch.telegram_grants ?? current.telegram_grants ?? {};
    const remaining = Object.fromEntries(
      Object.entries(grants)
        .map(([agentId, ids]) => [
          agentId,
          ids.filter((id) => allowedChatIds.includes(id)),
        ])
        .filter(([, ids]) => ids.length),
    );
    const result = {
      ...current,
      ...patch,
      telegram_grants: remaining,
      telegram_grants_basis: (++revision).toString(16).repeat(64),
    };
    await backend(method, result);
    return result;
  };
}

describe('SettingsView Telegram grants', () => {
  let mountedComponent;

  beforeEach(() => {
    resetSettingsViewHarness();
    mountedComponent = null;
  });

  afterEach(async () => {
    mountedComponent = await cleanupSettingsViewHarness(mountedComponent);
  });

  async function openSettings(backend, props = {}) {
    rpcMock.mockImplementation(backend);
    mountedComponent = mount(SettingsView, { target: document.body, props });
    flushSync();
    await openChannelsPanel();
    await waitForCondition(() => buttonByAriaLabel('Edit channel test-bot'));
  }

  function openBot() {
    buttonByAriaLabel('Edit channel test-bot').click();
    flushSync();
  }

  function chooseAgent() {
    const grants = buttonByAriaLabel(t('settings.channels.telegram.grants'));
    if (grants.getAttribute('aria-expanded') === 'false') {
      grants.click();
      flushSync();
    }
    openSimpleDropdown('channel-telegram-add-agent');
    selectSimpleOption('channel-telegram-add-agent', AGENT);
  }

  function confirmAgent() {
    buttonByText(t('settings.channels.telegram.grants.add')).click();
    flushSync();
  }

  function addAgent() {
    chooseAgent();
    confirmAgent();
  }

  async function saveEdit(numberOfWrites) {
    buttonByText('Save').click();
    await waitForCondition(() => grantUpdates().length === numberOfWrites);
    await waitForCondition(
      () => !buttonByAriaLabel('Edit channel test-bot').disabled,
    );
  }

  it('grants a selected Agent only its chosen chats and prunes removed chats', async () => {
    const backend = makeTelegramBackend();
    await openSettings(backend);

    buttonByAriaLabel('Edit channel other-channel').click();
    flushSync();
    expect(document.getElementById('channel-telegram-add-agent')).toBeNull();
    openBot();
    expect(grantCheckbox(FIRST_CHAT)).toBeUndefined();

    chooseAgent();
    expect(grantCheckbox(FIRST_CHAT).getAttribute('aria-checked')).toBe('true');
    expect(grantCheckbox(SECOND_CHAT).getAttribute('aria-checked')).toBe(
      'true',
    );
    grantCheckbox(SECOND_CHAT).click();
    flushSync();
    expect(buttonByText('Save')).toBeUndefined();
    expect(grantUpdates()).toEqual([]);
    confirmAgent();
    await saveEdit(1);
    expect(grantUpdates()[0]).toEqual({
      id: 'test-bot',
      telegram_grants: { 'assistant-work': [FIRST_CHAT] },
      telegram_grants_basis: 'a'.repeat(64),
    });
    expect(
      document.getElementById('channel-agent-select').textContent,
    ).toContain('Assistant');

    setInputValue(
      '#channel-allowed-chat-ids-input',
      [FIRST_CHAT, SECOND_CHAT, NEW_CHAT].join(', '),
    );
    expect(grantCheckbox(NEW_CHAT).getAttribute('aria-checked')).toBe('false');
    await saveEdit(2);
    expect(grantUpdates()[1]).toEqual({
      id: 'test-bot',
      allowed_chat_ids: [FIRST_CHAT, SECOND_CHAT, NEW_CHAT],
    });

    setInputValue(
      '#channel-allowed-chat-ids-input',
      [SECOND_CHAT, NEW_CHAT].join(', '),
    );
    expect(grantCheckbox(FIRST_CHAT)).toBeUndefined();
    await saveEdit(3);
    expect(grantUpdates()[2]).toEqual({
      id: 'test-bot',
      allowed_chat_ids: [SECOND_CHAT, NEW_CHAT],
    });

    setInputValue(
      '#channel-allowed-chat-ids-input',
      [FIRST_CHAT, SECOND_CHAT, NEW_CHAT].join(', '),
    );
    await saveEdit(4);
    expect(grantCheckbox(FIRST_CHAT)).toBeUndefined();
    const { channels } = await backend('channel.list');
    expect(
      channels.find(({ id }) => id === 'test-bot').telegram_grants,
    ).toEqual({});
  });

  it('requires saving a platform change to Telegram before adding grants', async () => {
    await openSettings(makeTelegramBackend());
    buttonByAriaLabel('Edit channel other-channel').click();
    flushSync();
    openSimpleDropdown('channel-platform-select');
    selectSimpleOption('channel-platform-select', 'Telegram');
    const addControl = () =>
      document.getElementById('channel-telegram-add-agent');
    expect(addControl().disabled).toBe(true);

    buttonByText('Save').click();
    await waitForCondition(() => addControl()?.disabled === false);
    expect(grantUpdates()).toEqual([
      { id: 'other-channel', platform: 'telegram' },
    ]);
  });

  it('creates a Telegram Channel with only the chats explicitly selected for the extra Agent', async () => {
    await openSettings(makeTelegramBackend());
    buttonByText('Add channel').click();
    flushSync();
    buttonByAriaLabel(t('settings.telegram.manual')).click();
    flushSync();
    setInputValue('#channel-id-input', 'new-test-bot');
    openSimpleDropdown('channel-agent-select');
    selectSimpleOption('channel-agent-select', 'Assistant');
    setInputValue('#channel-token-env-input', 'ONLY_FOR_TESTS');
    setInputValue(
      '#channel-allowed-chat-ids-input',
      [FIRST_CHAT, SECOND_CHAT].join(', '),
    );
    expect(grantCheckbox(FIRST_CHAT)).toBeUndefined();

    chooseAgent();
    grantCheckbox(FIRST_CHAT).click();
    flushSync();
    confirmAgent();
    submitChannelForm();
    await waitForCondition(() =>
      buttonByAriaLabel('Edit channel new-test-bot'),
    );
    const createCall = rpcMock.mock.calls.find(
      ([method]) => method === 'channel.create',
    );
    expect(createCall[1]).toMatchObject({
      id: 'new-test-bot',
      agent_id: 'assistant',
      allowed_chat_ids: [FIRST_CHAT, SECOND_CHAT],
      telegram_grants: { 'assistant-work': [SECOND_CHAT] },
    });
    expect(createCall[1]).not.toHaveProperty('telegram_grants_basis');
  });

  it.each([
    { when: 'before', concurrent: null },
    { when: 'after', concurrent: null },
    { when: 'before', concurrent: { token_env_var: 'OTHER_BOT' } },
    { when: 'before', concurrent: { allowed_chat_ids: [SECOND_CHAT] } },
  ])(
    'checks a grant drafted $when allowing a blocked chat (concurrent edit: $concurrent)',
    async ({ when, concurrent }) => {
      const backend = makeTelegramBackend({
        'test-bot': {
          denied_chats: [
            {
              chat_id: NEW_CHAT,
              kind: 'direct',
              display_name: 'Guest',
              count: 1,
            },
          ],
        },
      });
      const refresh = Promise.withResolvers();
      let reads = 0;
      const onToast = vi.fn();
      await openSettings(
        async (method, params) => {
          if (method === 'channel.list' && ++reads === 2) await refresh.promise;
          return backend(method, params);
        },
        { onToast },
      );
      openBot();
      chooseAgent();
      if (when !== 'after') confirmAgent();
      if (concurrent) {
        await backend('channel.update', { id: 'test-bot', ...concurrent });
      }
      buttonByAriaLabel(`Allow chat ${NEW_CHAT}`).click();
      if (concurrent) {
        refresh.resolve();
        await waitForCondition(
          () =>
            reads === 2 && !buttonByAriaLabel('Edit channel test-bot').disabled,
        );
        expect(onToast).toHaveBeenCalledWith(
          expect.objectContaining({
            message: t('settings.channels.telegram.grants.conflict'),
            variant: 'error',
          }),
        );
        expect(grantCheckbox(FIRST_CHAT)).toBeUndefined();
        expect(buttonByText('Save')).toBeUndefined();
        const { channels } = await backend('channel.list');
        expect(channels.find(({ id }) => id === 'test-bot')).toMatchObject({
          allowed_chat_ids: concurrent.allowed_chat_ids ?? [
            FIRST_CHAT,
            SECOND_CHAT,
          ],
          telegram_grants: {},
        });
        return;
      }
      try {
        await waitForCondition(() => reads === 2);
        if (when === 'after') {
          // A pending selection used the old list. Re-select against the saved one.
          expect(grantCheckbox(FIRST_CHAT)).toBeUndefined();
          addAgent();
        }
        expect(grantCheckbox(NEW_CHAT).getAttribute('aria-checked')).toBe(
          when === 'after' ? 'true' : 'false',
        );
      } finally {
        refresh.resolve();
      }
      await saveEdit(2);
      expect(grantUpdates()[1]).toEqual({
        id: 'test-bot',
        telegram_grants: {
          'assistant-work':
            when === 'after'
              ? [FIRST_CHAT, SECOND_CHAT, NEW_CHAT]
              : [FIRST_CHAT, SECOND_CHAT],
        },
        telegram_grants_basis: 'b'.repeat(64),
      });
    },
  );

  it('rejects a stale grant using the basis the operator saw and reloads without replaying it', async () => {
    const backend = makeTelegramBackend();
    const props = reactiveProps({
      channelsRefreshToken: 0,
      onToast: vi.fn(),
    });
    const refresh = Promise.withResolvers();
    let listReads = 0;

    await openSettings(async (method, params) => {
      if (method === 'channel.list' && ++listReads === 2) await refresh.promise;
      return backend(method, params);
    }, props);
    openBot();
    props.channelsRefreshToken += 1;
    flushSync();
    await waitForCondition(() => listReads === 2);

    addAgent();
    await backend('channel.update', {
      id: 'test-bot',
      allowed_chat_ids: [FIRST_CHAT, SECOND_CHAT, NEW_CHAT],
    });
    refresh.resolve();
    await waitForCondition(() => grantCheckbox(NEW_CHAT));
    expect(grantCheckbox(NEW_CHAT).getAttribute('aria-checked')).toBe('false');

    await saveEdit(1);
    expect(grantUpdates()[0]).toEqual({
      id: 'test-bot',
      telegram_grants: { 'assistant-work': [FIRST_CHAT, SECOND_CHAT] },
      telegram_grants_basis: 'a'.repeat(64),
    });
    expect(props.onToast).toHaveBeenCalledWith(
      expect.objectContaining({
        message: t('settings.channels.telegram.grants.conflict'),
        variant: 'error',
      }),
    );
    expect(grantCheckbox(FIRST_CHAT)).toBeUndefined();
    expect(buttonByText('Save')).toBeUndefined();

    addAgent();
    await saveEdit(2);
    expect(grantUpdates()[1]).toEqual({
      id: 'test-bot',
      telegram_grants: {
        'assistant-work': [FIRST_CHAT, SECOND_CHAT, NEW_CHAT],
      },
      telegram_grants_basis: 'b'.repeat(64),
    });

    buttonByAriaLabel(
      t('settings.channels.telegram.grants.remove', { agent: AGENT }),
    ).click();
    flushSync();
    await saveEdit(3);
    expect(grantUpdates()[2]).toEqual({
      id: 'test-bot',
      telegram_grants: {},
      telegram_grants_basis: 'c'.repeat(64),
    });
  });
});
