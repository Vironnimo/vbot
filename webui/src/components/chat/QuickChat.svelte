<script>
  import { onMount, setContext } from 'svelte';
  import {
    listAgents,
    listFiles,
    resolvePermissionApproval,
    startChatRun,
  } from '$lib/api.js';
  import { isChatAgent } from '$lib/agentPlacement.js';
  import {
    identityAgentRename,
    qualifyAgentAddress,
  } from '$lib/agentAddress.js';
  import { newLaunch } from '$lib/appChats.svelte.js';
  import {
    createAppController,
    createAppControllerState,
  } from '$lib/appController.js';
  import { appearancePrefs } from '$lib/appearancePrefs.svelte.js';
  import { submitNewSession } from '$lib/chatState/controller.js';
  import { sessionKey } from '$lib/chatState/sessionState.js';
  import { createChatSubmissions } from '$lib/chatState/submissions.js';
  import { renameComposerAgent } from '$lib/composerMemory.js';
  import { handleVisibilityChange } from '$lib/connectionState.js';
  import {
    onQuickChatState,
    openQuickChatSession,
    setQuickChatPinned,
  } from '$lib/desktopBridge.js';
  import { t } from '$lib/i18n.js';
  import { createQuickChatCaptures } from '$lib/quickChatCaptures.svelte.js';
  import { createAppSetup } from '../../app/setup.svelte.js';
  import ChatComposer from '../ChatComposer.svelte';
  import SessionView from '../SessionView.svelte';
  import Banner from '../ui/Banner.svelte';
  import Button from '../ui/Button.svelte';

  // The native window owns one conversation and the removable previews. Its
  // private bridge publishes handles only. Reads happen during explicit Send.
  let native = $state.raw(null);
  let agentId = $state('');
  let sessionId = $state('');
  let pinned = $state(false);
  let pinBusy = $state(false);
  let opening = $state(false);
  let missingBridge = $state(false);
  let error = $state('');
  let agents = $state.raw(null);
  let rosterFailed = $state(false);
  let disposed = false;
  let rosterVersion = 0;
  let rosterVersionAtHello = 0;
  let serverAgents = [];
  const agent = $derived(
    agents?.find((row) => row.id === agentId && isChatAgent(row)),
  );
  const address = $derived(
    sessionId ? { agent_id: agentId, session_id: sessionId } : null,
  );

  // The Desktop mints a fresh id for every window. Reload and a remount
  // after sign-in keep that id, unlike closing the window and opening a new
  // one. Only the address belongs here, never a capture or its handle.
  const windowId =
    new URLSearchParams(location.search).get('desktop_session') ||
    newLaunch().id;
  const captures = createQuickChatCaptures(windowId);
  setContext('quickChatCaptures', captures);
  // SessionView remounts when the address changes. Keep even memory-only
  // pending submissions with this window across those remounts.
  const submit = createChatSubmissions(startChatRun);
  setContext('chatPopupOrigin', () => ({ submit }));
  const draftKey = `~quick:${windowId}`;
  setContext('quickChatEphemeralDraft', () =>
    native?.mode === 'ephemeral' ? draftKey : '',
  );
  const addressKey = `vbot.quickChat.${windowId}`;

  function rememberTarget() {
    try {
      sessionStorage.setItem(
        addressKey,
        JSON.stringify({ agentId, sessionId, configuredAgent: native.agent }),
      );
    } catch {
      // Storage disabled. This mount still retains the conversation.
    }
  }

  function restoreTarget(target) {
    agentId = target.agent;
    sessionId = target.mode === 'fixed' ? target.session : '';
    try {
      const saved = JSON.parse(sessionStorage.getItem(addressKey));
      if (
        typeof saved?.agentId !== 'string' ||
        !saved.agentId ||
        typeof saved.sessionId !== 'string'
      )
        return;
      // The main Desktop may have followed a rename while this page was
      // unloaded. Keep a locally observed rename until the host catches up.
      if (saved.configuredAgent === target.agent) agentId = saved.agentId;
      if (target.mode !== 'fixed') sessionId = saved.sessionId;
    } catch {
      // Missing or unreadable window state starts from the native target.
    }
  }

  async function refreshAgents() {
    const version = ++rosterVersion;
    try {
      const result = await listAgents();
      if (disposed || version !== rosterVersion) return;
      agents = result.agents;
      if (version > rosterVersionAtHello) serverAgents = agents;
      rosterFailed = false;
    } catch {
      if (!disposed && version === rosterVersion) rosterFailed = true;
    }
  }

  const state = $state(createAppControllerState());
  const setup = createAppSetup({
    get modelsRefreshToken() {
      return state.modelsRefreshToken;
    },
    get setupRefreshToken() {
      return state.setupRefreshToken;
    },
  });
  const app = createAppController({
    state,
    onAppError: (message) => (error = message),
    onLoadProjects: () => {},
    onConnectionReady() {
      rosterVersionAtHello = rosterVersion;
      serverAgents = [];
    },
    onReloadAgents: refreshAgents,
    onRecoverInitialAgents: () => rosterFailed && refreshAgents(),
    onAgentIdChanged(oldId, newId, replayActiveRuns) {
      const rename = identityAgentRename(
        oldId,
        newId,
        replayActiveRuns,
        serverAgents,
      );
      renameComposerAgent(oldId, newId, replayActiveRuns, serverAgents);
      submit.renameAgent(rename);
      if (rename.moves(agentId, sessionId)) {
        agentId = newId;
        rememberTarget();
        if (agents && !rename.hasBoth(agents))
          agents = agents.map((row) =>
            row.id === oldId ? { ...row, id: newId } : row,
          );
      }
    },
    onPublicResourceChange(kind) {
      if (kind === 'settings') void setup.refreshSettings();
    },
  });
  setContext('permissionApprovals', {
    resolve: (...args) => resolvePermissionApproval(...args),
    get requests() {
      return state.permissionApprovals.requests;
    },
  });
  const events = $derived({
    ...app.sessionViewEvents(),
    providers: setup.settings?.providers?.items ?? [],
    chatWorkingMode: appearancePrefs.chatWorkingMode,
    onNavigateToSession: openFull,
  });
  setContext('sessionViewEvents', () => events);

  function applyState(next) {
    if (!native) {
      restoreTarget(next);
      app.connectServerEvents();
      void setup.refreshSettings();
      void refreshAgents();
    } else if (native.agent !== next.agent && agentId === native.agent) {
      // A target change retires this popup. Only a rename changes its Agent
      // in place, and Desktop can report it before this window's server feed.
      submit.renameAgent(identityAgentRename(native.agent, next.agent));
      agentId = next.agent;
      void refreshAgents();
    }
    const focus =
      next.visible &&
      (!native?.visible ||
        next.error ||
        next.captures.some((id) => !native.captures.includes(id)));
    native = next;
    pinned = next.pinned;
    missingBridge = false;
    captures.update(next.captures);
    if (focus) captures.focus();
  }

  onMount(() => {
    const unsubscribe = onQuickChatState(applyState);
    const visibility = () => handleVisibilityChange(state.connectionState);
    const timeout = setTimeout(() => {
      if (!native) missingBridge = true;
    }, 5000);
    document.addEventListener('visibilitychange', visibility);
    return () => {
      disposed = true;
      clearTimeout(timeout);
      unsubscribe();
      document.removeEventListener('visibilitychange', visibility);
      captures.destroy();
      app.destroy();
      setup.destroy();
    };
  });

  async function togglePin() {
    if (pinBusy) return;
    pinBusy = true;
    error = '';
    try {
      pinned = await setQuickChatPinned(!pinned);
    } catch {
      error = t('quickChat.actionFailed');
    } finally {
      pinBusy = false;
    }
  }

  async function openFull(target) {
    if (!target || opening) return;
    opening = true;
    error = '';
    try {
      const id = qualifyAgentAddress(target.agent_id, target.project_id);
      if (!(await openQuickChatSession(id, target.session_id)))
        error = t('quickChat.actionFailed');
    } catch {
      error = t('quickChat.actionFailed');
    } finally {
      opening = false;
    }
  }

  const draftFiles = $derived.by(() => {
    const id = agentId;
    return (request) => listFiles(id, request);
  });
  let notice = $state('');
  async function sendFirst(content, options) {
    error = '';
    notice = '';
    const origin = agentId;
    const result = await submitNewSession(
      submit,
      'quick',
      {
        agentAddress: origin,
        key: draftKey,
        ephemeral: native.mode === 'ephemeral',
      },
      content,
      options,
    );
    if (result.response.command_handled) notice = result.response.reply;
    if (!result.sessionId) {
      if (
        result.response.command_handled ||
        result.response.session_available === false
      )
        return true;
      throw new Error(t('chat.sendError'));
    }
    if (result.destination !== origin) agentId = result.destination;
    sessionId = result.sessionId;
    rememberTarget();
    if (native.mode === 'ephemeral') return true;
    return { draftKey: sessionKey(agentId, sessionId), historyKey: agentId };
  }
</script>

<main>
  {#if !native}
    <p role="status">
      {missingBridge ? t('quickChat.noBridge') : t('common.loading')}
    </p>
  {:else}
    <header>
      <div class="identity">
        <h1>{agent?.name || agentId}</h1>
        {#if native.mode === 'ephemeral'}
          <span>{t('quickChat.ephemeral')}</span>
        {:else if native.mode === 'fixed'}
          <span>{t('quickChat.fixed')}</span>
        {:else if !address}
          <span>{t('quickChat.new')}</span>
        {/if}
      </div>
      {#if address}
        <Button
          variant="tertiary"
          onClick={() => openFull(address)}
          disabled={opening}
        >
          {t('quickChat.openFull')}
          <svg width="14" height="14" viewBox="0 0 16 16" aria-hidden="true">
            <path d="M5 11 13 3M6 3h7v7M3 5v8h8" />
          </svg>
        </Button>
      {/if}
      <Button
        variant="tertiary"
        icon
        ariaLabel={t('quickChat.pin')}
        tooltip={t('quickChat.pin')}
        aria-pressed={pinned}
        disabled={pinBusy}
        onClick={togglePin}
      >
        <svg
          class:pinned
          width="17"
          height="17"
          viewBox="0 0 20 20"
          aria-hidden="true"
        >
          <path d="M6 3h8M7 3v5l-3 4v1h12v-1l-3-4V3M10 13v5" />
        </svg>
      </Button>
    </header>
    {#if native.error}<Banner role="alert" variant="warn"
        >{native.error === 'limit'
          ? t('quickChat.captureLimit')
          : t('quickChat.captureFailed')}</Banner
      >{/if}
    {#if captures.acknowledgementFailed}<Banner role="alert" variant="warn"
        >{t('quickChat.previewStale')}</Banner
      >{/if}
    {#if error}<Banner role="alert" variant="error">{error}</Banner>{/if}
    {#if state.serverNoticeState === 'offline' || rosterFailed}
      <Banner role="alert" variant="warn">
        {t('status.serverUnavailableTitle')}
        <Button
          variant="tertiary"
          onClick={() => {
            app.connectServerEvents();
            void refreshAgents();
          }}>{t('common.retry')}</Button
        >
      </Banner>
    {/if}
    {#if notice}<Banner role="status">{notice}</Banner>{/if}
    {#if !agents}
      {#if !rosterFailed}<p role="status">{t('loading.agents')}</p>{/if}
    {:else if !agent || (native.mode === 'fixed' && !address)}
      <Banner role="alert" variant="error"
        >{t('quickChat.agentUnavailable')}</Banner
      >
    {:else if address}
      <SessionView {address} active={native.visible} hideOpenFull />
    {:else}
      <div class="start">
        <h2>{t('quickChat.question')}</h2>
        {#if captures.pending.length}<p>{t('quickChat.local')}</p>{/if}
        {#if native.mode === 'ephemeral'}<p>
            {t('quickChat.ephemeralHint')}
          </p>{/if}
      </div>
      <div class="input">
        <ChatComposer
          {draftKey}
          historyKey={agentId}
          onListFiles={draftFiles}
          onSendMessage={sendFirst}
          onTranscriptionError={(message) => (error = message)}
        />
      </div>
    {/if}
  {/if}
</main>

<style>
  main {
    display: flex;
    flex-direction: column;
    container: chat-popup / inline-size;
    width: 100%;
    min-width: 0;
    background: var(--chat-bg);
  }
  header {
    display: flex;
    align-items: center;
    flex: none;
    gap: var(--space-sm);
    padding: var(--space-sm) var(--space-md);
    background: var(--surface);
    border-bottom: 1px solid var(--border);
  }
  .identity {
    flex: 1;
    min-width: 0;
  }
  h1,
  h2,
  p {
    margin: 0;
  }
  h1 {
    font-size: var(--fs-body-md);
    overflow: hidden;
    white-space: nowrap;
    text-overflow: ellipsis;
  }
  span,
  p {
    color: var(--text-med);
    font-size: var(--fs-body-sm);
  }
  svg {
    fill: none;
    stroke: currentColor;
    stroke-width: 1.65;
    stroke-linecap: round;
    stroke-linejoin: round;
  }
  svg.pinned {
    color: var(--accent);
    fill: currentColor;
  }
  .start {
    flex: 1;
    min-height: 0;
    overflow-y: auto;
    display: flex;
    flex-direction: column;
    align-items: center;
    gap: var(--space-sm);
    padding-inline: var(--space-lg);
    text-align: center;
  }
  h2 {
    color: var(--text-hi);
    font-size: var(--fs-body-lg);
    margin-top: auto;
  }
  .start > :last-child {
    margin-bottom: auto;
  }
  p {
    max-width: 35ch;
    text-wrap: balance;
  }
  main > p {
    margin: auto;
    text-align: center;
  }
  .input {
    padding: var(--space-sm);
  }
</style>
