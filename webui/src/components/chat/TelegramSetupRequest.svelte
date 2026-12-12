<script module>
  const loadTelegramSetup = () => import('../telegram/TelegramSetup.svelte');
</script>

<script>
  import { untrack } from 'svelte';
  import { advanceTelegramSetup, getPendingTelegramSetup } from '$lib/api.js';
  import { t } from '$lib/i18n.js';
  import Banner from '../ui/Banner.svelte';
  import Button from '../ui/Button.svelte';
  import LazyContent from '../ui/LazyContent.svelte';

  // ChatView keys this component to the active Session. The event props
  // also refresh on unrelated activity, so track only the channels token.
  let { agentId, projectId, sessionId, refreshToken } = $props();
  const channelChanges = $derived(refreshToken);
  const params = untrack(() => ({
    agent_id: agentId,
    session_id: sessionId,
    ...(projectId ? { project_id: projectId } : {}),
  }));
  let pending = $state(null);
  let opened = $state(null);
  let cancelling = $state(false);
  let cancelFailed = $state(null);
  let reload = $state(0);

  $effect(() => {
    void channelChanges;
    void reload;
    const request = new AbortController();
    untrack(() => readPending(request.signal));
    return () => request.abort();
  });

  async function readPending(signal) {
    try {
      const result = await getPendingTelegramSetup(params, { signal });
      if (!signal.aborted) pending = result?.setup_id ? result : null;
    } catch {
      // Reconcile on the next Channel invalidation, reconnect or activation.
    }
  }

  $effect(() => {
    if (!pending?.expires_at) return;
    const remaining = Date.parse(pending.expires_at) - Date.now();
    if (!Number.isFinite(remaining)) return;
    const timer = setTimeout(() => (pending = null), Math.max(0, remaining));
    return () => clearTimeout(timer);
  });

  async function cancel(setupId) {
    if (cancelling) return;
    cancelling = true;
    cancelFailed = null;
    try {
      await advanceTelegramSetup({ setup_id: setupId, action: 'cancel' });
      if (pending?.setup_id === setupId) pending = null;
    } catch {
      cancelFailed = setupId;
    } finally {
      cancelling = false;
      reload += 1;
    }
  }

  function close() {
    opened = null;
    reload += 1;
  }
</script>

{#if pending}
  <Banner appearance="tray" role="status" data-telegram-setup>
    <svg
      class="tray-icon"
      width="14"
      height="14"
      viewBox="0 0 24 24"
      fill="none"
      stroke="currentColor"
      stroke-width="1.5"
      stroke-linecap="round"
      stroke-linejoin="round"
      aria-hidden="true"
    >
      <path d="M21 3 3 10l7 3 4 7 7-17Zm0 0L10 13" />
    </svg>
    <p>
      {cancelFailed === pending.setup_id
        ? t('chat.telegramSetup.cancelError')
        : t('chat.telegramSetup.notice')}
    </p>
    <span class="actions">
      <Button
        variant="tertiary"
        disabled={cancelling}
        onClick={() => cancel(pending.setup_id)}
      >
        {t('common.cancel')}
      </Button>
      <Button
        variant="primary"
        disabled={cancelling}
        onClick={() => (opened = pending.setup_id)}
      >
        {t('chat.telegramSetup.open')}
      </Button>
    </span>
  </Banner>
{/if}

<!-- Completing the wizard clears the pending request before the user closes
     its confirmation. Keep that dialog independent of the notice. -->
{#if opened}
  {#key opened}
    <LazyContent load={loadTelegramSetup}>
      {#snippet children(TelegramSetup)}
        <TelegramSetup
          setupId={opened}
          refreshToken={channelChanges}
          onClose={close}
          onDone={close}
        />
      {/snippet}
    </LazyContent>
  {/key}
{/if}

<style>
  .actions {
    display: inline-flex;
    flex-shrink: 0;
    gap: 4px;
  }
</style>
