import { getContext, setContext } from 'svelte';

// The last server data each main view showed, kept by App for its lifetime so
// a revisited view renders its previous state at once and refreshes it
// silently instead of rebuilding from empty. Only server data belongs here,
// never drafts, selection or other interaction state; a view always reads the
// server again when it mounts, so a remembered value is a starting picture,
// never truth. Values are copied in and out, so neither the view's reactive
// state nor later mutations reach the stored copy. App drops the memory with
// itself (access loss, server switch), so data never crosses servers.

const VIEW_MEMORY_CONTEXT = Symbol('viewMemory');

export function createViewMemory() {
  // Deliberately not reactive: views read it once when they mount.
  const entries = Object.create(null);
  return {
    read(key) {
      return key in entries ? $state.snapshot(entries[key]) : undefined;
    },
    write(key, value) {
      entries[key] = $state.snapshot(value);
    },
  };
}

export function provideViewMemory(memory) {
  setContext(VIEW_MEMORY_CONTEXT, memory);
  return memory;
}

// All slots, for an owner whose key changes over its lifetime (an Extension
// page keys by its descriptor). Outside App (standalone mounts, tests) nothing
// is kept.
export function useViewMemories() {
  const memory = getContext(VIEW_MEMORY_CONTEXT) ?? null;
  return {
    read: (key) => memory?.read(key),
    write: (key, value) => memory?.write(key, value),
  };
}

// One view's slot.
export function useViewMemory(key) {
  const memories = useViewMemories();
  return {
    read: () => memories.read(key),
    write: (value) => memories.write(key, value),
  };
}
