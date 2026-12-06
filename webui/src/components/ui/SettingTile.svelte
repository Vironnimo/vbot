<script>
  // Shared setting tile for one on/off setting on a configuration page
  // (webui/design.md -> Configuration page design requirement): the label
  // with an optional "?", one line saying what the current state means, and
  // the control at the end. With `onChange` the control is the shared Toggle;
  // a `control` snippet replaces it (an Edit button). `children` replace the
  // summary text when it holds a link or other markup. Related tiles share a
  // `.cfg-tiles` grid (styles/settings/cards.css).
  import InfoHint from './InfoHint.svelte';
  import Toggle from './Toggle.svelte';

  let {
    label = '',
    help = '',
    summary = '',
    checked = false,
    onChange = null,
    disabled = false,
    toggleClass = '',
    ariaLabel = '',
    control,
    children,
    class: className = '',
    ...rest
  } = $props();
</script>

<div {...rest} class={['setting-tile', className].filter(Boolean).join(' ')}>
  <div class="setting-tile__text">
    <div class="setting-tile__label">
      <span>{label}</span>
      {#if help}<InfoHint text={help} />{/if}
    </div>
    {#if children}
      <div class="setting-tile__summary">{@render children()}</div>
    {:else if summary}
      <div class="setting-tile__summary">{summary}</div>
    {/if}
  </div>
  {#if control}
    {@render control()}
  {:else if onChange}
    <Toggle
      class={toggleClass}
      {checked}
      {disabled}
      ariaLabel={ariaLabel || label}
      {onChange}
    />
  {/if}
</div>
