<script>
  import { t } from '$lib/i18n.js';
  import {
    agentProfileParams,
    useAgentProfileBinding,
  } from '$lib/agentProfileBinding.js';
  import { onDestroy, untrack } from 'svelte';
  import Button from '../ui/Button.svelte';
  import DisclosureRow from '../ui/DisclosureRow.svelte';
  import Banner from '../ui/Banner.svelte';
  import StatusChip from '../ui/StatusChip.svelte';
  import TextArea from '../ui/TextArea.svelte';
  import ConfirmDialog from '../ui/ConfirmDialog.svelte';
  import ProjectMemoryHistory from './ProjectMemoryHistory.svelte';
  import '../../styles/memory.css';
  import {
    listAgentMemories,
    addAgentMemory,
    replaceAgentMemory,
    removeAgentMemory,
    listProjectMemories,
    addProjectMemory,
    replaceProjectMemory,
    removeProjectMemory,
    revertProjectMemory,
  } from '$lib/api.js';
  let {
    agentId = '',
    projectId = '',
    scopes = ['agent', 'user'],
    activeScopes = [],
    refreshToken = 0,
    onToast = () => {},
    viewErrorMessage = (error, fallback) => error?.message || fallback,
  } = $props();
  const editorId = $props.id();
  const binding = useAgentProfileBinding();

  let memoryPanelOpen = $state(false);

  let memoriesLoaded = $state(false);

  let memoriesLoading = $state(false);

  let memoryError = $state('');

  let memoriesByScope = $state({ agent: [], user: [], project: [] });
  let scopeVersions = $state({});

  let memoryDrafts = $state({ agent: '', user: '', project: '' });

  let editingMemory = $state(null);

  let deletingMemory = $state(null);

  let memoryMutation = $state('');

  let pendingMemoryResponse = $state(null);

  // Only edits and deletions depend on the displayed positions. New
  // entry drafts stay mounted even when the list above them changes.
  let holdEntries = $derived(
    Boolean(editingMemory || deletingMemory || memoryMutation),
  );
  let revertDisabled = $derived(
    holdEntries || Boolean(memoryDrafts.project.trim()),
  );

  // Entry ids are positions. A fresh list can confirm the version we
  // opened, but it cannot reassign the draft to a newer occupant.
  let editChanged = $derived(
    editingMemory &&
      pendingMemoryResponse &&
      pendingMemoryResponse.scope_versions?.[editingMemory.scope] !==
        editingMemory.scopeVersion,
  );

  let historyRefresh = $state(0);

  let memoryRequestId = 0;
  let mutationRequestId = 0;

  let lastMemoriesRefreshToken = null;

  // The closed row shows the entry count, so the entries load with the
  // owner; opening the row reads them again. Changing owners remounts
  // this editor. A live Agent rename keeps it and its open draft.
  $effect(() => {
    if (!(projectId || agentId)) return;
    untrack(() => {
      void loadAgentMemoryEntries({ showLoading: false });
    });
  });
  $effect(() => {
    if (!memoryPanelOpen) return;
    untrack(() => {
      if (!memoriesLoading && Boolean(agentId || projectId)) {
        void loadAgentMemoryEntries({
          showLoading: !memoriesLoaded,
        });
      }
    });
  });

  async function loadAgentMemoryEntries(options = {}) {
    const ownerId = projectId || agentId;
    if (!ownerId) {
      return;
    }
    const requestId = ++memoryRequestId;
    if (options.showLoading !== false) {
      memoriesLoading = true;
    }
    memoryError = '';
    try {
      const result = await (projectId
        ? listProjectMemories(ownerId)
        : listAgentMemories(ownerId, agentProfileParams(binding, ownerId)));
      if (destroyed || requestId !== memoryRequestId) {
        return;
      }
      if (memoriesLoaded && holdEntries) {
        pendingMemoryResponse = result;
      } else {
        applyMemoryResponse(result);
        memoriesLoaded = true;
      }
    } catch (error) {
      if (destroyed || requestId !== memoryRequestId) {
        return;
      }
      memoryError = viewErrorMessage(error, t('memory.loadError'));
    } finally {
      if (!destroyed && requestId === memoryRequestId) {
        memoriesLoading = false;
      }
    }
  }

  function applyMemoryResponse(result) {
    const scopes = result?.scopes;
    scopeVersions = result?.scope_versions ?? {};
    memoriesByScope = {
      agent: normalizeMemoryEntries(scopes?.agent, 'agent'),
      user: normalizeMemoryEntries(scopes?.user, 'user'),
      project: normalizeMemoryEntries(scopes?.project, 'project'),
    };
  }

  function beginMemoryMutation(action) {
    mutationRequestId = ++memoryRequestId;
    memoriesLoading = false;
    memoryMutation = action;
    memoryError = '';
  }

  function applyMemoryMutation(result) {
    // An overlapping read can predate this write or include an even
    // newer one. Supersede it and settle the ordering with a fresh read.
    const readOverlapped = memoryRequestId !== mutationRequestId;
    memoryRequestId += 1;
    memoriesLoading = false;
    memoryError = '';
    pendingMemoryResponse = null;
    if (result?.refresh_required) {
      memoriesLoaded = false;
      memoryError = t('memory.savedReloadRequired');
      return;
    }
    applyMemoryResponse(result);
    memoriesLoaded = true;
    if (readOverlapped) void loadAgentMemoryEntries({ showLoading: false });
  }

  function normalizeMemoryEntries(entries, scope) {
    if (!Array.isArray(entries)) {
      return [];
    }
    return entries
      .filter(
        (entry) =>
          Number.isInteger(entry?.id) &&
          entry.id > 0 &&
          typeof entry?.content === 'string',
      )
      .map((entry) => ({ id: entry.id, scope, content: entry.content }));
  }

  function memoryEntries(scope) {
    return Array.isArray(memoriesByScope[scope]) ? memoriesByScope[scope] : [];
  }

  function memoryScopeActive(scope) {
    return activeScopes.includes(scope);
  }

  function memoryScopeLabel(scope) {
    if (scope === 'project') return t('memory.scope.project');
    return scope === 'agent' ? t('memory.scope.agent') : t('memory.scope.user');
  }

  function memoryScopeDescription(scope) {
    if (scope === 'project') return t('memory.scope.projectDescription');
    return scope === 'agent'
      ? t('memory.scope.agentDescription')
      : t('memory.scope.userDescription');
  }

  function memoryScopeState(scope) {
    return memoryScopeActive(scope) ? t('memory.active') : t('memory.inactive');
  }

  function memoryCountLabel(count) {
    return count === 1
      ? t('memory.countOne')
      : t('memory.countMany', { count });
  }

  function totalMemoryCount() {
    return scopes.reduce(
      (total, scope) => total + memoryEntries(scope).length,
      0,
    );
  }

  async function addMemoryEntry(scope) {
    const ownerId = projectId || agentId;
    const content = memoryDrafts[scope]?.trim();
    if (!ownerId || !content || holdEntries) {
      return;
    }
    beginMemoryMutation(`add:${scope}`);
    try {
      const result = await (projectId
        ? addProjectMemory(ownerId, content)
        : addAgentMemory(
            ownerId,
            scope,
            content,
            agentProfileParams(binding, ownerId),
          ));
      if (destroyed) {
        return;
      }
      applyMemoryMutation(result);
      historyRefresh += 1;
      memoryDrafts[scope] = '';
      onToast(t('memory.saved'));
    } catch (error) {
      if (!destroyed) {
        memoryError = viewErrorMessage(error, t('memory.saveError'));
      }
    } finally {
      if (!destroyed) {
        memoryMutation = '';
      }
    }
  }

  function memoryEntryTarget(scope, entry) {
    return {
      scope,
      id: entry.id,
      scopeVersion: scopeVersions[scope],
    };
  }

  function entryMutationOptions(target) {
    return {
      ...(projectId ? {} : agentProfileParams(binding, agentId)),
      expected_scope_version: target.scopeVersion,
    };
  }

  function startEditingMemory(scope, entry) {
    if (memoryMutation) {
      return;
    }
    editingMemory = {
      ...memoryEntryTarget(scope, entry),
      content: entry.content,
    };
    memoryError = '';
  }

  function cancelEditingMemory() {
    editingMemory = null;
  }

  async function saveEditedMemory() {
    const ownerId = projectId || agentId;
    const edit = editingMemory;
    const content = edit?.content?.trim();
    if (!ownerId || !edit || !content || editChanged || memoryMutation) {
      return;
    }
    beginMemoryMutation(`replace:${edit.scope}:${edit.id}`);
    try {
      const result = await (projectId
        ? replaceProjectMemory(
            ownerId,
            edit.id,
            content,
            entryMutationOptions(edit),
          )
        : replaceAgentMemory(
            ownerId,
            edit.scope,
            edit.id,
            content,
            entryMutationOptions(edit),
          ));
      if (destroyed) {
        return;
      }
      applyMemoryMutation(result);
      historyRefresh += 1;
      editingMemory = null;
      onToast(t('memory.updated'));
    } catch (error) {
      if (!destroyed) {
        memoryError = viewErrorMessage(error, t('memory.saveError'));
      }
    } finally {
      if (!destroyed) {
        memoryMutation = '';
      }
    }
  }

  function requestDeleteMemory(scope, entry) {
    if (memoryMutation) {
      return;
    }
    deletingMemory = memoryEntryTarget(scope, entry);
  }

  function cancelDeleteMemory() {
    deletingMemory = null;
  }

  async function deleteMemoryEntry() {
    const ownerId = projectId || agentId;
    const target = deletingMemory;
    if (!ownerId || !target || memoryMutation) {
      return;
    }
    deletingMemory = null;
    beginMemoryMutation(`remove:${target.scope}:${target.id}`);
    try {
      const result = await (projectId
        ? removeProjectMemory(ownerId, target.id, entryMutationOptions(target))
        : removeAgentMemory(
            ownerId,
            target.scope,
            target.id,
            entryMutationOptions(target),
          ));
      if (destroyed) {
        return;
      }
      applyMemoryMutation(result);
      historyRefresh += 1;
      if (
        editingMemory?.scope === target.scope &&
        editingMemory?.id === target.id
      ) {
        editingMemory = null;
      }
      onToast(t('memory.deleted'));
    } catch (error) {
      if (!destroyed) {
        memoryError = viewErrorMessage(error, t('memory.deleteError'));
      }
    } finally {
      if (!destroyed) {
        memoryMutation = '';
      }
    }
  }

  // The history panel can unmount while a revert is in flight or when
  // the committed result requires a fresh list. Keep the write here.
  async function revertMemoryRevision(revision) {
    if (!projectId || revertDisabled) return;
    pendingMemoryResponse = null;
    beginMemoryMutation('revert');
    try {
      const result = await revertProjectMemory(projectId, revision);
      if (destroyed) return;
      applyMemoryMutation(result);
      historyRefresh += 1;
      if (result.revisions?.length === 0) {
        onToast(t('memory.history.alreadyReverted'), 'info');
      } else {
        onToast(t('memory.history.reverted'));
      }
    } catch (error) {
      if (!destroyed) {
        memoryError = viewErrorMessage(error, t('memory.history.revertError'));
      }
    } finally {
      if (!destroyed) memoryMutation = '';
    }
  }

  let destroyed = false;
  $effect(() => {
    if (lastMemoriesRefreshToken === null) {
      lastMemoriesRefreshToken = refreshToken;
      return;
    }
    if (refreshToken === lastMemoriesRefreshToken) {
      return;
    }
    lastMemoriesRefreshToken = refreshToken;
    if (agentId || projectId) {
      void loadAgentMemoryEntries({ showLoading: false });
    }
  });
  $effect(() => {
    if (!pendingMemoryResponse || holdEntries) {
      return;
    }
    const response = pendingMemoryResponse;
    pendingMemoryResponse = null;
    applyMemoryResponse(response);
    memoriesLoaded = true;
    editingMemory = null;
  });
  onDestroy(() => {
    destroyed = true;
    memoryRequestId += 1;
  });
</script>

<!-- A disclosure row of the surrounding group, like Commands at Session
     start: the entry count while closed, the entries by scope when open. -->
<DisclosureRow
  label={t('memory.entries')}
  summary={memoriesLoaded ? memoryCountLabel(totalMemoryCount()) : ''}
  toggleLabel={t('memory.manage')}
  bind:open={memoryPanelOpen}
  attached={false}
  blockId={`memory-manager-${editorId}`}
  blockClass="memory-editor agents-view__memory-manager"
>
  {#if memoryPanelOpen}
    {#if memoriesLoading && !memoriesLoaded}
      <Banner variant="neutral" aria-live="polite">
        {t('memory.loading')}
      </Banner>
    {/if}

    {#if memoryError}
      <Banner variant="error" role="alert">
        <span>{memoryError}</span>
        <Button variant="secondary" onClick={() => loadAgentMemoryEntries()}>
          {t('memory.reload')}
        </Button>
      </Banner>
    {/if}
    {#if editChanged}
      <Banner variant="warn" role="alert">{t('memory.editChanged')}</Banner>
    {/if}

    {#if memoriesLoaded}
      {#each scopes as scope (scope)}
        {@const entries = memoryEntries(scope)}
        <section
          class="agents-view__memory-scope"
          class:agents-view__memory-scope--inactive={!memoryScopeActive(scope)}
          aria-labelledby={`memory-${editorId}-${scope}-title`}
        >
          <div class="agents-view__memory-scope-header">
            <div class="agents-view__memory-scope-copy">
              <div class="agents-view__memory-scope-title-row">
                <h4 id={`memory-${editorId}-${scope}-title`}>
                  {memoryScopeLabel(scope)}
                </h4>
                <StatusChip
                  variant={memoryScopeActive(scope) ? 'success' : 'neutral'}
                >
                  {memoryScopeState(scope)}
                </StatusChip>
              </div>
              <p>{memoryScopeDescription(scope)}</p>
            </div>
            <span class="agents-view__memory-count">
              {memoryCountLabel(entries.length)}
            </span>
          </div>

          {#if entries.length === 0}
            <p class="agents-view__memory-empty">
              {t('memory.emptyTitle')}
            </p>
          {:else}
            <ol class="agents-view__memory-list">
              {#each entries as entry (entry.id)}
                <li class="agents-view__memory-entry">
                  <span class="agents-view__memory-entry-id">
                    {entry.id}
                  </span>
                  {#if editingMemory?.scope === scope && editingMemory?.id === entry.id}
                    <div class="agents-view__memory-entry-editor">
                      <TextArea
                        rows={3}
                        value={editingMemory.content}
                        ariaLabel={t('memory.editLabel')}
                        onInput={(next) => {
                          editingMemory.content = next;
                        }}
                        disabled={Boolean(memoryMutation)}
                      />
                      <div class="agents-view__memory-entry-actions">
                        <Button
                          variant="secondary"
                          onClick={cancelEditingMemory}
                          disabled={Boolean(memoryMutation)}
                        >
                          {t('common.cancel')}
                        </Button>
                        <Button
                          variant="primary"
                          onClick={saveEditedMemory}
                          loading={memoryMutation.startsWith('replace:')}
                          disabled={editChanged ||
                            !editingMemory.content.trim()}
                        >
                          {t('common.save')}
                        </Button>
                      </div>
                    </div>
                  {:else}
                    <p class="agents-view__memory-entry-content">
                      {entry.content}
                    </p>
                    <div class="agents-view__memory-entry-actions">
                      <Button
                        variant="tertiary"
                        onClick={() => startEditingMemory(scope, entry)}
                        disabled={Boolean(editingMemory || memoryMutation)}
                      >
                        {t('common.edit')}
                      </Button>
                      <Button
                        variant="tertiary"
                        class="agents-view__memory-delete"
                        onClick={() => requestDeleteMemory(scope, entry)}
                        disabled={Boolean(editingMemory || memoryMutation)}
                      >
                        {t('common.delete')}
                      </Button>
                    </div>
                  {/if}
                </li>
              {/each}
            </ol>
          {/if}

          <div class="agents-view__memory-add">
            <TextArea
              rows={2}
              value={memoryDrafts[scope]}
              placeholder={t('memory.addPlaceholder')}
              ariaLabel={t('memory.addLabel', {
                category: memoryScopeLabel(scope),
              })}
              onInput={(next) => {
                memoryDrafts[scope] = next;
              }}
              disabled={Boolean(memoryMutation)}
            />
            <Button
              variant="secondary"
              onClick={() => addMemoryEntry(scope)}
              loading={memoryMutation === `add:${scope}`}
              disabled={holdEntries || !memoryDrafts[scope].trim()}
            >
              {t('memory.add')}
            </Button>
          </div>
        </section>
      {/each}
    {/if}
    {#if projectId && memoriesLoaded}
      <ProjectMemoryHistory
        {projectId}
        refreshToken={`${refreshToken}:${historyRefresh}`}
        disabled={revertDisabled}
        onRevert={revertMemoryRevision}
      />
    {/if}
  {/if}
  {#if deletingMemory}
    <ConfirmDialog
      title={t('memory.deleteConfirmTitle')}
      body={t('memory.deleteConfirmBody')}
      confirmLabel={t('memory.deleteConfirmAction')}
      onConfirm={deleteMemoryEntry}
      onCancel={cancelDeleteMemory}
    />
  {/if}
</DisclosureRow>
