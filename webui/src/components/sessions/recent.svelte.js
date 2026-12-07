import { onDestroy, untrack } from 'svelte';
import { listSessions } from '$lib/api.js';
import {
  overlayLiveSessionActivity,
  recentSessions,
} from '$lib/sessionListView.js';
import {
  createCoalescedRefresh,
  sessionInvalidationListsTarget,
  takeSessionInvalidations,
} from '$lib/sessionInvalidation.js';

// One read covers the rows the menu shows plus those the default filters drop
// (background-only Sessions); the menu never pages.
const RECENT_SESSION_READ_LIMIT = 30;
const RECENT_SESSION_LIMIT = 20;

// The Main menu's Recent Sessions: the conversations of the Session list's
// All agents roster, newest activity first. It lives while the menu shows
// them, reading on start, when the roster changes, and on the same reloads
// and invalidations as the Session list. `context` supplies `roster`
// ({address, name}), `reloadToken`, `invalidations`, `liveActivity` and
// `sessionActivity`, as the Session list receives them.
export function createRecentSessions(context) {
  let rows = $state([]);
  let error = $state(null);
  let loaded = $state(false);
  let loadVersion = 0;

  const addresses = $derived(
    (context.roster ?? []).map((entry) => entry.address),
  );
  const addressKey = $derived(addresses.join('|'));

  const sessions = $derived.by(() => {
    const names = Object.fromEntries(
      (context.roster ?? []).map((entry) => [entry.address, entry.name]),
    );
    return overlayLiveSessionActivity(
      rows,
      context.liveActivity,
      null,
      context.sessionActivity,
    ).map((session) => ({
      ...session,
      agent_name: names[session.agent_address] || session.agent_address,
    }));
  });

  const load = async () => {
    const listed = untrack(() => addresses);
    const version = ++loadVersion;
    if (listed.length === 0) {
      rows = [];
      loaded = true;
      return;
    }
    try {
      const result = await listSessions(listed, {
        limit: RECENT_SESSION_READ_LIMIT,
        splitPinned: false,
        includeSubagents: false,
        includeMemoryReflections: false,
        includeSkillReflections: false,
        includeCron: false,
        includeChannels: false,
      });
      if (version !== loadVersion) return;
      rows = recentSessions(
        [...(result?.pinned ?? []), ...(result?.sessions ?? [])],
        RECENT_SESSION_LIMIT,
      );
      error = null;
    } catch (cause) {
      if (version !== loadVersion) return;
      error = cause?.message || String(cause);
    } finally {
      if (version === loadVersion) loaded = true;
    }
  };

  const reloads = createCoalescedRefresh(() => load());
  onDestroy(() => {
    loadVersion += 1;
    reloads.destroy();
  });

  $effect(() => {
    void addressKey;
    untrack(() => void reloads.run());
  });

  let lastReloadToken = untrack(() => context.reloadToken);
  $effect(() => {
    const token = context.reloadToken;
    if (token === lastReloadToken) return;
    lastReloadToken = token;
    untrack(() => void reloads.run());
  });

  // Read acknowledgements change only unread state, which the live overlay
  // already shows.
  let lastInvalidationId = null;
  $effect(() => {
    const entries = context.invalidations;
    untrack(() => {
      const { targets, lastId, overflowed } = takeSessionInvalidations(
        entries,
        lastInvalidationId,
      );
      lastInvalidationId = lastId;
      if (
        overflowed ||
        targets.some(
          (target) =>
            !target.readRunId &&
            sessionInvalidationListsTarget(target, addresses),
        )
      ) {
        reloads.schedule();
      }
    });
  });

  return {
    get sessions() {
      return sessions;
    },
    get error() {
      return error;
    },
    get loaded() {
      return loaded;
    },
  };
}
