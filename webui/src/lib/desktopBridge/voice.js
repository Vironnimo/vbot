import { isPlainObject } from '../values.js';
import { callBridge, sequenceNumber, text } from './client.js';

const VOICE_PUSH_EVENT = 'vbot-desktop-voice';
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
// Event kinds a newer Desktop adds still advance the sequence; consumers
// ignore kinds they do not know.
const VOICE_EVENT_KIND_PATTERN = /^[a-z][a-z0-9_]{0,63}$/;

const finite = (value) =>
  typeof value === 'number' && Number.isFinite(value) ? value : null;

// -- Voice (bridge API v4) ----------------------------------------------------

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
