import { createToastState, dismissToast, addToast } from '$lib/toastState.js';
import { SvelteMap } from 'svelte/reactivity';
import { identityAgentRename } from '$lib/agentAddress.js';
import { CONNECTION_STATUS_DISCONNECTED } from '$lib/connectionState.js';
import {
  desktopErrorCode,
  disabledDesktopCapabilities,
  getDesktopCapabilities,
  getDesktopDictation,
  getDesktopUpdate,
  getVoiceStatus,
  isDesktopAccessor,
  isDesktopDeclined,
  onDesktopDictationRecording,
  onDesktopUpdate,
  onDesktopVoicePush,
  renameDesktopQuickChatAgent,
  restartDesktop,
  setDesktopPageRecording,
  stopVoiceRecording,
  supportsDesktopVoice,
  waitForDesktopBridge,
} from '$lib/desktopBridge.js';
import { t } from '$lib/i18n.js';
import {
  claimMicrophone,
  microphoneInUse,
  onMicrophoneUse,
} from '$lib/microphoneUse.js';
import { onMount } from 'svelte';
import {
  bridgeErrorMessage,
  commandFailureMessage,
  errorMessage,
} from '../components/voice/voiceLabels.js';
import { createDesktopZoom } from './desktopZoom.svelte.js';

const TOAST_AUTO_DISMISS_MS = 3200;
const DESKTOP_BRIDGE_PROBE_TIMEOUT_MS = 1000;
const DESKTOP_CAPABILITY_RETRY_MS = 1000;
const VOICE_STATUS_RETRY_MS = 1000;
const UPDATE_STATE_RETRY_MS = 1000;

/**
 * While a Desktop dictation records, the microphone counts as in use for this
 * page, so a running Live voice call holds instead of hearing the dictation.
 * Holds at most one claim and seeds it once the Desktop bridge is ready.
 */
function followDesktopDictation() {
  let release = null;
  let pushed = false;
  let stopped = false;
  function applyRecording(recording) {
    if (recording) {
      release ??= claimMicrophone({ fromPage: false });
    } else {
      release?.();
      release = null;
    }
  }
  const stopPushes = onDesktopDictationRecording(({ recording }) => {
    pushed = true;
    applyRecording(recording);
  });
  return {
    async refresh() {
      if (pushed || stopped) return;
      const status = await getDesktopDictation();
      if (!pushed && !stopped) applyRecording(status.state === 'recording');
    },
    stop() {
      stopped = true;
      stopPushes();
      applyRecording(false);
    },
  };
}

/**
 * While this page records (the Chat microphone, Terminal dictation), the
 * Desktop lowers other apps. Bridge calls run on their own threads, so each
 * report waits for acknowledgement of the previous one, which is independent
 * of any native consent dialog. Returns the stop function, which reports the
 * end of a running recording.
 */
function followPageRecordings() {
  let reported = false;
  let reports = Promise.resolve();
  function report(recording) {
    if (recording === reported) return;
    reported = recording;
    reports = reports
      .then(() => setDesktopPageRecording(recording))
      .catch(() => {});
  }
  const stopListening = onMicrophoneUse(report, { pageOnly: true });
  report(microphoneInUse({ pageOnly: true }));
  return () => {
    stopListening();
    report(false);
  };
}

/**
 * The page's copy of the Desktop Voice status, kept current from pushes.
 *
 * Status snapshots and events share one increasing sequence. A snapshot
 * applies unless something newer was already seen; an event runs once, in
 * order, and only when it happened after the first snapshot (older events
 * belong to before this page). An event that skips a sequence number means
 * pushes were missed: the snapshot is read again; missed events are not
 * replayed. Recording events update `recording` at once, so the indicator and
 * the Live voice hold do not wait for the next status push.
 */
function createDesktopVoiceSync({ onEvent, onFirstStatus }) {
  let status = $state(null);
  // Highest sequence of an applied snapshot or processed event; null before
  // the first snapshot.
  let sequence = null;
  // Sequence of the last processed event.
  let eventSequence = null;
  let stopPushes = null;
  let refreshing = null;
  let refreshAgain = false;
  let retryTimer = null;
  let stopped = true;

  function adopt(snapshot) {
    if (stopped || !snapshot) return false;
    if (sequence !== null && snapshot.sequence < sequence) return false;
    const first = sequence === null;
    if (retryTimer !== null) {
      clearTimeout(retryTimer);
      retryTimer = null;
    }
    sequence = snapshot.sequence;
    if (first) eventSequence = snapshot.sequence;
    status = snapshot;
    if (first) onFirstStatus(snapshot);
    return true;
  }

  function patchRecording(event) {
    if (!status || event.sequence <= status.sequence) return;
    if (event.kind === 'recording_started' && event.command_id) {
      status = {
        ...status,
        recording: {
          command_id: event.command_id,
          model_id: event.model_id,
          agent_id: event.agent_id,
        },
      };
    } else if (
      event.kind === 'recording_ended' &&
      status.recording &&
      (!event.command_id || event.command_id === status.recording.command_id)
    ) {
      status = { ...status, recording: null };
    }
  }

  function handleEvent(event) {
    if (sequence === null || event.sequence <= eventSequence) return;
    const gap = event.sequence > sequence + 1;
    eventSequence = event.sequence;
    sequence = Math.max(sequence, event.sequence);
    patchRecording(event);
    onEvent(event);
    if (gap) void refresh();
  }

  function scheduleRetry() {
    if (stopped || retryTimer !== null) return;
    retryTimer = setTimeout(() => {
      retryTimer = null;
      void refresh();
    }, VOICE_STATUS_RETRY_MS);
  }

  /** Read the snapshot again; resolves the current status afterwards. */
  function refresh() {
    if (stopped) return Promise.resolve(status);
    if (refreshing) {
      refreshAgain = true;
      return refreshing;
    }
    refreshing = (async () => {
      try {
        do {
          refreshAgain = false;
          try {
            if (!adopt(await getVoiceStatus()) && status?.sequence < sequence)
              scheduleRetry();
          } catch {
            if (status === null || status.sequence < sequence) scheduleRetry();
          }
        } while (refreshAgain && !stopped);
      } finally {
        refreshing = null;
      }
      return status;
    })();
    return refreshing;
  }

  function start() {
    if (!stopped) return;
    stopped = false;
    stopPushes = onDesktopVoicePush((push) => {
      if (push.type === 'status') adopt(push.status);
      else handleEvent(push.event);
    });
    void refresh();
  }

  function stop() {
    stopped = true;
    stopPushes?.();
    stopPushes = null;
    if (retryTimer !== null) {
      clearTimeout(retryTimer);
      retryTimer = null;
    }
  }

  return {
    get status() {
      return status;
    },
    adopt,
    refresh,
    start,
    stop,
  };
}

/**
 * The page's copy of the Desktop update state `{pending, restarting, failed}`,
 * null until known. Pushes carry every change; a read still in flight when a
 * push arrives is older and is dropped. The first read is retried until it or
 * a push arrives.
 */
function createDesktopUpdateSync() {
  let update = $state(null);
  let pushes = 0;
  let stopPushes = null;
  let retryTimer = null;
  let stopped = true;

  function scheduleRetry() {
    if (stopped || retryTimer !== null) return;
    retryTimer = setTimeout(() => {
      retryTimer = null;
      void refresh();
    }, UPDATE_STATE_RETRY_MS);
  }

  async function refresh() {
    if (stopped) return;
    const pushesBefore = pushes;
    try {
      const snapshot = await getDesktopUpdate();
      if (!stopped && pushes === pushesBefore) update = snapshot;
    } catch {
      if (update === null) scheduleRetry();
    }
  }

  // An accepted restart shows as in progress until the Desktop's push says
  // otherwise.
  function markRestarting() {
    if (update) update = { ...update, restarting: true, failed: false };
  }

  function start() {
    if (!stopped) return;
    stopped = false;
    stopPushes = onDesktopUpdate((snapshot) => {
      pushes += 1;
      update = snapshot;
    });
    void refresh();
  }

  function stop() {
    stopped = true;
    stopPushes?.();
    stopPushes = null;
    if (retryTimer !== null) {
      clearTimeout(retryTimer);
      retryTimer = null;
    }
  }

  return {
    get update() {
      return update;
    },
    markRestarting,
    refresh,
    start,
    stop,
  };
}

function restartFailureMessage(error) {
  switch (desktopErrorCode(error)) {
    case 'no_update_pending':
      return t('app.desktopRestart.error.noUpdate');
    case 'restart_unavailable':
      return t('app.desktopRestart.error.unavailable');
    default:
      return t('app.desktopRestart.error.generic');
  }
}

export function createAppDesktop(context) {
  let toastState = $state(createToastState());

  let desktopCapabilities = $state(null);
  // Renames arrive even while Settings is closed, possibly before bridge
  // discovery. Keep their order through asynchronous native confirmations.
  let releaseRenames;
  let renames = new Promise((resolve) => {
    releaseRenames = resolve;
  });
  let quickChatRevision = $state(0);
  let cancelled = false;
  function renameAgent(previous, current, replayActiveRuns, roster) {
    if (!isDesktopAccessor()) return;
    const rename = identityAgentRename(
      previous,
      current,
      replayActiveRuns,
      roster,
    );
    renames = renames.then(async () => {
      if (cancelled || !desktopCapabilities?.quickChat) return;
      try {
        const status = await renameDesktopQuickChatAgent(rename);
        if (status && !cancelled) quickChatRevision++;
      } catch (error) {
        if (!cancelled && !isDesktopDeclined(error))
          showToast({
            title: t('app.quickChat.renameFailed'),
            variant: 'warn',
          });
      }
    });
  }
  const zoom = createDesktopZoom({
    onError: () => showToast({ title: t('errors.generic'), variant: 'error' }),
  });

  const toastDismissTimers = new SvelteMap();

  const clearToastDismissTimer = (id) => {
    const timer = toastDismissTimers.get(id);
    if (!timer) {
      return;
    }

    clearTimeout(timer);
    toastDismissTimers.delete(id);
  };

  const clearToastDismissTimers = () => {
    for (const timer of toastDismissTimers.values()) {
      clearTimeout(timer);
    }
    toastDismissTimers.clear();
  };

  const dismissAppToast = (id) => {
    clearToastDismissTimer(id);
    dismissToast(toastState, id);
  };

  const showToast = ({
    title,
    message = '',
    variant = 'info',
    autoDismiss,
    key,
    actions,
  }) => {
    // A disconnected server is already represented by the global availability
    // notice. Suppress dependent action/load errors so one transport failure
    // cannot flood the active view with duplicate symptoms.
    if (
      variant === 'error' &&
      context.connectionState.status === CONNECTION_STATUS_DISCONNECTED
    ) {
      return;
    }

    const id = addToast(toastState, { title, message, variant, key, actions });
    clearToastDismissTimer(id);
    // Error toasts stay until the user dismisses them (a transport/server
    // failure the user must acknowledge); success/info/warn auto-dismiss. An
    // explicit `autoDismiss` from the caller always wins over this default.
    const effectiveAutoDismiss =
      autoDismiss === undefined ? variant !== 'error' : autoDismiss;
    if (!effectiveAutoDismiss) {
      return id;
    }

    const timer = setTimeout(() => {
      dismissToast(toastState, id);
      toastDismissTimers.delete(id);
    }, TOAST_AUTO_DISMISS_MS);
    toastDismissTimers.set(id, timer);
    return id;
  };

  const handleStopVoiceRecording = () => {
    // Status pushes reconcile the indicator; a failed bridge call leaves the
    // recording running rather than losing it.
    void stopVoiceRecording().catch((error) => {
      showToast({
        title: t('voice.toast.stopRecordingFailedTitle'),
        message: bridgeErrorMessage(error),
        variant: 'error',
      });
    });
  };

  const showVoiceErrorToast = (errorCode) => {
    showToast({
      title: t('settings.voice.errorTitle'),
      message: errorMessage(errorCode, t('voice.toast.errorMessage')),
      variant: 'error',
    });
  };

  // Feedback for one Voice event that happened while this page was open.
  const handleVoiceEvent = (event) => {
    switch (event.kind) {
      case 'sent':
        showToast({
          title: t('voice.toast.sentTitle'),
          variant: 'success',
        });
        break;
      case 'wakeword_completed':
      case 'wakeword_failed': {
        const failed = event.kind === 'wakeword_failed';
        showToast({
          title: failed
            ? t('voice.toast.wakewordFailedTitle')
            : t('voice.toast.wakewordResultTitle'),
          message: [
            event.message,
            event.notification_failed && t('voice.toast.notificationFailed'),
          ]
            .filter(Boolean)
            .join('\n'),
          variant: failed
            ? 'error'
            : event.notification_failed
              ? 'warn'
              : 'success',
        });
        break;
      }
      case 'no_speech':
        showToast({
          title: t('voice.toast.noSpeechTitle'),
          message: t('voice.toast.noSpeechMessage'),
          variant: 'warn',
        });
        break;
      case 'transcription_failed':
        showToast({
          title: t('voice.toast.transcriptionFailedTitle'),
          message: t('voice.toast.transcriptionFailedMessage'),
          variant: 'error',
        });
        break;
      case 'command_failed':
        showToast({
          title: t('voice.toast.commandFailedTitle'),
          message: commandFailureMessage(event.error_code),
          variant: 'error',
        });
        break;
      case 'microphone_disconnected':
        showToast({
          title: t('voice.toast.microphoneDisconnectedTitle'),
          message: t('voice.toast.microphoneDisconnectedMessage'),
          variant: 'warn',
          autoDismiss: true,
        });
        break;
      case 'error':
        showVoiceErrorToast(event.error_code);
        break;
      default:
        break;
    }
  };

  const voice = createDesktopVoiceSync({
    onEvent: handleVoiceEvent,
    // A fatal startup failure is still current, not historical feedback:
    // surface it even when Voice failed before this page finished mounting.
    onFirstStatus: (status) => {
      if (status.state === 'error') showVoiceErrorToast(status.error_code);
    },
  });

  const voiceAvailable = $derived(supportsDesktopVoice(desktopCapabilities));

  // Known only for a Desktop that can restart itself into a new version.
  const updateSync = createDesktopUpdateSync();
  let restartRequesting = $state(false);
  // The Desktop runs an older version than the active one, or is already
  // restarting into it.
  const restartOffered = $derived(
    Boolean(updateSync.update?.pending || updateSync.update?.restarting),
  );

  // Starts the restart handoff once the page is ready for it. Only a restart
  // the user asked for (`interactive`) reports a refusal; the Desktop's own
  // request stays silent, and the Desktop then restarts on its own.
  const requestRestart = async ({ interactive = false } = {}) => {
    if (restartRequesting) return false;
    restartRequesting = true;
    try {
      const { accepted } = await restartDesktop();
      if (accepted) updateSync.markRestarting();
      else void updateSync.refresh();
      return accepted;
    } catch (error) {
      void updateSync.refresh();
      if (interactive) {
        showToast({
          title: t('app.desktopRestart.error.title'),
          message: restartFailureMessage(error),
          variant: 'error',
        });
      }
      return false;
    } finally {
      restartRequesting = false;
    }
  };

  // The Voice owner the settings panel edits against: the current snapshot,
  // `adopt(snapshot)` for snapshots a bridge call returned, and `refresh()`.
  const desktopVoice = {
    get available() {
      return voiceAvailable;
    },
    get status() {
      return voiceAvailable ? voice.status : null;
    },
    adopt: (snapshot) => voice.adopt(snapshot),
    refresh: () => voice.refresh(),
  };

  onMount(() => {
    const dictation = isDesktopAccessor() ? followDesktopDictation() : null;
    let stopPageRecordings = null;
    let desktopCapabilityRetryTimer = null;
    const scheduleDesktopCapabilityRetry = () => {
      if (cancelled || desktopCapabilityRetryTimer !== null) return;
      desktopCapabilityRetryTimer = setTimeout(() => {
        desktopCapabilityRetryTimer = null;
        void initializeDesktopCapabilities();
      }, DESKTOP_CAPABILITY_RETRY_MS);
    };

    const initializeDesktopCapabilities = async () => {
      try {
        const ready = await waitForDesktopBridge(
          DESKTOP_BRIDGE_PROBE_TIMEOUT_MS,
        );
        if (cancelled) return;
        if (!ready) {
          scheduleDesktopCapabilityRetry();
          return;
        }
        const caps = await getDesktopCapabilities();
        if (cancelled) return;
        desktopCapabilities = caps;
        releaseRenames();
        if (supportsDesktopVoice(caps)) voice.start();
        if (caps.restart) updateSync.start();
        if (caps.zoom) zoom.start();
        if (caps.audioDucking) stopPageRecordings ??= followPageRecordings();
        if (caps.dictation) await dictation?.refresh();
      } catch {
        scheduleDesktopCapabilityRetry();
      }
    };

    // Detect desktop capabilities and keep probing while the asynchronously
    // injected bridge is absent or temporarily rejects a capability call.
    if (dictation) {
      void initializeDesktopCapabilities();
    } else {
      desktopCapabilities = disabledDesktopCapabilities();
    }

    return () => {
      cancelled = true;
      releaseRenames();
      dictation?.stop();
      stopPageRecordings?.();
      clearToastDismissTimers();
      if (desktopCapabilityRetryTimer !== null) {
        clearTimeout(desktopCapabilityRetryTimer);
        desktopCapabilityRetryTimer = null;
      }
      voice.stop();
      updateSync.stop();
      zoom.stop();
    };
  });
  return {
    renameAgent,
    get quickChatRevision() {
      return quickChatRevision;
    },
    get toastState() {
      return toastState;
    },
    get desktopCapabilities() {
      return desktopCapabilities;
    },
    get desktopVoice() {
      return desktopVoice;
    },
    // The window zoom owner while the Desktop offers it, else null.
    get desktopZoom() {
      return desktopCapabilities?.zoom ? zoom : null;
    },
    get voiceAvailable() {
      return voiceAvailable;
    },
    get voiceStatus() {
      return desktopVoice.status;
    },
    // `{pending, restarting, failed}` from a Desktop that can restart itself,
    // else null.
    get update() {
      return updateSync.update;
    },
    get restartOffered() {
      return restartOffered;
    },
    // A restart request is waiting for the Desktop's answer.
    get restartRequesting() {
      return restartRequesting;
    },
    get requestRestart() {
      return requestRestart;
    },
    get dismissAppToast() {
      return dismissAppToast;
    },
    get showToast() {
      return showToast;
    },
    get handleStopVoiceRecording() {
      return handleStopVoiceRecording;
    },
  };
}
