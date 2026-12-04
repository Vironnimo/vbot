<script>
  import { attachmentPreviewUrl } from '$lib/mediaUrls.js';
  import { floatingHoverCard } from '$lib/tooltip.js';

  let { src, touch = true } = $props();
  let open = $state(false);
</script>

<span
  class="floating-card attachment-hover-preview"
  aria-hidden="true"
  use:floatingHoverCard={{
    accessible: false,
    touch,
    onOpenChange: (value) => {
      open = value;
    },
  }}
>
  {#if open}
    <img
      class="attachment-hover-image"
      src={attachmentPreviewUrl(src, 640)}
      alt=""
    />
  {/if}
</span>
