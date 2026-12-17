<script>
  // The separator on a sidebar's right edge, placed right after the pane:
  // dragging follows the pointer, the arrow keys step (Shift for larger
  // steps), Home and End jump to the bounds, and Enter or a double-click
  // resets. `width` is a `createPaneWidth` controller; the pane's left edge
  // anchors the drag. Its hint follows the pointer along the full-height edge
  // (beside it on keyboard focus).
  import { t } from '../../lib/i18n.js';
  import { tooltip } from '../../lib/tooltip.js';

  let {
    width,
    pane,
    label,
    resizing = $bindable(false),
    class: className = '',
  } = $props();

  const resizeTo = (event) => {
    if (resizing && pane) {
      width.set(event.clientX - pane.getBoundingClientRect().left);
    }
  };

  const startResize = (event) => {
    if (event.button !== 0) {
      return;
    }
    event.preventDefault();
    event.currentTarget.focus();
    event.currentTarget.setPointerCapture?.(event.pointerId);
    resizing = true;
  };

  const stopResize = () => {
    if (resizing) {
      resizing = false;
      width.save();
    }
  };

  const resizeWithKeyboard = (event) => {
    if (event.altKey) return;
    const step = event.shiftKey ? 40 : 8;
    const next = {
      ArrowLeft: width.value - step,
      ArrowRight: width.value + step,
      Home: width.bounds.min,
      End: width.bounds.max,
      Enter: width.bounds.default,
    }[event.key];
    if (next === undefined) {
      return;
    }
    event.preventDefault();
    width.set(next);
    width.save();
  };
</script>

<!-- svelte-ignore a11y_no_noninteractive_tabindex -->
<!-- svelte-ignore a11y_no_noninteractive_element_interactions -->
<div
  class={['pane-resize', className]}
  class:pane-resize--active={resizing}
  role="separator"
  tabindex="0"
  aria-label={label}
  aria-orientation="vertical"
  aria-valuemin={width.bounds.min}
  aria-valuemax={width.bounds.max}
  aria-valuenow={width.value}
  use:tooltip={{ text: t('common.resizeHint'), placement: 'pointer' }}
  onpointerdown={startResize}
  onpointermove={resizeTo}
  onpointerup={stopResize}
  onpointercancel={stopResize}
  onlostpointercapture={stopResize}
  onkeydown={resizeWithKeyboard}
  ondblclick={() => width.reset()}
>
  <span></span>
</div>
