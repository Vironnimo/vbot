import { t } from '../i18n.js';
import { reopenSearchGap } from '../chatTimeline.js';

// History has stable sequences, live rows acquire them on reconciliation.
function searchMessageOf(item) {
  if (item.type === 'assistant_output')
    return (
      item.messages?.[0] ??
      (item.messageId ? { id: item.messageId, role: 'assistant' } : null)
    );
  if (['message', 'external_history', 'user_message'].includes(item.type))
    return item.message;
  return null;
}

// A public Message id can repeat, including in a single Run. Prefer the
// exact stored occurrence. An unsequenced live row is a fallback only if
// unambiguous. Carry the semantic id through viewport splitting and the DOM.
export function locateSearchHit(rows, hit, itemId) {
  let live = null;
  let ambiguous = false;
  for (const row of rows) {
    const runId = row.runId ?? row.run_id ?? row.message?.history_run_id;
    if (hit.run_id && runId && runId !== hit.run_id) continue;
    for (const item of row.type === 'assistant_run' ? row.items : [row]) {
      if (itemId && item.id !== itemId) continue;
      const message = searchMessageOf(item);
      if (
        !message ||
        message.id !== hit.message_id ||
        message.role !== hit.role
      )
        continue;
      const found = { row, child: item === row ? null : item, message };
      if (
        message.history_sequence != null &&
        message.history_sequence === hit.sequence
      )
        return found;
      if (message.history_sequence == null) {
        if (live) ambiguous = true;
        live = found;
      }
    }
  }
  return ambiguous ? null : live;
}

// A stable dependency across token deltas; only canonical messages get ids.
export function latestSearchMessage(items) {
  for (let i = items.length - 1; i >= 0; i--) {
    const row = items[i];
    const child = row.items?.findLast((item) => searchMessageOf(item)?.id);
    const item = child ?? row;
    if (searchMessageOf(item)?.id) return item.id;
  }
  return '';
}

export function createSessionSearch({ operations, history, errorMessage }) {
  let session = $state.raw(null);
  let generation = $state('');
  let query = $state('');
  let hits = $state.raw([]);
  let complete = $state(true);
  let nextCursor = $state.raw(null);
  let selected = $state.raw(null);
  let target = $state.raw(null);
  let searching = $state(false);
  let jumping = $state(false);
  let error = $state('');
  let timer;
  let request = 0;
  let jump = 0;

  function isOpenFor(source) {
    return Boolean(
      source &&
      source === session &&
      (!generation || generation === source.historyGeneration),
    );
  }

  function clearJump() {
    jump++;
    jumping = false;
    selected = null;
    target = null;
  }

  function clearResults() {
    hits = [];
    complete = true;
    nextCursor = null;
    searching = false;
    error = '';
    clearJump();
  }

  function close() {
    clearTimeout(timer);
    request++;
    session = null;
    generation = '';
    query = '';
    clearResults();
  }

  function schedule(immediate = false, cursor = null) {
    clearTimeout(timer);
    const version = ++request;
    const term = query.trim();
    if (!isOpenFor(session) || !term) return;
    generation ||= session.historyGeneration ?? '';
    searching = true;
    error = '';
    async function read() {
      try {
        const result = await operations.searchChat({
          agent_id: session.agentId,
          session_id: session.sessionId,
          query: term,
          limit: 200,
          ...(cursor ? { cursor } : {}),
        });
        if (request !== version || !isOpenFor(session)) return;
        hits = cursor ? [...hits, ...result.hits] : result.hits;
        complete = result.complete;
        // A bounded scan can continue even when it has found no hits yet.
        nextCursor = complete ? null : result.next_cursor;
        if (
          !cursor &&
          selected &&
          !hits.some(
            (hit) =>
              hit.sequence === selected.sequence &&
              hit.message_id === selected.message_id,
          )
        )
          clearJump();
        error = '';
      } catch (cause) {
        if (version !== request || !isOpenFor(session)) return;
        // History edits and replacements invalidate the entire page chain.
        if (cursor && cause?.code === 'invalid_request') {
          clearResults();
          return schedule(true);
        }
        error = errorMessage(cause);
      } finally {
        if (version === request) searching = false;
      }
    }
    if (immediate) return read();
    timer = setTimeout(read, 250);
  }

  async function select(hit, reveal) {
    const version = ++jump;
    const source = session;
    const current = () => version === jump && isOpenFor(source);
    if (!current() || !hit) return false;
    generation ||= source.historyGeneration ?? '';
    selected = hit;
    jumping = true;
    error = '';
    let pageError = '';
    try {
      while (current()) {
        const rows = source.timelineItems;
        const found = locateSearchHit(rows, hit);
        // Until the whole Run is loaded a matching live row can still
        // conceal an earlier occurrence with the requested sequence.
        const run =
          found?.message.history_sequence == null &&
          hit.run_id &&
          rows.find(
            (item) =>
              item.type === 'assistant_run' && item.runId === hit.run_id,
          );
        if (reopenSearchGap(source, run, hit)) continue;
        const gap = run?.items?.find((item) => item.type === 'history_gap');
        if (found && !gap) {
          const destination = {
            hit,
            query,
            itemId: found.child?.id ?? found.row.id,
          };
          target = destination;
          if (await reveal(destination, current)) return current();
          break;
        }
        if (gap) {
          if (await history.loadRunHistory(source, gap)) continue;
          pageError = history.runHistoryError(source, gap);
        } else if (!run && source.hasOlderHistory) {
          if (await history.loadOlderHistory(source, 500)) continue;
          pageError = source.olderHistoryError;
        } else break;
        // A refresh can replace the gap with the target while we wait.
        if (pageError || source.timelineItems === rows) break;
      }
      if (current()) {
        target = null;
        error = pageError || t('chat.search.unavailable');
      }
      return false;
    } finally {
      if (current()) jumping = false;
    }
  }

  return {
    get key() {
      return session?.key ?? '';
    },
    get query() {
      return query;
    },
    get hits() {
      return hits;
    },
    get complete() {
      return complete;
    },
    get canContinue() {
      return Boolean(nextCursor);
    },
    get selected() {
      return selected;
    },
    get target() {
      return target;
    },
    get searching() {
      return searching;
    },
    get jumping() {
      return jumping;
    },
    get error() {
      return error;
    },
    open(source) {
      if (!isOpenFor(source)) close();
      session = source;
      generation = source.historyGeneration ?? '';
    },
    isOpenFor,
    setQuery(value) {
      if (value === query) return;
      query = value;
      clearResults();
      schedule();
    },
    refresh: schedule,
    loadMore() {
      if (!searching && nextCursor) return schedule(true, nextCursor);
    },
    select,
    close,
  };
}
