import { onDestroy, untrack } from 'svelte';
import { bridgeErrorMessage } from './voiceLabels.js';
import { t } from '$lib/i18n.js';
import {
  addWakewordModel,
  cancelWakewordModelDownload,
  desktopErrorCode,
  deleteWakewordModel,
  importWakewordModel,
  isDesktopDeclined,
  listWakewordModels,
} from '$lib/desktopBridge.js';

const MAX_CUSTOM_WAKEWORD_MODEL_BYTES = 20 * 1024 * 1024;
const VOICE_LIST_RETRY_MS = 3000;

export function createWakewordModels(editor, onToast, errorToast) {
  let wakewordModels = $state([]);
  let listsLoaded = $state(false);
  let listsError = $state(false);
  let listsLoading = false;
  let listsRetryTimer = null;
  let destroyed = false;
  let modelActionRunning = $state(false);
  let addingModelId = $state(null);
  let catalogError = $state(null);
  let modelActionBusy = $derived(
    modelActionRunning || Boolean(editor.status?.model_download),
  );
  let downloadWasRunning = false;
  $effect(() => {
    const running = Boolean(editor.status?.model_download);
    untrack(() => {
      if (downloadWasRunning && !running) void loadLists();
      downloadWasRunning = running;
    });
  });

  $effect(() => {
    if (!editor.ready) return;
    untrack(() => {
      if (!listsLoaded) void loadLists();
    });
  });

  onDestroy(() => {
    destroyed = true;
    if (listsRetryTimer !== null) clearTimeout(listsRetryTimer);
  });

  async function loadLists() {
    if (destroyed || listsLoading) return;
    listsLoading = true;
    try {
      const availableModels = await listWakewordModels();
      if (destroyed) return;
      wakewordModels = availableModels;
      listsLoaded = true;
      listsError = false;
    } catch {
      if (destroyed) return;
      listsError = true;
      if (listsRetryTimer === null) {
        listsRetryTimer = setTimeout(() => {
          listsRetryTimer = null;
          void loadLists();
        }, VOICE_LIST_RETRY_MS);
      }
    } finally {
      listsLoading = false;
    }
  }

  async function addModel(modelId) {
    if (modelActionBusy) return;
    addingModelId = modelId;
    modelActionRunning = true;
    catalogError = null;
    try {
      if (!(await editor.participant.flush())) return;
      await addWakewordModel(modelId);
      await refreshAfterModelChange();
    } catch (error) {
      if (
        !isDesktopDeclined(error) &&
        desktopErrorCode(error) !== 'wakeword_model_download_cancelled'
      )
        catalogError =
          bridgeErrorMessage(error) ||
          t('settings.voice.error.modelDownloadFailed');
    } finally {
      addingModelId = null;
      modelActionRunning = false;
    }
  }

  async function cancelDownload() {
    try {
      await cancelWakewordModelDownload();
    } catch (error) {
      errorToast(error);
    }
  }

  async function refreshAfterModelChange() {
    wakewordModels = await listWakewordModels();
    await editor.refresh();
  }

  async function handleWakewordModelFile(event) {
    const input = event.currentTarget;
    const file = input.files?.[0];
    input.value = '';
    if (!file) return;

    if (file.size > MAX_CUSTOM_WAKEWORD_MODEL_BYTES) {
      onToast({
        title: t('settings.voice.importTooLargeTitle'),
        message: t('settings.voice.importTooLargeMessage'),
        variant: 'error',
      });
      return;
    }

    modelActionRunning = true;
    try {
      if (!(await editor.participant.flush())) return;
      const contentBase64 = await readFileAsBase64(file);
      const imported = await importWakewordModel(file.name, contentBase64);
      await refreshAfterModelChange();
      onToast({
        title: imported?.activated
          ? t('settings.voice.importSuccessActive')
          : t('settings.voice.importSuccessInactive'),
        variant: 'success',
      });
    } catch (error) {
      // The user declined the install in the Desktop's own dialog.
      if (!isDesktopDeclined(error)) errorToast(error);
    } finally {
      modelActionRunning = false;
    }
  }

  async function remove(model) {
    if (!model?.removable) return;

    modelActionRunning = true;
    try {
      if (!(await editor.participant.flush())) return;
      await deleteWakewordModel(model.id);
      await refreshAfterModelChange();
      onToast({
        title: t('settings.voice.deleteSuccess'),
        variant: 'success',
      });
    } catch (error) {
      errorToast(error);
      await refreshAfterModelChange().catch(() => {});
    } finally {
      modelActionRunning = false;
    }
  }

  function readFileAsBase64(file) {
    return new Promise((resolve, reject) => {
      const reader = new FileReader();
      reader.onload = () => {
        const result = String(reader.result || '');
        const separator = result.indexOf(',');
        if (separator < 0) {
          reject(new Error(t('settings.voice.importReadFailed')));
          return;
        }
        resolve(result.slice(separator + 1));
      };
      reader.onerror = () =>
        reject(reader.error || new Error(t('settings.voice.importReadFailed')));
      reader.readAsDataURL(file);
    });
  }

  return {
    get models() {
      return wakewordModels;
    },
    get loaded() {
      return listsLoaded;
    },
    get loadFailed() {
      return listsError;
    },
    get busy() {
      return modelActionBusy;
    },
    get addingModelId() {
      return addingModelId;
    },
    get error() {
      return catalogError;
    },
    clearError() {
      catalogError = null;
    },
    add: addModel,
    cancelDownload,
    importFile: handleWakewordModelFile,
    remove,
  };
}
