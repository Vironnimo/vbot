<script>
  // Picks one existing Session of an Agent: every choice of a fixed Session
  // (Automations, Desktop Voice) uses this control, so it looks and reads the
  // same everywhere. It pages the Agent's Session list, keeps the selected
  // Session listed even when it is not on a loaded page, and marks a selected
  // Session the Agent no longer has as unavailable.
  import { onDestroy } from 'svelte';
  import { t } from '$lib/i18n.js';
  import { getSession, listSessions } from '$lib/api.js';
  import { sessionDisplayName } from '$lib/sessionListView.js';
  import SearchableDropdown from '../SearchableDropdown.svelte';
  import Banner from '../ui/Banner.svelte';

  const PAGE_SIZE = 100;
  // The list stays readable even beside a narrow trigger.
  const PANEL_MIN_WIDTH = 320;

  let {
    id,
    // Agent address whose Sessions are offered; empty disables the picker.
    agentId = '',
    // Selected Session id, or null.
    value = null,
    disabled = false,
    ariaLabel = t('sessionPicker.label'),
    // `[{project_id, display_name}]` naming the Sessions' Projects.
    projects = [],
    onValueChange = () => {},
    // The selected Session's list summary, or null while unknown or missing;
    // `selectedLoading` is true while it is being looked up.
    selected = $bindable(null),
    selectedLoading = $bindable(false),
  } = $props();

  let sessions = $state([]);
  let nextCursor = $state(null);
  let listLoading = $state(false);
  let error = $state('');
  let listRequest = 0;
  let selectedRequest = 0;
  let destroyed = false;

  onDestroy(() => {
    destroyed = true;
    listRequest += 1;
    selectedRequest += 1;
  });

  $effect(() => {
    const target = agentId;
    listRequest += 1;
    sessions = [];
    nextCursor = null;
    error = '';
    if (target) void loadSessions(target);
  });

  $effect(() => {
    const target = agentId;
    const sessionId = value;
    const current = ++selectedRequest;
    selected = null;
    selectedLoading = false;
    if (!target || !sessionId) return;
    selectedLoading = true;
    getSession(target, sessionId).then(
      (result) => {
        if (destroyed || current !== selectedRequest) return;
        selected = result?.session ?? null;
        selectedLoading = false;
      },
      (failure) => {
        if (destroyed || current !== selectedRequest) return;
        error = failure.message;
        selectedLoading = false;
      },
    );
  });

  async function loadSessions(target, cursor = null) {
    const current = ++listRequest;
    listLoading = true;
    error = '';
    try {
      const result = await listSessions(target, {
        limit: PAGE_SIZE,
        cursor,
        includeCron: true,
        includeChannels: true,
      });
      if (destroyed || current !== listRequest) return;
      const rows = result?.sessions ?? [];
      sessions = cursor ? [...sessions, ...rows] : rows;
      nextCursor = result?.next_cursor ?? null;
    } catch (failure) {
      if (!destroyed && current === listRequest) error = failure.message;
    } finally {
      if (!destroyed && current === listRequest) listLoading = false;
    }
  }

  function projectName(projectId) {
    return (
      projects.find((project) => project.project_id === projectId)
        ?.display_name || projectId
    );
  }

  // Where a Session works and its id: shown on hover, searchable.
  function sessionDetails(row) {
    const place = row.working_project_id
      ? projectName(row.working_project_id)
      : t('sessionPicker.workspace');
    return `${place} · ${row.id}`;
  }

  // Each option shows only the Session's title; the rest is in its tooltip.
  let options = $derived.by(() => {
    const rows = [...sessions];
    if (selected && !rows.some((row) => row.id === selected.id))
      rows.unshift(selected);
    const result = rows.map((row) => {
      const title = sessionDisplayName(row);
      const details = sessionDetails(row);
      return {
        value: row.id,
        label: title,
        searchText: `${title} ${details}`,
        tooltip: { text: `${title}\n${details}`, placement: 'right' },
      };
    });
    if (value && !result.some((option) => option.value === value)) {
      result.unshift({
        value,
        label: selectedLoading
          ? t('common.loading')
          : t('sessionPicker.unavailable'),
        tooltip: { text: value, placement: 'right' },
        disabled: true,
      });
    }
    return result;
  });
  let triggerTooltip = $derived(
    selected
      ? `${sessionDisplayName(selected)}\n${sessionDetails(selected)}`
      : '',
  );
</script>

<div class="session-picker">
  <SearchableDropdown
    {id}
    disabled={disabled || !agentId}
    value={value ?? ''}
    {options}
    {ariaLabel}
    {triggerTooltip}
    panelMinWidth={PANEL_MIN_WIDTH}
    placeholder={listLoading
      ? t('common.loading')
      : t('sessionPicker.placeholder')}
    searchPlaceholder={t('sessionPicker.search')}
    emptyLabel={t('sessionPicker.empty')}
    footerActionLabel={nextCursor ? t('sessionPicker.more') : ''}
    onFooterAction={() => loadSessions(agentId, nextCursor)}
    {onValueChange}
  />
  {#if error}<Banner variant="error"
      >{t('sessionPicker.loadError')} {error}</Banner
    >{/if}
</div>

<style>
  .session-picker {
    display: flex;
    width: min(360px, 100%);
    min-width: 0;
    flex-direction: column;
    gap: var(--space-sm);
  }

  .session-picker > :global(.searchable-dropdown) {
    width: 100%;
  }
</style>
