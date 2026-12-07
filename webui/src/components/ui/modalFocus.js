// Shared lifetime for modal surfaces, including image previews. One stack
// owns keyboard focus so a lightbox opened over a form isolates that form too.
import { isImeComposing } from '$lib/keyboard.js';

const openModals = [];
const isolatedElements = new Set();
const FOCUSABLE_SELECTOR = [
  'a[href]',
  'button:not([disabled])',
  'input:not([disabled]):not([type="hidden"])',
  'select:not([disabled])',
  'textarea:not([disabled])',
  '[tabindex]:not([tabindex="-1"])',
].join(',');

const modalListeners = new Set();
// Dialogs this document shows without a modal of its own, such as an
// Extension page's dialog inside its frame.
let heldDialogs = 0;

export const hasOpenModal = () => openModals.length > 0;

// Whether the user has any dialog open, also one inside an Extension page.
export const hasOpenDialog = () => openModals.length > 0 || heldDialogs > 0;

// Calls `listener` whenever a dialog opens or closes; returns the
// unsubscribe. A surface that must not interrupt the user's open dialog
// waits with it.
export function subscribeOpenDialogs(listener) {
  modalListeners.add(listener);
  return () => modalListeners.delete(listener);
}

// Counts a dialog shown elsewhere (an embedded page's) as open until the
// returned release runs.
export function holdOpenDialog() {
  heldDialogs += 1;
  notifyModalListeners();
  let released = false;
  return () => {
    if (released) return;
    released = true;
    heldDialogs -= 1;
    notifyModalListeners();
  };
}

function notifyModalListeners() {
  for (const listener of [...modalListeners]) listener();
}

function syncModalIsolation() {
  const next = new Set();
  let branch = openModals.at(-1)?.overlay;
  while (branch?.parentElement) {
    for (const sibling of branch.parentElement.children) {
      if (sibling !== branch) next.add(sibling);
    }
    branch = branch.parentElement;
  }
  for (const element of isolatedElements) {
    if (next.has(element)) continue;
    element.inert = false;
    isolatedElements.delete(element);
  }
  for (const element of next) {
    if (element.inert) continue;
    element.inert = true;
    isolatedElements.add(element);
  }
}

export function activateModalFocus({
  dialog,
  overlay = dialog,
  initialFocus = dialog,
  onClose,
  navigation,
}) {
  const entry = { overlay, initialFocus, previous: document.activeElement };
  openModals.push(entry);
  syncModalIsolation();
  notifyModalListeners();
  const releaseLayer = navigation?.registerLayer({ close: onClose });
  function handleKeydown(event) {
    if (openModals.at(-1) !== entry) return;
    if (isImeComposing(event)) {
      // Keep native IME cancellation, but do not let the same Escape close
      // a background layer through the app shell's window handler.
      if (event.key === 'Escape') event.stopPropagation();
      return;
    }

    if (event.key === 'Escape') {
      // A nested picker consumes Escape when dismissing its own popup.
      if (!event.defaultPrevented) {
        event.preventDefault();
        onClose();
      }
      return;
    }

    if (event.key !== 'Tab' || !dialog) {
      return;
    }

    const focusableElements = Array.from(
      dialog.querySelectorAll(FOCUSABLE_SELECTOR),
    );
    if (focusableElements.length === 0) {
      event.preventDefault();
      dialog.focus();
      return;
    }

    const firstElement = focusableElements[0];
    const lastElement = focusableElements.at(-1);
    const activeElement = document.activeElement;
    if (
      event.shiftKey &&
      (activeElement === dialog ||
        activeElement === firstElement ||
        !dialog.contains(activeElement))
    ) {
      event.preventDefault();
      lastElement.focus();
    } else if (
      !event.shiftKey &&
      (activeElement === dialog ||
        activeElement === lastElement ||
        !dialog.contains(activeElement))
    ) {
      event.preventDefault();
      firstElement.focus();
    }
  }

  document.addEventListener('keydown', handleKeydown);
  initialFocus?.focus();
  return () => {
    document.removeEventListener('keydown', handleKeydown);
    const index = openModals.indexOf(entry);
    if (index < 0) return;
    const above = openModals[index + 1];
    if (above?.previous && overlay?.contains(above.previous))
      above.previous = entry.previous;
    openModals.splice(index, 1);
    releaseLayer?.();
    syncModalIsolation();
    notifyModalListeners();
    if (above) return;
    const previous = entry.previous?.isConnected
      ? entry.previous
      : openModals.at(-1)?.initialFocus;
    previous?.focus?.();
  };
}
