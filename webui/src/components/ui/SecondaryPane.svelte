<script>
  // A view's Secondary pane (`.secondary-pane` in `styles/app/view-surfaces.css`)
  // with its resize separator. `paneKey` names the stored width, so each view
  // remembers its own; `storage` replaces the browser's `localStorage`, as an
  // Extension page passes `client.paneWidthStorage`. Narrow layouts that stack
  // or hide the pane keep their own width and hide the separator.
  import { onMount } from 'svelte';
  import { createPaneWidth } from '../../lib/paneWidth.svelte.js';
  import { t } from '../../lib/i18n.js';
  import PaneResizeHandle from './PaneResizeHandle.svelte';

  let {
    paneKey,
    storage = undefined,
    tag = 'aside',
    class: className = '',
    children,
    ...rest
  } = $props();

  // svelte-ignore state_referenced_locally
  const width = createPaneWidth({
    key: `vbot.secondaryPane.${paneKey}`,
    ...(storage ? { storage } : {}),
  });
  let element = $state(null);
  let resizing = $state(false);

  onMount(() => width.follow());
</script>

<svelte:element
  this={tag}
  bind:this={element}
  class={['secondary-pane', className]}
  class:secondary-pane--resizing={resizing}
  style:--secondary-pane-width={`${width.value}px`}
  {...rest}
>
  {@render children?.()}
</svelte:element>
<PaneResizeHandle
  {width}
  pane={element}
  label={t('common.resizeSidebar')}
  bind:resizing
  class="secondary-pane__resize"
/>
