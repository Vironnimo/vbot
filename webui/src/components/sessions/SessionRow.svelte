<script>
  import { parseAgentAddress } from '$lib/agentAddress.js';
  import { sessionDisplayName } from '$lib/sessionListView.js';
  import { isContextMenuKey } from '../ui/contextMenu.js';
  import { t } from '$lib/i18n.js';
  import ContributionSurface from '../extensions/ContributionSurface.svelte';
  import RowMenuButton from '../ui/RowMenuButton.svelte';
  import {
    asText,
    autofocusRename,
    sessionHoverDetails,
    unreadRunDetails,
    sessionActivityDetails,
    sessionActivityLabel,
    sessionMarker,
  } from './presentation.js';
  import { tooltip } from '$lib/tooltip.js';
  import { sessionKindIcon } from './kindIcons.js';
  import SessionKindIcon from './SessionKindIcon.svelte';

  let {
    session,
    agentId,
    rowSessions,
    agentNames,
    rosterAgents,
    list,
    actions,
    approvalPending,
    menuOpen,
    onOpenMenu,
  } = $props();
  const marker = $derived(sessionMarker(session));
  const address = $derived(session.agent_address || asText(agentId));
  const editing = $derived(
    actions.editingSessionId === session.id &&
      actions.editingAgentAddress === address,
  );
  const selected = $derived(list.rowSelected(session));
  const label = $derived(session.display_name || sessionDisplayName(session));

  function openMenu(event) {
    if (editing || event.defaultPrevented) return;
    event.preventDefault();
    onOpenMenu(session, event);
  }
</script>

<!-- Right click anywhere on the row opens its menu; the context menu key
         on the row's button is the keyboard path. -->
<li
  class="session-row row-menu-host"
  class:session-row--marked={marker !== null}
  class:session-row--pinned={session.pinned_at}
  class:session-row--menu-open={menuOpen}
  class:session-row--editing={editing}
  oncontextmenu={openMenu}
>
  {#if editing}
    <div class="session-row__edit">
      <input
        class="session-row__edit-input"
        type="text"
        value={actions.editValue}
        maxlength={actions.SESSION_TITLE_MAX_LENGTH}
        placeholder={t('sessions.rename_placeholder')}
        aria-label={t('sessions.rename_label')}
        disabled={actions.renameSaving}
        oninput={(event) => (actions.editValue = event.currentTarget.value)}
        onkeydown={actions.handleRenameKeydown}
        use:autofocusRename
      />
      {#if actions.renameError}
        <p class="session-row__edit-error" role="alert">
          {actions.renameError}
        </p>
      {/if}
    </div>
  {:else}
    {#snippet selectSession()}
      <button
        type="button"
        class:session-row__select--active={selected}
        class="session-row__select"
        onclick={() => list.handleSelectSession(session)}
        onkeydown={(event) => {
          if (isContextMenuKey(event)) openMenu(event);
        }}
        use:tooltip={() =>
          sessionHoverDetails(session, {
            ownerName: agentNames
              ? agentNames[session.agent_address] ||
                parseAgentAddress(session.agent_address).agentId
              : undefined,
            sessions: rowSessions,
            agents: rosterAgents,
          })}
      >
        <div class="session-row__heading">
          <!-- One status slot before the title: work that is not finished
                 (working, or waiting for work that will wake it) hides an
                 unread result, which counts only once the Session is idle. -->

          {#if approvalPending}
            <span
              class="session-row__status session-row__approval"
              aria-label={t('sessions.awaitingApproval')}
              use:tooltip={t('sessions.awaitingApproval')}
            >
              <span
                class="tab-indicator tab-indicator--approval"
                aria-hidden="true"
              ></span>
            </span>
          {:else if session.activity_state === 'working' || session.activity_state === 'waiting'}
            <span
              class="session-row__status session-row__activity"
              aria-label={sessionActivityLabel(session)}
              use:tooltip={() => sessionActivityDetails(session)}
            >
              <span
                class="tab-indicator"
                class:tab-indicator--running={session.activity_state ===
                  'working'}
                class:tab-indicator--waiting={session.activity_state ===
                  'waiting'}
                aria-hidden="true"
              ></span>
            </span>
          {:else if session.local_unread_count > 0 && !selected}
            <span
              class="session-row__status session-row__unread"
              aria-label={t('sessions.unreadCompletion')}
              use:tooltip={() => unreadRunDetails(session)}
            >
              <span
                class="tab-indicator tab-indicator--unread"
                aria-hidden="true"
              ></span>
            </span>
          {/if}
          {#if session.pinned_at}
            <span
              class="session-row__pin"
              role="img"
              aria-label={t('sessions.pinned')}
            >
              <svg viewBox="0 0 16 16" aria-hidden="true">
                <path
                  d="M6 2.5h4M6.75 2.5l-.5 4.25L4 9.5h8L9.75 6.75l-.5-4.25M8 9.5v4"
                  fill="none"
                  stroke="currentColor"
                  stroke-width="1.5"
                  stroke-linecap="round"
                  stroke-linejoin="round"
                />
              </svg>
            </span>
          {/if}
          <p class="session-row__name">
            {label}
          </p>
        </div>
        {#if marker}
          <span
            class="session-row__marker"
            role="img"
            aria-label={marker.label}
            data-session-marker={marker.kind}
          >
            <SessionKindIcon icon={sessionKindIcon(marker)} />
          </span>
        {/if}
        {#if session.agent_name}
          <span class="session-row__agent">{session.agent_name}</span>
        {/if}
      </button>
    {/snippet}
    {#snippet sessionActions()}
      <RowMenuButton
        class="session-row__menu-trigger"
        label={t('sessions.actions')}
        expanded={menuOpen}
        onClick={openMenu}
      />
    {/snippet}
    <ContributionSurface
      surface="chat.session.item"
      context={{
        agent_id: address,
        session_id: session.id,
        project_id: session.project_id ?? '',
        session_selected: selected,
        has_session: true,
        view: 'chat',
      }}
      data={{
        session: {
          id: session.id,
          agent_id: address,
          project_id: session.project_id ?? '',
          title: String(label).slice(0, 1024),
          activity_state: session.activity_state ?? 'idle',
        },
      }}
      commands={{ 'session.open': () => list.handleSelectSession(session) }}
      builtins={[
        {
          id: 'core:chat.session.select',
          title: t('sessions.title'),
          order: 10,
          render: selectSession,
        },
        {
          id: 'core:chat.session.actions',
          title: t('sessions.actions'),
          order: 20,
          render: sessionActions,
        },
      ]}
    />
  {/if}
</li>
