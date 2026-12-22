<script>
  import { onDestroy, onMount, untrack } from 'svelte';
  import { openFilePreview, getFilePreviewRevision } from '$lib/api.js';
  import { isSignedFileUrl } from '$lib/mediaUrls.js';
  import { t } from '$lib/i18n.js';
  import { tooltip } from '$lib/tooltip.js';
  import Button from '../ui/Button.svelte';
  import EmptyState from '../ui/EmptyState.svelte';
  import Banner from '../ui/Banner.svelte';
  import Toggle from '../ui/Toggle.svelte';

  let { active = true, request = null, workspaceActions } = $props();
  let preview = $state(null);
  let loading = $state(false);
  let openError = $state('');
  let refreshError = $state('');
  let frameUnavailable = $state(false);
  let error = $derived(
    openError ||
      refreshError ||
      (frameUnavailable ? t('preview.unavailable') : ''),
  );
  let autoRefresh = $state(true);
  let frame = $state(null);
  let frameGeneration = $state(0);
  let frameUrl = $state('');
  let refreshCount = $state(0);
  let currentUrl = '';
  let pageLabel = $state('');
  let pagePath = $derived(pageLabel || preview?.filename || '');
  // What automatic reload does now, and how often it has reloaded.
  let liveDetails = $derived({
    title: t('preview.autoRefresh'),
    text: autoRefresh ? t('preview.liveHint') : t('preview.pausedHint'),
    rows: refreshCount
      ? [{ label: t('preview.refreshCount'), value: String(refreshCount) }]
      : [],
  });
  let abortController;
  let openGeneration = 0;
  let handledRequest = null;
  let retryPoll;

  async function open({ source, standalone, filename } = handledRequest) {
    if (!source.trim()) return;
    const generation = ++openGeneration;
    abortController?.abort();
    abortController = new AbortController();
    loading = true;
    openError = '';
    refreshError = '';
    try {
      // An attachment or SSH file grants only its own bytes. Never request
      // a folder capability, follow navigation messages or poll siblings.
      if (standalone && !isSignedFileUrl(source)) {
        openError = t('preview.unavailable');
        return;
      }
      const next = standalone
        ? { url: source, filename }
        : await openFilePreview(source.trim(), {
            signal: abortController.signal,
          });
      if (generation !== openGeneration) return;
      preview = next;
      currentUrl = next.url;
      frameUnavailable = false;
      pageLabel = next.filename;
      refreshCount = 0;
      reload();
    } catch (cause) {
      if (generation === openGeneration) openError = cause.message;
    } finally {
      if (generation === openGeneration) loading = false;
    }
  }

  $effect(() => {
    const next = request;
    if (next?.source && next !== handledRequest) {
      handledRequest = next;
      untrack(() => void open(next));
    }
  });

  function reload() {
    if (!currentUrl) return;
    // A fresh frame guarantees a document load, even for the same #fragment
    // URL or an explicitly reopened entry whose iframe navigated elsewhere.
    frameUrl = currentUrl;
    frameGeneration += 1;
  }

  function retry() {
    if (openError) void open();
    else if (refreshError) retryPoll?.();
    else if (frameUnavailable) {
      frameUnavailable = false;
      reload();
    }
  }

  onMount(() => {
    const onNavigation = (event) => {
      if (
        !preview?.token ||
        event.source !== frame?.contentWindow ||
        event.origin !== 'null' ||
        !['vbot-preview-ready', 'vbot-preview-unavailable'].includes(
          event.data?.type,
        ) ||
        typeof event.data.url !== 'string'
      )
        return;
      try {
        const url = new URL(event.data.url);
        const expected = new URL(preview.url, window.location.href);
        if (
          url.origin === expected.origin &&
          url.pathname.startsWith(`/api/preview-assets/${preview.token}/`)
        ) {
          currentUrl = url.href;
          frameUnavailable = event.data.type === 'vbot-preview-unavailable';
          pageLabel = decodeURIComponent(
            url.pathname.split(`/api/preview-assets/${preview.token}/`)[1],
          );
        }
      } catch {
        /* Ignore malformed messages from preview content. */
      }
    };
    window.addEventListener('message', onNavigation);
    return () => window.removeEventListener('message', onNavigation);
  });

  $effect(() => {
    const token = preview?.token;
    if (!active || !token || loading) return;
    const live = autoRefresh;
    let disposed = false;
    let checking = false;
    let timer;
    let revision = untrack(() => preview.revision);
    const controller = new AbortController();
    async function check() {
      if (disposed || checking) return;
      checking = true;
      clearTimeout(timer);
      if (document.visibilityState !== 'hidden') {
        try {
          const next = await getFilePreviewRevision(token, {
            signal: controller.signal,
          });
          if (disposed) return;
          refreshError = '';
          if (next.revision !== revision) {
            revision = next.revision;
            preview.revision = revision;
            refreshCount += 1;
            reload();
          }
        } catch (cause) {
          if (!disposed) refreshError = cause.message;
        }
      }
      checking = false;
      if (!disposed && live) timer = setTimeout(check, 1500);
    }
    retryPoll = check;
    if (live) timer = setTimeout(check, 1500);
    return () => {
      disposed = true;
      retryPoll = null;
      controller.abort();
      clearTimeout(timer);
    };
  });

  onDestroy(() => {
    openGeneration += 1;
    abortController?.abort();
  });
</script>

<div class="html-preview" hidden={!active}>
  <div class="html-preview__toolbar">
    <span
      class="html-preview__filename"
      use:tooltip={{ text: pagePath, mono: true, whenTruncated: true }}
      >{pagePath || t('split.preview')}</span
    >
    {#if preview?.token}
      <span class="html-preview__live-control" use:tooltip={liveDetails}>
        <span class="html-preview__live" aria-live="polite">
          <span class:paused={!autoRefresh} class="html-preview__dot"></span>
          {autoRefresh ? t('preview.live') : t('preview.paused')}
          {#if refreshCount}<span class="html-preview__count"
              >{refreshCount}</span
            >{/if}
        </span>
        <Toggle
          size="sm"
          checked={autoRefresh}
          onChange={(value) => (autoRefresh = value)}
          ariaLabel={t('preview.autoRefresh')}
        />
      </span>
    {/if}
    {#if preview}
      <Button
        variant="tertiary"
        icon
        ariaLabel={t('preview.reload')}
        tooltip={t('preview.reload')}
        onClick={reload}
      >
        <svg
          width="16"
          height="16"
          viewBox="0 0 24 24"
          fill="none"
          stroke="currentColor"
          stroke-width="1.6"
          aria-hidden="true"><path d="M20 11a8 8 0 1 0-2 6M20 4v7h-7" /></svg
        >
      </Button>
    {/if}
    {#if preview?.token}
      <Button
        variant="tertiary"
        icon
        ariaLabel={t('preview.home')}
        tooltip={t('preview.home')}
        onClick={() => {
          currentUrl = preview.url;
          reload();
        }}
      >
        <svg
          width="16"
          height="16"
          viewBox="0 0 24 24"
          fill="none"
          stroke="currentColor"
          stroke-width="1.6"
          aria-hidden="true"
          ><path d="m3 11 9-8 9 8M5 9v12h14V9M9 21v-8h6v8" /></svg
        >
      </Button>
    {/if}
    {@render workspaceActions?.()}
  </div>
  {#if error}
    <Banner variant="error" role="alert" class="html-preview__feedback">
      {t('preview.failed')}
      {error}
      <Button onClick={retry}>{t('common.retry')}</Button>
    </Banner>
  {:else if loading}
    <Banner class="html-preview__feedback" role="status"
      >{t('preview.loading')}</Banner
    >
  {/if}
  {#if preview}
    {#key frameGeneration}
      <iframe
        class:unavailable={frameUnavailable}
        bind:this={frame}
        src={frameUrl}
        title={t('preview.frame')}
        sandbox="allow-scripts allow-downloads"
        referrerpolicy="no-referrer"
        allow="camera 'none'; microphone 'none'; geolocation 'none'; clipboard-read 'none'; clipboard-write 'none'"
      >
      </iframe>
    {/key}
  {:else if !loading && !error}
    <EmptyState
      fill
      title={t('preview.emptyTitle')}
      description={t('preview.emptyDescription')}
    >
      {#snippet icon()}<svg
          width="38"
          height="38"
          viewBox="0 0 32 32"
          fill="none"
          stroke="currentColor"
          stroke-width="1.2"
          aria-hidden="true"
          ><rect x="3" y="5" width="26" height="22" rx="3" /><path
            d="M3 11h26M7 8h1m3 0h1m-1 8-4 4 4 4m10-8 4 4-4 4m-3-9-4 10"
          /></svg
        >{/snippet}
    </EmptyState>
  {/if}
</div>

<style>
  .html-preview {
    display: flex;
    flex-direction: column;
    flex: 1;
    min-height: 0;
    min-width: 0;
    background: var(--bg);
  }
  .html-preview[hidden] {
    display: none;
  }
  .html-preview__toolbar {
    display: flex;
    align-items: center;
    gap: 10px;
    min-height: 42px;
    padding: 4px 12px;
    background: var(--surface);
    border-bottom: 1px solid var(--border);
  }
  .html-preview__filename {
    flex: 1;
    overflow: hidden;
    text-overflow: ellipsis;
    white-space: nowrap;
    font: var(--fs-mono-xs) var(--font-mono);
    color: var(--text-hi);
  }
  .html-preview__live-control {
    display: flex;
    align-items: center;
    gap: 10px;
  }
  .html-preview__live {
    display: flex;
    align-items: center;
    gap: 6px;
    color: var(--text-med);
    font-size: var(--fs-label-sm);
  }
  .html-preview__dot {
    width: 6px;
    height: 6px;
    border-radius: 50%;
    background: var(--green);
  }
  .html-preview__dot.paused {
    background: var(--text-lo);
  }
  .html-preview__count {
    color: var(--text-lo);
    font-size: var(--fs-label-sm);
    font-variant-numeric: tabular-nums;
  }
  :global(.html-preview__feedback) {
    margin: 10px;
  }
  iframe {
    width: 100%;
    flex: 1;
    min-height: 0;
    border: 0;
    background: white;
  }
  iframe.unavailable {
    visibility: hidden;
  }
</style>
