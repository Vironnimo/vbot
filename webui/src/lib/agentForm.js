import { agentPlacement } from './agentPlacement.js';
import { parseModelSelectionValue } from './modelSelection.js';
import {
  compactionPolicyErrors,
  normalizeCompactionPolicy,
} from './compactionPolicy.js';
import {
  AGENT_TARGET_GROUP_PROJECT,
  buildAgentTargetOptions,
} from './agentTargetOptions.js';
import { parseAgentAddress } from './agentAddress.js';
import { normalizeToolAccess, normalizeToolLoading } from './toolAccess.js';
import {
  normalizePermissionRules,
  permissionRulesComplete,
} from './permissionRules.js';
import { asText, distinctLines, isPlainObject } from './values.js';

export const AGENT_FORM_MODE_CREATE = 'create';
export const AGENT_FORM_MODE_EDIT = 'edit';

const DEFAULT_AGENT_ALLOWED_LIST = '*';
const DEFAULT_AGENT_ALLOWED_SKILLS = Object.freeze([
  DEFAULT_AGENT_ALLOWED_LIST,
]);
const DEFAULT_AGENT_MEMORY_PROMPT_MODE = 'agent_user';
// The sampling fields and their accepted ranges, matching the server's rules.
const SAMPLING_RANGES = Object.freeze({
  temperature: Object.freeze([0, 2]),
  top_p: Object.freeze([0, 1]),
});
export const AGENT_MEMORY_PROMPT_MODES = Object.freeze([
  'off',
  'agent',
  DEFAULT_AGENT_MEMORY_PROMPT_MODE,
]);

// The accepted thinking-effort levels, ordered from off to highest. Pickers
// narrow this ladder to the Model's capabilities and represent inheritance separately.
export const THINKING_EFFORT_OPTIONS = Object.freeze([
  'none',
  'minimal',
  'low',
  'medium',
  'high',
  'xhigh',
  'max',
]);

// The server's limit for the one-line description other Agents read.
export const AGENT_DESCRIPTION_MAX_LENGTH = 160;

const EDITABLE_AGENT_FIELDS = Object.freeze([
  'name',
  'description',
  'model',
  'fallback_models',
  'temperature',
  'top_p',
  'thinking_effort',
  'memory_prompt_mode',
  'project_memory_enabled',
  'workspace',
  'root_project_id',
  'tool_access',
  'allowed_skills',
  'excluded_skills',
  'context_commands',
  'tools',
  'custom_system_prompt_enabled',
  'compaction_policy',
  'librarian_enabled',
  'tool_loading',
  'permission_rules',
  'permission_profile',
]);

const AGENT_ID_PATTERN = /^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$/;

export function createAgentFormValues(agent = {}) {
  // The inheritable run fields (model/fallback_models/temperature/top_p/
  // thinking_effort/tool_loading) bind to the agent's RAW own values (`agent.config`), so an
  // empty/null raw value reads as the inherit state instead of the baked
  // top-level value. When no `config` block is present (create form, or an older
  // payload shape) the top-level values stand in, preserving prior behavior.
  const raw = isPlainObject(agent.config) ? agent.config : agent;
  return {
    id: asText(agent.id),
    placement: agentPlacement(agent),
    name: asText(agent.name),
    description: asText(agent.description),
    model: asText(raw.model),
    fallback_models: normalizeArrayList(raw.fallback_models, []),
    workspace: asText(agent.workspace),
    root_project_id: hasValue(agent.root_project_id)
      ? String(agent.root_project_id)
      : null,
    temperature: hasValue(raw.temperature) ? String(raw.temperature) : '',
    top_p: hasValue(raw.top_p) ? String(raw.top_p) : '',
    thinking_effort: asText(raw.thinking_effort),
    memory_prompt_mode: normalizeMemoryPromptMode(agent.memory_prompt_mode),
    project_memory_enabled:
      agent.project_memory_enabled ??
      normalizeMemoryPromptMode(agent.memory_prompt_mode) !== 'off',
    tool_access: hasValue(agent.tool_access)
      ? normalizeToolAccess(agent.tool_access)
      : null,
    allowed_skills: hasValue(agent.allowed_skills)
      ? normalizeArrayList(agent.allowed_skills, DEFAULT_AGENT_ALLOWED_SKILLS)
      : null,
    excluded_skills: normalizeArrayList(agent.excluded_skills, []),
    // Edited as text, one command per line.
    context_commands: normalizeArrayList(agent.context_commands, []).join('\n'),
    tools: normalizeAgentTools(agent.tools),
    custom_system_prompt_enabled: Boolean(agent.custom_system_prompt_enabled),
    compaction_policy: isPlainObject(raw.compaction_policy)
      ? normalizeCompactionPolicy(raw.compaction_policy)
      : null,
    // Librarian passes curate the Agent's own Skills unless switched off.
    librarian_enabled: agent.librarian_enabled !== false,
    // The Agent's own On-demand Tools parts (raw, like the run fields); null
    // while it inherits both.
    tool_loading: normalizeToolLoading(raw.tool_loading),
    // The Agent's own Permission Rules (raw); null while it has none.
    permission_rules: normalizePermissionRules(raw.permission_rules),
    permission_profile: raw.permission_profile ?? null,
  };
}

// The form values once the saved Agent changed from `baseline` to `saved` (both
// `createAgentFormValues` results): a field the user has not edited, whose value
// still equals `baseline`, shows its `saved` value; an edited field keeps the
// user's value. Taken values are `saved`'s own objects.
export function rebaseAgentFormValues(values, baseline, saved) {
  const rebased = { ...values };
  const { payload, errors } = normalizeAgentForm(values, {
    mode: AGENT_FORM_MODE_EDIT,
    initialValues: baseline,
  });
  // A named profile and inline rules are alternative forms of one choice.
  const permissionsEdited =
    values.permission_profile !== baseline.permission_profile ||
    !valuesEqual(values.permission_rules, baseline.permission_rules);
  for (const [field, value] of Object.entries(saved)) {
    if (field === 'tools' && payload.subagent_allow) {
      rebased.tools = withSubagentAllowedAgents(value, payload.subagent_allow);
      continue;
    }
    if (
      permissionsEdited &&
      (field === 'permission_rules' || field === 'permission_profile')
    )
      continue;
    // Keep in-progress formatting until this field actually changes on the
    // server. A spelling such as 0,10 for 0.1 must not undo that change.
    if (
      valuesEqual(values[field], baseline[field]) ||
      (!valuesEqual(value, baseline[field]) &&
        !Object.hasOwn(payload, field) &&
        !Object.hasOwn(errors, field))
    ) {
      rebased[field] = value;
    }
  }
  return rebased;
}

export function agentIdValidationError(value) {
  const errors = {};
  validateAgentId(asText(value).trim(), errors);
  return errors.id ?? '';
}

export function normalizeAgentForm(values, options = {}) {
  const mode = options.mode ?? AGENT_FORM_MODE_CREATE;
  const errors = {};
  const normalized = normalizeValues(values);

  if (mode === AGENT_FORM_MODE_CREATE) {
    validateAgentId(normalized.id, errors);
  }
  if ([...normalized.description].length > AGENT_DESCRIPTION_MAX_LENGTH) {
    errors.description = 'too_long';
  }
  if (compactionPolicyErrors(normalized.compaction_policy)) {
    errors.compaction_policy = 'invalid';
  }
  // A rule still being typed has no pattern; the server would refuse it.
  if (!permissionRulesComplete(normalized.permission_rules)) {
    errors.permission_rules = 'incomplete';
  }

  const sampling = {};
  for (const field of Object.keys(SAMPLING_RANGES)) {
    const { value, error } = parseSamplingValue(field, normalized[field]);
    sampling[field] = value;
    if (error) errors[field] = error;
  }

  const payloadOptions = {
    includeEmptyName: mode === AGENT_FORM_MODE_EDIT,
    includeWorkspace: mode === AGENT_FORM_MODE_EDIT,
    includeTools: mode === AGENT_FORM_MODE_EDIT,
    // A new Agent sends only the sampling values the user set, so an unset
    // field stays with the inherited value or the Provider default.
    includeEmptySampling: mode === AGENT_FORM_MODE_EDIT,
    // An edit sends null to turn On-demand Tools off; a new Agent omits it.
    includeEmptyToolLoading: mode === AGENT_FORM_MODE_EDIT,
    // An edit sends null to remove the own Permission Rules.
    includeEmptyPermissionRules: mode === AGENT_FORM_MODE_EDIT,
  };
  let payload = buildAgentPayload(normalized, sampling, payloadOptions);

  if (
    mode === AGENT_FORM_MODE_EDIT &&
    options.initialValues &&
    typeof options.initialValues === 'object'
  ) {
    const initialNormalized = normalizeValues(options.initialValues);
    const initialSampling = Object.fromEntries(
      Object.keys(SAMPLING_RANGES).map((field) => [
        field,
        parseSamplingValue(field, initialNormalized[field]).value,
      ]),
    );
    const initialPayload = buildAgentPayload(
      initialNormalized,
      initialSampling,
      payloadOptions,
    );
    payload = filterChangedFields(payload, initialPayload);
  }

  if (mode === AGENT_FORM_MODE_CREATE) {
    payload.id = normalized.id;
    payload.placement = normalized.placement;
    if (payload.placement.kind === 'private' && !payload.placement.owner_id)
      errors.placement = 'required';
  } else if (hasValue(values?.id)) {
    payload.id = String(values.id).trim();
  }

  return {
    isValid: Object.keys(errors).length === 0,
    errors,
    payload,
    values: normalized,
  };
}

// The selected model's reasoning capability block, or null when the value is
// empty or the model is unknown/custom (the catalog has no entry). Shared by the
// editor and the create modal so both gate the thinking-effort options the same
// way. `models` is the `model.list` catalog array.
export function reasoningForModelValue(modelValue, models) {
  const { model } = parseModelSelectionValue(modelValue);
  if (!model) {
    return null;
  }
  const list = Array.isArray(models) ? models : [];
  const match = list.find((candidate) => candidate.id === model);
  return match?.capabilities?.reasoning ?? null;
}

// The selected Model's sampling recommendations from its `model.list` entry,
// each a number or null. They are only offered in the editor, never applied
// on their own.
export function samplingRecommendationsForModelValue(modelValue, models) {
  const { model } = parseModelSelectionValue(modelValue);
  const list = Array.isArray(models) ? models : [];
  const match = model ? list.find((candidate) => candidate.id === model) : null;
  return {
    temperature: finiteOrNull(match?.recommended_temperature),
    top_p: finiteOrNull(match?.recommended_top_p),
  };
}

// The thinking-effort options a model may show, gated by its reasoning ladder.
// No catalog info (unknown/custom model) or no published ladder keeps the full
// ladder — the adapter applies a provider-specific floor the UI cannot see, so
// it must not hide options that may be valid. A model with a published ladder
// shows its published levels in canonical order, including "none" (off)
// when reasoning is optional.
export function effortOptionsForReasoning(reasoning) {
  const levels = Array.isArray(reasoning?.levels) ? reasoning.levels : [];
  const offered =
    reasoning?.mandatory === true
      ? THINKING_EFFORT_OPTIONS.filter((option) => option !== 'none')
      : THINKING_EFFORT_OPTIONS;
  if (levels.length === 0) {
    return offered;
  }
  const allowed = new Set(['none', ...levels]);
  return offered.filter((option) => allowed.has(option));
}

// Keep a Model change on the nearest available effort, using the same rank
// distance and lower-on-ties rule as providers.reasoning.snap_effort. Inherit
// stays inherit; active reasoning never becomes "none". Unknown capabilities
// keep the full ladder, while an unsupported Model has no effort to select.
export function effortForReasoning(effort, reasoning) {
  if (!effort || reasoning?.supported === false) return '';
  const options = effortOptionsForReasoning(reasoning);
  if (options.includes(effort)) return effort;
  if (effort === 'none' || !THINKING_EFFORT_OPTIONS.includes(effort)) return '';

  const rank = THINKING_EFFORT_OPTIONS.indexOf(effort);
  let nearest = '';
  let distance = Infinity;
  for (const option of options) {
    if (!option || option === 'none') continue;
    const nextDistance = Math.abs(
      THINKING_EFFORT_OPTIONS.indexOf(option) - rank,
    );
    if (nextDistance < distance) {
      nearest = option;
      distance = nextDistance;
    }
  }
  return nearest;
}

// Resolve an inherited level for display. A mandatory Model's "none" default
// is shown as its lowest offered level, following the usual wire fallback.
export function inheritedEffortForReasoning(effort, reasoning) {
  if (
    effort === 'none' &&
    reasoning?.mandatory === true &&
    reasoning.supported !== false
  ) {
    return effortOptionsForReasoning(reasoning)[0] ?? '';
  }
  return effortForReasoning(effort, reasoning);
}

function normalizeValues(values = {}) {
  return {
    id: asText(values.id).trim(),
    placement: values.placement ?? { kind: 'chat' },
    name: asText(values.name).trim(),
    // One line: the server refuses line breaks in a description.
    description: asText(values.description).split(/\s+/).join(' ').trim(),
    model: asText(values.model).trim(),
    fallback_models: normalizeArrayList(values.fallback_models, []),
    workspace: asText(values.workspace).trim(),
    root_project_id: hasValue(values.root_project_id)
      ? String(values.root_project_id).trim() || null
      : null,
    temperature: asText(values.temperature).trim(),
    top_p: asText(values.top_p).trim(),
    thinking_effort: asText(values.thinking_effort).trim(),
    memory_prompt_mode: normalizeMemoryPromptMode(values.memory_prompt_mode),
    project_memory_enabled:
      values.project_memory_enabled ??
      normalizeMemoryPromptMode(values.memory_prompt_mode) !== 'off',
    tool_access: hasValue(values.tool_access)
      ? normalizeToolAccess(values.tool_access)
      : null,
    allowed_skills: hasValue(values.allowed_skills)
      ? normalizeArrayList(values.allowed_skills, DEFAULT_AGENT_ALLOWED_SKILLS)
      : null,
    excluded_skills: normalizeArrayList(values.excluded_skills, []),
    context_commands: distinctLines(values.context_commands),
    tools: normalizeAgentTools(values.tools),
    custom_system_prompt_enabled: Boolean(values.custom_system_prompt_enabled),
    compaction_policy: isPlainObject(values.compaction_policy)
      ? normalizeCompactionPolicy(values.compaction_policy)
      : null,
    librarian_enabled: values.librarian_enabled !== false,
    tool_loading: normalizeToolLoading(values.tool_loading),
    permission_rules: normalizePermissionRules(values.permission_rules),
    permission_profile: values.permission_profile ?? null,
  };
}

function normalizeArrayList(items, fallback = DEFAULT_AGENT_ALLOWED_SKILLS) {
  if (!Array.isArray(items)) {
    return [...fallback];
  }

  return items
    .map((item) => asText(item).trim())
    .filter((item) => item.length > 0);
}

// One sampling field's text as a number: empty is null (not set); text that is
// not a number or lies outside the field's range is an error.
export function parseSamplingValue(field, raw) {
  const text = asText(raw).trim();
  if (!text) {
    return { value: null, error: '' };
  }

  // Tolerate a comma decimal separator typed in comma-decimal locales.
  const numberValue = Number(text.replace(',', '.'));
  if (!Number.isFinite(numberValue)) {
    return { value: null, error: 'invalid_number' };
  }
  const [minimum, maximum] = SAMPLING_RANGES[field];
  if (numberValue < minimum || numberValue > maximum) {
    return { value: null, error: 'out_of_range' };
  }
  return { value: numberValue, error: '' };
}

function finiteOrNull(value) {
  return typeof value === 'number' && Number.isFinite(value) ? value : null;
}

function normalizeMemoryPromptMode(value) {
  const mode = asText(value).trim();
  return AGENT_MEMORY_PROMPT_MODES.includes(mode)
    ? mode
    : DEFAULT_AGENT_MEMORY_PROMPT_MODE;
}

function buildAgentPayload(normalized, sampling, options = {}) {
  const payload = {
    model: normalized.model,
    fallback_models: normalized.fallback_models,
    thinking_effort: normalized.thinking_effort || null,
    memory_prompt_mode: normalized.memory_prompt_mode,
    project_memory_enabled: normalized.project_memory_enabled,
    ...(normalized.tool_access !== null
      ? { tool_access: normalized.tool_access }
      : {}),
    ...(normalized.allowed_skills !== null
      ? { allowed_skills: normalized.allowed_skills }
      : {}),
    excluded_skills: normalized.excluded_skills,
    custom_system_prompt_enabled: normalized.custom_system_prompt_enabled,
    compaction_policy: normalized.compaction_policy,
    librarian_enabled: normalized.librarian_enabled,
  };

  for (const [field, value] of Object.entries(sampling)) {
    if (value !== null || options.includeEmptySampling) {
      payload[field] = value;
    }
  }

  if (normalized.tool_loading !== null || options.includeEmptyToolLoading) {
    payload.tool_loading = normalized.tool_loading;
  }

  if (
    normalized.permission_rules !== null ||
    options.includeEmptyPermissionRules
  ) {
    payload.permission_rules = normalized.permission_rules;
  }

  if (
    normalized.permission_profile !== null ||
    options.includeEmptyPermissionRules
  ) {
    payload.permission_profile = normalized.permission_profile;
  }

  if (normalized.name || options.includeEmptyName) {
    payload.name = normalized.name;
  }

  if (normalized.description || options.includeEmptyName) {
    payload.description = normalized.description;
  }

  if (options.includeWorkspace) {
    payload.workspace = normalized.workspace;
    payload.root_project_id = normalized.root_project_id;
    // agent.create takes no commands; an Agent gets them once it exists.
    payload.context_commands = normalized.context_commands;
  }

  if (options.includeTools || Object.keys(normalized.tools).length > 0) {
    payload.tools = normalized.tools;
  }

  return payload;
}

export function subagentAllowedAgents(tools) {
  const allowed = tools?.subagent?.allowed_agents;
  return Array.isArray(allowed)
    ? normalizeArrayList(allowed, [])
    : [DEFAULT_AGENT_ALLOWED_LIST];
}

export function withSubagentAllowedAgents(tools, allowedAgents) {
  const next = normalizeAgentTools(tools);
  const normalizedAllowed = normalizeArrayList(allowedAgents, [
    DEFAULT_AGENT_ALLOWED_LIST,
  ]);
  const subagent = { ...(next.subagent ?? {}) };
  if (
    normalizedAllowed.length === 1 &&
    normalizedAllowed[0] === DEFAULT_AGENT_ALLOWED_LIST
  ) {
    delete subagent.allowed_agents;
  } else {
    subagent.allowed_agents = normalizedAllowed;
  }
  if (Object.keys(subagent).length > 0) {
    next.subagent = subagent;
  } else {
    delete next.subagent;
  }
  return next;
}

function normalizeAgentTools(tools) {
  if (!isPlainObject(tools)) {
    return {};
  }
  const normalizedTools = {};
  for (const [toolName, toolSettings] of Object.entries(tools)) {
    if (!toolName || !isPlainObject(toolSettings)) {
      continue;
    }
    normalizedTools[toolName] = { ...toolSettings };
  }
  const subagent = normalizedTools.subagent;
  if (isPlainObject(subagent) && 'allowed_agents' in subagent) {
    subagent.allowed_agents = normalizeArrayList(subagent.allowed_agents, []);
  }
  return normalizedTools;
}

// Build the global target catalog for an Identity Agent. Identity targets use a
// bare Agent id; Project targets use the canonical `agent@project` address. The
// catalog carries presentation metadata only — the persisted allow-list remains
// a list of exact address strings (or the `*` wildcard).
export function buildAgentTargetCatalog({
  identityAgents = [],
  projectTeams = [],
} = {}) {
  const teams = Array.isArray(projectTeams) ? projectTeams : [];
  const projectNames = new Map(
    teams.map((project) => [
      asText(project?.projectId),
      asText(project?.displayName) || asText(project?.projectId),
    ]),
  );
  const memberNames = new Map();
  for (const project of teams) {
    const projectId = asText(project?.projectId);
    for (const member of Array.isArray(project?.team) ? project.team : []) {
      const agentId = asText(member?.agent_id);
      if (projectId && agentId) {
        memberNames.set(
          `${projectId}:${agentId}`,
          asText(member?.display_name) || agentId,
        );
      }
    }
  }

  return buildAgentTargetOptions(identityAgents, teams).map((option) => {
    if (option.group !== AGENT_TARGET_GROUP_PROJECT) {
      return {
        name: option.value,
        displayName: option.label,
        kind: 'identity',
        placement: agentPlacement(
          identityAgents.find((agent) => agent.id === option.value),
        ),
      };
    }
    const { agentId } = parseAgentAddress(option.value);
    return {
      name: option.value,
      displayName: memberNames.get(`${option.projectId}:${agentId}`) || agentId,
      kind: 'project',
      projectId: option.projectId,
      projectName: projectNames.get(option.projectId) || option.projectId,
    };
  });
}

function filterChangedFields(payload, baselinePayload) {
  const changedPayload = {};

  for (const fieldName of EDITABLE_AGENT_FIELDS) {
    if (valuesEqual(payload[fieldName], baselinePayload[fieldName])) {
      continue;
    }

    // Changing delegation must not replace Tool settings another writer
    // changed since the draft was opened, e.g. permanent environment grants.
    if (fieldName === 'tools') {
      const targets = subagentAllowedAgents(payload.tools);
      if (
        valuesEqual(
          payload.tools,
          withSubagentAllowedAgents(baselinePayload.tools, targets),
        )
      ) {
        changedPayload.subagent_allow = targets;
        continue;
      }
    }

    changedPayload[fieldName] = payload[fieldName];
  }

  return changedPayload;
}

function valuesEqual(left, right) {
  if (Array.isArray(left) || Array.isArray(right)) {
    return arrayValuesEqual(left, right);
  }

  if (isPlainObject(left) || isPlainObject(right)) {
    return JSON.stringify(left) === JSON.stringify(right);
  }

  return left === right;
}

function arrayValuesEqual(left, right) {
  if (!Array.isArray(left) || !Array.isArray(right)) {
    return false;
  }

  if (left.length !== right.length) {
    return false;
  }

  return left.every((item, index) => item === right[index]);
}

function validateAgentId(agentId, errors) {
  if (!agentId) {
    errors.id = 'required';
    return;
  }

  if (!AGENT_ID_PATTERN.test(agentId)) {
    errors.id = 'invalid_id';
  }
}

function hasValue(value) {
  return value !== null && value !== undefined;
}
