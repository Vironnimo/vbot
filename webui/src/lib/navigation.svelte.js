// The app's one owner of Back/Forward navigation. A Location names the place
// the user is at: a main view plus a view-owned `place` (string segments, the
// selected record or sub-page) and, for Chat only, structured `extra` state.
// Every user navigation to another place becomes one browser-history entry
// whose URL hash spells the Location (`#skills/all/<skill>`), so Back, Forward
// and reload restore it. Views never touch `window.history`: they read their
// place from a view handle and ask the handle to go somewhere; this owner
// runs each navigation through the autosave gate, records it, and publishes
// the displayed Location every view derives from.
//
// Rules the whole app relies on:
// - `navigate` is a user step (one entry, through the autosave gate); a
//   handle's `replace` is a correction of the current entry (a default
//   selection, a vanished record) and never adds a step.
// - Back/Forward first dismiss the topmost registered layer (a dialog, menu,
//   sheet or the setup wizard) instead of navigating, then go through the same
//   autosave gate as every other navigation. When the gate drops one
//   (`cancelPendingMove`), the browser returns to the displayed entry.
// - With `guardExit` (the Desktop app) Back never leaves the app: a floor entry
//   below the first app entry sends the WebView forward again.
// - Choosing a main view returns to the place last shown there; choosing the
//   view that is already shown changes nothing.

import { getContext, setContext } from 'svelte';
import { SvelteURLSearchParams } from 'svelte/reactivity';

const STATE_MARKER = 'vbot.location';
const STACK_STORAGE_KEY = 'vbot.navigation.stack';
const MAX_STORED_ENTRIES = 200;
const NAVIGATION_CONTEXT = Symbol('vbot.navigation');

const OPEN_AGENT_PARAM = 'open_agent';
const OPEN_SESSION_PARAM = 'open_session';

export function provideNavigation(navigator) {
  setContext(NAVIGATION_CONTEXT, navigator);
}

// The App navigator; inside an Extension page, the page's layer registry
// (`{registerLayer}`) when its root provides one; null in isolated component
// trees (tests).
export function useNavigation() {
  return getContext(NAVIGATION_CONTEXT) ?? null;
}

// Extension page routes join the known views only once the server's page
// catalog has loaded, after startup.
export const isExtensionViewId = (viewId) =>
  typeof viewId === 'string' && viewId.startsWith('extension:');

const normalizePlace = (place) =>
  Array.isArray(place)
    ? place.map((segment) => String(segment ?? '')).filter(Boolean)
    : [];

const normalizeExtra = (extra) =>
  extra && typeof extra === 'object' ? extra : null;

function createLocation(view, place = [], extra = null) {
  return {
    view: String(view ?? ''),
    place: normalizePlace(place),
    extra: normalizeExtra(extra),
  };
}

export function sameLocation(left, right) {
  if (!left || !right) return !left && !right;
  return (
    left.view === right.view &&
    left.place.length === right.place.length &&
    left.place.every((segment, index) => segment === right.place[index]) &&
    JSON.stringify(left.extra) === JSON.stringify(right.extra)
  );
}

// A view rendered outside the App (component tests, isolated trees) keeps its
// place locally: the same handle interface as `view()`, without history.
export function createStandaloneNavigation(initialPlace = []) {
  let current = $state({
    ...createLocation('', initialPlace),
    origin: 'history',
    revision: 0,
  });
  const move = (place, extra) => {
    const next = createLocation('', place, extra);
    if (sameLocation(current, next)) return true;
    current = { ...next, origin: 'view', revision: current.revision + 1 };
    return true;
  };
  return {
    active: true,
    get place() {
      return current.place;
    },
    get extra() {
      return current.extra;
    },
    get origin() {
      return current.origin;
    },
    get revision() {
      return current.revision;
    },
    navigate: (place = [], { extra = null } = {}) => move(place, extra),
    replace: (place = [], { extra = null } = {}) => move(place, extra),
    up: (place = [], { extra = null } = {}) => move(place, extra),
  };
}

// The handle of a part of a view that owns the places below one segment of
// the view's place (Statistics' Logs tab, the System Prompt inside Agents):
// its place is what follows `segment` while the view shows it, else empty,
// and its steps stay below `segment`. It corrects its place (`replace`) only
// while shown, so a part that is closing cannot pull the view back to it.
// `parent` returns the view's handle.
export function subNavigation(parent, segment) {
  const inside = () => parent().place[0] === segment;
  return {
    get active() {
      return (parent().active ?? true) && inside();
    },
    get place() {
      return inside() ? parent().place.slice(1) : [];
    },
    get extra() {
      return inside() ? parent().extra : null;
    },
    get origin() {
      return parent().origin;
    },
    get revision() {
      return parent().revision;
    },
    navigate: (place = [], options) =>
      parent().navigate([segment, ...place], options),
    replace: (place = [], options) =>
      inside() ? parent().replace([segment, ...place], options) : false,
    up: (place = [], options) => parent().up([segment, ...place], options),
  };
}

// Segments keep `:` and `@` readable (`agent:main`, `agent@project`); both are
// valid in a URL fragment.
const encodeSegment = (segment) =>
  encodeURIComponent(segment).replace(/%3A/gi, ':').replace(/%40/gi, '@');

export function locationHash({ view, place }) {
  return `#${[view, ...place.map(encodeSegment)].join('/')}`;
}

// The Location a URL hash spells, whether or not its view is known.
export function locationFromHash(hash) {
  const [view = '', ...segments] = String(hash ?? '')
    .replace(/^#\/?/, '')
    .split('/');
  let place;
  try {
    place = segments.map(decodeURIComponent);
  } catch {
    place = [];
  }
  return createLocation(view, place);
}

const isStoredLocation = (value) =>
  typeof value?.view === 'string' &&
  Boolean(value.view) &&
  Array.isArray(value.place) &&
  value.place.every((part) => typeof part === 'string');

const isOwnState = (value) =>
  Boolean(value) &&
  value.marker === STATE_MARKER &&
  Number.isSafeInteger(value.index) &&
  value.index >= 0 &&
  (value.floor === true || isStoredLocation(value));

const stateFor = (location, index) => ({
  marker: STATE_MARKER,
  index,
  view: location.view,
  place: location.place,
  // History uses structured cloning, which rejects reactive proxies from
  // the displayed Location when restoring a dropped entry.
  extra: $state.snapshot(location.extra),
});

const floorState = (index) => ({ marker: STATE_MARKER, index, floor: true });

// One `application/x-www-form-urlencoded` name or value; malformed escapes
// stay as written.
const decodeQueryPart = (part) => {
  try {
    return decodeURIComponent(part.replace(/\+/g, ' '));
  } catch {
    return part;
  }
};

// A link that opens one Session when the app loads:
// `?open_agent=<Agent address>&open_session=<Session id>` (the Desktop app and
// the tray build these). Returns null when the search string has neither
// parameter; otherwise the Session (null unless both are non-empty) and the
// search string without the two parameters, other parameters keeping their
// exact spelling.
export function sessionLinkFromSearch(search) {
  let agentId = '';
  let sessionId = '';
  let found = false;
  const kept = String(search ?? '')
    .replace(/^\?/, '')
    .split('&')
    .filter((pair) => {
      if (!pair) return false;
      const separator = pair.indexOf('=');
      const name = decodeQueryPart(
        separator < 0 ? pair : pair.slice(0, separator),
      );
      const value =
        separator < 0 ? '' : decodeQueryPart(pair.slice(separator + 1));
      if (name === OPEN_AGENT_PARAM) agentId = value;
      else if (name === OPEN_SESSION_PARAM) sessionId = value;
      else return true;
      found = true;
      return false;
    });
  if (!found) return null;
  return {
    target: agentId && sessionId ? { agentId, sessionId } : null,
    search: kept.length ? `?${kept.join('&')}` : '',
  };
}

export function createNavigator({
  defaultView,
  // Whether a view id names a destination that exists now.
  isKnownView = () => true,
  // Maps an existing but unavailable destination to its replacement (for
  // example a view whose capability is unavailable); returns the view id to show.
  resolveView = (viewId) => viewId,
  // Maps the Location of a retired destination (an old link, a restored
  // history entry) to where its content lives now; returns null otherwise.
  relocate = () => null,
  // Runs an action once pending autosave edits are saved (App's transition).
  gate = (action) => action(),
  guardExit = false,
  // Alt+Left/Right, the browser keys and the mouse side buttons, for hosts
  // whose WebView handles none of them (the Desktop app).
  handleInput = false,
  browserHistory = globalThis.history,
  browserWindow = globalThis.window,
  storage,
}) {
  const baseIndex = guardExit ? 1 : 0;

  // The displayed Location. `origin` tells who put it there: 'history'
  // (start, Back/Forward), 'app' (another view or the shell) or 'view' (the
  // view's own handle); `revision` changes with every displayed Location.
  let displayed = $state({
    ...createLocation(defaultView),
    origin: 'history',
    revision: 0,
  });
  // The browser-history position. It runs ahead of `displayed` only while a
  // Back/Forward waits for pending edits to save.
  let entryIndex = baseIndex;
  let topIndex = baseIndex;
  // Where to return if a pending move fails. A new hash may replace the
  // displayed entry while saving, in which case its slot is the fallback.
  let shownIndex = baseIndex;
  // A reload can restore a short slice at a high absolute history index.
  // Only the entries actually seen in this document take space.
  // eslint-disable-next-line svelte/prefer-svelte-reactivity -- private browser history; views react to displayed
  const entries = new Map();
  let synced = true;
  // The index a revert or floor bounce will land on; its popstate is ours.
  let expectedPopIndex = null;
  // Where a bounce requested while another one is under way ends: it
  // continues from where the first one lands.
  let settleIndex = null;
  // A startup Location whose view is not known yet (an Extension page link
  // before the page catalog loads). The entry and URL keep it meanwhile.
  let pendingStart = null;
  // A requested step may wait for autosave before it has a history entry.
  let pendingStep = null;
  // The last Location of each view and the view handles, by view id. Plain
  // records: views react to `displayed`, never to these.
  const memory = Object.create(null);
  const layers = [];
  const handles = Object.create(null);
  let revision = 0;

  const currentUrl = (location) => {
    const loc = browserWindow?.location;
    return `${loc?.pathname ?? ''}${loc?.search ?? ''}${locationHash(location)}`;
  };

  const stackStorage = () =>
    storage === undefined ? globalThis.sessionStorage : storage;

  function persistStack() {
    try {
      const start = Math.max(0, topIndex + 1 - MAX_STORED_ENTRIES);
      const recent = Array.from(
        { length: topIndex - start + 1 },
        (_, offset) => entries.get(start + offset) ?? null,
      );
      stackStorage()?.setItem(
        STACK_STORAGE_KEY,
        JSON.stringify({
          start,
          entries: recent,
          // After a long Back traversal the current entry can precede
          // the stored tail. Keep it to validate the mirror on reload.
          olderEntry:
            entryIndex < start
              ? { index: entryIndex, location: entries.get(entryIndex) }
              : undefined,
          lastPlaces: Object.values(memory),
        }),
      );
    } catch {
      // Without session storage only this page load remembers the stack.
    }
  }

  // A reload continues the mirrored stack; a new document entry starts one.
  function restoreStack(index, location, reloaded) {
    let stored = null;
    try {
      stored = reloaded
        ? JSON.parse(stackStorage()?.getItem(STACK_STORAGE_KEY) ?? 'null')
        : null;
    } catch {
      stored = null;
    }
    entries.clear();
    topIndex = index;
    let lastPlaces = null;
    if (
      stored &&
      Number.isSafeInteger(stored.start) &&
      stored.start >= 0 &&
      Array.isArray(stored.entries) &&
      stored.entries.length > 0 &&
      stored.entries.length <= MAX_STORED_ENTRIES &&
      index - stored.start < stored.entries.length
    ) {
      const older = stored.olderEntry;
      if (
        index < stored.start &&
        older?.index === index &&
        isStoredLocation(older.location)
      )
        entries.set(index, older.location);
      stored.entries.forEach((entry, offset) => {
        if (isStoredLocation(entry))
          entries.set(
            stored.start + offset,
            createLocation(entry.view, entry.place, entry.extra),
          );
      });
      if (sameLocation(entries.get(index), location)) {
        topIndex = stored.start + stored.entries.length - 1;
        if (Array.isArray(stored.lastPlaces)) lastPlaces = stored.lastPlaces;
      } else entries.clear();
    }
    entries.set(index, location);
    if (lastPlaces) {
      for (const entry of lastPlaces) {
        if (isStoredLocation(entry))
          memory[entry.view] = createLocation(
            entry.view,
            entry.place,
            entry.extra,
          );
      }
    } else {
      // Older mirrors stored only the stack. Recover the preceding visits.
      for (const [position, entry] of entries) {
        if (position < index) memory[entry.view] = entry;
      }
    }
  }

  function replaceForwardHistory(index) {
    if (index <= topIndex) {
      for (const position of entries.keys()) {
        if (position >= index) entries.delete(position);
      }
    }
    topIndex = index;
  }

  function writeEntry(location, index, replace) {
    try {
      const method = replace ? 'replaceState' : 'pushState';
      browserHistory?.[method](
        stateFor(location, index),
        '',
        currentUrl(location),
      );
    } catch {
      // History API unavailable (non-browser environment).
    }
  }

  function syncBrowserEntry(state, location, index) {
    const stored = createLocation(state?.view, state?.place, state?.extra);
    if (!sameLocation(location, stored)) writeEntry(location, index, true);
  }

  function display(location, origin) {
    revision += 1;
    displayed = { ...location, origin, revision };
    memory[location.view] = location;
  }

  // A Location the app can show now: known and available, else the default
  // view's start.
  function resolvable(target) {
    const location = relocate(target) ?? target;
    const view = isKnownView(location.view) ? resolveView(location.view) : '';
    if (!view) return createLocation(defaultView);
    if (view !== location.view) return createLocation(view);
    return createLocation(location.view, location.place, location.extra);
  }

  function commit(target, { replace = false, origin = 'app' } = {}) {
    const location = resolvable(target);
    if (sameLocation(location, displayed) && synced) {
      return false;
    }
    if (!replace) {
      entryIndex += 1;
      replaceForwardHistory(entryIndex);
    }
    entries.set(entryIndex, location);
    writeEntry(location, entryIndex, replace);
    synced = true;
    shownIndex = entryIndex;
    display(location, origin);
    persistStack();
    return true;
  }

  // A user step to another place: saves pending edits first.
  function navigate(view, place = [], { extra = null, origin = 'app' } = {}) {
    pendingStart = null;
    const step = { location: createLocation(view, place, extra) };
    pendingStep = step;
    return gate(() => {
      if (pendingStep === step) pendingStep = null;
      return commit(step.location, { origin });
    });
  }

  // Correct the current entry to another Location without a step, for
  // example when the shown view stops being available.
  function replace(view, place = [], { extra = null } = {}) {
    if (!synced) return false;
    return commit(createLocation(view, place, extra), { replace: true });
  }

  // The main-navigation choice of a view: its last place. Choosing the view
  // already shown keeps its place and adds no step.
  function open(view) {
    if (view === displayed.view && !pendingStart) return false;
    const remembered = memory[view];
    return navigate(view, remembered?.place, { extra: remembered?.extra });
  }

  // Back and Forward close the topmost open layer instead of navigating, also
  // where there is no entry to move to.
  function closeTopLayer() {
    if (layers.length === 0) return false;
    layers.at(-1).close();
    return true;
  }

  function back() {
    if (closeTopLayer()) return true;
    if (entryIndex <= baseIndex) return false;
    browserHistory?.back();
    return true;
  }

  function forward() {
    if (closeTopLayer()) return true;
    if (entryIndex >= topIndex) return false;
    browserHistory?.forward();
    return true;
  }

  // Go up to a parent place: the previous entry when it is exactly that place
  // (so Forward returns to the child), otherwise a new step.
  function up(view, place = [], { extra = null } = {}) {
    const parent = createLocation(view, place, extra);
    if (synced && sameLocation(entries.get(entryIndex - 1), parent)) {
      return back();
    }
    return navigate(view, place, { extra, origin: 'view' });
  }

  function registerLayer(layer) {
    const entry = { close: () => layer?.close?.() };
    layers.push(entry);
    return () => {
      const index = layers.indexOf(entry);
      if (index >= 0) layers.splice(index, 1);
    };
  }

  function bounce(targetIndex, steps) {
    if (expectedPopIndex !== null) {
      settleIndex = targetIndex;
      return;
    }
    expectedPopIndex = targetIndex;
    try {
      browserHistory?.go(steps);
    } catch {
      expectedPopIndex = null;
    }
  }

  // The autosave gate dropped a pending Back/Forward (the user stays with
  // edits that did not save): the browser returns to the displayed entry.
  function cancelPendingMove() {
    pendingStep = null;
    if (synced || pendingStart) return false;
    if (!sameLocation(entries.get(shownIndex), displayed)) {
      // The new hash dropped the displayed entry from forward history.
      // Only a cancelled move restores the editor in its place.
      entries.set(
        shownIndex,
        createLocation(displayed.view, displayed.place, displayed.extra),
      );
    }
    const steps = shownIndex - entryIndex;
    entryIndex = shownIndex;
    synced = true;
    persistStack();
    if (steps !== 0) {
      bounce(shownIndex, steps);
    } else if (expectedPopIndex === null) {
      // Back then Forward while saving already returned to the shown
      // entry. Apply any remap made while waiting without calling go(0).
      syncBrowserEntry(
        browserHistory?.state,
        entries.get(shownIndex),
        shownIndex,
      );
    }
    return true;
  }

  function handlePopState(event) {
    const state = event?.state;
    if (expectedPopIndex !== null) {
      const expected = expectedPopIndex;
      const settle = settleIndex;
      expectedPopIndex = null;
      settleIndex = null;
      if (isOwnState(state) && state.index === expected) {
        if (settle !== null && settle !== expected) {
          bounce(settle, settle - expected);
        } else if (synced && expected === shownIndex) {
          syncBrowserEntry(state, entries.get(shownIndex), shownIndex);
        }
        return;
      }
    }
    if (isOwnState(state) && state.floor) {
      bounce(state.index + 1, 1);
      closeTopLayer();
      return;
    }

    let index;
    let target;
    if (isOwnState(state)) {
      index = state.index;
      topIndex = Math.max(topIndex, index);
      // The mirror holds the entry as `remapAll` last corrected it; the
      // browser keeps the state the entry was written with.
      target =
        entries.get(index) ??
        createLocation(state.view, state.place, state.extra);
    } else {
      // A typed or linked hash made a new entry after the current one.
      index = entryIndex + 1;
      target = locationFromHash(browserWindow?.location?.hash ?? '');
      replaceForwardHistory(index);
      shownIndex = Math.min(shownIndex, index);
      writeEntry(target, index, true);
    }

    // A linked hash replaces the forward history even if this move
    // dismisses a layer and the browser returns to the previous entry.
    entries.set(index, target);
    const steps = index - entryIndex;
    if (steps !== 0 && layers.length > 0) {
      // Back/Forward with a layer open closes that layer and stays put.
      persistStack();
      bounce(entryIndex, -steps);
      closeTopLayer();
      return;
    }

    pendingStart = null;
    pendingStep = null;
    entryIndex = index;
    synced = false;
    persistStack();
    gate(() => applyHistoryEntry(index));
  }

  // Reads the entry when it is applied: a `remapAll` while the move waited in
  // the gate has corrected it meanwhile.
  function applyHistoryEntry(index) {
    if (index !== entryIndex) return false;
    const target = entries.get(index);
    const location = resolvable(target);
    if (!sameLocation(location, target)) {
      entries.set(index, location);
      persistStack();
    }
    syncBrowserEntry(browserHistory?.state, location, index);
    synced = true;
    shownIndex = index;
    display(location, 'history');
    return true;
  }

  function handleKeydown(event) {
    if (event.defaultPrevented) return;
    const plainAlt =
      event.altKey && !event.ctrlKey && !event.metaKey && !event.shiftKey;
    const backwards =
      event.key === 'BrowserBack' || (plainAlt && event.key === 'ArrowLeft');
    const forwards =
      event.key === 'BrowserForward' ||
      (plainAlt && event.key === 'ArrowRight');
    if (!backwards && !forwards) return;
    event.preventDefault();
    if (backwards) back();
    else forward();
  }

  // Mouse buttons 3 and 4 are the side Back/Forward buttons. The WebView's
  // own navigation for them is cancelled so each press moves exactly once.
  function handleMouseButton(event) {
    if (event.button !== 3 && event.button !== 4) return;
    event.preventDefault();
    if (event.type !== 'mouseup') return;
    if (event.button === 3) back();
    else forward();
  }

  function start() {
    const existing = isOwnState(browserHistory?.state)
      ? browserHistory.state
      : null;
    const hashLocation = locationFromHash(browserWindow?.location?.hash ?? '');
    let location = hashLocation.view
      ? hashLocation
      : createLocation(defaultView);
    let index = baseIndex;
    const reloaded = Boolean(existing) && !existing.floor;
    if (existing?.floor) {
      // A reload that landed on the floor: the app continues above it.
      index = existing.index + 1;
      writeEntry(location, index, false);
    } else if (existing) {
      index = existing.index;
      const stateLocation = createLocation(
        existing.view,
        existing.place,
        existing.extra,
      );
      // A reload keeps the entry's state; an edited hash wins over it.
      if (
        !hashLocation.view ||
        sameLocation(hashLocation, { ...stateLocation, extra: null })
      ) {
        location = stateLocation;
      }
    } else if (guardExit) {
      try {
        browserHistory?.replaceState(floorState(0), '', currentUrl(location));
      } catch {
        // History API unavailable (non-browser environment).
      }
      writeEntry(location, index, false);
    }
    entryIndex = index;
    shownIndex = index;

    if (!isKnownView(location.view) && isExtensionViewId(location.view)) {
      // Keep the link's entry and URL, so a reload keeps it too, until the
      // Extension page catalog shows whether the page exists.
      pendingStart = location;
      writeEntry(location, index, true);
      restoreStack(index, location, reloaded);
      synced = false;
      display(memory[defaultView] ?? createLocation(defaultView), 'history');
    } else {
      const resolved = resolvable(location);
      writeEntry(resolved, index, true);
      restoreStack(index, resolved, reloaded);
      display(resolved, 'history');
    }
    persistStack();

    browserWindow?.addEventListener?.('popstate', handlePopState);
    if (handleInput) {
      browserWindow?.addEventListener?.('keydown', handleKeydown);
      browserWindow?.addEventListener?.('mousedown', handleMouseButton);
      browserWindow?.addEventListener?.('mouseup', handleMouseButton);
    }
  }

  // Called after each successful Extension page catalog load. Opens a pending
  // startup Extension page link in place of the startup view when the page
  // exists and the user has not navigated meanwhile; when it does not exist,
  // the shown view replaces the link's entry. Returns whether it opened.
  function resolvePendingStart() {
    const location = pendingStart;
    if (!location) return false;
    pendingStart = null;
    const available = isKnownView(location.view);
    const next = available ? resolvable(location) : displayed;
    const plain = createLocation(next.view, next.place, next.extra);
    entries.set(entryIndex, plain);
    writeEntry(plain, entryIndex, true);
    synced = true;
    shownIndex = entryIndex;
    if (available) display(plain, 'history');
    persistStack();
    return available;
  }

  // Read the page's link to one Session (`?open_agent=...&open_session=...`)
  // and remove both parameters from the address bar, so neither a history
  // entry nor a reload repeats it. Returns `{agentId, sessionId}` when both
  // were given, else null.
  function takeSessionLink() {
    const location = browserWindow?.location;
    const link = sessionLinkFromSearch(location?.search ?? '');
    if (!link) return null;
    try {
      browserHistory?.replaceState(
        browserHistory.state,
        '',
        `${location.pathname ?? ''}${link.search}${location.hash ?? ''}`,
      );
    } catch {
      // History API unavailable (non-browser environment).
    }
    return link.target;
  }

  // Consume one-shot links to the setup guide or changelog so a reload keeps them closed.
  function takeQueryFlag(flag) {
    const location = browserWindow?.location;
    const query = new SvelteURLSearchParams(location?.search ?? '');
    if (query.get(flag) !== '1') return false;
    query.delete(flag);
    const search = query.toString();
    try {
      browserHistory?.replaceState(
        browserHistory.state,
        '',
        `${location.pathname ?? ''}${search ? `?${search}` : ''}${location.hash ?? ''}`,
      );
    } catch {
      // History API unavailable (non-browser environment).
    }
    return true;
  }

  // Apply `remap` once to every Location remembered now, for example after
  // an Agent rename; the displayed one is corrected in place. Locations
  // recorded later are taken as they are, so a reused id names its new owner.
  function remapAll(remap) {
    // Resolve availability when visiting a destination. An Extension page
    // can still be waiting for the catalog when an unrelated Agent changes.
    const remapped = (location) => remap(location) ?? location;
    if (pendingStep) pendingStep.location = remapped(pendingStep.location);
    for (const [view, location] of Object.entries(memory)) {
      memory[view] = remapped(location);
    }
    for (const [position, entry] of entries)
      entries.set(position, remapped(entry));
    const current = createLocation(
      displayed.view,
      displayed.place,
      displayed.extra,
    );
    const next = remapped(current);
    if (!sameLocation(next, current)) {
      // The loop above already mapped the stored entry. While saving it
      // can hold a replacement hash distinct from the displayed place.
      if (synced && expectedPopIndex === null)
        writeEntry(next, shownIndex, true);
      display(next, displayed.origin);
    }
    persistStack();
  }

  // The remembered place of a view is dropped, so choosing it again starts
  // at its start (for example Chat after another view chose a new Agent).
  function forget(view) {
    if (view !== displayed.view && memory[view]) {
      delete memory[view];
      persistStack();
    }
  }

  function view(viewId) {
    if (handles[viewId]) return handles[viewId];
    const handle = {
      get active() {
        return displayed.view === viewId;
      },
      get place() {
        if (displayed.view === viewId) return displayed.place;
        return memory[viewId]?.place ?? [];
      },
      get extra() {
        if (displayed.view === viewId) return displayed.extra;
        return memory[viewId]?.extra ?? null;
      },
      get origin() {
        return displayed.view === viewId ? displayed.origin : 'history';
      },
      get revision() {
        return displayed.view === viewId ? displayed.revision : 0;
      },
      navigate(place = [], { extra = null } = {}) {
        return navigate(viewId, place, { extra, origin: 'view' });
      },
      // Correct the current entry of this view without adding a step. Ignored
      // while a Back/Forward is still being applied. A view that keeps running
      // while hidden (Chat) corrects the place it returns to instead, unless
      // that place was forgotten.
      replace(place = [], { extra = null } = {}) {
        if (!synced) return false;
        const location = createLocation(viewId, place, extra);
        if (displayed.view !== viewId) {
          if (!memory[viewId]) return false;
          memory[viewId] = location;
          persistStack();
          return true;
        }
        return commit(location, { replace: true, origin: 'view' });
      },
      up(place = [], { extra = null } = {}) {
        return up(viewId, place, { extra });
      },
    };
    handles[viewId] = handle;
    return handle;
  }

  function destroy() {
    browserWindow?.removeEventListener?.('popstate', handlePopState);
    browserWindow?.removeEventListener?.('keydown', handleKeydown);
    browserWindow?.removeEventListener?.('mousedown', handleMouseButton);
    browserWindow?.removeEventListener?.('mouseup', handleMouseButton);
  }

  return {
    get location() {
      return displayed;
    },
    // Whether the app itself moves on the Back/Forward keys and mouse
    // buttons; embedded documents (Extension pages) then forward theirs.
    get handlesInput() {
      return handleInput;
    },
    back,
    closeTopLayer,
    cancelPendingMove,
    destroy,
    forget,
    forward,
    navigate,
    open,
    registerLayer,
    remapAll,
    replace,
    resolvePendingStart,
    start,
    takeSessionLink,
    takeSetupLink: () => takeQueryFlag('setup'),
    takeChangelogLink: () => takeQueryFlag('changelog'),
    view,
  };
}
