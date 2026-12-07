<script>
  import { getContext } from 'svelte';
  import { t } from '$lib/i18n.js';
  import { tooltip } from '$lib/tooltip.js';
  import {
    approvalSessions as sessionsForApproval,
    approvalSessionKey,
  } from '$lib/permissionApprovals.js';
  import NewSessionIcon from '../chat/NewSessionIcon.svelte';
  import {
    sessionActivityDetails,
    sessionActivityLabel,
    sessionHoverDetails,
    unreadRunDetails,
  } from './presentation.js';
  import { createRecentSessions } from './recent.svelte.js';

  let {
    // Chat's first area as the menu needs it: `roster` ({address, name}, the
    // Session list's All agents roster), `reloadToken`, `invalidations`,
    // `liveActivity`, `sessionActivity`, `shownSession` ({agentAddress,
    // sessionId} or null) and `newSessionDisabled`.
    source,
    // Whether Chat is the shown view, so its shown Session is marked.
    chatShown = false,
    onOpenSession = () => {},
    onNewSession = () => {},
    onShowAll = () => {},
  } = $props();

  const recent = createRecentSessions({
    get roster() {
      return source?.roster;
    },
    get reloadToken() {
      return source?.reloadToken;
    },
    get invalidations() {
      return source?.invalidations;
    },
    get liveActivity() {
      return source?.liveActivity;
    },
    get sessionActivity() {
      return source?.sessionActivity;
    },
  });

  const permissionApprovals = getContext('permissionApprovals');
  const approvalKeys = $derived(
    new Set(
      (permissionApprovals?.requests ?? []).flatMap((request) =>
        sessionsForApproval(request).map(approvalSessionKey),
      ),
    ),
  );

  const isShown = (session) =>
    source?.shownSession?.sessionId === session.id &&
    source?.shownSession?.agentAddress === session.agent_address;
</script>

<div
  class="sidebar-sessions"
  role="group"
  aria-label={t('navigation.recentSessions')}
>
  <button
    type="button"
    class="sidebar-sessions__new"
    disabled={source?.newSessionDisabled}
    onclick={() => onNewSession()}
  >
    <NewSessionIcon />
    <span>{t('navigation.newSession')}</span>
  </button>

  {#if recent.error && recent.sessions.length === 0}
    <p class="sidebar-sessions__state" role="alert">
      {t('navigation.recentSessionsError')}
    </p>
  {:else}
    <ul class="sidebar-sessions__list">
      {#each recent.sessions as session (`${session.agent_address}::${session.id}`)}
        {@const shown = chatShown && isShown(session)}
        <li>
          <button
            type="button"
            class="sidebar-sessions__row"
            class:sidebar-sessions__row--active={shown}
            aria-current={shown ? 'page' : undefined}
            onclick={() => onOpenSession(session)}
            use:tooltip={() =>
              sessionHoverDetails(session, {
                ownerName: session.agent_name,
                sessions: recent.sessions,
                agents: source?.roster,
              })}
          >
            <span class="sidebar-sessions__status">
              {#if approvalKeys.has(`${session.agent_address}::${session.id}`)}
                <span
                  class="tab-indicator tab-indicator--approval"
                  role="img"
                  aria-label={t('sessions.awaitingApproval')}
                ></span>
              {:else if session.activity_state === 'working' || session.activity_state === 'waiting'}
                <span
                  class="tab-indicator"
                  class:tab-indicator--running={session.activity_state ===
                    'working'}
                  class:tab-indicator--waiting={session.activity_state ===
                    'waiting'}
                  role="img"
                  aria-label={sessionActivityLabel(session)}
                  use:tooltip={() => sessionActivityDetails(session)}
                ></span>
              {:else if session.local_unread_count > 0 && !isShown(session)}
                <span
                  class="tab-indicator tab-indicator--unread"
                  role="img"
                  aria-label={t('sessions.unreadCompletion')}
                  use:tooltip={() => unreadRunDetails(session)}
                ></span>
              {/if}
            </span>
            <span class="sidebar-sessions__name">{session.display_name}</span>
            <span class="sidebar-sessions__agent">{session.agent_name}</span>
          </button>
        </li>
      {/each}
    </ul>
    {#if recent.loaded}
      <button
        type="button"
        class="sidebar-sessions__all"
        onclick={() => onShowAll()}
      >
        {t('navigation.allSessions')}
      </button>
    {/if}
  {/if}
</div>
