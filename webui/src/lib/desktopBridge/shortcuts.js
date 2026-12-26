import { isPlainObject } from '../values.js';
import {
  BRIDGE_READY_EVENT,
  callBridge,
  getDesktopCapabilities,
  sequenceNumber,
  text,
} from './client.js';

const DICTATION_PUSH_EVENT = 'vbot-desktop-dictation';
const QUICK_CHAT_PUSH_EVENT = 'vbot-quick-chat';
const DICTATION_MODES = new Set(['toggle', 'hold']);
const DICTATION_STATES = new Set(['idle', 'recording', 'transcribing']);

function normalizeShortcut(raw) {
  if (!isPlainObject(raw)) return null;
  return {
    ctrl: raw.ctrl === true,
    alt: raw.alt === true,
    shift: raw.shift === true,
    win: raw.win === true,
    key: text(raw.key),
  };
}

// -- Desktop Quick Chat (capability `quickChat`) -----------------------------

function hasQuickChatTarget(raw) {
  return (
    isPlainObject(raw) &&
    ['ephemeral', 'new', 'fixed'].includes(raw.mode) &&
    typeof raw.agent === 'string' &&
    typeof raw.session === 'string'
  );
}

function normalizeQuickChat(raw) {
  if (!hasQuickChatTarget(raw) || !text(raw.key)) {
    throw new Error('The Desktop returned invalid Quick Chat settings');
  }
  return {
    supported: raw.supported === true,
    enabled: raw.enabled === true,
    hover: raw.hover === true,
    hotkey: normalizeShortcut(raw),
    agent: raw.agent,
    mode: raw.mode,
    session: raw.session,
    error_code: text(raw.error_code),
  };
}

export async function getDesktopQuickChat() {
  return normalizeQuickChat(await callBridge('getQuickChat'));
}

export async function setDesktopQuickChat(changes) {
  return normalizeQuickChat(await callBridge('setQuickChat', changes));
}

export async function renameDesktopQuickChatAgent(rename) {
  const args = [rename.fromAgent, rename.toAgent];
  const retained = rename.retainedSessions;
  if (retained.length) {
    if ((await getDesktopCapabilities()).quickChatRenameGuard) {
      args.push(retained);
    } else {
      // Older Desktops only accept the two Agent ids.
      const profile = await getDesktopQuickChat();
      if (!rename.moves(profile.agent, profile.session)) return null;
    }
  }
  const status = await callBridge('renameQuickChatAgent', ...args);
  return status === null ? null : normalizeQuickChat(status);
}

// The popup has a restricted bridge. Subscribe before the initial read so a
// newer push can establish the state even while that read is still pending.
export function onQuickChatState(handler) {
  if (typeof window === 'undefined') return () => {};
  let version = -1;
  let reading = false;
  let disposed = false;
  let retry;
  const available = () =>
    typeof window.pywebview?.api?.quickChatReady === 'function';
  function receive(state) {
    if (
      disposed ||
      !available() ||
      !hasQuickChatTarget(state) ||
      !text(state.agent) ||
      (state.mode === 'fixed' && !text(state.session)) ||
      sequenceNumber(state.version) === null ||
      state.version <= version ||
      typeof state.visible !== 'boolean' ||
      typeof state.pinned !== 'boolean' ||
      (state.error != null &&
        !['string', 'boolean'].includes(typeof state.error)) ||
      !Array.isArray(state.captures) ||
      !state.captures.every(text) ||
      new Set(state.captures).size !== state.captures.length
    )
      return;
    version = state.version;
    clearTimeout(retry);
    handler(state);
  }
  const push = (event) => receive(event.detail);
  async function ready() {
    if (disposed || reading || version >= 0) return;
    clearTimeout(retry);
    if (available()) {
      reading = true;
      let state;
      try {
        state = await callBridge('quickChatReady');
      } catch {
        // The bridge can be injected before the popup is ready. Retry below.
      }
      reading = false;
      receive(state);
    }
    if (!disposed && version < 0) retry = setTimeout(ready, 1000);
  }
  window.addEventListener(BRIDGE_READY_EVENT, ready);
  window.addEventListener(QUICK_CHAT_PUSH_EVENT, push);
  void ready();
  return () => {
    disposed = true;
    clearTimeout(retry);
    window.removeEventListener(BRIDGE_READY_EVENT, ready);
    window.removeEventListener(QUICK_CHAT_PUSH_EVENT, push);
  };
}

export async function setQuickChatPinned(pinned) {
  const result = await callBridge('quickChatPin', pinned);
  if (typeof result !== 'boolean')
    throw new Error('Invalid Quick Chat pin state');
  return result;
}

export async function openQuickChatSession(agent, session) {
  return (await callBridge('quickChatOpen', agent, session)) === true;
}

export async function approveQuickChatCaptures(ids) {
  return callBridge('quickChatApprove', ids);
}

export async function getQuickChatCapture(id) {
  if (typeof window.pywebview?.api?.quickChatCapture === 'function')
    return callBridge('quickChatCapture', id);
  // Older Desktops supply just the PNG.
  return { base64: await callBridge('quickChatImage', id) };
}

export async function acknowledgeQuickChatCaptures(ids) {
  return callBridge('quickChatSent', ids);
}

// -- Desktop dictation (capability `dictation`) -------------------------------

function normalizeDictationFailure(raw) {
  if (!isPlainObject(raw) || !text(raw.code)) return null;
  return { code: raw.code, at: text(raw.at) };
}

function normalizeDictation(raw) {
  if (!isPlainObject(raw))
    throw new Error('The Desktop returned an invalid dictation status');
  return {
    supported: raw.supported !== false,
    enabled: raw.enabled === true,
    hotkey: normalizeShortcut(raw.hotkey),
    mode: DICTATION_MODES.has(raw.mode) ? raw.mode : 'toggle',
    error_code: text(raw.error_code),
    state: DICTATION_STATES.has(raw.state) ? raw.state : 'idle',
    last_failure: normalizeDictationFailure(raw.last_failure),
  };
}

/**
 * Read Desktop dictation: `{supported, enabled, hotkey, mode, error_code,
 * state, last_failure}`. `hotkey` is `{ctrl, alt, shift, win, key}`, `mode`
 * `toggle` or `hold`, `state` `idle`, `recording` or `transcribing`, and
 * `last_failure` `{code, at}` (ISO time, or null) for the last dictation that
 * did not end with typed text.
 */
export async function getDesktopDictation() {
  return normalizeDictation(await callBridge('getDictation'));
}

/**
 * Change Desktop dictation (`enabled`, `mode` and/or the key combination
 * `ctrl`, `alt`, `shift`, `win`, `key`); the Desktop saves and registers it
 * and resolves the resulting status. A combination it cannot use comes back
 * as `error_code`.
 */
export async function setDesktopDictation(changes) {
  return normalizeDictation(await callBridge('setDictation', changes));
}

/**
 * Receive whether a Desktop dictation records from the microphone right now:
 * `handler({recording})` runs for every valid push. Returns a cleanup
 * function.
 */
export function onDesktopDictationRecording(handler) {
  if (typeof window === 'undefined') return () => {};
  const listener = (event) => {
    const recording = event?.detail?.recording;
    if (typeof recording === 'boolean') handler({ recording });
  };
  window.addEventListener(DICTATION_PUSH_EVENT, listener);
  return () => window.removeEventListener(DICTATION_PUSH_EVENT, listener);
}
