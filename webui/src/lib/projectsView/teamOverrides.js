import { parseSamplingValue } from '../agentForm.js';
import {
  compactionPolicyErrors,
  normalizeCompactionPolicy,
} from '../compactionPolicy.js';
import { t } from '../i18n.js';
import {
  normalizePermissionRules,
  permissionRulesComplete,
} from '../permissionRules.js';
import { normalizeToolAccess, normalizeToolLoading } from '../toolAccess.js';
import { seedTeamOverrideDraft } from './presentation.js';

// Each Team member's draft, scan baseline and edit versions belong to
// the same Project visit. A write reconciles only its own submitted field.
export function createTeamOverrides({
  state,
  operations,
  selectedProject,
  captureSelection,
  applyScan,
  invalidateScan,
  clearToolAccessOverrideAutoSave,
  flushPendingProjects,
  onToast,
  errorText,
}) {
  const overrideEditVersions = new Map();
  // Keep the baseline as long as its draft, including across scans that
  // temporarily omit the member (for example while a Source is disabled).
  const overrideSeeds = new Map();

  function resetDrafts() {
    overrideEditVersions.clear();
    overrideSeeds.clear();
    state.overrideDrafts = {};
    state.pendingOverrideReset = null;
    state.overrideBusyKey = '';
  }

  function syncDrafts() {
    const drafts = { ...state.overrideDrafts };
    for (const member of state.activeTeam) {
      const previous = overrideSeeds.get(member.agent_id);
      const draft = drafts[member.agent_id];
      const next = seedTeamOverrideDraft(member);
      overrideSeeds.set(member.agent_id, next);
      if (!previous || !draft) {
        drafts[member.agent_id] = { ...next };
        continue;
      }
      const permissionChoiceEdited =
        draft.permission_profile !== previous.permission_profile ||
        JSON.stringify(draft.permission_rules) !==
          JSON.stringify(previous.permission_rules);
      for (const field of Object.keys(next)) {
        if (permissionChoiceEdited && isPermissionChoice(field)) continue;
        if (JSON.stringify(draft[field]) === JSON.stringify(previous[field]))
          draft[field] = next[field];
      }
    }
    state.overrideDrafts = drafts;
  }

  function overrideDraftsHaveChanges() {
    return (
      state.pendingOverrideReset !== null || pendingOverrideChanges().length > 0
    );
  }

  function overrideDraft(agentId) {
    return (
      state.overrideDrafts[agentId] ?? {
        model: '',
        temperature: '',
        top_p: '',
        thinking_effort: '',
        compaction_policy: null,
        tool_access: { mode: 'all' },
        tool_loading: null,
        permission_rules: null,
        permission_profile: null,
        project_memory_enabled: true,
      }
    );
  }

  function updateOverrideDraft(agentId, field, value) {
    const editedFields = isPermissionChoice(field)
      ? ['permission_rules', 'permission_profile']
      : [field];
    for (const name of editedFields) {
      overrideEditVersions.set(
        overrideKey(agentId, name),
        overrideEditVersion(agentId, name) + 1,
      );
    }
    state.overrideDrafts = {
      ...state.overrideDrafts,
      [agentId]: {
        ...overrideDraft(agentId),
        ...(isPermissionChoice(field)
          ? { permission_rules: null, permission_profile: null }
          : {}),
        [field]:
          field === 'tool_loading'
            ? normalizeToolLoading(value)
            : field === 'permission_rules'
              ? normalizePermissionRules(value)
              : value,
      },
    };
    state.editError = '';
    flushPendingProjects();
  }

  function isPermissionChoice(field) {
    return field === 'permission_rules' || field === 'permission_profile';
  }

  function overrideKey(agentId, field) {
    return `${agentId}:${field}`;
  }

  function overrideEditVersion(agentId, field) {
    return overrideEditVersions.get(overrideKey(agentId, field)) ?? 0;
  }

  // Clear is an explicit intent in the same participant as ordinary edits.
  // Its click-time edit version survives a write already running, whose
  // normalization must not count as a newer edit that cancels the reset.
  function requestOverrideReset(agentId, field) {
    if (!selectedProject() || state.pendingOverrideReset) return false;
    state.pendingOverrideReset = {
      agentId,
      field,
      editVersion: overrideEditVersion(agentId, field),
    };
    return true;
  }

  function isOverrideBusy(agentId, field) {
    return state.overrideBusyKey === overrideKey(agentId, field);
  }

  function overrideValueForField(agentId, field) {
    const draft = overrideDraft(agentId);
    if (field === 'model') {
      return draft.model.trim();
    }
    if (field === 'temperature' || field === 'top_p') {
      return parseSamplingValue(field, draft[field]).value;
    }
    if (field === 'compaction_policy') {
      return (
        draft.compaction_policy &&
        normalizeCompactionPolicy(draft.compaction_policy)
      );
    }
    if (field === 'tool_access') {
      return normalizeToolAccess(draft.tool_access);
    }
    if (field === 'tool_loading') {
      return normalizeToolLoading(draft.tool_loading);
    }
    if (field === 'permission_profile') return draft.permission_profile;
    if (field === 'permission_rules') {
      return normalizePermissionRules(draft.permission_rules);
    }
    if (field === 'project_memory_enabled')
      return draft.project_memory_enabled === true;
    return draft.thinking_effort;
  }

  function canSetOverride(agentId, field) {
    if (state.overrideBusyKey) {
      return false;
    }
    const draft = overrideDraft(agentId);
    if (field === 'model') {
      return typeof draft.model === 'string' && draft.model.trim().length > 0;
    }
    if (field === 'temperature' || field === 'top_p') {
      return parseSamplingValue(field, draft[field]).value !== null;
    }
    if (field === 'compaction_policy') {
      return (
        draft.compaction_policy !== null &&
        !compactionPolicyErrors(draft.compaction_policy)
      );
    }
    if (field === 'tool_access') {
      return draft.tool_access !== null;
    }
    if (field === 'tool_loading') {
      return normalizeToolLoading(draft.tool_loading) !== null;
    }
    if (field === 'permission_profile')
      return Boolean(draft.permission_profile);
    if (field === 'permission_rules') {
      return (
        normalizePermissionRules(draft.permission_rules) !== null &&
        permissionRulesComplete(draft.permission_rules)
      );
    }
    if (field === 'project_memory_enabled')
      return typeof draft.project_memory_enabled === 'boolean';
    return typeof draft.thinking_effort === 'string';
  }

  function pendingOverrideChanges({ completeOnly = false } = {}) {
    return state.activeTeam.flatMap((member) => {
      const draft = state.overrideDrafts[member.agent_id];
      if (!draft) return [];
      const saved = seedTeamOverrideDraft(member);
      return Object.keys(saved).flatMap((field) => {
        // Setting either representation clears the other on the server in
        // the same write. Clearing the old one first would briefly widen access.
        if (field === 'permission_rules' && draft.permission_profile) return [];
        if (field === 'permission_profile' && draft.permission_rules) return [];
        if (JSON.stringify(draft[field]) === JSON.stringify(saved[field]))
          return [];
        // Incomplete rules stay dirty for refreshes and navigation, while
        // automatic writes wait until every rule has a pattern.
        if (
          completeOnly &&
          field === 'permission_rules' &&
          !permissionRulesComplete(draft[field])
        )
          return [];
        return [
          {
            agentId: member.agent_id,
            field,
            value: overrideValueForField(member.agent_id, field),
          },
        ];
      });
    });
  }

  async function savePendingOverrides({ completeOnly = false } = {}) {
    clearToolAccessOverrideAutoSave({ flushPending: false });
    const reset = state.pendingOverrideReset;
    if (reset) {
      if (
        !(await clearMemberOverride(
          reset.agentId,
          reset.field,
          reset.editVersion,
        ))
      )
        return false;
      if (state.pendingOverrideReset === reset)
        state.pendingOverrideReset = null;
    }
    // Keep only field identities across awaits. A previous response can
    // update inheritance, and the user can edit a later field meanwhile.
    for (const { agentId, field } of pendingOverrideChanges({ completeOnly })) {
      if (
        (state.pendingOverrideReset?.agentId === agentId &&
          state.pendingOverrideReset.field === field) ||
        !pendingOverrideChanges({ completeOnly }).some(
          (change) => change.agentId === agentId && change.field === field,
        )
      )
        continue;
      if (isClearedOverrideDraft(agentId, field)) {
        if (!(await clearMemberOverride(agentId, field))) return false;
        continue;
      }
      if (!canSetOverride(agentId, field)) {
        state.editError = t('errors.validation');
        return false;
      }
      if (!(await setMemberOverride(agentId, field))) return false;
    }
    return true;
  }

  // An emptied sampling box and On-demand Tools switched off without an
  // explicit Always loaded list mean "no override": saving them clears the
  // override. Switched off with a list, the override keeps the list.
  function isClearedOverrideDraft(agentId, field) {
    const draft = overrideDraft(agentId);
    if (field === 'tool_loading') {
      return normalizeToolLoading(draft.tool_loading) === null;
    }
    if (field === 'permission_profile') return !draft.permission_profile;
    // No own rules: the member inherits every part again.
    if (field === 'permission_rules') {
      return normalizePermissionRules(draft.permission_rules) === null;
    }
    return (
      (field === 'temperature' || field === 'top_p') &&
      String(draft[field] ?? '').trim() === ''
    );
  }

  // A save or reset advances the scan's baseline, but the edited field may
  // already hold a newer value. Capture it before applyScan: a newer value
  // equal to the old baseline would otherwise look untouched there.
  function applyOverrideScan(scan, agentId, field, editVersion) {
    invalidateScan();
    const before = state.overrideDrafts[agentId] ?? {};
    const fields = isPermissionChoice(field)
      ? ['permission_rules', 'permission_profile']
      : [field];
    const latest = Object.fromEntries(
      fields.map((name) => [name, before[name]]),
    );
    const hasNewerEdit = overrideEditVersion(agentId, field) !== editVersion;
    applyScan(scan);
    const member = state.activeTeam.find((entry) => entry.agent_id === agentId);
    if (!member || !state.overrideDrafts[agentId]) return;
    const saved = seedTeamOverrideDraft(member);
    state.overrideDrafts = {
      ...state.overrideDrafts,
      [agentId]: {
        ...state.overrideDrafts[agentId],
        ...Object.fromEntries(
          fields.map((name) => [
            name,
            hasNewerEdit ? latest[name] : saved[name],
          ]),
        ),
      },
    };
  }

  async function setMemberOverride(agentId, field, explicitValue = undefined) {
    const project = selectedProject();
    if (
      !project ||
      state.overrideBusyKey ||
      (explicitValue === undefined && !canSetOverride(agentId, field))
    ) {
      return false;
    }
    return commitMemberOverride({
      action: 'set',
      projectId: project.project_id,
      agentId,
      field,
      editVersion: overrideEditVersion(agentId, field),
      explicitValue,
    });
  }

  async function clearMemberOverride(
    agentId,
    field,
    editVersion = overrideEditVersion(agentId, field),
  ) {
    const project = selectedProject();
    if (!project || state.overrideBusyKey) {
      return false;
    }
    if (field === 'tool_access') {
      clearToolAccessOverrideAutoSave({ flushPending: false });
    }
    return commitMemberOverride({
      action: 'clear',
      projectId: project.project_id,
      agentId,
      field,
      editVersion,
    });
  }

  async function commitMemberOverride({
    action,
    projectId,
    agentId,
    field,
    editVersion,
    explicitValue,
  }) {
    const stillSelected = captureSelection();
    state.overrideBusyKey = overrideKey(agentId, field);
    state.editError = '';
    try {
      const result =
        action === 'clear'
          ? await operations.clearOverride(projectId, agentId, field)
          : await operations.setOverride(
              projectId,
              agentId,
              field,
              explicitValue === undefined
                ? overrideValueForField(agentId, field)
                : explicitValue,
            );
      if (!stillSelected()) return false;
      applyOverrideScan(result?.scan, agentId, field, editVersion);
      if (action === 'clear') {
        onToast({
          title: t('projects.team.overrideCleared'),
          variant: 'success',
        });
      }
      return true;
    } catch (error) {
      if (stillSelected()) {
        const title =
          action === 'clear'
            ? t('projects.team.overrideClearError')
            : t('projects.team.overrideError');
        onToast({
          title: `${title} ${errorText(error)}`,
          variant: 'error',
          sticky: true,
        });
      }
      return false;
    } finally {
      if (stillSelected()) {
        state.overrideBusyKey = '';
        flushPendingProjects();
      }
    }
  }

  return {
    resetDrafts,
    syncDrafts,
    overrideDraft,
    updateOverrideDraft,
    overrideDraftsHaveChanges,
    requestOverrideReset,
    pendingOverrideChanges,
    savePendingOverrides,
    canSetOverride,
    isOverrideBusy,
    setMemberOverride,
    clearMemberOverride,
  };
}
