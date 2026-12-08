<script>
  import { getContext } from 'svelte';
  import { t } from '$lib/i18n.js';
  import { tooltip } from '$lib/tooltip.js';
  import {
    approvalSessions as sessionsForApproval,
    approvalSessionKey,
  } from '$lib/permissionApprovals.js';
  import Button from '../ui/Button.svelte';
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
  } = $props();

  // Show more adds a page of rows, Show less returns to the first page.
  const PAGE = 10;
  let limit = $state(PAGE);

  const recent = createRecentSessions({
    get limit() {
      return limit;
    },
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
  aria-labelledby="sidebar-sessions-title"
>
  <div class="sidebar-sessions__header">
    <span id="sidebar-sessions-title" class="sidebar-sessions__title">
      {t('navigation.recentSessions')}
    </span>
    <Button
      variant="tertiary"
      icon
      class="sidebar-sessions__new"
      ariaLabel={t('navigation.newSession')}
      tooltip={t('navigation.newSession')}
      disabled={source?.newSessionDisabled}
      onClick={() => onNewSession()}
    >
      <svg viewBox="0 0 14 14" width="12" height="12" aria-hidden="true">
        <path d="M7 1.5v11M1.5 7h11" />
      </svg>
    </Button>
  </div>

  {#if recent.error}
    <p class="sidebar-sessions__state" role="alert">
      {t('navigation.recentSessionsError')}
    </p>
  {/if}
  <div class="sidebar-sessions__scroll">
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
            <span class="sidebar-sessions__name">{session.display_name}</span>
          </button>
        </li>
      {/each}
    </ul>
    {#if recent.error || recent.hasMore || limit > PAGE}
      <div class="sidebar-sessions__paging">
        {#if recent.error}
          <button
            type="button"
            class="sidebar-sessions__more"
            onclick={recent.retry}
          >
            {t('common.retry')}
          </button>
        {:else if recent.hasMore}
          <button
            type="button"
            class="sidebar-sessions__more"
            onclick={() => (limit += PAGE)}
          >
            {t('navigation.recentSessionsMore')}
          </button>
        {/if}
        {#if limit > PAGE}
          <button
            type="button"
            class="sidebar-sessions__less"
            onclick={() => (limit = PAGE)}
          >
            {t('navigation.recentSessionsLess')}
          </button>
        {/if}
      </div>
    {/if}
  </div>
</div>
