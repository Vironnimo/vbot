/** Desktop capability detection and pywebview bridge client.

 * The Desktop accessor injects `window.pywebview.api` when the WebUI
 * loads with `?accessor=desktop` or a restricted API for `?quick_chat=1`.
 */

import { isPlainObject } from './values.js';

import {
  BRIDGE_READY_EVENT,
  bridgeAvailable,
  callBridge,
  getDesktopCapabilities,
  text,
} from './desktopBridge/client.js';

export {
  getDesktopCapabilities,
  disabledDesktopCapabilities,
} from './desktopBridge/client.js';
export {
  getVoiceStatus,
  setVoiceEnabled,
  updateVoiceConfig,
  listMicrophones,
  getDesktopMicrophone,
  setDesktopMicrophone,
  AUDIO_DUCKING_LEVEL_MIN,
  AUDIO_DUCKING_LEVEL_MAX,
  AUDIO_DUCKING_LEVEL_DEFAULT,
  getDesktopAudioDucking,
  setDesktopAudioDucking,
  setDesktopPageRecording,
  listWakewordModels,
  addWakewordModel,
  cancelWakewordModelDownload,
  importWakewordModel,
  deleteWakewordModel,
  retryVoice,
  stopVoiceRecording,
  startVoiceCalibration,
  restartVoiceCalibration,
  stopVoiceCalibration,
  onDesktopVoicePush,
} from './desktopBridge/voice.js';
export {
  getDesktopQuickChat,
  setDesktopQuickChat,
  renameDesktopQuickChatAgent,
  onQuickChatState,
  setQuickChatPinned,
  openQuickChatSession,
  approveQuickChatCaptures,
  getQuickChatCapture,
  acknowledgeQuickChatCaptures,
  getDesktopDictation,
  setDesktopDictation,
  onDesktopDictationRecording,
} from './desktopBridge/shortcuts.js';

const BRIDGE_READY_TIMEOUT_MS = 5000;
const LIVE_REQUEST_EVENT = 'vbot-desktop-live';
const LIVE_REQUEST_ACTIONS = new Set(['start', 'toggle']);
const LIVE_REQUEST_SOURCES = new Set(['wakeword', 'hotkey']);
const OPEN_SESSION_EVENT = 'vbot-desktop-open-session';
const UPDATE_PUSH_EVENT = 'vbot-desktop-update';
const RESTART_REQUEST_EVENT = 'vbot-desktop-restart';
const COMPUTER_SHARING_PUSH_EVENT = 'vbot-desktop-computer-sharing';
// The Voice UI works only against this Desktop Voice bridge version.
const DESKTOP_VOICE_API_VERSION = 4;
// A Live voice start never waits longer than this for the Desktop capabilities
// that decide whether the page may open the microphone.
const MICROPHONE_ACCESS_TIMEOUT_MS = 3000;
const DESKTOP_ERROR_CODE_PATTERN = /^[a-z][a-z0-9_]*$/;
// The user said no in the Desktop's own dialog: another server's page asked to
// add or remove a server, read the clipboard or install a wake word model.
const DESKTOP_DECLINED = 'declined';

/** The main Desktop window can discover the full set of capabilities. */
export function isDesktopAccessor() {
  if (typeof window === 'undefined') {
    return false;
  }
  const params = new URLSearchParams(window.location.search);
  return params.get('accessor') === 'desktop';
}

export function isQuickChatWindow() {
  const params = new URLSearchParams(globalThis.window?.location?.search);
  return params.get('quick_chat') === '1';
}

// Older popup bridges offer neither action. Only fall back when the method
// is absent, never after the Desktop declined or failed an operation.
export function hasDesktopClipboardWrite() {
  return (
    isDesktopAccessor() ||
    (isQuickChatWindow() &&
      typeof window.pywebview?.api?.setClipboardText === 'function')
  );
}

export function hasDesktopExternalBrowser() {
  return (
    isDesktopAccessor() ||
    (isQuickChatWindow() &&
      typeof window.pywebview?.api?.openExternalUrl === 'function')
  );
}

/**
 * Resolve once the pywebview bridge is ready, or false after a short timeout.
 *
 * pywebview creates `window.pywebview.api` asynchronously and announces it via
 * `pywebviewready`; Desktop boot must wait for that instead of treating the
 * first missing global as a permanent browser mode.
 */
export function waitForDesktopBridge(timeoutMs = BRIDGE_READY_TIMEOUT_MS) {
  if (!isDesktopAccessor()) {
    return Promise.resolve(false);
  }

  if (bridgeAvailable()) {
    return Promise.resolve(true);
  }

  return new Promise((resolve) => {
    let resolved = false;
    let timeoutId = null;

    const finish = () => {
      if (resolved) {
        return;
      }
      resolved = true;
      window.removeEventListener(BRIDGE_READY_EVENT, finish);
      if (timeoutId) {
        clearTimeout(timeoutId);
      }
      resolve(bridgeAvailable());
    };

    window.addEventListener(BRIDGE_READY_EVENT, finish, { once: true });
    timeoutId = setTimeout(finish, timeoutMs);
  });
}

/**
 * The stable error code of a rejected Desktop bridge call, or null.
 *
 * The Desktop rejects a known, user-actionable failure with an Error whose
 * message is exactly its code (for example `voice_config_invalid`); any other
 * failure carries a human-readable message instead.
 */
export function desktopErrorCode(error) {
  const message = error?.message;
  return typeof message === 'string' && DESKTOP_ERROR_CODE_PATTERN.test(message)
    ? message
    : null;
}

/**
 * True when the user declined the bridge call in the Desktop's own dialog.
 * The user just answered, so the page reports nothing.
 */
export function isDesktopDeclined(error) {
  return desktopErrorCode(error) === DESKTOP_DECLINED;
}

/** Open the installation server's interactive Claude Code sign-in console. */
export async function startClaudeCodeLogin() {
  return callBridge('startClaudeCodeLogin');
}

function normalizeComputerSharing(raw) {
  if (
    !isPlainObject(raw) ||
    (raw.computer_id !== null && typeof raw.computer_id !== 'string')
  ) {
    throw new Error('The Desktop returned an invalid computer sharing status');
  }
  const capabilityId = (id) =>
    typeof id === 'string' &&
    id.length <= 2400 &&
    id !== 'name' &&
    (/^[a-z][a-z0-9_]{0,63}$/.test(id) ||
      /^extension:(?:[A-Za-z0-9_.~-]|%[0-9A-F]{2})+:[a-z][a-z0-9_]{0,63}$/.test(
        id,
      ));
  const declared = Array.isArray(raw.capability_catalog)
    ? raw.capability_catalog
    : Object.keys(raw.capabilities ?? {}).map((id) => ({ id, label: id }));
  const capabilityCatalog = [];
  if (
    new TextEncoder().encode(JSON.stringify(declared)).byteLength >
    4 * 1024 * 1024
  ) {
    throw new Error(
      'The Desktop capability catalog exceeds its transport budget',
    );
  }
  const seen = new Set();
  for (const item of declared) {
    if (!isPlainObject(item) || !capabilityId(item.id) || seen.has(item.id))
      continue;
    seen.add(item.id);
    capabilityCatalog.push({
      id: item.id,
      owner: text(item.owner),
      label: typeof item.label === 'string' ? item.label : item.id,
      description: text(item.description),
    });
  }
  return {
    computer_id: raw.computer_id,
    name: typeof raw.name === 'string' ? raw.name : '',
    server_url: typeof raw.server_url === 'string' ? raw.server_url : '',
    connected: raw.connected === true,
    reload_supported: raw.reload_supported === true,
    reloading: raw.reloading === true,
    capability_catalog: capabilityCatalog,
    capabilities: Object.fromEntries(
      capabilityCatalog.map(({ id }) => [id, raw.capabilities?.[id] === true]),
    ),
    available: Object.fromEntries(
      capabilityCatalog.map(({ id }) => [id, raw.available?.[id] === true]),
    ),
    capability_errors: Object.fromEntries(
      capabilityCatalog
        .filter(({ id }) => typeof raw.capability_errors?.[id] === 'string')
        .map(({ id }) => [id, raw.capability_errors[id]]),
    ),
    extensions: Array.isArray(raw.extensions)
      ? raw.extensions
          .filter(
            (entry) => isPlainObject(entry) && typeof entry.name === 'string',
          )
          .map((entry) => ({
            name: entry.name,
            status: text(entry.status),
            error: text(entry.error),
            change: text(entry.change),
            capability_errors: Array.isArray(entry.capability_errors)
              ? entry.capability_errors.filter((id) => typeof id === 'string')
              : [],
          }))
      : [],
    active_terminals: Number.isSafeInteger(raw.active_terminals)
      ? Math.max(0, raw.active_terminals)
      : 0,
    error_code: text(raw.error_code),
  };
}

export async function getComputerSharing() {
  return normalizeComputerSharing(await callBridge('getComputerSharing'));
}

export async function setComputerSharing(changes) {
  return normalizeComputerSharing(
    await callBridge('setComputerSharing', changes),
  );
}

export async function reloadDesktopExtensions() {
  return normalizeComputerSharing(await callBridge('reloadDesktopExtensions'));
}

export function onComputerSharing(handler) {
  if (typeof window === 'undefined') return () => {};
  const listener = (event) => {
    if (
      isPlainObject(event?.detail) &&
      (event.detail.computer_id === null ||
        typeof event.detail.computer_id === 'string')
    ) {
      handler(normalizeComputerSharing(event.detail));
    }
  };
  window.addEventListener(COMPUTER_SHARING_PUSH_EVENT, listener);
  return () =>
    window.removeEventListener(COMPUTER_SHARING_PUSH_EVENT, listener);
}

/** True when the capabilities offer the Voice bridge this WebUI speaks. */
export function supportsDesktopVoice(capabilities) {
  return (
    capabilities?.wakeword === true &&
    capabilities?.voiceApi === DESKTOP_VOICE_API_VERSION
  );
}

/** Replace the Desktop host clipboard with plain text. */
export async function setDesktopClipboardText(text) {
  return callBridge('setClipboardText', String(text));
}

/**
 * Read plain text from the Desktop host clipboard. The page of a server other
 * than the installation's own asks the user first (`declined`).
 */
export async function getDesktopClipboardText() {
  const text = await callBridge('getClipboardText');
  return typeof text === 'string' ? text : '';
}

/** Open an absolute HTTP(S) URL in the Desktop host's default browser. */
export async function openDesktopExternalUrl(url) {
  return callBridge('openExternalUrl', url);
}

/** Select the current local file in Windows Explorer without launching it. */
export async function showInExplorer(path) {
  return callBridge('showInExplorer', path);
}

/** Return Desktop-local remembered servers, including the active marker. */
export async function listDesktopServers() {
  const servers = await callBridge('listServers');
  return Array.isArray(servers) ? servers : [];
}

/**
 * Remember a Desktop server without changing the current connection. The page
 * of a server other than the installation's own asks the user first for a new
 * server (`declined`).
 */
export async function addDesktopServer(host, port, label = '') {
  return callBridge('addServer', host, port, label);
}

/**
 * Forget an inactive remembered Desktop server. The page of a server other
 * than the installation's own asks the user first (`declined`).
 */
export async function removeDesktopServer(host, port, removalKey) {
  // Older Desktop clients list no key and take only two arguments.
  return removalKey == null
    ? callBridge('removeServer', host, port)
    : callBridge('removeServer', host, port, removalKey);
}

/**
 * Probe a remembered Desktop server and navigate only after the bridge Promise
 * resolves. Replacing the page inside the Python bridge call destroys
 * pywebview's callback, so JavaScript deliberately owns the final navigation.
 */
//
// A server that needs this Desktop signed in first answers `pairing_required`
// with a `url` as well: the window then shows the Desktop's connection screen,
// where the user decides about pairing. A server that is not remembered is
// added first, which the page of a server other than the installation's own
// asks the user for (`declined`).
export async function selectDesktopServer(host, port) {
  const result = await callBridge('selectServer', host, port);
  if (result?.url) {
    window.location.assign(result.url);
  }
  return result;
}

function withTimeout(promise, timeoutMs) {
  let timer = null;
  const timeout = new Promise((_, reject) => {
    timer = setTimeout(
      () => reject(new Error('Desktop bridge timed out')),
      timeoutMs,
    );
  });
  return Promise.race([promise, timeout]).finally(() => clearTimeout(timer));
}

/**
 * Check whether this Desktop page may open the microphone for Live voice.
 *
 * Resolves null when it may, or `desktop_restart_required` when the server
 * is not a secure context because it was added after the Desktop app started.
 * A secure page never asks the bridge. On an insecure page a bridge failure is
 * logged and also resolves `desktop_restart_required`: without a secure
 * context the page cannot open the microphone anyway.
 */
export async function desktopMicrophoneAccess({
  timeoutMs = MICROPHONE_ACCESS_TIMEOUT_MS,
} = {}) {
  if (typeof window === 'undefined' || window.isSecureContext !== false)
    return null;
  let capabilities = null;
  try {
    if (await waitForDesktopBridge(timeoutMs))
      capabilities = await withTimeout(getDesktopCapabilities(), timeoutMs);
  } catch (error) {
    console.warn('Desktop capabilities unavailable for Live voice', error);
  }
  // Desktop makes every server it knows at startup a secure context.
  if (!capabilities?.secureOrigins.includes(window.location.origin))
    return 'desktop_restart_required';
  console.warn(
    'Desktop marked this server secure, but the page is not a secure context',
  );
  return null;
}

/**
 * Handle Live voice requests the Desktop pushes to this page (a wake phrase
 * with the Live voice action or the global hotkey).
 *
 * `handler({action, source})` receives `start` or `toggle` from `wakeword` or
 * `hotkey`; returning `false` reports the request as not handled. Returns a
 * cleanup function.
 */
export function onDesktopLiveRequest(handler) {
  if (typeof window === 'undefined') return () => {};
  const listener = (event) => {
    const action = event?.detail?.action;
    const source = event?.detail?.source;
    if (!LIVE_REQUEST_ACTIONS.has(action) || !LIVE_REQUEST_SOURCES.has(source))
      return;
    // The Desktop reads a cancelled event as "handled".
    if (handler({ action, source }) !== false) event.preventDefault();
  };
  window.addEventListener(LIVE_REQUEST_EVENT, listener);
  return () => window.removeEventListener(LIVE_REQUEST_EVENT, listener);
}

/**
 * Handle the Desktop's requests to open one Session (a later launch of the
 * Desktop app with `--open-session`, for example from a tray notification).
 *
 * `handler({agentId, sessionId})` receives the Agent address (`agent` or
 * `agent@project`) and the Session id; returning `false` reports the request
 * as not handled. Returns a cleanup function.
 */
export function onDesktopOpenSession(handler) {
  if (typeof window === 'undefined') return () => {};
  const listener = (event) => {
    const agentId = event?.detail?.agent;
    const sessionId = event?.detail?.session;
    if (
      typeof agentId !== 'string' ||
      typeof sessionId !== 'string' ||
      !agentId ||
      !sessionId
    )
      return;
    // The Desktop reads a cancelled event as "handled".
    if (handler({ agentId, sessionId }) !== false) event.preventDefault();
  };
  window.addEventListener(OPEN_SESSION_EVENT, listener);
  return () => window.removeEventListener(OPEN_SESSION_EVENT, listener);
}

// -- Application update (capability `restart`) --------------------------------

// `pending`: a newer application version is active while this Desktop still
// runs an older one. `restarting`: the restart handoff is in progress.
// `failed`: the last restart attempt did not complete (the window stays).
function normalizeDesktopUpdate(raw) {
  const snapshot = isPlainObject(raw) ? raw : {};
  return {
    pending: snapshot.pending === true,
    restarting: snapshot.restarting === true,
    failed: snapshot.failed === true,
  };
}

/** Read the Desktop's update state `{pending, restarting, failed}`. */
export async function getDesktopUpdate() {
  return normalizeDesktopUpdate(await callBridge('getDesktopUpdate'));
}

/**
 * Ask the Desktop to restart into the active version. Resolves
 * `{accepted}` once the handoff started: the window closes a few seconds
 * later and the new Desktop reopens at the same server, view and window
 * placement. Rejects with the code `no_update_pending` or
 * `restart_unavailable` (read it with `desktopErrorCode`).
 */
export async function restartDesktop() {
  const result = await callBridge('restartDesktop');
  return { accepted: result?.accepted === true };
}

/**
 * Receive the update state the Desktop pushes whenever it changes, as the
 * same object `getDesktopUpdate()` resolves. Returns a cleanup function.
 */
export function onDesktopUpdate(handler) {
  if (typeof window === 'undefined') return () => {};
  const listener = (event) => {
    if (isPlainObject(event?.detail))
      handler(normalizeDesktopUpdate(event.detail));
  };
  window.addEventListener(UPDATE_PUSH_EVENT, listener);
  return () => window.removeEventListener(UPDATE_PUSH_EVENT, listener);
}

/**
 * Handle the Desktop's requests to restart into a newly activated version
 * after an update. A handled request gives this page a short time to save its
 * edits and call `restartDesktop()` itself before the Desktop restarts on its
 * own; an unhandled one lets the Desktop restart at once.
 *
 * `handler({reason})` receives the Desktop's reason (`update`, or null when
 * it names none); returning `false` reports the request as not handled.
 * Returns a cleanup function.
 */
export function onDesktopRestartRequest(handler) {
  if (typeof window === 'undefined') return () => {};
  const listener = (event) => {
    const reason = text(event?.detail?.reason);
    // The Desktop reads a cancelled event as "handled".
    if (handler({ reason }) !== false) event.preventDefault();
  };
  window.addEventListener(RESTART_REQUEST_EVENT, listener);
  return () => window.removeEventListener(RESTART_REQUEST_EVENT, listener);
}

/**
 * Read the Desktop's global Live voice shortcut:
 * `{supported, enabled, hotkey: {ctrl, alt, shift, win, key}, error_code}`.
 */
export async function getDesktopLiveHotkey() {
  return callBridge('getLiveHotkey');
}

/**
 * Change the Live voice shortcut (`enabled` and/or the key combination); the
 * Desktop saves and registers it and answers with the resulting state.
 */
export async function setDesktopLiveHotkey(changes) {
  return callBridge('setLiveHotkey', changes);
}

// -- Window zoom (capability `zoom`) -------------------------------------------

function normalizeZoom(raw) {
  const levels = Array.isArray(raw?.levels)
    ? raw.levels.filter((level) => Number.isSafeInteger(level) && level > 0)
    : [];
  if (
    !isPlainObject(raw) ||
    levels.length === 0 ||
    !levels.includes(raw.percent) ||
    !levels.includes(raw.default)
  ) {
    throw new Error('The Desktop returned an invalid zoom status');
  }
  return {
    supported: raw.supported !== false,
    percent: raw.percent,
    levels,
    default: raw.default,
  };
}

/**
 * Read the window zoom: `{supported, percent, levels, default}`, where
 * `levels` are the zoom levels in percent, ascending.
 */
export async function getDesktopZoom() {
  return normalizeZoom(await callBridge('getZoom'));
}

/**
 * Set the window zoom to one of its levels (percent); the Desktop saves and
 * applies it and answers with the resulting status.
 */
export async function setDesktopZoom(percent) {
  return normalizeZoom(await callBridge('setZoom', percent));
}

// -- Taskbar badge (capability `taskbarBadge`) ---------------------------------

/**
 * Show `count` unread results on the Desktop's taskbar button; 0 removes the
 * badge. Resolves `{count}`, the count the Desktop shows now.
 */
export async function setDesktopTaskbarBadge(count) {
  return callBridge('setTaskbarBadge', count);
}
