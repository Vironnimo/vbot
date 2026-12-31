<script>
  import ContributionSurface from '../extensions/ContributionSurface.svelte';
  import { isChatAgent } from '$lib/agentPlacement.js';
  import { tick } from 'svelte';

  import { formatAgentAddress } from '$lib/agentAddress.js';
  import { t } from '$lib/i18n.js';
  import { tooltip } from '$lib/tooltip.js';
  import Button from '../ui/Button.svelte';
  import ContextMenu from '../ui/ContextMenu.svelte';
  import { contextMenuAnchor, isContextMenuKey } from '../ui/contextMenu.js';
  import SearchableDropdown from '../SearchableDropdown.svelte';
  import NewSessionIcon from './NewSessionIcon.svelte';
  import {
    agentActivityState,
    agentActivityTooltip,
  } from './agentActivityTooltip.js';

  // Room for longer names and unread counts under the compact trigger.
  const AGENT_PANEL_MIN_WIDTH = 260;
  // The roster's inline padding, which leaves room for focus rings.
  const ROSTER_INSET = 2;
  const ACTIVITY_STATUSES = new Set([
    'approval',
    'running',
    'waiting',
    'unread',
  ]);
  // The Project groups this browser opened or closed in the picker.
  const EXPANDED_PROJECTS_KEY = 'vbot.chat.agentPicker.expandedProjects';

  let {
    uiContext = {},
    titleId = 'chat-title',
    // Identity Agents in roster order.
    agents = [],
    // Project Teams, each a collapsible group after the Identity Agents:
    // [{ projectId, name, warning, members: [{ agent_id, display_name,
    // model, thinkingEffort }] }]. A Project without members is left out.
    projectGroups = [],
    // Per-Agent activity keyed by Agent address (a bare Identity Agent id or
    // `agent@project`): { status: 'approval' | 'running' | 'waiting' |
    // 'unread' | 'idle',
    // unreadCount, latestUnreadAt, work }. `work` is what the Agent's working
    // or waiting Sessions do together (`agentSessionActivity`), null while
    // they are idle.
    agentActivity = {},
    // The address of the Agent whose Session is shown.
    selectedAddress = '',
    // The name of a displayed Agent that is not in the picker (the hidden
    // Librarian, or an Agent deleted while its Session is shown): the bar
    // shows it as the current Agent.
    displayedAgentName = '',
    loadingAgents = false,
    onConfigureAgent = null,
    onSelectAgent = () => {},
    // The Session list beside the chat: whether it is open, and its toggle.
    // While it is open, the list itself offers New session, so the bar does
    // not.
    sessionListOpen = false,
    sessionListDisabled = false,
    onToggleSessionList = () => {},
    newSessionDisabled = false,
    onNewSession = () => {},
    // Actions for this Chat area at the bar's end, such as Split.
    actions = undefined,
    liveAction = null,
    // The Session information panel at the right: whether it is open, its id,
    // the toggle's id, how much work runs (marked on the toggle), and the
    // toggle itself. The toggle sits at the bar's very end.
    searchOpen = false,
    searchDisabled = true,
    onSearch = () => {},
    infoPanelOpen = false,
    infoPanelDisabled = false,
    infoPanelId = undefined,
    infoToggleId = undefined,
    infoRunningCount = 0,
    onToggleInfoPanel = () => {},
    // Open in split view for an Agent tab (`{ label, open(target) }`); null
    // leaves the tabs without a context menu.
    otherArea = null,
  } = $props();

  let infoToggleLabel = $derived(
    infoPanelOpen
      ? t('chat.activity.close')
      : infoRunningCount === 1
        ? t('chat.activity.openOneRunning')
        : infoRunningCount > 1
          ? t('chat.activity.openManyRunning', { count: infoRunningCount })
          : t('chat.activity.open'),
  );

  // The open Agent tab menu (../ui/ContextMenu.svelte), or null.
  let agentMenu = $state(null);

  // A right click or the context menu key on an Agent tab offers to show the
  // Agent in the other Chat area.
  function openAgentMenu(entry, event) {
    if ((!otherArea && !onConfigureAgent) || event.defaultPrevented) return;
    event.preventDefault();
    agentMenu = {
      ...contextMenuAnchor(event),
      label: t('chat.agentMenu.label', { name: entry.fullName }),
      items: [
        ...(onConfigureAgent
          ? [
              {
                id: 'configure-agent',
                label: t('chat.agentMenu.configure'),
                onSelect: () => onConfigureAgent(entry.address),
              },
            ]
          : []),
        ...(otherArea
          ? [
              {
                id: 'open-in-other-area',
                label: otherArea.label,
                onSelect: () => otherArea.open({ agentAddress: entry.address }),
              },
            ]
          : []),
      ],
    };
  }

  let storedExpansion = $state(readStoredExpansion());
  // Groups toggled since the panel opened; the selected Agent's Project opens
  // with every panel unless toggled meanwhile.
  let toggledWhileOpen = $state(new Set());

  let rosterEntries = $derived(
    agents.map((agent, index) =>
      describeAgent({
        address: agent.id,
        name: agent.name || agent.id,
        model: agent.model,
        thinkingEffort: agent.thinking_effort,
        index,
      }),
    ),
  );
  let identityEntries = $derived(
    rosterEntries.filter((entry) =>
      isChatAgent(agents.find((agent) => agent.id === entry.address)),
    ),
  );
  let hiddenApprovalEntries = $derived(
    rosterEntries.filter(
      (entry) =>
        !identityEntries.includes(entry) && entry.status === 'approval',
    ),
  );
  function memberLabel(group, name) {
    return t('chat.agentPicker.projectAgent', {
      agent: name,
      project: group.name || group.projectId,
    });
  }

  // Display names can repeat both across Projects and within one Team.
  const memberLabelCounts = $derived.by(() => {
    const counts = Object.create(null);
    for (const group of projectGroups) {
      for (const member of group.members ?? []) {
        const label = memberLabel(
          group,
          member.display_name || member.agent_id,
        ).normalize();
        counts[label] = (counts[label] ?? 0) + 1;
      }
    }
    return counts;
  });
  let groups = $derived(
    projectGroups
      .filter((group) => group.members?.length > 0)
      .map((group) => {
        const projectName = group.name || group.projectId;
        const entries = group.members.map((member, index) => {
          const address = formatAgentAddress(member.agent_id, group.projectId);
          const display = member.display_name || member.agent_id;
          const tooltipName = memberLabel(group, display);
          const ambiguous = memberLabelCounts[tooltipName.normalize()] > 1;
          const name = !ambiguous
            ? display
            : display === member.agent_id
              ? address
              : `${display} (${address})`;
          return describeAgent({
            address,
            name,
            fullName: memberLabel(group, name),
            tooltipName,
            model: member.model,
            thinkingEffort: member.thinkingEffort,
            group: group.projectId,
            index,
          });
        });
        return {
          projectId: group.projectId,
          name: projectName,
          warning: Boolean(group.warning),
          entries,
          ...groupActivity(entries),
        };
      }),
  );
  let allEntries = $derived([
    ...identityEntries,
    ...rosterEntries.filter(
      (entry) =>
        !identityEntries.includes(entry) &&
        (entry.address === selectedAddress || entry.status === 'approval'),
    ),
    ...groups.flatMap((group) => group.entries),
  ]);
  // Every Identity Agent in roster order (the order set in the Agents tab)
  // has a tab; those that do not fit the bar's line wait under "More agents"
  // with every Project Team until the area is wide enough.
  let agentsElement = $state();
  let rosterElement = $state();
  let fittingCount = $state(Number.POSITIVE_INFINITY);
  let visibleBarEntries = $derived(identityEntries.slice(0, fittingCount));
  let selectedEntry = $derived(
    allEntries.find((entry) => entry.address === selectedAddress) ?? null,
  );
  // The displayed Agent keeps a place on the bar while it is shown.
  let extraEntry = $derived(
    selectedEntry && !visibleBarEntries.includes(selectedEntry)
      ? selectedEntry
      : null,
  );
  let selectedProjectId = $derived(selectedEntry?.group ?? '');
  const offBar = (entry) =>
    !visibleBarEntries.includes(entry) && entry !== extraEntry;
  // The Identity Agents without a tab on the bar: "More agents" lists them
  // and counts them on its trigger.
  let hiddenIdentityEntries = $derived(
    [...identityEntries, ...hiddenApprovalEntries].filter(offBar),
  );
  // What the Agents reachable only through "More agents" are doing, shown on
  // its trigger.
  let hiddenActivity = $derived(groupActivity(allEntries.filter(offBar)));
  let showMoreAgents = $derived(
    hiddenIdentityEntries.length > 0 || groups.length > 0,
  );
  let moreAgentsName = $derived(
    hiddenIdentityEntries.length > 0
      ? t('chat.agentBar.moreAgentsCount', {
          count: hiddenIdentityEntries.length,
        })
      : t('chat.agentBar.moreAgents'),
  );
  let moreAgentsLabel = $derived(
    hiddenActivity.status === 'idle'
      ? moreAgentsName
      : t('chat.agentBar.moreAgentsActivity', {
          label: moreAgentsName,
          activity: agentActivityState(
            hiddenActivity.status,
            hiddenActivity.unreadCount,
          ),
        }),
  );
  // Project groups stay whole, so a displayed Team member keeps its place in
  // its group.
  let agentOptions = $derived([
    ...byActivity(hiddenIdentityEntries).map(entryOption),
    ...groups.flatMap((group) => byActivity(group.entries).map(entryOption)),
  ]);
  let groupOptions = $derived(
    groups.map((group) => {
      const activity =
        group.status === 'idle'
          ? ''
          : agentActivityState(group.status, group.unreadCount);
      return {
        id: group.projectId,
        label: group.name,
        statusDot: group.status,
        badge: group.unreadCount > 0 ? group.unreadCount : '',
        ariaLabel: activity
          ? t('chat.agentPicker.projectActivity', {
              project: group.name,
              activity,
            })
          : '',
        tooltip: activity,
        warning: group.warning ? t('chat.agentPicker.projectScanWarning') : '',
      };
    }),
  );
  let expandedGroups = $derived(
    groups.filter((group) => isExpanded(group)).map((group) => group.projectId),
  );

  // Bar Agents wrap onto a hidden second line when the area is too narrow;
  // those on the first line are the ones shown, and the row ends after them
  // so the displayed Agent and "More agents" follow directly.
  function measureFittingAgents() {
    if (!rosterElement) {
      return;
    }
    rosterElement.style.width = '';
    const pills = Array.from(rosterElement.children);
    const firstLine = pills[0]?.offsetTop ?? 0;
    const wrapped = pills.findIndex((pill) => pill.offsetTop !== firstLine);
    fittingCount = wrapped === -1 ? pills.length : wrapped;
    if (wrapped > 0) {
      // Unrounded: tab widths are fractional, and a width rounded down by a
      // fraction of a pixel wraps the last tab that fits.
      const end =
        pills[wrapped - 1].getBoundingClientRect().right -
        rosterElement.getBoundingClientRect().left;
      rosterElement.style.width = `${Math.ceil(end + ROSTER_INSET)}px`;
    }
  }

  // The Agents' row follows the area's width and each bar Agent its name or
  // initials; the roster's own width is set above, so it is not observed.
  $effect(() => {
    if (!agentsElement || typeof ResizeObserver === 'undefined') {
      return undefined;
    }
    void identityEntries;
    const observer = new ResizeObserver(() => measureFittingAgents());
    observer.observe(agentsElement);
    for (const pill of rosterElement?.children ?? []) {
      observer.observe(pill);
    }
    return () => observer.disconnect();
  });

  $effect(() => {
    // Names, activity dots, the displayed Agent and "More agents" change what
    // fits.
    void identityEntries.map((entry) => `${entry.name}:${entry.status}`).join();
    void extraEntry;
    void showMoreAgents;
    void hiddenIdentityEntries.length;
    void rosterElement;
    tick().then(measureFittingAgents);
  });

  function describeAgent({
    address,
    name,
    fullName = name,
    tooltipName = fullName,
    model,
    thinkingEffort,
    group = '',
    index,
  }) {
    const activity = agentActivity[address] ?? {};
    const status = ACTIVITY_STATUSES.has(activity.status)
      ? activity.status
      : 'idle';
    const unreadCount =
      Number.isInteger(activity.unreadCount) && activity.unreadCount > 0
        ? activity.unreadCount
        : 0;
    return {
      address,
      name,
      fullName,
      group,
      status,
      unreadCount,
      latestUnreadAt: Number(activity.latestUnreadAt) || 0,
      index,
      label: agentActivityLabel(fullName, status, unreadCount),
      // Built at each hover, so the work's span is current.
      tooltip: () =>
        agentActivityTooltip({
          name: tooltipName,
          id: address,
          status,
          unreadCount,
          work: activity.work ?? null,
          nowMs: Date.now(),
          model,
          thinkingEffort,
        }),
    };
  }

  function entryOption(entry) {
    return {
      value: entry.address,
      label: entry.name,
      searchText: `${entry.name} ${entry.address}`,
      triggerLabel: entry.fullName,
      group: entry.group,
      statusDot: entry.status,
      badge: entry.unreadCount > 0 ? entry.unreadCount : '',
      ariaLabel: entry.label,
      tooltip: entry.tooltip,
    };
  }

  // A closed group gives approvals priority over running, waiting and unread.
  function groupActivity(entries) {
    const unreadCount = entries.reduce(
      (sum, entry) => sum + entry.unreadCount,
      0,
    );
    const status =
      ['approval', 'running', 'waiting', 'unread'].find((candidate) =>
        entries.some((entry) => entry.status === candidate),
      ) ?? 'idle';
    return { status, unreadCount };
  }

  // Picker order: Agents waiting for the user's approval, running Agents,
  // then waiting ones, then unread ones (newest result first), then the rest
  // in roster order.
  function byActivity(entries) {
    return [
      ...entries.filter((entry) => entry.status === 'approval'),
      ...entries.filter((entry) => entry.status === 'running'),
      ...entries.filter((entry) => entry.status === 'waiting'),
      ...newestResultFirst(
        entries.filter((entry) => entry.status === 'unread'),
      ),
      ...entries.filter((entry) => entry.status === 'idle'),
    ];
  }

  function newestResultFirst(entries) {
    return [...entries].sort(
      (left, right) =>
        right.latestUnreadAt - left.latestUnreadAt || left.index - right.index,
    );
  }

  // Open: the selected Agent's Project (unless toggled since the panel
  // opened), else the choice this browser remembers, else a Project whose
  // Agents are running or have unread results.
  function isExpanded(group) {
    if (
      group.projectId === selectedProjectId &&
      !toggledWhileOpen.has(group.projectId)
    ) {
      return true;
    }
    const stored = storedExpansion[group.projectId];
    return typeof stored === 'boolean' ? stored : group.status !== 'idle';
  }

  function handleGroupToggle(projectId, open) {
    toggledWhileOpen = new Set([...toggledWhileOpen, projectId]);
    storedExpansion = { ...storedExpansion, [projectId]: open };
    writeStoredExpansion(storedExpansion);
  }

  function handleOpenChange(open) {
    if (open) {
      toggledWhileOpen = new Set();
    }
  }

  function readStoredExpansion() {
    try {
      const parsed = JSON.parse(
        localStorage.getItem(EXPANDED_PROJECTS_KEY) || '{}',
      );
      return parsed && typeof parsed === 'object' && !Array.isArray(parsed)
        ? parsed
        : {};
    } catch {
      return {};
    }
  }

  function writeStoredExpansion(value) {
    try {
      localStorage.setItem(EXPANDED_PROJECTS_KEY, JSON.stringify(value));
    } catch {
      // localStorage unavailable (private browsing, storage quota)
    }
  }

  function agentActivityLabel(name, status, unreadCount) {
    if (status === 'approval') {
      return t('chat.agentActivity.approval', { name });
    }
    if (status === 'running') {
      if (unreadCount === 1) {
        return t('chat.agentActivity.runningUnreadOne', { name });
      }
      if (unreadCount > 1) {
        return t('chat.agentActivity.runningUnreadCount', {
          name,
          count: unreadCount,
        });
      }
      return t('chat.agentActivity.running', { name });
    }
    if (status === 'waiting') {
      if (unreadCount === 1) {
        return t('chat.agentActivity.waitingUnreadOne', { name });
      }
      if (unreadCount > 1) {
        return t('chat.agentActivity.waitingUnreadCount', {
          name,
          count: unreadCount,
        });
      }
      return t('chat.agentActivity.waiting', { name });
    }
    if (status === 'unread') {
      if (unreadCount === 1) {
        return t('chat.agentActivity.unreadOne', {
          name,
        });
      }
      if (unreadCount > 1) {
        return t('chat.agentActivity.unreadCount', {
          name,
          count: unreadCount,
        });
      }
      return t('chat.agentActivity.unread', { name });
    }
    return t('chat.agentActivity.idle', { name });
  }
</script>

{#snippet agentPill(entry, extra = false, wrapped = false)}
  <button
    type="button"
    class="agent-pill"
    class:agent-pill--extra={extra}
    class:agent-pill--wrapped={wrapped}
    data-initials={entry.name.slice(0, 2)}
    aria-pressed={entry.address === selectedAddress}
    aria-label={entry.label}
    use:tooltip={entry.tooltip}
    disabled={loadingAgents}
    onclick={() => onSelectAgent(entry.address)}
    oncontextmenu={(event) => openAgentMenu(entry, event)}
    onkeydown={(event) => {
      if (isContextMenuKey(event)) openAgentMenu(entry, event);
    }}
  >
    {#if entry.status !== 'idle'}
      <span
        class="agent-pill__dot tab-indicator tab-indicator--{entry.status}"
        aria-hidden="true"
      ></span>
    {/if}
    <span class="agent-pill__name">{extra ? entry.fullName : entry.name}</span>
  </button>
{/snippet}

{#snippet moreAgentsTrigger()}
  <span class="chat-header__more-agents-content" aria-hidden="true">
    {#if hiddenActivity.status !== 'idle'}
      <span class="tab-indicator tab-indicator--{hiddenActivity.status}"></span>
    {/if}
    {#if hiddenIdentityEntries.length > 0}
      <span class="chat-header__more-agents-count"
        >{hiddenIdentityEntries.length}</span
      >
    {/if}
    <svg viewBox="0 0 16 16" width="16" height="16">
      <path d="m4 6 4 4 4-4" />
    </svg>
  </span>
{/snippet}

{#snippet areaContribution()}
  {#if liveAction}
    <Button
      variant="secondary"
      icon
      class="chat-header__action"
      ariaLabel={liveAction.label}
      tooltip={liveAction.tooltip ?? liveAction.label}
      disabled={liveAction.disabled}
      onClick={liveAction.onClick}
    >
      <svg viewBox="0 0 24 24" width="16" height="16" aria-hidden="true">
        {#if liveAction.kind === 'stop'}
          <rect
            class="chat-header__live-stop"
            x="5"
            y="5"
            width="14"
            height="14"
            rx="2"
          />
        {:else if liveAction.kind === 'switch'}
          <path d="M3 9v6m4-10v14m4-11v8m3-4h7m-3-3 3 3-3 3" />
        {:else}
          <path d="M3 10v4m4.5-8v12M12 3v18m4.5-14v10M21 9v6" />
        {/if}
      </svg>
    </Button>
  {/if}
  {@render actions?.()}
{/snippet}

{#snippet searchContribution()}
  <Button
    variant="secondary"
    icon
    class="chat-header__action"
    id={`${titleId}-search`}
    ariaLabel={t('chat.search.title')}
    tooltip={t('chat.search.title')}
    aria-expanded={searchOpen}
    disabled={searchDisabled}
    onClick={onSearch}
  >
    <svg viewBox="0 0 24 24" width="16" height="16" aria-hidden="true"
      ><circle cx="10" cy="10" r="6.5" /><path d="m15 15 5 5" /></svg
    >
  </Button>
{/snippet}

{#snippet infoContribution()}
  <Button
    id={infoToggleId}
    variant="secondary"
    icon
    class="chat-header__action chat-header__info-toggle"
    ariaLabel={infoToggleLabel}
    tooltip={infoToggleLabel}
    aria-expanded={infoPanelOpen}
    aria-controls={infoPanelOpen ? infoPanelId : undefined}
    disabled={infoPanelDisabled}
    onClick={() => onToggleInfoPanel()}
  >
    <svg viewBox="0 0 24 24" width="16" height="16" aria-hidden="true">
      <rect x="3" y="4" width="18" height="16" rx="2" />
      <path d="M15 4v16" />
    </svg>
    {#if infoRunningCount > 0}
      <span class="chat-header__info-running" aria-hidden="true"></span>
    {/if}
  </Button>
{/snippet}

<header class="chat-header">
  <h2 id={titleId} class="chat-title">{t('chat.title')}</h2>
  <div class="chat-header__session-actions">
    <Button
      variant="secondary"
      icon
      class="chat-header__action"
      ariaLabel={t('chat.agentBar.sessionList')}
      tooltip={sessionListOpen
        ? t('chat.agentBar.hideSessionList')
        : t('chat.agentBar.showSessionList')}
      aria-expanded={sessionListOpen}
      disabled={sessionListDisabled}
      onClick={() => onToggleSessionList()}
    >
      <svg viewBox="0 0 24 24" width="16" height="16" aria-hidden="true">
        <rect x="3" y="4" width="18" height="16" rx="2" />
        <path d="M9 4v16" />
      </svg>
    </Button>
    {#if !sessionListOpen}
      <Button
        variant="secondary"
        icon
        class="chat-header__action"
        ariaLabel={t('chat.newSession')}
        tooltip={t('chat.newSessionShortcut')}
        aria-keyshortcuts="Control+Shift+O"
        disabled={newSessionDisabled}
        onClick={() => onNewSession()}
      >
        <NewSessionIcon />
      </Button>
    {/if}
  </div>
  <div
    bind:this={agentsElement}
    class="chat-header__agents"
    role="group"
    aria-label={t('chat.agentBar.label')}
  >
    {#if allEntries.length > 0 || displayedAgentName}
      <div bind:this={rosterElement} class="chat-header__roster">
        {#each identityEntries as entry, index (entry.address)}
          {@render agentPill(entry, false, index >= fittingCount)}
        {/each}
      </div>
      {#if extraEntry}
        {@render agentPill(extraEntry, true)}
      {:else if !selectedEntry && displayedAgentName}
        <span class="agent-pill agent-pill--extra agent-pill--current">
          <span class="agent-pill__name">{displayedAgentName}</span>
        </span>
      {/if}
      {#if showMoreAgents}
        <SearchableDropdown
          value={selectedEntry ? selectedAddress : ''}
          options={agentOptions}
          placeholder={t('chat.agentBar.moreAgents')}
          ariaLabel={moreAgentsLabel}
          triggerClass="chat-header__more-agents"
          triggerTooltip={moreAgentsLabel}
          triggerContent={moreAgentsTrigger}
          panelMinWidth={AGENT_PANEL_MIN_WIDTH}
          disabled={loadingAgents}
          searchPlaceholder={t('chat.agentPicker.filter')}
          emptyLabel={t('chat.agentPicker.empty')}
          collapsibleGroups={groups.length > 0}
          groups={groupOptions}
          {expandedGroups}
          onGroupToggle={handleGroupToggle}
          onOpenChange={handleOpenChange}
          onValueChange={(address) => onSelectAgent(address)}
        />
      {/if}
    {:else if !loadingAgents}
      <span class="chat-header__empty">{t('chat.noAgents')}</span>
    {/if}
  </div>
  <div class="chat-header__area-actions">
    <ContributionSurface
      surface="chat.header"
      context={{
        ...uiContext,
        agent_id: uiContext.agent_id ?? selectedAddress,
      }}
      commands={{
        'session.new': () => (!newSessionDisabled ? onNewSession() : undefined),
        'sessions.toggle': () =>
          !sessionListDisabled ? onToggleSessionList() : undefined,
        'session.info': () => !infoPanelDisabled && onToggleInfoPanel(),
      }}
      builtins={[
        {
          id: 'core:chat-header.area',
          title: t('chat.title'),
          order: 10,
          render: areaContribution,
        },
        {
          id: 'core:chat-header.search',
          title: t('chat.search.title'),
          order: 15,
          render: searchContribution,
        },
        {
          id: 'core:chat-header.info',
          title: infoToggleLabel,
          order: 20,
          render: infoContribution,
        },
      ]}
    />
  </div>
</header>

<ContextMenu menu={agentMenu} onClose={() => (agentMenu = null)} />

<style>
  .chat-header {
    display: flex;
    height: 50px;
    flex-shrink: 0;
    align-items: center;
    gap: 6px;
    padding: 0 12px;
    border-bottom: 1px solid var(--border);
    background: var(--surface);
    container: agent-bar / inline-size;
  }

  .chat-title {
    position: absolute;
    width: 1px;
    height: 1px;
    margin: 0;
    overflow: hidden;
    clip: rect(0 0 0 0);
  }

  .chat-header__session-actions,
  .chat-header__area-actions {
    display: flex;
    flex-shrink: 0;
    align-items: center;
    gap: 2px;
  }

  /* Work running in the Session marks the information toggle. */
  :global(.chat-header__info-toggle) {
    position: relative;
  }

  .chat-header__info-running {
    position: absolute;
    top: 4px;
    right: 4px;
    width: 5px;
    height: 5px;
    border-radius: 50%;
    background: var(--amber);
  }

  .chat-header__live-stop {
    color: var(--amber);
    fill: currentColor;
  }

  .chat-header__session-actions {
    padding-right: 6px;
    border-right: 1px solid var(--border);
  }

  .chat-header__agents {
    display: flex;
    min-width: 0;
    flex: 1;
    align-items: center;
    gap: 4px;
  }

  /* In a narrow area only the roster Agents give way: the ones that do not
     fit wrap onto a clipped second line and wait under "More agents". The
     displayed Agent, "More agents" and the actions keep their place. */
  .chat-header__roster {
    display: flex;
    min-width: 0;
    height: 38px;
    flex: 0 1 auto;
    flex-wrap: wrap;
    align-content: flex-start;
    align-items: center;
    gap: 8px 4px;
    /* Room for focus rings inside the clipped row. */
    margin: -4px -2px;
    padding: 4px 2px;
    overflow: hidden;
  }

  .agent-pill--wrapped {
    visibility: hidden;
  }

  /* A tab per Agent; the status dot leads only while it runs or has an
     unread result. */
  .agent-pill {
    display: inline-flex;
    max-width: 180px;
    height: 30px;
    flex: 0 0 auto;
    align-items: center;
    gap: 8px;
    padding: 0 11px;
    border: 0;
    border-radius: var(--r-md);
    color: var(--text-med);
    background: transparent;
    font-family: var(--font-ui);
    font-size: var(--fs-body-sm);
    font-weight: 400;
    white-space: nowrap;
    transition:
      background 120ms ease,
      color 120ms ease;
  }

  .agent-pill:hover:not(:disabled) {
    color: var(--text-hi);
    background: var(--surface-2);
  }

  .agent-pill[aria-pressed='true'],
  .agent-pill--current {
    color: var(--text-hi);
    background: var(--surface-3);
    font-weight: 500;
  }

  .agent-pill:focus-visible {
    outline: none;
    box-shadow: var(--focus-ring);
  }

  .agent-pill:disabled {
    cursor: default;
    opacity: 0.55;
  }

  /* An Agent on the bar only while it is displayed. */
  .agent-pill--extra {
    min-width: 0;
    flex-shrink: 0;
  }

  .agent-pill__name {
    min-width: 0;
    overflow: hidden;
    text-overflow: ellipsis;
  }

  /* "More agents": the count of Identity Agents off the bar and a chevron,
     led by their combined status dot. */
  .chat-header__more-agents-content {
    display: inline-flex;
    align-items: center;
    gap: 4px;
  }

  .chat-header__more-agents-count {
    font-family: var(--font-ui);
    font-size: var(--fs-body-sm);
    font-variant-numeric: tabular-nums;
  }

  .chat-header__more-agents-content svg {
    fill: none;
    stroke: currentcolor;
    stroke-width: 1.5;
    stroke-linecap: round;
    stroke-linejoin: round;
  }

  .chat-header :global(.chat-header__more-agents) {
    width: auto;
    min-width: 0;
    flex: 0 0 auto;
  }

  .chat-header :global(.chat-header__more-agents .s-dropdown-trigger) {
    width: auto;
    height: 30px;
    min-height: 0;
    padding: 0 8px;
    border: 0;
    border-radius: var(--r-md);
    color: var(--text-med);
    background: transparent;
  }

  .chat-header
    :global(.chat-header__more-agents .s-dropdown-trigger:hover:not(:disabled)),
  .chat-header :global(.chat-header__more-agents.open .s-dropdown-trigger) {
    color: var(--text-hi);
    background: var(--surface-2);
  }

  .chat-header__empty {
    padding: 0 6px;
    color: var(--text-lo);
    font-family: var(--font-ui);
    font-size: var(--fs-label-md);
    white-space: nowrap;
  }

  /* Too narrow for names: the other Agents show their first two letters;
     the full name stays in their accessible label and tooltip. */
  @container agent-bar (max-width: 560px) {
    .chat-header__roster .agent-pill:not([aria-pressed='true']) {
      gap: 6px;
      padding: 0 9px;
    }

    .chat-header__roster
      .agent-pill:not([aria-pressed='true'])
      .agent-pill__name {
      display: none;
    }

    .chat-header__roster .agent-pill:not([aria-pressed='true'])::after {
      content: attr(data-initials);
    }
  }

  @media (max-width: 640px) {
    .chat-header {
      height: 56px;
      padding: 0 8px;
    }

    .chat-header__roster {
      height: 44px;
    }

    .agent-pill {
      max-width: 140px;
      height: 36px;
    }

    .chat-header :global(.chat-header__more-agents .s-dropdown-trigger) {
      min-width: 40px;
      height: 36px;
      justify-content: center;
    }
  }
</style>
