import { onDestroy, untrack } from 'svelte';
import {
  startTelegramSetup,
  getTelegramSetup,
  advanceTelegramSetup,
} from '$lib/api.js';
import { t } from '$lib/i18n.js';
import { createViewVisibility } from '$lib/viewVisibility.svelte.js';

const isWaiting = (phase) => phase === 'pair' || phase === 'managed';
const isTerminal = (phase) =>
  ['done', 'cancelled', 'expired', 'failed'].includes(phase);

// Server-owned setup, shared by a new Settings draft and a resumed request in Chat.
// Only the operator's status read can supply a private link. Never poll a
// confirmation out from under the person reviewing it.
export function createTelegramSetup({
  setupId,
  mode,
  channelId,
  getRefreshToken,
  onClose,
  onDone,
}) {
  const visibility = createViewVisibility();
  let snapshot = $state.raw(null);
  let busy = $state(false);
  let error = $state('');
  let cancelFailed = false;
  let disposed = false;
  let revision = 0;
  let timer;

  function stopReading() {
    revision++;
    clearTimeout(timer);
  }

  function publish(next) {
    snapshot = next;
    error = '';
    if (next.phase === 'cancelled') onClose();
  }

  async function refresh(explicit = false) {
    if (disposed || !visibility.visible || busy) return;
    const id = snapshot?.setup_id || setupId;
    if (!id) {
      await mutate(() =>
        startTelegramSetup({ mode, ...(channelId ? { id: channelId } : {}) }),
      );
      return;
    }
    stopReading();
    const request = revision;
    try {
      const current = await getTelegramSetup({ setup_id: id });
      if (disposed || revision !== request) return;
      if (
        !explicit &&
        snapshot?.confirmation &&
        !isTerminal(current.phase) &&
        current.confirmation !== snapshot.confirmation
      ) {
        error = t('telegram.setup.changed');
        return;
      }
      publish(current);
    } catch (failure) {
      if (!disposed && revision === request)
        error = failure.message || t('telegram.setup.error');
    } finally {
      if (
        !disposed &&
        revision === request &&
        !error &&
        isWaiting(snapshot?.phase)
      ) {
        timer = setTimeout(refresh, 2000);
      }
    }
  }

  async function mutate(operation, secret = '') {
    if (busy || disposed) return;
    stopReading();
    busy = true;
    error = '';
    cancelFailed = false;
    try {
      const current = await operation();
      if (!disposed) publish(current);
    } catch (failure) {
      if (!disposed) {
        const message = failure.message || t('telegram.setup.error');
        error =
          secret && message.includes(secret)
            ? t('telegram.setup.error')
            : message;
      }
    } finally {
      busy = false;
      if (!disposed && !error && isWaiting(snapshot?.phase)) {
        if (snapshot.link) timer = setTimeout(refresh, 2000);
        else void refresh();
      }
    }
  }

  function step(action, fields = {}) {
    const id = snapshot?.setup_id || setupId;
    if (!id) return;
    return mutate(
      () =>
        advanceTelegramSetup({
          setup_id: id,
          action,
          ...fields,
        }),
      fields.token,
    );
  }

  async function close(cancel = false) {
    if (busy) return;
    if (snapshot?.phase === 'done') return onDone(snapshot);
    if (
      (!snapshot && !setupId) ||
      isTerminal(snapshot?.phase) ||
      (!cancel && (setupId || cancelFailed))
    ) {
      return onClose();
    }
    await step('cancel');
    if (!disposed && error) {
      // Leave the user an exit even if the request disappeared while offline.
      cancelFailed = true;
      error = t('telegram.setup.cancelError');
    }
  }

  // Token entry and review do not poll. Reconcile once at expiry, allowing
  // the server's deadline to pass before checking its authoritative state.
  $effect(() => {
    if (
      !visibility.visible ||
      !snapshot ||
      isWaiting(snapshot.phase) ||
      isTerminal(snapshot.phase)
    )
      return;
    const delay = Date.parse(snapshot.expires_at) - Date.now() + 500;
    if (!(delay > 0 && delay < 2 ** 31)) return;
    const expiry = setTimeout(refresh, delay);
    return () => clearTimeout(expiry);
  });

  $effect(() => {
    const visible = visibility.visible;
    getRefreshToken();
    untrack(() => {
      stopReading();
      if (visible && !isTerminal(snapshot?.phase)) void refresh();
    });
  });
  onDestroy(() => {
    disposed = true;
    stopReading();
  });

  return {
    get snapshot() {
      return snapshot;
    },
    get busy() {
      return busy;
    },
    get error() {
      return error;
    },
    get waiting() {
      return isWaiting(snapshot?.phase);
    },
    get terminal() {
      return isTerminal(snapshot?.phase);
    },
    retry: () => refresh(true),
    step,
    close,
  };
}
