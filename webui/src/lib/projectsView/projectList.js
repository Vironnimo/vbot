import { t } from '../i18n.js';
import { normalizeProject, normalizeProjects } from './presentation.js';

// A list and its order revision stay together while the editor is busy.
// Resolve navigation against the list only when it can replace the editor.
export function createProjectList({
  state,
  operations,
  targetProjectId,
  onToast,
  errorText,
  projectReloadCanApply,
  clearSelectedProject,
  selectProject,
}) {
  let active = true;
  let listRequestId = 0;
  let pendingProjectList = null;
  // An overlapping reload can supersede the mutation's own list request.
  // Keep confirmed rows through partial lists until a read settles them.
  const unlistedSaves = new Set();
  // The order revision of the latest loaded list, applied with that list.
  let latestOrderRevision = 0;

  function selectedProject() {
    return (
      state.projects.find(
        (project) => project.project_id === state.selectedProjectId,
      ) ?? null
    );
  }

  function publishProjectList({ projects, incomplete }) {
    pendingProjectList = null;
    if (!incomplete) unlistedSaves.clear();
    if (unlistedSaves.size) {
      for (const row of projects) unlistedSaves.delete(row.project_id);
      projects = projects.concat(
        state.projects.filter((row) => unlistedSaves.has(row.project_id)),
      );
    }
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

  // Return whether the saved scan still describes the reconciled Project.
  function reconcileSavedProject(savedProject, loaded) {
    const id = savedProject.project_id;
    const freshList = loaded || Boolean(pendingProjectList);
    if (pendingProjectList) publishProjectList(pendingProjectList);
    // Only a complete list can establish that a confirmed Project is gone.
    // A row carried over from an earlier save is not a fresh list result.
    const present = state.projects.find((row) => row.project_id === id);
    const listed = present && !unlistedSaves.has(id);
    if (!id) return false;
    if (freshList && (!state.projectsIncomplete || listed)) {
      return (
        sameProjectLocation(present, savedProject) &&
        present.updated_at === savedProject.updated_at
      );
    }
    unlistedSaves.add(id);
    if (!present) {
      state.projects = [...state.projects, savedProject];
      state.projectsLoaded = true;
      state.projectsIncomplete = true;
    } else {
      state.projects = state.projects.map((candidate) =>
        candidate.project_id === savedProject.project_id
          ? savedProject
          : candidate,
      );
    }
    return true;
  }

  function destroy() {
    active = false;
    listRequestId += 1;
    pendingProjectList = null;
  }

  return {
    selectedProject,
    resolveProjectId,
    loadProjects,
    updateProjectsRefreshToken,
    flushPendingProjects,
    reorderProjects,
    reconcileSavedProject,
    adoptScannedProject,
    destroy,
  };
}
