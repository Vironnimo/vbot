<script>
  // Shared checkbox for selecting members of a list. It renders a
  // `role="checkbox"` button so a label passed as children makes the whole
  // row the click target, and supports the mixed state of a group checkbox.
  // Choosing a mixed checkbox selects it. Immediate on/off settings use
  // Toggle instead. A selected box is neutral, not accent (webui/design.md ->
  // Configuration page design requirement). `variant="chip"` draws a member
  // of a short target set as a pill: a check while selected, a plus while
  // not. `locked` marks a fixed grant: it is disabled, and a selected one
  // shows a lock in place of the check.

  const noop = () => {};

  let {
    checked = false,
    indeterminate = false,
    onChange = noop,
    disabled = false,
    locked = false,
    variant = 'box',
    ariaLabel = '',
    class: className = '',
    children,
    ...rest
  } = $props();

  let chip = $derived(variant === 'chip');
  let checkboxClass = $derived(
    [
      'checkbox',
      children && 'checkbox--labelled',
      chip && 'checkbox--chip',
      locked && 'checkbox--locked',
      className,
    ]
      .filter(Boolean)
      .join(' '),
  );
</script>

<button
  {...rest}
  type="button"
  class={checkboxClass}
  role="checkbox"
  aria-checked={indeterminate ? 'mixed' : checked}
  aria-label={ariaLabel || undefined}
  disabled={disabled || locked}
  onclick={(event) => {
    event.currentTarget.dispatchEvent(new Event('change', { bubbles: true }));
    onChange(indeterminate ? true : !checked);
  }}
>
  <span class="checkbox__box" aria-hidden="true">
    {#if locked && checked}
      <svg viewBox="0 0 16 16" class="checkbox__lock"
        ><rect x="3.5" y="7" width="9" height="6.5" rx="1.5" /><path
          d="M5.5 7V5a2.5 2.5 0 0 1 5 0v2"
        /></svg
      >
    {:else if indeterminate}
      <svg viewBox="0 0 16 16"><path d="M4 8h8" /></svg>
    {:else if checked}
      <svg viewBox="0 0 16 16"><path d="m3.5 8.5 3 3 6-7" /></svg>
    {:else if chip}
      <svg viewBox="0 0 16 16"><path d="M8 3.5v9M3.5 8h9" /></svg>
    {/if}
  </span>
  {#if children}
    <span class="checkbox__label">{@render children()}</span>
  {/if}
</button>
