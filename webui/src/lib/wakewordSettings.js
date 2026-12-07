/**
 * Pure helpers for the Desktop Voice configuration shown in Settings → Voice.
 *
 * The Desktop status snapshot is authoritative. The panel edits a config
 * draft projected from it (`voiceConfigFromStatus`), sends only what differs
 * from the last snapshot (`buildVoiceConfigChanges`), and carries unsaved edits
 * across newer snapshots (`rebaseVoiceConfig`).
 *
 * Config shape: `{active_model_ids, model_sensitivities, default_agent_id,
 * default_session_behavior, default_session_id, phrase_actions}`.
 * `phrase_actions` maps a model id to `{type: 'command', agent_id,
 * session_behavior, session_id}` (null fields use the defaults) or
 * `{type: 'live_voice', mode: 'start' | 'toggle'}`; a missing entry is a
 * command with the defaults. A Session behavior and its Session id are one
 * choice: only `fixed` carries an id, and it always does.
 */

// The server accepts at most this many Live voice wake phrases of at most
// this many characters (`live.start` `wake_phrases`).
const LIVE_WAKE_PHRASES_MAX = 8;
const LIVE_WAKE_PHRASE_MAX_CHARS = 60;
// Characters the server rejects in a wake phrase: control and format
// characters, lone surrogates, line and paragraph separators.
const WAKE_PHRASE_REJECTED = /[\p{Cc}\p{Cf}\p{Cs}\p{Zl}\p{Zp}]+/gu;

export const ACTION_CHOICE_COMMAND = 'command';
export const ACTION_CHOICE_LIVE_TOGGLE = 'live_voice:toggle';
export const ACTION_CHOICE_LIVE_START = 'live_voice:start';

const SESSION_BEHAVIORS = new Set(['active', 'new', 'fixed']);

const defaultCommand = () => ({
  type: 'command',
  agent_id: null,
  session_behavior: null,
  session_id: null,
});

/** `[behavior, sessionId]`; a fixed behavior without an id is no choice. */
function sessionChoice(behavior, sessionId) {
  if (!SESSION_BEHAVIORS.has(behavior)) return [null, null];
  if (behavior !== 'fixed') return [behavior, null];
  return sessionId ? [behavior, sessionId] : [null, null];
}

/** The action in canonical form; anything unknown is the default command. */
function canonicalAction(action) {
  if (action?.type === 'live_voice') {
    return {
      type: 'live_voice',
      mode: action.mode === 'start' ? 'start' : 'toggle',
    };
  }
  if (action?.type === 'command') {
    const [behavior, sessionId] = sessionChoice(
      action.session_behavior,
      action.session_id,
    );
    return {
      type: 'command',
      agent_id: action.agent_id || null,
      session_behavior: behavior,
      session_id: sessionId,
    };
  }
  return defaultCommand();
}

/** True when both actions do the same thing (missing means default command). */
function sameVoiceAction(left, right) {
  const a = canonicalAction(left);
  const b = canonicalAction(right);
  if (a.type !== b.type) return false;
  if (a.type === 'live_voice') return a.mode === b.mode;
  return (
    a.agent_id === b.agent_id &&
    a.session_behavior === b.session_behavior &&
    a.session_id === b.session_id
  );
}

/** The config's default Session choice as `[behavior, sessionId]`. */
function defaultSession(config) {
  const [behavior, sessionId] = sessionChoice(
    config?.default_session_behavior,
    config?.default_session_id,
  );
  return behavior ? [behavior, sessionId] : ['active', null];
}

const sameDefaultSession = (left, right) =>
  sameList(defaultSession(left), defaultSession(right));

const sameList = (left, right) =>
  left.length === right.length &&
  left.every((value, index) => value === right[index]);

/** Project the editable Voice configuration out of a status snapshot. */
export function voiceConfigFromStatus(status) {
  const phrases = Array.isArray(status?.phrases) ? status.phrases : [];
  const sensitivities = {};
  const actions = {};
  for (const phrase of status?.selected_phrases ?? phrases) {
    if (Number.isFinite(phrase.sensitivity))
      sensitivities[phrase.model_id] = phrase.sensitivity;
    actions[phrase.model_id] = canonicalAction(phrase.action);
  }
  const [sessionBehavior, sessionId] = defaultSession(status);
  return {
    active_model_ids: phrases.map((phrase) => phrase.model_id),
    selected_model_ids: (status?.selected_phrases ?? phrases).map(
      (phrase) => phrase.model_id,
    ),
    model_sensitivities: sensitivities,
    default_agent_id: status?.default_agent_id ?? null,
    default_session_behavior: sessionBehavior,
    default_session_id: sessionId,
    phrase_actions: actions,
  };
}

/** An isolated copy of a config, for snapshots and submitted drafts. */
export function cloneVoiceConfig(config) {
  return {
    ...config,
    active_model_ids: [...config.active_model_ids],
    selected_model_ids: [
      ...(config.selected_model_ids ?? config.active_model_ids),
    ],
    model_sensitivities: { ...config.model_sensitivities },
    phrase_actions: Object.fromEntries(
      Object.entries(config.phrase_actions).map(([modelId, action]) => [
        modelId,
        canonicalAction(action),
      ]),
    ),
  };
}

function rebaseEntries(draft, previous, next, same, clone) {
  const result = {};
  const keys = new Set([
    ...Object.keys(draft),
    ...Object.keys(previous),
    ...Object.keys(next),
  ]);
  for (const key of keys) {
    const edited = !same(draft[key], previous[key]);
    const value = edited ? draft[key] : next[key];
    if (value !== undefined) result[key] = clone(value);
  }
  return result;
}

/**
 * Carry the draft's unsaved edits onto a newer configuration.
 *
 * A value the user has not changed since `previous` (the configuration the
 * draft was last based on) takes the value from `next`; an edited value
 * stays. Per-phrase sensitivities and actions rebase entry by entry.
 */
export function rebaseVoiceConfig(draft, previous, next) {
  const pick = (key, same) =>
    same(draft[key], previous[key]) ? next[key] : draft[key];
  const identical = (left, right) => left === right;
  // Behavior and Session id rebase together: they are one choice.
  const [sessionBehavior, sessionId] = defaultSession(
    sameDefaultSession(draft, previous) ? next : draft,
  );
  return cloneVoiceConfig({
    active_model_ids: pick('active_model_ids', sameList),
    selected_model_ids: sameList(
      draft.selected_model_ids ?? draft.active_model_ids,
      previous.selected_model_ids ?? previous.active_model_ids,
    )
      ? (next.selected_model_ids ?? next.active_model_ids)
      : (draft.selected_model_ids ?? draft.active_model_ids),
    model_sensitivities: rebaseEntries(
      draft.model_sensitivities,
      previous.model_sensitivities,
      next.model_sensitivities,
      identical,
      (value) => value,
    ),
    default_agent_id: pick('default_agent_id', identical),
    default_session_behavior: sessionBehavior,
    default_session_id: sessionId,
    phrase_actions: rebaseEntries(
      draft.phrase_actions,
      previous.phrase_actions,
      next.phrase_actions,
      sameVoiceAction,
      canonicalAction,
    ),
  });
}

function actionChange(action) {
  const canonical = canonicalAction(action);
  if (canonical.type === 'live_voice') return canonical;
  // The default command has no stored entry.
  if (!canonical.agent_id && !canonical.session_behavior) return null;
  const change = { type: 'command' };
  if (canonical.agent_id) change.agent_id = canonical.agent_id;
  if (canonical.session_behavior)
    change.session_behavior = canonical.session_behavior;
  if (canonical.session_id) change.session_id = canonical.session_id;
  return change;
}

/**
 * Build the `updateVoiceConfig` changes that turn `baseline` into `draft`;
 * an empty object when nothing differs. Sensitivities and phrase actions are
 * sent only for the phrases that changed.
 */
export function buildVoiceConfigChanges(draft, baseline) {
  const changes = {};
  if (
    !sameList(
      draft.selected_model_ids ?? draft.active_model_ids,
      baseline.selected_model_ids ?? baseline.active_model_ids,
    )
  )
    changes.selected_model_ids = [
      ...(draft.selected_model_ids ?? draft.active_model_ids),
    ];
  if (!sameList(draft.active_model_ids, baseline.active_model_ids))
    changes.active_model_ids = [...draft.active_model_ids];

  const sensitivities = {};
  for (const [modelId, value] of Object.entries(draft.model_sensitivities)) {
    if (
      Number.isFinite(value) &&
      value !== baseline.model_sensitivities[modelId]
    )
      sensitivities[modelId] = value;
  }
  if (Object.keys(sensitivities).length > 0)
    changes.model_sensitivities = sensitivities;

  if (draft.default_agent_id !== baseline.default_agent_id)
    changes.default_agent_id = draft.default_agent_id;
  if (!sameDefaultSession(draft, baseline)) {
    const [behavior, sessionId] = defaultSession(draft);
    changes.default_session_behavior = behavior;
    // Only a Desktop with fixed Sessions knows the id key; leaving a fixed
    // Session for another behavior drops its id there by itself.
    if (behavior === 'fixed') changes.default_session_id = sessionId;
  }

  const actions = {};
  for (const [modelId, action] of Object.entries(draft.phrase_actions)) {
    if (!sameVoiceAction(action, baseline.phrase_actions[modelId]))
      actions[modelId] = actionChange(action);
  }
  if (Object.keys(actions).length > 0) changes.phrase_actions = actions;
  return changes;
}

/** What a detection of one phrase does, with command defaults resolved. */
function effectiveVoiceAction(config, modelId) {
  const action = canonicalAction(config.phrase_actions[modelId]);
  if (action.type === 'live_voice') return action;
  const [sessionBehavior, sessionId] = action.session_behavior
    ? [action.session_behavior, action.session_id]
    : defaultSession(config);
  return {
    type: 'command',
    agent_id: action.agent_id ?? config.default_agent_id,
    session_behavior: sessionBehavior,
    session_id: sessionId,
  };
}

/**
 * Active phrases that can fire on each other's words (`overlaps` from the
 * model catalog) while doing different things: a detection may then run the
 * wrong action. Returns a Map from model id to the conflicting model ids.
 */
export function overlappingPhraseConflicts(config, models) {
  const active = new Set(config.active_model_ids);
  const overlaps = new Map(
    models.map((model) => [model.id, new Set(model.overlaps ?? [])]),
  );
  const conflicts = new Map();
  const add = (modelId, otherId) => {
    if (!conflicts.has(modelId)) conflicts.set(modelId, []);
    const list = conflicts.get(modelId);
    if (!list.includes(otherId)) list.push(otherId);
  };
  const ids = [...active];
  for (const [index, left] of ids.entries()) {
    for (const right of ids.slice(index + 1)) {
      const overlap =
        overlaps.get(left)?.has(right) || overlaps.get(right)?.has(left);
      if (!overlap) continue;
      if (
        sameVoiceAction(
          effectiveVoiceAction(config, left),
          effectiveVoiceAction(config, right),
        )
      )
        continue;
      add(left, right);
      add(right, left);
    }
  }
  return conflicts;
}

/** The action select value of one phrase action. */
export function voiceActionChoice(action) {
  const canonical = canonicalAction(action);
  if (canonical.type !== 'live_voice') return ACTION_CHOICE_COMMAND;
  return canonical.mode === 'start'
    ? ACTION_CHOICE_LIVE_START
    : ACTION_CHOICE_LIVE_TOGGLE;
}

/** The phrase action an action select value stands for. */
export function voiceActionForChoice(choice, previous) {
  if (choice === ACTION_CHOICE_LIVE_START)
    return { type: 'live_voice', mode: 'start' };
  if (choice === ACTION_CHOICE_LIVE_TOGGLE)
    return { type: 'live_voice', mode: 'toggle' };
  const current = canonicalAction(previous);
  return current.type === 'command' ? current : defaultCommand();
}

function cleanWakePhrase(label) {
  if (typeof label !== 'string') return '';
  const cleaned = label
    .replace(WAKE_PHRASE_REJECTED, ' ')
    .replace(/\s+/g, ' ')
    .trim();
  return Array.from(cleaned)
    .slice(0, LIVE_WAKE_PHRASE_MAX_CHARS)
    .join('')
    .trim();
}

/**
 * The wake phrases a Live voice call should know about: the labels of the
 * active phrases that send a command to an Agent, whenever Desktop Voice is
 * enabled. The listener state and phrase problems do not matter: a phrase
 * that is not heard right now can be heard again later in the same call.
 * Empty when Voice is off.
 */
export function liveWakePhrases(status) {
  if (status?.enabled !== true) return [];
  const phrases = [];
  const seen = new Set();
  for (const phrase of status.phrases ?? []) {
    if (phrase?.effective?.type !== 'command') continue;
    const label = cleanWakePhrase(phrase.label);
    const key = label.toLowerCase();
    if (!label || seen.has(key)) continue;
    seen.add(key);
    phrases.push(label);
    if (phrases.length === LIVE_WAKE_PHRASES_MAX) break;
  }
  return phrases;
}
