import { getContext, setContext } from 'svelte';
import { InterruptedSettingsSave } from './settingsSave.js';

const AUTOSAVE_CONTEXT = Symbol('vbot-autosave');
const MAX_STABLE_SAVE_PASSES = 10;

export const DEFAULT_AUTOSAVE_DEBOUNCE_MS = 800;
// How long a navigation waits for a running save before it offers to leave
// while the save finishes in the background.
export const AUTOSAVE_STILL_SAVING_MS = 12_000;

const composingInputs = new WeakSet();

// Shared controls report composition without making draft values global.
export function autosaveInput(node) {
  const start = () => composingInputs.add(node);
  const end = () => composingInputs.delete(node);
  node.addEventListener('compositionstart', start);
  node.addEventListener('compositionend', end);
  return {
    destroy() {
      end();
      node.removeEventListener('compositionstart', start);
      node.removeEventListener('compositionend', end);
    },
  };
}

/** The common input-aware timer, also used by collection editors. */
export function scheduleAutosave(run, delay = DEFAULT_AUTOSAVE_DEBOUNCE_MS) {
  const input = typeof document === 'undefined' ? null : document.activeElement;
  let timer = null;
  let cancelled = false;
  const cancel = () => {
    cancelled = true;
    clearTimeout(timer);
    input?.removeEventListener('blur', blur);
    input?.removeEventListener('compositionend', resume);
  };
  const finish = () => {
    if (cancelled) return;
    cancel();
    void run();
  };
  const blur = () => {
    if (composingInputs.has(input)) resume();
    else finish();
  };
  const attempt = () => {
    const focused = input && input.ownerDocument.activeElement === input;
    if (
      focused &&
      (input.type === 'number' ||
        input.inputMode === 'decimal' ||
        composingInputs.has(input))
    ) {
      input.addEventListener('blur', blur, { once: true });
      return;
    }
    finish();
  };
  const resume = () => {
    input.removeEventListener('blur', blur);
    clearTimeout(timer);
    timer = setTimeout(attempt, delay);
  };
  // Composition can finish before the first idle timer expires, without a
  // further input event. Start a full idle interval at confirmation.
  input?.addEventListener('compositionend', resume);
  timer = setTimeout(attempt, delay);
  return cancel;
}

function snapshotKey(value) {
  return JSON.stringify(value);
}

export function createAutosaveParticipant({
  cancelPending = () => {},
  getSnapshot,
  hasChanges,
  save,
}) {
  let activeSave = null;
  let activeSnapshot = null;
  let failedSnapshot = null;
  let interrupted = null;
  // The running write a navigation left behind (`release`). It finishes in
  // the background; transitions no longer wait for it unless the draft
  // changed after it started.
  let releasedSave = null;

  const coveredByReleasedSave = () =>
    activeSave !== null &&
    activeSave === releasedSave &&
    snapshotKey(getSnapshot()) === activeSnapshot;

  function runSave(
    reason = 'auto',
    { force = false, registered = () => true } = {},
  ) {
    if (reason !== 'auto') cancelPending();
    if (activeSave) {
      return activeSave.then((succeeded) => {
        if (
          !succeeded &&
          reason === 'auto' &&
          snapshotKey(getSnapshot()) === failedSnapshot
        ) {
          return false;
        }
        if (hasChanges()) {
          return runSave(reason, { force, registered });
        }
        return true;
      });
    }
    if (!interrupted && !force && !hasChanges()) {
      return Promise.resolve(true);
    }

    const savedSnapshot = snapshotKey(getSnapshot());
    if (reason === 'auto' && savedSnapshot === failedSnapshot) {
      return Promise.resolve(false);
    }
    let resolveOperation;
    const operation = new Promise((resolve) => {
      resolveOperation = resolve;
    });
    activeSave = operation;
    activeSnapshot = savedSnapshot;

    const complete = (succeeded) => {
      if (succeeded) {
        failedSnapshot = null;
      } else {
        failedSnapshot = savedSnapshot;
      }
      if (activeSave === operation) {
        activeSave = null;
        activeSnapshot = null;
      }
      if (releasedSave === operation) {
        releasedSave = null;
      }
      resolveOperation(succeeded);
    };

    try {
      const saving = interrupted
        ? interrupted.reconcile().then((changed) => {
            // Even a server-side error on this read leaves the previous
            // write unconfirmed. Clear it only once the baseline is known.
            interrupted = null;
            return changed && registered() ? save(reason) : true;
          })
        : save(reason);
      Promise.resolve(saving).then(
        (result) => complete(result === true),
        (error) => {
          if (error instanceof InterruptedSettingsSave) interrupted = error;
          complete(false);
        },
      );
    } catch {
      complete(false);
    }

    return operation;
  }

  async function flush() {
    cancelPending();

    for (let pass = 0; pass < MAX_STABLE_SAVE_PASSES; pass += 1) {
      if (coveredByReleasedSave()) {
        return true;
      }
      if (activeSave) {
        if (!(await activeSave)) return false;
        // A queued edit may already have started its own save. Join it
        // instead of scheduling a transition retry behind it.
        continue;
      }

      if (!interrupted && !hasChanges()) {
        return true;
      }
      if (!(await runSave('transition'))) {
        return false;
      }
    }

    return false;
  }

  return {
    flush,
    async recover(registered) {
      if (activeSave) await activeSave;
      if (registered() && interrupted)
        return runSave('reconnect', { registered });
    },
    // Reactive when the caller's `hasChanges` reads reactive draft state;
    // in-flight writes are not tracked here (see hasPending).
    hasChanges,
    hasPending: () =>
      (activeSave !== null || interrupted !== null || hasChanges()) &&
      !coveredByReleasedSave(),
    // Stop holding transitions for the write running now; edits made after
    // it started still wait for it, because writes stay serialized.
    release: () => {
      releasedSave = activeSave;
    },
    runSave,
  };
}

/**
 * One autosave participant plus its debounce timer, owned together.
 *
 * The timer is deliberately not reactive state - it only holds a setTimeout
 * handle. `cancelPending` is wired into the participant automatically so a
 * save-flush (or a manual run) always cancels the pending debounce first;
 * components keep only their own reactive trigger:
 *
 *   const editor = createDebouncedAutosave({ getSnapshot, hasChanges, save });
 *   $effect(() => {
 *     if (saveDisabled) return;
 *     editor.scheduleRun();
 *     return editor.cancelPendingTimer;
 *   });
 */
export function createDebouncedAutosave({
  getSnapshot,
  hasChanges,
  save,
  debounceMs = DEFAULT_AUTOSAVE_DEBOUNCE_MS,
}) {
  let timer = null;

  function cancelPendingTimer() {
    if (timer !== null) {
      timer();
      timer = null;
    }
  }

  function scheduleRun() {
    // Read the full draft in the caller's reactive effect: a boolean dirty
    // flag alone stops changing after the first keystroke.
    snapshotKey(getSnapshot());
    cancelPendingTimer();
    timer = scheduleAutosave(() => {
      timer = null;
      void participant.runSave();
    }, debounceMs);
  }

  const participant = createAutosaveParticipant({
    cancelPending: cancelPendingTimer,
    getSnapshot,
    hasChanges,
    save,
  });

  return { cancelPendingTimer, participant, scheduleRun };
}

export function createAutosaveCoordinator(onServerReady) {
  const participants = new Set();

  function register(participant) {
    participants.add(participant);
    const unsubscribe = onServerReady?.(() => {
      void participant.recover?.(() => participants.has(participant));
    });
    return () => {
      unsubscribe?.();
      participants.delete(participant);
    };
  }

  function hasPending() {
    return Array.from(participants).some(
      (participant) => participant.hasPending?.() === true,
    );
  }

  async function flushPending() {
    for (let pass = 0; pass < MAX_STABLE_SAVE_PASSES; pass += 1) {
      const pending = Array.from(participants).filter(
        (participant) => participant.hasPending?.() === true,
      );
      if (pending.length === 0) {
        return true;
      }

      const results = await Promise.all(
        pending.map((participant) =>
          Promise.resolve()
            .then(() => participant.flush())
            .then((result) => result === true)
            .catch(() => false),
        ),
      );
      if (!results.every(Boolean)) {
        return false;
      }
    }

    return false;
  }

  // The user left while saves were still running: they finish in the
  // background, and later transitions wait only for edits made after them.
  function releaseRunningSaves() {
    for (const participant of participants) {
      participant.release?.();
    }
  }

  return {
    flushPending,
    // Draft changes are reactive; in-flight saves in hasPending aren't.
    hasChanges: () =>
      Array.from(participants).some((participant) =>
        participant.hasChanges?.(),
      ),
    hasPending,
    register,
    releaseRunningSaves,
  };
}

export function provideAutosaveContext(context) {
  setContext(AUTOSAVE_CONTEXT, context);
}

export function useAutosaveContext() {
  const context = getContext(AUTOSAVE_CONTEXT);
  if (context) return context;
  const coordinator = createAutosaveCoordinator();
  return {
    register: coordinator.register,
    hasChanges: coordinator.hasChanges,
    requestTransition: (action) => {
      if (!coordinator.hasPending()) return action();
      return coordinator
        .flushPending()
        .then((saved) => (saved ? action() : false));
    },
  };
}
