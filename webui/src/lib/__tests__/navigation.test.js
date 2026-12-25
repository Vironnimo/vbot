import { describe, expect, it, vi } from 'vitest';

import {
  createNavigator,
  locationFromHash,
  locationHash,
  sessionLinkFromSearch,
} from '../navigation.svelte.js';

// A browser session history with the browser's semantics: pushState drops the
// forward entries, go() traverses asynchronously and then fires popstate, and
// going below the first entry leaves the document.
function createBrowser({ hash = '', search = '', entries = null } = {}) {
  const listeners = new Map();
  const stack = entries ?? [{ state: null, url: `/${search}${hash}` }];
  let index = stack.length - 1;
  const location = { pathname: '/', search, hash };
  const setUrl = (url) => {
    const hashAt = url.indexOf('#');
    location.hash = hashAt >= 0 ? url.slice(hashAt) : '';
    const queryAt = url.indexOf('?');
    location.search =
      queryAt >= 0 ? url.slice(queryAt, hashAt >= 0 ? hashAt : undefined) : '';
  };
  const copy = (value) => (value == null ? null : structuredClone(value));
  const browser = {
    left: false,
    location,
    stack,
    get index() {
      return index;
    },
    history: {
      get state() {
        return stack[index]?.state ?? null;
      },
      pushState: vi.fn((state, _title, url) => {
        stack.length = index + 1;
        stack.push({ state: copy(state), url });
        index += 1;
        setUrl(url);
      }),
      replaceState: vi.fn((state, _title, url) => {
        stack[index] = { state: copy(state), url: url ?? stack[index].url };
        setUrl(stack[index].url);
      }),
      go(steps) {
        Promise.resolve().then(() => {
          const target = index + steps;
          if (target < 0) {
            browser.left = true;
            return;
          }
          if (target >= stack.length || steps === 0) return;
          index = target;
          setUrl(stack[index].url);
          browser.dispatch('popstate', { state: copy(stack[index].state) });
        });
      },
      back() {
        this.go(-1);
      },
      forward() {
        this.go(1);
      },
    },
    window: {
      location,
      addEventListener: (type, listener) => {
        if (!listeners.has(type)) listeners.set(type, new Set());
        listeners.get(type).add(listener);
      },
      removeEventListener: (type, listener) =>
        listeners.get(type)?.delete(listener),
    },
    dispatch(type, event) {
      for (const listener of listeners.get(type) ?? []) listener(event);
    },
    // A reload: the same entries and position, a new page.
    reloaded() {
      return createBrowser({
        hash: location.hash,
        search: location.search,
        entries: stack.slice(),
      }).at(index);
    },
    at(position) {
      index = position;
      setUrl(stack[index].url);
      return browser;
    },
  };
  return browser;
}

function createStorage() {
  const values = new Map();
  return {
    getItem: (key) => values.get(key) ?? null,
    setItem: (key, value) => values.set(key, String(value)),
  };
}

const VIEWS = ['chat', 'agents', 'skills', 'settings', 'debug'];

function setup({ browser = createBrowser(), storage, ...options } = {}) {
  const navigator = createNavigator({
    defaultView: 'chat',
    isKnownView: (view) => VIEWS.includes(view),
    browserHistory: browser.history,
    browserWindow: browser.window,
    storage: storage ?? createStorage(),
    ...options,
  });
  navigator.start();
  return { navigator, browser };
}

const settle = async () => {
  for (let round = 0; round < 6; round += 1) await Promise.resolve();
};

const shown = (navigator) => {
  const { view, place, extra } = navigator.location;
  return { view, place, extra };
};

describe('location URLs', () => {
  it('round-trips view and encoded place segments through the hash', () => {
    const location = {
      view: 'skills',
      place: ['agent:alpha', 'pkg/with space'],
      extra: null,
    };

    const hash = locationHash(location);

    expect(hash).toBe('#skills/agent:alpha/pkg%2Fwith%20space');
    expect(locationFromHash(hash)).toEqual(location);
    expect(locationFromHash('#/settings')).toEqual({
      view: 'settings',
      place: [],
      extra: null,
    });
  });

  it('takes a Session link out of the query and keeps other parameters', () => {
    expect(
      sessionLinkFromSearch(
        '?accessor=desktop&open_agent=a%40p&open_session=s',
      ),
    ).toEqual({
      target: { agentId: 'a@p', sessionId: 's' },
      search: '?accessor=desktop',
    });
    expect(sessionLinkFromSearch('?open_agent=a')).toEqual({
      target: null,
      search: '',
    });
    expect(sessionLinkFromSearch('?accessor=desktop')).toBeNull();
  });
});

describe('createNavigator', () => {
  it('starts at the hash location, or the default view for an unknown one', () => {
    const { navigator, browser } = setup({
      browser: createBrowser({ hash: '#skills/all/pkg' }),
    });
    expect(shown(navigator)).toEqual({
      view: 'skills',
      place: ['all', 'pkg'],
      extra: null,
    });
    expect(browser.stack).toHaveLength(1);

    const unknown = setup({ browser: createBrowser({ hash: '#nowhere/x' }) });
    expect(shown(unknown.navigator).view).toBe('chat');
    expect(unknown.browser.location.hash).toBe('#chat');
  });

  it('opens a retired destination where its content lives now', () => {
    const relocate = (location) =>
      location.view === 'prompt'
        ? { view: 'agents', place: ['~prompt', ...location.place], extra: null }
        : null;
    const { navigator, browser } = setup({
      browser: createBrowser({ hash: '#prompt/edit' }),
      relocate,
    });
    expect(shown(navigator)).toEqual({
      view: 'agents',
      place: ['~prompt', 'edit'],
      extra: null,
    });
    expect(browser.location.hash).toBe('#agents/~prompt/edit');

    navigator.navigate('chat');
    navigator.open('prompt');
    expect(shown(navigator).place).toEqual(['~prompt']);
  });

  it('records each user step as one entry and corrections in place', () => {
    const { navigator, browser } = setup();
    const skills = navigator.view('skills');

    navigator.navigate('skills');
    skills.replace(['all']);
    skills.navigate(['all', 'pkg']);
    skills.navigate(['all', 'pkg']);

    expect(browser.stack.map((entry) => entry.url)).toEqual([
      '/#chat',
      '/#skills/all',
      '/#skills/all/pkg',
    ]);
    expect(skills.place).toEqual(['all', 'pkg']);
    expect(navigator.location.origin).toBe('view');
  });

  it('restores earlier and later places on Back and Forward', async () => {
    const { navigator, browser } = setup();
    navigator.navigate('agents', ['alpha']);
    navigator.navigate('settings', ['providers']);

    navigator.back();
    await settle();
    expect(shown(navigator)).toEqual({
      view: 'agents',
      place: ['alpha'],
      extra: null,
    });
    expect(navigator.location.origin).toBe('history');

    navigator.forward();
    await settle();
    expect(shown(navigator).place).toEqual(['providers']);
    expect(browser.location.hash).toBe('#settings/providers');
  });

  it('keeps Back and Forward usable when the browser denies session storage', async () => {
    const descriptor = Object.getOwnPropertyDescriptor(
      globalThis,
      'sessionStorage',
    );
    Object.defineProperty(globalThis, 'sessionStorage', {
      configurable: true,
      get() {
        throw new DOMException('Storage disabled', 'SecurityError');
      },
    });
    try {
      const browser = createBrowser();
      const navigator = createNavigator({
        defaultView: 'chat',
        browserHistory: browser.history,
        browserWindow: browser.window,
      });
      navigator.start();
      navigator.navigate('agents', ['alpha']);
      navigator.back();
      await settle();
      expect(shown(navigator).view).toBe('chat');
      navigator.forward();
      await settle();
      expect(shown(navigator).place).toEqual(['alpha']);
      navigator.destroy();
    } finally {
      if (descriptor)
        Object.defineProperty(globalThis, 'sessionStorage', descriptor);
      else delete globalThis.sessionStorage;
    }
  });

  it('returns to the last place of a view and keeps the shown view in place', async () => {
    const { navigator, browser } = setup();
    navigator.navigate('skills', ['all', 'pkg']);
    navigator.navigate('agents', ['alpha']);

    navigator.open('skills');
    expect(shown(navigator).place).toEqual(['all', 'pkg']);
    const revision = navigator.location.revision;

    expect(navigator.open('skills')).toBe(false);
    expect(shown(navigator).place).toEqual(['all', 'pkg']);
    expect(navigator.location.revision).toBe(revision);

    navigator.back();
    await settle();
    expect(shown(navigator)).toEqual({
      view: 'agents',
      place: ['alpha'],
      extra: null,
    });
    expect(browser.location.hash).toBe('#agents/alpha');
  });

  it('goes up through Back when the parent is the previous entry', async () => {
    const { navigator, browser } = setup();
    const skills = navigator.view('skills');
    navigator.navigate('skills', ['all']);
    skills.navigate(['all', 'pkg']);

    skills.up(['all']);
    await settle();

    expect(shown(navigator).place).toEqual(['all']);
    expect(browser.stack).toHaveLength(3);
    navigator.forward();
    await settle();
    expect(shown(navigator).place).toEqual(['all', 'pkg']);

    // Without that parent entry, going up is a new step.
    navigator.navigate('skills', ['shared', 'other']);
    skills.up(['shared']);
    expect(browser.stack.at(-1).url).toBe('/#skills/shared');
  });

  it('closes the topmost layer on Back or Forward and stays at the current place', async () => {
    const storage = createStorage();
    const { navigator, browser } = setup({ storage });
    navigator.navigate('agents', ['alpha']);
    const below = vi.fn();
    const top = vi.fn();
    const releaseBelow = navigator.registerLayer({ close: below });
    const releaseTop = navigator.registerLayer({ close: top });

    browser.history.back();
    await settle();

    expect(top).toHaveBeenCalledTimes(1);
    expect(below).not.toHaveBeenCalled();
    expect(shown(navigator).view).toBe('agents');
    expect(browser.location.hash).toBe('#agents/alpha');
    expect(browser.index).toBe(1);

    // The app's own Back (keys, mouse buttons) closes it
    // directly, also where no entry lies behind.
    expect(navigator.forward()).toBe(true);
    expect(top).toHaveBeenCalledTimes(2);
    expect(browser.index).toBe(1);

    releaseTop();
    releaseBelow();
    navigator.back();
    await settle();
    expect(shown(navigator).view).toBe('chat');

    // A linked hash replaces the old forward entry even if a layer
    // dismisses the move. A reload must preserve that replacement.
    const release = navigator.registerLayer({ close: () => release() });
    browser.history.pushState(null, '', '/#skills/all');
    browser.dispatch('popstate', { state: null });
    await settle();
    expect(browser.location.hash).toBe('#chat');
    const next = setup({ storage, browser: browser.reloaded() });
    next.navigator.forward();
    await settle();
    expect(next.browser.location.hash).toBe('#skills/all');
  });

  it('runs every navigation through the gate and applies Back once it opens', async () => {
    let held = null;
    const gate = vi.fn((action) => {
      if (held === false) return action();
      held = action;
      return false;
    });
    const { navigator, browser } = setup({ gate });
    held = false;
    navigator.navigate('agents', ['alpha']);
    held = null;

    browser.history.back();
    await settle();
    // Pending edits hold the view; its corrections cannot touch the entry.
    expect(shown(navigator).view).toBe('agents');
    expect(navigator.view('agents').replace(['beta'])).toBe(false);

    held();
    expect(shown(navigator).view).toBe('chat');
    expect(browser.location.hash).toBe('#chat');

    navigator.open('agents');
    navigator.remapAll((location) =>
      location.view === 'agents' ? { ...location, place: ['beta'] } : location,
    );
    held();
    expect(browser.location.hash).toBe('#agents/beta');
    expect(gate).toHaveBeenCalledTimes(3);
  });

  it('returns the browser to the shown entry when the gate drops a pending Back', async () => {
    let hold = false;
    const gate = vi.fn((action) => (hold ? false : action()));
    const { navigator, browser } = setup({ gate });
    navigator.navigate('agents', ['alpha']);
    navigator.navigate('settings', ['providers']);
    hold = true;

    browser.history.back();
    await settle();
    expect(browser.location.hash).toBe('#agents/alpha');
    expect(navigator.cancelPendingMove()).toBe(true);
    await settle();
    expect(browser.index).toBe(2);
    expect(browser.location.hash).toBe('#settings/providers');
    expect(navigator.view('settings').replace(['voice'])).toBe(true);

    // Back again while a layer is open whose close drops the pending move:
    // the layer bounce and the return chain up to the shown entry.
    browser.history.back();
    await settle();
    const release = navigator.registerLayer({
      close: () => navigator.cancelPendingMove(),
    });
    browser.history.back();
    await settle();
    release();
    expect(browser.index).toBe(2);
    expect(browser.location.hash).toBe('#settings/voice');
    expect(shown(navigator).place).toEqual(['voice']);
    expect(navigator.cancelPendingMove()).toBe(false);
    expect(gate).toHaveBeenCalledTimes(4);

    // Back and Forward can both arrive before a save fails. Staying on
    // that entry must re-enable corrections without requesting a reload.
    browser.history.back();
    await settle();
    browser.history.forward();
    await settle();
    expect(navigator.cancelPendingMove()).toBe(true);
    expect(navigator.view('settings').replace(['tools'])).toBe(true);
    expect(browser.location.hash).toBe('#settings/tools');
  });

  it.each([
    [true, 1],
    [false, 2],
  ])(
    'keeps the right place when a hash replaces the displayed entry while saving (saved: %s, steps back: %s)',
    async (saved, steps) => {
      let hold = false;
      let apply;
      const { navigator, browser } = setup({
        gate: (action) => {
          if (!hold) return action();
          apply = action;
          return false;
        },
      });
      navigator.navigate('skills', ['all']);
      navigator.navigate('chat', ['alpha'], { extra: { subAgent: true } });
      hold = true;
      browser.history.go(-steps);
      await settle();
      browser.history.pushState(null, '', '/#skills/shared');
      browser.dispatch('popstate', { state: null });
      navigator.remapAll((location) =>
        location.view === 'chat' && location.place[0] === 'alpha'
          ? { ...location, place: ['beta'] }
          : location,
      );
      expect(shown(navigator).place).toEqual(['beta']);
      if (saved) apply();
      else navigator.cancelPendingMove();
      await settle();
      expect(browser.location.hash).toBe(
        saved ? '#skills/shared' : '#chat/beta',
      );
      expect(browser.history.state.extra).toEqual(
        saved ? null : { subAgent: true },
      );
      expect(navigator.forward()).toBe(false);
      hold = false;
      navigator.back();
      await settle();
      expect(shown(navigator).view).toBe(steps === 1 ? 'skills' : 'chat');
    },
  );

  it('keeps a renamed displayed place when dropping a pending Back', async () => {
    let hold = false;
    const { navigator, browser } = setup({
      gate: (action) => (hold ? false : action()),
    });
    navigator.navigate('agents', ['alpha']);
    hold = true;
    browser.history.back();
    await settle();

    navigator.remapAll((location) =>
      location.view === 'agents' ? { ...location, place: ['beta'] } : location,
    );
    expect(shown(navigator).place).toEqual(['beta']);
    expect(browser.location.hash).toBe('#chat');

    navigator.cancelPendingMove();
    await settle();
    expect(browser.location.hash).toBe('#agents/beta');
  });

  it('keeps the Desktop app open when Back reaches its first entry', async () => {
    const { navigator, browser } = setup({ guardExit: true });
    expect(navigator.back()).toBe(false);
    navigator.navigate('agents', ['alpha']);

    navigator.back();
    await settle();
    expect(navigator.back()).toBe(false);

    browser.history.back();
    await settle();

    expect(browser.left).toBe(false);
    expect(shown(navigator).view).toBe('chat');
    expect(browser.location.hash).toBe('#chat');
    navigator.forward();
    await settle();
    expect(shown(navigator).view).toBe('agents');
  });

  it('moves with Alt+Arrow keys and mouse side buttons when handling input', async () => {
    const { navigator, browser } = setup({ handleInput: true });
    navigator.navigate('agents', ['alpha']);
    const key = {
      key: 'ArrowLeft',
      altKey: true,
      defaultPrevented: false,
      preventDefault: vi.fn(),
    };

    browser.dispatch('keydown', key);
    await settle();
    expect(key.preventDefault).toHaveBeenCalled();
    expect(shown(navigator).view).toBe('chat');

    const press = (type) => ({ type, button: 4, preventDefault: vi.fn() });
    const down = press('mousedown');
    browser.dispatch('mousedown', down);
    browser.dispatch('mouseup', press('mouseup'));
    await settle();
    expect(down.preventDefault).toHaveBeenCalled();
    expect(shown(navigator).view).toBe('agents');
  });

  it('keeps a startup Extension page link until the page catalog loads', async () => {
    const known = new Set(VIEWS);
    const route = 'extension:swarm:swarms';
    const earlierRoute = 'extension:swarm:wiki';
    const storage = createStorage();
    const previous = setup({ storage, isKnownView: () => true });
    previous.navigator.view('chat').replace(['alpha', 's1']);
    previous.navigator.navigate(earlierRoute, ['wiki', 'w1']);
    previous.navigator.navigate(route, ['swarms', 's1']);
    const { navigator, browser } = setup({
      browser: previous.browser.reloaded(),
      storage,
      isKnownView: (view) => known.has(view),
    });

    expect(shown(navigator)).toEqual({
      view: 'chat',
      place: ['alpha', 's1'],
      extra: null,
    });
    expect(browser.location.hash).toBe(`#${route}/swarms/s1`);

    navigator.remapAll((location) =>
      location.view === 'chat'
        ? { ...location, place: ['beta', 's1'] }
        : location,
    );
    known.add(earlierRoute);
    known.add(route);
    expect(navigator.resolvePendingStart()).toBe(true);
    expect(shown(navigator)).toEqual({
      view: route,
      place: ['swarms', 's1'],
      extra: null,
    });
    expect(browser.stack).toHaveLength(3);
    expect(navigator.view(earlierRoute).place).toEqual(['wiki', 'w1']);
    navigator.back();
    await settle();
    expect(browser.location.hash).toBe(`#${earlierRoute}/wiki/w1`);
    navigator.open('chat');
    expect(browser.location.hash).toBe('#chat/beta/s1');
  });

  it.each(['settings', 'chat'])(
    'forgets a pending startup link once the user chooses %s',
    (view) => {
      const known = new Set(VIEWS);
      const route = 'extension:swarm:swarms';
      const { navigator, browser } = setup({
        browser: createBrowser({ hash: `#${route}` }),
        isKnownView: (view) => known.has(view),
      });

      navigator.open(view);
      known.add(route);

      expect(navigator.resolvePendingStart()).toBe(false);
      expect(shown(navigator).view).toBe(view);
      expect(browser.location.hash).toBe(`#${view}`);
    },
  );

  it('restores the place, extra state, last places and forward entries after a reload, not in a new document', async () => {
    const storage = createStorage();
    const first = setup({ storage });
    first.navigator.navigate('settings', ['tools']);
    first.navigator.navigate('chat', ['alpha', 's1'], {
      extra: { subAgent: true },
    });
    first.navigator.navigate('agents', ['alpha']);
    first.navigator.back();
    await settle();

    const stored = JSON.parse(storage.getItem('vbot.navigation.stack'));
    stored.entries[0] = { view: 'skills', place: [{ record: 'old' }] };
    storage.setItem('vbot.navigation.stack', JSON.stringify(stored));
    const { navigator } = setup({
      browser: first.browser.reloaded(),
      storage,
    });

    expect(shown(navigator)).toEqual({
      view: 'chat',
      place: ['alpha', 's1'],
      extra: { subAgent: true },
    });
    expect(navigator.view('agents').place).toEqual(['alpha']);
    navigator.forward();
    await settle();
    expect(shown(navigator).view).toBe('agents');
    navigator.open('settings');
    expect(shown(navigator)).toEqual({
      view: 'settings',
      place: ['tools'],
      extra: null,
    });
    navigator.open('skills');
    expect(shown(navigator).place).toEqual([]);

    // Opening the app again in the same tab starts a new stack.
    const opened = setup({ storage });
    expect(opened.navigator.back()).toBe(false);
    expect(opened.navigator.forward()).toBe(false);
  });

  it('keeps hidden corrections and forgotten destinations across a reload', () => {
    const storage = createStorage();
    const { navigator, browser } = setup({ storage });
    navigator.navigate('chat', ['alpha', 'old-session']);
    navigator.navigate('agents', ['alpha']);
    navigator.navigate('skills', ['all']);
    navigator.view('chat').replace(['alpha', 'current-session']);
    navigator.forget('agents');

    const restored = setup({ browser: browser.reloaded(), storage }).navigator;
    expect(restored.view('chat').place).toEqual(['alpha', 'current-session']);
    expect(restored.view('agents').place).toEqual([]);
  });

  it('keeps Forward and last places after a reload before the mirrored tail', async () => {
    const storage = createStorage();
    const first = setup({ storage });
    first.navigator.navigate('settings', ['tools']);
    for (let index = 0; index < 205; index += 1) {
      first.navigator.navigate('chat', ['alpha', `s${index}`]);
    }
    first.browser.history.go(-202);
    await settle();

    const { navigator } = setup({ browser: first.browser.reloaded(), storage });
    expect(shown(navigator).place).toEqual(['alpha', 's2']);
    expect(navigator.view('settings').place).toEqual(['tools']);
    expect(navigator.forward()).toBe(true);
    await settle();
    expect(shown(navigator).place).toEqual(['alpha', 's3']);
  });

  it('maps unavailable and renamed destinations when restoring', async () => {
    const rename = (from, to) => (location) => ({
      ...location,
      place: location.place.map((part) => (part === from ? to : part)),
    });
    const storage = createStorage();
    const { navigator, browser } = setup({
      storage,
      resolveView: (view) => (view === 'debug' ? 'settings' : view),
    });
    navigator.navigate('agents', ['alpha']);
    navigator.navigate('debug', ['trace-1']);
    expect(shown(navigator)).toEqual({
      view: 'settings',
      place: [],
      extra: null,
    });

    navigator.remapAll(rename('alpha', 'beta'));
    // A rename applies to what is remembered, not to later steps: a new
    // Agent that reuses the old id is shown as itself.
    navigator.navigate('agents', ['alpha']);
    expect(shown(navigator).place).toEqual(['alpha']);
    navigator.back();
    await settle();
    navigator.back();
    await settle();
    expect(shown(navigator).place).toEqual(['beta']);
    expect(browser.location.hash).toBe('#agents/beta');
    const reloaded = setup({ browser: browser.reloaded(), storage });
    expect(shown(reloaded.navigator).place).toEqual(['beta']);
    navigator.forward();
    await settle();
    navigator.forward();
    await settle();
    expect(shown(navigator).place).toEqual(['alpha']);
  });

  it('removes the Session link parameters from the address bar', () => {
    const browser = createBrowser({
      hash: '#chat',
      search: '?accessor=desktop&open_agent=alpha&open_session=s1',
    });
    const { navigator } = setup({ browser });

    expect(navigator.takeSessionLink()).toEqual({
      agentId: 'alpha',
      sessionId: 's1',
    });
    expect(browser.location.search).toBe('?accessor=desktop');
    expect(browser.stack).toHaveLength(1);
    expect(navigator.takeSessionLink()).toBeNull();
  });
});
