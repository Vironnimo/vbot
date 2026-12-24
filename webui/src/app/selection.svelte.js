import { reconcileChatAgent } from '$lib/agentPlacement.js';
import { identityAgentRename } from '$lib/agentAddress.js';
import { listProjects, listAgents, reorderProjects } from '$lib/api.js';
import { catalogEntries } from '$lib/values.js';

export function createAppSelection() {
  const SELECTED_AGENT_KEY = 'vbot.selectedAgentId';

  const SELECTED_PROJECT_KEY = 'vbot.selectedProjectId';

  const SELECTED_PROJECT_AGENT_KEY = 'vbot.selectedProjectAgentId';

  const MANAGED_PROJECT_KEY = 'vbot.managedProjectId';

  const readStoredSelectedAgentId = () => {
    try {
      if (typeof localStorage === 'undefined') {
        return '';
      }
      return localStorage.getItem(SELECTED_AGENT_KEY) || '';
    } catch {
      return '';
    }
  };

  // The persisted project selection follows the same localStorage pattern as
  // the selected agent (own key). Empty = "No project" / Personal.
  const readStoredSelectedProjectId = () => {
    try {
      if (typeof localStorage === 'undefined') {
        return '';
      }
      return localStorage.getItem(SELECTED_PROJECT_KEY) || '';
    } catch {
      return '';
    }
  };

  const readStoredManagedProjectId = () => {
    try {
      if (typeof localStorage === 'undefined') {
        return '';
      }
      return localStorage.getItem(MANAGED_PROJECT_KEY) || '';
    } catch {
      return '';
    }
  };

  // The remembered active agent inside the selected project, restored on reload
  // so the chat returns to the same agent instead of the project default (the
  // default jump is only for a genuine project switch). Three states, so it is
  // read as a tri-state (never collapsed to ''):
  //   - null  → nothing remembered yet → the initial load picks the default
  //   - ''    → an identity agent was active alongside the project → restore it
  //   - 'id'  → restore that team member
  const readStoredSelectedProjectAgentId = () => {
    try {
      if (typeof localStorage === 'undefined') {
        return null;
      }
      return localStorage.getItem(SELECTED_PROJECT_AGENT_KEY);
    } catch {
      return null;
    }
  };

  let agents = $state([]);
  // Chat may republish its own Session pointers. Keep the latest server
  // roster separately as evidence of id reuse during reconnect replay.
  let serverAgents = [];
  let rosterEpoch = 0;
  function resetReplayRoster() {
    // A short reconnect can replay a chain of renames before the next
    // read. Even a response still in flight can describe the old owners.
    rosterEpoch += 1;
    serverAgents = [];
  }
  let agentsLoaded = $state(false);
  let agentsIncomplete = $state(false);
  let agentsError = $state(null);
  let agentsLoadRequestId = 0;
  let agentsSnapshotVersion = 0;
  let agentsRead = null;

  let selectedAgentId = $state(readStoredSelectedAgentId());

  const initialSelectedProjectId = readStoredSelectedProjectId();

  // Project context for Chat. `projects` (with their cached Team scans) feeds
  // the Agent picker's Project groups; `selectedProjectId` is the Project of
  // the active Project Agent (empty = an Identity Agent is active).
  let projects = $state([]);
  // Only a complete read can establish that a missing Project is gone.
  let projectsLoaded = $state(false);
  let projectsSettled = $state(false);

  let projectsLoadRequestId = 0;
  let projectOrderVersion = 0;
  let pendingProjectOrder = null;
  let refreshAfterProjectOrder = false;
  let active = true;
  // The last confirmed revision, even while `projects` shows pending moves.
  let projectOrderRevision = 0;

  let selectedProjectId = $state(initialSelectedProjectId);

  // Projects-tab selection is remembered independently so browsing project
  // settings does not silently change the Chat context. A selected Chat
  // project seeds and updates this mirror; otherwise the Projects view keeps
  // the user's last management selection.
  let managedProjectId = $state(
    readStoredManagedProjectId() || initialSelectedProjectId,
  );

  // The remembered active agent inside the selected project (tri-state: null =
  // nothing remembered, '' = identity agent active alongside the project, or a
  // bare team-member id). Persisted like the selected agent/project; ChatView
  // reports changes back through `onProjectAgentSelected`.
  let selectedProjectAgentId = $state(readStoredSelectedProjectAgentId());

  let agentsRefreshToken = $state(0);

  $effect(() => {
    try {
      if (selectedAgentId) {
        localStorage.setItem(SELECTED_AGENT_KEY, selectedAgentId);
      } else {
        localStorage.removeItem(SELECTED_AGENT_KEY);
      }
    } catch {
      // localStorage unavailable (private browsing, storage quota)
    }
  });

  $effect(() => {
    try {
      if (managedProjectId) {
        localStorage.setItem(MANAGED_PROJECT_KEY, managedProjectId);
      } else {
        localStorage.removeItem(MANAGED_PROJECT_KEY);
      }
    } catch {
      // localStorage unavailable (private browsing, storage quota)
    }
  });

  $effect(() => {
    try {
      if (selectedProjectId) {
        localStorage.setItem(SELECTED_PROJECT_KEY, selectedProjectId);
      } else {
        localStorage.removeItem(SELECTED_PROJECT_KEY);
      }
    } catch {
      // localStorage unavailable (private browsing, storage quota)
    }
  });

  $effect(() => {
    try {
      // Tri-state: null clears the key; '' (identity active) and a team-member
      // id are both stored verbatim so the restore can tell them apart.
      if (selectedProjectAgentId === null) {
        localStorage.removeItem(SELECTED_PROJECT_AGENT_KEY);
      } else {
        localStorage.setItem(
          SELECTED_PROJECT_AGENT_KEY,
          selectedProjectAgentId,
        );
      }
    } catch {
      // localStorage unavailable (private browsing, storage quota)
    }
  });

  // ChatView reflects the project dropdown choice back here so the persisted
  // mirror stays current.
  const selectProject = (projectId) => {
    selectedProjectId = typeof projectId === 'string' ? projectId : '';
    if (selectedProjectId) {
      managedProjectId = selectedProjectId;
    }
  };

  const selectManagedProject = (projectId) => {
    managedProjectId = typeof projectId === 'string' ? projectId : '';
  };

  // ChatView reports the active project agent (a team-member id, or '' for an
  // identity agent active alongside the project) so the persisted mirror can
  // restore it on reload. ChatView always reports a string; null stays internal
  // to App (a removed project, see loadProjects).
  const selectProjectAgent = (agentId) => {
    selectedProjectAgentId = typeof agentId === 'string' ? agentId : null;
  };

  const loadProjects = async () => {
    if (pendingProjectOrder) {
      refreshAfterProjectOrder = true;
      return false;
    }
    const requestId = projectsLoadRequestId + 1;
    projectsLoadRequestId = requestId;
    const orderVersion = projectOrderVersion;
    try {
      // Chat's Agent picker shows every Project's Team from the cached scans.
      const result = await listProjects({ includeScan: true });
      if (requestId !== projectsLoadRequestId) {
        return false;
      }
      if (orderVersion !== projectOrderVersion) return loadProjects();
      projects = catalogEntries(
        result?.projects,
        (row) => row?.project_id,
        'Project',
      );
      projectOrderRevision = Number.isInteger(result?.order_revision)
        ? result.order_revision
        : 0;
      projectsLoaded = result.incomplete !== true;
      if (!projectsLoaded) return true;
      // Drop a stale persisted selection if its project no longer exists. The
      // remembered project agent goes with it — it only means anything within a
      // live project.
      if (
        selectedProjectId &&
        !projects.some((project) => project.project_id === selectedProjectId)
      ) {
        selectedProjectId = '';
        selectedProjectAgentId = null;
      }
      if (
        managedProjectId &&
        !projects.some((project) => project.project_id === managedProjectId)
      ) {
        managedProjectId = '';
      }
      return true;
    } catch {
      // Keep the last valid catalog during a transient RPC failure. A newer
      // request also owns any visible state change, so stale failures are inert.
      return false;
    } finally {
      if (requestId === projectsLoadRequestId) projectsSettled = true;
    }
  };

  // Both Chat areas can move Projects. Show each move immediately, but write
  // it only once the preceding move has supplied its revision. On refusal the
  // dependent moves are stale too, so roll back at the failed write only.
  const saveProjectOrder = async (projectIds) => {
    const previous = projects;
    projects = [
      ...projectIds
        .map((id) => previous.find((project) => project.project_id === id))
        .filter(Boolean),
      ...previous.filter((project) => !projectIds.includes(project.project_id)),
    ];
    // A read in flight still carries the previous order.
    projectOrderVersion += 1;
    const write = async () => {
      if (!active) return;
      try {
        const result = await reorderProjects(projectIds, projectOrderRevision);
        if (active && Number.isInteger(result?.order_revision)) {
          projectOrderRevision = result.order_revision;
        }
      } catch (error) {
        if (active) {
          projects = previous;
          refreshAfterProjectOrder = true;
        }
        throw error;
      }
    };
    const pending = pendingProjectOrder
      ? pendingProjectOrder.then(write)
      : write();
    pendingProjectOrder = pending;
    try {
      await pending;
    } finally {
      if (pendingProjectOrder === pending) {
        pendingProjectOrder = null;
        if (active && refreshAfterProjectOrder) {
          refreshAfterProjectOrder = false;
          await loadProjects();
        }
      }
    }
  };

  // The selection half of a Chat place: which identity agent and which
  // project context were active when the history entry was created. Restored
  // together with the shown Session so Back/Forward re-establish the whole
  // chat context (picker, chips, and displayed session agree again).
  const currentNavigationSelection = () => ({
    agentId: selectedAgentId,
    projectId: selectedProjectId,
    projectAgentId: selectedProjectAgentId,
  });

  // Local Session pointer updates republish the same roster, not new
  // evidence about an Agent omitted from it.
  const syncAgents = (nextAgents, incomplete = agentsIncomplete) => {
    // A published roster (including a child view's mutation result) replaces
    // the baseline of any older read still in flight from this owner.
    agents = catalogEntries(nextAgents, (row) => row?.id, 'Agent');
    agentsSnapshotVersion += 1;
    agentsLoaded = true;
    agentsIncomplete = incomplete;
    agentsError = null;
    selectedAgentId = reconcileChatAgent(agents, selectedAgentId, incomplete);
  };

  const selectAgent = (agentOrId) => {
    selectedAgentId =
      typeof agentOrId === 'string' ? agentOrId : (agentOrId?.id ?? '');
  };

  // Surfaces holding their own Agent-keyed state (Chat areas) re-key it
  // here, synchronously, before any roster read or reactive update sees the
  // new id. Returns the unsubscribe function.
  const agentRenameListeners = [];
  const subscribeAgentRenames = (listener) => {
    agentRenameListeners.push(listener);
    return () => {
      const index = agentRenameListeners.indexOf(listener);
      if (index >= 0) agentRenameListeners.splice(index, 1);
    };
  };

  const remapIdentityAgentId = (
    oldAgentId,
    newAgentId,
    replayActiveRuns,
    shown,
  ) => {
    const rename = identityAgentRename(
      oldAgentId,
      newAgentId,
      replayActiveRuns,
      serverAgents,
    );
    for (const listener of [...agentRenameListeners]) {
      listener(oldAgentId, newAgentId, replayActiveRuns, serverAgents);
    }
    if (rename.movesSelection(selectedAgentId, shown, agents)) {
      selectedAgentId = newAgentId;
    }
  };

  const refreshAgents = (nextAgents, incomplete = false) => {
    syncAgents(nextAgents, incomplete);
    agentsRefreshToken += 1;
  };

  // Read the canonical roster once for the shell and its Chat areas. Other
  // Agent settings surfaces use the refresh token to invalidate their details.
  const readAgentRefresh = async () => {
    const requestId = ++agentsLoadRequestId;
    while (requestId === agentsLoadRequestId) {
      const snapshotVersion = agentsSnapshotVersion;
      const epoch = rosterEpoch;
      try {
        const result = await listAgents();
        if (requestId !== agentsLoadRequestId) return;
        // A child published while we were reading. Read again so the pending
        // invalidation still reaches every surface with a canonical roster.
        if (snapshotVersion !== agentsSnapshotVersion) continue;
        refreshAgents(result.agents, result.complete === false);
        if (epoch === rosterEpoch) serverAgents = agents;
        return;
      } catch (error) {
        if (requestId !== agentsLoadRequestId) return;
        if (snapshotVersion !== agentsSnapshotVersion) continue;
        agentsError = error?.message || String(error);
        console.warn('Agent list refresh failed:', error);
        return;
      }
    }
  };

  // The shell publishes the first roster to its Chat areas without invalidating
  // their settings. A roster published while seeding supersedes this read.
  const readAgentSeed = async () => {
    const requestId = ++agentsLoadRequestId;
    const snapshotVersion = agentsSnapshotVersion;
    const epoch = rosterEpoch;
    try {
      const result = await listAgents();
      if (
        requestId === agentsLoadRequestId &&
        snapshotVersion === agentsSnapshotVersion
      ) {
        syncAgents(result.agents, result.complete === false);
        if (epoch === rosterEpoch) serverAgents = agents;
      }
    } catch (error) {
      if (
        requestId === agentsLoadRequestId &&
        snapshotVersion === agentsSnapshotVersion
      ) {
        agentsError = error?.message || String(error);
        console.warn('Agent list load failed:', error);
      }
    }
  };
  function trackAgentsRead(read) {
    agentsError = null;
    const pending = read().finally(() => {
      if (agentsRead === pending) agentsRead = null;
    });
    agentsRead = pending;
    return pending;
  }

  const reloadAgentsFromServer = () => trackAgentsRead(readAgentRefresh);
  const seedAgentsFromServer = () =>
    agentsRead ?? trackAgentsRead(readAgentSeed);

  // A fresh/resumed hello is also a chance to recover a failed first roster.
  // If it arrives before that read settles, retry only if the same read fails.
  async function recoverInitialAgents() {
    if (agentsLoaded) return;
    const requestId = agentsLoadRequestId;
    if (agentsRead) await agentsRead;
    if (requestId === agentsLoadRequestId && !agentsLoaded && agentsError) {
      return seedAgentsFromServer();
    }
  }

  function destroy() {
    active = false;
    agentsLoadRequestId += 1;
    projectsLoadRequestId += 1;
  }

  return {
    destroy,
    resetReplayRoster,
    get agents() {
      return agents;
    },
    get serverAgents() {
      return serverAgents;
    },
    get agentsLoaded() {
      return agentsLoaded;
    },
    get agentsIncomplete() {
      return agentsIncomplete;
    },
    get agentsError() {
      return agentsError;
    },
    get selectedAgentId() {
      return selectedAgentId;
    },
    get projects() {
      return projects;
    },
    get projectsSettled() {
      return projectsSettled;
    },
    get projectsLoaded() {
      return projectsLoaded;
    },
    get selectedProjectId() {
      return selectedProjectId;
    },
    get managedProjectId() {
      return managedProjectId;
    },
    get selectedProjectAgentId() {
      return selectedProjectAgentId;
    },
    get agentsRefreshToken() {
      return agentsRefreshToken;
    },
    get selectProject() {
      return selectProject;
    },
    get selectManagedProject() {
      return selectManagedProject;
    },
    get selectProjectAgent() {
      return selectProjectAgent;
    },
    get loadProjects() {
      return loadProjects;
    },
    get saveProjectOrder() {
      return saveProjectOrder;
    },
    get currentNavigationSelection() {
      return currentNavigationSelection;
    },
    get syncAgents() {
      return syncAgents;
    },
    get selectAgent() {
      return selectAgent;
    },
    get remapIdentityAgentId() {
      return remapIdentityAgentId;
    },
    get subscribeAgentRenames() {
      return subscribeAgentRenames;
    },
    get refreshAgents() {
      return refreshAgents;
    },
    get reloadAgentsFromServer() {
      return reloadAgentsFromServer;
    },
    get seedAgentsFromServer() {
      return seedAgentsFromServer;
    },
    recoverInitialAgents,
  };
}
