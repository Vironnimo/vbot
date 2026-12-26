<script>
  import AudioPlayer from '../ui/AudioPlayer.svelte';
  import ChatWidget from './ChatWidget.svelte';
  import ChatPortal from './ChatPortal.svelte';
  import {
    isTextToSpeechTool,
    showWidgetFromTool,
    portalFromTool,
    speechArtifactFromTool,
  } from '$lib/chatTimelinePresentation.js';

  let { item, child, viewState } = $props();
  const shownWidget = $derived(showWidgetFromTool(child));
  const shownPortal = $derived(portalFromTool(child));
</script>

{#if isTextToSpeechTool(child)}
  {@const speechArtifact = speechArtifactFromTool(child)}
  {@const playback = ['running', 'success'].includes(child.status)
    ? child.speechPlayback
    : ''}
  {#if speechArtifact || playback}
    {@const speechKey = `${item.runId ?? item.id}:${child.toolCallId ?? child.id}`}
    <!-- App owns speech across navigation. The autoplay claim is a
               fallback for this renderer without an App speech context. -->
    <AudioPlayer
      class="speech-audio-player"
      {speechKey}
      src={speechArtifact?.url ?? ''}
      {playback}
      cancelled={item.status === 'cancelled'}
      autoplay={!viewState.readOnly &&
        speechArtifact?.autoplay !== false &&
        item.source === 'live' &&
        item.status !== 'cancelled' &&
        viewState.claimAutoplay(speechKey)}
    />
  {/if}
{/if}
{#if shownWidget}
  {#key shownWidget.id}
    <ChatWidget widget={shownWidget} />
  {/key}
{/if}
{#if shownPortal}
  <ChatPortal portal={shownPortal} />
{/if}
