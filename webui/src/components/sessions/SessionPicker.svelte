<script>
  // Every fixed Session choice uses this control. It pages the Agent's
  // Session list, keeps the selected Session listed even when it is not on
  // a loaded page, and marks a missing selection as unavailable.
  import { onDestroy } from 'svelte';
  import { t } from '$lib/i18n.js';
  import { getSession, listSessions } from '$lib/api.js';
  import { sshLocation } from '$lib/computers.svelte.js';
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
    chatOnly = false,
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
  let listError = $state('');
  let selectedError = $state(null);
  // Only an explicit null from the point read confirms that the Session is gone.
  let detail = $state(undefined);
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
    listLoading = false;
    listError = '';
    if (target) void loadSessions(target);
  });

  $effect(() => {
    const target = agentId;
    const sessionId = value;
    const current = ++selectedRequest;
    detail = undefined;
    selectedError = null;
    selectedLoading = false;
    if (!target || !sessionId) return;
    selectedLoading = true;
    getSession(target, sessionId).then(
      (result) => {
        if (destroyed || current !== selectedRequest) return;
        const row = result?.session;
        if (row === null || row?.id === sessionId)
          detail = chatOnly && row?.is_personal_chat === false ? null : row;
        else selectedError = '';
        selectedLoading = false;
      },
      (failure) => {
        if (destroyed || current !== selectedRequest) return;
        selectedError = failure?.message ?? '';
        selectedLoading = false;
      },
    );
  });

  $effect(() => {
    selected =
      selectedError !== null
        ? (sessions.find((row) => row.id === value) ?? null)
        : (detail ?? null);
  });

  async function loadSessions(target, cursor = null) {
    const current = ++listRequest;
    listLoading = true;
    listError = '';
    try {
      const result = await listSessions(target, {
        limit: PAGE_SIZE,
        cursor,
        // All categories off is the server's personal Chat filter.
        includeCron: !chatOnly,
        includeChannels: !chatOnly,
        includeSubagents: !chatOnly,
        includeMemoryReflections: !chatOnly,
        includeSkillReflections: !chatOnly,
      });
      if (destroyed || current !== listRequest) return;
      const rows = result?.sessions ?? [];
      sessions = cursor ? [...sessions, ...rows] : rows;
      nextCursor = result?.next_cursor ?? null;
    } catch (failure) {
      if (!destroyed && current === listRequest) listError = failure.message;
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
      : sshLocation(row.ssh_directory) || t('sessionPicker.workspace');
    return `${place} · ${row.id}`;
  }

  // Each option shows only the Session's title; the rest is in its tooltip.
  let options = $derived.by(() => {
    const rows = sessions.filter((row) => detail !== null || row.id !== value);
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
  {#if listError}<Banner variant="error" role="alert"
      >{t('sessionPicker.loadError')} {listError}</Banner
    >{/if}
  {#if selectedError !== null && !selected}<Banner variant="error" role="alert"
      >{t('sessionPicker.selectionError')} {selectedError}</Banner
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
