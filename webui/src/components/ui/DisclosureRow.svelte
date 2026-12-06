<script>
  // A settings-group row that opens a block below it: the label with its
  // "?", a summary while closed (a count, a state) and a trailing chevron
  // button. A click on the row text toggles too; controls inside keep their
  // own clicks and selecting text does not toggle. The block stays mounted
  // while hidden, so its fields keep their drafts and stay searchable.
  // `attached` joins the block to the row (one item); otherwise it is the
  // group's next item with its own hairline (lists of rows).
  import Button from './Button.svelte';
  import InfoHint from './InfoHint.svelte';

  let {
    label,
    labelFor = undefined,
    help = '',
    summary = '',
    toggleLabel = '',
    open = $bindable(false),
    attached = true,
    blockId = undefined,
    blockClass = '',
    class: className = '',
    children,
  } = $props();

  const uid = $props.id();
  let bodyId = $derived(blockId ?? `${uid}-block`);

  function handleRowClick(event) {
    if (
      event.target.closest('button, a, input, select, textarea') ||
      window.getSelection()?.toString()
    )
      return;
    open = !open;
  }
</script>

<!-- svelte-ignore a11y_click_events_have_key_events, a11y_no_static_element_interactions (pointer shortcut for the row; the chevron button is the keyboard control) -->
<div
  class={['s-row s-row--compact s-entity__head--toggle', className]}
  onclick={handleRowClick}
>
  <div class="s-row-info">
    <div class="s-row-label">
      {#if labelFor}
        <label for={labelFor}>{label}</label>
      {:else}
        {label}
      {/if}
      {#if help}
        <InfoHint text={help} />
      {/if}
    </div>
    {#if !open && summary}
      <div class="s-row-desc">{summary}</div>
    {/if}
  </div>
  <div class="s-row-control">
    <Button
      variant="tertiary"
      icon
      class="s-disclosure-btn"
      aria-controls={bodyId}
      aria-expanded={open}
      ariaLabel={toggleLabel || label}
      onClick={() => (open = !open)}
    >
      <span
        class="disclosure-chevron"
        class:disclosure-chevron--open={open}
        aria-hidden="true"
      ></span>
    </Button>
  </div>
</div>
<div
  class={['s-group__block', attached && 's-group__block--attached', blockClass]}
  id={bodyId}
  hidden={!open}
>
  {@render children?.()}
</div>
