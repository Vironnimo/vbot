import { permanentDeleteNotice } from '../archiveView.js';
import { t } from '../i18n.js';
import { sshSetupError } from '../sshSetup.js';
import {
  createProjectAddForm,
  buildAddProjectPayload,
  normalizeDetectResult,
  buildRePointPayload,
  hasProjectLocation,
  normalizeProject,
} from './presentation.js';

const PROJECT_BUSY_CODE = 'project_busy';

const PROJECT_IN_USE_CODE = 'project_in_use';

// Internal add/remove/re-point workflows share the Project controller lifecycle.
export function createProjectDialogs({
  state,
  operations,
  detectDelayMs,
  isActive,
  errorText,
  clearSelectedProject,
  selectProject,
  onProjectAdded,
  flushPendingProjects,
  loadProjects,
}) {
  let addSshDraft;
  let rePointSshDraft;
  let detectTimer = null;
  let detectGeneration = 0;

  function clearDetect() {
    detectGeneration += 1;
    if (detectTimer !== null) {
      clearTimeout(detectTimer);
      detectTimer = null;
    }
  }

  function scheduleDetect(cwd, onResult) {
    clearDetect();
    const generation = detectGeneration;
    const path = typeof cwd === 'string' ? cwd.trim() : '';
    if (!path) {
      onResult(null, path);
      return;
    }
    detectTimer = setTimeout(async () => {
      detectTimer = null;
      try {
        const result = await operations.detectProject(path);
        if (isActive() && generation === detectGeneration) {
          onResult(normalizeDetectResult(result), path);
        }
      } catch {
        if (isActive() && generation === detectGeneration) {
          onResult(null, path);
        }
      }
    }, detectDelayMs);
  }

  function openAdd() {
    clearDetect();
    addSshDraft = { host: '', path: '' };
    state.addForm = createProjectAddForm();
    state.addError = '';
    state.addDetect = null;
    state.isAddOpen = true;
  }

  function closeAdd() {
    if (state.addingProject) {
      return;
    }
    state.isAddOpen = false;
    state.addError = '';
    clearDetect();
    flushPendingProjects();
  }

  function toggleAddSsh(enabled) {
    if (state.addForm.ssh_directory) addSshDraft = state.addForm.ssh_directory;
    updateAddField('ssh_directory', enabled ? addSshDraft : null);
  }

  function toggleRePointSsh(enabled) {
    if (state.rePointSshDirectory) rePointSshDraft = state.rePointSshDirectory;
    state.rePointSshDirectory = enabled ? rePointSshDraft : null;
    state.rePointError = '';
  }

  function updateAddField(field, value) {
    state.addForm[field] = value;
    state.addError = '';
    if (field === 'ssh_directory') {
      clearDetect();
      state.addDetect = null;
      if (value !== null) return;
      field = 'cwd';
      value = state.addForm.cwd;
    }
    if (field !== 'cwd' || state.addForm.ssh_directory) return;
    state.addDetect = null;
    scheduleDetect(value, (result, detectedCwd) => {
      if (!state.isAddOpen || state.addForm.cwd.trim() !== detectedCwd) {
        return;
      }
      state.addDetect = result;
    });
  }

  async function submitAdd() {
    if (!hasProjectLocation(state.addForm.cwd, state.addForm.ssh_directory)) {
      state.addError = state.addForm.ssh_directory
        ? t('computers.missingSshLocation')
        : t('projects.add.missingCwd');
      return;
    }
    state.addingProject = true;
    state.addError = '';
    state.statusMessage = '';
    try {
      const { cwd, ssh_directory, display_name } = state.addForm;
      const payload = buildAddProjectPayload({
        cwd,
        ssh_directory,
        display_name,
      });
      const result = await operations.addProject(payload);
      if (!isActive()) {
        return;
      }
      const project = normalizeProject(result?.project);
      state.statusMessage = t('projects.add.success');
      clearDetect();
      // The list read replaces the editor. Keep the dialog in place until
      // the new selection is ready, so typing cannot reach the old form.
      const loaded = await loadProjects();
      if (isActive()) {
        // A failed or partial list cannot disprove a confirmed add. Use the
        // mutation's record and scan, without claiming a complete list.
        if (
          (!loaded || state.projectsIncomplete) &&
          !state.projects.some((row) => row.project_id === project.project_id)
        ) {
          state.projects = [...state.projects, project];
          state.projectsLoaded = true;
          state.projectsIncomplete = true;
        }
        selectProject(project.project_id, result?.scan);
        state.isAddOpen = false;
        state.addForm = createProjectAddForm();
        state.addDetect = null;
        onProjectAdded(project.project_id);
      }
    } catch (error) {
      if (isActive()) {
        state.addError =
          (state.addForm.ssh_directory && sshSetupError(error)) ||
          `${t('projects.add.error')} ${errorText(error)}`;
      }
    } finally {
      if (isActive()) {
        state.addingProject = false;
        flushPendingProjects();
      }
    }
  }

  function openRemove(project) {
    state.removeConfirmProject = project;
    state.copyRootedAgentIdentityFiles = false;
    state.removePermanently = false;
  }

  function cancelRemove() {
    state.removeConfirmProject = null;
    flushPendingProjects();
  }

  function removeErrorText(error) {
    if (error?.code === PROJECT_BUSY_CODE) {
      return t('projects.remove.busy');
    }
    if (error?.code === PROJECT_IN_USE_CODE) {
      return t('projects.remove.inUse');
    }
    return `${t('projects.remove.error')} ${errorText(error)}`;
  }

  async function confirmRemove() {
    const project = state.removeConfirmProject;
    state.removeConfirmProject = null;
    if (!project) {
      flushPendingProjects();
      return;
    }
    // Opening a second confirmation resets both choices while this runs.
    const { copyRootedAgentIdentityFiles, removePermanently } = state;
    state.removingProjectId = project.project_id;
    state.statusMessage = '';
    state.listError = '';
    state.editError = '';
    try {
      const result = await operations.removeProject(project.project_id, {
        copyRootedAgentIdentityFiles,
        permanent: removePermanently,
      });
      if (!isActive()) {
        return;
      }
      state.projects = state.projects.filter(
        (candidate) => candidate.project_id !== project.project_id,
      );
      if (state.selectedProjectId === project.project_id)
        clearSelectedProject();
      const affectedCount = Array.isArray(result?.affected_agent_ids)
        ? result.affected_agent_ids.length
        : 0;
      const copyState = copyRootedAgentIdentityFiles
        ? t('projects.remove.filesCopied')
        : t('projects.remove.filesNotCopied');
      const removed = !removePermanently
        ? t('projects.remove.archived')
        : permanentDeleteNotice(result, t('projects.remove.deletedPermanently'))
            .text;
      const reset =
        affectedCount === 0
          ? ''
          : affectedCount === 1
            ? t('projects.remove.resetOneAgent', { copyState })
            : t('projects.remove.resetManyAgents', {
                count: affectedCount,
                copyState,
              });
      state.statusMessage = [removed, reset].filter(Boolean).join(' ');
      // Another Project can be edited while either the removal or the
      // following list read runs. Defer replacing its draft in both cases.
      await loadProjects({ reload: true });
    } catch (error) {
      if (!isActive()) {
        return;
      }
      const message = removeErrorText(error);
      if (state.selectedProjectId === project.project_id) {
        state.editError = message;
      } else {
        state.listError = message;
      }
    } finally {
      if (isActive()) {
        state.removingProjectId = '';
        flushPendingProjects();
      }
    }
  }

  function openRePoint(project) {
    state.rePointProject = project;
    rePointSshDraft = { host: '', path: '' };
    state.rePointCwd = '';
    state.rePointSshDirectory = project.ssh_directory
      ? { ...project.ssh_directory }
      : null;
    state.rePointError = '';
  }

  function closeRePoint() {
    if (state.rePointing) {
      return;
    }
    state.rePointProject = null;
    state.rePointError = '';
    flushPendingProjects();
  }

  async function submitRePoint() {
    if (!state.rePointProject) {
      return;
    }
    if (!hasProjectLocation(state.rePointCwd, state.rePointSshDirectory)) {
      state.rePointError = state.rePointSshDirectory
        ? t('computers.missingSshLocation')
        : t('projects.rePoint.missingCwd');
      return;
    }
    state.rePointing = true;
    state.rePointError = '';
    state.statusMessage = '';
    try {
      const projectId = state.rePointProject.project_id;
      const result = await operations.setProject(
        projectId,
        buildRePointPayload(state.rePointCwd, state.rePointSshDirectory),
      );
      if (!isActive()) {
        return;
      }
      state.statusMessage = t('projects.rePoint.success');
      // As with Add, the list read replaces the form behind the dialog.
      await loadProjects();
      if (!isActive()) return;
      state.rePointProject = null;
      if (state.selectedProjectId === projectId) {
        selectProject(projectId, result?.scan);
      }
    } catch (error) {
      if (isActive()) {
        state.rePointError =
          (state.rePointSshDirectory && sshSetupError(error)) ||
          `${t('projects.rePoint.error')} ${errorText(error)}`;
      }
    } finally {
      if (isActive()) {
        state.rePointing = false;
        flushPendingProjects();
      }
    }
  }

  return {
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
  };
}
