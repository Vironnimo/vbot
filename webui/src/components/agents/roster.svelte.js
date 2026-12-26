import { onDestroy, onMount, untrack } from 'svelte';
import { SvelteMap, SvelteSet } from 'svelte/reactivity';
import { identityAgentRename } from '$lib/agentAddress.js';
import { agentProfileParams } from '$lib/agentProfileBinding.js';
import { getAgent, listAgents, reorderAgents } from '$lib/api.js';
import { t } from '$lib/i18n.js';

// The roster, its order revision and the editor's identity must change together.
export function createAgentRoster({
  boundProfile,
  remembered,
  readTarget,
  sharedSelection,
  refreshToken,
  onAgentsChanged,
  onAgentSelected,
  onToast,
  setLoadError,
  subscribeAgentRenames,
}) {
  const profileBinding = () => boundProfile;
  let explicitAgent = $state(null);
  let relatedAgents = $state([]);
  let profileTargetError = $state('');
  let profileTargetRequest = 0;
  let destroyed = false;
  let agents = $state(remembered?.agents ?? []);
  let selectedAgentId = $state('');
  // The first roster arrived / a roster read is in flight. A read in flight
  // decides the shown Agent from the place when it lands.
  let agentsLoaded = $state(Boolean(remembered));
  let agentsIncomplete = $state(remembered?.agentsIncomplete ?? false);
  let rosterLoading = $state(false);
  let agentOrderRevision = $state(remembered?.agentOrderRevision ?? 0);
  let isReordering = $state(false);
  let reorderInteractionActive = $state(false);
  let pendingAgentReload = false;
  let isLoading = $state(false);
  let lastAgentsRefreshToken = null;
  let agentListRequestId = 0;
  let loadingAgentListRequestId = 0;

  // A partial read may omit an open editor's Agent. Keep the editor and its
  // draft, without publishing the missing row as part of the new roster.
  let unlistedAgent = $state(null);
  let selectedAgent = $derived(
    boundProfile
      ? explicitAgent
      : (agents.find((agent) => agent.id === selectedAgentId) ??
          (unlistedAgent?.id === selectedAgentId ? unlistedAgent : null)),
  );
  // The editor's key: a new number whenever the shown Agent changes, except
  // when it changes because that Agent's id was renamed, so the open editor
  // and its unsaved draft stay. Plain variables, read and written only here.
  let editorKeyState = { agentId: null, incarnation: null, key: 0 };
  let pendingEditorRename = null;
  let editorKey = $derived.by(() => {
    const agentId = selectedAgent?.id ?? '';
    const incarnation = selectedAgent?.created_at;
    if (
      agentId !== editorKeyState.agentId ||
      incarnation !== editorKeyState.incarnation
    ) {
      const renamed =
        incarnation === editorKeyState.incarnation &&
        pendingEditorRename?.oldId === editorKeyState.agentId &&
        pendingEditorRename?.newId === agentId;
      editorKeyState = {
        agentId,
        incarnation,
        key: renamed ? editorKeyState.key : editorKeyState.key + 1,
      };
      pendingEditorRename = null;
    }
    return editorKeyState.key;
  });
  let delegationAgents = $derived.by(() => {
    if (!boundProfile) return agents;
    const catalog = new SvelteMap(agents.map((agent) => [agent.id, agent]));
    for (const peer of relatedAgents) {
      if (!catalog.has(peer.id)) catalog.set(peer.id, peer);
    }
    if (explicitAgent) catalog.set(explicitAgent.id, explicitAgent);
    return [...catalog.values()];
  });

  // The Agent the place names, else the first of `candidates` the roster
  // knows, else the first Agent.
  function resolveShownAgentId(candidates) {
    const target = readTarget();
    return (
      [target.startsWith('~') ? '' : target, ...candidates].find(
        (agentId) =>
          agentId &&
          (agentsIncomplete || agents.some((agent) => agent.id === agentId)),
      ) ??
      agents[0]?.id ??
      ''
    );
  }

  onMount(() => {
    void loadAgents({ showLoading: !agentsLoaded });
  });

  // A rename from anywhere (this editor, another window, the CLI) keeps the
  // shown Agent and its open editor on the renamed id. Roster and selection
  // change together, so the editor key never sees the id missing.
  function followAgentRename(oldId, newId, replayActiveRuns) {
    if (!oldId || !newId || oldId === newId) return;
    if (selectedAgentId === oldId) {
      pendingEditorRename = {
        oldId:
          pendingEditorRename?.newId === oldId
            ? pendingEditorRename.oldId
            : oldId,
        newId,
      };
      if (unlistedAgent?.id === oldId)
        unlistedAgent = { ...unlistedAgent, id: newId };
      selectedAgentId = newId;
    }
    if (identityAgentRename(oldId, newId, replayActiveRuns).hasBoth(agents))
      return;
    agents = agents.map((agent) =>
      agent.id === oldId ? { ...agent, id: newId } : agent,
    );
  }

  onMount(() => subscribeAgentRenames?.(followAgentRename));

  onDestroy(() => {
    destroyed = true;
  });

  $effect(() => {
    const token = refreshToken();
    if (lastAgentsRefreshToken === null) {
      lastAgentsRefreshToken = token;
      return;
    }
    if (token === lastAgentsRefreshToken) {
      return;
    }
    lastAgentsRefreshToken = token;
    if (isReordering || reorderInteractionActive) {
      pendingAgentReload = true;
      return;
    }
    untrack(() => void loadAgents({ notify: false, showLoading: false }));
  });

  async function loadProfileTargets() {
    if (!boundProfile?.readRelatedAgents) return;
    const request = ++profileTargetRequest;
    const rows = [];
    const cursors = new SvelteSet();
    let cursor = null;
    try {
      do {
        const result = await boundProfile.readRelatedAgents(cursor);
        if (destroyed || request !== profileTargetRequest) return;
        rows.push(...result.agents);
        cursor = result.next_after;
        if (cursor && cursors.has(cursor))
          throw new Error(t('agents.profile.targetsUnavailable'));
        cursors.add(cursor);
      } while (cursor);
      relatedAgents = rows;
      profileTargetError = '';
    } catch (error) {
      if (destroyed || request !== profileTargetRequest) return;
      relatedAgents = [];
      profileTargetError =
        error?.message || t('agents.profile.targetsUnavailable');
    }
  }

  async function loadAgents(options = {}) {
    void loadProfileTargets();
    const requestId = ++agentListRequestId;
    const showLoading = options.showLoading !== false;
    if (showLoading) {
      isLoading = true;
      loadingAgentListRequestId = requestId;
    }
    rosterLoading = true;
    setLoadError('');

    try {
      const [result, exact] = await Promise.all([
        listAgents(),
        boundProfile
          ? getAgent(
              boundProfile.agentId,
              agentProfileParams(profileBinding, boundProfile.agentId),
            )
          : null,
      ]);
      if (destroyed || requestId !== agentListRequestId) {
        return;
      }
      const previousAgent = selectedAgent;
      agents = Array.isArray(result?.agents) ? result.agents : [];
      agentsIncomplete = result?.complete === false;
      unlistedAgent =
        !boundProfile &&
        agentsIncomplete &&
        previousAgent &&
        !agents.some((agent) => agent.id === previousAgent.id)
          ? previousAgent
          : null;
      agentOrderRevision = Number.isInteger(result?.order_revision)
        ? result.order_revision
        : 0;
      if (boundProfile) {
        if (
          exact?.id !== boundProfile.agentId ||
          (boundProfile.expectedIncarnation &&
            exact.created_at !== boundProfile.expectedIncarnation)
        ) {
          explicitAgent = null;
          throw new Error(t('agents.profile.unavailable'));
        }
        explicitAgent = exact;
      } else {
        applyAgentSelection(
          resolveShownAgentId([selectedAgentId, sharedSelection()]),
        );
      }
      agentsLoaded = true;
      if (options.notify !== false) {
        notifyAgentsChanged();
      }
    } catch (error) {
      if (destroyed || requestId !== agentListRequestId) {
        return;
      }
      if (boundProfile && error?.code === 'agent_not_found')
        explicitAgent = null;
      setLoadError(error?.message || t('agents.loadError'));
    } finally {
      if (loadingAgentListRequestId === requestId) {
        isLoading = false;
        loadingAgentListRequestId = 0;
      }
      if (requestId === agentListRequestId) {
        rosterLoading = false;
      }
    }
  }

  async function handleAgentsReordered(agentIds) {
    if (isReordering || agentIds.length !== agents.length) {
      return;
    }
    const agentsById = new SvelteMap(agents.map((agent) => [agent.id, agent]));
    if (agentIds.some((agentId) => !agentsById.has(agentId))) {
      return;
    }

    const previousAgents = agents;
    agents = agentIds.map((agentId) => agentsById.get(agentId));
    const optimisticOrder = agents;
    isReordering = true;
    try {
      const result = await reorderAgents(agentIds, agentOrderRevision);
      // A concurrent save, rename or roster read published newer rows. Do
      // not replace them with the reorder's snapshot or its rollback.
      if (agents !== optimisticOrder) {
        pendingAgentReload = true;
        return;
      }
      agents = Array.isArray(result?.agents) ? result.agents : agents;
      agentOrderRevision = Number.isInteger(result?.order_revision)
        ? result.order_revision
        : agentOrderRevision;
      // Refresh after the write to supersede a roster read captured before it.
      if (rosterLoading) pendingAgentReload = true;
      notifyAgentsChanged();
    } catch (error) {
      if (agents === optimisticOrder) agents = previousAgents;
      onToast({
        title: error?.message || t('agents.order.saveError'),
        variant: 'error',
      });
      pendingAgentReload = true;
    } finally {
      isReordering = false;
      if (pendingAgentReload) {
        pendingAgentReload = false;
        await loadAgents({ showLoading: false });
      }
    }
  }

  function handleReorderInteractionChange(active) {
    reorderInteractionActive = active;
    if (!active && !isReordering && pendingAgentReload) {
      pendingAgentReload = false;
      void loadAgents({ notify: false, showLoading: false });
    }
  }

  function applyAgentSelection(agentId) {
    if (unlistedAgent && unlistedAgent.id !== agentId) unlistedAgent = null;
    selectedAgentId = agentId;
    const agent = agents.find((item) => item.id === agentId) ?? null;
    if (agent) {
      onAgentSelected?.(agent);
    }
  }

  function handleAgentUpdated(nextAgent, options = {}) {
    if (destroyed) return;
    const current = boundProfile
      ? explicitAgent
      : (agents.find((agent) => agent.id === nextAgent.id) ?? unlistedAgent);
    if (
      !current ||
      current.id !== nextAgent.id ||
      current.created_at !== nextAgent.created_at
    )
      return;
    if (boundProfile) explicitAgent = nextAgent;
    if (unlistedAgent === current) unlistedAgent = nextAgent;
    agents = agents.map((agent) =>
      agent.id === nextAgent.id ? nextAgent : agent,
    );
    notifyAgentsChanged();

    if (options.notifySelection !== false && selectedAgentId === nextAgent.id) {
      onAgentSelected?.(nextAgent);
    }
    // A roster captured before this write may arrive on either side of
    // its response. Read again after both have settled.
    if (rosterLoading || options.refresh)
      void loadAgents({ notify: false, showLoading: false });
  }

  function handleAgentRenamed(nextAgent, { oldId, newId }) {
    const shown = selectedAgentId === oldId;
    followAgentRename(oldId, newId);
    agents = agents.map((agent) => (agent.id === newId ? nextAgent : agent));
    if (shown) onAgentSelected?.(nextAgent);
    notifyAgentsChanged();
  }

  function notifyAgentsChanged() {
    onAgentsChanged?.(agents, agentsIncomplete);
  }

  return {
    get agents() {
      return agents;
    },
    get incomplete() {
      return agentsIncomplete;
    },
    get loaded() {
      return agentsLoaded;
    },
    get refreshing() {
      return rosterLoading;
    },
    get loading() {
      return isLoading;
    },
    get reordering() {
      return isReordering;
    },
    get selectedAgent() {
      return selectedAgent;
    },
    get selectedAgentId() {
      return selectedAgentId;
    },
    get editorKey() {
      return editorKey;
    },
    get unavailable() {
      return Boolean(unlistedAgent && selectedAgent === unlistedAgent);
    },
    get delegationAgents() {
      return delegationAgents;
    },
    get profileTargetError() {
      return profileTargetError;
    },
    snapshot() {
      return { agents, agentsIncomplete, agentOrderRevision };
    },
    selectFromPlace(target) {
      if (!target) {
        applyAgentSelection(
          resolveShownAgentId([sharedSelection(), selectedAgentId]),
        );
      } else if (agents.some((agent) => agent.id === target)) {
        if (target !== selectedAgentId) applyAgentSelection(target);
      } else if (!rosterLoading) {
        void loadAgents({ notify: false, showLoading: false });
      }
    },
    load: loadAgents,
    reorder: handleAgentsReordered,
    setReorderActive: handleReorderInteractionChange,
    update: handleAgentUpdated,
    rename: handleAgentRenamed,
  };
}
