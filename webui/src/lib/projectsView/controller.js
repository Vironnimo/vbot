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
import { t } from '../i18n.js';
import { createModelCatalogLoader } from '../modelSelection.js';
import { shouldApplyReloadNow } from '../resourceInvalidation.js';
import { rebaseDraft } from '../settingsSave.js';
import {
  emptyScanSkills,
  createProjectEditForm,
  createProjectsState,
  buildManageProjectPayload,
  normalizeScanSkills,
  hasManageChanges,
  normalizeProject,
  projectTeam,
  normalizeScanReport,
  addSkillFolderSource,
  sourceKind,
} from './presentation.js';
import { createProjectDialogs } from './dialogs.js';
import { createProjectList } from './projectList.js';
import { createTeamOverrides } from './teamOverrides.js';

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
  let autoSaveTimer = null;
  let toolAccessOverrideAutoSaveTimer = null;
  // A folder picker needs the Project result alone, even if saving the
  // Team afterwards fails. Only the write that saw the addition can settle it.
  let rejectPendingFolder = null;
  const projects = createProjectList({
    state,
    operations,
    targetProjectId,
    onToast,
    errorText,
    projectReloadCanApply,
    clearSelectedProject,
    selectProject,
  });
  const { selectedProject, loadProjects, flushPendingProjects } = projects;
  const team = createTeamOverrides({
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
  });
  const autosave = createAutosaveParticipant({
    cancelPending() {
      clearAutoSave({ flushPending: false });
      clearToolAccessOverrideAutoSave({ flushPending: false });
    },
    getSnapshot: () => ({
      projectId: state.selectedProjectId,
      project: pendingChanges(),
      toolAccessOverrides: team.pendingOverrideChanges(),
      overrideReset: state.pendingOverrideReset,
    }),
    hasChanges: () =>
      hasManageChanges(pendingChanges()) || team.overrideDraftsHaveChanges(),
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
      return team.savePendingOverrides({ completeOnly: reason === 'auto' });
    },
  });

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
    reconcileSavedProject: projects.reconcileSavedProject,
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

  // Saves belong to the opening visit, even after selecting the same id again.
  function captureSelection() {
    const version = selectionVersion;
    return () => active && version === selectionVersion;
  }

  function resetSelectionState(project = null) {
    selectionVersion += 1;
    rejectPendingFolder = null;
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
    team.resetDrafts();
  }

  // Untouched fields follow the scan; edited ones keep their draft.
  function applyScan(scan) {
    state.activeTeam = projectTeam(scan);
    state.activeSources = scan?.sources ?? [];
    state.shadowedTeam = projectTeam({ team: scan?.shadowed ?? [] });
    state.activeReport = normalizeScanReport(scan?.report);
    state.activeScanSkills = normalizeScanSkills(scan);
    team.syncDrafts();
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

  function projectReloadCanApply() {
    return shouldApplyReloadNow({
      dropdownOpen: modelCatalogLoader.pickerOpen,
      focused:
        state.isAddOpen ||
        Boolean(state.removeConfirmProject) ||
        Boolean(state.rePointProject) ||
        hasManageChanges(pendingChanges()) ||
        team.overrideDraftsHaveChanges(),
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

  async function loadScan(projectId, { refresh = false } = {}) {
    const requestId = ++scanRequestId;
    state.scanLoading = true;
    state.scanRefreshRequested = refresh;
    try {
      const result = await operations.showProject(projectId);
      if (!active || requestId !== scanRequestId) {
        return false;
      }
      projects.adoptScannedProject(result?.project);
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
    const stillSelected = captureSelection();
    let result = { ok: true, error: '' };
    function rejectFolder() {
      if (!stillSelected()) return;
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
    return stillSelected() ? result : { ok: false, error: '' };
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
    const stillSelected = captureSelection();
    state.editSaving = true;
    state.editError = '';
    state.statusMessage = '';
    const submittedForm = JSON.parse(JSON.stringify(state.editForm));
    try {
      const result = await operations.setProject(project.project_id, changes);
      if (!stillSelected()) {
        return false;
      }
      const loaded = await loadProjects({ reload: true });
      if (!stillSelected()) {
        return false;
      }
      const savedProject = normalizeProject(result?.project);
      const scanCurrent = projects.reconcileSavedProject(savedProject, loaded);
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
      applyScan(scanCurrent ? result?.scan : null);
      if (!scanCurrent && selectedProject()) {
        await loadScan(project.project_id);
        if (!stillSelected()) return false;
      }
      return true;
    } catch (error) {
      if (stillSelected()) {
        state.editError = `${t('projects.manage.saveError')} ${errorText(error)}`;
      }
      return false;
    } finally {
      if (stillSelected()) {
        state.editSaving = false;
        flushPendingProjects();
      }
    }
  }

  function destroy() {
    active = false;
    modelCatalogLoader.invalidate();
    projects.destroy();
    scanRequestId += 1;
    clearAutoSave();
    clearToolAccessOverrideAutoSave();
    clearDetect();
  }

  return {
    applyScan,
    autosave,
    cancelRemove,
    canSetOverride: team.canSetOverride,
    clearAutoSave,
    clearToolAccessOverrideAutoSave,
    clearDetect,
    clearMemberOverride: team.clearMemberOverride,
    clearSelectedProject,
    closeAdd,
    closeRePoint,
    confirmRemove,
    destroy,
    invalidateScan,
    initialize,
    resolveProjectId: projects.resolveProjectId,
    isOverrideBusy: team.isOverrideBusy,
    loadCatalogs,
    loadProjects,
    loadScan,
    openAdd,
    openRemove,
    openRePoint,
    overrideDraft: team.overrideDraft,
    pendingChanges,
    pendingOverrideChanges: team.pendingOverrideChanges,
    requestOverrideReset: team.requestOverrideReset,
    flushPendingProjects,
    refreshScan,
    reorderProjects: projects.reorderProjects,
    replaceListField,
    scheduleAutoSave,
    scheduleToolAccessOverrideAutoSave,
    selectProject,
    selectedProject,
    setMemberOverride: team.setMemberOverride,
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
    updateProjectsRefreshToken: projects.updateProjectsRefreshToken,
    updateOverrideDraft: team.updateOverrideDraft,
  };
}
