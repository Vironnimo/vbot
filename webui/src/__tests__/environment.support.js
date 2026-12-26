import { vi } from 'vitest';

// A reused vmForks worker can bind static imports to the first file's API
// mock. Reset before any app import so the view catalogs stay on the same
// i18n instance as the components under test.
vi.hoisted(() => vi.resetModules());

// Isolated components can mount any management editor directly.
import '../lib/i18n/installViews.js';

// Vitest setup for every suite. jsdom has no ResizeObserver, but dnd-kit (the
// SortableList dependency) subclasses it while its module loads, so every
// suite that imports a sortable view needs the constructor to exist. The stub
// never reports a resize; suites that measure layout stub their own.
if (
  typeof window !== 'undefined' &&
  typeof globalThis.ResizeObserver !== 'function'
) {
  globalThis.ResizeObserver = class ResizeObserver {
    observe() {}
    unobserve() {}
    disconnect() {}
  };
}
