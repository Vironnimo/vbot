import { asText, isPlainObject } from '../values.js';
import { normalizeCompactionPolicy } from '../compactionPolicy.js';
import { normalizePermissionRules } from '../permissionRules.js';
import { normalizeToolAccess, normalizeToolLoading } from '../toolAccess.js';

// The scan report's `finding.type` discriminants (server scan_report.py).
const FINDING_TYPE_SLUG_COLLISION = 'slug_collision';

const FINDING_TYPE_UNSLUGIFIABLE_NAME = 'unslugifiable_name';

const FINDING_TYPE_BAD_MODEL = 'bad_model';

const FINDING_TYPE_ORPHAN = 'orphan';

// Stable display order for grouped findings, so the report always lists the
// same finding kinds in the same order regardless of server ordering.
const FINDING_TYPES = Object.freeze([
  FINDING_TYPE_SLUG_COLLISION,
  FINDING_TYPE_UNSLUGIFIABLE_NAME,
  FINDING_TYPE_BAD_MODEL,
  FINDING_TYPE_ORPHAN,
  'invalid_source',
  'source_scope',
  'skill_collision',
]);

const TEAM_EFFECTIVE_FIELDS = Object.freeze([
  'model',
  'thinking_effort',
  'temperature',
  'top_p',
  'project_memory_enabled',
]);

// Project the scan's team into a stable, display-ready list. The repo is the
// source of truth (no copy drift) — this only shapes what the view renders. Each
// member carries its raw repo-declared values (for reference), the per-agent
// `overrides` object (or null), and the `effective` map of `{value, source}` per
// run field so the row can show the resolved value with provenance.
//
// NOTE: `agent_id` and `display_name` are consumed by Chat's Agent picker
// (the second consumer of this helper) — do not drop or rename them.
export function projectTeam(scan) {
  const raw = Array.isArray(scan?.team) ? scan.team : [];
  return raw.map((member) => ({
    agent_id: asText(member?.agent_id),
    display_name: asText(member?.display_name) || asText(member?.agent_id),
    description: asText(member?.description),
    model: asText(member?.model),
    temperature:
      typeof member?.temperature === 'number' ? member.temperature : null,
    top_p: typeof member?.top_p === 'number' ? member.top_p : null,
    thinking_effort: stringOrNull(member?.thinking_effort),
    source: asText(member?.source),
    status: asText(member?.status) || 'ready',
    available: member?.available !== false,
    translations: Array.isArray(member?.translations)
      ? member.translations
      : [],
    unavailable_reason: asText(member?.unavailable_reason),
    source_path: asText(member?.source_path),
    denied_tools: normalizeStringList(member?.denied_tools),
    tools:
      member?.tools && typeof member.tools === 'object' ? member.tools : {},
    // The per-agent override object (any subset of the run fields above),
    // or null when the agent has no override. Read shape-only here — the row derives
    // whether a field is overridden from `effective[field].source === 'override'`.
    overrides: normalizeOverrides(member?.overrides),
    // What the member inherits for each part its own override does not set:
    // the On-demand Tools setting (both parts complete) and the Permission
    // Rules (the repository's, then the shared default; null for none).
    tool_loading_default: isPlainObject(member?.tool_loading_default)
      ? member.tool_loading_default
      : null,
    permission_rules_default: normalizePermissionRules(
      member?.permission_rules_default,
    ),
    // The provenance-aware resolved values, one entry per run field:
    // `{ value, source }`. A null value means "not configured" (model) or
    // "provider default" (sampling); thinking_effort always resolves to a level.
    // A null source means no tier won.
    effective: normalizeEffective(member?.effective),
  }));
}

// Normalize the member's `overrides` object into a plain map of the known fields, or
// null when absent/empty. The value shapes are field-specific and passed through
// verbatim (model string, sampling number, thinking-effort string).
function normalizeOverrides(overrides) {
  if (!isPlainObject(overrides)) {
    return null;
  }
  const normalized = {};
  for (const field of TEAM_EFFECTIVE_FIELDS) {
    if (Object.hasOwn(overrides, field)) {
      normalized[field] = overrides[field];
    }
  }
  if (isPlainObject(overrides.compaction_policy)) {
    normalized.compaction_policy = normalizeCompactionPolicy(
      overrides.compaction_policy,
    );
  }
  if (isPlainObject(overrides.tool_access)) {
    normalized.tool_access = normalizeToolAccess(overrides.tool_access);
  }
  const toolLoading = normalizeToolLoading(overrides.tool_loading);
  if (toolLoading !== null) {
    normalized.tool_loading = toolLoading;
  }
  if (overrides.permission_profile)
    normalized.permission_profile = overrides.permission_profile;
  const permissionRules = normalizePermissionRules(overrides.permission_rules);
  if (permissionRules !== null) {
    normalized.permission_rules = permissionRules;
  }
  return Object.keys(normalized).length > 0 ? normalized : null;
}

// Normalize the member's `effective` map into `{ field: { value, source } }` for
// the known run fields. A missing field entry becomes `{ value: null, source:
// null }` so the row renders a stable "not configured / provider default" state
// rather than crashing on an absent key.
function normalizeEffective(effective) {
  const source = isPlainObject(effective) ? effective : {};
  const normalized = {};
  for (const field of TEAM_EFFECTIVE_FIELDS) {
    const entry = isPlainObject(source[field]) ? source[field] : {};
    normalized[field] = {
      value: entry.value ?? null,
      source: stringOrNull(entry.source),
    };
  }
  const toolAccessEntry = isPlainObject(source.tool_access)
    ? source.tool_access
    : {};
  normalized.tool_access = {
    value: normalizeToolAccess(toolAccessEntry.value),
    source: stringOrNull(toolAccessEntry.source),
  };
  // `source` is the most specific level that set any part (override,
  // repository, global_default; null for full access); `error` reports a
  // shared default that cannot apply.
  const rulesEntry = isPlainObject(source.permission_rules)
    ? source.permission_rules
    : {};
  normalized.permission_rules = {
    value: normalizePermissionRules(rulesEntry.value),
    source: stringOrNull(rulesEntry.source),
    parts: isPlainObject(rulesEntry.parts) ? rulesEntry.parts : {},
    error: stringOrNull(rulesEntry.error),
  };
  return normalized;
}

// Normalize the scan report into a render-ready shape: the `clean` flag plus
// findings grouped by type in a stable order. An empty / clean report is the
// normal case (a bare or empty repo), NOT an error — `clean` is true and
// `groups` is empty, and callers must treat that as a healthy project.
export function normalizeScanReport(report) {
  const rawFindings = Array.isArray(report?.findings) ? report.findings : [];
  const findings = rawFindings.map((finding) => ({
    type: asText(finding?.type),
    detail: asText(finding?.detail),
    agent_id: asText(finding?.agent_id),
    source_path: optionalText(finding?.source_path),
  }));

  const groups = FINDING_TYPES.map((type) => ({
    type,
    findings: findings.filter((finding) => finding.type === type),
  })).filter((group) => group.findings.length > 0);

  // The server's `clean` flag is authoritative; fall back to "no findings" only
  // when it is absent so a malformed payload still renders sensibly.
  const clean =
    typeof report?.clean === 'boolean' ? report.clean : findings.length === 0;

  return {
    clean,
    findingCount: findings.length,
    findings,
    groups,
  };
}

// Trim + drop empties from a list-of-strings value (a non-array → []). The shared
// primitive behind auto_load and the whitelist list fields.
export function normalizeStringList(value) {
  if (!Array.isArray(value)) {
    return [];
  }
  return value
    .map((item) => asText(item).trim())
    .filter((item) => item.length > 0);
}

export function stringOrNull(value) {
  return typeof value === 'string' ? value : null;
}

export function optionalText(value) {
  const normalized = asText(value).trim();
  return normalized ? normalized : null;
}
