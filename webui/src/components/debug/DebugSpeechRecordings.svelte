<script>
  import { onDestroy, untrack } from 'svelte';
  import { debugSpeechClear, debugSpeechList } from '$lib/api.js';
  import { activeLocaleTag, t } from '$lib/i18n.js';
  import { formatDateTimeInApplicationZone } from '$lib/dateTimePrefs.svelte.js';
  import AudioPlayer from '../ui/AudioPlayer.svelte';
  import Banner from '../ui/Banner.svelte';
  import Button from '../ui/Button.svelte';
  import ConfirmDialog from '../ui/ConfirmDialog.svelte';

  let {
    settings = null,
    active = true,
    debugTracesRefreshToken = 0,
  } = $props();
  let enabled = $derived(settings?.debug?.enabled === true);
  let limit = $derived(settings?.debug?.speech_recording_limit ?? 10);
  let recordings = $state([]);
  let unreadable = $state(0);
  let opened = $state([]);
  let error = $state('');
  let loading = $state(false);
  let clearing = $state(false);
  let showConfirm = $state(false);
  let clearError = $state('');
  let retry = $state(0);
  let request = 0;
  let disposed = false;
  onDestroy(() => {
    disposed = true;
    request++;
  });

  $effect(() => {
    void debugTracesRefreshToken;
    void limit;
    void retry;
    const capture = enabled;
    if (!active || clearing) return;
    const token = ++request;
    if (!capture) {
      recordings = [];
      unreadable = 0;
      error = '';
      loading = false;
      return;
    }
    const controller = new AbortController();
    untrack(() => {
      loading = true;
      error = '';
      void debugSpeechList({ signal: controller.signal })
        .then(
          (result) => {
            if (disposed || token !== request) return;
            recordings = result.recordings;
            unreadable = result.unreadable_count ?? 0;
            opened = opened.filter((id) =>
              recordings.some((record) => record.recording_id === id),
            );
          },
          (failure) => {
            if (!disposed && token === request)
              error = failure?.message || t('errors.generic');
          },
        )
        .finally(() => {
          if (!disposed && token === request) loading = false;
        });
    });
    return () => {
      request++;
      controller.abort();
    };
  });

  async function clearRecordings() {
    if (clearing) return;
    clearing = true;
    clearError = '';
    request++;
    try {
      await debugSpeechClear();
      if (disposed) return;
      recordings = [];
      unreadable = 0;
      opened = [];
      showConfirm = false;
    } catch (failure) {
      if (!disposed) clearError = failure?.message || t('errors.generic');
    } finally {
      if (!disposed) clearing = false;
    }
  }

  function toggle(recordingId, event) {
    opened = event.currentTarget.open
      ? [...opened.filter((id) => id !== recordingId), recordingId]
      : opened.filter((id) => id !== recordingId);
  }

  function timestamp(value) {
    return formatDateTimeInApplicationZone(value, activeLocaleTag(), {
      dateStyle: 'medium',
      timeStyle: 'medium',
    });
  }
  function recordingsSummary() {
    if (!enabled) return t('debug.speech.disabled');
    if (loading && recordings.length === 0) return t('common.loading');
    if (error || unreadable)
      return t('debug.speech.shown', { count: recordings.length });
    if (recordings.length === 0) return t('debug.speech.empty');
    return recordings.length === 1
      ? t('debug.speech.countOne')
      : t('debug.speech.countMany', { count: recordings.length });
  }
</script>

<!-- One group: a row for the kept recordings with the Clear action, then one
     disclosure row per recording, newest first (webui/design.md ->
     Configuration page design requirement). What the recordings hold is the
     section's "?". -->
{#if enabled && (error || unreadable)}
  <Banner variant="warn" role="alert">
    {error || t('debug.speech.unreadable', { count: unreadable })}
    <Button variant="secondary" disabled={loading} onClick={() => retry++}
      >{t('common.retry')}</Button
    >
  </Banner>
{/if}
<div class="s-group">
  <div class="s-row s-row--compact">
    <div class="s-row-info">
      <div class="s-row-label">{t('debug.speech.recordings')}</div>
      <div class="s-row-desc" role={loading ? 'status' : undefined}>
        {recordingsSummary()}
      </div>
    </div>
    <div class="s-row-control">
      <Button
        variant="secondary"
        disabled={clearing}
        onClick={() => {
          clearError = '';
          showConfirm = true;
        }}
      >
        {t('debug.speech.clear')}
      </Button>
    </div>
  </div>
  {#each recordings as recording (recording.recording_id)}
    <details
      class="s-disclosure"
      ontoggle={(event) => toggle(recording.recording_id, event)}
    >
      <summary>
        <span class="s-row-label">{timestamp(recording.timestamp)}</span>
        <span class="s-disclosure__meta speech-debug__preview"
          >{recording.text ||
            recording.error?.message ||
            recording.error?.type ||
            t('debug.speech.noText')}</span
        >
      </summary>
      <div class="s-disclosure__body speech-debug__body">
        {#if recording.error}
          <Banner variant="warn"
            >{recording.error.message || recording.error.type}</Banner
          >
        {:else}
          <p class="speech-debug__transcript">
            {recording.text || t('debug.speech.noText')}
          </p>
        {/if}
        {#if active && enabled && opened.includes(recording.recording_id)}
          <AudioPlayer
            src={recording.audio_url}
            ariaLabel={t('debug.speech.audio')}
          />
        {/if}
      </div>
    </details>
  {/each}
</div>

{#if showConfirm && active}
  <ConfirmDialog
    title={t('debug.speech.clear')}
    body={t('debug.speech.clearConfirm')}
    confirmLabel={t('common.delete')}
    busy={clearing}
    error={clearError}
    onConfirm={clearRecordings}
    onCancel={() => (showConfirm = false)}
  />
{/if}

<style>
  .speech-debug__preview {
    overflow: hidden;
    text-overflow: ellipsis;
    white-space: nowrap;
  }

  .speech-debug__body {
    display: flex;
    flex-direction: column;
    gap: var(--space-md);
  }

  .speech-debug__transcript {
    margin: 0;
    white-space: pre-wrap;
    overflow-wrap: anywhere;
    color: var(--text-hi);
  }
</style>
