/** Desktop capability detection and pywebview bridge client.

 * The Desktop accessor injects `window.pywebview.api` when the WebUI
 * loads with `?accessor=desktop` or a restricted API for `?quick_chat=1`.
 */

import { isPlainObject } from './values.js';

const BRIDGE_READY_EVENT = 'pywebviewready';
const BRIDGE_READY_TIMEOUT_MS = 5000;
const LIVE_REQUEST_EVENT = 'vbot-desktop-live';
const LIVE_REQUEST_ACTIONS = new Set(['start', 'toggle']);
const LIVE_REQUEST_SOURCES = new Set(['wakeword', 'hotkey']);
const VOICE_PUSH_EVENT = 'vbot-desktop-voice';
const OPEN_SESSION_EVENT = 'vbot-desktop-open-session';
const UPDATE_PUSH_EVENT = 'vbot-desktop-update';
const RESTART_REQUEST_EVENT = 'vbot-desktop-restart';
const DICTATION_PUSH_EVENT = 'vbot-desktop-dictation';
const QUICK_CHAT_PUSH_EVENT = 'vbot-quick-chat';
const COMPUTER_SHARING_PUSH_EVENT = 'vbot-desktop-computer-sharing';
// The Voice UI works only against this Desktop Voice bridge version.
const DESKTOP_VOICE_API_VERSION = 4;
// A Live voice start never waits longer than this for the Desktop capabilities
// that decide whether the page may open the microphone.
const MICROPHONE_ACCESS_TIMEOUT_MS = 3000;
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

const VOICE_STATES = new Set([
  'idle',
  'off',
  'starting',
  'listening',
  'microphone_disconnected',
  'error',
]);
const VOICE_MODES = new Set(['real', 'mock', 'unavailable']);
const ECHO_CANCELLATION_STATES = new Set([
  'off',
  'starting',
  'active',
  'no_reference',
  'unavailable',
]);
const SESSION_BEHAVIORS = new Set(['active', 'new', 'fixed']);
// What a Desktop that does not report `session_behaviors` supports.
const LEGACY_SESSION_BEHAVIORS = Object.freeze(['active', 'new']);
const LIVE_VOICE_MODES = new Set(['start', 'toggle']);
const CALIBRATION_PHASES = new Set(['noise', 'phrases', 'ready']);
const DICTATION_MODES = new Set(['toggle', 'hold']);
const DICTATION_STATES = new Set(['idle', 'recording', 'transcribing']);
// Event kinds a newer Desktop adds still advance the sequence; consumers
// ignore kinds they do not know.
const VOICE_EVENT_KIND_PATTERN = /^[a-z][a-z0-9_]{0,63}$/;
const DESKTOP_ERROR_CODE_PATTERN = /^[a-z][a-z0-9_]*$/;
// The user said no in the Desktop's own dialog: another server's page asked to
// add or remove a server, read the clipboard or install a wake word model.
const DESKTOP_DECLINED = 'declined';

let cachedCapabilities = null;
let cachedBridgeApi = null;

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

/** Return whether the pywebview bridge is reachable. */
function bridgeAvailable() {
  return typeof window !== 'undefined' && Boolean(window.pywebview?.api);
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

/** Call a bridge method by name, returning a Promise of the result. */
function callBridge(method, ...args) {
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

// -- Voice (bridge API v3) ----------------------------------------------------

const text = (value) =>
  typeof value === 'string' && value.trim().length > 0 ? value : null;
const finite = (value) =>
  typeof value === 'number' && Number.isFinite(value) ? value : null;
const sequenceNumber = (value) =>
  Number.isSafeInteger(value) && value >= 0 ? value : null;

function normalizeMicrophone(raw, { withSampleRate = false } = {}) {
  if (!isPlainObject(raw) || !Number.isInteger(raw.index) || !text(raw.name))
    return null;
  const microphone = {
    index: raw.index,
    name: raw.name,
    host_api: typeof raw.host_api === 'string' ? raw.host_api : '',
  };
  if (withSampleRate) microphone.sample_rate = finite(raw.sample_rate);
  return microphone;
}

/**
 * `[behavior, sessionId]` of a Session choice: a fixed Session needs its id,
 * the other behaviors carry none; anything else is no choice.
 */
function sessionChoice(behavior, sessionId) {
  if (!SESSION_BEHAVIORS.has(behavior)) return [null, null];
  if (behavior !== 'fixed') return [behavior, null];
  const id = text(sessionId);
  return id ? [behavior, id] : [null, null];
}

function normalizeAction(raw) {
  if (!isPlainObject(raw)) return null;
  if (raw.type === 'live_voice') {
    return {
      type: 'live_voice',
      mode: LIVE_VOICE_MODES.has(raw.mode) ? raw.mode : 'toggle',
    };
  }
  if (raw.type === 'command') {
    const [behavior, sessionId] = sessionChoice(
      raw.session_behavior,
      raw.session_id,
    );
    return {
      type: 'command',
      agent_id: text(raw.agent_id),
      session_behavior: behavior,
      session_id: sessionId,
    };
  }
  return null;
}

function normalizePhrases(raw) {
  if (!Array.isArray(raw)) return [];
  const seen = new Set();
  const phrases = [];
  for (const entry of raw) {
    const modelId = text(entry?.model_id);
    if (!modelId || seen.has(modelId)) continue;
    seen.add(modelId);
    phrases.push({
      model_id: modelId,
      label: text(entry.label) ?? modelId,
      sensitivity: finite(entry.sensitivity),
      // A phrase without a stored action is a command with the defaults.
      action: normalizeAction(entry.action) ?? {
        type: 'command',
        agent_id: null,
        session_behavior: null,
        session_id: null,
      },
      effective: normalizeAction(entry.effective),
      problem: text(entry.problem),
    });
  }
  return phrases;
}

function normalizeRecording(raw) {
  const commandId = text(raw?.command_id);
  if (!commandId) return null;
  return {
    command_id: commandId,
    model_id: text(raw.model_id),
    agent_id: text(raw.agent_id),
  };
}

function normalizeCommands(raw) {
  if (!Array.isArray(raw)) return [];
  return raw
    .filter((entry) => text(entry?.command_id))
    .map((entry) => ({
      command_id: entry.command_id,
      model_id: text(entry.model_id),
      stage: text(entry.stage),
    }));
}

function normalizeCalibration(raw) {
  const modelId = text(raw?.model_id);
  if (!modelId) return null;
  const count = (value) =>
    Number.isInteger(value) && value >= 0 ? value : null;
  return {
    model_id: modelId,
    phase: CALIBRATION_PHASES.has(raw.phase) ? raw.phase : 'noise',
    score: finite(raw.score) ?? 0,
    peak: finite(raw.peak) ?? 0,
    noise_level: finite(raw.noise_level) ?? 0,
    noise_high: raw.noise_high === true,
    sample_count: count(raw.sample_count) ?? 0,
    required_samples:
      Number.isInteger(raw.required_samples) && raw.required_samples > 0
        ? raw.required_samples
        : null,
    recommended_sensitivity: finite(raw.recommended_sensitivity),
    issue: raw.issue === 'insufficient_separation' ? raw.issue : null,
    sample_state: ['settling', 'ready', 'capturing'].includes(raw.sample_state)
      ? raw.sample_state
      : null,
    noise_seconds_remaining: Math.max(
      0,
      finite(raw.noise_seconds_remaining) ?? 0,
    ),
  };
}

function normalizeLimits(raw) {
  const maxActive = raw?.max_active_phrases;
  let minSensitivity = finite(raw?.min_sensitivity);
  let maxSensitivity = finite(raw?.max_sensitivity);
  if (
    minSensitivity === null ||
    maxSensitivity === null ||
    minSensitivity >= maxSensitivity
  ) {
    minSensitivity = null;
    maxSensitivity = null;
  }
  return {
    max_active_phrases:
      Number.isSafeInteger(maxActive) && maxActive > 0 ? maxActive : null,
    min_sensitivity: minSensitivity,
    max_sensitivity: maxSensitivity,
  };
}

/**
 * Validate one Voice status snapshot from the Desktop.
 *
 * Returns a snapshot with every documented field present (unknown values fall
 * back to safe defaults), or null when the value is not a snapshot at all.
 * Limits the Desktop did not report stay null; the UI then offers no control
 * that depends on them.
 */
function normalizeVoiceStatus(raw) {
  if (!isPlainObject(raw)) return null;
  const sequence = sequenceNumber(raw.sequence);
  if (sequence === null) return null;
  const state = VOICE_STATES.has(raw.state) ? raw.state : 'off';
  const echo = isPlainObject(raw.echo_cancellation)
    ? raw.echo_cancellation
    : {};
  const [sessionBehavior, sessionId] = sessionChoice(
    raw.default_session_behavior,
    raw.default_session_id,
  );
  return {
    enabled: raw.enabled === true,
    mode: VOICE_MODES.has(raw.mode) ? raw.mode : 'real',
    state,
    error_code: text(raw.error_code),
    sequence,
    active_microphone: normalizeMicrophone(raw.active_microphone, {
      withSampleRate: true,
    }),
    echo_cancellation: {
      enabled: echo.enabled !== false,
      state: ECHO_CANCELLATION_STATES.has(echo.state) ? echo.state : 'off',
    },
    default_agent_id: text(raw.default_agent_id),
    default_session_behavior: sessionBehavior ?? 'active',
    default_session_id: sessionId,
    session_behaviors: Array.isArray(raw.session_behaviors)
      ? raw.session_behaviors.filter((behavior) =>
          SESSION_BEHAVIORS.has(behavior),
        )
      : [...LEGACY_SESSION_BEHAVIORS],
    phrases: normalizePhrases(raw.phrases),
    selected_phrases: normalizePhrases(raw.selected_phrases ?? raw.phrases),
    model_download: normalizeModelDownload(raw.model_download),
    recording: normalizeRecording(raw.recording),
    commands: normalizeCommands(raw.commands),
    calibration: normalizeCalibration(raw.calibration),
    limits: normalizeLimits(raw.limits),
  };
}

function normalizeModelDownload(value) {
  if (
    !isPlainObject(value) ||
    typeof value.model_id !== 'string' ||
    !Number.isFinite(value.completed) ||
    !Number.isFinite(value.total) ||
    value.completed < 0 ||
    value.total < 0
  )
    return null;
  return {
    model_id: value.model_id,
    completed: Math.min(value.completed, value.total),
    total: value.total,
  };
}

/** Validate one pushed Voice event; null when it is not an event. */
function normalizeVoiceEvent(raw) {
  if (!isPlainObject(raw)) return null;
  const sequence = sequenceNumber(raw.sequence);
  if (sequence === null || typeof raw.kind !== 'string') return null;
  if (!VOICE_EVENT_KIND_PATTERN.test(raw.kind)) return null;
  return {
    sequence,
    kind: raw.kind,
    model_id: text(raw.model_id),
    command_id: text(raw.command_id),
    agent_id: text(raw.agent_id),
    session_id: text(raw.session_id),
    error_code: text(raw.error_code),
    ...(raw.kind === 'wakeword_completed' || raw.kind === 'wakeword_failed'
      ? {
          message: text(raw.message),
          notification_failed: raw.notification_failed === true,
        }
      : {}),
  };
}

function requireVoiceStatus(raw) {
  const status = normalizeVoiceStatus(raw);
  if (!status) throw new Error('The Desktop returned an invalid Voice status');
  return status;
}

/** Read the current Voice status snapshot. */
export async function getVoiceStatus() {
  return requireVoiceStatus(await callBridge('getVoiceStatus'));
}

/**
 * Enable or disable Voice listening. Resolves `{enabled, error_code}`: the
 * setting the Desktop kept and, when it refused, the reason.
 */
export async function setVoiceEnabled(enabled) {
  const result = await callBridge('setVoiceEnabled', Boolean(enabled));
  return {
    enabled:
      typeof result?.enabled === 'boolean' ? result.enabled : Boolean(enabled),
    error_code: text(result?.error_code),
  };
}

/**
 * Apply a partial Voice configuration change and resolve the resulting status
 * snapshot. `model_sensitivities` and `phrase_actions` merge per phrase; a
 * `null` phrase action restores the default command.
 */
export async function updateVoiceConfig(changes) {
  return requireVoiceStatus(await callBridge('updateVoiceConfig', changes));
}

/** Enumerate Desktop-local microphone devices and compatibility. */
export async function listMicrophones() {
  const devices = await callBridge('listMicrophones');
  return Array.isArray(devices) ? devices : [];
}

// -- Microphone (capability `microphone`) -------------------------------------

function normalizeMicrophoneSettings(raw) {
  if (!isPlainObject(raw))
    throw new Error('The Desktop returned invalid microphone settings');
  return {
    device: normalizeMicrophone(raw.device),
    echo_cancellation: raw.echo_cancellation !== false,
  };
}

/**
 * Read the microphone settings Desktop Voice and Desktop dictation share:
 * `{device, echo_cancellation}`. `device` is the stored
 * `{index, name, host_api}` choice, or null for the system default.
 */
export async function getDesktopMicrophone() {
  return normalizeMicrophoneSettings(await callBridge('getMicrophone'));
}

/**
 * Change the shared microphone settings (`device` and/or
 * `echo_cancellation`) and resolve the resulting settings. Rejects with the
 * code `microphone_config_invalid` for a malformed change.
 */
export async function setDesktopMicrophone(changes) {
  return normalizeMicrophoneSettings(
    await callBridge('setMicrophone', changes),
  );
}

// -- Audio ducking (capability `audioDucking`) --------------------------------

// The share of their volume other apps keep while a recording runs.
export const AUDIO_DUCKING_LEVEL_MIN = 0.1;
export const AUDIO_DUCKING_LEVEL_MAX = 0.5;
export const AUDIO_DUCKING_LEVEL_DEFAULT = 0.25;

function normalizeAudioDucking(raw) {
  if (!isPlainObject(raw))
    throw new Error('The Desktop returned invalid audio ducking settings');
  const level = Number(raw.level);
  return {
    supported: raw.supported === true,
    enabled: raw.enabled !== false,
    level:
      Number.isFinite(level) &&
      level >= AUDIO_DUCKING_LEVEL_MIN &&
      level <= AUDIO_DUCKING_LEVEL_MAX
        ? level
        : AUDIO_DUCKING_LEVEL_DEFAULT,
  };
}

/**
 * Read whether Desktop recordings lower other apps: `{supported, enabled,
 * level}`, `level` being the share of their volume (0.1 to 0.5) other apps
 * keep while a Voice command, a Desktop dictation or this page records.
 */
export async function getDesktopAudioDucking() {
  return normalizeAudioDucking(await callBridge('getAudioDucking'));
}

/**
 * Change audio ducking (`enabled` and/or `level`) and resolve the resulting
 * settings. Rejects with the code `audio_ducking_config_invalid` for a
 * malformed change.
 */
export async function setDesktopAudioDucking(changes) {
  return normalizeAudioDucking(await callBridge('setAudioDucking', changes));
}

/**
 * Tell the Desktop whether this page records from the microphone, so other
 * apps play quieter meanwhile. The Desktop ends the page's hold itself when
 * another document loads.
 */
export async function setDesktopPageRecording(recording) {
  await callBridge('setPageRecording', recording === true);
}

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

/**
 * Enumerate curated and imported Desktop-local wakeword models. Each
 * descriptor carries `overlaps`: ids of models that can fire on the same words.
 */
export async function listWakewordModels() {
  const models = await callBridge('listWakewordModels');
  if (!Array.isArray(models)) return [];
  return models
    .filter((model) => text(model?.id))
    .map((model) => ({
      ...model,
      label: text(model.label) ?? model.id,
      overlaps: Array.isArray(model.overlaps)
        ? model.overlaps.filter((id) => typeof id === 'string')
        : [],
    }));
}

/** Download a pinned catalog model if needed and select it on this Desktop. */
export async function addWakewordModel(modelId) {
  return callBridge('addWakewordModel', modelId);
}

export async function cancelWakewordModelDownload() {
  return callBridge('cancelWakewordModelDownload');
}

/** Validate and install one user-selected TFLite wakeword model. */
// The page of a server other than the installation's own asks the user first
// (`declined`).
export async function importWakewordModel(filename, contentBase64) {
  return callBridge('importWakewordModel', filename, contentBase64);
}

/** Permanently remove one inactive imported wakeword model. */
export async function deleteWakewordModel(modelId) {
  return callBridge('deleteWakewordModel', modelId);
}

/** Restart Voice listening after an actionable error. */
export async function retryVoice() {
  return callBridge('retryVoice');
}

/** Stop the active command recording and send what was captured so far. */
export async function stopVoiceRecording() {
  return callBridge('stopVoiceRecording');
}

/**
 * Calibrate one active phrase: commands pause while the Desktop measures room
 * noise and repetitions. Resolves the resulting status snapshot.
 */
export async function startVoiceCalibration(modelId) {
  return requireVoiceStatus(await callBridge('startVoiceCalibration', modelId));
}

/** Discard the measurements and restart calibration from room noise. */
export async function restartVoiceCalibration() {
  return requireVoiceStatus(await callBridge('restartVoiceCalibration'));
}

/** Leave calibration without changing any sensitivity. */
export async function stopVoiceCalibration() {
  return requireVoiceStatus(await callBridge('stopVoiceCalibration'));
}

/**
 * Receive the Voice status snapshots and events the Desktop pushes.
 *
 * `handler` gets `{type: 'status', status}` or `{type: 'event', event}` with
 * validated values; anything else is dropped. Returns a cleanup function.
 */
export function onDesktopVoicePush(handler) {
  if (typeof window === 'undefined') return () => {};
  const listener = (domEvent) => {
    const detail = domEvent?.detail;
    if (detail?.type === 'status') {
      const status = normalizeVoiceStatus(detail.status);
      if (status) handler({ type: 'status', status });
    } else if (detail?.type === 'event') {
      const event = normalizeVoiceEvent(detail.event);
      if (event) handler({ type: 'event', event });
    }
  };
  window.addEventListener(VOICE_PUSH_EVENT, listener);
  return () => window.removeEventListener(VOICE_PUSH_EVENT, listener);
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
