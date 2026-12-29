// @vitest-environment jsdom

import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { flushSync, mount } from 'svelte';

import { ApiClientError } from '../../lib/apiErrors.js';
import { t } from '../../lib/i18n.js';
import { reactiveProps } from './reactiveProps.support.svelte.js';
import {
  agentsPayload,
  buttonByAriaLabel,
  buttonByText,
  channelConfig,
  cleanupSettingsViewHarness,
  confirmChannelDialog,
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
const { DEFAULT_AUTOSAVE_DEBOUNCE_MS } = await import('../../lib/autosave.js');

function callsTo(method) {
  return rpcMock.mock.calls.filter((call) => call[0] === method);
}

function waitForCall(method, params) {
  return waitForCondition(() =>
    callsTo(method).some(([, actual]) =>
      Object.entries(params).every(([key, value]) => actual?.[key] === value),
    ),
  );
}

describe('SettingsView Channels', () => {
  let mountedComponent;

  beforeEach(() => {
    resetSettingsViewHarness();
    mountedComponent = null;
  });

  afterEach(async () => {
    mountedComponent = await cleanupSettingsViewHarness(mountedComponent);
  });

  async function openChannels(options, props = {}) {
    rpcMock.mockImplementation(createSettingsRpcMock(options));
    mountedComponent = mount(SettingsView, { target: document.body, props });
    flushSync();
    await openChannelsPanel();
  }

  function openManualTelegramForm() {
    buttonByText('Add channel').click();
    flushSync();
    buttonByAriaLabel(t('settings.telegram.manual')).click();
    flushSync();
  }

  it('starts guided Telegram setup without requiring a Channel ID, Agent or variable', async () => {
    const backend = createSettingsRpcMock({});
    rpcMock.mockImplementation(async (method, params) => {
      if (method === 'channel.telegram.setup') {
        return { setup_id: 'setup', mode: params.mode, phase: 'token' };
      }
      if (method === 'channel.telegram.step' && params.action === 'cancel') {
        return { phase: 'cancelled' };
      }
      if (method === 'channel.telegram.step' && params.action === 'token') {
        await backend('channel.create', channelConfig('existing'));
        return {
          phase: 'done',
          channel_id: 'existing',
          result: 'already_connected',
        };
      }
      return backend(method, params);
    });
    mountedComponent = mount(SettingsView, { target: document.body });
    flushSync();
    await openChannelsPanel();
    buttonByText('Add channel').click();
    flushSync();
    expect(document.getElementById('channel-id-input')).toBeNull();
    expect(document.getElementById('channel-agent-select')).toBeNull();
    expect(document.getElementById('channel-token-env-input')).toBeNull();
    buttonByText(t('telegram.setup.connect')).click();
    await vi.dynamicImportSettled();
    await waitForCondition(() =>
      document.querySelector('.modal-body input[type="password"]'),
    );
    expect(callsTo('channel.telegram.setup')[0][1]).toEqual({
      mode: 'connect',
    });
    confirmChannelDialog(t('common.cancel'));
    await waitForCondition(() => !document.querySelector('.modal-footer'));
    expect(buttonByAriaLabel(t('settings.telegram.manual'))).toBeTruthy();

    // Completing a new attempt refreshes the list and closes the create form.
    buttonByText(t('telegram.setup.connect')).click();
    const token = '.modal-body input[type="password"]';
    await waitForCondition(() => document.querySelector(token));
    setInputValue(token, 'test-only');
    confirmChannelDialog(t('telegram.setup.checkToken'));
    await waitForCondition(() => buttonByText(t('common.close')));
    confirmChannelDialog(t('common.close'));
    await waitForCondition(() => buttonByAriaLabel('Edit channel existing'));
    expect(buttonByAriaLabel(t('settings.telegram.manual'))).toBeUndefined();
    expect(callsTo('channel.create')).toHaveLength(0);
  });

  it('manages the selected bot by name and removes only a confirmed chat by ID', async () => {
    const group = '-1009007199254740993';
    const previousDirectory = Promise.withResolvers();
    const backend = createSettingsRpcMock({
      channels: [
        channelConfig('first', { allowed_chat_ids: ['10'] }),
        channelConfig('work', {
          telegram_username: 'WorkBot',
          allowed_chat_ids: ['10', group],
          telegram_grants: { 'assistant-work': [group] },
        }),
      ],
      channelStatuses: { work: { running: true } },
      channelAccess: {
        work: { groups: [{ access_scope_id: group, participants: [] }] },
      },
    });
    rpcMock.mockImplementation(async (method, params) => {
      if (method === 'channel.telegram.directory') {
        if (params.id === 'first') return previousDirectory.promise;
        return {
          id: params.id,
          chats: [
            { chat_id: '10', kind: 'direct', name: 'Alice', username: 'alice' },
            { chat_id: group, kind: 'group', name: 'Team' },
          ],
        };
      }
      if (method === 'channel.telegram.setup') {
        return { setup_id: 'setup', mode: params.mode, phase: 'expired' };
      }
      if (method === 'channel.telegram.revoke') {
        await backend('channel.update', {
          id: params.id,
          allowed_chat_ids: [group],
        });
        return { ...params, removed: true };
      }
      return backend(method, params);
    });
    mountedComponent = mount(SettingsView, { target: document.body });
    flushSync();
    await openChannelsPanel();
    expect(document.body.textContent).toContain('@WorkBot');
    expect(callsTo('channel.telegram.directory')).toHaveLength(0);
    buttonByAriaLabel('Edit channel first').click();
    await waitForCall('channel.telegram.directory', { id: 'first' });
    expect(buttonByText(t('telegram.setup.invite')).disabled).toBe(true);
    buttonByAriaLabel('Edit channel work').click();
    const removeAlice = () =>
      buttonByAriaLabel(
        t('settings.telegram.revokeAria', { chat: 'Alice · @alice' }),
      );
    await waitForCondition(removeAlice);
    previousDirectory.resolve({ chats: [{ chat_id: '10', name: 'Old name' }] });
    expect(callsTo('channel.telegram.directory').map(([, p]) => p)).toEqual([
      { id: 'first' },
      { id: 'work' },
    ]);
    expect(
      document.querySelector('.s-channel-access-group-title').textContent,
    ).toContain('Team');
    expect(
      buttonByAriaLabel(
        t('settings.channels.telegram.grants.chat', {
          agent: 'Assistant Work',
          chatId: 'Team',
        }),
      ),
    ).toBeTruthy();
    for (const mode of ['invite', 'group', 'rotate', 'connect']) {
      buttonByText(t('telegram.setup.' + mode)).click();
      await vi.dynamicImportSettled();
      await waitForCondition(() => document.querySelector('.modal-footer'));
      expect(callsTo('channel.telegram.setup').at(-1)[1]).toEqual(
        mode === 'connect' ? { mode } : { mode, id: 'work' },
      );
      confirmChannelDialog(t('common.close'));
      await waitForCondition(() => !document.querySelector('.modal-footer'));
    }
    removeAlice().click();
    await waitForCondition(() => document.querySelector('.modal-footer'));
    expect(document.querySelector('.modal-body').textContent).toContain(
      '@WorkBot',
    );
    expect(callsTo('channel.telegram.revoke')).toHaveLength(0);
    confirmChannelDialog(t('common.remove'));
    await waitForCondition(() => !document.querySelector('.modal-footer'));
    expect(callsTo('channel.telegram.revoke')[0][1]).toEqual({
      id: 'work',
      chat_id: '10',
    });
    expect(
      document.getElementById('channel-allowed-chat-ids-input').value,
    ).toBe(group);
    expect(document.querySelector('.telegram-chats').textContent).toContain(
      'Team',
    );
    expect(removeAlice()).toBeUndefined();
  });

  it('retries a failed channel list and shows row status without per-channel reads until disclosure', async () => {
    let listFailure = new Error('channels offline');
    const backend = createSettingsRpcMock({
      channels: [
        channelConfig('tg-assistant', { agent_id: 'assistant' }),
        channelConfig('tg-work', {
          agent_id: 'assistant-work',
          enabled: false,
          dm_scope: 'main',
        }),
      ],
      channelStatuses: {
        'tg-assistant': { running: true, enabled: true },
        'tg-work': { running: false, enabled: false },
      },
    });
    rpcMock.mockImplementation((method, params) => {
      if (method === 'channel.list' && listFailure) {
        const error = listFailure;
        listFailure = null;
        return Promise.reject(error);
      }
      return backend(method, params);
    });
    mountedComponent = mount(SettingsView, { target: document.body });
    flushSync();
    await openChannelsPanel();
    const section = document.querySelector(
      '[data-settings-section="channels"]',
    );
    await waitForCondition(() => section.querySelector('[role="alert"]'));
    const alert = section.querySelector('[role="alert"]');
    expect(alert.textContent).toContain('channels offline');

    Array.from(alert.querySelectorAll('button'))
      .find((button) => button.textContent.trim() === t('common.retry'))
      .click();
    await waitForCondition(() => document.body.textContent.includes('tg-work'));
    expect(section.querySelector('[role="alert"]')).toBeNull();
    expect(document.body.textContent).toContain('tg-assistant');
    expect(callsTo('channel.list')).toHaveLength(2);
    expect(callsTo('channel.access.get')).toHaveLength(0);
    expect(document.querySelector('.s-channel-card').textContent).toContain(
      t('settings.channels.running'),
    );
    buttonByAriaLabel('Edit channel tg-assistant').click();
    await waitForCall('channel.access.get', { id: 'tg-assistant' });
    expect(callsTo('channel.access.get')).toHaveLength(1);
    expect(
      Array.from(
        document.querySelectorAll('[data-settings-section="channels"] button'),
      ).some((button) => button.textContent.trim() === 'Refresh'),
    ).toBe(false);
  });

  it('drops an access read failure after disposing the channel panel', async () => {
    const onToast = vi.fn();
    const reading = Promise.withResolvers();
    const backend = createSettingsRpcMock({
      channels: [channelConfig('tg-assistant')],
    });
    rpcMock.mockImplementation((method, params) =>
      method === 'channel.access.get'
        ? reading.promise
        : backend(method, params),
    );
    mountedComponent = mount(SettingsView, {
      target: document.body,
      props: { onToast },
    });
    flushSync();
    await openChannelsPanel();
    buttonByAriaLabel('Edit channel tg-assistant').click();
    await waitForCall('channel.access.get', { id: 'tg-assistant' });
    mountedComponent = await cleanupSettingsViewHarness(mountedComponent);
    reading.reject(new Error('obsolete access failure'));
    await new Promise((resolve) => setTimeout(resolve, 0));
    expect(onToast).not.toHaveBeenCalled();
  });

  it('shows durable group participants and updates identity and roles', async () => {
    await openChannels({
      channels: [channelConfig('tg-assistant')],
      channelAccess: {
        'tg-assistant': {
          channel_id: 'tg-assistant',
          self_user_id: null,
          groups: [
            {
              access_scope_id: '-100',
              admin_user_ids: [],
              participants: [
                {
                  user_id: '50',
                  display_name: 'Alice',
                  last_seen_at: '2026-07-30T10:00:00+00:00',
                  role: 'member',
                },
                {
                  user_id: '51',
                  display_name: 'Bob',
                  last_seen_at: '2026-07-30T10:01:00+00:00',
                  role: 'member',
                },
              ],
            },
          ],
        },
      },
    });

    buttonByAriaLabel('Edit channel tg-assistant').click();
    await waitForCall('channel.access.get', { id: 'tg-assistant' });
    buttonByAriaLabel(t('settings.channels.access.title')).click();
    await waitForCondition(() =>
      document.querySelector('.s-channel-access-group-title'),
    );
    expect(
      document.querySelector('.s-channel-access-group-title').textContent,
    ).toContain('-100');
    const rows = Array.from(
      document.querySelectorAll('.s-channel-access-row'),
    ).map((row) => row.textContent);
    expect(rows).toEqual([
      expect.stringMatching(/Alice[\s\S]*50/u),
      expect.stringMatching(/Bob[\s\S]*51/u),
    ]);

    buttonByAriaLabel('Use Alice as own identity').click();
    await waitForCall('channel.identity.set', {
      id: 'tg-assistant',
      user_id: '50',
    });
    const aliceIdentity = () => buttonByAriaLabel('Use Alice as own identity');
    await waitForCondition(
      () =>
        aliceIdentity().textContent.trim() === t('settings.channels.access.me'),
    );
    expect(aliceIdentity().disabled).toBe(true);
    expect(buttonByAriaLabel('Make Alice a member').disabled).toBe(true);

    buttonByAriaLabel('Make Bob an admin').click();
    await waitForCall('channel.admin.grant', {
      access_scope_id: '-100',
      user_id: '51',
    });
    await waitForCondition(() => buttonByAriaLabel('Make Bob a member'));

    buttonByAriaLabel('Make Bob a member').click();
    await waitForCall('channel.admin.revoke', {
      access_scope_id: '-100',
      user_id: '51',
    });
  });

  it('edits the Channel member default and group overrides with inheritance', async () => {
    await openChannels({
      channels: [channelConfig('tg-assistant')],
      tools: [
        { name: 'web_search', activation: 'configurable' },
        { name: 'web_fetch', activation: 'configurable' },
        { name: 'read', activation: 'configurable' },
      ],
      channelAccess: {
        'tg-assistant': {
          channel_id: 'tg-assistant',
          self_user_id: null,
          member_tools: {
            mode: 'selected',
            allowed: ['web_search', 'web_fetch'],
          },
          groups: [
            {
              access_scope_id: '-100',
              participants: [],
              admin_user_ids: [],
              member_tools: null,
            },
          ],
        },
      },
    });
    buttonByAriaLabel('Edit channel tg-assistant').click();
    flushSync();
    buttonByAriaLabel(t('settings.channels.access.title')).click();
    const editor = (scope) =>
      document.querySelector(`[data-member-tools-scope="${scope}"]`);
    await waitForCondition(() => editor('-100'));
    expect(editor('-100').textContent).toContain(
      t('settings.channels.memberTools.inherited'),
    );
    expect(editor('-100').textContent).toContain('web_search');
    const choose = (scope, label) => {
      const id = editor(scope).querySelector(
        'button[aria-haspopup="listbox"]',
      ).id;
      openSimpleDropdown(id);
      selectSimpleOption(id, label);
    };
    choose('-100', t('settings.channels.memberTools.none'));
    await waitForCondition(
      () => callsTo('channel.member_tools.set').length === 1,
    );
    expect(callsTo('channel.member_tools.set')[0][1]).toEqual({
      id: 'tg-assistant',
      access_scope_id: '-100',
      policy: { mode: 'none' },
    });
    choose('default', t('settings.channels.memberTools.all'));
    await waitForCondition(
      () => callsTo('channel.member_tools.set').length === 2,
    );
    expect(callsTo('channel.member_tools.set')[1][1]).toEqual({
      id: 'tg-assistant',
      policy: { mode: 'all' },
    });
    expect(editor('-100').textContent).not.toContain(
      t('settings.channels.memberTools.all'),
    );
    // The Channel default is the group's option marked "(default)".
    choose(
      '-100',
      t('common.defaultOption', {
        label: t('settings.channels.memberTools.all'),
      }),
    );
    await waitForCondition(
      () => callsTo('channel.member_tools.set').length === 3,
    );
    expect(callsTo('channel.member_tools.set')[2][1].policy).toBeNull();
    await waitForCondition(() =>
      editor('-100').textContent.includes(
        t('settings.channels.memberTools.all'),
      ),
    );
    choose('-100', t('settings.channels.memberTools.selected'));
    await waitForCondition(() =>
      editor('-100').querySelector('[data-tool-name="read"]'),
    );
    editor('-100').querySelector('[data-tool-name="read"]').click();
    await waitForCondition(() =>
      callsTo('channel.member_tools.set').some(([, params]) =>
        params.policy?.allowed?.includes('read'),
      ),
    );
    expect(editor('-100').textContent).toContain(
      t('settings.channels.memberTools.custom'),
    );
    expect(callsTo('channel.update')).toHaveLength(0);
  });

  it('keeps newer member Tool choices during a slow save and retains failed edits for retry', async () => {
    const backend = createSettingsRpcMock({
      channels: [channelConfig('tg-assistant')],
      channelAccess: {
        'tg-assistant': {
          channel_id: 'tg-assistant',
          self_user_id: null,
          member_tools: {
            mode: 'selected',
            allowed: ['web_search', 'web_fetch'],
          },
          groups: [],
        },
      },
    });
    let finish;
    let delay = true;
    let failure = false;
    rpcMock.mockImplementation(async (method, params) => {
      if (method === 'channel.member_tools.set') {
        if (delay) {
          delay = false;
          await new Promise((resolve) => {
            finish = resolve;
          });
        }
        if (failure) throw new Error('save refused');
      }
      return backend(method, params);
    });
    mountedComponent = mount(SettingsView, { target: document.body });
    flushSync();
    await openChannelsPanel();
    buttonByAriaLabel('Edit channel tg-assistant').click();
    const editor = () =>
      document.querySelector('[data-member-tools-scope="default"]');
    await waitForCondition(editor);
    const choose = (label) => {
      const id = editor().querySelector('button[aria-haspopup="listbox"]').id;
      openSimpleDropdown(id);
      selectSimpleOption(id, label);
    };
    choose(t('settings.channels.memberTools.none'));
    await waitForCondition(() => finish);
    choose(t('settings.channels.memberTools.all'));
    finish();
    await waitForCondition(
      () => callsTo('channel.member_tools.set').length === 2,
    );
    expect(
      callsTo('channel.member_tools.set').map(
        ([, params]) => params.policy.mode,
      ),
    ).toEqual(['none', 'all']);
    await waitForCondition(() =>
      editor().textContent.includes(t('settings.channels.memberTools.all')),
    );
    failure = true;
    choose(t('settings.channels.memberTools.none'));
    await waitForCondition(() => editor().querySelector('.save-status button'));
    expect(editor().textContent).toContain(
      t('settings.channels.memberTools.none'),
    );
    failure = false;
    editor().querySelector('.save-status button').click();
    await waitForCondition(
      () => callsTo('channel.member_tools.set').length === 4,
    );
    await waitForCondition(
      () => !editor().querySelector('.save-status button'),
    );
  });

  it('keeps independent scope saves when their replies arrive out of order', async () => {
    const backend = createSettingsRpcMock({
      channels: [channelConfig('tg-assistant')],
      channelAccess: {
        'tg-assistant': {
          channel_id: 'tg-assistant',
          self_user_id: null,
          member_tools: {
            mode: 'selected',
            allowed: ['web_search', 'web_fetch'],
          },
          groups: [
            {
              access_scope_id: '-100',
              participants: [],
              admin_user_ids: [],
              member_tools: null,
            },
          ],
        },
      },
    });
    let finishDefault;
    rpcMock.mockImplementation(async (method, params) => {
      const result = await backend(method, params);
      if (method === 'channel.member_tools.set' && !params.access_scope_id) {
        await new Promise((resolve) => {
          finishDefault = resolve;
        });
      }
      return result;
    });
    mountedComponent = mount(SettingsView, { target: document.body });
    flushSync();
    await openChannelsPanel();
    buttonByAriaLabel('Edit channel tg-assistant').click();
    const editor = (scope) =>
      document.querySelector(`[data-member-tools-scope="${scope}"]`);
    await waitForCondition(() => editor('-100'));
    const choose = (scope, label) => {
      const id = editor(scope).querySelector(
        'button[aria-haspopup="listbox"]',
      ).id;
      openSimpleDropdown(id);
      selectSimpleOption(id, label);
    };
    choose('default', t('settings.channels.memberTools.none'));
    await waitForCondition(() => finishDefault);
    choose('-100', t('settings.channels.memberTools.all'));
    await waitForCondition(
      () => callsTo('channel.member_tools.set').length === 2,
    );
    await waitForCondition(() =>
      editor('-100').textContent.includes(t('common.saved')),
    );
    finishDefault();
    await waitForCondition(() =>
      editor('default').textContent.includes(t('common.saved')),
    );
    expect(editor('-100').textContent).toContain(
      t('settings.channels.memberTools.all'),
    );
    expect(editor('-100').textContent).toContain(
      t('settings.channels.memberTools.custom'),
    );
    expect(callsTo('channel.member_tools.set')).toHaveLength(2);
  });

  it('defers an external channel reload while a new channel form is open, not for an open row', async () => {
    const props = reactiveProps({ channelsRefreshToken: 0 });
    await openChannels(
      {
        channels: [
          channelConfig('tg-assistant', { allowed_chat_ids: ['12345'] }),
        ],
      },
      props,
    );
    const initialListCalls = callsTo('channel.list').length;

    openManualTelegramForm();
    setInputValue('#channel-id-input', 'tg-new');
    // A stray click on a row keeps the new Channel form.
    document.querySelector('.s-channel-card .s-entity__head').click();
    flushSync();
    expect(document.querySelector('#channel-id-input').value).toBe('tg-new');
    props.channelsRefreshToken += 1;
    flushSync();
    await Promise.resolve();
    expect(callsTo('channel.list')).toHaveLength(initialListCalls);

    buttonByText('Cancel').click();
    flushSync();
    await waitForCondition(
      () => callsTo('channel.list').length === initialListCalls + 1,
    );

    const disclosure = buttonByAriaLabel('Edit channel tg-assistant');
    disclosure.click();
    flushSync();
    // Another accessor revoked this chat. The open, clean form follows it.
    await rpcMock('channel.update', {
      id: 'tg-assistant',
      allowed_chat_ids: [],
    });
    props.channelsRefreshToken += 1;
    flushSync();
    await waitForCondition(
      () => callsTo('channel.list').length === initialListCalls + 2,
    );
    expect(disclosure.getAttribute('aria-expanded')).toBe('true');
    await waitForCondition(
      () =>
        document.querySelector('#channel-allowed-chat-ids-input')?.value === '',
    );

    // An invalidation deferred by a dirty form must also survive its save:
    // this editor owns only the token field, not the Agent or access rules.
    setInputValue('#channel-token-env-input', 'TELEGRAM_BOT_TOKEN_UPDATED');
    await rpcMock('channel.update', {
      id: 'tg-assistant',
      agent_id: 'assistant-work',
      allowed_chat_ids: ['67890'],
    });
    props.channelsRefreshToken += 1;
    flushSync();
    buttonByText('Save').click();
    await waitForCall('channel.update', {
      token_env_var: 'TELEGRAM_BOT_TOKEN_UPDATED',
    });
    expect(callsTo('channel.update').at(-1)[1]).toEqual({
      id: 'tg-assistant',
      token_env_var: 'TELEGRAM_BOT_TOKEN_UPDATED',
    });
    await waitForCondition(
      () =>
        document.querySelector('#channel-allowed-chat-ids-input')?.value ===
        '67890',
    );
    expect(
      document.getElementById('channel-agent-select').textContent,
    ).toContain('Assistant Work');
  });

  it.each(['success', 'failure'])(
    'keeps a saved channel state when an older list settles with %s',
    async (outcome) => {
      const props = reactiveProps({ channelsRefreshToken: 0 });
      const backend = createSettingsRpcMock({
        channels: [channelConfig('tg-assistant')],
      });
      let lists = 0;
      let settleOldList;
      rpcMock.mockImplementation(async (method, params) => {
        if (method === 'channel.list' && ++lists === 2) {
          const snapshot = structuredClone(await backend(method, params));
          return new Promise((resolve, reject) => {
            settleOldList = () =>
              outcome === 'success'
                ? resolve(snapshot)
                : reject(new Error('obsolete list failure'));
          });
        }
        return backend(method, params);
      });
      mountedComponent = mount(SettingsView, { target: document.body, props });
      flushSync();
      await openChannelsPanel();
      props.channelsRefreshToken += 1;
      flushSync();
      await waitForCondition(() => settleOldList);

      buttonByAriaLabel('Enable channel tg-assistant').click();
      await waitForCondition(
        () =>
          buttonByAriaLabel('Enable channel tg-assistant').getAttribute(
            'aria-checked',
          ) === 'false',
      );
      settleOldList();
      // Let the older promise finish, including its stale error path.
      await new Promise((resolve) => setTimeout(resolve, 0));
      flushSync();
      expect(lists).toBe(3);
      expect(
        buttonByAriaLabel('Enable channel tg-assistant').getAttribute(
          'aria-checked',
        ),
      ).toBe('false');
      expect(document.body.textContent).not.toContain('obsolete list failure');
      expect(buttonByText('Add channel').disabled).toBe(false);
    },
  );

  it('names the Agents anew after an Agent change and keeps a new channel form', async () => {
    const agents = agentsPayload();
    const props = reactiveProps({ agentsRefreshToken: 0 });
    await openChannels(
      { channels: [channelConfig('tg-assistant')], agents },
      props,
    );
    openManualTelegramForm();
    setInputValue('#channel-id-input', 'tg-new');
    openSimpleDropdown('channel-agent-select');
    selectSimpleOption('channel-agent-select', 'Assistant');

    agents[0] = { ...agents[0], name: 'Front Desk' };
    props.agentsRefreshToken += 1;
    flushSync();
    await waitForCondition(() =>
      document
        .querySelector('.s-channel-card .s-row-desc')
        .textContent.includes('Front Desk'),
    );

    expect(
      document
        .getElementById('channel-agent-select')
        .querySelector('.dropdown-primitive__trigger-label')
        .textContent.trim(),
    ).toBe('Front Desk');
    expect(document.querySelector('#channel-id-input').value).toBe('tg-new');
  });

  it('lists denied chats and allows one from the channel card', async () => {
    await openChannels({
      channels: [
        channelConfig('tg-assistant', {
          allowed_chat_ids: [12345],
          telegram_grants: { 'assistant-work': ['12345'] },
          telegram_grants_basis: 'a'.repeat(64),
        }),
      ],
      channelStatuses: {
        'tg-assistant': {
          running: true,
          enabled: true,
          denied_chats: [
            {
              chat_id: '99999',
              kind: 'direct',
              display_name: 'Julian B.',
              last_seen_at: '2026-07-05T12:00:00+00:00',
              count: 3,
            },
          ],
        },
      },
    });

    await waitForCondition(() => document.querySelector('.s-channel-denied'));
    const denied = document.querySelector('.s-channel-denied');
    expect(denied.textContent).toContain(t('settings.channels.denied.title'));
    const rows = denied.querySelectorAll('.s-channel-denied-row');
    expect(rows).toHaveLength(1);
    expect(rows[0].textContent).toContain('Julian B.');
    expect(rows[0].textContent).toContain('99999');

    // Allowing while the row is open must survive the form's next save.
    buttonByAriaLabel('Edit channel tg-assistant').click();
    flushSync();
    buttonByAriaLabel('Allow chat 99999').click();
    await waitForCondition(() => callsTo('channel.update').length > 0);
    expect(callsTo('channel.update')[0][1]).toEqual({
      id: 'tg-assistant',
      allowed_chat_ids: ['12345', '99999'],
      telegram_grants: { 'assistant-work': ['12345'] },
      telegram_grants_basis: 'a'.repeat(64),
    });
    await waitForCondition(
      () =>
        document.querySelector('#channel-allowed-chat-ids-input')?.value ===
        '12345, 99999',
    );
    setInputValue('#channel-token-env-input', 'TELEGRAM_BOT_TOKEN_UPDATED');
    buttonByText('Save').click();
    await waitForCall('channel.update', {
      token_env_var: 'TELEGRAM_BOT_TOKEN_UPDATED',
    });
    expect(callsTo('channel.update').at(-1)[1]).not.toHaveProperty(
      'allowed_chat_ids',
    );
    expect(
      document.querySelector('#channel-allowed-chat-ids-input').value,
    ).toBe('12345, 99999');
  });

  it('edits email authentication servers without reverting another account edit', async () => {
    await openChannels({
      channels: [
        channelConfig('mail', {
          platform: 'email',
          token_env_var: 'MAIL_PASSWORD',
          email: {
            address: 'bot@example.com',
            username: 'bot@example.com',
            imap_host: 'imap.example.com',
            imap_port: 993,
            smtp_host: 'smtp.example.com',
            smtp_port: 465,
            smtp_security: 'ssl',
            folders: ['INBOX'],
            require_sender_authentication: true,
            trusted_authserv_ids: [],
          },
        }),
      ],
    });
    buttonByAriaLabel('Edit channel mail').click();
    flushSync();
    const input = document.querySelector(
      '#channel-email_trusted_authserv_ids-input',
    );
    expect(input.getAttribute('aria-label')).toBe(
      t('settings.channels.email.trusted_authserv_ids'),
    );
    setInputValue(
      '#channel-email_trusted_authserv_ids-input',
      'mx.example.com',
    );
    await rpcMock('channel.update', {
      id: 'mail',
      email: {
        smtp_host: 'smtp.changed.example.com',
        require_sender_authentication: false,
      },
    });
    buttonByText('Save').click();
    await waitForCondition(() =>
      callsTo('channel.update').some(
        ([, params]) =>
          params.email?.trusted_authserv_ids?.[0] === 'mx.example.com',
      ),
    );
    expect(callsTo('channel.update').at(-1)[1]).toEqual({
      id: 'mail',
      email: { trusted_authserv_ids: ['mx.example.com'] },
    });
    await waitForCondition(
      () =>
        document.querySelector('#channel-smtp_host-input')?.value ===
        'smtp.changed.example.com',
    );
    expect(
      document.querySelector('#channel-email_trusted_authserv_ids-input'),
    ).toBe(input);
  });

  it('keeps exact watched folder names when adding or changing a folder', async () => {
    await openChannels({
      channels: [
        channelConfig('mail', {
          platform: 'email',
          token_env_var: 'MAIL_PASSWORD',
          email: {
            address: 'bot@example.com',
            imap_host: 'imap.example.com',
            smtp_host: 'smtp.example.com',
            folders: ['Team ', 'Invoices, paid'],
          },
        }),
      ],
    });
    buttonByAriaLabel('Edit channel mail').click();
    flushSync();
    const selector = '#channel-email_folders-input';
    const original = document.querySelector(selector).value;
    expect(original).toBe('Team \nInvoices, paid');
    setInputValue(selector, `${original}\nArchive`);
    buttonByText('Save').click();
    await waitForCondition(() => !buttonByText('Save'));
    expect(callsTo('channel.update')[0][1]).toEqual({
      id: 'mail',
      email: { folders: ['Team ', 'Invoices, paid', 'Archive'] },
    });
    expect(document.querySelector(selector).value).toBe(`${original}\nArchive`);
    setInputValue(selector, 'Team\nInvoices, paid\nArchive');
    buttonByText('Save').click();
    await waitForCondition(() => !buttonByText('Save'));
    expect(callsTo('channel.update')[1][1]).toEqual({
      id: 'mail',
      email: { folders: ['Team', 'Invoices, paid', 'Archive'] },
    });
  });

  it('rejects a stale mailbox grant and requires a fresh opt-in to the changed Channel', async () => {
    const oldBasis = 'a'.repeat(64);
    const newBasis = 'b'.repeat(64);
    const props = reactiveProps({ channelsRefreshToken: 0, onToast: vi.fn() });
    const backend = createSettingsRpcMock({
      channels: [
        channelConfig('mail', {
          platform: 'email',
          token_env_var: 'MAIL_PASSWORD',
          mailbox_grant_basis: oldBasis,
          email: {
            address: 'bot@example.com',
            imap_host: 'imap.example.com',
            smtp_host: 'smtp.example.com',
            folders: ['INBOX'],
          },
        }),
      ],
    });
    const refresh = Promise.withResolvers();
    let listReads = 0;
    const grants = () =>
      callsTo('channel.update').filter(
        ([, params]) => params.email?.mailbox_access === true,
      );
    rpcMock.mockImplementation(async (method, params) => {
      if (method === 'channel.list' && ++listReads === 2) await refresh.promise;
      if (
        method === 'channel.update' &&
        params.email?.mailbox_access === true &&
        params.mailbox_grant_basis !== newBasis
      ) {
        throw new ApiClientError(
          'channel_mailbox_grant_conflict',
          'Mailbox grant conflict',
        );
      }
      return backend(method, params);
    });
    mountedComponent = mount(SettingsView, { target: document.body, props });
    flushSync();
    await openChannelsPanel();
    buttonByAriaLabel('Edit channel mail').click();
    flushSync();

    // Begin a refresh while the editor is clean. It returns after the opt-in
    // and reveals an Agent change from another accessor.
    props.channelsRefreshToken += 1;
    flushSync();
    await waitForCondition(() => listReads === 2);
    const mailboxAccess = () =>
      buttonByAriaLabel(t('settings.channels.email.mailbox_access'));
    mailboxAccess().click();
    flushSync();
    setInputValue('#channel-email_folders-input', 'INBOX\nReports');
    await backend('channel.update', {
      id: 'mail',
      agent_id: 'assistant-work',
      mailbox_grant_basis: newBasis,
    });
    refresh.resolve();
    await waitForCondition(() =>
      document
        .getElementById('channel-agent-select')
        .textContent.includes('Assistant Work'),
    );

    buttonByText('Save').click();
    await waitForCondition(
      () => mailboxAccess().getAttribute('aria-checked') === 'false',
    );
    expect(grants().map(([, params]) => params)).toEqual([
      {
        id: 'mail',
        email: { mailbox_access: true, folders: ['INBOX', 'Reports'] },
        mailbox_grant_basis: oldBasis,
      },
    ]);
    expect(props.onToast).toHaveBeenCalledWith(
      expect.objectContaining({
        message: t('settings.channels.email.mailbox_access.conflict'),
        variant: 'error',
      }),
    );
    expect(document.querySelector('#channel-email_folders-input').value).toBe(
      'INBOX\nReports',
    );

    await waitForCondition(() => buttonByText('Save')?.disabled === false);
    buttonByText('Save').click();
    await waitForCondition(() => !buttonByText('Save'));
    expect(callsTo('channel.update').at(-1)[1]).toEqual({
      id: 'mail',
      email: { folders: ['INBOX', 'Reports'] },
    });
    expect(grants()).toHaveLength(1);

    mailboxAccess().click();
    flushSync();
    setInputValue('#channel-smtp_port-input', '587');
    expect(mailboxAccess().getAttribute('aria-checked')).toBe('false');
    mailboxAccess().click();
    flushSync();
    buttonByText('Save').click();
    await waitForCondition(() => grants().length === 2);
    expect(grants()[1][1]).toEqual({
      id: 'mail',
      email: { mailbox_access: true, smtp_port: 587 },
      mailbox_grant_basis: newBasis,
    });
    const saved = await backend('channel.list');
    expect(saved.channels[0]).toMatchObject({
      agent_id: 'assistant-work',
      email: { mailbox_access: true, smtp_port: 587 },
    });
    await waitForCondition(
      () => !buttonByAriaLabel('Edit channel mail').disabled,
    );

    // Switching off and back on before any save restores the saved grant.
    function restoreSavedGrant() {
      mailboxAccess().click();
      flushSync();
      mailboxAccess().click();
      flushSync();
    }
    restoreSavedGrant();
    setInputValue('#channel-email_folders-input', 'INBOX\nUpdates');
    buttonByText('Save').click();
    await waitForCondition(() => callsTo('channel.update').length === 4);
    expect(callsTo('channel.update')[3][1]).toEqual({
      id: 'mail',
      email: { folders: ['INBOX', 'Updates'] },
    });
    await waitForCondition(
      () => !buttonByAriaLabel('Edit channel mail').disabled,
    );

    restoreSavedGrant();
    await backend('channel.update', {
      id: 'mail',
      email: { mailbox_access: false },
    });
    props.channelsRefreshToken += 1;
    flushSync();
    await waitForCondition(
      () => mailboxAccess().getAttribute('aria-checked') === 'false',
    );
    setInputValue('#channel-email_folders-input', 'INBOX\nArchive');
    buttonByText('Save').click();
    await waitForCondition(() => callsTo('channel.update').length === 5);
    expect(callsTo('channel.update')[4][1]).toEqual({
      id: 'mail',
      email: { folders: ['INBOX', 'Archive'] },
    });
  });

  it('configures Extension platforms from the live catalog', async () => {
    await openChannels({
      channels: [
        channelConfig('team', {
          platform: 'matrix',
          token_env_var: '',
          settings: { homeserver: 'https://chat.example', retries: 2 },
        }),
      ],
      channelPlatforms: [
        {
          id: 'matrix',
          label: 'Matrix Chat',
          settings_schema: {
            type: 'object',
            additionalProperties: false,
            properties: {
              homeserver: { type: 'string', title: 'Homeserver' },
              retries: { type: 'integer', title: 'Retries' },
              rate: { type: 'number', title: 'Rate' },
              proxy: {
                type: 'object',
                required: ['host'],
                properties: { host: { type: 'string', title: 'Proxy host' } },
              },
            },
          },
        },
      ],
    });
    buttonByAriaLabel('Edit channel team').click();
    flushSync();
    expect(
      document.querySelector('#channel-platform-select').textContent,
    ).toContain('Matrix Chat');
    // Confirming the existing platform must not reset its saved configuration.
    openSimpleDropdown('channel-platform-select');
    selectSimpleOption('channel-platform-select', 'Matrix Chat');
    const retries = document.querySelector('input[aria-label="Retries"]');
    expect(retries.value).toBe('2');
    retries.value = '3';
    retries.dispatchEvent(new Event('input', { bubbles: true }));
    flushSync();
    const rate = document.querySelector('input[aria-label="Rate"]');
    rate.focus();
    setInputValue('input[aria-label="Rate"]', '1,5');
    expect(rate.value).toBe('1,5');
    rate.blur();
    flushSync();
    buttonByText('Save').click();
    await waitForCondition(() =>
      callsTo('channel.update').some(
        ([, params]) => params.settings?.retries === 3,
      ),
    );
    expect(callsTo('channel.update').at(-1)[1]).toEqual({
      id: 'team',
      settings: { homeserver: 'https://chat.example', retries: 3, rate: 1.5 },
    });
    await waitForCondition(() => !buttonByText('Add channel').disabled);
    buttonByText('Add channel').click();
    flushSync();
    openSimpleDropdown('channel-platform-select');
    selectSimpleOption('channel-platform-select', 'Matrix Chat');
    setInputValue('#channel-id-input', 'second');
    openSimpleDropdown('channel-agent-select');
    selectSimpleOption('channel-agent-select', 'Assistant');
    const json = document.querySelector(
      '.s-channel-form .s-channel-settings > details > textarea',
    );
    const editJson = (text) => {
      json.value = text;
      json.dispatchEvent(new Event('input', { bubbles: true }));
      flushSync();
    };
    json.closest('details').open = true;
    json.focus();
    editJson('{"rate":');
    expect(document.querySelector('input[aria-label="Rate"]').disabled).toBe(
      true,
    );
    editJson('{"rate":1.50}');
    expect(json.value).toBe('{"rate":1.50}');
    json.blur();
    flushSync();
    // Required fields of an omitted optional object must not block creation.
    document.querySelector('#channel-id-input').form.requestSubmit();
    await waitForCall('channel.create', { id: 'second', platform: 'matrix' });
    expect(callsTo('channel.create')[0][1]).not.toHaveProperty('token_env_var');
    expect(callsTo('channel.create')[0][1].settings).toEqual({ rate: 1.5 });
  });

  it('keeps an unavailable platform selected while editing its retained disabled Channel', async () => {
    await openChannels({
      channels: [
        channelConfig('team', {
          platform: 'matrix',
          enabled: false,
          token_env_var: '',
          settings: { homeserver: 'https://chat.example' },
        }),
      ],
      channelPlatforms: [],
    });
    buttonByAriaLabel('Edit channel team').click();
    flushSync();
    expect(
      document.querySelector('#channel-platform-select').textContent,
    ).toContain('matrix');
    setInputValue('#channel-allowed-chat-ids-input', 'room');
    buttonByText('Save').click();
    await waitForCondition(() => callsTo('channel.update').length === 1);
    expect(callsTo('channel.update')[0][1]).toEqual({
      id: 'team',
      allowed_chat_ids: ['room'],
    });
  });

  it('opts into full mailbox access without allowing senders and can turn it off', async () => {
    await openChannels({ channels: [] });

    buttonByText('Add channel').click();
    flushSync();
    const mailboxAccess = () =>
      buttonByAriaLabel(t('settings.channels.email.mailbox_access'));
    expect(mailboxAccess()).toBeUndefined();

    openSimpleDropdown('channel-platform-select');
    selectSimpleOption(
      'channel-platform-select',
      t('settings.channels.platform.email'),
    );
    setInputValue('#channel-id-input', 'mail');
    openSimpleDropdown('channel-agent-select');
    selectSimpleOption('channel-agent-select', 'Assistant');
    setInputValue('#channel-email_address-input', 'bot@example.com');
    setInputValue('#channel-imap_host-input', 'imap.example.com');
    setInputValue('#channel-smtp_host-input', 'smtp.example.com');
    setInputValue('#channel-token-env-input', 'MAIL_PASSWORD');

    expect(mailboxAccess().getAttribute('role')).toBe('switch');
    expect(mailboxAccess().getAttribute('aria-checked')).toBe('false');
    expect(
      document.getElementById(mailboxAccess().getAttribute('aria-describedby')),
    ).toBeTruthy();
    mailboxAccess().click();
    flushSync();
    expect(mailboxAccess().getAttribute('aria-checked')).toBe('true');
    openSimpleDropdown('channel-agent-select');
    selectSimpleOption('channel-agent-select', 'Assistant Work');
    expect(mailboxAccess().getAttribute('aria-checked')).toBe('false');
    mailboxAccess().click();
    flushSync();
    submitChannelForm();
    expect(document.querySelector('#channel-agent-select').disabled).toBe(true);
    expect(document.querySelector('#channel-imap_host-input').disabled).toBe(
      true,
    );
    expect(buttonByText('Cancel').disabled).toBe(true);

    await waitForCondition(() => buttonByAriaLabel('Edit channel mail'));
    expect(callsTo('channel.create')[0][1]).toMatchObject({
      id: 'mail',
      agent_id: 'assistant-work',
      allowed_chat_ids: [],
      email: { mailbox_access: true },
    });
    expect(callsTo('channel.create')[0][1]).not.toHaveProperty(
      'mailbox_grant_basis',
    );

    buttonByAriaLabel('Edit channel mail').click();
    flushSync();
    expect(mailboxAccess().getAttribute('aria-checked')).toBe('true');
    mailboxAccess().click();
    flushSync();
    setInputValue('#channel-smtp_port-input', '587');
    mailboxAccess().click();
    flushSync();
    buttonByText('Save').click();
    await waitForCall('channel.update', { id: 'mail' });
    await waitForCondition(() => !buttonByText('Save'));
    expect(callsTo('channel.update')[0][1]).toEqual({
      id: 'mail',
      email: { mailbox_access: true, smtp_port: 587 },
      mailbox_grant_basis: 'a'.repeat(64),
    });

    mailboxAccess().click();
    flushSync();
    buttonByText('Save').click();
    await waitForCondition(() => callsTo('channel.update').length === 2);
    expect(callsTo('channel.update')[1][1]).toEqual({
      id: 'mail',
      email: { mailbox_access: false },
    });
  });

  it('creates a channel from the inline form', async () => {
    await openChannels({ channels: [] });

    openManualTelegramForm();
    setInputValue('#channel-id-input', 'tg-new');
    openSimpleDropdown('channel-agent-select');
    selectSimpleOption('channel-agent-select', 'Assistant');
    openSimpleDropdown('channel-dm-scope-select');
    selectSimpleOption('channel-dm-scope-select', 'Main');
    setInputValue('#channel-token-env-input', 'TELEGRAM_BOT_TOKEN_TG_NEW');
    setInputValue('#channel-allowed-chat-ids-input', '12345, -100123');
    submitChannelForm();

    await waitForCondition(() => document.body.textContent.includes('tg-new'));
    expect(callsTo('channel.create')[0][1]).toMatchObject({
      id: 'tg-new',
      platform: 'telegram',
      agent_id: 'assistant',
      dm_scope: 'main',
      token_env_var: 'TELEGRAM_BOT_TOKEN_TG_NEW',
      allowed_chat_ids: ['12345', '-100123'],
    });
  });

  it('autosaves existing channel edits without closing the form, then disables and deletes after confirmation', async () => {
    await openChannels({
      channels: [channelConfig('tg-assistant', { agent_id: 'assistant' })],
    });
    await waitForCondition(() =>
      document.body.textContent.includes('tg-assistant'),
    );

    const disclosure = buttonByAriaLabel('Edit channel tg-assistant');
    disclosure.click();
    flushSync();
    expect(disclosure.getAttribute('aria-expanded')).toBe('true');
    vi.useFakeTimers();
    setInputValue('#channel-token-env-input', 'TELEGRAM_BOT_TOKEN_UPDATED');
    expect(callsTo('channel.update')).toHaveLength(0);
    await vi.advanceTimersByTimeAsync(DEFAULT_AUTOSAVE_DEBOUNCE_MS);
    vi.useRealTimers();
    expect(document.querySelector('#channel-token-env-input').value).toBe(
      'TELEGRAM_BOT_TOKEN_UPDATED',
    );
    await waitForCall('channel.update', {
      id: 'tg-assistant',
      token_env_var: 'TELEGRAM_BOT_TOKEN_UPDATED',
    });

    const enabled = buttonByAriaLabel('Enable channel tg-assistant');
    expect(enabled.getAttribute('aria-checked')).toBe('true');
    enabled.click();
    await waitForCall('channel.disable', { id: 'tg-assistant' });

    buttonByAriaLabel('Delete channel tg-assistant').click();
    flushSync();
    // The row action opens the shared ConfirmDialog; the delete RPC only fires
    // once it is confirmed.
    expect(callsTo('channel.delete')).toHaveLength(0);
    confirmChannelDialog('Delete');
    await waitForCall('channel.delete', { id: 'tg-assistant' });
  });
});
