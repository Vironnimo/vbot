// Bounded in-memory caches for the chat surface. A long-lived tab otherwise
// accumulates run/sub-agent bookkeeping for every run it ever saw (handoff3
// B10); these helpers keep those projections bounded with oldest-first
// eviction so memory stays flat no matter how long the tab lives.

// Merge updates into a plain-object cache while keeping at most maxEntries
// entries outside the current view. Updated keys move to the end of the insertion
// order — so eviction removes the least-recently-written entries first.
// Returns the next cache object plus the evicted keys, so callers can release
// any bookkeeping tied to them.
export function mergeBoundedEntries(entries, updates, maxEntries, retained) {
  const normalizedUpdates = updates ?? {};
  const merged = {};
  for (const [key, value] of Object.entries(entries ?? {})) {
    if (!Object.prototype.hasOwnProperty.call(normalizedUpdates, key)) {
      merged[key] = value;
    }
  }
  Object.assign(merged, normalizedUpdates);

  const keys = Object.keys(merged);
  const evictedKeys = [];
  if (keys.length > maxEntries) {
    const candidates = retained ? keys.filter((key) => !retained(key)) : keys;
    for (let i = 0; i < candidates.length - maxEntries; i++) {
      const key = candidates[i];
      delete merged[key];
      evictedKeys.push(key);
    }
  }
  return { entries: merged, evictedKeys };
}

// A connection snapshot is authoritative only for active sub-agent statuses.
// Remove locally projected running/queued run and session entries before
// merging its active set, while preserving terminal statuses, durations, tool
// names, and the Sub-Agent-to-Run mappings used by historical rows.
export function replaceActiveSubAgentStatuses(
  entries,
  updates,
  maxEntries,
  retained,
) {
  const retainedEntries = {};
  const removedKeys = [];
  for (const [key, value] of Object.entries(entries ?? {})) {
    const isActiveStatusKey =
      (key.startsWith('run:') || key.startsWith('session:')) &&
      (value === 'running' || value === 'queued');
    if (isActiveStatusKey) {
      removedKeys.push(key);
      continue;
    }
    retainedEntries[key] = value;
  }
  const merged = mergeBoundedEntries(
    retainedEntries,
    updates,
    maxEntries,
    retained,
  );
  return {
    entries: merged.entries,
    evictedKeys: [...removedKeys, ...merged.evictedKeys],
  };
}

// Map evicted sub-agent status keys back to the controller's verification keys.
// Releasing those guards lets a still-rendered row whose status entry aged out
// inspect its durable work again instead of trusting a frozen descriptor.
export function subAgentGuardKeysForEvictedStatuses(evictedKeys) {
  const guardKeys = [];
  for (const key of evictedKeys ?? []) {
    if (typeof key !== 'string') {
      continue;
    }
    if (key.startsWith('run:')) {
      guardKeys.push(key.slice('run:'.length));
    } else if (key.startsWith('session:')) {
      guardKeys.push(key.slice('session:'.length));
    }
  }
  return guardKeys;
}
