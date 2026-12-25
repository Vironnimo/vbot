// @vitest-environment jsdom
import { setImmediate } from 'node:timers/promises';

import { afterEach, describe, expect, it, vi } from 'vitest';
import { flushSync, mount, unmount } from 'svelte';
import { isTerminalRunEvent } from '../../lib/api/events.js';
import { t } from '../../lib/i18n.js';
import { expandSettingsEntry } from '../../lib/settingsSearch.js';

vi.mock(
  'svelte',
  async () => import('../../../node_modules/svelte/src/index-client.js'),
);

const operation = vi.fn();
const history = vi.fn();
const runChildren = vi.fn();
const toolCall = vi.fn();
vi.mock('$lib/desktopBridge.js', () => ({
  isDesktopAccessor: vi.fn(() => false),
  openDesktopExternalUrl: vi.fn(),
}));
vi.mock('$lib/api.js', () => ({
  isTerminalRunEvent,
  invokeExtensionPageOperation: (...args) => operation(...args),
  invokeExtensionPageService: vi.fn(),
  openExtensionPageRun: vi.fn(),
  cancelExtensionPageToolCall: vi.fn().mockResolvedValue({ ok: true }),
  readExtensionPageHistory: (...args) => history(...args),
  resolveExtensionPageSession: vi.fn(),
  openExtensionPageSpecialist: vi.fn(),
  readExtensionPageTimelineChildren: (...args) => runChildren(...args),
  readExtensionPageToolCall: (...args) => toolCall(...args),
  listServerDirectory: vi.fn(),
  listModelFavorites: vi.fn().mockResolvedValue({ models: ['a/b'] }),
  setModelFavorite: vi.fn().mockResolvedValue({ models: [] }),
  subscribeRunEvents: vi.fn(),
}));
const api = await import('$lib/api.js');
const desktop = await import('$lib/desktopBridge.js');
const { ApiClientError } = await import('$lib/api/transport.js');
const { createStandaloneNavigation } =
  await import('$lib/navigation.svelte.js');
const { default: ExtensionPageHost } =
  await import('./ExtensionPageHost.support.svelte');
const { createViewMemory } = await import('$lib/viewMemory.svelte.js');

const descriptor = {
  extension: 'alpha',
  page: 'main',
  epoch: 'epoch-a',
  entry_url: '/asset',
  title: 'Alpha',
};
const pageRef = { id: 'main', epoch: 'epoch-a' };
const OPEN_OPTIONS = ['_blank', 'noopener,noreferrer'];
let component = null;

afterEach(async () => {
  if (component) component = await unmount(component);
  document.body.innerHTML = '';
  operation.mockReset();
  history.mockReset();
  runChildren.mockReset();
  api.openExtensionPageRun.mockReset();
  api.subscribeRunEvents.mockReset();
  api.cancelExtensionPageToolCall.mockClear();
  api.listServerDirectory.mockReset();
  api.invokeExtensionPageService.mockReset();
  desktop.isDesktopAccessor.mockReset().mockReturnValue(false);
  desktop.openDesktopExternalUrl.mockReset();
  vi.restoreAllMocks();
  vi.useRealTimers();
});

// Mounts the host and loads its frame; returns the frame bridge.
function mountPage({ sessionViewEvents, ...props } = {}) {
  component = mount(ExtensionPageHost, {
    target: document.body,
    context: new Map([['sessionViewEvents', () => sessionViewEvents]]),
    props: { initialDescriptor: descriptor, ...props },
  });
  flushSync();
  return loadFrame();
}

function loadFrame() {
  const frame = document.querySelector('iframe');
  const child = frame.contentWindow;
  const sent = vi.spyOn(child, 'postMessage');
  frame.dispatchEvent(new Event('load'));
  const posted = () => sent.mock.calls.map(([data]) => data);
  const init = posted().findLast((data) => data.type === 'vbot.extension.init');
  const page = {
    child,
    sent,
    init,
    posted,
    message: (data) => message(child, data),
    ready: () => message(child, { ...init, type: 'vbot.extension.ready' }),
    call: (id, method, params) =>
      message(child, {
        ...init,
        type: 'vbot.extension.call',
        id,
        method,
        params,
      }),
    reply: (id) =>
      posted().find(
        (data) =>
          data.id === id &&
          ['vbot.extension.result', 'vbot.extension.error'].includes(data.type),
      ),
    async replied(id) {
      await flushReplies();
      expect(page.reply(id), `Missing frame reply for ${id}`).toBeDefined();
    },
    errors: () =>
      posted()
        .filter((data) => data.type === 'vbot.extension.error')
        .map((data) => data.id),
  };
  return page;
}

// Mounts the host and completes the frame handshake. Ready arrives after the
// host has rendered the loaded frame, as a real frame's does.
function openPage(props) {
  const page = mountPage(props);
  flushSync();
  page.ready();
  return page;
}

function message(source, data) {
  const event = new MessageEvent('message', { data });
  Object.defineProperties(event, {
    origin: { value: 'null' },
    source: { value: source },
  });
  window.dispatchEvent(event);
}

// Let the mocked operations and host reply promises finish in one turn.
const flushReplies = () => setImmediate();

describe('ExtensionPage frame bridge', () => {
  it('fits a Settings frame to its current content and restores the declared height on reload', () => {
    const page = openPage({
      embedded: true,
      initialContext: { ui: { surface: 'settings.sections' } },
    });
    const element = document.querySelector('iframe').parentElement;
    const resize = (height) => {
      page.message({
        ...page.init,
        type: 'vbot.extension.content.height',
        height,
      });
      flushSync();
    };
    resize(1780);
    expect(element.style.height).toBe('1600px');
    resize(63);
    resize(0);
    expect(element.style.height).toBe('63px');
    loadFrame();
    resize(450);
    expect(element.style.height).toBe('');
  });

  it('opens an owner-bound specialist on user activation and samples this frame at send time', async () => {
    const close = vi.fn();
    const appChats = { openSpecialist: vi.fn(() => ({ close })) };
    const page = openPage({ appChats });
    const activation = { isActive: false };
    Object.defineProperty(navigator, 'userActivation', {
      configurable: true,
      value: activation,
    });
    try {
      document.querySelector('iframe').focus();
      page.call('auto', 'chat.open_specialist', { profile: 'assistant' });
      await page.replied('auto');
      expect(appChats.openSpecialist).not.toHaveBeenCalled();
      expect(page.errors()).toContain('auto');
      page.call('unattended', 'chat.open_app', {});
      await page.replied('unattended');
      expect(page.errors()).toContain('unattended');
      activation.isActive = true;
      page.call('send', 'chat.open_app', { message: 'run a command' });
      await page.replied('send');
      expect(page.errors()).toContain('send');
      page.call('app', 'chat.open_app', {});
      await page.replied('app');
      const [shared] = appChats.openSpecialist.mock.calls[0];
      expect(shared.profile).toBe('app');
      expect(shared.createSession).toBeUndefined();
      page.message({
        ...page.init,
        type: 'vbot.extension.chat.context',
        value: { docs: 'references/configuration.md' },
      });
      expect(shared.getUiContext()).toEqual({
        view: 'extension:alpha:main',
        docs: 'references/configuration.md',
      });
      page.call('open', 'chat.open_specialist', {
        profile: 'assistant',
        presentation: 'compact',
      });
      await page.replied('open');
      const [config] = appChats.openSpecialist.mock.calls[1];
      expect(config.profile).toBe('extension:alpha:assistant');
      expect(config.presentation).toBe('compact');
      expect(api.openExtensionPageSpecialist).not.toHaveBeenCalled();
      for (const field of ['one', 'two']) {
        page.message({
          ...page.init,
          type: 'vbot.extension.chat.context',
          value: { field },
        });
        expect(config.getUiContext()).toEqual({
          view: 'extension:alpha:main',
          field,
        });
      }
      page.message({
        ...page.init,
        type: 'vbot.extension.chat.context',
        value: { view: 'settings' },
      });
      expect(config.getUiContext()).toEqual({ view: 'extension:alpha:main' });
      await config.createSession('request');
      expect(api.openExtensionPageSpecialist).toHaveBeenCalledExactlyOnceWith(
        'alpha',
        pageRef,
        'assistant',
        'request',
      );
      component.update({ descriptor: { ...descriptor, epoch: 'other' } });
      flushSync();
      expect(close).toHaveBeenCalledOnce();
      expect(() => config.getUiContext()).toThrow();
    } finally {
      delete navigator.userActivation;
    }
  });
  it('requests interaction only for the selected participant and never returns its Chat address', async () => {
    const onNavigateToSession = vi.fn();
    const page = openPage({ sessionViewEvents: { onNavigateToSession } });
    const binding = {
      group_id: 'g',
      participant_id: 'p',
      generation_id: 'one',
    };
    api.resolveExtensionPageSession.mockResolvedValueOnce({
      ...binding,
      agent_id: 'hidden',
      session_id: 'private',
      writable: false,
    });
    page.call('participant', 'session.embed', {
      slot: '1',
      interaction: true,
      ...binding,
    });
    await page.replied('participant');
    expect(api.resolveExtensionPageSession).toHaveBeenCalledWith(
      'alpha',
      pageRef,
      'g',
      'p',
      { interaction: true, generationId: 'one' },
    );
    expect(page.reply('participant').result).toEqual({});
    const replacement = {
      ...binding,
      generation_id: 'two',
      agent_id: 'new-agent',
      session_id: 'new-session',
      writable: true,
    };
    api.resolveExtensionPageSession
      .mockRejectedValueOnce(new ApiClientError('session_replaced', 'changed'))
      .mockResolvedValueOnce(replacement);
    component.invalidate({ owner: null, change: null, revision: 1 });
    await flushReplies();
    expect(api.resolveExtensionPageSession).toHaveBeenLastCalledWith(
      'alpha',
      pageRef,
      'g',
      'p',
      { interaction: true, generationId: 'one' },
    );
    page.message({
      ...page.init,
      type: 'vbot.extension.session.bounds',
      slot: '1',
      bounds: { x: 0, y: 0, width: 400, height: 320, clip: [0, 0, 0, 0] },
    });
    flushSync();
    expect(onNavigateToSession).not.toHaveBeenCalled();
    component.invalidate({ owner: null, change: null, revision: 2 });
    expect(api.resolveExtensionPageSession).toHaveBeenCalledTimes(2);
    document.querySelector('.session-embed [role="alert"] button').click();
    await flushReplies();
    expect(api.resolveExtensionPageSession).toHaveBeenLastCalledWith(
      'alpha',
      pageRef,
      'g',
      'p',
      { interaction: true, generationId: undefined },
    );
    expect(onNavigateToSession).toHaveBeenCalledExactlyOnceWith(replacement);
    expect(JSON.stringify(page.posted())).not.toContain(replacement.session_id);
    page.call('mixed', 'session.embed', {
      ...binding,
      slot: '2',
      interaction: true,
      target: 'start',
      draft_key: 'key',
    });
    await page.replied('mixed');
    expect(page.reply('mixed').type).toBe('vbot.extension.error');
  });

  it('discards a released participant view while its address is resolving, without sending Session data to the page', async () => {
    const page = openPage();
    let finish;
    api.resolveExtensionPageSession.mockImplementationOnce(
      () =>
        new Promise((resolve) => {
          finish = resolve;
        }),
    );
    const params = { slot: '1', group_id: 'group', participant_id: 'worker' };
    page.call('mount', 'session.embed', params);
    await flushReplies();
    expect(api.resolveExtensionPageSession).toHaveBeenCalledWith(
      'alpha',
      pageRef,
      'group',
      'worker',
    );
    const bounds = { x: 0, y: 0, width: 400, height: 320, clip: [0, 0, 0, 0] };
    page.message({
      ...page.init,
      type: 'vbot.extension.session.bounds',
      slot: '1',
      bounds,
    });
    page.message({
      ...page.init,
      type: 'vbot.extension.session.release',
      slot: '1',
    });
    finish({ agent_id: 'worker', session_id: 'private' });
    await page.replied('mount');
    flushSync();
    expect(document.querySelector('.session-embed')).toBeNull();
    expect(page.reply('mount').result).toEqual({});
  });
  it.each(['session_id', 'message_id', 'editor_mode'])(
    'binds declared services and surface commands to the current page and %s context',
    async (scopeField) => {
      const onUiCommand = vi.fn().mockResolvedValue({ inserted: true });
      api.invokeExtensionPageService.mockResolvedValue({ agents: ['alpha'] });
      const page = openPage({
        onUiCommand,
        initialContext: {
          api: { version: 30, features: ['ui.contributions', 'services'] },
          ui: {
            surface: 'chat.composer.actions',
            context: { session_id: 'one', [scopeField]: 'one' },
            commands: ['composer.insert'],
          },
        },
      });
      expect(page.init.ui.context.session_id).toBe('one');
      expect(page.init.api).toEqual({
        version: 30,
        features: ['ui.contributions', 'services'],
      });
      page.call('service', 'service.query', { name: 'agent.list', params: {} });
      await page.replied('service');
      expect(api.invokeExtensionPageService).toHaveBeenCalledExactlyOnceWith(
        'alpha',
        'main',
        'epoch-a',
        'query',
        'agent.list',
        {},
      );
      expect(page.reply('service').result).toEqual({ agents: ['alpha'] });
      page.call('insert', 'ui.command', {
        name: 'composer.insert',
        params: { text: 'hello' },
      });
      await page.replied('insert');
      expect(onUiCommand).toHaveBeenCalledExactlyOnceWith('composer.insert', {
        text: 'hello',
      });
      component.update({
        ui: { context: { session_id: 'one', [scopeField]: 'two' } },
      });
      flushSync();
      page.call('obsolete', 'ui.command', {
        name: 'composer.insert',
        params: { text: 'old' },
      });
      await flushReplies();
      expect(onUiCommand).toHaveBeenCalledTimes(1);
      expect(
        page.posted().findLast((item) => item.type === 'vbot.extension.init')
          .nonce,
      ).not.toBe(page.init.nonce);
    },
  );

  it('publishes bounded searchable page metadata and reveals it inside the current frame', async () => {
    const page = openPage({ embedded: true });
    page.call('index', 'search.index', {
      entries: [
        {
          id: 'connection:one',
          label: 'One connection',
          terms: 'example.test',
        },
      ],
    });
    await page.replied('index');
    flushSync();
    const marker = document.querySelector('[data-extension-search]');
    expect(marker.dataset.searchTerms).toBe('example.test');
    expect(expandSettingsEntry({ element: marker }, document.body)).toBe(true);
    expect(page.posted().at(-1)).toMatchObject({
      type: 'vbot.extension.search.reveal',
      id: 'connection:one',
      nonce: page.init.nonce,
    });
    page.call('duplicate', 'search.index', {
      entries: [
        { id: 'a', label: 'a', terms: '' },
        { id: 'a', label: 'b', terms: '' },
      ],
    });
    await page.replied('duplicate');
    expect(page.reply('duplicate').type).toBe('vbot.extension.error');
    page.message({
      ...page.init,
      type: 'vbot.extension.layers.state',
      open: true,
    });
    flushSync();
    expect(
      document
        .querySelector('iframe')
        .classList.contains('extension-page--layer'),
    ).toBe(true);
    component.update({
      descriptor: { ...descriptor, epoch: 'epoch-b', entry_url: '/next-asset' },
    });
    flushSync();
    // Search must stop offering entries from the old registration while the
    // new frame is still loading and cannot reveal them.
    expect(document.querySelector('[data-extension-search]')).toBeNull();
    expect(
      document
        .querySelector('iframe')
        .classList.contains('extension-page--layer'),
    ).toBe(false);
    const replacement = loadFrame();
    replacement.ready();
    replacement.call('index', 'search.index', {
      entries: [{ id: 'two', label: 'Two connections', terms: 'next.test' }],
    });
    await replacement.replied('index');
    flushSync();
    expect(
      document.querySelector('[data-extension-search]').dataset.searchTerms,
    ).toBe('next.test');
  });

  it('opens explicit external HTTP links and rejects executable or credential-bearing URLs', async () => {
    const open = vi.spyOn(window, 'open').mockImplementation(() => null);
    const page = openPage();
    page.call('external', 'external.open', {
      url: 'https://example.test/docs',
    });
    await page.replied('external');
    expect(open).toHaveBeenCalledExactlyOnceWith(
      'https://example.test/docs',
      ...OPEN_OPTIONS,
    );
    for (const [i, url] of [
      'javascript:alert(1)',
      'https://user:secret@example.test',
    ].entries()) {
      page.call(`bad-${i}`, 'external.open', { url });
      await page.replied(`bad-${i}`);
      expect(page.reply(`bad-${i}`).type).toBe('vbot.extension.error');
    }
    expect(open).toHaveBeenCalledTimes(1);
    desktop.isDesktopAccessor.mockReturnValue(true);
    desktop.openDesktopExternalUrl.mockResolvedValue({});
    page.call('desktop', 'external.open', {
      url: 'https://example.test/signin',
    });
    await page.replied('desktop');
    expect(desktop.openDesktopExternalUrl).toHaveBeenCalledExactlyOnceWith(
      'https://example.test/signin',
    );
    expect(open).toHaveBeenCalledTimes(1);
    desktop.openDesktopExternalUrl.mockRejectedValue(
      new Error('Browser unavailable'),
    );
    page.call('desktop-failed', 'external.open', {
      url: 'https://example.test/signin',
    });
    await page.replied('desktop-failed');
    expect(page.reply('desktop-failed').type).toBe('vbot.extension.error');
  });

  it('opens canonical Session addresses through the shell, never a supplied URL', async () => {
    const onOpenSession = vi.fn();
    const onOpenAgent = vi.fn();
    const page = openPage({ onOpenSession, onOpenAgent });
    page.call('agent', 'agent.open', {
      agent_id: 'reviewer',
      expected_incarnation: 'stamp',
      related_scope: 'team',
    });
    await page.replied('agent');
    expect(onOpenAgent).toHaveBeenCalledExactlyOnceWith('reviewer', {
      expectedIncarnation: 'stamp',
      readRelatedAgents: expect.any(Function),
    });
    const readRelated = onOpenAgent.mock.calls[0][1].readRelatedAgents;
    const targets = {
      agents: [{ id: 'helper', name: 'Helper', placement: { kind: 'helper' } }],
      next_after: null,
    };
    operation.mockResolvedValueOnce(targets);
    await expect(readRelated('member-100')).resolves.toEqual(targets);
    expect(operation).toHaveBeenLastCalledWith(
      'alpha',
      'agent.profile_targets',
      { scope: 'team', after: 'member-100' },
      pageRef,
    );
    page.call('bad-agent', 'agent.open', { agent_id: '../reviewer' });
    await page.replied('bad-agent');
    expect(onOpenAgent).toHaveBeenCalledOnce();
    page.call('open', 'session.open', {
      address: {
        project_id: 'project',
        agent_id: 'tmp_worker',
        session_id: 'ses_one',
      },
    });
    await page.replied('open');
    expect(onOpenSession).toHaveBeenCalledExactlyOnceWith({
      agentId: 'tmp_worker@project',
      sessionId: 'ses_one',
    });
    for (const [index, address] of [
      { agent_id: 'worker', session_id: '//other' },
      { agent_id: 'worker', session_id: 'one', url: 'https://external' },
      { agent_id: 'worker@other', session_id: 'one' },
    ].entries()) {
      page.call(`bad-${index}`, 'session.open', { address });
      await page.replied(`bad-${index}`);
      expect(page.reply(`bad-${index}`).type).toBe('vbot.extension.error');
    }
    expect(onOpenSession).toHaveBeenCalledOnce();
  });

  it('permits clipboard writes from the opaque frame without granting reads or same-origin access', () => {
    mountPage();
    const frame = document.querySelector('iframe');
    expect(frame.getAttribute('sandbox')).toBe('allow-scripts');
    expect(frame.getAttribute('allow')).toBe('clipboard-write *');
  });

  it('accepts calls only after Ready from the current frame and publishes the display context', async () => {
    const page = mountPage({
      initialContext: {
        locale: 'de',
        timezone: 'Europe/Berlin',
        theme: { mode: 'dark' },
      },
    });
    const ready = { ...page.init, type: 'vbot.extension.ready' };
    message(window, ready);
    page.message(null);
    page.message({ ...ready, nonce: 'stale' });
    page.call('1', 'operation', { operation: 'read', arguments: {} });
    expect(operation).not.toHaveBeenCalled();
    expect(
      page.posted().some((data) => data.type === 'vbot.extension.context'),
    ).toBe(false);
    page.ready();
    operation.mockResolvedValue({ ok: true });
    page.call('1', 'operation', { operation: 'read', arguments: {} });
    await Promise.resolve();
    expect(operation).toHaveBeenCalledWith('alpha', 'read', {}, pageRef);
    expect(page.posted()).toContainEqual(
      expect.objectContaining({
        type: 'vbot.extension.context',
        locale: 'de',
        timezone: 'Europe/Berlin',
      }),
    );
    operation.mockRejectedValueOnce(
      new ApiClientError('revision_conflict', 'The revision changed', {
        details: { data: { reason: 'private-operation-detail' } },
      }),
    );
    page.call('conflict', 'operation', { operation: 'update', arguments: {} });
    await page.replied('conflict');
    expect(page.reply('conflict')).toMatchObject({
      type: 'vbot.extension.error',
      code: 'revision_conflict',
    });
    expect(page.reply('conflict')).not.toHaveProperty('reason');
  });

  it('spells the navigation place as the page route and moves it on route calls', async () => {
    const navigation = createStandaloneNavigation(['swarms', 'swr-a']);
    const navigate = vi.spyOn(navigation, 'navigate');
    const replace = vi.spyOn(navigation, 'replace');
    const page = openPage({ navigation });
    const routes = () =>
      page
        .posted()
        .filter((data) => data.type === 'vbot.extension.context')
        .map((data) => data.route);
    expect(page.init.route).toBe('/swarms/swr-a');
    // Back/Forward and the main navigation move the place.
    navigation.replace([]);
    flushSync();
    expect(routes().at(-1)).toBe('');
    const guardedNavigate = navigation.navigate.bind(navigation);
    let accept;
    navigate.mockImplementationOnce(
      (place) =>
        new Promise((resolve) => {
          accept = () => resolve(guardedNavigate(place));
        }),
    );
    page.call('push', 'route.push', { route: '/swarms/swr-b/usage' });
    await flushReplies();
    expect(page.reply('push')).toBeUndefined();
    accept();
    await page.replied('push');
    const posted = page.posted();
    expect(
      posted.findIndex((message) => message.id === 'push'),
    ).toBeGreaterThan(
      posted.findIndex(
        (message) =>
          message.type === 'vbot.extension.context' &&
          message.route === '/swarms/swr-b/usage',
      ),
    );
    expect(routes().at(-1)).toBe('/swarms/swr-b/usage');
    page.call('replace', 'route.replace', { route: '/profiles/prf-a' });
    await page.replied('replace');
    expect(navigate).toHaveBeenCalledWith(['swarms', 'swr-b', 'usage']);
    expect(replace).toHaveBeenLastCalledWith(['profiles', 'prf-a']);
    expect(page.reply('push').result).toEqual({});
    flushSync();
    expect(routes().at(-1)).toBe('/profiles/prf-a');
  });

  it('invalidates immediately on descriptor replacement and forwards display updates', () => {
    const page = openPage();
    component.update({
      locale: 'fr',
      timezone: 'America/New_York',
      theme: { mode: 'light' },
    });
    flushSync();
    expect(page.posted()).toContainEqual(
      expect.objectContaining({
        type: 'vbot.extension.context',
        locale: 'fr',
        timezone: 'America/New_York',
        theme: { mode: 'light' },
      }),
    );
    component.update({ descriptor: { ...descriptor, epoch: 'epoch-b' } });
    flushSync();
    expect(page.posted()).toContainEqual(
      expect.objectContaining({
        type: 'vbot.extension.invalidate',
        reason: 'descriptor_changed',
        nonce: page.init.nonce,
      }),
    );
  });

  it("forwards an Extension's changes only to its own page", () => {
    const page = openPage();
    const invalidations = () =>
      page.posted().filter((data) => data.type === 'vbot.extension.invalidate');
    const change = { resource: 'swarms', ids: ['swarm-one'], revision: 4 };
    component.invalidate({ owner: 'other', change, revision: 1 });
    expect(invalidations()).toEqual([]);
    component.invalidate({ owner: 'alpha', change, revision: 2 });
    component.invalidate({
      owner: null,
      change: { ...change, resource: 'sessions' },
      revision: 3,
    });
    // After an Extension reload every open page refreshes everything.
    component.invalidate({ owner: null, change: null, revision: 3 });
    // A change the bridge cannot carry still refreshes the page.
    component.invalidate({
      owner: 'alpha',
      change: { resource: 'swarms', ids: [7], revision: 5 },
      revision: 4,
    });
    expect(invalidations()).toEqual([
      expect.objectContaining({
        nonce: page.init.nonce,
        epoch: 'epoch-a',
        revision: 2,
        change,
      }),
      expect.objectContaining({
        reason: 'public_resource_changed',
        change: { ...change, resource: 'sessions' },
      }),
      expect.not.objectContaining({ change: expect.anything() }),
      expect.not.objectContaining({ change: expect.anything() }),
    ]);
  });

  it('holds the changes of a hidden tab and delivers them as one when it shows', () => {
    const page = openPage();
    const invalidations = () =>
      page.posted().filter((data) => data.type === 'vbot.extension.invalidate');
    let hidden = false;
    vi.spyOn(document, 'hidden', 'get').mockImplementation(() => hidden);
    const setHidden = (value) => {
      hidden = value;
      document.dispatchEvent(new Event('visibilitychange'));
    };
    const swarms = (ids, revision) => ({ resource: 'swarms', ids, revision });

    setHidden(true);
    component.invalidate({
      owner: 'alpha',
      change: swarms(['one'], 4),
      revision: 1,
    });
    component.invalidate({
      owner: 'alpha',
      change: swarms(['two', 'one'], 6),
      revision: 2,
    });
    expect(invalidations()).toEqual([]);
    setHidden(false);
    // One resource: its records together.
    expect(invalidations()).toEqual([
      expect.objectContaining({
        nonce: page.init.nonce,
        revision: 2,
        change: swarms(['one', 'two'], 6),
      }),
    ]);
    setHidden(true);
    setHidden(false);
    expect(invalidations()).toHaveLength(1);

    // Changes of several resources refresh everything.
    setHidden(true);
    component.invalidate({
      owner: 'alpha',
      change: swarms(['one'], 7),
      revision: 3,
    });
    component.invalidate({
      owner: 'alpha',
      change: { resource: 'wiki', ids: ['one'], revision: 8 },
      revision: 4,
    });
    setHidden(false);
    expect(invalidations()).toHaveLength(2);
    expect(invalidations()[1]).toMatchObject({ revision: 4 });
    expect(invalidations()[1]).not.toHaveProperty('change');
  });

  it('delivers only declared Service Resources across owners and coalesces hidden publications', () => {
    const page = openPage({
      initialDescriptor: {
        ...descriptor,
        services: ['extension:provider:read'],
      },
    });
    const invalidations = () =>
      page.posted().filter((data) => data.type === 'vbot.extension.invalidate');
    let hidden = true;
    vi.spyOn(document, 'hidden', 'get').mockImplementation(() => hidden);
    const publish = (revision, overrides = {}) =>
      component.invalidate({
        owner: 'provider',
        revision,
        change: { resource: 'extension:provider:items', ids: [], revision },
        serviceResource: {
          owner: 'provider',
          epoch: 'epoch-a',
          local_resource: 'items',
          services: ['extension:provider:read'],
          ...overrides,
        },
      });
    publish(1);
    publish(2);
    publish(3, { services: ['extension:provider:unrelated'] });
    publish(4, { epoch: 'retired-epoch' });
    expect(invalidations()).toEqual([]);
    hidden = false;
    document.dispatchEvent(new Event('visibilitychange'));
    expect(invalidations()).toEqual([
      expect.objectContaining({
        nonce: page.init.nonce,
        epoch: 'epoch-a',
        revision: 2,
        change: { resource: 'extension:provider:items', ids: [], revision: 2 },
      }),
    ]);
    // Reconnect/declaration refresh remains authoritative even when individual
    // publications were missed or belonged to a different registry epoch.
    component.invalidate({ owner: null, revision: 5 });
    expect(invalidations()).toHaveLength(2);
    expect(invalidations()[1]).not.toHaveProperty('change');
  });

  it.each([
    [
      'reload',
      () => document.querySelector('iframe').dispatchEvent(new Event('load')),
    ],
    [
      'unmount',
      async () => {
        await unmount(component);
        component = null;
      },
    ],
  ])(
    'ignores pending operation, Run-open and listing replies after frame %s',
    async (_transition, leave) => {
      let resolveOperation;
      let resolveRun;
      let resolveListing;
      operation.mockReturnValue(
        new Promise((resolve) => {
          resolveOperation = resolve;
        }),
      );
      api.openExtensionPageRun.mockReturnValue(
        new Promise((resolve) => {
          resolveRun = resolve;
        }),
      );
      api.listServerDirectory.mockReturnValue(
        new Promise((resolve) => {
          resolveListing = resolve;
        }),
      );
      const page = openPage();
      page.call('pending-operation', 'operation', {
        operation: 'read',
        arguments: {},
      });
      page.call('pending-stream', 'run.subscribe', {
        group_id: 'group',
        run_id: 'run',
      });
      page.call('pending-listing', 'directory.list', { path: null });
      expect(operation).toHaveBeenCalledOnce();
      expect(api.openExtensionPageRun).toHaveBeenCalledOnce();
      expect(api.listServerDirectory).toHaveBeenCalledOnce();
      await leave();
      const sentBefore = page.sent.mock.calls.length;
      resolveOperation({ stale: true });
      resolveRun({ stream: { url: '/api/extension-runs/stale' } });
      resolveListing({ path: '/', entries: [] });
      await flushReplies();
      expect(page.sent.mock.calls).toHaveLength(sentBefore);
      expect(api.subscribeRunEvents).not.toHaveBeenCalled();
    },
  );

  it('waits for the current iframe editor to save and rejects a pending flush on reload', async () => {
    let participant;
    const autosaveContext = {
      register: (value) => {
        participant = value;
        return () => {};
      },
    };
    const page = openPage({ autosaveContext });
    page.message({
      ...page.init,
      type: 'vbot.extension.autosave.state',
      pending: true,
    });
    expect(participant.hasPending()).toBe(true);
    const pending = participant.flush();
    const request = page.posted().at(-1);
    page.message({
      ...request,
      type: 'vbot.extension.autosave.result',
      id: 'wrong',
      saved: true,
    });
    page.message({
      ...request,
      type: 'vbot.extension.autosave.result',
      saved: true,
    });
    await expect(pending).resolves.toBe(true);
    const interrupted = participant.flush();
    document.querySelector('iframe').dispatchEvent(new Event('load'));
    await expect(interrupted).resolves.toBe(false);
  });

  it('stops sharing a released flush: the next transition asks the frame again and the left flush still settles', async () => {
    let participant;
    const autosaveContext = {
      register: (value) => {
        participant = value;
        return () => {};
      },
    };
    const page = openPage({ autosaveContext });
    page.message({
      ...page.init,
      type: 'vbot.extension.autosave.state',
      pending: true,
    });
    const left = participant.flush();
    const leftRequest = page.posted().at(-1);

    participant.release();
    expect(page.posted().at(-1)).toMatchObject({
      type: 'vbot.extension.autosave.release',
      nonce: page.init.nonce,
      epoch: page.init.epoch,
    });
    const next = participant.flush();
    const nextRequest = page.posted().at(-1);
    expect(nextRequest.type).toBe('vbot.extension.autosave.flush');
    expect(nextRequest.id).not.toBe(leftRequest.id);

    page.message({
      ...nextRequest,
      type: 'vbot.extension.autosave.result',
      saved: true,
    });
    await expect(next).resolves.toBe(true);
    page.message({
      ...leftRequest,
      type: 'vbot.extension.autosave.result',
      saved: true,
    });
    await expect(left).resolves.toBe(true);
  });

  it("holds one App layer while the current frame shows dialogs and lets Back close the page's topmost one", () => {
    vi.useFakeTimers();
    const layers = [];
    const shell = {
      registerLayer: (layer) => {
        layers.push(layer);
        return () => layers.splice(layers.indexOf(layer), 1);
      },
    };
    const page = openPage({ shell, embedded: true });
    const report = (open, fields = {}) =>
      page.message({
        ...page.init,
        type: 'vbot.extension.layers.state',
        open,
        ...fields,
      });
    report(true, { nonce: 'stale' });
    expect(layers).toHaveLength(0);
    report(true);
    report(true);
    expect(layers).toHaveLength(1);
    layers[0].close();
    expect(page.posted().at(-1)).toEqual({
      type: 'vbot.extension.layers.close',
      version: 1,
      nonce: page.init.nonce,
      epoch: 'epoch-a',
      descriptor: page.init.descriptor,
    });
    report(false);
    expect(layers).toHaveLength(0);
    report(true);
    // A reloaded page starts without layers.
    loadFrame();
    expect(layers).toHaveLength(0);
    vi.advanceTimersByTime(2000);
    flushSync();
    expect(document.querySelector('.extension-layer-exit')).toBeNull();

    const current = loadFrame();
    current.ready();
    current.message({
      ...current.init,
      type: 'vbot.extension.layers.state',
      open: true,
    });
    const frame = document.querySelector('iframe');
    layers[0].close();
    vi.advanceTimersByTime(2000);
    flushSync();
    document.querySelector('.extension-layer-exit button').click();
    flushSync();
    expect(layers).toHaveLength(0);
    expect(frame.classList.contains('extension-page--layer')).toBe(false);
    expect(document.querySelector('iframe')).toBe(frame);
  });

  it.each([
    ['the Desktop app', true, 1],
    ['a browser', false, 0],
  ])(
    'moves the App history for Back/Forward input forwarded from the current frame in %s',
    (_app, handlesInput, moves) => {
      const shell = {
        handlesInput,
        back: vi.fn(),
        forward: vi.fn(),
        registerLayer: () => () => {},
      };
      const page = mountPage({ shell });
      expect(page.init.forwardHistoryInput).toBe(handlesInput);
      const move = (direction, fields = {}) => ({
        ...page.init,
        type: 'vbot.extension.history.move',
        direction,
        ...fields,
      });
      page.message(move('back'));
      page.ready();
      message(window, move('back'));
      page.message(move('back', { nonce: 'stale' }));
      page.message(move('up'));
      page.message(move('back'));
      page.message(move('forward'));
      expect(shell.back).toHaveBeenCalledTimes(moves);
      expect(shell.forward).toHaveBeenCalledTimes(moves);
    },
  );

  it.each([
    [128 * 1024, (result) => ({ type: 'vbot.extension.result', result })],
    [8 * 1024 * 1024, () => ({ type: 'vbot.extension.error' })],
  ])(
    'settles a catalog reply of %i bytes instead of dropping it',
    async (size, expected) => {
      const page = openPage();
      const result = { catalog: { description: 'x'.repeat(size) } };
      operation.mockResolvedValue(result);
      page.call('catalog', 'operation', {
        operation: 'catalog',
        arguments: {},
      });
      await flushReplies();
      expect(page.reply('catalog')).toMatchObject(expected(result));
    },
  );

  it('keeps the page owner pane widths and sends them with the next init', () => {
    localStorage.clear();
    localStorage.setItem(
      'vbot.extensionPane.beta:vbot.secondaryPane.list',
      '300',
    );
    const page = mountPage();
    expect(page.init.paneWidths).toEqual({});
    page.ready();
    page.message({
      ...page.init,
      type: 'vbot.extension.pane.width',
      key: 'vbot.secondaryPane.list',
      width: 340,
    });
    page.message({
      ...page.init,
      type: 'vbot.extension.pane.width',
      key: '../escape',
      width: 360,
    });
    expect(
      localStorage.getItem('vbot.extensionPane.alpha:vbot.secondaryPane.list'),
    ).toBe('340');
    expect(localStorage.length).toBe(2);
    expect(loadFrame().init.paneWidths).toEqual({
      'vbot.secondaryPane.list': 340,
    });
    localStorage.clear();
  });

  it('hands a revisited page the state it last reported, per registration', () => {
    const viewMemory = createViewMemory();
    const page = mountPage({ viewMemory });
    expect(page.init.viewMemory).toBeNull();
    const report = (value) =>
      page.message({ ...page.init, type: 'vbot.extension.view_memory', value });
    report({ early: true });
    page.ready();
    report({ jobs: [1, 2] });
    report(['not', 'an', 'object']);
    expect(loadFrame().init.viewMemory).toEqual({ jobs: [1, 2] });

    component.update({ descriptor: { ...descriptor, epoch: 'epoch-b' } });
    flushSync();
    expect(loadFrame().init.viewMemory).toBeNull();
  });

  it('reads and changes the favorite Models for the page', async () => {
    const page = openPage();

    page.call('read', 'favorite_models.list', {});
    await page.replied('read');
    expect(page.reply('read')).toMatchObject({
      type: 'vbot.extension.result',
      result: { models: ['a/b'] },
    });

    page.call('change', 'favorite_models.set', {
      model: 'a/b',
      favorite: false,
    });
    await page.replied('change');
    expect(api.setModelFavorite).toHaveBeenCalledWith('a/b', false);
  });

  it('forwards Tool cancellation only from the current page frame', async () => {
    const page = openPage();
    const request = {
      ...page.init,
      type: 'vbot.extension.call',
      id: 'cancel-a',
      method: 'run.cancel_tool',
      params: { group_id: 'group-a', run_id: 'run-a', tool_call_id: 'call-a' },
    };
    message(window, request);
    page.message({ ...request, nonce: 'stale' });
    expect(api.cancelExtensionPageToolCall).not.toHaveBeenCalled();
    page.message(request);
    await page.replied('cancel-a');
    expect(api.cancelExtensionPageToolCall).toHaveBeenCalledWith(
      'alpha',
      pageRef,
      'group-a',
      'run-a',
      'call-a',
    );
    expect(page.reply('cancel-a').result).toEqual({ ok: true });
  });

  it('lists server folders for the current page frame and keeps the reason of a failed listing', async () => {
    const page = openPage();
    const listing = {
      path: 'C:/work',
      parent: 'C:/',
      entries: [{ name: 'src', kind: 'directory', link: false, hidden: false }],
      truncated: false,
      separator: '\\',
    };
    api.listServerDirectory.mockResolvedValueOnce(listing);
    const request = {
      ...page.init,
      type: 'vbot.extension.call',
      id: 'list',
      method: 'directory.list',
      params: { path: 'C:/work', include_files: true, prefix: 'sr' },
    };
    message(window, request);
    page.message({ ...request, nonce: 'stale' });
    expect(api.listServerDirectory).not.toHaveBeenCalled();
    page.message(request);
    await page.replied('list');
    expect(api.listServerDirectory).toHaveBeenCalledWith({
      path: 'C:/work',
      include_files: true,
      prefix: 'sr',
    });
    expect(page.reply('list').result).toEqual(listing);

    api.listServerDirectory.mockRejectedValueOnce(
      new ApiClientError('domain_error', 'Folder not found', {
        details: {
          code: 'domain_error',
          message: 'Folder not found',
          data: { reason: 'not_found' },
        },
      }),
    );
    page.call('missing', 'directory.list', { path: 'src', root: 'C:/work' });
    page.call('invalid', 'directory.list', { path: 7 });
    page.call('bad-prefix', 'directory.list', { path: 'C:/', prefix: 7 });
    await page.replied('missing');
    await page.replied('invalid');
    await page.replied('bad-prefix');
    expect(api.listServerDirectory).toHaveBeenLastCalledWith({
      path: 'src',
      root: 'C:/work',
      include_files: false,
      prefix: null,
    });
    expect(page.reply('missing')).toMatchObject({
      type: 'vbot.extension.error',
      error: 'Folder not found',
      code: 'domain_error',
      reason: 'not_found',
    });
    expect(page.errors().sort()).toEqual(['bad-prefix', 'invalid', 'missing']);
    expect(api.listServerDirectory).toHaveBeenCalledTimes(2);
  });
});

describe('ExtensionPage file links', () => {
  it('opens only files projected by its current owner-bound history response', async () => {
    const open = vi.spyOn(window, 'open').mockImplementation(() => null);
    const page = openPage();
    history.mockResolvedValue({
      messages: [{ role: 'assistant', content: 'report' }],
      file_urls: ['/api/files/capability.signature'],
    });
    const historyParams = {
      group_id: 'group-a',
      participant_id: 'participant-a',
      query: { limit: 1 },
    };
    page.call('history', 'history.read', historyParams);
    await flushReplies();
    expect(history).toHaveBeenCalledWith(
      'alpha',
      pageRef,
      'group-a',
      'participant-a',
      { limit: 1 },
    );
    expect(page.reply('history').type).toBe('vbot.extension.result');

    for (const [id, url] of [
      ['allowed', '/api/files/capability.signature'],
      ['forged', '/api/files/forged.signature'],
      ['script', 'javascript:alert(1)'],
      ['credentials', 'https://user:secret@example.com/report'],
      ['external', 'https://example.com/report'],
    ])
      page.call(id, 'media.open', { url });
    await flushReplies();
    expect(open.mock.calls).toEqual([
      [
        window.location.origin + '/api/files/capability.signature',
        ...OPEN_OPTIONS,
      ],
      ['https://example.com/report', ...OPEN_OPTIONS],
    ]);
    expect(page.errors()).toEqual(['forged', 'script', 'credentials']);
    expect(page.reply('forged').error).toBe(
      t('extensions.page.fileUnavailable'),
    );
    expect(page.reply('script').error).toBe(t('extensions.page.invalidLink'));

    const url = window.location.origin + '/api/files/capability.signature';
    desktop.isDesktopAccessor.mockReturnValue(true);
    page.call('external-file', 'external.open', { url });
    await page.replied('external-file');
    expect(desktop.openDesktopExternalUrl).toHaveBeenCalledExactlyOnceWith(url);

    const reloaded = loadFrame();
    reloaded.ready();
    reloaded.call('expired-file', 'link.open', {
      url: '/api/files/capability.signature',
    });
    reloaded.call('expired-external', 'external.open', { url });
    await flushReplies();
    expect(open).toHaveBeenCalledTimes(2);
    expect(desktop.openDesktopExternalUrl).toHaveBeenCalledOnce();
    expect(reloaded.errors()).toContain('expired-file');
    expect(reloaded.errors()).toContain('expired-external');
  });

  it('keeps file links from every loaded history page and rejects stale participant replies', async () => {
    const open = vi.spyOn(window, 'open').mockImplementation(() => null);
    const page = openPage();
    const read = (id, participant, query = {}) =>
      page.call(id, 'history.read', {
        group_id: 'group-a',
        participant_id: participant,
        query,
      });
    for (const [id, query] of [
      ['newest', {}],
      ['oldest', { before: 'older' }],
    ]) {
      history.mockResolvedValueOnce({
        file_urls: [`/api/files/${id}.signature`],
      });
      read(id, 'participant-a', query);
      await page.replied(id);
    }
    // A Run's earlier steps grant their files like a History page.
    runChildren.mockResolvedValueOnce({
      file_urls: ['/api/files/earlier.signature'],
    });
    page.call('earlier', 'history.children', {
      group_id: 'group-a',
      participant_id: 'participant-a',
      run_id: 'run-a',
      before: 'step-3',
      history_generation: 'generation',
      limit: 100,
    });
    await page.replied('earlier');
    expect(runChildren).toHaveBeenCalledExactlyOnceWith(
      'alpha',
      pageRef,
      'group-a',
      'participant-a',
      {
        runId: 'run-a',
        before: 'step-3',
        historyGeneration: 'generation',
        limit: 100,
      },
    );
    // So does the whole call of a Tool row.
    toolCall.mockResolvedValueOnce({ file_urls: ['/api/files/raw.signature'] });
    page.call('raw', 'history.tool_call', {
      group_id: 'group-a',
      participant_id: 'participant-a',
      run_id: 'run-a',
      tool_id: 'tool-a',
      history_generation: 'generation',
    });
    await page.replied('raw');
    expect(toolCall).toHaveBeenCalledExactlyOnceWith(
      'alpha',
      pageRef,
      'group-a',
      'participant-a',
      { runId: 'run-a', toolId: 'tool-a', historyGeneration: 'generation' },
    );
    for (const id of ['newest', 'oldest', 'earlier', 'raw'])
      page.call(`open-${id}`, 'link.open', {
        url: `/api/files/${id}.signature`,
      });
    expect(open).toHaveBeenCalledTimes(4);

    const stale = Promise.withResolvers();
    history.mockReturnValueOnce(stale.promise);
    read('stale', 'participant-a');
    const returning = Promise.withResolvers();
    history.mockReturnValueOnce(returning.promise);
    read('returning', 'participant-a');
    history.mockResolvedValueOnce({
      file_urls: ['/api/files/current.signature'],
    });
    read('current', 'participant-b');
    await page.replied('current');
    stale.resolve({ file_urls: ['/api/files/stale.signature'] });
    await page.replied('stale');
    for (const id of ['newest', 'oldest', 'earlier', 'raw', 'stale', 'current'])
      page.call(`after-switch-${id}`, 'link.open', {
        url: `/api/files/${id}.signature`,
      });
    await page.replied('after-switch-current');
    history.mockResolvedValueOnce({ file_urls: [] });
    read('visit-again', 'participant-a');
    await page.replied('visit-again');
    returning.resolve({ file_urls: ['/api/files/returning.signature'] });
    await page.replied('returning');
    page.call('after-return', 'link.open', {
      url: '/api/files/returning.signature',
    });
    expect(open).toHaveBeenCalledTimes(5);
    expect(open).toHaveBeenLastCalledWith(
      window.location.origin + '/api/files/current.signature',
      ...OPEN_OPTIONS,
    );
    expect(page.errors()).toEqual([
      'after-switch-newest',
      'after-switch-oldest',
      'after-switch-earlier',
      'after-switch-raw',
      'after-switch-stale',
      'after-return',
    ]);
  });

  it.each([
    ['group-a', 'participant-b'],
    ['group-b', 'participant-a'],
  ])(
    'opens streamed file links only for the selected history scope (switch to %s/%s)',
    async (groupId, participantId) => {
      const open = vi.spyOn(window, 'open').mockImplementation(() => null);
      let transport;
      api.openExtensionPageRun.mockResolvedValue({
        stream: { url: '/api/extension-runs/current' },
        participant_id: 'participant-a',
        replay_through_sequence: 0,
      });
      api.subscribeRunEvents.mockImplementation((_url, handlers) => {
        transport = handlers;
        return { close: vi.fn() };
      });
      history.mockResolvedValue({ messages: [], file_urls: [] });
      const page = openPage();
      const call = async (id, method, params) => {
        page.call(id, method, params);
        await page.replied(id);
      };
      await call('history-a', 'history.read', {
        group_id: 'group-a',
        participant_id: 'participant-a',
      });
      await call('stream-a', 'run.subscribe', {
        group_id: 'group-a',
        run_id: 'run-a',
      });
      const stream = (sequence, token) =>
        transport.onEvent({
          type: 'assistant_output',
          data: {
            run_id: 'run-a',
            sequence,
            payload: {
              message: {
                content: `[result](/api/files/${token}.signature) [unverified](/api/files/forged.signature)`,
              },
            },
            file_urls: [`/api/files/${token}.signature`],
          },
        });
      stream(1, 'fresh');
      await call('open-fresh', 'link.open', {
        url: '/api/files/fresh.signature',
      });
      expect(open).toHaveBeenCalledExactlyOnceWith(
        `${window.location.origin}/api/files/fresh.signature`,
        ...OPEN_OPTIONS,
      );
      expect(history).toHaveBeenCalledOnce();
      await call('open-forged', 'link.open', {
        url: '/api/files/forged.signature',
      });
      await call('history-next', 'history.read', {
        group_id: groupId,
        participant_id: participantId,
      });
      stream(2, 'late');
      await call('open-late', 'media.open', {
        url: '/api/files/late.signature',
      });
      await call('open-old', 'link.open', {
        url: '/api/files/fresh.signature',
      });
      await call('history-return', 'history.read', {
        group_id: 'group-a',
        participant_id: 'participant-a',
      });
      stream(3, 'retired');
      await call('open-retired', 'link.open', {
        url: '/api/files/retired.signature',
      });
      expect(open).toHaveBeenCalledOnce();
      expect(page.errors()).toEqual([
        'open-forged',
        'open-late',
        'open-old',
        'open-retired',
      ]);
    },
  );
});

describe('ExtensionPage Run streams', () => {
  it('forwards the canonical events of the API subscriber to the Extension page', async () => {
    const actual = await vi.importActual('$lib/api.js');
    let source;
    class ReviewEventSource extends EventTarget {
      constructor() {
        super();
        source = this;
      }
      close() {}
    }
    api.openExtensionPageRun.mockResolvedValue({
      stream: { url: '/api/extension-runs/review' },
      replay_through_sequence: 3,
    });
    api.subscribeRunEvents.mockImplementation((url, handlers) =>
      actual.subscribeRunEvents(url, handlers, {
        EventSource: ReviewEventSource,
      }),
    );
    const page = openPage();
    page.call('review-sub', 'run.subscribe', {
      group_id: 'review-group',
      run_id: 'review-run',
    });
    await page.replied('review-sub');
    expect(page.reply('review-sub').result).toMatchObject({
      live: true,
      subscription_id: 'review-sub',
      replay_through_sequence: 3,
    });
    const events = [
      ['assistant_output_delta', { content_delta: 'live-sentinel' }],
      [
        'tool_call_output',
        {
          tool_call_id: 'tool-a',
          command_id: 'cmd_a',
          output: 'tool-output-sentinel',
        },
      ],
      [
        'model_step_usage',
        { context_usage: { tokens: 2468, estimated: true } },
      ],
    ];
    for (const [index, [type, payload]] of events.entries())
      source.dispatchEvent(
        new MessageEvent(type, {
          data: JSON.stringify({
            run_id: 'review-run',
            sequence: index + 3,
            payload,
          }),
        }),
      );
    const forwarded = page
      .posted()
      .filter((data) => data.type === 'vbot.extension.stream');
    expect(forwarded.map((data) => data.id)).toEqual([
      'review-sub',
      'review-sub',
      'review-sub',
    ]);
    expect(forwarded.map((data) => data.event)).toEqual(
      events.map(([type, payload], index) => ({
        type,
        run_id: 'review-run',
        sequence: index + 3,
        payload,
      })),
    );
  });
});

describe('ExtensionPage Run stream recovery', () => {
  const initial = { stream: { url: '/api/extension-runs/initial' } };

  // Subscribes a ready page after `afterSequence`; the test drives each
  // transport the host opens through `streams`.
  async function subscribe(afterSequence = 4, options = {}) {
    vi.useFakeTimers();
    vi.spyOn(Math, 'random').mockReturnValue(0.5);
    const streams = [];
    api.subscribeRunEvents.mockImplementation((url, handlers, options) => {
      const stream = { url, handlers, options, close: vi.fn() };
      streams.push(stream);
      return stream;
    });
    api.openExtensionPageRun.mockResolvedValueOnce(initial);
    api.openExtensionPageRun.mockResolvedValue({
      stream: { url: '/api/extension-runs/fresh' },
    });
    const page = openPage();
    page.call('sub', 'run.subscribe', {
      group_id: 'group',
      run_id: 'run',
      after_sequence: afterSequence,
      ...options,
    });
    await vi.advanceTimersByTimeAsync(0);
    return {
      page,
      streams,
      opens: () => api.openExtensionPageRun.mock.calls.map((call) => call[4]),
      forwarded: () =>
        page
          .posted()
          .filter((data) => data.type === 'vbot.extension.stream')
          .map((data) => data.event.sequence),
      resyncs: () =>
        page
          .posted()
          .filter(
            (data) =>
              data.type === 'vbot.extension.invalidate' &&
              data.reason === 'run_stream_recovered' &&
              data.nonce === page.init.nonce,
          ).length,
    };
  }
  const deliver = (stream, type, sequence) =>
    stream.handlers.onEvent({ type, data: { run_id: 'run', sequence } });

  it('abandons a late initial capability read before it can open an orphan stream', async () => {
    vi.useFakeTimers();
    const pending = Promise.withResolvers();
    api.openExtensionPageRun.mockReturnValue(pending.promise);
    const page = openPage();
    page.call('sub', 'run.subscribe', { group_id: 'group', run_id: 'run' });
    await vi.advanceTimersByTimeAsync(31_000);
    expect(api.openExtensionPageRun.mock.calls[0][5].signal.aborted).toBe(true);
    pending.resolve(initial);
    await vi.advanceTimersByTimeAsync(0);

    expect(api.subscribeRunEvents).not.toHaveBeenCalled();
    expect(page.reply('sub')).toMatchObject({ type: 'vbot.extension.error' });
  });

  it('reports a transport that cannot start without leaving a watchdog behind', async () => {
    vi.useFakeTimers();
    api.openExtensionPageRun.mockResolvedValue(initial);
    api.subscribeRunEvents.mockImplementation(() => {
      throw new Error('EventSource unavailable');
    });
    const page = openPage();
    page.call('sub', 'run.subscribe', { group_id: 'group', run_id: 'run' });
    await vi.advanceTimersByTimeAsync(0);
    expect(page.reply('sub')).toMatchObject({
      type: 'vbot.extension.error',
      error: 'EventSource unavailable',
    });
    expect(vi.getTimerCount()).toBe(0);
  });

  it('reopens after the last delivered sequence and ignores retired transports', async () => {
    // A windowed timeline reopens with the same step window.
    const { streams, opens, forwarded, resyncs } = await subscribe(4, {
      timeline: true,
      child_limit: 100,
    });
    deliver(streams[0], 'assistant_output_delta', 5);
    streams[0].handlers.onError();
    expect(streams[0].close).toHaveBeenCalledOnce();
    deliver(streams[0], 'run_completed', 6);
    await vi.advanceTimersByTimeAsync(500);
    expect(api.openExtensionPageRun).toHaveBeenLastCalledWith(
      'alpha',
      pageRef,
      'group',
      'run',
      5,
      { timeline: true, childLimit: 100, signal: expect.any(AbortSignal) },
    );
    expect(api.openExtensionPageRun.mock.calls[0][5]).toEqual({
      timeline: true,
      childLimit: 100,
      signal: expect.any(AbortSignal),
    });
    expect(streams[1].options.afterSequence).toBe(5);
    expect(resyncs()).toBe(1);
    deliver(streams[1], 'assistant_output_delta', 5);
    deliver(streams[1], 'run_completed', 6);
    expect(forwarded()).toEqual([5, 6]);
    await vi.advanceTimersByTimeAsync(60_000);
    expect(opens()).toEqual([4, 5]);
  });

  it('treats heartbeats as liveness and recovers a silently stalled stream', async () => {
    const { streams, opens } = await subscribe();
    await vi.advanceTimersByTimeAsync(20_000);
    streams[0].handlers.onHeartbeat();
    await vi.advanceTimersByTimeAsync(20_000);
    expect(opens()).toEqual([4]);
    await vi.advanceTimersByTimeAsync(5_500);
    expect(opens()).toEqual([4, 4]);
  });

  it('invalidates page snapshots once when the Run has no replay stream left', async () => {
    const { streams, opens, resyncs } = await subscribe();
    api.openExtensionPageRun.mockResolvedValue({ stream: null });
    streams[0].handlers.onError();
    await vi.advanceTimersByTimeAsync(500);
    expect(streams[0].close).toHaveBeenCalledOnce();
    expect(resyncs()).toBe(1);
    await vi.advanceTimersByTimeAsync(60_000);
    expect(opens()).toEqual([4, 4]);
    expect(streams).toHaveLength(1);
  });

  it('retries a failed capability refresh with backoff', async () => {
    const { streams, opens } = await subscribe();
    api.openExtensionPageRun.mockRejectedValueOnce(new Error('offline'));
    streams[0].handlers.onError();
    await vi.advanceTimersByTimeAsync(500);
    expect(opens()).toHaveLength(2);
    expect(streams).toHaveLength(1);
    await vi.advanceTimersByTimeAsync(1000);
    expect(opens()).toHaveLength(3);
    expect(streams).toHaveLength(2);
  });

  it('cancels stalled capability refreshes and stops retrying after unsubscribe', async () => {
    const { page, streams, opens, resyncs } = await subscribe();
    const recoveries = [];
    api.openExtensionPageRun.mockImplementation(
      (_name, _page, _group, _run, _sequence, { signal }) =>
        new Promise((resolve) => recoveries.push({ resolve, signal })),
    );
    streams[0].handlers.onError();
    await vi.advanceTimersByTimeAsync(500);
    expect(opens()).toHaveLength(2);
    expect(recoveries[0].signal?.aborted).toBe(false);

    await vi.advanceTimersByTimeAsync(25_000);
    expect(recoveries[0].signal.aborted).toBe(true);
    await vi.advanceTimersByTimeAsync(1_000);
    expect(opens()).toHaveLength(3);
    expect(recoveries[1].signal.aborted).toBe(false);

    page.call('unsub', 'run.unsubscribe', { id: 'sub' });
    expect(recoveries[1].signal.aborted).toBe(true);
    for (const recovery of recoveries)
      recovery.resolve({ stream: { url: '/api/extension-runs/late' } });
    await vi.advanceTimersByTimeAsync(0);
    streams[0].handlers.onError();
    await vi.advanceTimersByTimeAsync(60_000);
    expect(opens()).toHaveLength(3);
    expect(streams).toHaveLength(1);
    expect(resyncs()).toBe(0);
    expect(vi.getTimerCount()).toBe(0);
  });
});
