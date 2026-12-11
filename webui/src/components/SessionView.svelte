<script>
  import { getContext, setContext, onDestroy } from 'svelte';
  import Banner from './ui/Banner.svelte';
  import { t } from '$lib/i18n.js';
  import ChatComposer from './ChatComposer.svelte';
  import {
    sessionKey,
    ownedSessionDraftKey,
  } from '$lib/chatState/sessionState.js';
  import ChatView from './ChatView.svelte';
  import { formatAgentAddress, parseAgentAddress } from '$lib/agentAddress.js';

  // Bind a native Chat surface to one canonical address, including hidden
  // owners. The host supplies its event feed once, at the App boundary.
  let {
    address,
    draft = null,
    active = true,
    readOnly = false,
    includeInherited = true,
    monitor = null,
    references = null,
    hideOpenFull = false,
    getUIContext = null,
    presentation = 'conversation',
  } = $props();
  setContext('sessionMarkdownReferences', () => references);
  const getEvents = getContext('sessionViewEvents');
  const events = $derived(getEvents?.() ?? {});
  const agentAddress = $derived(
    formatAgentAddress(address?.agent_id, address?.project_id),
  );
  const sessionId = $derived(address?.session_id);
  let composer = $state(null);
  let error = $state('');
  let closed = false;
  let sending = false;
  const destinationKey = (address) =>
    ownedSessionDraftKey(
      sessionKey(
        formatAgentAddress(address.agent_id, address.project_id),
        address.session_id,
      ),
      address.generation_id,
    );
  function saveRemainingDraft(input, source) {
    // A Session can exist before the first send is acknowledged. On the
    // next visit the owner might already open it by canonical address.
    if (source?.launch.address && !source.launch.admitted)
      input?.moveDraft(source.key, destinationKey(source.launch.address));
  }
  onDestroy(() => {
    closed = true;
    if (!sending) saveRemainingDraft(composer, draft);
  });
  const sendFirst = $derived.by(() => {
    const source = draft;
    if (!source) return null;
    return async (content, options) => {
      const input = composer;
      sending = true;
      error = '';
      try {
        const { address } = await source.sendFirst(content, options);
        return {
          draftKey: destinationKey(address),
          historyKey: formatAgentAddress(address.agent_id, address.project_id),
        };
      } finally {
        sending = false;
        if (closed) saveRemainingDraft(input, source);
      }
    };
  });

  function openSession({ agentId: qualified, sessionId }) {
    const { agentId, projectId } = parseAgentAddress(qualified);
    return events.onNavigateToSession?.({
      agent_id: agentId,
      session_id: sessionId,
      ...(projectId ? { project_id: projectId } : {}),
      ...(qualified === agentAddress &&
      sessionId === address?.session_id &&
      address.generation_id
        ? { generation_id: address.generation_id }
        : {}),
    });
  }
</script>

{#if draft}
  <div class="session-draft" hidden={!active}>
    {#if error}<Banner variant="error" role="alert">{error}</Banner>{/if}
    <ChatComposer
      bind:this={composer}
      draftKey={draft.key}
      placeholder={t('chat.ownedMessagePlaceholder')}
      onListFilesForSubmit={draft.listFilesOnSend}
      onSendMessage={sendFirst}
      onTranscriptionError={(message) => (error = message)}
    />
  </div>
{:else if agentAddress && sessionId}
  {#key JSON.stringify( [agentAddress, sessionId, address.generation_id, readOnly, includeInherited] )}
    <ChatView
      {...events}
      {active}
      {readOnly}
      {monitor}
      {presentation}
      {getUIContext}
      boundSession={{
        agentAddress,
        sessionId,
        includeInherited,
        generationId: address.generation_id,
      }}
      onOpenFull={!hideOpenFull && events.onNavigateToSession
        ? openSession
        : null}
      navigateToSubAgent={openSession}
      draftScope="embed"
      chatWidth="full"
    />
  {/key}
{/if}

<style>
  .session-draft:not([hidden]) {
    display: flex;
    flex-direction: column;
    justify-content: flex-end;
    height: 100%;
    padding: var(--space-sm);
  }
</style>
