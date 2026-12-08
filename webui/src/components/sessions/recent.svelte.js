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

// Each read asks for this many rows beyond those shown, so rows the default
// filters drop (background-only Sessions) still leave enough to show and to
// tell whether more exist.
const RECENT_SESSION_READ_MARGIN = 10;

// The Main menu's Recent Sessions: the conversations of the Session list's
// All agents roster, newest activity first. It lives while the menu shows
// them, reading on start, when the roster changes, and on the same reloads
// and invalidations as the Session list. `context` supplies `limit` (how
// many rows to show), `roster` ({address, name}), `reloadToken`,
// `invalidations`, `liveActivity` and `sessionActivity`, as the Session list
// receives them.
export function createRecentSessions(context) {
  let rows = $state([]);
  let error = $state(null);
  let loadVersion = 0;
  // The `limit` the current rows were read for; a larger one reads again.
  let readLimit = $state(untrack(() => context.limit));

  const addresses = $derived(
    (context.roster ?? []).map((entry) => entry.address),
  );
  const addressKey = $derived(addresses.join('|'));

  const sessions = $derived.by(() => {
    const names = Object.fromEntries(
      (context.roster ?? []).map((entry) => [entry.address, entry.name]),
    );
    return overlayLiveSessionActivity(
      rows.slice(0, Math.min(readLimit, context.limit)),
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
    const limit = untrack(() => context.limit);
    const version = ++loadVersion;
    if (listed.length === 0) {
      rows = [];
      readLimit = limit;
      error = null;
      return;
    }
    try {
      const result = await listSessions(listed, {
        limit: limit + RECENT_SESSION_READ_MARGIN,
        splitPinned: false,
        includeSubagents: false,
        includeMemoryReflections: false,
        includeSkillReflections: false,
        includeCron: false,
        includeChannels: false,
      });
      if (version !== loadVersion) return;
      readLimit = limit;
      rows = recentSessions(
        [...(result?.pinned ?? []), ...(result?.sessions ?? [])],
        limit + 1,
      );
      error = null;
    } catch (cause) {
      if (version !== loadVersion) return;
      error = cause?.message || String(cause);
    }
  };

  const reloads = createCoalescedRefresh(() => load());
  onDestroy(() => {
    loadVersion += 1;
    reloads.destroy();
  });

  $effect(() => {
    void addressKey;
    untrack(() => {
      // A page is reusable only within the same roster, including on failure.
      loadVersion += 1;
      rows = [];
      error = null;
      void reloads.run();
    });
  });

  $effect(() => {
    if (context.limit > untrack(() => readLimit)) void reloads.run();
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
    retry: () => reloads.run(),
    get sessions() {
      return sessions;
    },
    get hasMore() {
      return rows.length > context.limit;
    },
    get error() {
      return error;
    },
  };
}
