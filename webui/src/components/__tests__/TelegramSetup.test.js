// @vitest-environment jsdom
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { flushSync, mount, unmount } from 'svelte';
import TelegramSetup from '../telegram/TelegramSetup.svelte';
import {
  startTelegramSetup,
  getTelegramSetup,
  advanceTelegramSetup,
} from '$lib/api.js';
import { t } from '$lib/i18n.js';
import { reactiveProps } from './reactiveProps.support.svelte.js';

vi.mock(
  'svelte',
  async () => import('../../../node_modules/svelte/src/index-client.js'),
);
vi.mock('$lib/api.js', () => ({
  startTelegramSetup: vi.fn(),
  getTelegramSetup: vi.fn(),
  advanceTelegramSetup: vi.fn(),
}));

const draft = {
  setup_id: 'draft',
  mode: 'connect',
  phase: 'token',
  agents: [{ id: 'alice', name: 'Alice', placement: { kind: 'chat' } }],
};
const pair = {
  ...draft,
  phase: 'pair',
  bot: { username: 'testbot' },
};
const link = 'https://t.me/testbot?start=private';
const review = {
  ...pair,
  phase: 'confirm',
  confirmation: 'match',
  contact: { name: 'Matt', username: 'matt', chat_id: '123', kind: 'direct' },
};

describe('Telegram setup', () => {
  let component;
  beforeEach(() => {
    vi.resetAllMocks();
    vi.useFakeTimers();
  });
  afterEach(async () => {
    if (component) await unmount(component);
    component = null;
    document.body.innerHTML = '';
    window.history.replaceState({}, '', '/');
    delete window.pywebview;
    vi.useRealTimers();
  });

  async function settle() {
    flushSync();
    await vi.advanceTimersByTimeAsync(0);
    flushSync();
  }
  async function open(options = {}) {
    const props = reactiveProps({
      onClose: vi.fn(),
      onDone: vi.fn(),
      ...options,
    });
    component = mount(TelegramSetup, { target: document.body, props });
    await settle();
    return props;
  }
  function button(key) {
    const result = [...document.querySelectorAll('button')].find(
      (item) => item.textContent.trim() === t(key),
    );
    expect(result, key).toBeTruthy();
    return result;
  }
  function enter(selector, value) {
    const field = document.querySelector(selector);
    field.value = value;
    field.dispatchEvent(new Event('input', { bubbles: true }));
    flushSync();
    return field;
  }

  it('uses a masked field, follows a private link to review and skips a sole Agent choice', async () => {
    startTelegramSetup.mockResolvedValue(draft);
    const props = await open();
    expect(startTelegramSetup).toHaveBeenCalledWith({ mode: 'connect' });
    expect(document.querySelector('[aria-haspopup="listbox"]')).toBeNull();
    const token = enter('input[type=password]', ' secret-token ');
    expect(token.autocomplete).toBe('off');
    advanceTelegramSetup.mockResolvedValueOnce(pair);
    getTelegramSetup.mockResolvedValueOnce({ ...pair, link });
    button('telegram.setup.checkToken').click();
    flushSync();
    expect(token.value).toBe('');
    expect(advanceTelegramSetup).toHaveBeenCalledWith({
      setup_id: 'draft',
      action: 'token',
      token: 'secret-token',
    });
    await settle();
    await vi.dynamicImportSettled();
    await settle();
    expect(document.querySelector('a').href).toBe(link);
    expect(document.querySelector('img').src).toMatch(/^data:image\/gif/);
    getTelegramSetup.mockResolvedValueOnce(review);
    await vi.advanceTimersByTimeAsync(2000);
    await settle();
    expect(
      document.querySelector('img, a, [aria-haspopup="listbox"]'),
    ).toBeNull();
    expect(document.body.textContent).toContain('@matt');
    expect(document.body.textContent).toContain('Alice');
    const done = {
      ...review,
      phase: 'done',
      result: 'connected',
      error: 'Test message failed',
    };
    advanceTelegramSetup.mockResolvedValueOnce(done);
    button('telegram.setup.confirm').click();
    await settle();
    expect(advanceTelegramSetup).toHaveBeenLastCalledWith({
      setup_id: 'draft',
      action: 'confirm',
      confirmation: 'match',
      agent_id: 'alice',
    });
    expect(document.body.textContent).toContain(done.error);
    expect(props.onDone).not.toHaveBeenCalled();
    button('common.close').click();
    expect(props.onDone).toHaveBeenCalledWith(done);
  });

  it('opens a pairing link through Quick Chat and reports a Desktop failure without navigating', async () => {
    window.history.replaceState({}, '', '/?quick_chat=1');
    const openExternalUrl = vi.fn().mockRejectedValue(new Error('declined'));
    window.pywebview = { api: { openExternalUrl } };
    getTelegramSetup.mockResolvedValueOnce({ ...pair, link });
    await open({ setupId: 'draft' });
    const click = new MouseEvent('click', { bubbles: true, cancelable: true });
    document.querySelector('a').dispatchEvent(click);
    await settle();
    expect(click.defaultPrevented).toBe(true);
    expect(openExternalUrl).toHaveBeenCalledExactlyOnceWith(link);
    expect(document.querySelector('[role="alert"]')).toBeTruthy();
  });

  it('resumes a Chat request, defers ambiguous Agent choice and requires review if the account changes', async () => {
    const pending = {
      ...review,
      agents: [...draft.agents, { id: 'bob', name: 'Bob' }],
    };
    getTelegramSetup.mockResolvedValueOnce(pending);
    const props = await open({ setupId: 'draft', refreshToken: 1 });
    expect(startTelegramSetup).not.toHaveBeenCalled();
    expect(getTelegramSetup).toHaveBeenCalledWith({ setup_id: 'draft' });
    expect(button('telegram.setup.confirm').disabled).toBe(true);
    document.querySelector('[aria-haspopup="listbox"]').click();
    await settle();
    document.querySelectorAll('[role=option]')[1].click();
    await settle();
    expect(button('telegram.setup.confirm').disabled).toBe(false);

    getTelegramSetup.mockResolvedValue({
      ...pending,
      contact: { name: 'Lynn', chat_id: '456' },
      confirmation: 'another',
    });
    props.refreshToken++;
    await settle();
    expect(button('telegram.setup.confirm').disabled).toBe(true);
    expect(document.body.textContent).toContain('Matt');
    button('common.refresh').click();
    await settle();
    expect(document.body.textContent).toContain('Lynn');
    advanceTelegramSetup.mockResolvedValueOnce({ ...pending, phase: 'done' });
    button('telegram.setup.confirm').click();
    expect(advanceTelegramSetup).toHaveBeenCalledWith({
      setup_id: 'draft',
      action: 'confirm',
      confirmation: 'another',
      agent_id: 'bob',
    });
  });

  it('requests a fresh link for the same bot if the wrong account used the first link', async () => {
    getTelegramSetup.mockResolvedValueOnce(review);
    await open({ setupId: 'draft' });
    advanceTelegramSetup.mockResolvedValueOnce({ ...pair, link });
    button('telegram.setup.resetContact').click();
    await settle();
    expect(advanceTelegramSetup).toHaveBeenCalledWith({
      setup_id: 'draft',
      action: 'relink',
      confirmation: 'match',
    });
    expect(document.querySelector('a').href).toBe(link);
    expect(document.body.textContent).not.toContain('Matt');
    expect(document.querySelector('input[type=password]')).toBeNull();
  });

  it('only enables bot management on request and keeps the chosen username', async () => {
    const manager = {
      id: 'existing',
      username: 'existingbot',
      can_manage_bots: false,
    };
    startTelegramSetup.mockResolvedValueOnce({ ...draft, managers: [manager] });
    await open();
    button('telegram.setup.create').click();
    await settle();
    expect(document.querySelector('input[type=password]')).toBeNull();
    expect(document.body.textContent).toContain('@existingbot');
    enter('input[id$="-name"]', 'New bot');
    enter('input[id$="-username"]', 'no');
    expect(button('telegram.setup.allow').disabled).toBe(true);
    enter('input[id$="-username"]', '@new_bot');
    expect(advanceTelegramSetup).not.toHaveBeenCalled();
    const managed = { ...draft, phase: 'managed' };
    const create = 'https://t.me/existingbot?create=new_bot';
    advanceTelegramSetup.mockResolvedValueOnce(managed);
    getTelegramSetup.mockResolvedValueOnce({ ...managed, link: create });
    button('telegram.setup.allow').click();
    await settle();
    expect(advanceTelegramSetup).toHaveBeenCalledWith({
      setup_id: 'draft',
      action: 'manage',
      enable_management: true,
      manager_id: 'existing',
      name: 'New bot',
      username: 'new_bot',
    });
    expect(document.querySelector('a').href).toBe(create);
  });

  it('never echoes a rejected token and requests confirmation before replacing a credential', async () => {
    startTelegramSetup.mockResolvedValueOnce({
      ...draft,
      mode: 'rotate',
      bot: pair.bot,
    });
    await open({ mode: 'rotate', channelId: 'tg' });
    expect(startTelegramSetup).toHaveBeenCalledWith({
      mode: 'rotate',
      id: 'tg',
    });
    advanceTelegramSetup.mockRejectedValueOnce(
      new Error('Invalid: rejected-token'),
    );
    enter('input[type=password]', 'rejected-token');
    button('telegram.setup.checkToken').click();
    await settle();
    expect(document.body.innerHTML).not.toContain('rejected-token');
    expect(document.querySelector('input[type=password]').value).toBe('');
    const rotate = {
      ...pair,
      mode: 'rotate',
      phase: 'rotate',
      confirmation: 'replacement',
    };
    advanceTelegramSetup.mockResolvedValueOnce(rotate);
    enter('input[type=password]', 'fresh-token');
    button('telegram.setup.checkToken').click();
    await settle();
    expect(document.body.textContent).toContain('@testbot');
    advanceTelegramSetup.mockResolvedValueOnce({
      ...rotate,
      phase: 'done',
      result: 'rotated',
    });
    button('telegram.setup.confirmRotate').click();
    expect(advanceTelegramSetup).toHaveBeenLastCalledWith({
      setup_id: 'draft',
      action: 'confirm',
      confirmation: 'replacement',
    });
  });

  it('invites another person without changing the existing Agent', async () => {
    const invitation = { ...pair, mode: 'invite', agent_id: 'alice' };
    startTelegramSetup.mockResolvedValueOnce(invitation);
    getTelegramSetup.mockResolvedValueOnce({ ...invitation, link });
    await open({ mode: 'invite', channelId: 'tg' });
    expect(document.body.textContent).toContain(link);
    expect(document.querySelector('a')).toBeNull();
    const request = { ...review, mode: 'invite', agent_id: 'alice' };
    getTelegramSetup.mockResolvedValueOnce(request);
    await vi.advanceTimersByTimeAsync(2000);
    await settle();
    expect(document.body.textContent).not.toContain(link);
    expect(document.body.textContent).toContain(t('telegram.setup.tools'));
    advanceTelegramSetup.mockResolvedValueOnce({
      ...request,
      phase: 'done',
      result: 'allowed',
    });
    button('telegram.setup.confirmPerson').click();
    expect(advanceTelegramSetup).toHaveBeenCalledWith({
      setup_id: 'draft',
      action: 'confirm',
      confirmation: 'match',
    });
  });

  it('rechecks at expiry without polling a confirmation under review', async () => {
    const expires_at = new Date(Date.now() + 5000).toISOString();
    getTelegramSetup.mockResolvedValueOnce({ ...review, expires_at });
    await open({ setupId: 'draft' });
    await vi.advanceTimersByTimeAsync(4500);
    expect(getTelegramSetup).toHaveBeenCalledOnce();
    getTelegramSetup.mockResolvedValueOnce({ ...review, phase: 'expired' });
    await vi.advanceTimersByTimeAsync(1000);
    await settle();
    expect(document.body.textContent).toContain(t('telegram.setup.expired'));
    expect(document.body.textContent).not.toContain('Matt');
  });

  it('keeps an exit if Settings can no longer reach the draft to cancel it', async () => {
    startTelegramSetup.mockResolvedValueOnce(draft);
    const props = await open();
    advanceTelegramSetup.mockRejectedValueOnce(new Error('Offline'));
    button('common.cancel').click();
    await settle();
    expect(document.body.textContent).toContain(
      t('telegram.setup.cancelError'),
    );
    document
      .querySelector('button[aria-label="' + t('common.close') + '"]')
      .click();
    expect(props.onClose).toHaveBeenCalledOnce();
    expect(advanceTelegramSetup).toHaveBeenCalledOnce();
  });

  it('ignores a late pairing result once the operator cancels', async () => {
    let finish;
    startTelegramSetup.mockResolvedValueOnce({ ...pair, mode: 'group' });
    getTelegramSetup.mockReturnValueOnce(
      new Promise((resolve) => {
        finish = resolve;
      }),
    );
    const props = await open({ mode: 'group', channelId: 'tg' });
    advanceTelegramSetup.mockResolvedValueOnce({ ...pair, phase: 'cancelled' });
    button('common.cancel').click();
    await settle();
    expect(advanceTelegramSetup).toHaveBeenCalledWith({
      setup_id: 'draft',
      action: 'cancel',
    });
    expect(props.onClose).toHaveBeenCalledOnce();
    finish({ ...pair, link });
    await settle();
    expect(document.querySelector('a')).toBeNull();
    await vi.advanceTimersByTimeAsync(5000);
    expect(getTelegramSetup).toHaveBeenCalledOnce();
  });
});
