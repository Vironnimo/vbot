<script>
  import { t } from '$lib/i18n.js';
  import { imagePreviewUrl } from '$lib/mediaUrls.js';
  import { floatingHoverCard } from '$lib/tooltip.js';

  let { src, touch = true, allowOriginalFallback = true } = $props();
  let open = $state(false);
  let failedSrc = $state(null);
  let previewSrc = $derived(
    imagePreviewUrl(src, 640, { allowOriginalFallback }),
  );
</script>

<span
  class="floating-card attachment-hover-preview"
  aria-hidden="true"
  use:floatingHoverCard={{
    accessible: false,
    touch,
    onOpenChange: (value) => {
      open = value;
      if (!value) failedSrc = null;
    },
  }}
>
  {#if open}
    {#if failedSrc === previewSrc}
      <span>{t('chat.image.previewUnavailable')}</span>
    {:else}
      <img
        class="attachment-hover-image"
        src={previewSrc}
        alt=""
        onerror={(event) => {
          failedSrc = event.currentTarget.getAttribute('src');
        }}
      />
    {/if}
  {/if}
</span>
