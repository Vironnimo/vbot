import { workingSpanStarts } from './chatTimelinePresentation.js';

// The server owns conversation semantics. This module applies its keyed
// projections, preserving unchanged objects so streaming touches only its tail.
// Items are immutable: every change replaces the changed objects up to a new
// `timelineItems` array, which Chat keeps outside its deep `$state` proxy
// (`chatState/timelineItems.svelte.js`) and renders by identity.
export function visibleTimelineItemsForRender(sessionState) {
  const visible = [];
  for (const item of sessionState?.timelineItems ?? []) {
    if (
      item.type === 'assistant_run' &&
      (item.status === 'running' || item.status === 'completed') &&
      item.items?.length > 0 &&
      item.items.every((child) => child.type === 'compaction_separator')
    ) {
      for (const child of item.items) {
        visible.push(item.inherited ? { ...child, inherited: true } : child);
      }
    } else {
      visible.push(item);
    }
  }
  return visible;
}

// The Activity panel and Sub-Agent reconciliation follow only this Session's
// Tool calls. Inherited Runs stay in the transcript, including later child pages.
// Retain their input while a Run's text grows or an unrelated row changes.
export function timelineToolRuns(items, previous) {
  const runs = items.filter(
    (item) =>
      item.type === 'assistant_run' && !item.inherited && item.tools?.length,
  );
  if (
    runs.length === previous.length &&
    runs.every((run, index) => {
      const row = previous[index];
      return (
        run.id === row.id &&
        run.runId === row.runId &&
        (run.tools === row.items ||
          (run.tools.length === row.items.length &&
            run.tools.every((tool, n) => tool === row.items[n])))
      );
    })
  )
    return previous;
  return runs.map(({ id, runId, tools }) => ({
    id,
    runId,
    type: 'assistant_run',
    items: tools,
  }));
}

// Parts of each long Run, per Run object and Working mode. Patches replace a
// changed Run and keep unchanged ones, so an unchanged Run keeps its part
// objects and their rows do not render again while another Run streams.
const longRunParts = new WeakMap();
const CHILDREN_PER_PART = 30;

// Run is a semantic unit, not an indivisible DOM row. Stable position buckets
// let the existing viewport unmount old parts of one unusually long Run. In
// either mode a program keeps its calls. Compact Work details also keep a
// Working span together. Every part carries the whole Run as `runItems`.
export function timelineRowsForViewport(items, workingMode = 'normal') {
  const mode = workingMode === 'compact' ? 'compact' : 'normal';
  const rows = [];
  for (const item of items) {
    if (
      item.type !== 'assistant_run' ||
      (item.items.length <= CHILDREN_PER_PART &&
        item.items[0]?.type !== 'history_gap')
    ) {
      rows.push(item);
      continue;
    }
    let parts = longRunParts.get(item);
    if (!parts) longRunParts.set(item, (parts = {}));
    parts[mode] ??= longRunViewportParts(item, mode);
    for (const part of parts[mode]) rows.push(part);
  }
  return rows;
}

function longRunViewportParts(item, mode) {
  const spanStarts = workingSpanStarts(item, mode);
  const groups = new Map();
  // Programs and Working spans are contiguous. A joined child stays in
  // the preceding part even when its own position crosses a boundary.
  let part;
  for (let index = 0; index < item.items.length; index++) {
    const child = item.items[index];
    if (!spanStarts.has(child.id))
      part = Math.floor((child.position ?? index) / CHILDREN_PER_PART);
    if (!groups.has(part)) groups.set(part, []);
    groups.get(part).push(child);
  }
  const parts = [...groups];
  return parts.map(([part, children], index) => ({
    ...item,
    // An append starts a new part without remounting any existing row,
    // including the original Run row when it first crosses the boundary.
    id: part === 0 ? item.id : `${item.id}:part:${part}`,
    sourceItemId: item.id,
    runItems: item.items,
    items: children,
    segment_first: index === 0,
    segment_tail: index === parts.length - 1,
  }));
}

export function runIdOf(item) {
  return item?.runId ?? item?.run_id ?? item?.message?.history_run_id;
}

// A replacement invalidates other Runs' patch bases. Keep the base of a
// live projection retained across that replacement, including sequence zero.
function retainRunSequence(session, runId) {
  const sequence = session.timelineSequences?.[runId];
  session.timelineSequences =
    runId && Number.isInteger(sequence) ? { [runId]: sequence } : {};
}

export function truncateTimelineForEdit(session, isTarget, acceptedRunId) {
  const accepted = (item) => acceptedRunId && runIdOf(item) === acceptedRunId;
  let target;
  // The Run stream can deliver the new input and output before chat.edit
  // replies. Only the superseded tail belongs to the old conversation.
  for (let index = session.timelineItems.length - 1; index >= 0; index--) {
    const row = session.timelineItems[index];
    if (accepted(row)) continue;
    target = isTarget(row.message)
      ? row.message
      : row.items?.findLast((child) => isTarget(child.message))?.message;
    if (!target) continue;
    session.timelineItems = session.timelineItems.filter(
      (item, i) => i < index || accepted(item),
    );
    break;
  }
  target ??= session.messages.findLast(isTarget);
  if (target) retainRunSequence(session, acceptedRunId);
  return target;
}

// A reconnect only sends the last children. Adjacency cannot establish
// freshness: a Tool near the start of a program can finish after hundreds of
// calls have pushed it out of the new window. Leave the server's gap loadable
// unless every child replacing it is both contiguous and settled.
function settledChild(child) {
  if (child.streaming || child.status === 'running') return false;
  if (child.type === 'tool_call') return child.finished === true;
  // Failed attempts leave a live warning but no History checkpoint.
  if (child.type === 'compaction_separator')
    return child.status === 'completed';
  return child.type !== 'usage_limit_warning';
}

// Compact History includes all User records even when the corresponding
// Steer is outside the delivered window. Public ids can repeat within a Run.
function storedUsers(messages = []) {
  const runs = new Map();
  for (const message of messages) {
    if (message.role !== 'user' || message.history_sequence == null) continue;
    const run = message.history_run_id;
    if (!run) continue;
    if (!runs.has(run)) runs.set(run, new Map());
    const users = runs.get(run);
    users.set(message.id, users.has(message.id) ? null : message);
  }
  return runs;
}

function needsSequence(child) {
  return (
    child.type === 'assistant_output' &&
    child.messages?.[0]?.history_sequence == null
  );
}

function retainWindowPrefix(previous, incoming, users) {
  const start = incoming.window_start;
  if (!previous || !(start > 0) || incoming.items[0]?.type !== 'history_gap')
    return incoming;
  const suffix = incoming.items.slice(1);
  const incomingIds = new Set(suffix.map((child) => child.id));
  const prefix = [];
  let next = 0;
  let refreshThrough = 0;
  let unsequencedThrough = 0;
  let overlap;
  for (let child of previous.items) {
    if (child.type === 'history_gap') {
      next = child.remaining ?? previous.items[1]?.position;
    } else {
      if (child.position >= start) {
        overlap = child;
        break;
      }
      if (
        child.position !== next ||
        incomingIds.has(child.id) ||
        !settledChild(child)
      )
        return incoming;
      if (incoming.source === 'history') {
        if (
          child.type === 'user_message' &&
          child.message?.history_sequence == null
        ) {
          const stored = users?.get(child.message?.id);
          if (stored) child = { ...child, message: stored };
          else refreshThrough = prefix.length + 1;
        } else if (needsSequence(child)) {
          unsequencedThrough = prefix.length + 1;
        }
      }
      next++;
    }
    prefix.push(child);
  }
  if (next !== start || prefix.at(-1)?.type === 'history_gap') return incoming;
  // A transient row hidden in the old gap may have disappeared, shifting
  // every later position. Check the join by identity. Without any overlap
  // only a prefix we know all the way back to position zero is safe.
  if (overlap) {
    if (overlap.position !== start || overlap.id !== suffix[0]?.id)
      return incoming;
  } else if (runGap(previous)) return incoming;
  const gapBefore = (first) =>
    first
      ? { ...incoming.items[0], before: first.id, remaining: first.position }
      : incoming.items[0];
  if (refreshThrough === prefix.length) return incoming;
  const row = { ...incoming };
  // A settled answer is still readable without its stored sequence.
  // Keep it mounted until a search actually needs that exact occurrence.
  if (unsequencedThrough > refreshThrough) {
    row.searchGap = gapBefore(prefix[unsequencedThrough]);
  }
  if (refreshThrough) {
    prefix.splice(0, refreshThrough, gapBefore(prefix[refreshThrough]));
  }
  row.items = [...prefix, ...suffix];
  return row;
}

function findRun(session, runId) {
  return session.timelineItems.findLast(
    (item) => item.type === 'assistant_run' && runIdOf(item) === runId,
  );
}

function runGap(run) {
  const first = run?.items?.[0];
  return first?.type === 'history_gap' ? first : undefined;
}

export function findRunHistoryGap(session, runId) {
  return runGap(findRun(session, runId));
}

// A search jump can replace a retained live prefix with its durable page.
// Reuse the normal gap read, including its stale-response and retry rules.
export function reopenSearchGap(session, run, hit) {
  if (!run?.searchGap || hit.role !== 'assistant') return false;
  const { searchGap, ...row } = run;
  if (
    !run.items.some(
      (child) =>
        needsSequence(child) &&
        (child.messages?.[0]?.id ?? child.messageId) === hit.message_id,
    )
  )
    return false;
  const start = run.items.findIndex((child) => child.id === searchGap.before);
  if (start < 0) return false;
  row.items = [searchGap, ...run.items.slice(start)];
  const updated = withCollections(row);
  session.timelineItems = session.timelineItems.map((item) =>
    item === run ? updated : item,
  );
  return true;
}

// A sparse patch can reorder or remove the child named by a page cursor.
// The next read must end immediately before the contiguous loaded suffix,
// even if individual earlier children have already arrived on the stream.
function orderWindow(children) {
  children.sort((left, right) => left.position - right.position);
  const gap = children[0];
  if (gap?.type !== 'history_gap') return children;
  if (children.length === 1) return null;
  let first = children.at(-1);
  for (let i = children.length - 2; i > 0; i--) {
    if (children[i].position !== first.position - 1) break;
    first = children[i];
  }
  if (first.position === 0) return children.slice(1);
  if (first.id !== gap.before || first.position !== gap.remaining)
    children[0] = { ...gap, before: first.id, remaining: first.position };
  return children;
}

export function mergeRunChildPage(session, page) {
  if (session.historyGeneration !== page.history_generation) return false;
  const run = findRun(session, page.run_id);
  // The page continues exactly the gap it was read for; once the Run was
  // reset or extended past it, merging would leave a hole or duplicates.
  const gap = runGap(run);
  if (!gap || gap.before !== page.before) return false;
  const children = new Map(
    run.items
      .filter((child) => child.type !== 'history_gap')
      .map((child) => [child.id, child]),
  );
  for (const child of page.items ?? [])
    if (!children.has(child.id)) children.set(child.id, child);
  const items = orderWindow([...children.values()]);
  if (!items) return false;
  const updated = withCollections({ ...run, items });
  session.timelineItems = session.timelineItems.map((item) =>
    item === run ? updated : item,
  );
  return true;
}

function withCollections(item) {
  if (item?.type !== 'assistant_run') return item;
  const children = item.items ?? [];
  return {
    ...item,
    items: children,
    tools: children.filter((child) => child.type === 'tool_call'),
    outputs: children.filter((child) => child.type === 'assistant_output'),
    reasoning: children.filter((child) => child.type === 'reasoning'),
  };
}

// A snapshot may repeat a long unchanged prefix after reconnection. Reuse its
// JSON subtrees, including child identities held by disclosure/media controls.
function reuse(previous, incoming) {
  if (previous === incoming) return previous;
  if (
    !previous ||
    !incoming ||
    typeof previous !== 'object' ||
    typeof incoming !== 'object'
  )
    return incoming;
  if (Array.isArray(previous) !== Array.isArray(incoming)) return incoming;
  const keys = Object.keys(incoming);
  let same = keys.length === Object.keys(previous).length;
  const result = Array.isArray(incoming) ? [] : {};
  for (const key of keys) {
    result[key] = reuse(previous[key], incoming[key]);
    same &&= result[key] === previous[key];
  }
  return same ? previous : result;
}

// History pages and stream snapshots use the same row reconciliation. A
// reset starts a fresh lineage, so no old children can fill its gaps.
function reconcileRows(existing, incoming, historyMessages) {
  const known = new Map(existing.map((item) => [item.id, item]));
  const users = storedUsers(historyMessages);
  return incoming.map((item) => {
    const previous = known.get(item.id);
    if (previous === item) return item;
    const row = retainWindowPrefix(previous, item, users.get(runIdOf(item)));
    const merged = reuse(previous, withCollections(row));
    // The unseen prefix can change even if its cursor and every visible
    // child stayed identical. The gap object identifies this snapshot to
    // in-flight page reads. Ordinary text patches keep that identity.
    const gap = runGap(merged);
    if (gap && gap === runGap(previous))
      return { ...merged, items: [{ ...gap }, ...merged.items.slice(1)] };
    return merged;
  });
}

function shareRows(previous, next) {
  return previous.length === next.length &&
    next.every((row, index) => previous[index] === row)
    ? previous
    : next;
}

// History delivers ordered pages of complete Runs interleaved with standalone
// records. At each overlap consume through that point in page order, once.
// Unrelated rows stay in place. An incoming Run can lose its User/error rows
// or disappear entirely, so its old slot is matched by Run id as well.
export function mergeTimelineItems(
  existing = [],
  incoming = [],
  { prepend = false, replaceRunIds = [], historyMessages } = {},
) {
  if (prepend) {
    // The older read can overlap the current page but can never refresh it.
    const ids = new Set(existing.map((row) => row.id));
    const runs = new Set(existing.map(runIdOf).filter(Boolean));
    const older = incoming.filter(
      (row) => !ids.has(row.id) && !runs.has(runIdOf(row)),
    );
    return older.length
      ? [...older.map(withCollections), ...existing]
      : existing;
  }
  if (!incoming.length && !replaceRunIds.length) return existing;
  const page = reconcileRows(existing, incoming, historyMessages);
  const slot = new Map();
  const replaced = new Map(replaceRunIds.map((id) => [id, -1]));
  page.forEach((row, index) => {
    slot.set(row.id, index);
    const runId = runIdOf(row);
    if (replaced.has(runId)) replaced.set(runId, index);
  });
  const merged = [];
  let cursor = 0;
  for (const row of existing) {
    const through = replaced.get(runIdOf(row)) ?? slot.get(row.id);
    if (through === undefined) merged.push(row);
    else while (cursor <= through) merged.push(page[cursor++]);
  }
  while (cursor < page.length) merged.push(page[cursor++]);
  return shareRows(existing, merged);
}

export function loadTimelineItems(session, items, options = {}) {
  if (!Array.isArray(items)) return;
  const previous = session.timelineItems ?? [];
  if (options.prepend) {
    session.timelineItems = mergeTimelineItems(previous, items, options);
    return;
  }
  const {
    activeRunId,
    timelineSequence,
    replaceRunIds = [],
    historyMessages,
  } = options;
  const changedGeneration =
    options.generation &&
    session.historyGeneration &&
    options.generation !== session.historyGeneration;
  const reset = changedGeneration || options.reset;
  const incremental = options.incremental && !reset;
  // Order and freshness are independent. Even a stale projection tells us
  // where its Run goes relative to missed Runs and standalone records. Put
  // the fresher *whole* block in that slot before merging the page.
  const newerLive =
    !changedGeneration &&
    activeRunId &&
    (session.timelineSequences?.[activeRunId] ?? -1) > (timelineSequence ?? -1);
  const keepId = newerLive ? activeRunId : options.retainedRunId;
  const kept = keepId
    ? previous.filter((item) => runIdOf(item) === keepId)
    : [];
  const page = kept.length ? replaceRunItems(items, keepId, kept) : items;
  session.timelineItems = incremental
    ? mergeTimelineItems(previous, page, { replaceRunIds, historyMessages })
    : shareRows(
        previous,
        reconcileRows(reset ? kept : previous, page, historyMessages),
      );

  // Only a retained or freshly installed Run can be a base for another
  // patch. A completed/replaced Run's old sequence must not outlive it.
  if (incremental) {
    for (const id of replaceRunIds) {
      if (id !== keepId && session.timelineSequences)
        delete session.timelineSequences[id];
    }
  } else retainRunSequence(session, kept.length ? keepId : undefined);
  if (activeRunId && Number.isInteger(timelineSequence) && !kept.length)
    (session.timelineSequences ??= {})[activeRunId] = timelineSequence;
}

// A stream owns one Run. Its outer rows are the Run's User input, Run and
// any errors. Work on a private candidate and publish its rows and sequence
// together only after the complete patch was applicable.
export function applyTimelineEvent(session, type, data) {
  if (!data?.run_id || !Number.isInteger(data.sequence)) return false;
  const { run_id: runId, history_generation: generation, sequence } = data;
  if (
    generation &&
    session.historyGeneration &&
    generation !== session.historyGeneration
  )
    return false;
  const base = session.timelineSequences?.[runId];
  const previous = session.timelineItems ?? [];
  let next;
  if (type === 'timeline_snapshot') {
    if (sequence < (base ?? -1) || !Array.isArray(data.items)) return false;
    next = replaceRunItems(
      previous,
      runId,
      reconcileRows(previous, data.items),
    );
  } else if (type === 'timeline_update') {
    if (
      !Number.isInteger(base) ||
      data.base_sequence !== base ||
      sequence <= base
    )
      return false;
    next = patchRun(previous, data);
    if (!next) return false;
  } else return false;
  if (generation) session.historyGeneration = generation;
  session.timelineItems = next;
  (session.timelineSequences ??= {})[runId] = sequence;
  return true;
}

function patchRun(previous, patch) {
  const runId = patch.run_id;
  const outerChanged =
    patch.item_order || patch.remove?.length || patch.upsert?.length;
  // Text-only frames can copy the array once and replace just the tail
  // Run, without indexing or rebuilding the entire conversation.
  let rows = previous;
  if (outerChanged) {
    const removed = new Set(patch.remove);
    rows = mergeTimelineItems(
      previous.filter((row) => runIdOf(row) === runId && !removed.has(row.id)),
      patch.upsert,
    );
  }
  if (patch.run) {
    const index = rows.findLastIndex(
      (row) =>
        row.type === 'assistant_run' &&
        row.id === patch.run.id &&
        runIdOf(row) === runId,
    );
    if (index < 0) return null;
    const run = rows[index];
    const children = patchChildren(run.items, patch);
    if (!children) return null;
    rows = rows.slice();
    rows[index] = withCollections({ ...run, ...patch.run, items: children });
  }
  if (!outerChanged) return rows;
  if (patch.item_order) {
    const byId = new Map(rows.map((row) => [row.id, row]));
    rows = inOrder(byId, patch.item_order);
    if (!rows) return null;
  }
  return replaceRunItems(previous, runId, rows);
}

function inOrder(byId, order) {
  if (order.length !== byId.size) return null;
  const rows = [];
  for (const id of order) {
    if (!byId.has(id)) return null;
    rows.push(byId.get(id));
    byId.delete(id);
  }
  return rows;
}

function updatedChild(prior, update) {
  const child = { ...prior };
  for (const [key, suffix] of Object.entries(update.append ?? {}))
    child[key] = (child[key] ?? '') + suffix;
  return Object.assign(child, update.set);
}

function patchChildren(items, patch) {
  // Streaming deltas usually touch one child near the end. Its position
  // is stable, so we can replace it without indexing the whole Run.
  if (
    !patch.order &&
    !patch.positions &&
    !patch.remove_children?.length &&
    !patch.children?.length &&
    patch.child_updates?.length === 1
  ) {
    const [update] = patch.child_updates;
    const index = items.findLastIndex((child) => child.id === update.id);
    return index < 0
      ? null
      : items.with(index, updatedChild(items[index], update));
  }
  const children = new Map(items.map((row) => [row.id, row]));
  for (const id of patch.remove_children ?? []) children.delete(id);
  for (const child of patch.children ?? []) children.set(child.id, child);
  for (const [id, position] of Object.entries(patch.positions ?? {})) {
    if (children.has(id)) children.set(id, { ...children.get(id), position });
  }
  for (const update of patch.child_updates ?? []) {
    const prior = children.get(update.id);
    if (!prior) return null;
    children.set(update.id, updatedChild(prior, update));
  }
  if (patch.order) return inOrder(children, patch.order);
  const next = [...children.values()];
  if (
    patch.windowed &&
    (patch.positions || patch.children?.length || patch.remove_children?.length)
  )
    return orderWindow(next);
  return shareRows(items, next);
}

function replaceRunItems(items, runId, replacement) {
  const replacementIds = new Set(replacement.map((item) => item.id));
  const owned = (item) =>
    runIdOf(item) === runId || replacementIds.has(item.id);
  const index = items.findIndex(owned);
  const position = index < 0 ? items.length : index;
  return shareRows(items, [
    ...items.slice(0, position),
    ...replacement,
    ...items.slice(position).filter((item) => !owned(item)),
  ]);
}
