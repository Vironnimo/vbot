<script>
  import { t } from '$lib/i18n.js';
  import { tooltip } from '$lib/tooltip.js';

  let { file, label, card } = $props();
  const image = $derived(file.kind === 'image');
  const reason = $derived(
    image
      ? t('chat.image.unavailable')
      : file.error === 'too_large'
        ? t('chat.fileLink.tooLarge')
        : t('chat.fileLink.unavailable'),
  );
</script>

{#if image && card}
  <span
    class="image-unavailable"
    role="img"
    aria-label={label + ' · ' + reason}
  >
    <svg width="32" height="24" viewBox="0 0 32 24" aria-hidden="true">
      <rect x="1" y="1" width="30" height="22" rx="2" />
      <circle cx="10" cy="8" r="2" />
      <path d="m3 20 8-8 6 6 4-4 8 6M3 2l26 20" />
    </svg>
    <span><bdi>{label}</bdi><span class="reason">{reason}</span></span>
  </span>
{:else}
  <span
    class="file-unavailable"
    role="link"
    aria-disabled="true"
    aria-label={label + ' · ' + reason}
    tabindex="0"
    use:tooltip={reason}
    ><bdi>{label}</bdi><svg
      width="14"
      height="14"
      viewBox="0 0 24 24"
      aria-hidden="true"
    >
      <path
        d="M10 6V3M6 10H3M5 5l2 2m7 11v3m4-7h3m-2 5-2-2M14 5l1-1a4 4 0 0 1 6 6l-3 3M10 19l-1 1a4 4 0 0 1-6-6l3-3"
      />
    </svg></span
  >
{/if}

<style>
  .image-unavailable {
    display: inline-flex;
    vertical-align: middle;
    flex-direction: row;
    justify-content: flex-start;
    width: fit-content;
    max-width: 100%;
    margin: 0.35em 0;
    padding: 10px 14px;
    gap: 12px;
    text-align: start;
    background: var(--surface);
    border: 1px dashed var(--border);
    border-radius: var(--r-md);
  }
  .image-unavailable svg {
    flex: none;
  }
  bdi {
    color: var(--text-body);
    overflow-wrap: anywhere;
  }
  .reason {
    display: block;
    font-size: var(--fs-body-sm);
  }
  .file-unavailable {
    cursor: help;
    border-radius: var(--r-sm);
  }
  .file-unavailable bdi {
    text-decoration: underline dotted var(--text-med);
    text-underline-offset: 0.18em;
  }
  .file-unavailable svg {
    display: inline;
    margin-left: 0.22em;
    vertical-align: -0.1em;
    fill: none;
    stroke: var(--text-med);
    stroke-width: 2;
    stroke-linecap: round;
  }
</style>
