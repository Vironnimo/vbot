import { onDestroy, untrack } from 'svelte';
import { SvelteMap } from 'svelte/reactivity';
import { listSessions } from '$lib/api.js';
import { sessionActivityKey } from '$lib/sessionActivity.js';
import {
  overlayLiveSessionActivity,
  recentSessions,
} from '$lib/sessionListView.js';
import {
  createCoalescedRefresh,
  sessionInvalidationListsTarget,
  takeSessionInvalidations,
} from '$lib/sessionInvalidation.js';

const MAX_PAGE_SIZE = 100; // session.list RPC limit, not a display limit

// The Main menu's Recent Sessions: the pinned Sessions of the Session list's
// All agents roster, then its conversations, newest activity first. It lives while the menu shows
// them, reading on start, when the roster changes, and on the same reloads
// and invalidations as the Session list. `context` supplies `limit` (how
// many rows to show after the pinned ones), `roster` ({address, name}), `reloadToken`,
// `invalidations`, `liveActivity` and `sessionActivity`, as the Session list
// receives them.
export function createRecentSessions(context) {
  let rows = $state([]);
  let error = $state(null);
  let loadVersion = 0;
  // The `limit` the current rows were read for; a larger one reads again.
  let readLimit = $state(untrack(() => context.limit));
  let nextCursor = $state.raw(null);

  const addresses = $derived(
    (context.roster ?? []).map((entry) => entry.address),
  );
  const addressKey = $derived(addresses.join('|'));

  // `rows` lead with every pin; only the rows after them count to the limit.
  const pinCount = $derived(rows.filter((row) => row.pinned_at).length);

  const sessions = $derived.by(() => {
    const names = Object.fromEntries(
      (context.roster ?? []).map((entry) => [entry.address, entry.name]),
    );
    return overlayLiveSessionActivity(
      rows.slice(0, pinCount + Math.min(readLimit, context.limit)),
      context.liveActivity,
      null,
      context.sessionActivity,
    ).map((session) => ({
      ...session,
      agent_name: names[session.agent_address] || session.agent_address,
    }));
  });

  const load = async (reasons) => {
    const listed = untrack(() => addresses);
    let limit = untrack(() => context.limit);
    const version = ++loadVersion;
    if (listed.length === 0) {
      rows = [];
      nextCursor = null;
      readLimit = limit;
      error = null;
      return;
    }
    try {
      // Show more continues the last page. A refresh rebuilds the visible
      // prefix from the top, publishing only after all of its pages succeed.
      let cursor =
        !reasons.includes('refresh') && limit > readLimit ? nextCursor : null;
      const collected = new SvelteMap();
      const add = (page) => {
        for (const row of page) {
          collected.set(sessionActivityKey(row.agent_address, row.id), row);
        }
      };
      const unpinnedCount = () =>
        [...collected.values()].filter((row) => !row.pinned_at).length;
      if (cursor) add(rows);
      do {
        const result = await listSessions(listed, {
          limit: Math.min(MAX_PAGE_SIZE, limit - unpinnedCount()),
          cursor,
          splitPinned: true,
          includeSubagents: false,
          includeMemoryReflections: false,
          includeSkillReflections: false,
          includeCron: false,
          includeChannels: false,
        });
        if (version !== loadVersion) return;
        add(result?.pinned ?? []);
        add(result?.sessions ?? []);
        cursor = result?.next_cursor ?? null;
        // Less can leave cached pages available. If Show more reveals them
        // during a smaller refresh, finish that prefix before replacing it.
        limit = Math.max(
          limit,
          untrack(() => context.limit),
        );
      } while (cursor && unpinnedCount() < limit);
      readLimit = limit;
      rows = recentSessions([...collected.values()], limit);
      nextCursor = cursor;
      error = null;
    } catch (cause) {
      if (version !== loadVersion) return;
      if (reasons.includes('refresh')) nextCursor = null;
      error = cause?.message || String(cause);
    }
  };

  const reloads = createCoalescedRefresh(load);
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
      nextCursor = null;
      error = null;
      void reloads.run(['refresh']);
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
    untrack(() => void reloads.run(['refresh']));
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
        reloads.schedule(['refresh']);
      }
    });
  });

  return {
    reload: () => reloads.run(['refresh']),
    retry: () => reloads.run(),
    get sessions() {
      return sessions;
    },
    get hasMore() {
      return (
        rows.length - pinCount > context.limit ||
        (readLimit >= context.limit && nextCursor !== null)
      );
    },
    get error() {
      return error;
    },
  };
}
