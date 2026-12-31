<script>
  // Shared segmented control for one choice among a few exclusive options
  // that fit on one line (webui/design.md -> Configuration page design
  // requirement). It is a radio group: one Tab stop on the chosen option,
  // arrow keys, Home and End move and choose at once, disabled options are
  // skipped. Each option is `{ value, label, tooltip?, disabled?, allowReselect? }`; values
  // may be '' (an inherited "Default"). `fill` stretches the control to its
  // container with equal, centered segments; `size="sm"` is the compact form
  // for meta lines and toolbars. The caller owns the value and saves it.
  import { tooltip as tooltipAction } from '$lib/tooltip.js';

  const noop = () => {};

  let {
    value = '',
    options = [],
    onChange = noop,
    ariaLabel = '',
    ariaLabelledby = undefined,
    id = undefined,
    size = 'md',
    fill = false,
    disabled = false,
    class: className = '',
  } = $props();

  let root = $state();

  let enabledOptions = $derived(
    options.filter((option) => !option.disabled && !disabled),
  );
  // The Tab stop: the chosen option, else the first one that can be chosen.
  let focusValue = $derived(
    enabledOptions.some((option) => option.value === value)
      ? value
      : enabledOptions[0]?.value,
  );

  function choose(option) {
    if (disabled || option.disabled) return;
    if (option.value === value && !option.allowReselect) return;
    onChange(option.value);
  }

  function onKeydown(event) {
    if (event.altKey) return;
    const keys = ['ArrowRight', 'ArrowDown', 'ArrowLeft', 'ArrowUp'];
    if (![...keys, 'Home', 'End'].includes(event.key)) return;
    if (enabledOptions.length === 0) return;
    event.preventDefault();
    const current = enabledOptions.findIndex(
      (option) => option.value === focusValue,
    );
    const last = enabledOptions.length - 1;
    const next =
      event.key === 'Home'
        ? 0
        : event.key === 'End'
          ? last
          : event.key === 'ArrowRight' || event.key === 'ArrowDown'
            ? current >= last
              ? 0
              : current + 1
            : current <= 0
              ? last
              : current - 1;
    const option = enabledOptions[next];
    choose(option);
    const index = options.indexOf(option);
    root?.querySelectorAll('[role="radio"]')[index]?.focus();
  }
</script>

<!-- svelte-ignore a11y_interactive_supports_focus (The options are the Tab stops.) -->
<div
  bind:this={root}
  {id}
  class={[
    'segmented',
    `segmented--${size}`,
    fill && 'segmented--fill',
    className,
  ]
    .filter(Boolean)
    .join(' ')}
  role="radiogroup"
  aria-label={ariaLabel || undefined}
  aria-labelledby={ariaLabelledby}
  aria-disabled={disabled || undefined}
  onkeydown={onKeydown}
>
  {#each options as option (option.value)}
    <button
      type="button"
      class="segmented__option"
      role="radio"
      aria-checked={option.value === value}
      tabindex={option.value === focusValue ? 0 : -1}
      disabled={disabled || option.disabled}
      data-value={option.value}
      use:tooltipAction={option.tooltip || ''}
      onclick={() => choose(option)}>{option.label}</button
    >
  {/each}
</div>
