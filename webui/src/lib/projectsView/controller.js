import {
  addProject as requestAddProject,
  clearOverride as requestClearOverride,
  detectProject as requestDetectProject,
  getSettings,
  listConnections,
  listModels,
  listProjects,
  listTools,
  removeProject as requestRemoveProject,
  reorderProjects as requestReorderProjects,
  setOverride as requestSetOverride,
  setProject as requestSetProject,
  showProject,
} from '../api.js';
import { createAutosaveParticipant, scheduleAutosave } from '../autosave.js';
import { parseSamplingValue } from '../agentForm.js';
import {
  compactionPolicyErrors,
  normalizeCompactionPolicy,
} from '../compactionPolicy.js';
import { t } from '../i18n.js';
import { createModelCatalogLoader } from '../modelSelection.js';
import { shouldApplyReloadNow } from '../resourceInvalidation.js';
import { rebaseDraft } from '../settingsSave.js';
import {
  normalizePermissionRules,
  permissionRulesComplete,
} from '../permissionRules.js';
import { normalizeToolAccess, normalizeToolLoading } from '../toolAccess.js';
import {
  emptyScanSkills,
  createProjectEditForm,
  createProjectsState,
  buildManageProjectPayload,
  normalizeScanSkills,
  hasManageChanges,
  normalizeProject,
  normalizeProjects,
  projectTeam,
  seedTeamOverrideDraft,
  normalizeScanReport,
  addSkillFolderSource,
  sourceKind,
} from './presentation.js';
import { createProjectDialogs } from './dialogs.js';

const PROJECT_AUTO_SAVE_DEBOUNCE_MS = 800;

const TOOL_ACCESS_OVERRIDE_AUTO_SAVE_DEBOUNCE_MS = 800;

const PROJECT_DETECT_DEBOUNCE_MS = 500;

function defaultProjectOperations() {
  return {
    addProject: requestAddProject,
    clearOverride: requestClearOverride,
    detectProject: requestDetectProject,
    getSettings,
    listConnections,
    listModels,
    listProjects,
    listTools,
    removeProject: requestRemoveProject,
    reorderProjects: requestReorderProjects,
    setOverride: requestSetOverride,
    setProject: requestSetProject,
    showProject,
  };
}

// Own Project management end-to-end. The Svelte view renders this state and
// forwards user intents; it does not know RPC ordering, stale-response rules,
// mutation reconciliation, catalog swap timing, or error ownership.
export function createProjectsController({
  state = createProjectsState(),
  operations = defaultProjectOperations(),
  autoSaveDelayMs = PROJECT_AUTO_SAVE_DEBOUNCE_MS,
  toolAccessOverrideAutoSaveDelayMs = TOOL_ACCESS_OVERRIDE_AUTO_SAVE_DEBOUNCE_MS,
  detectDelayMs = PROJECT_DETECT_DEBOUNCE_MS,
  // The Project a list load shows when it is listed (the view's place),
  // before the current selection and the first Project.
  targetProjectId = () => '',
  onProjectSelected = () => {},
  // The add dialog created this Project and selected it.
  onProjectAdded = () => {},
  onToast = () => {},
} = {}) {
  let active = true;
  let listRequestId = 0;
  let scanRequestId = 0;
  let toolRequestId = 0;
  const modelCatalogLoader = createModelCatalogLoader({
    listModels: operations.listModels,
    listConnections: operations.listConnections,
    applyCatalogs({ models, connections }) {
      state.availableModels = models;
      state.availableConnections = connections;
    },
  });
  let selectionVersion = 0;
  const overrideEditVersions = new Map();
  // Keep the baseline as long as its draft, including across scans that
  // temporarily omit the member (for example while a Source is disabled).
  const overrideSeeds = new Map();
  let autoSaveTimer = null;
  let toolAccessOverrideAutoSaveTimer = null;
  // A folder picker needs the Project result alone, even if saving the
  // Team afterwards fails. Only the write that saw the addition can settle it.
  let rejectPendingFolder = null;
  const autosave = createAutosaveParticipant({
    cancelPending() {
      clearAutoSave({ flushPending: false });
      clearToolAccessOverrideAutoSave({ flushPending: false });
    },
    getSnapshot: () => ({
      projectId: state.selectedProjectId,
      project: pendingChanges(),
      toolAccessOverrides: pendingOverrideChanges(),
      overrideReset: state.pendingOverrideReset,
    }),
    hasChanges: () =>
      hasManageChanges(pendingChanges()) || overrideDraftsHaveChanges(),
    async save(reason) {
      const rejectFolder = rejectPendingFolder;
      if (!active || (reason === 'folder' && !rejectFolder)) return true;
      rejectPendingFolder = null;
      if (
        hasManageChanges(pendingChanges()) &&
        !(await saveSelectedProject())
      ) {
        rejectFolder?.();
        return false;
      }
      return savePendingOverrides({ completeOnly: reason === 'auto' });
    },
  });

  let pendingProjectList = null;
  // The order revision of the latest loaded list, applied with that list.
  let latestOrderRevision = 0;
  // A drag of the Project list is under way; list reloads wait for its end.
  let reorderDragActive = false;
  const {
    clearDetect,
    openAdd,
    closeAdd,
    updateAddField,
    toggleAddSsh,
    toggleRePointSsh,
    submitAdd,
    openRemove,
    cancelRemove,
    confirmRemove,
    openRePoint,
    closeRePoint,
    submitRePoint,
  } = createProjectDialogs({
    state,
    operations,
    detectDelayMs,
    isActive: () => active,
    errorText,
    clearSelectedProject,
    selectProject,
    onProjectAdded,
    flushPendingProjects,
    loadProjects,
  });

  function errorText(error) {
    if (typeof error?.message === 'string' && error.message.trim()) {
      return error.message.trim();
    }
    if (typeof error === 'string' && error.trim()) {
      return error.trim();
    }
    return t('common.unknown');
  }

  function selectedProject() {
    return (
      state.projects.find(
        (project) => project.project_id === state.selectedProjectId,
      ) ?? null
    );
  }

  function pendingChanges() {
    const project = selectedProject();
    if (!project) {
      return {};
    }
    return buildManageProjectPayload(
      {
        display_name: state.editForm.display_name,
        default_agent: state.editForm.default_agent,
        default_model: state.editForm.default_model,
        sources: state.editForm.sources,
        model_mappings: state.editForm.model_mappings,
        default_temperature: state.editForm.default_temperature,
        default_top_p: state.editForm.default_top_p,
        default_thinking_effort: state.editForm.default_thinking_effort,
        auto_instructions: state.editForm.auto_instructions,
        auto_load: state.editForm.auto_load,
        folder_instructions: state.editForm.folder_instructions,
        memory_enabled: state.editForm.memory_enabled,
        context_commands: state.editForm.context_commands,
        skills_project_disabled: state.editForm.skills_project_disabled,
      },
      project,
    );
  }

  function resetSelectionState(project = null) {
    selectionVersion += 1;
    rejectPendingFolder = null;
    overrideEditVersions.clear();
    overrideSeeds.clear();
    clearToolAccessOverrideAutoSave({ flushPending: false });
    state.editForm = createProjectEditForm(project);
    state.autoLoadDraft = '';
    state.editError = '';
    state.editSaving = false;
    state.activeTeam = [];
    state.activeReport = null;
    state.activeSources = [];
    state.shadowedTeam = [];
    state.activeScanSkills = emptyScanSkills();
    state.expandedMembers = {};
    state.overrideDrafts = {};
    state.pendingOverrideReset = null;
    state.overrideBusyKey = '';
  }

  // Untouched fields follow the scan; edited ones keep their draft.
  function applyScan(scan) {
    state.activeTeam = projectTeam(scan);
    state.activeSources = scan?.sources ?? [];
    state.shadowedTeam = projectTeam({ team: scan?.shadowed ?? [] });
    state.activeReport = normalizeScanReport(scan?.report);
    state.activeScanSkills = normalizeScanSkills(scan);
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

  function clearSelectedProject() {
    invalidateScan();
    state.selectedProjectId = '';
    onProjectSelected('');
    resetSelectionState();
  }

  function selectProject(projectId, scan = null) {
    invalidateScan();
    const project =
      state.projects.find((item) => item.project_id === projectId) ?? null;
    state.selectedProjectId = projectId;
    onProjectSelected(projectId);
    resetSelectionState(project);
    if (!project) return;
    if (scan) {
      applyScan(scan);
      return;
    }
    void loadScan(projectId);
  }

  function overrideDraftsHaveChanges() {
    return (
      state.pendingOverrideReset !== null || pendingOverrideChanges().length > 0
    );
  }

  function projectReloadCanApply() {
    return shouldApplyReloadNow({
      dropdownOpen: modelCatalogLoader.pickerOpen,
      focused:
        state.isAddOpen ||
        Boolean(state.removeConfirmProject) ||
        Boolean(state.rePointProject) ||
        hasManageChanges(pendingChanges()) ||
        overrideDraftsHaveChanges(),
      savePending:
        reorderDragActive ||
        state.reorderingProjects ||
        autoSaveTimer !== null ||
        toolAccessOverrideAutoSaveTimer !== null ||
        state.addingProject ||
        state.editSaving ||
        Boolean(state.overrideBusyKey) ||
        Boolean(state.removingProjectId) ||
        state.rePointing,
    });
  }

  function publishProjectList({ projects, incomplete }) {
    pendingProjectList = null;
    state.projects = projects;
    state.projectsIncomplete = incomplete;
    state.orderRevision = latestOrderRevision;
    state.projectsLoaded = true;
  }

  function resolveProjectId(preferred) {
    return (
      [preferred, state.selectedProjectId].find(
        (id) =>
          id &&
          (state.projectsIncomplete ||
            state.projects.some((row) => row.project_id === id)),
      ) ??
      state.projects[0]?.project_id ??
      ''
    );
  }

  function sameProjectLocation(previous, next) {
    return (
      previous &&
      next &&
      previous.project_id === next.project_id &&
      previous.cwd === next.cwd &&
      previous.ssh_directory?.host === next.ssh_directory?.host
    );
  }

  function applyProjectList(list) {
    const previous = selectedProject();
    const autoLoadDraft = state.autoLoadDraft;
    publishProjectList(list);
    const projectId = resolveProjectId(targetProjectId());
    if (projectId) {
      const expandedMembers =
        projectId === state.selectedProjectId ? state.expandedMembers : {};
      selectProject(projectId);
      state.expandedMembers = expandedMembers;
      // A typed additional file is only a path draft until Enter. A list
      // refresh may keep it only for the repository it belongs to.
      if (sameProjectLocation(previous, selectedProject()))
        state.autoLoadDraft = autoLoadDraft;
    } else {
      clearSelectedProject();
    }
  }

  function flushPendingProjects() {
    if (!active || !pendingProjectList || !projectReloadCanApply()) {
      return false;
    }
    applyProjectList(pendingProjectList);
    return true;
  }

  async function loadProjects({ reload = false } = {}) {
    const requestId = ++listRequestId;
    pendingProjectList = null;
    state.loadingProjects = true;
    state.listError = '';
    try {
      const result = await operations.listProjects();
      if (!active || requestId !== listRequestId) {
        return false;
      }
      const list = {
        projects: normalizeProjects(result?.projects),
        incomplete: result?.incomplete === true,
      };
      latestOrderRevision = Number.isInteger(result?.order_revision)
        ? result.order_revision
        : 0;
      if (reload && !projectReloadCanApply()) {
        pendingProjectList = list;
      } else {
        applyProjectList(list);
      }
      return true;
    } catch (error) {
      if (!active || requestId !== listRequestId) {
        return false;
      }
      state.listError = `${t('projects.loadError')} ${errorText(error)}`;
      return false;
    } finally {
      if (active && requestId === listRequestId) {
        state.loadingProjects = false;
      }
    }
  }

  // Opening or rescanning a Project can discover and persist new Sources.
  // Keep the editor and its saved baseline in step with the scan, including
  // any Sources appended while the user was editing the ordered list.
  function adoptScannedProject(record) {
    const current = selectedProject();
    if (state.editSaving || !sameProjectLocation(current, record)) return;
    const fresh = normalizeProject(record);
    current.cwd_exists = fresh.cwd_exists;
    current.instruction_status = fresh.instruction_status;
    const previous = JSON.stringify(current.sources);
    if (JSON.stringify(fresh.sources) === previous) return;
    const draft = state.editForm.sources;
    if (JSON.stringify(draft) === previous) {
      state.editForm.sources = fresh.sources.map((source) => ({ ...source }));
    } else {
      const known = new Set(
        [...current.sources, ...draft].map((source) => source.id),
      );
      for (const source of fresh.sources) {
        if (!known.has(source.id)) draft.push({ ...source });
      }
    }
    current.sources = fresh.sources;
  }

  async function loadScan(projectId, { refresh = false } = {}) {
    const requestId = ++scanRequestId;
    state.scanLoading = true;
    state.scanRefreshRequested = refresh;
    try {
      const result = await operations.showProject(projectId);
      if (!active || requestId !== scanRequestId) {
        return false;
      }
      adoptScannedProject(result?.project);
      applyScan(result?.scan ?? null);
      return true;
    } catch (error) {
      if (!active || requestId !== scanRequestId) {
        return false;
      }
      state.editError = `${t('projects.loadError')} ${errorText(error)}`;
      return false;
    } finally {
      if (active && requestId === scanRequestId) {
        state.scanLoading = false;
        state.scanRefreshRequested = false;
      }
    }
  }

  function invalidateScan() {
    scanRequestId += 1;
    state.scanLoading = false;
    state.scanRefreshRequested = false;
  }

  async function loadGlobalDefaults() {
    try {
      const result = await operations.getSettings();
      if (!active) {
        return;
      }
      const defaults = result?.defaults?.agent;
      state.globalAgentDefaults =
        defaults && typeof defaults === 'object' ? defaults : {};
      state.globalCompactionPolicy = result?.compaction ?? null;
    } catch {
      if (active) {
        state.globalAgentDefaults = {};
        state.globalCompactionPolicy = null;
      }
    }
  }

  async function loadCatalogs() {
    const requestId = ++toolRequestId;
    // The two catalogs can fail independently. A failed Model read keeps
    // the previous choices, and unavailable Tools leave the editor empty.
    const [, toolsResult] = await Promise.allSettled([
      modelCatalogLoader.load(),
      operations.listTools(),
    ]);
    if (!active || requestId !== toolRequestId) return;
    state.toolCatalog =
      toolsResult.status === 'fulfilled' &&
      Array.isArray(toolsResult.value?.tools)
        ? toolsResult.value.tools
        : [];
  }

  function trackModelDropdownOpen(open) {
    modelCatalogLoader.trackPickerOpen(open);
    flushPendingProjects();
  }

  function updateModelsRefreshToken(token) {
    if (state.lastModelsRefreshToken === null) {
      state.lastModelsRefreshToken = token;
      return;
    }
    if (token !== state.lastModelsRefreshToken) {
      state.lastModelsRefreshToken = token;
      modelCatalogLoader.invalidate();
      void loadCatalogs();
    }
  }

  function updateProjectsRefreshToken(token) {
    if (state.lastProjectsRefreshToken === null) {
      state.lastProjectsRefreshToken = token;
      return null;
    }
    if (token !== state.lastProjectsRefreshToken) {
      state.lastProjectsRefreshToken = token;
      return loadProjects({ reload: true });
    }
    return null;
  }

  // Store the user's Project order. The list shows it at once; a refused
  // order (another window changed the list or order) reloads the list.
  async function reorderProjects(projectIds) {
    const byId = new Map(
      state.projects.map((project) => [project.project_id, project]),
    );
    if (
      state.reorderingProjects ||
      projectIds.length !== state.projects.length ||
      projectIds.some((projectId) => !byId.has(projectId))
    ) {
      return;
    }
    const previous = state.projects;
    state.projects = projectIds.map((projectId) => byId.get(projectId));
    state.reorderingProjects = true;
    try {
      const result = await operations.reorderProjects(
        projectIds,
        state.orderRevision,
      );
      if (!active) return;
      if (Number.isInteger(result?.order_revision)) {
        state.orderRevision = result.order_revision;
        // A list captured before this write cannot replace its order or be
        // published with the revision of this response.
        if (
          state.loadingProjects ||
          (pendingProjectList && latestOrderRevision < result.order_revision)
        ) {
          void loadProjects({ reload: true });
        }
      }
    } catch (error) {
      if (!active) return;
      state.projects = previous;
      onToast({
        title: `${t('projects.order.saveError')} ${errorText(error)}`,
        variant: 'error',
      });
      pendingProjectList = null;
      void loadProjects({ reload: true });
    } finally {
      if (active) {
        state.reorderingProjects = false;
        flushPendingProjects();
      }
    }
  }

  function setReorderDragActive(dragActive) {
    reorderDragActive = dragActive;
    if (!dragActive) {
      flushPendingProjects();
    }
  }

  async function initialize(preferredProjectId = '') {
    state.selectedProjectId = preferredProjectId;
    await Promise.all([loadCatalogs(), loadGlobalDefaults(), loadProjects()]);
  }

  function clearAutoSave({ flushPending = true } = {}) {
    if (autoSaveTimer !== null) {
      autoSaveTimer();
      autoSaveTimer = null;
    }
    if (flushPending) {
      flushPendingProjects();
    }
  }

  function clearToolAccessOverrideAutoSave({ flushPending = true } = {}) {
    if (toolAccessOverrideAutoSaveTimer !== null) {
      toolAccessOverrideAutoSaveTimer();
      toolAccessOverrideAutoSaveTimer = null;
    }
    if (flushPending) {
      flushPendingProjects();
    }
  }

  function scheduleAutoSave(save) {
    clearAutoSave();
    autoSaveTimer = scheduleAutosave(() => {
      autoSaveTimer = null;
      if (active) {
        void save();
      }
    }, autoSaveDelayMs);
  }

  function scheduleToolAccessOverrideAutoSave(save) {
    clearToolAccessOverrideAutoSave();
    toolAccessOverrideAutoSaveTimer = scheduleAutosave(() => {
      toolAccessOverrideAutoSaveTimer = null;
      if (active) {
        void save();
      }
    }, toolAccessOverrideAutoSaveDelayMs);
  }

  async function refreshScan() {
    if (!state.selectedProjectId || state.scanLoading) {
      return;
    }
    await loadScan(state.selectedProjectId, { refresh: true });
  }

  function updateEditField(field, value) {
    state.editForm[field] = value;
    state.editError = '';
  }

  // An added Skill folder saves at once, after a save already running: the
  // server checks that it exists and is no Source yet. A refused folder
  // leaves the list again, and its reason is returned for the folder field
  // instead of the page banner.
  async function addSkillFolders(paths) {
    const before = state.editForm.sources;
    const next = paths.reduceRight(
      (sources, path) =>
        addSkillFolderSource(sources, path, (source) =>
          sourceKind(source, state.activeSources),
        ),
      before,
    );
    if (next === before) return { ok: false, error: '' };
    const previous = JSON.stringify(before);
    const added = JSON.stringify(next);
    const selection = selectionVersion;
    let result = { ok: true, error: '' };
    function rejectFolder() {
      if (!active || selection !== selectionVersion) return;
      result = { ok: false, error: state.editError };
      if (JSON.stringify(state.editForm.sources) === added) {
        state.editForm.sources = JSON.parse(previous);
        state.editError = '';
      }
    }
    rejectPendingFolder = rejectFolder;
    updateEditField('sources', next);
    await autosave.runSave('folder');
    if (rejectPendingFolder === rejectFolder) rejectPendingFolder = null;
    return active && selection === selectionVersion
      ? result
      : { ok: false, error: '' };
  }

  function moveAutoLoadEntry(from, to) {
    const files = state.editForm.auto_load;
    if (
      state.editSaving ||
      !Number.isInteger(from) ||
      !Number.isInteger(to) ||
      from < 0 ||
      to < 0 ||
      from >= files.length ||
      to >= files.length ||
      from === to
    ) {
      return false;
    }
    const next = [...files];
    const [file] = next.splice(from, 1);
    next.splice(to, 0, file);
    updateEditField('auto_load', next);
    return true;
  }

  function replaceListField(field, values) {
    state.editForm[field] = [...values];
    state.editError = '';
  }

  async function saveSelectedProject() {
    const project = selectedProject();
    if (!project || state.editSaving) {
      return false;
    }
    const changes = pendingChanges();
    if (changes === null) return false;
    if (!hasManageChanges(changes)) {
      return true;
    }
    clearAutoSave({ flushPending: false });
    const selection = selectionVersion;
    state.editSaving = true;
    state.editError = '';
    state.statusMessage = '';
    const submittedForm = JSON.parse(JSON.stringify(state.editForm));
    try {
      const result = await operations.setProject(project.project_id, changes);
      if (!active || selection !== selectionVersion) {
        return false;
      }
      await loadProjects({ reload: true });
      if (!active || selection !== selectionVersion) {
        return false;
      }
      const savedProject = normalizeProject(result?.project);
      if (pendingProjectList) {
        publishProjectList(pendingProjectList);
      } else if (savedProject.project_id) {
        state.projects = state.projects.map((candidate) =>
          candidate.project_id === savedProject.project_id
            ? savedProject
            : candidate,
        );
      }
      // Preserve only fields edited during the request. Keeping the entire
      // old form would turn untouched values from before this refresh into
      // pending edits and revert another writer on the next autosave.
      state.editForm = rebaseDraft(
        state.editForm,
        submittedForm,
        createProjectEditForm(selectedProject() ?? savedProject),
        { draftWins: true },
      ).value;
      invalidateScan();
      applyScan(result?.scan);
      return true;
    } catch (error) {
      if (active && selection === selectionVersion) {
        state.editError = `${t('projects.manage.saveError')} ${errorText(error)}`;
      }
      return false;
    } finally {
      if (active && selection === selectionVersion) {
        state.editSaving = false;
        flushPendingProjects();
      }
    }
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
    const selection = selectionVersion;
    const editVersion = overrideEditVersion(agentId, field);
    state.overrideBusyKey = overrideKey(agentId, field);
    state.editError = '';
    try {
      const result = await operations.setOverride(
        project.project_id,
        agentId,
        field,
        explicitValue === undefined
          ? overrideValueForField(agentId, field)
          : explicitValue,
      );
      if (!active || selection !== selectionVersion) {
        return false;
      }
      applyOverrideScan(result?.scan, agentId, field, editVersion);
      return true;
    } catch (error) {
      if (active && selection === selectionVersion) {
        onToast({
          title: `${t('projects.team.overrideError')} ${errorText(error)}`,
          variant: 'error',
          sticky: true,
        });
      }
      return false;
    } finally {
      if (active && selection === selectionVersion) {
        state.overrideBusyKey = '';
        flushPendingProjects();
      }
    }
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
    const selection = selectionVersion;
    state.overrideBusyKey = overrideKey(agentId, field);
    state.editError = '';
    try {
      const result = await operations.clearOverride(
        project.project_id,
        agentId,
        field,
      );
      if (!active || selection !== selectionVersion) {
        return false;
      }
      applyOverrideScan(result?.scan, agentId, field, editVersion);
      onToast({
        title: t('projects.team.overrideCleared'),
        variant: 'success',
      });
      return true;
    } catch (error) {
      if (active && selection === selectionVersion) {
        onToast({
          title: `${t('projects.team.overrideClearError')} ${errorText(error)}`,
          variant: 'error',
          sticky: true,
        });
      }
      return false;
    } finally {
      if (active && selection === selectionVersion) {
        state.overrideBusyKey = '';
        flushPendingProjects();
      }
    }
  }

  function destroy() {
    active = false;
    modelCatalogLoader.invalidate();
    listRequestId += 1;
    scanRequestId += 1;
    pendingProjectList = null;
    clearAutoSave();
    clearToolAccessOverrideAutoSave();
    clearDetect();
  }

  return {
    applyScan,
    autosave,
    cancelRemove,
    canSetOverride,
    clearAutoSave,
    clearToolAccessOverrideAutoSave,
    clearDetect,
    clearMemberOverride,
    clearSelectedProject,
    closeAdd,
    closeRePoint,
    confirmRemove,
    destroy,
    invalidateScan,
    initialize,
    resolveProjectId,
    isOverrideBusy,
    loadCatalogs,
    loadProjects,
    loadScan,
    openAdd,
    openRemove,
    openRePoint,
    overrideDraft,
    pendingChanges,
    pendingOverrideChanges,
    requestOverrideReset,
    flushPendingProjects,
    refreshScan,
    reorderProjects,
    replaceListField,
    scheduleAutoSave,
    scheduleToolAccessOverrideAutoSave,
    selectProject,
    selectedProject,
    setMemberOverride,
    setReorderDragActive,
    state,
    submitAdd,
    submitRePoint,
    trackModelDropdownOpen,
    updateAddField,
    toggleAddSsh,
    toggleRePointSsh,
    updateEditField,
    addSkillFolders,
    moveAutoLoadEntry,
    updateModelsRefreshToken,
    updateProjectsRefreshToken,
    updateOverrideDraft,
  };
}
