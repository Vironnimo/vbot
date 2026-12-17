// @vitest-environment jsdom

import { dirname, join } from 'node:path';
import { fileURLToPath } from 'node:url';

import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { createRawSnippet, flushSync, mount, tick, unmount } from 'svelte';

import { readStyleSheet } from '../../__tests__/styles.support.js';
import { init, t } from '../../lib/i18n.js';
import {
  CONNECTION_STATUS_CONNECTED,
  CONNECTION_STATUS_DISCONNECTED,
} from '../../lib/connectionState.js';

const appStyles = readStyleSheet(
  join(dirname(fileURLToPath(import.meta.url)), '../../styles/app.css'),
);

const desktopBridge = vi.hoisted(() => ({
  getDesktopClipboardText: vi.fn(),
  isDesktopDeclined: (error) => error?.message === 'declined',
  openDesktopExternalUrl: vi.fn(),
  setDesktopClipboardText: vi.fn(),
}));

vi.mock('$lib/desktopBridge.js', () => desktopBridge);
vi.mock('svelte', async () => {
  return import('../../../node_modules/svelte/src/index-client.js');
});

const { default: AppShell } = await import('../AppShell.svelte');
const { default: ContributionContextHost } =
  await import('./ContributionContextHost.support.svelte');

const SIDEBAR_COLLAPSED_KEY = 'vbot.sidebar.collapsed.v1';
const CHAT = {
  id: 'chat',
  label: () => t('navigation.chat'),
  section: 'main',
};
const SETTINGS = {
  id: 'settings',
  label: () => t('navigation.settings'),
  section: 'settings',
};
const originalMatchMedia = window.matchMedia;

let mountedComponent = null;

beforeEach(() => {
  document.body.innerHTML = '';
  localStorage.clear();
  init('en');
  vi.clearAllMocks();
  desktopBridge.getDesktopClipboardText.mockResolvedValue('pasted');
  desktopBridge.openDesktopExternalUrl.mockResolvedValue({ opened: true });
  desktopBridge.setDesktopClipboardText.mockResolvedValue({ copied: true });
});

afterEach(async () => {
  if (mountedComponent) await unmount(mountedComponent);
  mountedComponent = null;
  document.body.innerHTML = '';
  if (originalMatchMedia === undefined) delete window.matchMedia;
  else window.matchMedia = originalMatchMedia;
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

function mountShell(props = {}) {
  mountedComponent = mount(AppShell, {
    target: document.body,
    props: { items: [], ...props },
  });
  flushSync();
}

const shell = () => document.querySelector('.app-shell');
const content = () => document.querySelector('.app-shell__content');
const sidebarToggle = () =>
  document.querySelector('.app-shell__sidebar-toggle');
const navItem = (item) =>
  [...document.querySelectorAll('.app-shell__nav-item')].find((element) =>
    element.textContent.includes(item.label()),
  );
// Stands in for the menu's Recent Sessions; a click picks a Session.
const recentsSnippet = () =>
  createRawSnippet((args) => ({
    render: () => '<button type="button" class="test-recents">Recent</button>',
    setup: (node) => {
      node.addEventListener('click', () => args().dismiss());
    },
  }));
const recents = () => document.querySelector('.test-recents');

describe('AppShell sidebar', () => {
  it('renders the brand mark without a separate image request', () => {
    mountShell();
    const mark = document.querySelector('.app-shell__brand-mark');
    expect(mark.src).toMatch(/^data:image\/[^;]+;base64,.+/);
  });

  it('composes Live, microphone and connection status with saved visibility', async () => {
    let registry;
    mountedComponent = mount(ContributionContextHost, {
      target: document.body,
      props: {
        component: AppShell,
        source: {
          settings: { appearance: { ui_layout: {} } },
          writeSettings: async (params) => ({ appearance: params.appearance }),
        },
        instances: [
          {
            voiceAvailable: true,
            sidebarFooter: createRawSnippet(() => ({
              render: () => '<button data-live>Start Live</button>',
            })),
          },
        ],
        onRegistry: (value) => {
          registry = value;
        },
      },
    });
    flushSync();
    const footer = document.querySelector('.app-shell__footer');
    expect(footer.firstElementChild.hasAttribute('data-live')).toBe(true);
    expect(footer.querySelector('.sidebar-footer__mic')).not.toBeNull();
    expect(content().querySelector('[data-live]')).toBeNull();
    await registry.save('shell.status', {
      hidden: ['core:status.live-voice', 'core:status.connection'],
    });
    flushSync();
    expect(footer.querySelector('[data-live]')).toBeNull();
    expect(footer.querySelector('.sidebar-footer__connection')).toBeNull();
    expect(footer.querySelector('.sidebar-footer__mic')).not.toBeNull();
    await registry.reset('shell.status');
    flushSync();
    expect(footer.firstElementChild.hasAttribute('data-live')).toBe(true);
    expect(footer.querySelector('.sidebar-footer__connection')).not.toBeNull();
  });

  it('keeps the sidebar toggle free of the shared button minimum height', () => {
    mountShell();
    const stylesheet = document.createElement('style');
    stylesheet.textContent = appStyles;
    document.head.append(stylesheet);
    const toggle = sidebarToggle();
    const ordinaryIconButton = toggle.cloneNode(false);
    ordinaryIconButton.classList.remove('app-shell__sidebar-toggle');
    document.body.append(ordinaryIconButton);

    try {
      expect(getComputedStyle(ordinaryIconButton).minHeight).toBe('32px');
      expect(getComputedStyle(toggle).minHeight).toBe('0px');
      toggle.click();
      flushSync();
      expect(getComputedStyle(toggle).minHeight).toBe('0px');
    } finally {
      stylesheet.remove();
    }
  });

  it('collapses navigation to accessible icons, saves the choice and expands again', () => {
    mountShell({ activeViewId: 'chat', items: [CHAT] });
    const toggle = sidebarToggle();

    expect(
      toggle.parentElement.classList.contains('app-shell__sidebar-header'),
    ).toBe(true);
    expect(document.querySelector('.sidebar-footer').contains(toggle)).toBe(
      false,
    );

    toggle.click();
    flushSync();

    expect(shell().dataset.sidebarCollapsed).toBe('true');
    expect(navItem(CHAT).getAttribute('aria-label')).toBe(CHAT.label());
    expect(localStorage.getItem(SIDEBAR_COLLAPSED_KEY)).toBe('true');
    expect(toggle.getAttribute('aria-label')).toBe(
      t('navigation.expandSidebar'),
    );

    toggle.click();
    flushSync();

    expect(shell().dataset.sidebarCollapsed).toBeUndefined();
    expect(toggle.getAttribute('aria-pressed')).toBe('false');
    expect(toggle.getAttribute('aria-label')).toBe(
      t('navigation.collapseSidebar'),
    );
    expect(localStorage.getItem(SIDEBAR_COLLAPSED_KEY)).toBe('false');
  });

  it('folds while the content needs room, keeps the saved choice and gives the room back when expanded by hand', async () => {
    localStorage.setItem(SIDEBAR_COLLAPSED_KEY, 'false');
    const onReleaseCompact = vi.fn();
    mountShell({
      activeViewId: 'chat',
      items: [CHAT],
      compactForContent: true,
      onReleaseCompact,
      sidebarSessions: recentsSnippet(),
    });

    expect(shell().dataset.sidebarCollapsed).toBe('true');
    expect(sidebarToggle().getAttribute('aria-pressed')).toBe('true');
    expect(recents()).toBeNull();

    sidebarToggle().click();
    flushSync();

    expect(onReleaseCompact).toHaveBeenCalledOnce();
    expect(localStorage.getItem(SIDEBAR_COLLAPSED_KEY)).toBe('false');

    // The content released its room: the saved expanded menu returns with
    // its Recent Sessions.
    await unmount(mountedComponent);
    mountShell({
      activeViewId: 'chat',
      items: [CHAT],
      onReleaseCompact,
      sidebarSessions: recentsSnippet(),
    });

    expect(shell().dataset.sidebarCollapsed).toBeUndefined();
    expect(recents()).not.toBeNull();
    expect(onReleaseCompact).toHaveBeenCalledOnce();
  });

  it('resizes the expanded desktop menu, restores the saved width and offers no separator on the rail', () => {
    vi.stubGlobal('innerWidth', 1200);
    localStorage.setItem('vbot.mainMenu.width', '300');
    mountShell({ activeViewId: 'chat', items: [CHAT] });
    const separator = () =>
      document.querySelector('.app-shell__sidebar-resize');
    const press = (key, modifiers = {}) => {
      const event = new KeyboardEvent('keydown', {
        key,
        ...modifiers,
        bubbles: true,
        cancelable: true,
      });
      separator().dispatchEvent(event);
      flushSync();
      return event;
    };

    expect(separator().getAttribute('role')).toBe('separator');
    expect(separator().getAttribute('aria-label')).toBe(
      t('navigation.resizeMenu'),
    );
    expect(shell().style.getPropertyValue('--main-menu-width')).toBe('300px');

    expect(press('ArrowLeft', { altKey: true }).defaultPrevented).toBe(false);
    expect(localStorage.getItem('vbot.mainMenu.width')).toBe('300');
    press('ArrowRight', { shiftKey: true });
    expect(shell().style.getPropertyValue('--main-menu-width')).toBe('340px');
    expect(localStorage.getItem('vbot.mainMenu.width')).toBe('340');

    vi.stubGlobal('innerWidth', 1000);
    window.dispatchEvent(new Event('resize'));
    flushSync();
    expect(separator().getAttribute('aria-valuemax')).toBe('300');
    expect(separator().getAttribute('aria-valuenow')).toBe('300');
    expect(shell().style.getPropertyValue('--main-menu-width')).toBe('300px');
    expect(localStorage.getItem('vbot.mainMenu.width')).toBe('340');
    press('End');
    expect(localStorage.getItem('vbot.mainMenu.width')).toBe('300');

    // Never narrower than the default, which Enter restores.
    press('Home');
    expect(separator().getAttribute('aria-valuenow')).toBe('210');
    press('End');
    press('Enter');
    expect(localStorage.getItem('vbot.mainMenu.width')).toBe('210');

    sidebarToggle().click();
    flushSync();
    expect(separator()).toBeNull();
  });

  it('shows a view indicator as a count that the entry names in words', () => {
    mountShell({
      activeViewId: 'settings',
      items: [CHAT, SETTINGS],
      indicators: {
        chat: { count: 3, tone: 'unread', label: '3 unread results' },
      },
    });
    const chat = navItem(CHAT);
    const badge = chat.querySelector('.app-shell__nav-indicator');
    expect(badge.textContent.trim()).toBe('3');
    expect(badge.getAttribute('aria-hidden')).toBe('true');
    expect(chat.getAttribute('aria-label')).toBe('Chat, 3 unread results');
    expect(navItem(SETTINGS).querySelector('.app-shell__nav-indicator')).toBe(
      null,
    );

    sidebarToggle().click();
    flushSync();
    expect(chat.getAttribute('aria-label')).toBe('Chat, 3 unread results');
    expect(chat.querySelector('.app-shell__nav-indicator')).not.toBeNull();
  });

  it.each([
    { name: 'default', icon: undefined },
    {
      name: 'declared',
      icon: { paths: ['M2 3h12v8H9'], view_box: '0 0 24 24' },
    },
  ])(
    'renders a $name symbol for Extension pages in expanded and collapsed navigation',
    ({ icon }) => {
      const onSelectView = vi.fn();
      mountShell({
        items: [
          {
            id: 'extension:swarm:swarms',
            icon,
            label: () => 'Swarms',
            section: 'main',
          },
        ],
        onSelectView,
      });
      const item = document.querySelector('.app-shell__nav-item');
      expect(item.querySelector('svg').childElementCount).toBeGreaterThan(0);
      expect(item.querySelector('svg svg')).toBeNull();
      if (icon) {
        expect(item.querySelector('svg').getAttribute('viewBox')).toBe(
          icon.view_box,
        );
        expect(item.querySelector('path').getAttribute('d')).toBe(
          icon.paths[0],
        );
      }
      sidebarToggle().click();
      flushSync();
      expect(item.getAttribute('aria-label')).toBe('Swarms');
      expect(item.querySelector('svg').childElementCount).toBeGreaterThan(0);
      item.click();
      expect(onSelectView).toHaveBeenCalledWith('extension:swarm:swarms');
    },
  );

  // A status at rest is only its icon; one with something to say adds its
  // words on a full-width row above Settings.
  it.each([
    [CONNECTION_STATUS_CONNECTED, 'conn-icon--connected', null],
    [
      CONNECTION_STATUS_DISCONNECTED,
      'conn-icon--disconnected',
      'status.notReachable',
    ],
  ])(
    'shows the %s connection as an icon with words only when not connected',
    (connectionStatus, iconClass, textKey) => {
      mountShell({ connectionStatus });

      const status = document.querySelector('.sidebar-footer__connection');
      expect(
        status.querySelector('.conn-icon').classList.contains(iconClass),
      ).toBe(true);
      expect(status.querySelector('.footer-text')?.textContent ?? null).toBe(
        textKey && t(textKey),
      );
      expect(
        status.classList.contains('sidebar-footer__status--announced'),
      ).toBe(Boolean(textKey));
    },
  );

  it.each([
    ['listening', { enabled: true, state: 'listening' }, false],
    ['recording', { enabled: true, state: 'listening', recording: {} }, true],
  ])(
    'labels the microphone only while %s needs words',
    (_label, voiceStatus, announced) => {
      mountShell({ voiceAvailable: true, voiceStatus });

      const mic = document.querySelector('.sidebar-footer__mic');
      expect(Boolean(mic.querySelector('.sidebar-footer__label'))).toBe(
        announced,
      );
      expect(mic.classList.contains('sidebar-footer__status--announced')).toBe(
        announced,
      );
    },
  );

  it('places Settings in the footer beside the status, not in the navigation', () => {
    mountShell({
      items: [CHAT, SETTINGS],
      connectionStatus: CONNECTION_STATUS_CONNECTED,
    });

    const footer = document.querySelector('.app-shell__footer');
    const settings = footer.querySelector('.sidebar-footer__destination');
    expect(settings.textContent.trim()).toBe(t('navigation.settings'));
    expect(
      document
        .querySelector('nav.app-shell__navigation')
        .textContent.includes(t('navigation.settings')),
    ).toBe(false);
    // Settings comes first, the status icons follow it in the same row.
    expect(
      settings.compareDocumentPosition(
        footer.querySelector('.sidebar-footer__connection'),
      ) & Node.DOCUMENT_POSITION_FOLLOWING,
    ).toBeTruthy();
  });

  it.each([
    [
      'microphone',
      '.sidebar-footer__mic',
      {
        voiceAvailable: true,
        voiceStatus: { enabled: true, state: 'listening' },
      },
      'voice.mic.tooltip.listening',
    ],
    [
      'connection',
      '.sidebar-footer__connection',
      { connectionStatus: CONNECTION_STATUS_CONNECTED },
      'status.connected',
    ],
  ])(
    'shows the %s status as a details card when collapsed',
    async (_label, selector, props, tooltipKey) => {
      mountShell(props);
      sidebarToggle().click();
      flushSync();

      document
        .querySelector(selector)
        .dispatchEvent(new MouseEvent('pointerenter', { bubbles: false }));

      await vi.waitFor(() =>
        expect(
          document.querySelector('#app-tooltip')?.dataset.floatingOpen,
        ).toBe('true'),
      );
      const card = document.querySelector('#app-tooltip');
      expect(card.querySelector('.app-tooltip__title').textContent).toBe(
        t(tooltipKey),
      );
      // The microphone names what a click does; the connection names the
      // server and since when the state holds.
      expect(card.textContent).toContain(
        selector === '.sidebar-footer__mic'
          ? t('voice.mic.openSettingsHint')
          : t('status.details.since'),
      );
    },
  );
});

describe('AppShell Desktop context menu', () => {
  function mountContent(desktopContextMenuEnabled, props = {}) {
    mountShell({ desktopContextMenuEnabled, ...props });
    return content();
  }

  function appendLink(container, href) {
    const link = document.createElement('a');
    link.href = href;
    link.textContent = 'link-sentinel';
    container.append(link);
    return link;
  }

  function appendInput(container, type, value) {
    const input = document.createElement('input');
    input.type = type;
    input.value = value;
    container.append(input);
    input.focus();
    return input;
  }

  function openContextMenu(target, options = {}) {
    const event = new MouseEvent('contextmenu', {
      bubbles: true,
      cancelable: true,
      clientX: 120,
      clientY: 80,
      ...options,
    });
    target.dispatchEvent(event);
    flushSync();
    return event;
  }

  const menu = () => document.querySelector('[role="menu"]');
  const menuItem = (key) =>
    [...document.querySelectorAll('[role="menuitem"]')].find((item) =>
      item.textContent.includes(t(key)),
    );

  it('leaves the browser native menu untouched outside Desktop mode', () => {
    const link = appendLink(mountContent(false), 'https://example.com/docs');

    const event = openContextMenu(link);

    expect(event.defaultPrevented).toBe(false);
    expect(menu()).toBeNull();
  });

  it('copies safe link addresses and opens them in the host browser', async () => {
    const link = appendLink(
      mountContent(true),
      'https://example.com/docs?q=vbot',
    );

    const copyEvent = openContextMenu(link);
    expect(copyEvent.defaultPrevented).toBe(true);
    expect(menuItem('desktop.contextMenu.openInBrowser')).toBeTruthy();
    menuItem('desktop.contextMenu.copyLinkAddress').click();
    await vi.waitFor(() =>
      expect(desktopBridge.setDesktopClipboardText).toHaveBeenCalledWith(
        'https://example.com/docs?q=vbot',
      ),
    );

    openContextMenu(link);
    menuItem('desktop.contextMenu.openInBrowser').click();
    await vi.waitFor(() =>
      expect(desktopBridge.openDesktopExternalUrl).toHaveBeenCalledWith(
        'https://example.com/docs?q=vbot',
      ),
    );
  });

  it('leaves events a component menu already handled alone', () => {
    const link = appendLink(mountContent(true), 'https://example.com/docs');
    link.addEventListener('contextmenu', (event) => event.preventDefault());

    openContextMenu(link);

    expect(menu()).toBeNull();
  });

  it('does not expose executable or local link schemes', () => {
    const link = appendLink(mountContent(true), 'javascript:alert(1)');

    const event = openContextMenu(link);

    expect(event.defaultPrevented).toBe(false);
    expect(menu()).toBeNull();
    expect(desktopBridge.setDesktopClipboardText).not.toHaveBeenCalled();
    expect(desktopBridge.openDesktopExternalUrl).not.toHaveBeenCalled();
  });

  it('copies selected page text', async () => {
    const text = document.createElement('p');
    text.textContent = 'selected text';
    mountContent(true).append(text);
    const range = document.createRange();
    range.selectNodeContents(text);
    window.getSelection().removeAllRanges();
    window.getSelection().addRange(range);

    openContextMenu(text);
    menuItem('common.copy').click();

    await vi.waitFor(() =>
      expect(desktopBridge.setDesktopClipboardText).toHaveBeenCalledWith(
        'selected text',
      ),
    );
  });

  it('cuts and pastes text-field selections through the host clipboard', async () => {
    const input = appendInput(mountContent(true), 'text', 'hello world');
    input.setSelectionRange(0, 5);

    openContextMenu(input);
    menuItem('desktop.contextMenu.cut').click();
    await vi.waitFor(() => expect(input.value).toBe(' world'));
    expect(desktopBridge.setDesktopClipboardText).toHaveBeenCalledWith('hello');

    input.setSelectionRange(0, 0);
    openContextMenu(input);
    menuItem('desktop.contextMenu.paste').click();
    await vi.waitFor(() => expect(input.value).toBe('pasted world'));
    expect(desktopBridge.getDesktopClipboardText).toHaveBeenCalledOnce();
  });

  it('reports a failed paste but not one the user declined in the Desktop', async () => {
    const onToast = vi.fn();
    const input = appendInput(mountContent(true, { onToast }), 'text', 'kept');
    desktopBridge.getDesktopClipboardText
      .mockRejectedValueOnce(new Error('declined'))
      .mockRejectedValueOnce(new Error('Clipboard unavailable'));

    openContextMenu(input);
    menuItem('desktop.contextMenu.paste').click();
    openContextMenu(input);
    menuItem('desktop.contextMenu.paste').click();

    await vi.waitFor(() => expect(onToast).toHaveBeenCalledOnce());
    expect(onToast.mock.calls[0][0].title).toBe(
      t('desktop.contextMenu.actionFailedTitle'),
    );
    expect(input.value).toBe('kept');
  });

  it('allows paste into password fields without exposing their selected text', async () => {
    const input = appendInput(mountContent(true), 'password', 'secret');
    input.setSelectionRange(0, input.value.length);

    openContextMenu(input);
    expect(menuItem('common.copy')).toBeUndefined();
    expect(menuItem('desktop.contextMenu.cut')).toBeUndefined();

    menuItem('desktop.contextMenu.paste').click();
    await vi.waitFor(() => expect(input.value).toBe('pasted'));
  });

  it('closes on Escape and restores focus to the context target', async () => {
    const input = appendInput(mountContent(true), 'text', 'value');

    openContextMenu(input);
    expect(menu()).toBeTruthy();
    window.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape' }));
    flushSync();
    await Promise.resolve();

    expect(menu()).toBeNull();
    expect(document.activeElement).toBe(input);
  });
});

describe('AppShell Voice indicator', () => {
  function voiceStatus(overrides = {}) {
    return {
      enabled: true,
      state: 'listening',
      sequence: 1,
      recording: null,
      commands: [],
      ...overrides,
    };
  }

  function mountMicIndicator({
    status = voiceStatus(),
    voiceAvailable = true,
    onStop = vi.fn(),
    onNavigate = vi.fn(),
  } = {}) {
    mountShell({
      voiceAvailable,
      voiceStatus: status,
      onStopVoiceRecording: onStop,
      onNavigateToVoiceSettings: onNavigate,
    });
    return document.querySelector('.sidebar-footer__mic');
  }

  it('is absent without the Desktop Voice bridge', () => {
    expect(mountMicIndicator({ voiceAvailable: false })).toBeNull();
  });

  // The tone and label table of every status lives in voiceLabels.test.js.
  it('shows the tone, label and name of the Voice status', () => {
    const indicator = mountMicIndicator({
      status: voiceStatus({ recording: { command_id: 'c-1' } }),
    });
    expect(indicator.querySelector('.mic-icon--recording')).toBeTruthy();
    expect(indicator.textContent).toContain(t('voice.state.recording'));
    expect(indicator.getAttribute('aria-label')).toBe(
      t('voice.mic.tooltip.recording'),
    );
  });

  it.each(['.sidebar-footer__mic', '.mic-icon'])(
    'stops the recording when %s is clicked during recording',
    (selector) => {
      const onStop = vi.fn();
      const onNavigate = vi.fn();
      mountMicIndicator({
        status: voiceStatus({ recording: { command_id: 'c-1' } }),
        onStop,
        onNavigate,
      });

      document
        .querySelector(selector)
        .dispatchEvent(new MouseEvent('click', { bubbles: true }));
      flushSync();

      expect(onStop).toHaveBeenCalledOnce();
      expect(onNavigate).not.toHaveBeenCalled();
    },
  );

  it('navigates to voice settings when clicked while not recording', () => {
    const onStop = vi.fn();
    const onNavigate = vi.fn();
    mountMicIndicator({ onStop, onNavigate }).click();
    flushSync();

    expect(onNavigate).toHaveBeenCalledOnce();
    expect(onStop).not.toHaveBeenCalled();
  });
});

// A minimal matchMedia stand-in that evaluates the min/max-width queries
// AppShell uses and notifies listeners when the simulated width changes.
function stubViewport(initialWidth) {
  let width = initialWidth;
  const lists = [];
  const evaluate = (query) =>
    [...query.matchAll(/\((min|max)-width:\s*(\d+)px\)/g)].every(
      ([, bound, value]) =>
        bound === 'min' ? width >= Number(value) : width <= Number(value),
    );
  window.matchMedia = vi.fn((query) => {
    const listeners = new Set();
    const list = {
      media: query,
      get matches() {
        return evaluate(query);
      },
      addEventListener: (_type, listener) => listeners.add(listener),
      removeEventListener: (_type, listener) => listeners.delete(listener),
      listeners,
    };
    lists.push(list);
    return list;
  });
  return {
    resize(nextWidth) {
      const before = new Map(lists.map((list) => [list, list.matches]));
      width = nextWidth;
      for (const list of lists) {
        if (list.matches !== before.get(list)) {
          for (const listener of list.listeners) {
            listener({ matches: list.matches, media: list.media });
          }
        }
      }
      flushSync();
    },
    listenerCount: () =>
      lists.reduce((count, list) => count + list.listeners.size, 0),
  };
}

describe('AppShell mobile More sheet', () => {
  function mountSheet(onSelectView = vi.fn()) {
    stubViewport(390);
    mountShell({
      items: [CHAT, SETTINGS],
      activeViewId: 'settings',
      onSelectView,
      sidebarSessions: recentsSnippet(),
    });
    return document.querySelector('.app-shell__nav-more');
  }

  it('marks sheet-only destinations and opens the sheet with focus on the current one', async () => {
    const more = mountSheet();
    expect(document.querySelector('a[href="vbot://settings"]')).toBeNull();
    const settingsItem = navItem(SETTINGS);

    expect(
      settingsItem.classList.contains('app-shell__nav-item--mobile-secondary'),
    ).toBe(true);
    expect(more.classList.contains('app-shell__nav-more--active')).toBe(true);

    more.click();
    flushSync();
    await new Promise((resolve) => setTimeout(resolve, 0));
    flushSync();

    expect(shell().dataset.mobileNavOpen).toBe('true');
    expect(more.getAttribute('aria-expanded')).toBe('true');
    expect(content().inert).toBe(true);
    expect(document.activeElement).toBe(settingsItem);
    // The phone keeps its destinations only; Recent Sessions live in Chat.
    expect(recents()).toBeNull();
  });

  it('keeps native settings reachable in the Android app after the startup query is gone', () => {
    const userAgent = vi
      .spyOn(navigator, 'userAgent', 'get')
      .mockReturnValue('WebView vBotAndroid/1');
    try {
      const more = mountSheet();
      more.click();
      flushSync();
      expect(
        document.querySelector(
          '.app-shell__navigation a[href="vbot://settings"]',
        )?.textContent,
      ).toContain(t('settings.access.androidSettings'));
    } finally {
      userAgent.mockRestore();
    }
  });

  it('closes on Escape, restores focus to More and releases the content', () => {
    const more = mountSheet();
    more.click();
    flushSync();

    window.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape' }));
    flushSync();

    expect(shell().dataset.mobileNavOpen).toBeUndefined();
    expect(Boolean(content().inert)).toBe(false);
    expect(document.activeElement).toBe(more);
  });

  it('closes when a destination is chosen from the sheet', () => {
    const onSelectView = vi.fn();
    mountSheet(onSelectView).click();
    flushSync();

    navItem(CHAT).click();
    flushSync();

    expect(onSelectView).toHaveBeenCalledWith('chat');
    expect(shell().dataset.mobileNavOpen).toBeUndefined();
  });
});

describe('AppShell tablet navigation', () => {
  let viewport;

  function mountAtWidth(width, onSelectView = vi.fn()) {
    viewport = stubViewport(width);
    mountShell({
      items: [CHAT, SETTINGS],
      activeViewId: 'settings',
      onSelectView,
      sidebarSessions: recentsSnippet(),
    });
    return sidebarToggle();
  }

  async function openTabletMenu(onSelectView) {
    const toggle = mountAtWidth(800, onSelectView);
    toggle.click();
    flushSync();
    await tick();
    flushSync();
    return toggle;
  }

  it('forces the compact rail at tablet width and ignores the saved preference', () => {
    localStorage.setItem(SIDEBAR_COLLAPSED_KEY, 'false');
    const toggle = mountAtWidth(800);

    expect(shell().dataset.sidebarCollapsed).toBe('true');
    expect(navItem(SETTINGS).getAttribute('aria-label')).toBe(SETTINGS.label());
    expect(toggle.getAttribute('aria-label')).toBe(
      t('navigation.expandSidebar'),
    );
    expect(toggle.getAttribute('aria-expanded')).toBe('false');
    expect(toggle.hasAttribute('aria-pressed')).toBe(false);
    expect(localStorage.getItem(SIDEBAR_COLLAPSED_KEY)).toBe('false');
  });

  it('opens the full menu as an overlay without changing the saved preference', async () => {
    localStorage.setItem(SIDEBAR_COLLAPSED_KEY, 'true');
    const setItem = vi.spyOn(Storage.prototype, 'setItem');
    const toggle = await openTabletMenu();

    expect(shell().dataset.tabletMenuOpen).toBe('true');
    expect(shell().dataset.sidebarCollapsed).toBeUndefined();
    expect(toggle.getAttribute('aria-expanded')).toBe('true');
    expect(toggle.getAttribute('aria-label')).toBe(
      t('navigation.collapseSidebar'),
    );
    expect(content().inert).toBe(true);
    expect(document.querySelector('.app-shell__nav-backdrop')).not.toBeNull();
    expect(document.activeElement).toBe(navItem(SETTINGS));
    // The overlay keeps its fixed width.
    expect(document.querySelector('.app-shell__sidebar-resize')).toBeNull();

    toggle.click();
    flushSync();
    await tick();
    flushSync();
    expect(shell().dataset.tabletMenuOpen).toBeUndefined();
    expect(shell().dataset.sidebarCollapsed).toBe('true');
    expect(setItem).not.toHaveBeenCalled();
    expect(localStorage.getItem(SIDEBAR_COLLAPSED_KEY)).toBe('true');
  });

  it.each([
    ['a destination', () => navItem(CHAT)],
    ['a Recent Session', () => recents()],
  ])('closes the overlay when %s is chosen', async (_name, target) => {
    const toggle = mountAtWidth(800);
    expect(recents()).toBeNull();
    toggle.click();
    flushSync();
    await tick();
    flushSync();

    target().click();
    flushSync();

    expect(shell().dataset.tabletMenuOpen).toBeUndefined();
    expect(Boolean(content().inert)).toBe(false);
  });

  it('closes on Escape and returns focus to the rail toggle', async () => {
    const toggle = await openTabletMenu();

    window.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape' }));
    flushSync();

    expect(shell().dataset.tabletMenuOpen).toBeUndefined();
    expect(Boolean(content().inert)).toBe(false);
    expect(document.activeElement).toBe(toggle);
  });

  it('leaves an Escape consumed by a floating layer to that layer', async () => {
    await openTabletMenu();

    const consumed = new KeyboardEvent('keydown', {
      key: 'Escape',
      cancelable: true,
    });
    consumed.preventDefault();
    window.dispatchEvent(consumed);
    flushSync();

    expect(shell().dataset.tabletMenuOpen).toBe('true');
  });

  it('closes on an outside click', async () => {
    await openTabletMenu();

    document.querySelector('.app-shell__nav-backdrop').click();
    flushSync();

    expect(shell().dataset.tabletMenuOpen).toBeUndefined();
    expect(document.querySelector('.app-shell__nav-backdrop')).toBeNull();
  });

  it('closes when the viewport leaves the tablet range and restores the desktop preference', async () => {
    localStorage.setItem(SIDEBAR_COLLAPSED_KEY, 'false');
    const toggle = await openTabletMenu();

    viewport.resize(1200);

    expect(shell().dataset.tabletMenuOpen).toBeUndefined();
    expect(shell().dataset.sidebarCollapsed).toBeUndefined();
    expect(Boolean(content().inert)).toBe(false);
    expect(toggle.getAttribute('aria-pressed')).toBe('false');
    expect(toggle.hasAttribute('aria-expanded')).toBe(false);

    viewport.resize(700);
    expect(shell().dataset.sidebarCollapsed).toBe('true');
    expect(shell().dataset.tabletMenuOpen).toBeUndefined();
  });

  it('restores the saved compact preference on desktop and toggles it there', () => {
    localStorage.setItem(SIDEBAR_COLLAPSED_KEY, 'true');
    const toggle = mountAtWidth(1400);

    expect(shell().dataset.sidebarCollapsed).toBe('true');
    expect(toggle.getAttribute('aria-pressed')).toBe('true');
    expect(toggle.getAttribute('aria-label')).toBe(
      t('navigation.expandSidebar'),
    );

    toggle.click();
    flushSync();

    expect(shell().dataset.sidebarCollapsed).toBeUndefined();
    expect(shell().dataset.tabletMenuOpen).toBeUndefined();
    expect(Boolean(content().inert)).toBe(false);
    expect(localStorage.getItem(SIDEBAR_COLLAPSED_KEY)).toBe('false');
  });

  it('removes its viewport listeners on unmount', async () => {
    mountAtWidth(800);
    expect(viewport.listenerCount()).toBe(2);

    await unmount(mountedComponent);
    mountedComponent = null;

    expect(viewport.listenerCount()).toBe(0);
  });
});
