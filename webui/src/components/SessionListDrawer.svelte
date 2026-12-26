<script>
  import {
    approvalSessions as sessionsForApproval,
    approvalSessionKey,
  } from '$lib/permissionApprovals.js';
  import { t } from '$lib/i18n.js';
  import ContributionSurface from './extensions/ContributionSurface.svelte';
  import { portal } from '$lib/dropdownPanel.js';
  import { useNavigation } from '$lib/navigation.svelte.js';
  import Toggle from './ui/Toggle.svelte';
  import Banner from './ui/Banner.svelte';
  import Button from './ui/Button.svelte';
  import EmptyState from './ui/EmptyState.svelte';
  import TabList from './ui/TabList.svelte';

  import { asText } from './sessions/presentation.js';
  import SessionRow from './sessions/SessionRow.svelte';
  import SessionProjectGroups from './sessions/SessionProjectGroups.svelte';
  import { tooltip } from '$lib/tooltip.js';
  import NewSessionIcon from './chat/NewSessionIcon.svelte';

  import { createSessionListFilters } from '$lib/sessionListView.js';
  import { contextMenuAnchor } from './ui/contextMenu.js';
  import ContextMenu from './ui/ContextMenu.svelte';
  import ConfirmDialog from './ui/ConfirmDialog.svelte';
  import ArchiveDeleteOption from './archive/ArchiveDeleteOption.svelte';
  import SessionCompactionPolicyDialog from './sessions/SessionCompactionPolicyDialog.svelte';
  import { getContext, untrack } from 'svelte';
  import { createSessionList } from './sessions/list.svelte.js';
  import { createSessionActions } from './sessions/actions.svelte.js';
  import { createSessionMenus } from './sessions/menus.svelte.js';
  import { sessionListWidth } from './sessions/width.svelte.js';
  import PaneResizeHandle from './ui/PaneResizeHandle.svelte';
  import './sessions/sessions.css';

  let {
    agentId = '',
    currentSessionId = '',
    // Bumped when Session-list continuity is uncertain (replay gap or server
    // restart): the list reloads whatever it shows.
    reloadToken = 0,
    // App's bounded window of `resource_changed(kind:"sessions")` scopes. The
    // list reloads (coalesced) only for scopes naming an Agent it lists, so a
    // new or renamed Session from another window appears automatically.
    invalidations = [],
    // Roster of addressable agents ({ address, name }) the "All agents"
    // filter lists sessions for — the same set the Chat agent bars show.
    agents = [],
    // Lean projection of Chat's live unread state. It overlays the last
    // session.list snapshot so an already-open drawer reacts immediately.
    liveActivity = [],
    // App's live Session activity (lib/sessionActivity.js), null before the
    // first connection: whether each row works or waits.
    sessionActivity = null,
    // Persisted filter state from the parent (ChatView). On first mount this
    // is null and the filters default; on remount (panel reopened) the
    // previously chosen filters are restored so toggling the panel doesn't
    // reset the user's filter selection.
    initialFilters = null,
    // Called with the full filter object whenever a filter changes, so the
    // parent can persist it across panel close/reopen cycles.
    onFiltersChange = () => {},
    // Called with (sessionId, agentAddress, isSubAgentSession) when a row is
    // picked — the address routes cross-agent selections, the flag drives the
    // sub-agent footer banner in ChatView.
    onSessionSelected = () => {},
    // Open in split view for a row (`{ label, open(target) }` with target
    // `{ agentAddress, sessionId, subAgent }`); null leaves it out of the
    // row menu.
    otherArea = null,
    // Called after a successful delete with { deletedSessionId, nextSessionId,
    // agentAddress } so ChatView can navigate if it was viewing the removed
    // session (#2).
    onSessionDeleted = () => {},
    // Optional focus intent for a confirmed delete. Captured after the dialog
    // restores focus, passed to completion, and released on success or error.
    onSessionDeleteStarted = null,
    // Called with (agentAddress, sessionId, effectivePolicy) after a Session
    // Compaction Policy is saved, so Chat applies it without another read.
    onCompactionPolicyChange = () => {},
    // Registered Projects ({ project_id, display_name }) in the user's
    // order: they name and order the groups of the by-Project view.
    projects = [],
    // Stores a new Project order (every Project id, in order); moving a
    // group calls it. Returns a promise that settles once it is saved.
    onReorderProjects = async () => {},
    // Every Project's Team ({ projectId, members: [{ agent_id, display_name }] })
    // for the Agent names of Team rows and the "+" Agent choice.
    projectTeams = [],
    // Called with (projectId, agentAddress) when a group's "+" asks for a new
    // Session of that Agent in that Project (null: the Workspace).
    onNewSessionInProject = () => {},
    // New session with the displayed Agent, the list's first entry in every
    // view; the Agent bar offers it only while the list is closed.
    onNewSession = () => {},
    newSessionDisabled = false,
  } = $props();
  const menus = createSessionMenus();
  // The Sessions with a Tool call waiting for the user's approval, by
  // `agent address::session id`; their rows say so before anything else.
  const permissionApprovals = getContext('permissionApprovals');
  let approvalSessions = $derived(
    new Set(
      (permissionApprovals?.requests ?? []).flatMap((request) =>
        sessionsForApproval(request).map(approvalSessionKey),
      ),
    ),
  );
  // The open row menu (./ui/ContextMenu.svelte) and the row it belongs to.
  let rowMenu = $state(null);
  let rowMenuKey = $state(null);
  const closeRowMenu = () => {
    rowMenu = null;
    rowMenuKey = null;
  };
  const actions = createSessionActions({
    get agentId() {
      return agentId;
    },
    get closeMenu() {
      return closeRowMenu;
    },
    get loadSessions() {
      return list.loadSessions;
    },
    get onSessionDeleted() {
      return onSessionDeleted;
    },
    get onSessionDeleteStarted() {
      return onSessionDeleteStarted;
    },
    get onCompactionPolicyChange() {
      return onCompactionPolicyChange;
    },
  });

  let filters = $state({
    ...createSessionListFilters(),
    ...untrack(() => initialFilters),
  });
  // Deduplicated roster the All-agents filter loads sessions for.
  let rosterAgents = $derived.by(() => {
    const seenAddresses = [];
    const roster = [];
    for (const entry of Array.isArray(agents) ? agents : []) {
      const address = asText(entry?.address);
      if (!address || seenAddresses.includes(address)) {
        continue;
      }
      seenAddresses.push(address);
      roster.push({ address, name: asText(entry?.name) || address });
    }
    return roster;
  });

  const list = createSessionList({
    get agentId() {
      return agentId;
    },
    get currentSessionId() {
      return currentSessionId;
    },
    get filters() {
      return filters;
    },
    get rosterAgents() {
      return rosterAgents;
    },
    get reloadToken() {
      return reloadToken;
    },
    get invalidations() {
      return invalidations;
    },
    get liveActivity() {
      return liveActivity;
    },
    get sessionActivity() {
      return sessionActivity;
    },
    get onSessionSelected() {
      return onSessionSelected;
    },
  });

  // The header names whose Sessions the list shows.
  let headerTitle = $derived(
    filters.view === 'projects'
      ? t('sessions.projects.title')
      : filters.view === 'all'
        ? t('sessions.view.all')
        : rosterAgents.find((entry) => entry.address === asText(agentId))
            ?.name || t('sessions.title'),
  );

  const SESSION_FILTER_ROWS = [
    {
      key: 'channels',
      label: () => t('sessions.filters.channels'),
    },
    {
      key: 'subagents',
      label: () => t('sessions.filters.subagents'),
    },
    {
      key: 'memoryReflections',
      label: () => t('sessions.filters.memoryReflections'),
    },
    {
      key: 'skillReflections',
      label: () => t('sessions.filters.skillReflections'),
    },
    {
      key: 'cron',
      label: () => t('sessions.filters.cron'),
    },
  ];

  const activeFilters = $derived(
    SESSION_FILTER_ROWS.filter((row) => filters[row.key]),
  );
  const activeFilterCount = $derived(activeFilters.length);
  // The filter trigger names the hidden categories it currently shows.
  function filterTooltip() {
    if (!activeFilterCount) {
      return {
        title: t('sessions.filtersAria'),
        text: t('sessions.filters.noneActive'),
      };
    }
    return {
      title: t('sessions.filters.activeTitle'),
      text: activeFilters.map((row) => row.label()).join('\n'),
    };
  }

  const setFilter = (key, checked) => {
    filters = { ...filters, [key]: checked };
    onFiltersChange(filters);
  };

  // The separator on the list's right edge resizes it.
  let drawerElement = $state(null);
  let resizing = $state(false);

  function openMenu(menu, key = null) {
    menus.closeFilterMenu();
    rowMenuKey = key;
    rowMenu = menu;
  }

  const openRowMenu = (session, event) => {
    const openElsewhere = otherArea
      ? [
          {
            id: 'open-in-other-area',
            label: otherArea.label,
            group: 'open',
            onSelect: () =>
              otherArea.open({
                agentAddress: session.agent_address || asText(agentId),
                sessionId: session.id,
                subAgent: session.is_subagent_session === true,
              }),
          },
        ]
      : [];

    openMenu(
      {
        ...contextMenuAnchor(event),
        label: t('sessions.actions'),
        items: [
          ...openElsewhere,
          {
            id: 'pin',
            label: session.pinned_at ? t('sessions.unpin') : t('sessions.pin'),
            onSelect: () => actions.togglePin(session),
          },
          {
            id: 'rename',
            label: t('sessions.rename'),
            onSelect: () => actions.startRename(session),
          },
          {
            id: 'compaction-policy',
            label: t('sessions.compactionPolicy'),
            onSelect: () => actions.startPolicyEdit(session),
          },
          {
            id: 'delete',
            label: t('sessions.delete'),
            danger: true,
            group: 'delete',
            onSelect: () => actions.requestDelete(session),
          },
        ],
      },
      sessionRowKey(session),
    );
  };

  // Close the filter dropdown on an outside click or Escape, mirroring the
  // Dropdown primitive. Its panel is portaled, so the original trigger area
  // and the document-root panel count as inside.
  const handleDocumentMouseDown = (event) => {
    if (
      event.target instanceof Element &&
      menus.filterMenuOpen &&
      (event.target.closest('.session-drawer__filter') ||
        menus.filterMenuElement?.contains(event.target))
    ) {
      return;
    }
    menus.closeFilterMenu();
  };

  const handleDocumentKeyDown = (event) => {
    if (event.key === 'Escape') {
      menus.closeFilterMenu();
    }
  };

  const handleWindowScroll = (event) => {
    if (
      event.target instanceof Node &&
      menus.filterMenuElement?.contains(event.target)
    ) {
      return;
    }
    menus.closeFilterMenu();
  };

  $effect(() => {
    if (!menus.filterMenuOpen) {
      return undefined;
    }

    window.addEventListener('scroll', handleWindowScroll, true);
    return () => {
      window.removeEventListener('scroll', handleWindowScroll, true);
    };
  });

  // Back and Forward close an open filter menu first.
  const shell = useNavigation();
  $effect(() => {
    if (!menus.filterMenuOpen) return;
    return shell?.registerLayer({
      close: () => menus.closeFilterMenu(),
    });
  });

  const handleListScroll = (event) => {
    if (!list.hasMoreToDisplay || list.loadingMore) {
      return;
    }
    const el = event.currentTarget;
    if (el.scrollTop + el.clientHeight >= el.scrollHeight - 60) {
      list.loadMoreSessions();
    }
  };

  const sessionRowKey = (session) =>
    `${session.agent_address || asText(agentId)}::${session.id}`;
</script>

{#snippet rows(sessions, agentNames = null)}
  {#each sessions as session (sessionRowKey(session))}
    {@const key = sessionRowKey(session)}
    <SessionRow
      {session}
      {agentId}
      {list}
      {actions}
      {rosterAgents}
      {agentNames}
      rowSessions={agentNames ? sessions : list.sessionsWithLiveActivity}
      menuOpen={rowMenuKey === key}
      approvalPending={approvalSessions.has(key)}
      onOpenMenu={openRowMenu}
    />
  {/each}
{/snippet}

<svelte:document
  onmousedown={handleDocumentMouseDown}
  onkeydown={handleDocumentKeyDown}
/>

<svelte:window onresize={menus.closeFilterMenu} />

{#snippet agentViewIcon()}
  <svg
    viewBox="0 0 20 20"
    fill="none"
    stroke="currentColor"
    stroke-width="1.5"
    stroke-linecap="round"
    aria-hidden="true"
  >
    <circle cx="10" cy="6" r="2.5" />
    <path d="M5 16v-1.5a5 5 0 0 1 10 0V16" />
  </svg>
{/snippet}

{#snippet allAgentsViewIcon()}
  <svg
    viewBox="0 0 20 20"
    fill="none"
    stroke="currentColor"
    stroke-width="1.5"
    stroke-linecap="round"
    aria-hidden="true"
  >
    <circle cx="7" cy="6" r="2.5" />
    <path
      d="M2 16v-1.5a5 5 0 0 1 10 0V16M13 3.7a2.5 2.5 0 0 1 0 4.6M15 10a4 4 0 0 1 3 4v2"
    />
  </svg>
{/snippet}

{#snippet projectsViewIcon()}
  <svg
    viewBox="0 0 20 20"
    fill="none"
    stroke="currentColor"
    stroke-width="1.5"
    stroke-linejoin="round"
    aria-hidden="true"
  >
    <path
      d="M2.5 5.5a1.5 1.5 0 0 1 1.5-1.5h3.6l1.8 2h6.6a1.5 1.5 0 0 1 1.5 1.5v7a1.5 1.5 0 0 1-1.5 1.5H4a1.5 1.5 0 0 1-1.5-1.5z"
    />
  </svg>
{/snippet}

<aside
  bind:this={drawerElement}
  class="session-drawer"
  class:session-drawer--resizing={resizing}
  aria-label={t('sessions.title')}
  data-floating-beside
  style:--session-drawer-width={`${sessionListWidth.value}px`}
>
  {#snippet sessionControls()}
    <div class="session-drawer__header">
      <h3 class="session-drawer__title">{headerTitle}</h3>
      <TabList
        class="session-drawer__view"
        appearance="segmented"
        density="compact"
        ariaLabel={t('sessions.view.aria')}
        value={filters.view}
        onChange={(view) => setFilter('view', view)}
        items={[
          {
            id: 'agent',
            label: t('sessions.view.agent'),
            tooltip: t('sessions.view.agentHint'),
            icon: agentViewIcon,
          },
          {
            id: 'all',
            label: t('sessions.view.all'),
            tooltip: t('sessions.view.allHint'),
            icon: allAgentsViewIcon,
          },
          {
            id: 'projects',
            label: t('sessions.view.projects'),
            tooltip: t('sessions.view.projectsHint'),
            icon: projectsViewIcon,
          },
        ]}
      />
      <div class="session-drawer__filter">
        <button
          type="button"
          class="session-drawer__icon-button session-drawer__filter-trigger"
          class:session-drawer__filter-trigger--active={activeFilterCount > 0}
          class:session-drawer__filter-trigger--open={menus.filterMenuOpen}
          aria-label={t('sessions.filtersAria')}
          aria-haspopup="menu"
          aria-expanded={menus.filterMenuOpen}
          use:tooltip={filterTooltip}
          onclick={(event) => menus.toggleFilterMenu(event.currentTarget)}
        >
          <svg viewBox="0 0 16 16" aria-hidden="true">
            <path
              d="M1.75 2.75h12.5M3.75 8h8.5M6.25 13.25h3.5"
              fill="none"
              stroke="currentColor"
              stroke-width="1.6"
              stroke-linecap="round"
            />
          </svg>
          {#if activeFilterCount > 0}
            <span
              class="session-drawer__filter-count"
              aria-label={t('sessions.filtersActive', {
                count: activeFilterCount,
              })}
            >
              {activeFilterCount}
            </span>
          {/if}
        </button>
        {#if menus.filterMenuOpen}
          <div
            bind:this={menus.filterMenuElement}
            use:portal
            class="session-drawer__filter-menu"
            role="menu"
            data-placement={menus.filterMenuPlacement}
            data-positioning="fixed"
            style={menus.filterMenuStyle}
          >
            {#each SESSION_FILTER_ROWS as filterRow (filterRow.key)}
              <div
                class="session-drawer__filter-row"
                role="menuitemcheckbox"
                aria-checked={filters[filterRow.key]}
              >
                <span>{filterRow.label()}</span>
                <Toggle
                  size="sm"
                  checked={filters[filterRow.key]}
                  ariaLabel={filterRow.label()}
                  onChange={(checked) => setFilter(filterRow.key, checked)}
                />
              </div>
            {/each}
          </div>
        {/if}
      </div>
    </div>
  {/snippet}
  {#snippet newSessionControl()}
    <button
      type="button"
      class="session-drawer__new"
      aria-keyshortcuts="Control+Shift+O"
      disabled={newSessionDisabled}
      use:tooltip={t('chat.newSessionShortcut')}
      onclick={() => onNewSession()}
    >
      <NewSessionIcon />
      <span>{t('chat.newSession')}</span>
    </button>
  {/snippet}
  <ContributionSurface
    surface="chat.sessions"
    context={{
      agent_id: agentId,
      session_id: currentSessionId,
      has_session: Boolean(currentSessionId),
      view: 'chat',
    }}
    data={{ filters: { ...filters } }}
    builtins={[
      {
        id: 'core:chat.sessions.controls',
        title: t('sessions.title'),
        order: 10,
        render: sessionControls,
      },
      {
        id: 'core:chat.sessions.new',
        title: t('chat.newSession'),
        order: 20,
        render: newSessionControl,
      },
    ]}
  />

  {#if actions.actionError}
    <p class="session-drawer__state session-drawer__state--error" role="alert">
      {actions.actionError}
    </p>
  {/if}

  {#if filters.view === 'projects'}
    <SessionProjectGroups
      {agentId}
      {rosterAgents}
      {list}
      {projects}
      {projectTeams}
      {liveActivity}
      {sessionActivity}
      collapsedProjects={filters.collapsedProjects}
      onCollapsedChange={(keys) => setFilter('collapsedProjects', keys)}
      {onReorderProjects}
      {onNewSessionInProject}
      onOpenMenu={openMenu}
      {rows}
    />
  {:else if list.sessionState.error}
    <Banner variant="error" class="session-drawer__load-error" role="alert">
      <span>{list.sessionState.error}</span>
      <Button
        variant="secondary"
        disabled={list.sessionState.loading || !agentId}
        onClick={() => list.loadSessions()}
      >
        {t('common.retry')}
      </Button>
    </Banner>
  {:else if list.sessionState.loading && list.sessionState.sessions.length === 0}
    <p class="session-drawer__state">
      {t('sessions.loading')}
    </p>
  {:else if list.sessionState.sessions.length === 0}
    <EmptyState
      density="compact"
      class="session-drawer__empty-layout"
      title={t('chat.sessions.emptyTitle')}
      description={filters.view === 'all'
        ? t('sessions.no_sessions_all')
        : t('sessions.no_sessions')}
    />
  {:else if list.visibleSessions.length === 0}
    <EmptyState
      density="compact"
      class="session-drawer__empty-layout"
      title={t('sessions.noImportantTitle')}
      description={t('sessions.noImportantDescription')}
    />
  {:else}
    <ul class="session-drawer__list" onscroll={handleListScroll}>
      {@render rows(list.visibleSessions)}
    </ul>
    {#if list.hasMoreToDisplay}
      <p class="session-drawer__more-hint">
        {t('sessions.moreHint', {
          count: list.remainingSessionCount,
        })}
      </p>
    {/if}
  {/if}
</aside>
<PaneResizeHandle
  width={sessionListWidth}
  pane={drawerElement}
  label={t('sessions.resize')}
  bind:resizing
  class="session-drawer__resize"
/>

<ContextMenu menu={rowMenu} onClose={closeRowMenu} />

{#if actions.deleteConfirmSession}
  <ConfirmDialog
    title={actions.deleteConfirmTitle}
    body={actions.deleteConfirmMessage}
    confirmLabel={actions.deletePermanently
      ? t('archive.deletePermanently')
      : t('common.delete')}
    onConfirm={actions.confirmDelete}
    onCancel={actions.cancelDelete}
  >
    {#snippet bodyExtra()}
      <ArchiveDeleteOption
        permanent={actions.deletePermanently}
        onChange={(next) => (actions.deletePermanently = next)}
      />
    {/snippet}
  </ConfirmDialog>
{/if}

<SessionCompactionPolicyDialog {actions} />
