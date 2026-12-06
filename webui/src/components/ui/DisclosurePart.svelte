<script>
  // A closed part of a settings section (`.s-part`, sections.css): a
  // heading-level toggle with the part's title, its "?" and a count, then a
  // body that stays mounted while hidden, so its editors keep their state.
  // For long lists (Tools, Skills, sources) that would otherwise fill the page.
  import InfoHint from './InfoHint.svelte';

  let {
    title,
    titleId = undefined,
    help = '',
    meta = '',
    open = $bindable(false),
    class: className = '',
    children,
  } = $props();

  const uid = $props.id();
</script>

<div class={['s-part', className]}>
  <div class="s-part__head">
    <h4 class="s-part__title" id={titleId}>
      <button
        type="button"
        class="s-part__toggle"
        aria-expanded={open}
        aria-controls={`${uid}-body`}
        onclick={() => (open = !open)}
      >
        <span
          class="disclosure-chevron"
          class:disclosure-chevron--open={open}
          aria-hidden="true"
        ></span>
        {title}
      </button>
    </h4>
    {#if help}
      <InfoHint text={help} />
    {/if}
    {#if meta}
      <span class="s-part__meta">{meta}</span>
    {/if}
  </div>
  <div class="s-part__body" id={`${uid}-body`} hidden={!open}>
    {@render children?.()}
  </div>
</div>
