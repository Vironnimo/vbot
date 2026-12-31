import { bodyMatchOffsets, debugJsonEntries } from '$lib/debugView.js';

export const MAX_DEPTH = 30;

export function readableValue(value) {
  return typeof value === 'string' ? value : JSON.stringify(value, null, 2);
}

// Index matching keys and values, not the repeated role/name summaries.
// One path per field keeps large strings with many matches affordable.
export function readableMatches(value, query) {
  const fields = [];
  let length = 0;
  function add(text, path, key) {
    const offsets = bodyMatchOffsets(text, query);
    if (!offsets.length) return;
    fields.push({ path, key, offsets, first: length });
    length += offsets.length;
  }
  function visit(item, path) {
    const entries = path.length <= MAX_DEPTH && debugJsonEntries(item);
    if (!entries) {
      add(readableValue(item), path, false);
      return;
    }
    for (const [name, child] of entries) {
      const next = [...path, name];
      add(name, next, true);
      visit(child, next);
    }
  }
  visit(value, []);
  return {
    length,
    at(index) {
      const field = fields.findLast((item) => item.first <= index);
      if (!field) return null;
      const start = field.offsets[index - field.first];
      return {
        path: field.path,
        key: field.key,
        start,
        end: start + query.length,
      };
    },
  };
}

// Reveal a match beyond the rendering batch without mounting every sibling.
export function readableFields(entries, count, name) {
  if (!entries) return [];
  const shown = entries.slice(0, count);
  if (name !== undefined && !shown.some(([key]) => key === name)) {
    const target = entries.find(([key]) => key === name);
    if (target) shown.push(target);
  }
  return shown;
}
