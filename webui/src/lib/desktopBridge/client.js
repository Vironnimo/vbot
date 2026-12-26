export const BRIDGE_READY_EVENT = 'pywebviewready';

const DISABLED_DESKTOP_CAPABILITIES = Object.freeze({
  wakeword: false,
  voiceApi: 0,
  serverSelection: false,
  contextMenu: false,
  liveHotkey: false,
  microphone: false,
  audioDucking: false,
  dictation: false,
  quickChat: false,
  quickChatRenameGuard: false,
  zoom: false,
  taskbarBadge: false,
  restart: false,
  computerSharing: false,
  claudeCodeLogin: false,
  showInExplorer: false,
  secureOrigins: Object.freeze([]),
});

let cachedCapabilities = null;
let cachedBridgeApi = null;

/** Return whether the pywebview bridge is reachable. */
export function bridgeAvailable() {
  return typeof window !== 'undefined' && Boolean(window.pywebview?.api);
}

/** Call a bridge method by name, returning a Promise of the result. */
export function callBridge(method, ...args) {
  if (!bridgeAvailable()) {
    return Promise.reject(new Error('Desktop bridge not available'));
  }
  return window.pywebview.api[method](...args);
}

/**
 * Fetch desktop capabilities from the bridge.
 * Result is cached after the first successful call from a live bridge.
 * Returns disabled capability flags when the bridge is absent, without caching.
 * `voiceApi` is the Desktop Voice bridge version (0 when none is offered);
 * `microphone` offers the shared microphone settings, `audioDucking` lowering
 * other apps while a recording runs, `dictation` Desktop
 * dictation, `zoom` the window zoom, `taskbarBadge` the unread count on the
 * taskbar button; `restart` tells whether the Desktop can restart itself into
 * a new version (false for Desktops from before that protocol).
 */
export async function getDesktopCapabilities() {
  if (!bridgeAvailable()) {
    return { ...DISABLED_DESKTOP_CAPABILITIES };
  }
  if (cachedCapabilities && cachedBridgeApi === window.pywebview.api) {
    return cachedCapabilities;
  }
  const caps = await callBridge('getDesktopCapabilities');
  cachedCapabilities = {
    wakeword: Boolean(caps?.wakeword),
    voiceApi:
      Number.isSafeInteger(caps?.voiceApi) && caps.voiceApi > 0
        ? caps.voiceApi
        : 0,
    serverSelection: Boolean(caps?.serverSelection),
    contextMenu: Boolean(caps?.contextMenu),
    liveHotkey: Boolean(caps?.liveHotkey),
    microphone: Boolean(caps?.microphone),
    audioDucking: Boolean(caps?.audioDucking),
    dictation: Boolean(caps?.dictation),
    quickChat: caps?.quickChat === true,
    quickChatRenameGuard: caps?.quickChatRenameGuard === true,
    zoom: Boolean(caps?.zoom),
    taskbarBadge: Boolean(caps?.taskbarBadge),
    restart: Boolean(caps?.restart),
    computerSharing: Boolean(caps?.computerSharing),
    claudeCodeLogin:
      caps?.claudeCodeLogin === true &&
      typeof window.pywebview.api.startClaudeCodeLogin === 'function',
    showInExplorer:
      caps?.showInExplorer === true &&
      typeof window.pywebview.api.showInExplorer === 'function',
    secureOrigins: Array.isArray(caps?.secureOrigins)
      ? caps.secureOrigins.filter((origin) => typeof origin === 'string')
      : [],
  };
  cachedBridgeApi = window.pywebview.api;
  return cachedCapabilities;
}

/** Disabled capability flags for accessors without a Desktop bridge. */
export function disabledDesktopCapabilities() {
  return { ...DISABLED_DESKTOP_CAPABILITIES, secureOrigins: [] };
}

export const text = (value) =>
  typeof value === 'string' && value.trim().length > 0 ? value : null;
export const sequenceNumber = (value) =>
  Number.isSafeInteger(value) && value >= 0 ? value : null;
