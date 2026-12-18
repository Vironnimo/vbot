<script>
  // Renders ChatTimeline for one Session the way ChatView does: projects the
  // Session's rows once and passes them with its key and current Run. Tests
  // hand in a `sessionState` and mutate it; the projection follows.
  import ChatTimeline from '../ChatTimeline.svelte';
  import { visibleTimelineItemsForRender } from '../../lib/chatState.js';

  let { sessionState, ...timelineProps } = $props();
  let timelineItems = $derived(visibleTimelineItemsForRender(sessionState));
  let timeline;
  export function revealSearchHit(destination, current) {
    return timeline.revealSearchHit(destination, current);
  }
</script>

<ChatTimeline
  bind:this={timeline}
  {...timelineProps}
  {timelineItems}
  sessionKey={sessionState?.key ?? ''}
  historyGeneration={sessionState?.historyGeneration ?? ''}
  currentRun={sessionState?.currentRun ?? null}
/>
