<script module>
  const loadLiveVoice = () => import('../LiveVoice.svelte');
</script>

<script>
  import { onMount } from 'svelte';
  import { t } from '$lib/i18n.js';
  import {
    isDesktopAccessor,
    onDesktopLiveRequest,
  } from '$lib/desktopBridge.js';
  import LazyContent from '../ui/LazyContent.svelte';

  let {
    configured,
    serverUnavailable,
    onToast = () => {},
    ...props
  } = $props();
  let requested = $state(false);
  let handleRequest;

  // After its first use, retain the call owner across configuration changes.
  $effect(() => {
    if (configured) requested = true;
  });

  onMount(() => {
    if (!isDesktopAccessor()) return;
    return onDesktopLiveRequest((request) => {
      if (serverUnavailable) return false;
      if (handleRequest) return handleRequest(request);
      // A delayed import must never open the microphone for an old hotkey.
      onToast({
        title: t('live.title'),
        message: configured
          ? t('live.notice.loading')
          : t('live.error.notConfigured'),
        variant: configured ? 'info' : 'error',
      });
      return !configured;
    });
  });

  function subscribeDesktopRequests(handler) {
    handleRequest = handler;
    return () => {
      handleRequest = null;
    };
  }
</script>

{#if requested}
  <LazyContent load={loadLiveVoice}>
    {#snippet children(Component)}
      <Component
        {configured}
        {serverUnavailable}
        {onToast}
        {subscribeDesktopRequests}
        {...props}
      />
    {/snippet}
  </LazyContent>
{/if}
