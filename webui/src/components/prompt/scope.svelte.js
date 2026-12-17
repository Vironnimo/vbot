import { agentDisplayOrder, agentDisplayName } from '$lib/agentPlacement.js';
import { SvelteMap } from 'svelte/reactivity';
import {
  createAgentTargetCatalogLoader,
  buildAgentTargetDropdownOptions,
} from '$lib/agentTargetOptions.js';
import {
  listProjects,
  listAgents,
  listPrompts,
  previewPrompt,
} from '$lib/api.js';
import { t } from '$lib/i18n.js';
import { writeClipboardText } from '$lib/clipboard.js';

export function createPromptScope(context) {
  const PREVIEW_REFRESH_DEBOUNCE_MS = 100;

  let agents = $state([]);

  let promptScopes = $state([]);

  // A rename keeps this object (and its drafts). A scope switch replaces it,
  // so even a late reply after switching away and back cannot edit new rows.
  let editTarget = $state({ key: 'default' });

  let selectedAgentId = $state('');

  let preview = $state.raw(null);
  let previewBlocks = $derived(
    new SvelteMap((preview?.blocks ?? []).map(({ id, text }) => [id, text])),
  );
  let previewError = $state('');
  let loadError = $state('');

  let isLoadingData = $state(true);

  let isRefreshingPreview = $state(false);

  let scopeLoadRequestId = 0;

  // Agent list reads are numbered; a response older than the shown Agents is
  // dropped, also when a newer read failed.
  let agentsRequested = 0;

  let agentsShown = 0;

  let previewRequestId = 0;

  let previewRefreshTimer = null;

  // Project teams power the project-agent options in the preview agent picker.
  // Identity agents come from `agent.list`; project agents come lazily from the
  // cached Teams of one `project.list` and are kept, so they are never read on
  // every render. A failure is non-fatal — identity agents still preview.
  let projectTeams = $state([]);

  let projectTeamsLoaded = false;

  const targetCatalog = createAgentTargetCatalogLoader({
    listProjects,
  });

  let isAgentScope = $derived(editTarget.key !== 'default');

  let scopeOptions = $derived(
    promptScopes.map((scope) => ({ value: scope.key, label: scope.label })),
  );

  // Identity agents (bare-id values, unchanged) plus project agents addressed as
  // `agent@project`. A project option's value IS the address, which the backend
  // `prompt.preview` accepts directly as its `agent_id`. Group headers appear
  // only when project agents exist, so an identity-only install is unchanged.
  let previewAgentOptions = $derived(
    buildAgentTargetDropdownOptions(agents, projectTeams, {
      identityGroupLabel: t('systemPrompt.preview.agentGroup.identity'),
      projectGroupLabel: t('systemPrompt.preview.agentGroup.project'),
    }),
  );

  async function loadData() {
    const requestId = ++scopeLoadRequestId;
    loadError = '';
    isLoadingData = true;
    const agentsRequest = ++agentsRequested;

    try {
      const [agentsResult, promptsResult] = await Promise.all([
        listAgents(),
        listPrompts(),
      ]);

      if (requestId !== scopeLoadRequestId) return;
      showAgents(agentsRequest, agentsResult);
      selectedAgentId = resolvePreviewAgentId(selectedAgentId);
      promptScopes = withAgentNames(
        normalizePromptScopes(promptsResult?.scopes, agents),
      );
      applyBlocks(promptsResult?.blocks);
    } catch {
      if (requestId === scopeLoadRequestId)
        loadError = t('systemPrompt.error.loadFailed');
    } finally {
      if (requestId === scopeLoadRequestId) isLoadingData = false;
    }
  }

  function retryLoad() {
    return promptScopes.length ? reloadBlocks() : loadData();
  }

  // App remaps the current place immediately after this notification. Follow
  // first so it recognizes the renamed Agent instead of falling back to Default.
  function followAgentRename(oldId, newId) {
    agentsShown = ++agentsRequested;
    if (!promptScopes.length) {
      void loadData();
      return;
    }
    const oldKey = `agent:${oldId}`;
    const newKey = `agent:${newId}`;
    agents = agents.map((agent) =>
      agent.id === oldId ? { ...agent, id: newId } : agent,
    );
    promptScopes = withAgentNames(
      promptScopes.map((scope) =>
        scope.key === oldKey
          ? { ...scope, agent_id: newId, key: newKey }
          : scope,
      ),
    );
    if (editTarget.key === oldKey) editTarget.key = newKey;
    if (selectedAgentId === oldId) selectedAgentId = newId;
    if (isLoadingData) void reloadBlocks();
  }

  // Reread the Agents after they changed, so the preview picker and the Agent
  // scopes show their current names. The shown scope, the preview Agent and
  // the block drafts stay.
  async function reloadAgents() {
    const request = ++agentsRequested;
    try {
      if (showAgents(request, await listAgents())) {
        promptScopes = withAgentNames(promptScopes);
      }
    } catch {
      // The shown names stay until the next change or view load.
    }
  }

  // Adopts an `agent.list` response unless newer Agents are shown already.
  function showAgents(request, result) {
    if (request < agentsShown) return false;
    agentsShown = request;
    agents = Array.isArray(result?.agents) ? result.agents : [];
    return true;
  }

  // An Agent scope is named like its Agent, as the server names it.
  function withAgentNames(scopes) {
    const order = agentDisplayOrder(agents).map((agent) => agent.id);
    const position = (scope) =>
      scope.type !== 'agent'
        ? -1
        : order.includes(scope.agent_id)
          ? order.indexOf(scope.agent_id)
          : order.length;
    return [...scopes]
      .sort((left, right) => position(left) - position(right))
      .map((scope) => {
        const agent =
          scope.type === 'agent'
            ? agents.find((item) => item.id === scope.agent_id)
            : null;
        return agent
          ? { ...scope, label: agentDisplayName(agent, agents) }
          : scope;
      });
  }

  // Lazily load project teams so the preview picker can offer project agents as
  // `agent@project`. Kicked off on mount; a failure is non-fatal (identity
  // agents still preview) and leaves the cache unset so a reload can retry.
  async function loadProjectTeams() {
    if (projectTeamsLoaded) return;
    const catalog = await targetCatalog.load();
    if (!catalog) return;
    projectTeams = catalog.projectTeams;
    projectTeamsLoaded = !catalog.projectError;
  }

  // Opening the view or picking an Agent shows the scope that Agent uses.
  // An explicit Default selection previews that layout with the chosen Agent.
  function resolveSelection({ scopeKey, agentId } = {}) {
    const requestedAgent = scopeKey?.startsWith('agent:')
      ? scopeKey.slice('agent:'.length)
      : agentId;
    const resolvedId = resolvePreviewAgentId(requestedAgent);
    const ownKey = `agent:${resolvedId}`;
    const useOwn =
      scopeKey !== 'default' &&
      promptScopes.some((scope) => scope.key === ownKey);
    return { scopeKey: useOwn ? ownKey : 'default', agentId: resolvedId };
  }

  // Show a selection as `resolveSelection` resolves it and return what is
  // shown. Another scope reloads its blocks; another preview Agent alone
  // only refreshes the preview.
  function showSelection(selection) {
    const shown = resolveSelection(selection);
    selectedAgentId = shown.agentId;
    if (shown.scopeKey !== editTarget.key) {
      void applyScopeSelection(shown.scopeKey);
    }
    return shown;
  }

  function applyScopeSelection(nextScopeKey) {
    // Navigation has already flushed or discarded this editor. Do not retain
    // actionable rows or confirmations under the next scope, even on failure.
    context.leaveScope();
    editTarget = { key: nextScopeKey };
    return reloadBlocks();
  }

  async function reloadBlocks() {
    clearPreview();
    const scopeKey = editTarget.key;
    const requestId = ++scopeLoadRequestId;
    const baselines = new SvelteMap(
      context.blocks.map(({ id, content, isModified, inheritance }) => [
        id,
        { content, isModified, inheritance },
      ]),
    );
    loadError = '';
    isLoadingData = true;

    try {
      const promptsResult = await listPrompts(scopedParams());
      if (requestId !== scopeLoadRequestId) {
        return false;
      }
      promptScopes = withAgentNames(
        normalizePromptScopes(promptsResult?.scopes, agents),
      );
      if (!promptScopes.some((scope) => scope.key === scopeKey)) {
        // The Agent scope vanished between listing its blocks and its scopes.
        // Never install those rows as the Default blocks.
        void applyScopeSelection('default');
        return false;
      }
      applyBlocks(promptsResult?.blocks, baselines);
      return true;
    } catch {
      if (requestId !== scopeLoadRequestId) {
        return false;
      }
      loadError = t('systemPrompt.error.loadFailed');
      return false;
    } finally {
      if (requestId === scopeLoadRequestId) {
        isLoadingData = false;
      }
    }
  }

  // The list carries editable text only. Generated content belongs to
  // the per-Agent preview and must never be copied into an editable draft.
  function applyBlocks(rawBlocks, baselines) {
    const source = Array.isArray(rawBlocks) ? rawBlocks : [];
    const previousById = new SvelteMap(
      context.blocks.map((block) => [block.id, block]),
    );

    context.blocks = source.map((raw) => {
      const editable = raw.editable === true && raw.kind === 'text';
      const previous = previousById.get(raw.id);
      const baseline = baselines?.get(raw.id);
      // A save can finish while the listing still carries an older snapshot.
      const savedWhileLoading =
        editable &&
        previous &&
        baseline &&
        (previous.content !== baseline.content ||
          previous.isModified !== baseline.isModified ||
          previous.inheritance !== baseline.inheritance);
      const content = savedWhileLoading
        ? previous.content
        : typeof raw.text === 'string'
          ? raw.text
          : '';
      // Preserve an in-flight unsaved edit across a re-list (e.g. after a
      // toggle/reorder of another block) so the user's typing is not lost.
      const keepDraft =
        editable &&
        (previous?.isDirty || previous?.isSaving || previous?.isBusy) &&
        previous.editedContent !== content;
      return {
        id: raw.id,
        owner: typeof raw.owner === 'string' ? raw.owner : 'always',
        kind: raw.kind === 'data' ? 'data' : 'text',
        source: typeof raw.source === 'string' ? raw.source : 'core',
        editable,
        enabled: raw.enabled !== false,
        content,
        editedContent: keepDraft ? previous.editedContent : content,
        isDirty: keepDraft,
        isModified: savedWhileLoading
          ? previous.isModified
          : editable && raw.is_modified === true,
        inheritance: savedWhileLoading
          ? previous.inheritance
          : typeof raw.inheritance === 'string'
            ? raw.inheritance
            : null,
        previewExpanded: previous?.previewExpanded ?? false,
        editorExpanded: previous?.editorExpanded ?? false,
        isSaving: previous?.isSaving ?? false,
        isBusy: previous?.isBusy ?? false,
      };
    });
  }

  function normalizePromptScopes(rawScopes, currentAgents) {
    const scopes = Array.isArray(rawScopes)
      ? rawScopes.map(normalizePromptScope).filter(Boolean)
      : [];

    const hasDefaultScope = scopes.some((scope) => scope.key === 'default');
    const availableScopes = hasDefaultScope
      ? scopes
      : [defaultPromptScope(), ...scopes];

    if (availableScopes.length > 1 || scopes.length > 0) {
      return availableScopes;
    }

    return [
      defaultPromptScope(),
      ...agentDisplayOrder(currentAgents)
        .filter((agent) => agent.custom_system_prompt_enabled)
        .map((agent) =>
          normalizePromptScope({
            type: 'agent',
            agent_id: agent.id,
            label: agentDisplayName(agent, agents),
          }),
        ),
    ];
  }

  function normalizePromptScope(scope) {
    if (!scope || typeof scope !== 'object') {
      return null;
    }

    if (scope.type === 'agent' && scope.agent_id) {
      return {
        key: `agent:${scope.agent_id}`,
        type: 'agent',
        agent_id: scope.agent_id,
        label: scope.label || scope.agent_id,
      };
    }

    if (!scope.type || scope.type === 'default') {
      return defaultPromptScope();
    }

    return null;
  }

  function defaultPromptScope() {
    return {
      key: 'default',
      type: 'default',
      label: t('systemPrompt.scope.default'),
    };
  }

  // An Identity Agent, or a Project Agent address (`agent@project`) that
  // `prompt.preview` resolves itself; anything else previews the first Agent.
  function resolvePreviewAgentId(agentId) {
    if (
      agents.some((agent) => agent.id === agentId) ||
      /^[^@]+@[^@]+$/u.test(agentId)
    ) {
      return agentId;
    }

    return agents[0]?.id ?? '';
  }

  function selectedScopePayload() {
    if (!isAgentScope) return null;
    return { type: 'agent', agent_id: editTarget.key.slice('agent:'.length) };
  }

  function scopedParams(baseParams = {}) {
    const scope = selectedScopePayload();
    return scope ? { ...baseParams, scope } : baseParams;
  }

  function previewParams() {
    if (isLoadingData || loadError) return null;
    const scope = selectedScopePayload();
    if (scope?.type === 'agent') {
      return { agent_id: scope.agent_id, scope };
    }

    if (!selectedAgentId) {
      return null;
    }

    return { agent_id: selectedAgentId, scope: { type: 'default' } };
  }

  function canRefreshPreview() {
    return Boolean(previewParams());
  }

  // -- Preview --------------------------------------------------------------
  function schedulePreviewRefresh() {
    clearPreviewRefreshTimer();
    previewRefreshTimer = setTimeout(() => {
      previewRefreshTimer = null;
      void refreshPreview();
    }, PREVIEW_REFRESH_DEBOUNCE_MS);
  }

  function clearPreviewRefreshTimer() {
    if (previewRefreshTimer !== null) {
      clearTimeout(previewRefreshTimer);
      previewRefreshTimer = null;
    }
  }

  function clearPreview() {
    clearPreviewRefreshTimer();
    previewRequestId += 1;
    preview = null;
    previewError = '';
    isRefreshingPreview = false;
  }

  async function refreshPreview() {
    const params = previewParams();
    if (!params) return;
    clearPreview();
    const requestId = previewRequestId;
    isRefreshingPreview = true;
    try {
      const result = await previewPrompt({
        ...params,
        include_tools: true,
        include_blocks: true,
      });
      if (requestId !== previewRequestId) return;
      preview = result;
    } catch {
      if (requestId !== previewRequestId) {
        return;
      }
      previewError = t('systemPrompt.error.previewFailed');
    } finally {
      if (requestId === previewRequestId) {
        isRefreshingPreview = false;
      }
    }
  }

  async function copyPreview() {
    const previewText = preview?.text;
    if (!previewText) {
      return;
    }

    try {
      await writeClipboardText(previewText);
      context.showToast(t('common.copied'), 'success');
    } catch {
      context.showToast(t('systemPrompt.error.copyFailed'), 'error');
    }
  }

  function destroy() {
    targetCatalog.dispose();
    scopeLoadRequestId += 1;
    previewRequestId += 1;
    clearPreviewRefreshTimer();
  }

  return {
    destroy,
    loadData,
    retryLoad,
    reloadAgents,
    followAgentRename,
    loadProjectTeams,
    resolveSelection,
    showSelection,
    reloadBlocks,
    scopedParams,
    canRefreshPreview,
    schedulePreviewRefresh,
    refreshPreview,
    copyPreview,
    get promptScopes() {
      return promptScopes;
    },
    get selectedScopeKey() {
      return editTarget.key;
    },
    get selectedAgentId() {
      return selectedAgentId;
    },
    get editTarget() {
      return editTarget;
    },
    get previewTools() {
      return preview?.tools ?? [];
    },
    get previewBlocks() {
      return previewBlocks;
    },
    get previewText() {
      return preview?.text ?? '';
    },
    get previewTokens() {
      return preview?.tokens ?? null;
    },
    get previewToolTokens() {
      return preview?.tool_tokens ?? null;
    },
    get previewToolCount() {
      return preview?.tool_count ?? null;
    },
    get previewError() {
      return previewError;
    },
    get loadError() {
      return loadError;
    },
    get isLoadingData() {
      return isLoadingData;
    },
    get isRefreshingPreview() {
      return isRefreshingPreview;
    },
    get isAgentScope() {
      return isAgentScope;
    },
    get previewingSharedDefault() {
      return (
        !isAgentScope &&
        promptScopes.some((scope) => scope.agent_id === selectedAgentId)
      );
    },
    get scopeOptions() {
      return scopeOptions;
    },
    get previewAgentOptions() {
      return previewAgentOptions;
    },
  };
}
