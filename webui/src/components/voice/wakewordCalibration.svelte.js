import { onDestroy, untrack } from 'svelte';
import {
  startVoiceCalibration,
  stopVoiceCalibration,
} from '$lib/desktopBridge.js';
import { t } from '$lib/i18n.js';

export function createWakewordCalibration(editor, isActive, errorToast) {
  let calibrationStarting = $state(null);
  let calibrationStopping = null;
  let destroyed = false;
  const calibration = $derived(editor.status?.calibration ?? null);
  $effect(() => {
    // Settings keeps visited sections mounted while another section is shown.
    if (!isActive() && calibration !== null) {
      untrack(() => void releaseCalibration().catch(errorToast));
    }
  });

  function releaseCalibration() {
    if (calibrationStopping) return calibrationStopping;
    calibrationStopping = stopVoiceCalibration()
      .then(editor.adopt)
      .finally(() => {
        calibrationStopping = null;
      });
    return calibrationStopping;
  }

  onDestroy(() => {
    destroyed = true;
    // Commands stay paused while a calibration runs; leaving the panel ends it.
    if (untrack(() => calibration !== null))
      void releaseCalibration().catch(errorToast);
  });

  async function handleCalibrate(modelId) {
    if (calibrationStarting) return;
    calibrationStarting = modelId;
    try {
      if (!(await editor.participant.flush())) return;
      if (destroyed || !isActive()) return;
      const snapshot = await startVoiceCalibration(modelId);
      // The native request can finish after navigation destroyed this panel.
      // Its calibration still needs an owner to release the command pause.
      if (destroyed || !isActive()) {
        const current = editor.desktopStatus;
        // A push may already have caused the hidden panel to stop it.
        if (
          current?.sequence > snapshot.sequence &&
          current.calibration === null
        )
          return;
        await releaseCalibration();
        return;
      }
      editor.adopt(snapshot);
    } catch (error) {
      errorToast(error, t('settings.voice.calibrationStartFailed'));
    } finally {
      calibrationStarting = null;
    }
  }

  // Calibration stops first: a new sensitivity may restart listening.
  async function applyCalibration(modelId, value) {
    editor.adopt(await stopVoiceCalibration());
    editor.setSensitivity(modelId, value);
    return editor.save();
  }

  return {
    get current() {
      return calibration;
    },
    get starting() {
      return calibrationStarting;
    },
    start: handleCalibrate,
    apply: applyCalibration,
  };
}
