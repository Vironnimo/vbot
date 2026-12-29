<script>
  // Settings -> Archive, below the retention setting: the deleted Agents,
  // Projects and Sessions (and older archived files) that vBot keeps until
  // they are deleted permanently. The list pages `archive.list` newest first
  // under a kind and an Agent/Project filter; an entry opens as a sub-page in
  // place of the list. Restore, "Restore as" (also opened by a restore that
  // meets a taken id) and permanent deletion of one entry, a selection or
  // every matching entry run from here, each deletion after a confirmation.
  import { onDestroy, tick, untrack } from 'svelte';
  import { SvelteSet } from 'svelte/reactivity';

  import ArchiveEntryDetail from './ArchiveEntryDetail.svelte';
  import ArchiveEntryList from './ArchiveEntryList.svelte';
  import ArchiveRestoreDialog from './ArchiveRestoreDialog.svelte';
  import Dropdown from '../Dropdown.svelte';
  import Banner from '../ui/Banner.svelte';
  import Button from '../ui/Button.svelte';
  import Checkbox from '../ui/Checkbox.svelte';
  import ConfirmDialog from '../ui/ConfirmDialog.svelte';
  import EmptyState from '../ui/EmptyState.svelte';
  import {
    listArchiveEntries,
    previewArchivePurge,
    purgeArchiveEntries,
    restoreArchiveEntry,
    showArchiveEntry,
  } from '$lib/api.js';
  import {
    applyArchiveRetention,
    archiveRetention,
  } from '$lib/archiveRetention.svelte.js';
  import {
    ARCHIVE_PAGE_SIZE,
    ARCHIVE_PURGE_BATCH,
    archiveErrorText,
    archiveFilters,
    archiveKindOptions,
    archiveNames,
    archiveScopeOptions,
    canRestoreAs,
    hasArchiveFilters,
    isPurgeable,
    mayHoldUserFolders,
    purgeConfirmText,
    purgeConfirmTitle,
    purgeResultToast,
    restoreConflictText,
    restoreWarningsText,
    RETENTION_UNKNOWN,
  } from '$lib/archiveView.js';
  import { t } from '$lib/i18n.js';
  import { createStandaloneNavigation } from '$lib/navigation.svelte.js';

  const noop = () => {};
  // `archive.list` returns at most this many entries per call.
  const LIST_LIMIT_MAX = 200;

  let {
    // The place is the shown entry; an empty place shows the list. Filters
    // are not places.
    navigation = createStandaloneNavigation(),
    // Whether the panel is on screen. It loads its list when first shown;
    // archive changes while hidden reload it when it is shown again.
    active = true,
    agents = [],
    projects = [],
    archiveRefreshToken = 0,
    agentsRefreshToken = 0,
    projectsRefreshToken = 0,
    sessionsRefreshToken = 0,
    onToast = noop,
  } = $props();

  let filters = $state({ kind: '', scope: '' });
  let entries = $state([]);
  let nextCursor = $state(null);
  let listLoading = $state(true);
  let listLoaded = $state(false);
  let loadingMore = $state(false);
  let listError = $state('');
  const selectedIds = new SvelteSet();

  let detail = $state(null);
  let detailEntryId = $state('');
  let detailLoading = $state(false);
  let detailError = $state('');
  let detailNotFound = $state(false);
  let detailView = $state();

  // A restore or a deletion is running.
  let busy = $state(false);
  let countingAll = $state(false);
  // The deletion awaiting confirmation: { mode: 'one' | 'selected' | 'all',
  // entryIds, confirmationToken, filters, count, name, holdsOwnFolders, kept }.
  let purgeConfirm = $state(null);
  // The open "Restore as" dialog: { entry, conflictText, error }.
  let restoreAs = $state(null);

  let listRequest = 0;
  let moreRequest = null;
  let detailRequest = 0;
  let detailVisit = 0;
  let bulkPreviewVisit = 0;
  let disposed = false;
  let lastArchiveToken = null;
  let lastScopeTokens = null;
  // The list misses archive changes while hidden.
  let listStale = true;
  // Settings supply the days even when the Archive cannot read them.
  // Render dates with the period from the same list snapshot.
  let listedRetentionDays = untrack(() => archiveRetention.days);
  let retentionDays = $state();

  let shownEntryId = $derived(navigation.place[0] ?? '');
  let names = $derived(archiveNames({ agents, projects, entries }));
  let kindOptions = $derived(archiveKindOptions());
  let scopeOptions = $derived(
    archiveScopeOptions({ ...names, entries, scope: filters.scope }),
  );
  let filtered = $derived(hasArchiveFilters(filters));
  let purgeableIds = $derived(
    entries.filter(isPurgeable).map((entry) => entry.entry_id),
  );
  let allSelected = $derived(
    purgeableIds.length > 0 && purgeableIds.every((id) => selectedIds.has(id)),
  );
  let countText = $derived.by(() => {
    if (selectedIds.size > 0) {
      return t('archive.selection.count', { count: selectedIds.size });
    }
    if (nextCursor) return t('archive.count.shown', { count: entries.length });
    return entries.length === 1
      ? t('archive.count.one')
      : t('archive.count.many', { count: entries.length });
  });

  onDestroy(() => {
    disposed = true;
    listRequest += 1;
    detailRequest += 1;
  });

  // Showing the panel loads a list it has not loaded yet or that missed
  // archive changes.
  $effect(() => {
    if (!active) return;
    untrack(() => {
      if (!listStale) return;
      listStale = false;
      void loadList({ keepCount: listLoaded });
    });
  });

  // Any archive change reloads the list and the shown entry.
  $effect(() => {
    const token = archiveRefreshToken;
    untrack(() => {
      if (lastArchiveToken === null || token === lastArchiveToken) {
        lastArchiveToken = token;
        return;
      }
      lastArchiveToken = token;
      reloadChanged();
    });
  });

  // A period saved in Settings moves every automatic deletion date; one an
  // `archive.list` answer brought is already in that answer.
  $effect(() => {
    const days = archiveRetention.days;
    untrack(() => {
      if (days === listedRetentionDays) return;
      listedRetentionDays = days;
      // Even the first list request may still carry the old period.
      if (listRequest) reloadChanged();
    });
  });

  // Live Agents, Projects and Sessions decide whether the shown entry can be
  // restored under its own id.
  $effect(() => {
    const tokens = `${agentsRefreshToken}:${projectsRefreshToken}:${sessionsRefreshToken}`;
    untrack(() => {
      if (lastScopeTokens === null || tokens === lastScopeTokens) {
        lastScopeTokens = tokens;
        return;
      }
      lastScopeTokens = tokens;
      if (detailEntryId) void loadDetail(detailEntryId, { quiet: true });
    });
  });

  // Place -> shown entry.
  $effect(() => {
    const entryId = shownEntryId;
    untrack(() => {
      if (entryId === detailEntryId) return;
      if (entryId) {
        void loadDetail(entryId);
        void tick().then(() => detailView?.focus());
      } else {
        void closeDetail(detailEntryId);
      }
    });
  });

  $effect(() => {
    if (!active || shownEntryId) untrack(retirePurgePreview);
    if (purgeConfirm && !purgeTargetShown(purgeConfirm)) purgeConfirm = null;
  });

  function errorText(error) {
    return typeof error?.message === 'string' ? error.message.trim() : '';
  }

  function snapshotRetention(result) {
    return result?.retention_unknown
      ? RETENTION_UNKNOWN
      : result?.retention_days;
  }

  function adoptRetention(result) {
    retentionDays = snapshotRetention(result);
    applyArchiveRetention(result?.retention_days, {
      unknown: result?.retention_unknown === true,
    });
    listedRetentionDays = archiveRetention.days;
  }

  // Reloads what a change made stale: the list (while hidden, once it is
  // shown again) and the shown entry.
  function reloadChanged() {
    void loadList({ keepCount: true });
    if (detailEntryId) void loadDetail(detailEntryId, { quiet: true });
  }

  async function loadList({ keepCount = false, through = null } = {}) {
    if (disposed) return;
    const request = ++listRequest;
    resetPagination();
    if (!active) {
      listStale = true;
      return;
    }
    const loaded = keepCount ? entries.length : 0;
    const limit = Math.min(
      LIST_LIMIT_MAX,
      through
        ? loaded + ARCHIVE_PAGE_SIZE
        : Math.max(ARCHIVE_PAGE_SIZE, loaded),
    );
    listLoading = true;
    try {
      let result = await listArchiveEntries({
        ...archiveFilters(filters),
        limit,
      });
      if (disposed || request !== listRequest) return;
      const period = snapshotRetention(result);
      const refreshed = [...(result.entries ?? [])];
      // Newer entries can push a selection or a requested next page beyond
      // the first response. Follow its oldest position in archive.list's
      // descending (archived_at, entry_id) order.
      while (result.next_cursor && (through || selectedIds.size)) {
        const cursor = result.next_cursor;
        const last =
          through ??
          entries.findLast((entry) => selectedIds.has(entry.entry_id));
        if (
          !last ||
          cursor.archived_at < last.archived_at ||
          (cursor.archived_at === last.archived_at &&
            cursor.entry_id <= last.entry_id)
        )
          break;
        result = await listArchiveEntries({
          ...archiveFilters(filters),
          cursor,
          limit: LIST_LIMIT_MAX,
        });
        if (disposed || request !== listRequest) return;
        if (snapshotRetention(result) !== period) {
          // The period changed mid-refresh. Keep the last consistent list
          // and let the user retry before confirming any selection.
          listError = t('archive.loadError');
          return;
        }
        refreshed.push(...result.entries);
      }
      resetPagination();
      entries = refreshed;
      nextCursor = result?.next_cursor ?? null;
      adoptRetention(result);
      listError = '';
      listLoaded = true;
      const listed = new Set(
        entries.filter(isPurgeable).map((entry) => entry.entry_id),
      );
      for (const id of [...selectedIds]) {
        if (!listed.has(id)) selectedIds.delete(id);
      }
      return true;
    } catch (error) {
      if (disposed || request !== listRequest) return;
      listError = [t('archive.loadError'), errorText(error)]
        .filter(Boolean)
        .join(' ');
    } finally {
      if (request === listRequest) listLoading = false;
    }
  }

  async function loadMore() {
    if (!nextCursor || loadingMore || listLoading) return;
    const request = {};
    moreRequest = request;
    loadingMore = true;
    try {
      const result = await listArchiveEntries({
        ...archiveFilters(filters),
        cursor: nextCursor,
        limit: ARCHIVE_PAGE_SIZE,
      });
      if (disposed || request !== moreRequest) return;
      if (snapshotRetention(result) !== retentionDays) {
        // A different client changed retention. Only the server can supply
        // the new dates for the rows we already displayed.
        return loadList({
          keepCount: true,
          through: result.entries.at(-1) ?? entries.at(-1),
        });
      }
      const known = new Set(entries.map((entry) => entry.entry_id));
      entries = [
        ...entries,
        ...(result?.entries ?? []).filter(
          (entry) => !known.has(entry.entry_id),
        ),
      ];
      nextCursor = result?.next_cursor ?? null;
      adoptRetention(result);
      listError = '';
    } catch (error) {
      if (disposed || request !== moreRequest) return;
      listError = [t('archive.loadError'), errorText(error)]
        .filter(Boolean)
        .join(' ');
    } finally {
      if (request === moreRequest) resetPagination();
    }
  }

  function resetPagination() {
    moreRequest = null;
    loadingMore = false;
  }

  function setFilter(field, value) {
    if (filters[field] === value) return;
    retirePurgePreview();
    filters = { ...filters, [field]: value };
    listLoaded = false;
    listError = '';
    selectedIds.clear();
    entries = [];
    nextCursor = null;
    void loadList();
  }

  async function loadDetail(entryId, { quiet = false } = {}) {
    const request = ++detailRequest;
    if (detailEntryId !== entryId) {
      detailVisit += 1;
      restoreAs = null;
    }
    detailEntryId = entryId;
    if (!quiet) {
      detail = null;
      detailNotFound = false;
    }
    detailLoading = true;
    detailError = '';
    try {
      const result = await showArchiveEntry(entryId);
      if (disposed || request !== detailRequest) return;
      detail = result;
      detailNotFound = false;
    } catch (error) {
      if (disposed || request !== detailRequest) return;
      if (error?.code === 'archive_entry_not_found') {
        detail = null;
        detailNotFound = true;
      } else {
        detailError = [t('archive.detail.loadError'), errorText(error)]
          .filter(Boolean)
          .join(' ');
      }
    } finally {
      if (request === detailRequest) detailLoading = false;
    }
  }

  async function closeDetail(previousId) {
    detailRequest += 1;
    detailVisit += 1;
    detailEntryId = '';
    detail = null;
    detailLoading = false;
    detailError = '';
    detailNotFound = false;
    restoreAs = null;
    await tick();
    // Focus left with the replaced entry page; return it to the entry's row.
    if (document.activeElement && document.activeElement !== document.body) {
      return;
    }
    const row = [...document.querySelectorAll('.archive-row')].find(
      (item) => item.dataset.entryId === previousId,
    );
    row?.querySelector('.archive-row__main')?.focus();
  }

  function openEntry(entryId) {
    navigation.navigate([entryId]);
  }

  function toggleSelected(entryId, selected) {
    retirePurgePreview();
    if (selected) selectedIds.add(entryId);
    else selectedIds.delete(entryId);
  }

  function toggleAll(selected) {
    retirePurgePreview();
    if (!selected) {
      selectedIds.clear();
      return;
    }
    for (const id of purgeableIds) selectedIds.add(id);
  }

  function isCurrentDetail(entryId, visit) {
    return (
      !disposed && active && shownEntryId === entryId && detailVisit === visit
    );
  }

  async function restoreShown() {
    const entry = detail?.entry;
    if (!entry || busy) return;
    busy = true;
    const visit = detailVisit;
    try {
      const result = await restoreArchiveEntry(entry.entry_id);
      await finishRestore(entry, result, visit);
    } catch (error) {
      if (!isCurrentDetail(entry.entry_id, visit)) return;
      if (
        error?.code === 'archive_restore_conflict' &&
        canRestoreAs(entry, null)
      ) {
        restoreAs = {
          entry,
          conflictText: restoreConflictText(error),
          error: '',
        };
      } else {
        onToast({
          title: t('archive.restore.error'),
          message: archiveErrorText(error),
          variant: 'error',
        });
      }
      void loadDetail(entry.entry_id, { quiet: true });
    } finally {
      busy = false;
    }
  }

  function openRestoreAs() {
    const entry = detail?.entry;
    if (!entry || busy) return;
    restoreAs = { entry, conflictText: '', error: '' };
  }

  async function submitRestoreAs(targetId) {
    const entry = restoreAs?.entry;
    if (!entry || busy) return;
    busy = true;
    const visit = detailVisit;
    restoreAs = { ...restoreAs, error: '' };
    try {
      const result = await restoreArchiveEntry(entry.entry_id, { targetId });
      await finishRestore(entry, result, visit);
    } catch (error) {
      if (!isCurrentDetail(entry.entry_id, visit) || !restoreAs) return;
      restoreAs = {
        ...restoreAs,
        conflictText: '',
        error:
          error?.code === 'archive_restore_conflict'
            ? restoreConflictText(error)
            : archiveErrorText(error),
      };
    } finally {
      busy = false;
    }
  }

  async function finishRestore(entry, result, visit) {
    const warnings = restoreWarningsText(result);
    onToast({
      title: t('archive.restore.success', {
        name: entry.label || entry.subject_id,
      }),
      message: warnings,
      variant: warnings ? 'warn' : 'success',
    });
    restoreAs = null;
    selectedIds.delete(entry.entry_id);
    void loadList({ keepCount: true });
    // Going up is a Back step when the list is the previous entry, and Back
    // closes an open dialog instead of navigating: let "Restore as" close
    // first.
    await tick();
    if (isCurrentDetail(entry.entry_id, visit)) navigation.up([]);
  }

  function requestPurgeShown() {
    const entry = detail?.entry;
    if (!entry || busy || !isPurgeable(entry)) return;
    const trees = detail?.files?.trees ?? [];
    purgeConfirm = {
      mode: 'one',
      entryIds: [entry.entry_id],
      name: entry.label || entry.subject_id,
      count: 1,
      holdsOwnFolders:
        mayHoldUserFolders(entry) || trees.some((tree) => tree.user_folder),
    };
  }

  async function requestPurgeSelected() {
    if (busy || selectedIds.size === 0) return;
    const visit = ++bulkPreviewVisit;
    if (
      !(await loadList({ keepCount: true })) ||
      visit !== bulkPreviewVisit ||
      disposed ||
      !active ||
      shownEntryId ||
      busy ||
      !selectedIds.size
    )
      return;
    const selected = entries.filter((entry) => selectedIds.has(entry.entry_id));
    purgeConfirm = {
      mode: 'selected',
      entryIds: selected.map((entry) => entry.entry_id),
      count: selected.length,
      holdsOwnFolders: selected.some(mayHoldUserFolders),
    };
  }

  function retirePurgePreview() {
    bulkPreviewVisit += 1;
    countingAll = false;
    if (purgeConfirm?.mode !== 'one') purgeConfirm = null;
  }

  function purgeTargetShown(confirm) {
    return (
      active &&
      shownEntryId === (confirm.mode === 'one' ? confirm.entryIds[0] : '')
    );
  }

  // The server records the exact entries behind the count shown in the dialog.
  async function requestPurgeAll() {
    if (busy || countingAll) return;
    const originalFilters = filters;
    const filterSnapshot = { ...originalFilters };
    const visit = ++bulkPreviewVisit;
    const isCurrentList = () =>
      !disposed &&
      active &&
      !shownEntryId &&
      bulkPreviewVisit === visit &&
      filters === originalFilters &&
      !busy &&
      !purgeConfirm &&
      selectedIds.size === 0;
    countingAll = true;
    try {
      const preview = await previewArchivePurge(archiveFilters(filterSnapshot));
      if (!isCurrentList()) return;
      const { count, kept, confirmation_token: confirmationToken } = preview;
      if (count === 0) {
        onToast({
          title: kept
            ? t('archive.purgeAll.onlyOwnFolders')
            : t('archive.purgeAll.nothing'),
          variant: 'info',
        });
        return;
      }
      purgeConfirm = {
        mode: 'all',
        confirmationToken,
        filters: filterSnapshot,
        count,
        holdsOwnFolders: false,
        kept,
      };
    } catch (error) {
      if (!isCurrentList()) return;
      onToast({
        title: t('archive.loadError'),
        message: archiveErrorText(error),
        variant: 'error',
      });
    } finally {
      if (bulkPreviewVisit === visit) countingAll = false;
    }
  }

  async function purgeInBatches(entryIds, progress) {
    const result = progress.result;
    for (let start = 0; start < entryIds.length; start += ARCHIVE_PURGE_BATCH) {
      const ids = entryIds.slice(start, start + ARCHIVE_PURGE_BATCH);
      const batch = await purgeArchiveEntries({ entryIds: ids });
      for (const key of Object.keys(result)) {
        result[key].push(...(batch?.[key] ?? []));
      }
      progress.confirmed += ids.length;
      for (const id of ids) selectedIds.delete(id);
    }
    return result;
  }

  async function confirmPurge() {
    const confirm = purgeConfirm;
    purgeConfirm = null;
    if (!confirm || busy || !purgeTargetShown(confirm)) return;
    const visit = detailVisit;
    busy = true;
    const progress = {
      confirmed: 0,
      result: { purged: [], pending: [], skipped: [], gone: [] },
    };
    try {
      const result =
        confirm.mode === 'all'
          ? await purgeArchiveEntries({
              confirmationToken: confirm.confirmationToken,
            })
          : await purgeInBatches(confirm.entryIds, progress);
      onToast(
        purgeResultToast(result, {
          name: confirm.mode === 'one' ? confirm.name : '',
        }),
      );
      if (
        confirm.mode === 'one' &&
        isCurrentDetail(confirm.entryIds[0], visit)
      ) {
        navigation.up([]);
      }
    } catch (error) {
      const partial =
        confirm.mode === 'selected' && confirm.count > ARCHIVE_PURGE_BATCH;
      const remaining = confirm.count - progress.confirmed;
      const { purged, pending, skipped, gone } = progress.result;
      onToast({
        title: partial
          ? t('archive.purge.incomplete')
          : t('archive.purge.error'),
        message: partial
          ? [
              t('archive.purge.batchReport', {
                purged: purged.length,
                pending: pending.length,
                skipped: skipped.length,
                gone: gone.length,
                unknown: Math.min(remaining, ARCHIVE_PURGE_BATCH),
                unsent: Math.max(0, remaining - ARCHIVE_PURGE_BATCH),
              }),
              archiveErrorText(error),
            ].join(' ')
          : archiveErrorText(error),
        variant: 'error',
      });
    } finally {
      busy = false;
      void loadList({ keepCount: true });
    }
  }
</script>

<div class="archive-entries">
  {#if shownEntryId}
    <ArchiveEntryDetail
      bind:this={detailView}
      entryId={shownEntryId}
      {detail}
      loading={detailLoading}
      error={detailError}
      notFound={detailNotFound}
      {busy}
      retentionDays={snapshotRetention(detail)}
      agentNames={names.agentNames}
      projectNames={names.projectNames}
      onBack={() => navigation.up([])}
      onRetry={() => loadDetail(shownEntryId)}
      onRestore={restoreShown}
      onRestoreAs={openRestoreAs}
      onPurge={requestPurgeShown}
      onOpenEntry={openEntry}
    />
  {:else}
    <div class="archive-toolbar">
      <div class="archive-filters">
        <Dropdown
          value={filters.kind}
          options={kindOptions}
          ariaLabel={t('archive.filter.kind')}
          triggerClass="archive-filter"
          onValueChange={(value) => setFilter('kind', value)}
        />
        <Dropdown
          value={filters.scope}
          options={scopeOptions}
          ariaLabel={t('archive.filter.scope')}
          triggerClass="archive-filter"
          panelMinWidth={240}
          onValueChange={(value) => setFilter('scope', value)}
        />
      </div>
    </div>

    {#if listError}
      <Banner variant="error" aria-live="polite"
        ><span>{listError}</span><Button
          variant="secondary"
          onClick={() => loadList({ keepCount: listLoaded })}
          >{t('common.retry')}</Button
        ></Banner
      >
    {/if}

    {#if listLoading && entries.length === 0}
      <Banner variant="neutral">{t('common.loading')}</Banner>
    {:else if listLoaded && entries.length === 0}
      <EmptyState
        title={filtered ? t('archive.emptyFiltered') : t('archive.empty')}
        description={filtered ? '' : t('archive.emptyDescription')}
      />
    {:else if entries.length > 0}
      <div class="archive-list-head">
        <Checkbox
          class="archive-list-head__select"
          checked={allSelected}
          indeterminate={selectedIds.size > 0 && !allSelected}
          disabled={purgeableIds.length === 0 || busy}
          onChange={toggleAll}>{countText}</Checkbox
        >
        <div class="archive-list-head__actions">
          {#if selectedIds.size > 0}
            <Button
              variant="tertiary"
              disabled={busy}
              onClick={() => selectedIds.clear()}
              >{t('archive.selection.clear')}</Button
            >
            <Button
              variant="danger"
              disabled={busy || listLoading}
              onClick={requestPurgeSelected}
              >{t('archive.deletePermanently')}</Button
            >
          {:else}
            <Button
              variant="danger"
              disabled={busy || (!nextCursor && purgeableIds.length === 0)}
              loading={countingAll}
              onClick={requestPurgeAll}
              >{filtered
                ? t('archive.purgeAll.matching')
                : t('archive.purgeAll.everything')}</Button
            >
          {/if}
        </div>
      </div>
      <div class="archive-list-body">
        <ArchiveEntryList
          {entries}
          {retentionDays}
          agentNames={names.agentNames}
          projectNames={names.projectNames}
          {selectedIds}
          onToggle={toggleSelected}
          onOpen={openEntry}
        />
        {#if nextCursor}
          <div class="archive-more">
            <Button
              variant="secondary"
              loading={loadingMore}
              disabled={loadingMore || listLoading}
              onClick={loadMore}>{t('archive.loadMore')}</Button
            >
          </div>
        {/if}
      </div>
    {/if}
  {/if}
</div>

{#if purgeConfirm}
  <ConfirmDialog
    title={purgeConfirmTitle(purgeConfirm)}
    body={purgeConfirmText(purgeConfirm)}
    confirmLabel={purgeConfirm.mode === 'all' &&
    !hasArchiveFilters(purgeConfirm.filters)
      ? t('archive.purgeAll.everythingAction')
      : t('archive.deletePermanently')}
    onConfirm={confirmPurge}
    onCancel={() => (purgeConfirm = null)}
  />
{/if}

{#if restoreAs}
  <ArchiveRestoreDialog
    entry={restoreAs.entry}
    conflictText={restoreAs.conflictText}
    error={restoreAs.error}
    {busy}
    onSubmit={submitRestoreAs}
    onClose={() => {
      if (!busy) restoreAs = null;
    }}
  />
{/if}

<style>
  .archive-entries {
    display: flex;
    min-width: 0;
    flex-direction: column;
    gap: 12px;
  }

  .archive-filters {
    display: flex;
    flex-wrap: wrap;
    gap: 8px;
  }

  .archive-filters :global(.archive-filter) {
    min-width: 180px;
  }

  /* The selection and its actions stay at the top of the Settings content
     while it scrolls the list below them. */
  .archive-list-head {
    position: sticky;
    z-index: 1;
    top: calc(-1 * var(--settings-content-inset-top, 0px));
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    justify-content: space-between;
    gap: 8px 12px;
    min-height: 44px;
    padding: 4px 18px;
    color: var(--text-med);
    background: var(--bg);
    font-size: var(--fs-body-sm);
  }

  .archive-list-head :global(.archive-list-head__select) {
    width: auto;
  }

  .archive-list-head__actions {
    display: flex;
    align-items: center;
    gap: 8px;
  }

  .archive-more {
    display: flex;
    justify-content: center;
    padding-top: 14px;
  }

  @media (max-width: 640px) {
    .archive-filters,
    .archive-filters :global(.dropdown) {
      width: 100%;
    }

    .archive-filters :global(.archive-filter) {
      min-width: 0;
      width: 100%;
    }

    .archive-list-head {
      padding: 4px 12px;
    }
  }
</style>
