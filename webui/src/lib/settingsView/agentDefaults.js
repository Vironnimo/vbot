import { normalizePermissionRules } from '../permissionRules.js';
import { normalizeToolAccess, normalizeToolLoading } from '../toolAccess.js';
import { isPlainObject } from '../values.js';
import { textOrEmpty, positiveIntegerOrDefault } from './values.js';

const SUBAGENT_SETTINGS_DEFAULTS = Object.freeze({
  max_subagent_depth: 2,
  max_active_subagents: 10,
  max_active_subagents_total: 50,
});

const AGENT_DEFAULTS_FIELDS = Object.freeze([
  'model',
  'fallback_models',
  'temperature',
  'top_p',
  'thinking_effort',
]);

const AGENT_DEFAULT_THINKING_EFFORT_OPTIONS = Object.freeze([
  'none',
  'minimal',
  'low',
  'medium',
  'high',
  'xhigh',
  'max',
]);

export function normalizeAgentDefaultsSettings(rawSettings) {
  const agentDefaults = resolveAgentDefaultsSource(rawSettings);

  return {
    model: textOrEmpty(agentDefaults.model),
    fallback_models: normalizeAgentDefaultsStringList(
      agentDefaults.fallback_models,
    ),
    temperature: normalizeAgentDefaultsNumber(agentDefaults.temperature),
    top_p: normalizeAgentDefaultsNumber(agentDefaults.top_p),
    thinking_effort: normalizeAgentDefaultsThinkingEffort(
      agentDefaults.thinking_effort,
    ),
  };
}

export function buildAgentDefaultsPayload(formValues) {
  const values = formValues && typeof formValues === 'object' ? formValues : {};

  return {
    defaults: {
      agent: {
        model: normalizeAgentDefaultsTextForPayload(values.model),
        fallback_models: normalizeAgentDefaultsStringListForPayload(
          values.fallback_models,
        ),
        temperature: normalizeAgentDefaultsNumber(values.temperature),
        top_p: normalizeAgentDefaultsNumber(values.top_p),
        thinking_effort: normalizeAgentDefaultsThinkingEffort(
          values.thinking_effort,
        ),
      },
    },
  };
}

// The shared On-demand Tools default (`defaults.agent.tool_loading`) as the
// form `{ tool_loading }`; it reads Settings or such a form.
export function normalizeToolLoadingDefaultSettings(rawSettings) {
  const source =
    isPlainObject(rawSettings) && !('defaults' in rawSettings)
      ? rawSettings
      : rawSettings?.defaults?.agent;
  return { tool_loading: normalizeToolLoading(source?.tool_loading) };
}

// A sparse `defaults.agent` update; null removes the shared default.
export function buildToolLoadingDefaultPayload(formValues) {
  return {
    defaults: {
      agent: {
        tool_loading: normalizeToolLoading(formValues?.tool_loading),
      },
    },
  };
}

// The shared Permission Rules default (`defaults.agent.permission_rules`):
// null while Agents inherit no rules.
export function normalizePermissionRulesDefaultSettings(rawSettings) {
  const source =
    isPlainObject(rawSettings) && !('defaults' in rawSettings)
      ? rawSettings
      : rawSettings?.defaults?.agent;
  return {
    permission_rules: normalizePermissionRules(source?.permission_rules),
  };
}

// A sparse `defaults.agent` update; null removes the shared default.
export function buildPermissionRulesDefaultPayload(formValues) {
  return {
    defaults: {
      agent: {
        permission_rules: normalizePermissionRules(
          formValues?.permission_rules,
        ),
      },
    },
  };
}

// The starting Tool access and Skills template (`defaults.agent.tool_access`,
// `.allowed_skills`) for newly created Agents. settings.get reports them
// always, vBot's own values standing in for unset ones.
export function normalizeAgentAccessDefaultSettings(rawSettings) {
  const source =
    isPlainObject(rawSettings) && !('defaults' in rawSettings)
      ? rawSettings
      : rawSettings?.defaults?.agent;
  return {
    tool_access: normalizeToolAccess(source?.tool_access),
    allowed_skills: Array.isArray(source?.allowed_skills)
      ? source.allowed_skills.filter(
          (name) => typeof name === 'string' && name.trim(),
        )
      : ['*'],
  };
}

export function buildAgentAccessDefaultPayload(formValues) {
  const values = normalizeAgentAccessDefaultSettings(formValues);
  return {
    defaults: {
      agent: {
        tool_access: values.tool_access,
        allowed_skills: values.allowed_skills,
      },
    },
  };
}

function canonicalToolAccess(access) {
  const normalized = normalizeToolAccess(access);
  return {
    mode: normalized.mode,
    allowed:
      normalized.mode === 'selected'
        ? [...new Set(normalized.allowed ?? [])].sort()
        : [],
    denied: [...new Set(normalized.denied ?? [])].sort(),
    granted: [...new Set(normalized.granted ?? [])].sort(),
  };
}

function canonicalSkills(skills) {
  const items = Array.isArray(skills)
    ? skills
        .map((item) => String(item ?? '').trim())
        .filter((item) => item.length > 0)
    : ['*'];
  return items.includes('*') ? ['*'] : [...new Set(items)].sort();
}

function diffNames(current, target) {
  const currentSet = new Set(current);
  const targetSet = new Set(target);
  return {
    added: target.filter((name) => !currentSet.has(name)),
    removed: current.filter((name) => !targetSet.has(name)),
  };
}

function describeToolDiff(current, target) {
  return {
    mode:
      current.mode === target.mode
        ? null
        : {
            from: { mode: current.mode, count: current.allowed.length },
            to: { mode: target.mode, count: target.allowed.length },
          },
    allowed:
      current.mode === 'selected' && target.mode === 'selected'
        ? diffNames(current.allowed, target.allowed)
        : null,
    denied: diffNames(current.denied, target.denied),
    granted: diffNames(current.granted, target.granted),
  };
}

function describeSkillScope(skills) {
  if (skills.includes('*')) return { kind: 'all', count: 0 };
  if (skills.length === 0) return { kind: 'none', count: 0 };
  return { kind: 'selected', count: skills.length };
}

// Preview applying the Tool and Skill template to personal Identity Agents:
// Built-in Agents and Extension-owned identities are excluded; only Agents
// whose Tool access or Skills would actually change appear in `changes`.
export function planAgentAccessDefaultsApply(agents, target) {
  const normalizedTarget = normalizeAgentAccessDefaultSettings(target);
  const targetTools = canonicalToolAccess(normalizedTarget.tool_access);
  const targetSkills = canonicalSkills(normalizedTarget.allowed_skills);
  const changes = [];
  let unchangedCount = 0;

  for (const agent of Array.isArray(agents) ? agents : []) {
    if (!agent || agent.builtin || agent.extension_owner) continue;
    const currentTools = canonicalToolAccess(agent.tool_access);
    const currentSkills = canonicalSkills(agent.allowed_skills);
    const toolsChanged =
      JSON.stringify(currentTools) !== JSON.stringify(targetTools);
    const skillsChanged =
      JSON.stringify(currentSkills) !== JSON.stringify(targetSkills);
    if (!toolsChanged && !skillsChanged) {
      unchangedCount += 1;
      continue;
    }
    changes.push({
      id: String(agent.id ?? ''),
      name: String(agent.name ?? agent.id ?? ''),
      toolsChanged,
      skillsChanged,
      toolDiff: toolsChanged
        ? describeToolDiff(currentTools, targetTools)
        : null,
      skillDiff: skillsChanged
        ? {
            from: describeSkillScope(currentSkills),
            to: describeSkillScope(targetSkills),
          }
        : null,
    });
  }

  return { changes, unchangedCount };
}

export function normalizeSessionTitleSettings(rawSettings) {
  const source =
    rawSettings?.session_titles &&
    typeof rawSettings.session_titles === 'object'
      ? rawSettings.session_titles
      : rawSettings && typeof rawSettings === 'object'
        ? rawSettings
        : {};

  return {
    enabled: source.enabled === true,
    model: textOrEmpty(source.model),
  };
}

export function buildSessionTitleSettingsPayload(formValues) {
  const normalized = normalizeSessionTitleSettings(formValues);
  return {
    session_titles: {
      enabled: normalized.enabled,
      model: normalized.model,
    },
  };
}

export function normalizeSubAgentSettings(rawSettings) {
  const subagents = rawSettings?.subagents ?? {};

  return Object.fromEntries(
    Object.entries(SUBAGENT_SETTINGS_DEFAULTS).map(([field, fallback]) => [
      field,
      positiveIntegerOrDefault(subagents[field], fallback),
    ]),
  );
}

export function buildSubAgentSettingsPayload(formValues) {
  return {
    subagents: normalizeSubAgentSettings({
      subagents: formValues,
    }),
  };
}

function resolveAgentDefaultsSource(rawSettings) {
  const defaults = rawSettings?.defaults;

  if (defaults && typeof defaults === 'object' && !Array.isArray(defaults)) {
    const agentDefaults = defaults.agent;

    if (
      agentDefaults &&
      typeof agentDefaults === 'object' &&
      !Array.isArray(agentDefaults)
    ) {
      return agentDefaults;
    }

    return {};
  }

  if (
    rawSettings &&
    typeof rawSettings === 'object' &&
    !Array.isArray(rawSettings) &&
    AGENT_DEFAULTS_FIELDS.some((field) =>
      Object.prototype.hasOwnProperty.call(rawSettings, field),
    )
  ) {
    return rawSettings;
  }

  return {};
}

// A sampling default (temperature, top_p): a number, or null when unset or
// not a number.
function normalizeAgentDefaultsNumber(value) {
  if (value === null || value === undefined) {
    return null;
  }

  const normalized = String(value).trim();
  if (normalized.length === 0) {
    return null;
  }

  // Tolerate a comma decimal separator typed in comma-decimal locales.
  const numberValue = Number(normalized.replace(',', '.'));
  return Number.isFinite(numberValue) ? numberValue : null;
}

function normalizeAgentDefaultsTextForPayload(value) {
  const normalized = textOrEmpty(value);
  return normalized.length > 0 ? normalized : null;
}

// The fallback chain is an ordered string list: trim entries, drop empties.
function normalizeAgentDefaultsStringList(value) {
  if (!Array.isArray(value)) {
    return [];
  }
  return value
    .map((item) =>
      item === null || item === undefined ? '' : String(item).trim(),
    )
    .filter((item) => item.length > 0);
}

function normalizeAgentDefaultsStringListForPayload(value) {
  const normalized = normalizeAgentDefaultsStringList(value);
  return normalized.length > 0 ? normalized : null;
}

// The shared thinking effort always names a level; settings.get reports the
// shipped one while the user set none. null only for an unreadable value.
function normalizeAgentDefaultsThinkingEffort(value) {
  const normalized = String(value ?? '').trim();
  return AGENT_DEFAULT_THINKING_EFFORT_OPTIONS.includes(normalized)
    ? normalized
    : null;
}
