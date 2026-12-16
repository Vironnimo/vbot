import { isDesktopAccessor } from './desktopBridge.js';

export const ACCESSOR_BROWSER = 'browser';
export const ACCESSOR_DESKTOP = 'desktop';
export const ACCESSOR_ANDROID = 'android';

let documentConnectionId;

// Sockets and "this window" share the ID for this document. A later load or
// tab duplication gets its own module instance, even when storage is copied.
export function resolveClientConnectionId() {
  documentConnectionId ??= mintConnectionId();
  return documentConnectionId;
}

// The Android app keeps its user-agent suffix across reloads, even after
// navigation has removed the initial query. This is only a presentation hint.
export function isAndroidAccessor() {
  return /(?:^|\s)vBotAndroid\/\d+(?:\s|$)/.test(
    globalThis.navigator?.userAgent ?? '',
  );
}

// Desktop hosts a separate compact Chat with its own restricted bridge. On
// the server's presence list it is still a window of the Desktop accessor.
export function isQuickChatWindow() {
  return (
    new URLSearchParams(globalThis.location?.search).get('quick_chat') === '1'
  );
}

export function resolveAccessorType() {
  if (isAndroidAccessor()) return ACCESSOR_ANDROID;
  return isDesktopAccessor() || isQuickChatWindow()
    ? ACCESSOR_DESKTOP
    : ACCESSOR_BROWSER;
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
