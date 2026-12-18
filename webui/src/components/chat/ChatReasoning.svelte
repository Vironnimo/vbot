<script>
  import { t } from '$lib/i18n.js';
  import {
    reasoningMarkdownSource,
    reasoningSections,
  } from '$lib/markdown/reasoning.js';
  import CopyButton from '../ui/CopyButton.svelte';
  import CollapseRail from './CollapseRail.svelte';
  import MarkdownContent from './MarkdownContent.svelte';
  import { onDisclosureChange } from './timelineViewState.svelte.js';

  let {
    source = '',
    sections = null,
    working = false,
    open = false,
    durationLabel = '',
    onOpenChange = () => {},
  } = $props();
  const durationId = $props.id();
  const parts = $derived(reasoningSections(source, sections));
  const label = $derived(
    working ? t('chat.reasoning.active') : t('chat.reasoning.done'),
  );
</script>

<details
  class="reasoning-block"
  {open}
  {@attach onDisclosureChange(onOpenChange)}
>
  <summary
    class="reasoning-header"
    aria-label={label}
    aria-describedby={durationLabel ? durationId : undefined}
  >
    <span class="reasoning-spacer" aria-hidden="true"></span>
    <span class="reasoning-label">{label}</span>
    {#if durationLabel}
      <span id={durationId} class="reasoning-duration">{durationLabel}</span>
    {/if}
    {#if working}<span class="streaming-caret" aria-hidden="true"></span>{/if}
    <svg
      class="r-chevron"
      viewBox="0 0 16 16"
      width="10"
      height="10"
      aria-hidden="true"
    >
      <path d="m4 6 4 4 4-4" />
    </svg>
  </summary>
  {#if open}
    <div class="reasoning-body collapse-host">
      <CollapseRail />
      <div class="reasoning-body__actions">
        <CopyButton
          text={() => parts.map(reasoningMarkdownSource).join('\n\n')}
          class="chat-copy-action reasoning-copy"
          label={t('chat.copyReasoning')}
          copiedLabel={t('chat.reasoningCopied')}
        />
      </div>
      {#each parts as part, index (index)}
        <MarkdownContent
          source={part}
          streaming={working && index === parts.length - 1}
          reasoning
          class="reasoning-markdown"
        />
      {/each}
    </div>
  {/if}
</details>

<style>
  .reasoning-header:focus-visible {
    outline: 2px solid var(--accent);
    outline-offset: 3px;
    border-radius: 3px;
  }
</style>
