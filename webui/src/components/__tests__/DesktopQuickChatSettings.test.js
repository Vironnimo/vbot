// @vitest-environment jsdom

import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { flushSync, mount, unmount } from 'svelte';
import { init, t } from '../../lib/i18n.js';
import { reactiveProps } from './reactiveProps.support.svelte.js';

vi.mock(
  'svelte',
  async () => import('../../../node_modules/svelte/src/index-client.js'),
);
vi.mock('$lib/api.js', () => ({ listSessions: vi.fn(), getSession: vi.fn() }));
const { listSessions, getSession } = await import('$lib/api.js');
const { default: DesktopQuickChatSettings } =
  await import('../settings/DesktopQuickChatSettings.svelte');

let component;
let native;
let settings;
const session = { id: 'notes', title: 'Work notes', is_personal_chat: true };
const find = (selector) => document.querySelector(selector);
const shortcut = () =>
  find(`[role="switch"][aria-label="${t('settings.quickChat.shortcut')}"]`);
const hover = () =>
  find(`[role="switch"][aria-label="${t('settings.quickChat.hover')}"]`);

beforeEach(() => {
  init('en');
  window.history.replaceState({}, '', '/?accessor=desktop');
  settings = {
    supported: true,
    enabled: false,
    hover: false,
    ctrl: true,
    alt: true,
    shift: true,
    win: false,
    key: 'KeyQ',
    agent: '',
    mode: 'ephemeral',
    session: '',
  };
  native = {
    getQuickChat: vi.fn(async () => settings),
    setQuickChat: vi.fn(
      async (changes) => (settings = { ...settings, ...changes }),
    ),
  };
  window.pywebview = { api: native };
  listSessions.mockReset().mockResolvedValue({ sessions: [session] });
  getSession.mockReset().mockResolvedValue({ session });
});

afterEach(async () => {
  await unmount(component);
  delete window.pywebview;
  document.body.innerHTML = '';
});

async function render() {
  const props = reactiveProps({
    revision: 0,
    agents: [
      { id: 'work', name: 'Work' },
      { id: 'helper', name: 'Helper', placement: { kind: 'helper' } },
      { id: 'home', name: 'Home' },
    ],
  });
  component = mount(DesktopQuickChatSettings, {
    target: document.body,
    props,
  });
  await vi.waitFor(
    () => {
      flushSync();
      expect(shortcut()).toBeTruthy();
    },
    { interval: 1 },
  );
  return props;
}

async function choose(id, label) {
  find(id).click();
  const options = () => [...document.querySelectorAll('[role="option"]')];
  await vi.waitFor(
    () => {
      flushSync();
      expect(options().length).toBeGreaterThan(0);
    },
    { interval: 1 },
  );
  expect(options().some((row) => row.textContent.includes('Helper'))).toBe(
    false,
  );
  options()
    .find((row) => row.textContent.trim().startsWith(label))
    .click();
  flushSync();
}

it('only enables capture for a Chat Agent and saves its fixed Session as one destination', async () => {
  await render();
  expect(shortcut().disabled).toBe(true);
  expect(hover().disabled).toBe(true);
  await choose('#quick-chat-agent', 'Work');
  expect(shortcut().disabled).toBe(false);
  expect(listSessions).not.toHaveBeenCalled();
  find('[role="radio"][data-value="fixed"]').click();
  flushSync();
  expect(listSessions).toHaveBeenCalledWith(
    'work',
    expect.objectContaining({
      includeSubagents: false,
      includeMemoryReflections: false,
      includeSkillReflections: false,
      includeCron: false,
      includeChannels: false,
    }),
  );
  expect(native.setQuickChat).toHaveBeenCalledExactlyOnceWith({
    agent: 'work',
    mode: 'ephemeral',
    session: '',
  });
  await choose('#quick-chat-session', session.title);
  expect(native.setQuickChat).toHaveBeenLastCalledWith({
    mode: 'fixed',
    session: session.id,
  });
  await choose('#quick-chat-agent', 'Home');
  await vi.waitFor(
    () =>
      expect(native.setQuickChat).toHaveBeenLastCalledWith({
        agent: 'home',
        mode: 'ephemeral',
        session: '',
      }),
    { interval: 1 },
  );
});

it('refreshes a renamed fixed Session target without writing it back', async () => {
  settings = { ...settings, agent: 'work', mode: 'fixed', session: session.id };
  const props = await render();
  settings = { ...settings, agent: 'home' };
  props.revision++;
  await vi.waitFor(
    () => {
      flushSync();
      expect(getSession).toHaveBeenLastCalledWith('home', session.id);
    },
    { interval: 1 },
  );
  expect(native.setQuickChat).not.toHaveBeenCalled();
});

it('keeps independent trigger edits through shortcut registration and native refusal', async () => {
  settings.agent = 'work';
  await render();
  const registration = Promise.withResolvers();
  native.setQuickChat.mockReturnValueOnce(registration.promise);
  shortcut().click();
  flushSync();
  hover().click();
  flushSync();
  expect(native.setQuickChat).toHaveBeenCalledExactlyOnceWith({
    enabled: true,
  });
  settings = { ...settings, enabled: true, error_code: 'hotkey_in_use' };
  registration.resolve(settings);
  await vi.waitFor(
    () => {
      flushSync();
      expect(native.setQuickChat).toHaveBeenLastCalledWith({ hover: true });
      expect(document.body.textContent).toContain(
        t('settings.shortcut.error.inUse'),
      );
    },
    { interval: 1 },
  );
  expect(hover().getAttribute('aria-checked')).toBe('true');
  const button = find('.shortcut-combination__capture');
  const previous = button.textContent;
  native.setQuickChat.mockRejectedValueOnce(new Error('declined'));
  button.click();
  flushSync();
  button.dispatchEvent(
    new KeyboardEvent('keydown', {
      bubbles: true,
      code: 'KeyM',
      ctrlKey: true,
      altKey: true,
    }),
  );
  flushSync();
  expect(native.setQuickChat).toHaveBeenLastCalledWith({
    ctrl: true,
    alt: true,
    shift: false,
    win: false,
    key: 'KeyM',
  });
  await vi.waitFor(
    () => {
      flushSync();
      expect(button.textContent).toBe(previous);
    },
    { interval: 1 },
  );
  expect(find('[role="alert"]')).toBeNull();
});
