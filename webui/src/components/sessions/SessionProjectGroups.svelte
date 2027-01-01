<script>
  import { t } from '$lib/i18n.js';
  import { asText, projectGroupHoverDetails } from './presentation.js';
  import {
    projectGroupKey,
    overlayLiveSessionActivity,
    sortSessions,
  } from '$lib/sessionListView.js';
  import { useNavigation } from '$lib/navigation.svelte.js';
  import Banner from '../ui/Banner.svelte';
  import Button from '../ui/Button.svelte';
  import { tooltip } from '$lib/tooltip.js';
  import { contextMenuAnchor, isContextMenuKey } from '../ui/contextMenu.js';
  import SortableList from '../ui/SortableList.svelte';
  import { moveItem } from '../ui/sortable.js';
  import { formatAgentAddress, parseAgentAddress } from '$lib/agentAddress.js';

  let {
    agentId,
    rosterAgents,
    projects,
    projectTeams,
    list,
    liveActivity,
    sessionActivity,
    collapsedProjects,
    onCollapsedChange,
    onReorderProjects,
    onNewSessionInProject,
    onOpenMenu,
    rows,
  } = $props();
  const uid = $props.id();
  const shell = useNavigation();
  // Names of every Agent a by-Project row can belong to: the roster's
  // Identity Agents and each Project's Team members.
  let agentNames = $derived.by(() => {
    const names = {};
    for (const entry of rosterAgents) {
      names[entry.address] = entry.name;
    }
    for (const team of Array.isArray(projectTeams) ? projectTeams : []) {
      for (const member of team?.members ?? []) {
        const address = formatAgentAddress(member.agent_id, team.projectId);
        names[address] ??= member.display_name || member.agent_id;
      }
    }
    return names;
  });

  let projectNames = $derived(
    Object.fromEntries(
      (Array.isArray(projects) ? projects : []).map((project) => [
        project.project_id,
        project.display_name || project.project_id,
      ]),
    ),
  );

  const projectName = (projectId) => projectNames[projectId] || projectId;

  // Every group's pinned Sessions, lifted above the groups. Each keeps the
  // name of its Project for its details card.
  let pinnedRows = $derived(
    sortSessions(
      list.projectState.groups.flatMap((group) =>
        group.pinned.map((session) => ({
          ...session,
          project_name:
            group.projectId === null ? '' : projectName(group.projectId),
        })),
      ),
    ),
  );
  let pinnedSessions = $derived(
    overlayLiveSessionActivity(pinnedRows, liveActivity, null, sessionActivity),
  );

  let displayedGroups = $derived(
    list.projectState.groups.map((group) => {
      const sessions = overlayLiveSessionActivity(
        group.sessions,
        liveActivity,
        null,
        sessionActivity,
      );
      return {
        ...group,
        key: projectGroupKey(group.projectId),
        name:
          group.projectId === null
            ? t('sessions.projects.other')
            : projectName(group.projectId),
        sessions,
      };
    }),
  );

  // The registered Projects' groups in the user's Project order, then the
  // group of the Sessions in no registered Project.
  let projectGroups = $derived.by(() => {
    const position = Object.fromEntries(
      (Array.isArray(projects) ? projects : []).map((project, index) => [
        project.project_id,
        index,
      ]),
    );
    const unknown = Number.MAX_SAFE_INTEGER;
    return displayedGroups
      .filter((group) => group.projectId !== null)
      .map((group, index) => ({ group, index }))
      .sort(
        (a, b) =>
          (position[a.group.projectId] ?? unknown) -
            (position[b.group.projectId] ?? unknown) || a.index - b.index,
      )
      .map(({ group }) => group);
  });
  let otherGroup = $derived(
    displayedGroups.find((group) => group.projectId === null) ?? null,
  );

  // Moving a group reorders every registered Project; Projects without a
  // group yet keep their order after the moved ones.
  const reorderProjectGroups = (from, to) => {
    const registered = (Array.isArray(projects) ? projects : []).map(
      (project) => project.project_id,
    );
    const moved = moveItem(projectGroups, from, to)
      .map((group) => group.projectId)
      .filter((projectId) => registered.includes(projectId));
    return onReorderProjects([
      ...moved,
      ...registered.filter((projectId) => !moved.includes(projectId)),
    ]);
  };

  const groupCollapsed = (key) => collapsedProjects.includes(key);

  const toggleGroup = (key) =>
    onCollapsedChange(
      groupCollapsed(key)
        ? collapsedProjects.filter((entry) => entry !== key)
        : [...collapsedProjects, key],
    );

  // The Agent a group's "+" starts with: the displayed Agent when it can
  // work in that Project - an Identity Agent everywhere, a Team member only
  // in its own Project - else '' (the user chooses).
  const directNewSessionAgent = (projectId) => {
    const address = asText(agentId);
    const { projectId: teamProjectId } = parseAgentAddress(address);
    if (teamProjectId) {
      return teamProjectId === projectId ? address : '';
    }
    return rosterAgents.some((entry) => entry.address === address)
      ? address
      : '';
  };

  // The Agents that can work in a Project group: every Identity Agent, then
  // that Project's Team.
  const newSessionChoices = (projectId) => {
    const identity = rosterAgents
      .filter((entry) => !parseAgentAddress(entry.address).projectId)
      .map((entry) => ({ ...entry, group: 'identity' }));
    const team =
      projectId === null
        ? []
        : ((Array.isArray(projectTeams) ? projectTeams : []).find(
            (entry) => entry.projectId === projectId,
          )?.members ?? []);
    return [
      ...identity,
      ...team.map((member) => ({
        address: formatAgentAddress(member.agent_id, projectId),
        name: member.display_name || member.agent_id,
        group: 'team',
      })),
    ];
  };

  // A right click on a registered Project's group header, or the context
  // menu key on its toggle, offers to edit that Project on the Projects page.
  const openGroupMenu = (group, event) => {
    if (event.defaultPrevented || group.projectId === null) {
      return;
    }
    event.preventDefault();

    onOpenMenu({
      ...contextMenuAnchor(event),
      label: t('sessions.projects.actions', { project: group.name }),
      items: [
        {
          id: 'edit-project',
          label: t('sessions.projects.edit'),
          onSelect: () => shell?.navigate('projects', [group.projectId]),
        },
      ],
    });
  };

  const startNewSessionInGroup = (group, event) => {
    const direct = directNewSessionAgent(group.projectId);
    if (direct) {
      onNewSessionInProject(group.projectId, direct);
      return;
    }

    onOpenMenu({
      ...contextMenuAnchor(event),
      label: t('sessions.projects.chooseAgent', { project: group.name }),
      items: newSessionChoices(group.projectId).map((choice) => ({
        id: choice.address,
        label: choice.name,
        group: choice.group,
        onSelect: () => onNewSessionInProject(group.projectId, choice.address),
      })),
    });
  };
</script>

{#if list.projectState.error}
  <Banner variant="error" class="session-drawer__load-error" role="alert">
    <span>{list.projectState.error}</span>
    <Button
      variant="secondary"
      disabled={list.projectState.loading}
      onClick={() => list.loadSessions()}
    >
      {t('common.retry')}
    </Button>
  </Banner>
{/if}
{#if list.projectState.loading && list.projectState.groups.length === 0}
  <p class="session-drawer__state">
    {t('sessions.loading')}
  </p>
{:else}
  <div class="session-drawer__groups">
    {#if pinnedSessions.length > 0}
      <ul
        class="session-drawer__list session-drawer__pinned"
        aria-label={t('sessions.pinned')}
      >
        {@render rows(pinnedSessions, agentNames)}
      </ul>
    {/if}
    <SortableList
      tag="div"
      itemTag="div"
      class="session-drawer__project-groups"
      items={projectGroups}
      getKey={(group) => group.key}
      getLabel={(group) => group.name}
      aria-label={t('sessions.projects.title')}
      onReorder={reorderProjectGroups}
    >
      {#snippet item(group)}
        {@render projectGroup(group)}
      {/snippet}
    </SortableList>
    {#if otherGroup}
      {@render projectGroup(otherGroup)}
    {/if}
  </div>
{/if}

{#snippet projectGroup(group)}
  {@const collapsed = groupCollapsed(group.key)}
  {@const direct = directNewSessionAgent(group.projectId)}
  <section
    class="session-group"
    aria-labelledby={`${uid}-group-${group.key || '~other'}`}
  >
    <!-- svelte-ignore a11y_no_static_element_interactions -->
    <div
      class="session-group__header"
      oncontextmenu={(event) => openGroupMenu(group, event)}
    >
      <button
        type="button"
        class="session-group__toggle"
        aria-expanded={!collapsed}
        onclick={() => toggleGroup(group.key)}
        onkeydown={(event) => {
          if (isContextMenuKey(event)) openGroupMenu(group, event);
        }}
        use:tooltip={() => projectGroupHoverDetails(group)}
      >
        <svg
          class="session-group__chevron"
          viewBox="0 0 16 16"
          aria-hidden="true"
        >
          <path
            d="m6 4 4 4-4 4"
            fill="none"
            stroke="currentColor"
            stroke-width="1.5"
            stroke-linecap="round"
            stroke-linejoin="round"
          />
        </svg>
        <span
          class="session-group__name"
          id={`${uid}-group-${group.key || '~other'}`}
        >
          {group.name}
        </span>
      </button>
      <button
        type="button"
        class="session-drawer__icon-button session-group__new"
        aria-label={t('sessions.projects.newSession', {
          project: group.name,
        })}
        aria-haspopup={direct ? undefined : 'menu'}
        use:tooltip={t('sessions.projects.newSession', {
          project: group.name,
        })}
        onclick={(event) => startNewSessionInGroup(group, event)}
      >
        <svg viewBox="0 0 16 16" aria-hidden="true">
          <path
            d="M8 3.5v9M3.5 8h9"
            fill="none"
            stroke="currentColor"
            stroke-width="1.5"
            stroke-linecap="round"
          />
        </svg>
      </button>
    </div>
    {#if !collapsed}
      <!-- Only the header moves the group; the Sessions keep their own
             pointer and keyboard behavior. -->
      <div class="session-group__body" data-sortable-ignore>
        {#if group.sessions.length > 0}
          <ul class="session-drawer__list session-group__list">
            {@render rows(group.sessions, agentNames)}
          </ul>
        {:else}
          <p class="session-group__empty">
            {group.pinned.length > 0
              ? t('sessions.projects.onlyPinned')
              : t('sessions.projects.empty')}
          </p>
        {/if}
        {#if group.hasMore || group.hasLess}
          <div class="session-group__paging">
            {#if group.hasMore}
              <button
                type="button"
                class="session-group__more"
                disabled={list.groupPagingDisabled}
                onclick={() => list.loadMoreInGroup(group)}
              >
                {t('sessions.projects.showMore')}
              </button>
            {/if}
            {#if group.hasLess}
              <button
                type="button"
                class="session-group__less"
                disabled={list.groupPagingDisabled}
                onclick={() => list.showLessInGroup(group)}
              >
                {t('sessions.projects.less')}
              </button>
            {/if}
          </div>
        {/if}
      </div>
    {/if}
  </section>
{/snippet}
