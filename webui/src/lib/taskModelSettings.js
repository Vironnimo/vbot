import { activeLocaleTag, t } from './i18n.js';
import { sameSettingsSections } from './settingsSave.js';

const TASK_SPEECH_TO_TEXT = 'speech_to_text';
const TASK_TEXT_TO_SPEECH = 'text_to_speech';
const TASK_IMAGE_UNDERSTANDING = 'image_understanding';
const TASK_IMAGE_GENERATION = 'image_generation';
const TASK_VIDEO_GENERATION = 'video_generation';
const TASK_MUSIC_GENERATION = 'music_generation';
const TASK_TEXT_EMBEDDING = 'text_embedding';
const TASK_LIVE_VOICE = 'live_voice';

export const JSON_OPTION_TYPE = 'json';

// What a text field's `server_path` hint says it holds: a path on the vBot
// server, which the Settings UI completes and browses there.
const SERVER_PATH_KINDS = new Set(['directory', 'file', 'any']);

// Compare the decimal digits sent over JSON, ignoring formatting such as
// trailing zeros and exponent notation. A finite result can still be rounded
// to a different integer, a shorter fraction or zero.
function decimalKey(text) {
  const [mantissa, exponent = '0'] = text.split(/[eE]/);
  const [whole, fraction = ''] = mantissa.replace(/^[+-]/, '').split('.');
  const digits = (whole + fraction).replace(/^0+/, '');
  if (!digits) return '0';
  const point = Number(exponent) + digits.length - fraction.length;
  let end = digits.length;
  while (digits[end - 1] === '0') end--;
  return `${digits.slice(0, end)}e${point}`;
}

function exactOptionNumber(value, source) {
  if (!Number.isFinite(value)) return false;
  const encoded = String(value);
  // Outside the safe integer range require the original integer token.
  if (Math.abs(value) > Number.MAX_SAFE_INTEGER)
    return /^-?\d+$/.test(source) && encoded === source;
  // Older JSON.parse implementations lack the reviver's source token.
  return (
    source === undefined ||
    source === encoded ||
    decimalKey(source) === decimalKey(encoded)
  );
}

export function parseNumberFieldValue(text, badInput) {
  // An unfinished number (for example "1e") can have an empty DOM value.
  if (badInput)
    return {
      value: undefined,
      error: t('settings.specializedModels.numberSyntax'),
    };
  if (text === '') return { value: undefined, error: '' };
  const value = Number(text);
  return exactOptionNumber(value, text)
    ? { value, error: '' }
    : {
        value: undefined,
        error: t('settings.specializedModels.numberInvalid'),
      };
}

// Empty input removes an option. An error keeps the typed text out of the
// binding and withdraws any pending edit to that field.
export function parseJsonFieldValue(text) {
  if (typeof text !== 'string' || text.trim().length === 0) {
    return { value: undefined, error: '' };
  }
  try {
    const parsed = JSON.parse(text, (_key, value, context) => {
      if (
        typeof value === 'number' &&
        !exactOptionNumber(value, context?.source)
      )
        throw new Error(t('settings.specializedModels.numberInvalid'));
      return value;
    });
    return { value: parsed, error: '' };
  } catch (error) {
    const message = error instanceof Error ? error.message : String(error);
    return { value: undefined, error: message };
  }
}

// Render a stored JSON value (object/array/primitive) for display in a
// textarea. ``undefined``/``null`` and an empty object or array fall back to
// an empty string, so the control starts blank and shows its placeholder;
// non-JSON values are stringified verbatim.
export function stringifyJsonFieldValue(value) {
  if (value === undefined || value === null || isEmptyStructure(value)) {
    return '';
  }
  if (typeof value === 'string') {
    return value;
  }
  try {
    return JSON.stringify(value, null, 2);
  } catch {
    return String(value);
  }
}

// Presentation of each task row. `title` names the task: the accessible name
// of its target picker and, while task labels are shown, the row label.
// `label` replaces it as the visible row label where the section heading
// already names the task. `description` is an optional one-line hint shown
// under the label; `help` is the full explanation behind the row's "?".
const SPEECH_TASK_ROWS = Object.freeze([
  {
    taskType: TASK_SPEECH_TO_TEXT,
    title: () => t('settings.specializedModels.speechToText'),
    help: () => t('settings.specializedModels.speechToTextHelp'),
  },
  {
    taskType: TASK_TEXT_TO_SPEECH,
    title: () => t('settings.specializedModels.textToSpeech'),
    help: () => t('settings.specializedModels.textToSpeechHelp'),
  },
]);

const LIVE_VOICE_TASK_ROWS = Object.freeze([
  {
    taskType: TASK_LIVE_VOICE,
    title: () => t('settings.specializedModels.liveVoice'),
    label: () => t('settings.specializedModels.liveVoiceModel'),
    description: () => t('settings.specializedModels.liveVoiceDescription'),
    help: () => t('settings.specializedModels.liveVoiceHelp'),
  },
]);

const IMAGE_TASK_ROWS = Object.freeze([
  {
    taskType: TASK_IMAGE_UNDERSTANDING,
    title: () => t('settings.specializedModels.imageUnderstanding'),
    description: () =>
      t('settings.specializedModels.imageUnderstandingDescription'),
    help: () => t('settings.specializedModels.imageUnderstandingHelp'),
  },
  {
    taskType: TASK_IMAGE_GENERATION,
    title: () => t('settings.specializedModels.imageGeneration'),
    help: () => t('settings.specializedModels.imageGenerationHelp'),
  },
]);

const TEXT_EMBEDDING_TASK_ROWS = Object.freeze([
  {
    taskType: TASK_TEXT_EMBEDDING,
    title: () => t('settings.specializedModels.embeddingModel'),
    help: () => t('settings.specializedModels.embeddingModelHelp'),
  },
]);

const GENERATED_MEDIA_TASK_ROWS = Object.freeze([
  {
    taskType: TASK_VIDEO_GENERATION,
    title: () => t('settings.specializedModels.videoGeneration'),
    help: () => t('settings.specializedModels.videoGenerationHelp'),
  },
  {
    taskType: TASK_MUSIC_GENERATION,
    title: () => t('settings.specializedModels.musicGeneration'),
    help: () => t('settings.specializedModels.musicGenerationHelp'),
  },
]);

export const TASK_MODEL_ROWS = Object.freeze([
  ...SPEECH_TASK_ROWS,
  ...LIVE_VOICE_TASK_ROWS,
  ...IMAGE_TASK_ROWS,
  ...GENERATED_MEDIA_TASK_ROWS,
  ...TEXT_EMBEDDING_TASK_ROWS,
  {
    taskType: 'decision',
    title: () => t('settings.specializedModels.decision'),
    help: () => t('settings.specializedModels.decisionHelp'),
  },
]);

export function normalizeTaskModelSettings(settings) {
  const source = settings?.model_tasks ?? settings ?? {};
  if (!source || typeof source !== 'object' || Array.isArray(source)) {
    return {};
  }

  const normalized = {};
  for (const row of TASK_MODEL_ROWS) {
    const binding = source[row.taskType];
    normalized[row.taskType] = normalizeBinding(binding);
  }
  return normalized;
}

// `facts` are the task type's selection facts for one target (for
// `text_embedding`: local, multilingual, recommended_rank, note,
// input_price_per_million; `decision`: question types, limits, input price).
// `metadata` describes
// the target itself (a local target: license, download_bytes, ...).
export function normalizeTargets(result) {
  return result.targets
    .map((target) => ({
      id: textOrEmpty(target?.id),
      label: textOrFallback(target?.label, target?.id),
      usable: target?.usable !== false,
      kind: textOrFallback(target?.kind, 'provider'),
      providerId: textOrEmpty(target?.provider_id),
      facts: plainCopy(target?.facts),
      metadata: plainCopy(target?.metadata),
    }))
    .filter((target) => target.id.length > 0);
}

// Task Model ids accept an optional Provider prefix on the Connection.
// Only that prefix is redundant. A trailing Account is part of the key.
function targetKey(id) {
  const separator = id.indexOf('::');
  const slash = id.indexOf('/');
  if (slash < 1 || separator <= slash || id.startsWith('local/')) return id;
  const prefix = id.slice(0, slash) + ':';
  const connection = separator + 2;
  return id.startsWith(prefix, connection)
    ? id.slice(0, connection) + id.slice(connection + prefix.length)
    : id;
}

// Give every picker and fallback row one descriptor per route. Use the
// draft's spelling as its value, keeping the catalog id for favorites.
export function targetsForBinding(targets, binding) {
  const saved = new Map(
    [binding, ...(binding.fallbacks ?? [])].map(({ target }) => [
      targetKey(target),
      target,
    ]),
  );
  const choices = new Map();
  for (const target of targets) {
    const key = targetKey(target.id);
    const id = saved.get(key);
    choices.set(
      key,
      id && id !== target.id ? { ...target, id, catalogId: target.id } : target,
    );
  }
  return [...choices.values()];
}

// Only the selected Decision target's published facts, without inferred
// limits, prices, or a recommendation among Models.
export function describeDecisionModel(target) {
  const facts = target?.facts ?? {};
  const parts = [];
  const types = Array.isArray(facts.question_types) ? facts.question_types : [];
  const typeLabels = [];
  if (types.includes('yes_no'))
    typeLabels.push(t('settings.specializedModels.decisionYesNo'));
  if (types.includes('choice'))
    typeLabels.push(t('settings.specializedModels.decisionChoice'));
  if (types.includes('score'))
    typeLabels.push(t('settings.specializedModels.decisionScore'));
  if (typeLabels.length) parts.push(typeLabels.join(', '));

  const number = new Intl.NumberFormat(activeLocaleTag());
  const knownLimit = (value) => Number.isInteger(value) && value > 0;
  if (knownLimit(facts.max_input_tokens))
    parts.push(
      t('settings.specializedModels.decisionInputLimit', {
        count: number.format(facts.max_input_tokens),
      }),
    );
  if (knownLimit(facts.max_questions))
    parts.push(
      t('settings.specializedModels.decisionQuestionLimit', {
        count: number.format(facts.max_questions),
      }),
    );
  if (knownLimit(facts.max_choices))
    parts.push(
      t('settings.specializedModels.decisionChoiceLimit', {
        count: number.format(facts.max_choices),
      }),
    );
  if (knownLimit(facts.max_levels))
    parts.push(
      t('settings.specializedModels.decisionLevelLimit', {
        count: number.format(facts.max_levels),
      }),
    );
  const price = facts.input_price_per_million;
  if (typeof price === 'number' && Number.isFinite(price) && price >= 0)
    parts.push(
      t('settings.specializedModels.decisionInputPrice', {
        price: new Intl.NumberFormat(activeLocaleTag(), {
          style: 'currency',
          currency: 'USD',
          maximumFractionDigits: 6,
        }).format(price),
      }),
    );
  return parts.join(' · ');
}

function plainCopy(value) {
  return value && typeof value === 'object' && !Array.isArray(value)
    ? { ...value }
    : {};
}

export function normalizeOptionSchema(result) {
  const schema = result?.schema ?? result ?? {};
  const fields = Array.isArray(schema?.fields) ? schema.fields : [];
  return fields
    .map((field) => ({
      name: textOrEmpty(field?.name),
      type: textOrFallback(field?.type, 'text'),
      label: textOrFallback(field?.label, field?.name),
      default: field?.default ?? '',
      required: field?.required === true,
      description: textOrEmpty(field?.description),
      placeholder: textOrEmpty(field?.placeholder),
      min: Number.isFinite(field?.min) ? field.min : null,
      max: Number.isFinite(field?.max) ? field.max : null,
      step: Number.isFinite(field?.step) ? field.step : null,
      options: normalizeFieldOptions(field?.options),
      optionsBy: normalizeOptionsBy(field?.options_by),
      serverPath: SERVER_PATH_KINDS.has(field?.server_path)
        ? field.server_path
        : '',
    }))
    .filter((field) => field.name.length > 0);
}

// The choices a select shows for a binding's current options. A field with
// `optionsBy` shows only the choices listed for the referenced field's current
// value (stored, else its default); a value without an entry keeps them all.
export function visibleFieldOptions(field, fields, options) {
  const choices = field?.options ?? [];
  const allowed = narrowedChoiceValues(field, fields, options);
  if (allowed === null) {
    return choices;
  }
  const shown = new Set(allowed);
  return choices.filter((choice) => shown.has(choice.value));
}

// Whether a field is hidden for a binding's current options: its `optionsBy`
// entry for the referenced value is an empty list, so that value makes the
// field irrelevant. The stored value stays in the binding and is ignored.
export function isOptionFieldHidden(field, fields, options) {
  const allowed = narrowedChoiceValues(field, fields, options);
  return allowed !== null && allowed.length === 0;
}

// After the option `changedName` changes, move every select whose choices
// depend on it off a value that is no longer shown: to its default when shown,
// else to '' when shown, else to the first shown choice. Dependents of a moved
// field follow the same rule. Returns `options` itself when nothing moves.
export function reconcileDependentOptions(fields, options, changedName) {
  let next = options ?? {};
  const pending = [changedName];
  const moved = new Set();
  while (pending.length > 0) {
    const name = pending.shift();
    for (const field of fields ?? []) {
      if (field.optionsBy?.field !== name || moved.has(field.name)) {
        continue;
      }
      const shown = visibleFieldOptions(field, fields, next).map(
        (choice) => choice.value,
      );
      if (
        shown.length === 0 ||
        shown.includes(effectiveOptionValue(field, next))
      ) {
        continue;
      }
      const fallback =
        [field.default, ''].find((value) => shown.includes(value)) ?? shown[0];
      next = { ...next, [field.name]: fallback };
      moved.add(field.name);
      pending.push(field.name);
    }
  }
  return next;
}

export function createTaskModelUpdatePayload(bindings, previous) {
  const payload = {};
  const baseline = previous ? createTaskModelUpdatePayload(previous) : null;
  for (const row of TASK_MODEL_ROWS) {
    const binding = normalizeBinding(bindings?.[row.taskType]);
    payload[row.taskType] = {
      target: binding.target,
      options: normalizeOptionsForPayload(binding.options),
    };
    if (binding.fallbacks !== undefined) {
      payload[row.taskType].fallbacks = binding.fallbacks.map((entry) => ({
        target: entry.target,
        options: normalizeOptionsForPayload(entry.options),
      }));
    }
    if (!baseline) continue;
    // Adding then removing the first fallback leaves the binding unchanged.
    // Keep an explicit [] when clearing a previously configured chain.
    const saved = baseline[row.taskType];
    if (!binding.fallbacks?.length && !saved.fallbacks?.length) {
      delete payload[row.taskType].fallbacks;
      delete saved.fallbacks;
    }
    // Clearing and restoring a JSON option can change key order alone.
    if (sameSettingsSections(payload, baseline, [row.taskType])) {
      delete payload[row.taskType];
    }
  }
  return payload;
}

export function taskModelBindingsMatch(left, right) {
  return (
    Object.keys(createTaskModelUpdatePayload(left, right ?? {})).length === 0
  );
}

function normalizeBinding(binding) {
  const source = binding && typeof binding === 'object' ? binding : {};
  return {
    ...(Array.isArray(source.fallbacks)
      ? {
          fallbacks: source.fallbacks.map((entry) => ({
            target: textOrEmpty(entry.target),
            options: plainCopy(entry.options),
          })),
        }
      : {}),
    target: textOrEmpty(source.target),
    options:
      source.options && typeof source.options === 'object'
        ? { ...source.options }
        : {},
  };
}

// The options of a previous target that a new target's fields accept as
// they are: the same name with a value the field can hold (an offered choice,
// a number in range, a switch, text, JSON). A select whose carried value the
// other carried options hide is dropped, so no hidden value is kept.
export function compatibleOptions(fields, options) {
  const byName = new Map((fields ?? []).map((field) => [field.name, field]));
  const kept = {};
  for (const [name, value] of Object.entries(options ?? {})) {
    const field = byName.get(name);
    if (!field || value === undefined || value === null) continue;
    // A select can explicitly offer '' even with a non-empty schema default.
    if (value === '' && (field.type !== 'select' || field.required)) continue;
    if (optionValueFits(field, value)) kept[name] = value;
  }
  for (const field of fields ?? []) {
    if (
      field.type === 'select' &&
      Object.hasOwn(kept, field.name) &&
      !visibleFieldOptions(field, fields, kept).some(
        (choice) => choice.value === kept[field.name],
      )
    ) {
      delete kept[field.name];
    }
  }
  return kept;
}

function optionValueFits(field, value) {
  switch (field.type) {
    case 'select':
      return field.options.some((choice) => choice.value === value);
    case 'number':
      return (
        typeof value === 'number' &&
        Number.isFinite(value) &&
        (field.min === null || value >= field.min) &&
        (field.max === null || value <= field.max)
      );
    case 'boolean':
      return typeof value === 'boolean';
    case JSON_OPTION_TYPE:
      return true;
    default:
      return typeof value === 'string';
  }
}

function isEmptyStructure(value) {
  return (
    typeof value === 'object' &&
    (Array.isArray(value) ? value : Object.keys(value)).length === 0
  );
}

function normalizeOptionsForPayload(options) {
  const normalized = {};
  const source = options && typeof options === 'object' ? options : {};
  for (const [key, value] of Object.entries(source)) {
    if (value === undefined) {
      continue;
    }
    normalized[key] = value;
  }
  return normalized;
}

// An empty value is a real choice (for example "Provider default"); only
// choices without any value are dropped.
function normalizeFieldOptions(options) {
  if (!Array.isArray(options)) {
    return [];
  }
  return options
    .filter((option) => option?.value !== undefined && option?.value !== null)
    .map((option) => ({
      value: textOrEmpty(option.value),
      label: textOrFallback(option.label, option.value),
    }));
}

function normalizeOptionsBy(optionsBy) {
  if (!optionsBy || typeof optionsBy !== 'object') {
    return null;
  }
  const field = textOrEmpty(optionsBy.field);
  const source = optionsBy.values;
  if (
    !field ||
    !source ||
    typeof source !== 'object' ||
    Array.isArray(source)
  ) {
    return null;
  }
  const values = {};
  for (const [key, allowed] of Object.entries(source)) {
    if (Array.isArray(allowed)) {
      values[key] = allowed.map((value) => textOrEmpty(value));
    }
  }
  return { field, values };
}

// The choice values `optionsBy` lists for the referenced field's current
// value, or null when the field is not narrowed for that value.
function narrowedChoiceValues(field, fields, options) {
  const optionsBy = field?.optionsBy;
  if (!optionsBy) {
    return null;
  }
  const referenced = (fields ?? []).find(
    (candidate) => candidate.name === optionsBy.field,
  );
  const referencedValue = referenced
    ? effectiveOptionValue(referenced, options)
    : options?.[optionsBy.field];
  const key = textOrEmpty(referencedValue);
  return Object.hasOwn(optionsBy.values, key) ? optionsBy.values[key] : null;
}

// The value a field shows: the stored draft value, else its schema default.
function effectiveOptionValue(field, options) {
  const value = options?.[field.name];
  return value === undefined || value === null ? field.default : value;
}

function textOrEmpty(value) {
  if (value === null || value === undefined) {
    return '';
  }
  return String(value).trim();
}

function textOrFallback(value, fallback) {
  const normalized = textOrEmpty(value);
  return normalized.length > 0 ? normalized : textOrEmpty(fallback);
}
