import { onDestroy, untrack } from 'svelte';

// Both pickers share a panel lifetime. A catalog may defer updates until
// every open picker has closed, including one removed with its dialog.
export function createDropdownPanel({
  root,
  disabled,
  element,
  reposition,
  keydown,
  reset,
  onOpenChange,
  onValueChange,
}) {
  let isOpen = $state(false);

  function open() {
    if (isOpen) return;
    isOpen = true;
    onOpenChange(true);
  }

  function close() {
    if (!isOpen) return;
    isOpen = false;
    reset();
    onOpenChange(false);
  }

  function selectOption(option) {
    if (option.disabled) {
      return;
    }

    onValueChange(option.value, option);
    close();
  }

  function outsidePress({ target }) {
    // The panel is portaled out of its root, so check both.
    if (!root()?.contains(target) && !element()?.contains(target)) close();
  }

  function outsideScroll({ target }) {
    if (target instanceof Node && element()?.contains(target)) return;
    close();
  }

  $effect(() => {
    if (!isOpen) return;
    if (disabled()) {
      untrack(close);
      return;
    }

    document.addEventListener('mousedown', outsidePress);
    document.addEventListener('keydown', keydown);
    window.addEventListener('resize', reposition);
    window.addEventListener('scroll', outsideScroll, true);

    return () => {
      document.removeEventListener('mousedown', outsidePress);
      document.removeEventListener('keydown', keydown);
      window.removeEventListener('resize', reposition);
      window.removeEventListener('scroll', outsideScroll, true);
    };
  });

  onDestroy(close);

  return {
    get isOpen() {
      return isOpen;
    },
    selectOption,
    open,
    close,
  };
}
