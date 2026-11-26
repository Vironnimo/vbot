import { isDesktopAccessor } from './desktopBridge.js';

export const ACCESSOR_BROWSER = 'browser';
export const ACCESSOR_DESKTOP = 'desktop';

let documentConnectionId;

// Sockets and "this window" share the ID for this document. A later load or
// tab duplication gets its own module instance, even when storage is copied.
export function resolveClientConnectionId() {
  documentConnectionId ??= mintConnectionId();
  return documentConnectionId;
}

// Which app surface this window is — Desktop shell vs. plain browser.
export function resolveAccessorType() {
  return isDesktopAccessor() ? ACCESSOR_DESKTOP : ACCESSOR_BROWSER;
}

function mintConnectionId() {
  try {
    if (typeof globalThis.crypto?.randomUUID === 'function') {
      return globalThis.crypto.randomUUID();
    }
  } catch {
    // crypto unavailable — fall through to the time + random fallback.
  }
  return `c-${Date.now().toString(36)}-${Math.random().toString(36).slice(2, 10)}`;
}
