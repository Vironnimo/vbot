<script>
  import { t } from '$lib/i18n.js';
  import { tooltip } from '$lib/tooltip.js';
  import {
    compactionSeparatorDetails,
    compactionSeparatorLabel,
    compactionSummaryText,
  } from '$lib/chatTimelinePresentation.js';

  import CopyButton from '../ui/CopyButton.svelte';
  import {
    onDisclosureChange,
    timelineViewState,
  } from './timelineViewState.svelte.js';

  let { item, inRun = false } = $props();

  // The open checkpoint survives the row being unmounted and mounted again.
  const viewState = timelineViewState();
  const disclosureKey = $derived(`compaction:${item?.id ?? ''}`);

  const summaryText = $derived(compactionSummaryText(item));
  const running = $derived(item?.status === 'running');
</script>

{#if running || !summaryText}
  <div
    class="date-sep compaction-sep"
    class:run-compaction-sep={inRun}
    class:compaction-sep--running={running}
    role={item?.status === 'failed' ? 'alert' : running ? 'status' : undefined}
    aria-busy={running || undefined}
  >
    <span use:tooltip={() => compactionSeparatorDetails(item)}
      >{compactionSeparatorLabel(item)}</span
    >
  </div>
{:else}
  <details
    class="compaction-disclosure"
    class:compaction-disclosure--in-run={inRun}
    open={viewState.isOpen(disclosureKey)}
    {@attach onDisclosureChange((open) =>
      viewState.setOpen(disclosureKey, open),
    )}
  >
    <summary class="date-sep compaction-sep" class:run-compaction-sep={inRun}>
      <span
        class="compaction-sep__trigger"
        use:tooltip={() => compactionSeparatorDetails(item)}
      >
        <span>{compactionSeparatorLabel(item)}</span>
        <svg
          class="compaction-sep__chevron"
          viewBox="0 0 16 16"
          width="10"
          height="10"
          aria-hidden="true"
        >
          <path d="M4 6l4 4 4-4" />
        </svg>
      </span>
    </summary>
    <div class="compaction-detail">
      <div class="compaction-detail__header">
        <span>{t('chat.compactionContext')}</span>
        <CopyButton
          text={summaryText}
          class="chat-copy-action compaction-copy"
          label={t('chat.copyCompaction')}
          copiedLabel={t('chat.compactionCopied')}
        />
      </div>
      <pre class="compaction-detail__text">{summaryText}</pre>
    </div>
  </details>
{/if}
