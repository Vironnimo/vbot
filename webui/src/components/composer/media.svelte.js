import { t, tOr } from '$lib/i18n.js';
import {
  getPendingAttachments,
  currentMediaGeneration,
  detachedUploadScopes,
  parkDraftMedia,
  trackDetachedUpload,
  takeDraftMedia,
  setPendingAttachments,
  subscribePendingAttachments,
} from '$lib/composerMemory.js';
import {
  getAttachmentUrl,
  prepareSpeechTranscription,
  uploadAttachment,
  transcribeSpeech,
} from '$lib/api.js';
import { createAudioRecorder } from '$lib/audioRecorder.js';
import {
  createMediaTransfer,
  interruptedTransfer,
} from '$lib/api/mediaTransfers.js';
import { onServerReady } from '$lib/connectionState.js';
import {
  dateTimePartsInZone,
  dateTimePrefs,
} from '$lib/dateTimePrefs.svelte.js';

function transferErrorMessage(error) {
  if (error.status === 413) return t('chat.attachment.tooLarge');
  if (error.status === 415) return t('chat.attachment.unsupportedFormat');
  return error.message ?? '';
}

// Reconnect, draft restoration and the Retry button can all precede the
// timer. Keep the server's deadline on the retained file or recording.
function deferRetry(item, retry, minimum = 0) {
  const delay = Math.max(minimum, (item.retryAt ?? 0) - Date.now());
  if (!delay) return false;
  clearTimeout(item.timer);
  item.timer = setTimeout(retry, Math.min(delay, 2 ** 31 - 1));
  return true;
}

export function createComposerMedia(context) {
  const ownerGeneration = currentMediaGeneration();
  const EPHEMERAL_ATTACHMENT_SCOPE = '__composer__';

  let fileInputElement = $state(null);

  let pendingAttachmentsByScope = $state({});
  let detachedAttachmentScopes = $state.raw(detachedUploadScopes());

  let nextPendingAttachmentId = 0;

  let pendingAttachments = $derived(
    cachedAttachmentsForScope(attachmentScopeForDraftKey(context.draftKey)),
  );

  let isDragOver = $state(false);

  let attachmentToastMessage = $state('');

  let recordingState = $state('idle');

  let transcriptionProgress = $state({
    phase: 'uploading',
    elapsed_seconds: 0,
  });

  let voiceStatus = $derived(
    recordingState === 'requesting'
      ? t('chat.voice.progress.microphone')
      : tOr(
          `chat.voice.progress.${transcriptionProgress.phase}`,
          t('chat.voice.progress.transcribing'),
        ),
  );

  let microphoneLabel = $derived(
    voiceBusy
      ? voiceStatus
      : isRecording
        ? t('chat.voice.stopRecording')
        : t('chat.voice.startRecording'),
  );

  let activeRecorder = null;

  let transcriptionAbort = null;
  let pendingRecording = null;
  let retryRecording = $state(false);
  let recordingOutcomeUnknown = $state(false);
  // eslint-disable-next-line svelte/prefer-svelte-reactivity -- contains native File and transport handles, UI state lives in the cards.
  const uploads = new Map();

  let recorderRequestGeneration = 0;

  let destroyed = false;
  let awaitingAdmission = false;

  let attachmentToastTimeoutId = null;

  let hasUploadingAttachments = $derived(
    pendingAttachments.some((attachment) => !attachment.attachment_id) ||
      detachedAttachmentScopes.some((getKey) => getKey() === context.draftKey),
  );

  let voiceBusy = $derived(
    recordingState === 'requesting' || recordingState === 'transcribing',
  );

  let isRecording = $derived(recordingState === 'recording');

  const safeRevokeObjectUrl = (objectUrl) => {
    if (
      typeof objectUrl === 'string' &&
      objectUrl.startsWith('blob:') &&
      typeof URL !== 'undefined' &&
      typeof URL.revokeObjectURL === 'function'
    ) {
      URL.revokeObjectURL(objectUrl);
    }
  };

  const attachmentScopeForDraftKey = (key) => key || EPHEMERAL_ATTACHMENT_SCOPE;

  const cachedAttachmentsForScope = (scope) =>
    pendingAttachmentsByScope[scope] ?? [];

  const attachmentsForScope = (scope) => {
    if (scope !== EPHEMERAL_ATTACHMENT_SCOPE) hydratePendingAttachments(scope);
    return cachedAttachmentsForScope(scope);
  };

  const nextAttachmentLocalId = () => {
    nextPendingAttachmentId += 1;
    return `pending-attachment-${nextPendingAttachmentId}`;
  };

  const hydratePendingAttachments = (key) => {
    const scope = attachmentScopeForDraftKey(key);
    if (!key) return;
    const current = cachedAttachmentsForScope(scope);
    const saved = getPendingAttachments(key);
    const stored = Object.fromEntries(
      saved.map((attachment) => [attachment.attachment_id, attachment]),
    );
    const restored = current.filter((attachment) => {
      if (!attachment.attachment_id) return true;
      if (!Object.hasOwn(stored, attachment.attachment_id)) {
        safeRevokeObjectUrl(attachment.preview_url);
        return false;
      }
      const entry = stored[attachment.attachment_id];
      // Keep identity: an admitted send removes its captured attachments by
      // reference, and a still-mounted preview keeps its local object URL.
      attachment.filename = entry.filename;
      attachment.media_type = entry.media_type;
      delete stored[attachment.attachment_id];
      return true;
    });
    // An earlier file can finish in the previous composer after a later
    // one is already visible here. Keep local uploads in their own slots.
    let index = 0;
    for (const attachment of saved) {
      while (restored[index] && !restored[index].attachment_id) index++;
      if (Object.hasOwn(stored, attachment.attachment_id)) {
        restored.splice(index, 0, {
          ...attachment,
          local_id: nextAttachmentLocalId(),
          preview_url: getAttachmentUrl(
            encodeURIComponent(attachment.attachment_id),
          ),
          uploading: false,
        });
      }
      index++;
    }
    if (
      scope in pendingAttachmentsByScope &&
      restored.length === current.length &&
      restored.every((attachment, index) => attachment === current[index])
    )
      return;
    pendingAttachmentsByScope = {
      ...pendingAttachmentsByScope,
      [scope]: restored,
    };
  };

  const setAttachmentsForDraftKey = (key, nextAttachments) => {
    const scope = attachmentScopeForDraftKey(key);
    const next = Array.isArray(nextAttachments) ? nextAttachments : [];
    pendingAttachmentsByScope = {
      ...pendingAttachmentsByScope,
      [scope]: next,
    };
    if (key) {
      setPendingAttachments(key, next);
    }
  };

  const updateAttachmentsForDraftKey = (key, update) => {
    // Reconcile synchronously before writing, even when an upload settles
    // before the next render after another tab removed a completed file.
    const scope = attachmentScopeForDraftKey(key);
    const current = attachmentsForScope(scope);
    setAttachmentsForDraftKey(key, update(current));
  };

  const unsubscribeAttachments = subscribePendingAttachments((change) => {
    if (change?.detachedUploadsChanged) {
      detachedAttachmentScopes = detachedUploadScopes();
      return;
    }
    if (change?.mediaKey) {
      if (!destroyed && change.mediaKey === context.draftKey)
        restoreMedia(change.mediaKey);
      return;
    }
    if (change?.fromAgent) {
      pendingAttachmentsByScope = change.keys(pendingAttachmentsByScope);
      // The shared store already moved parked recordings. Park this mounted
      // take under its new owner before the view leaves the old draft.
      const moved = change.key(context.draftKey);
      if (pendingRecording && moved !== context.draftKey) leaveDraft(moved);
    }
    if (destroyed) return;
    for (const scope of Object.keys(pendingAttachmentsByScope)) {
      if (scope !== EPHEMERAL_ATTACHMENT_SCOPE)
        hydratePendingAttachments(scope);
    }
  });

  // A retained upload can settle after unmount. Its old composer must still
  // hear about renames until it has published the result or parked the retry.
  function releaseAttachmentSubscriptionIfIdle() {
    if (destroyed && uploads.size === 0) unsubscribeAttachments();
  }

  // An attachment can move to another draft while it uploads (a first send
  // creates the Session its draft continues in); its upload follows it there.
  const draftKeyHoldingAttachment = (localId, fallbackKey) => {
    for (const [scope, attachments] of Object.entries(
      pendingAttachmentsByScope,
    )) {
      if (attachments.some((attachment) => attachment.local_id === localId)) {
        return scope === EPHEMERAL_ATTACHMENT_SCOPE ? '' : scope;
      }
    }
    return fallbackKey;
  };

  const releasePendingAttachmentPreviews = () => {
    for (const attachments of Object.values(pendingAttachmentsByScope)) {
      for (const attachment of attachments) {
        safeRevokeObjectUrl(attachment.preview_url);
      }
    }
  };

  const showComposerErrorToast = (message) => {
    attachmentToastMessage = message;
    if (attachmentToastTimeoutId !== null) {
      clearTimeout(attachmentToastTimeoutId);
    }
    attachmentToastTimeoutId = setTimeout(() => {
      attachmentToastMessage = '';
      attachmentToastTimeoutId = null;
    }, 3500);
  };

  const showTranscriptionError = (message) => {
    const normalizedMessage =
      typeof message === 'string' && message.length > 0
        ? message
        : t('chat.voice.transcriptionFailed');
    showComposerErrorToast(normalizedMessage);
    context.onTranscriptionError?.(normalizedMessage);
  };

  const removePendingAttachmentByLocalId = (key, localId) => {
    const upload = uploads.get(localId);
    if (upload) {
      uploads.delete(localId);
      upload.abort.abort();
      upload.transfer.cancel();
      clearTimeout(upload.timer);
    }
    const scope = attachmentScopeForDraftKey(key);
    const existingAttachment = attachmentsForScope(scope).find(
      (attachment) => attachment.local_id === localId,
    );
    if (!existingAttachment) {
      return;
    }
    safeRevokeObjectUrl(existingAttachment.preview_url);
    updateAttachmentsForDraftKey(key, (attachments) =>
      attachments.filter((attachment) => attachment.local_id !== localId),
    );
  };

  // Named by the moment of the paste on the Settings timezone's clock.
  const buildPastedImageFileName = () => {
    const parts = dateTimePartsInZone(Date.now(), dateTimePrefs.timeZone);
    const date = `${parts.year}-${parts.month}-${parts.day}`;
    const time = `${parts.hour}-${parts.minute}-${parts.second}`;
    return `screenshot-${date}-${time}.png`;
  };

  const hasImageMediaType = (mediaType) =>
    typeof mediaType === 'string' &&
    mediaType.toLowerCase().startsWith('image/');

  const hasMediaMediaType = (mediaType) =>
    typeof mediaType === 'string' &&
    /^(image|audio|video)\//.test(mediaType.toLowerCase());

  const _removeAttachment = (index) => {
    const attachment = pendingAttachments[index];
    if (!attachment) {
      return;
    }
    removePendingAttachmentByLocalId(context.draftKey, attachment.local_id);
  };

  const _handleFiles = async (files) => {
    if (context.disabled) {
      return;
    }

    const selectedFiles = Array.from(files ?? []).filter(Boolean);
    if (selectedFiles.length === 0) {
      return;
    }

    const attachmentDraftKey = context.draftKey;
    const newAttachments = selectedFiles.map((file) => {
      const previewUrl =
        typeof URL !== 'undefined' && typeof URL.createObjectURL === 'function'
          ? URL.createObjectURL(file)
          : '';
      return {
        local_id: nextAttachmentLocalId(),
        attachment_id: '',
        filename:
          typeof file.name === 'string' && file.name.trim().length > 0
            ? file.name
            : 'upload.bin',
        media_type:
          typeof file.type === 'string' && file.type.trim().length > 0
            ? file.type
            : 'application/octet-stream',
        preview_url: previewUrl,
        uploading: true,
      };
    });
    updateAttachmentsForDraftKey(attachmentDraftKey, (attachments) => [
      ...attachments,
      ...newAttachments,
    ]);

    const uploadTasks = selectedFiles.map((file, index) => {
      const localId = newAttachments[index].local_id;
      uploads.set(localId, {
        file,
        key: attachmentDraftKey,
        transfer: createMediaTransfer('attachment'),
        abort: new AbortController(),
        retryAvailable: false,
        retried: false,
      });
      return uploadFile(localId);
    });
    await Promise.all(uploadTasks);
  };

  function planRetry(item, error, retry) {
    item.renew = !interruptedTransfer(error);
    item.retryAt = item.renew ? 0 : error.retryAt;
    if (!destroyed && !item.renew && !item.retried) {
      item.retried = true;
      deferRetry(item, retry, 1000);
    }
  }

  async function uploadFile(localId, manual = false, running = null) {
    const upload = uploads.get(localId);
    if (!upload || upload.request) return;
    const retry = () => void uploadFile(localId);
    if (deferRetry(upload, retry)) return;
    if (manual && upload.renew) {
      upload.transfer.cancel();
      upload.transfer = createMediaTransfer('attachment');
      upload.renew = false;
    }
    clearTimeout(upload.timer);
    upload.retryAvailable = false;
    const update = (changes) => {
      const key = draftKeyHoldingAttachment(localId, upload.key);
      updateAttachmentsForDraftKey(key, (attachments) =>
        attachments.map((attachment) =>
          attachment.local_id === localId
            ? { ...attachment, ...changes }
            : attachment,
        ),
      );
    };
    update({ uploading: true, retryAvailable: false });
    try {
      upload.request =
        running ??
        uploadAttachment(upload.file, {
          transfer: upload.transfer,
          signal: upload.abort.signal,
        });
      const result = await upload.request;
      if (
        !uploads.delete(localId) ||
        ownerGeneration !== currentMediaGeneration()
      )
        return;
      update({
        attachment_id: result.attachment_id,
        filename: result.filename,
        media_type: result.media_type,
        uploading: false,
      });
    } catch (error) {
      if (!uploads.has(localId)) return;
      planRetry(upload, error, retry);
      upload.retryAvailable = !upload.renew;
      upload.error =
        transferErrorMessage(error) || t('chat.attachment.uploadFailed');
      if (!destroyed) {
        update({ uploading: false, retryAvailable: true, error: upload.error });
      }
    } finally {
      upload.request = null;
      if (destroyed && uploads.has(localId)) {
        if (!awaitingAdmission) parkUpload(localId, upload);
      } else {
        upload.releaseDetached?.();
        upload.releaseDetached = null;
      }
      releaseAttachmentSubscriptionIfIdle();
    }
  }

  function takeUpload(id, upload) {
    clearTimeout(upload.timer);
    uploads.delete(id);
    upload.releaseDetached?.();
    upload.releaseDetached = null;
    releaseAttachmentSubscriptionIfIdle();
    const key = draftKeyHoldingAttachment(id, upload.key);
    const index = cachedAttachmentsForScope(
      attachmentScopeForDraftKey(key),
    ).findIndex((card) => card.local_id === id);
    return { kind: 'file', key, upload, index, transfer: upload.transfer };
  }

  function parkUpload(id, upload) {
    const entry = takeUpload(id, upload);
    parkDraftMedia(entry.key, entry, ownerGeneration);
  }

  function restoreMedia(key) {
    if (!key || destroyed) return;
    for (const entry of takeDraftMedia(
      key,
      !pendingRecording && recordingState === 'idle',
    )) {
      if (entry.kind === 'recording') {
        pendingRecording = entry.recording;
        retryRecording = true;
        recordingOutcomeUnknown = !!pendingRecording.unknown;
        if (!pendingRecording.renew)
          queueMicrotask(() => void transcribeRecording());
        continue;
      }
      // The old waiter may still run its finally block. Keep the request
      // and cancellation handles but give this owner its own retry state.
      const { request, ...upload } = entry.upload;
      const id = nextAttachmentLocalId();
      upload.key = key;
      uploads.set(id, upload);
      const file = upload.file;
      const card = {
        local_id: id,
        attachment_id: '',
        filename: file.name || 'upload.bin',
        media_type: file.type || 'application/octet-stream',
        preview_url: globalThis.URL?.createObjectURL?.(file) ?? '',
        uploading: !!request,
        retryAvailable: !request,
        error: upload.error,
      };
      updateAttachmentsForDraftKey(key, (cards) => {
        const next = [...cards];
        next.splice(entry.index < 0 ? next.length : entry.index, 0, card);
        return next;
      });
      if (request) void uploadFile(id, false, request);
      else if (upload.retryAvailable) queueMicrotask(() => void uploadFile(id));
    }
  }

  function leaveDraft(key) {
    if (pendingRecording && key) {
      const recording = pendingRecording;
      clearTimeout(recording.timer);
      pendingRecording = null;
      parkDraftMedia(
        key,
        { kind: 'recording', recording, transfer: recording.transfer },
        ownerGeneration,
      );
    }
    cancelActiveRecording();
  }

  const handleFilePickerClick = () => {
    if (context.disabled) {
      return;
    }
    fileInputElement?.click();
  };

  const handleMicrophoneClick = async () => {
    if (context.disabled || voiceBusy) {
      return;
    }

    if (isRecording) {
      await stopRecordingAndTranscribe();
      return;
    }

    recordingState = 'requesting';
    const requestGeneration = ++recorderRequestGeneration;
    try {
      const recorder = await createAudioRecorder();
      if (destroyed || requestGeneration !== recorderRequestGeneration) {
        // getUserMedia cannot be aborted once the browser permission prompt is
        // visible. Release tracks immediately when its late result arrives.
        recorder.cancel?.();
        return;
      }
      activeRecorder = recorder;
      activeRecorder.start();
      recordingState = 'recording';
      // A local speech model loads while the user speaks. Only a hint: the
      // transcription reports its own failures.
      prepareSpeechTranscription().catch(() => {});
    } catch (error) {
      if (destroyed || requestGeneration !== recorderRequestGeneration) {
        return;
      }
      try {
        activeRecorder?.cancel?.();
      } catch {
        // The recorder implementation remains responsible for track cleanup.
      }
      activeRecorder = null;
      recordingState = 'idle';
      showTranscriptionError(
        `${t('chat.voice.startFailed')} ${error.message ?? ''}`.trim(),
      );
    }
  };

  const stopRecordingAndTranscribe = async () => {
    const recorder = activeRecorder;
    if (!recorder) {
      recordingState = 'idle';
      return;
    }

    recordingState = 'transcribing';
    transcriptionProgress = { phase: 'uploading', elapsed_seconds: 0 };
    const requestGeneration = ++recorderRequestGeneration;
    try {
      const audioBlob = await recorder.stop();
      if (destroyed || requestGeneration !== recorderRequestGeneration) return;
      activeRecorder = null;
      pendingRecording = {
        blob: audioBlob,
        filename: recorder.filename(),
        transfer: createMediaTransfer('transcription'),
        retried: false,
      };
      await transcribeRecording();
    } catch (error) {
      if (destroyed || requestGeneration !== recorderRequestGeneration) return;
      cancelActiveRecording();
      showTranscriptionError(
        `${t('chat.voice.transcriptionFailed')} ${error.message ?? ''}`.trim(),
      );
    }
  };

  async function transcribeRecording(manual = false) {
    const recording = pendingRecording;
    if (!recording || transcriptionAbort) return;
    const retry = () => void transcribeRecording();
    if (deferRetry(recording, retry)) return;
    if (manual && recording.renew) {
      recording.transfer.cancel();
      recording.transfer = createMediaTransfer('transcription');
      recording.renew = false;
    }
    clearTimeout(recording.timer);
    retryRecording = false;
    recordingState = 'transcribing';
    transcriptionProgress = { phase: 'uploading', elapsed_seconds: 0 };
    const requestGeneration = recorderRequestGeneration;
    const abort = new AbortController();
    transcriptionAbort = abort;
    try {
      const result = await transcribeSpeech(recording.blob, {
        transfer: recording.transfer,
        signal: abort.signal,
        filename: recording.filename,
        onProgress: (progress) => {
          if (!destroyed && requestGeneration === recorderRequestGeneration)
            transcriptionProgress = progress;
        },
      });
      if (destroyed || requestGeneration !== recorderRequestGeneration) return;
      pendingRecording = null;
      await context.insertTranscript(result.text);
    } catch (error) {
      if (destroyed || requestGeneration !== recorderRequestGeneration) return;
      if (pendingRecording) {
        retryRecording = true;
        recordingOutcomeUnknown = error?.status === 410;
        recording.unknown = recordingOutcomeUnknown;
        planRetry(recording, error, retry);
      } else {
        recording.transfer.cancel();
        pendingRecording = null;
      }
      showTranscriptionError(
        `${t('chat.voice.transcriptionFailed')} ${transferErrorMessage(error)}`.trim(),
      );
    } finally {
      if (requestGeneration === recorderRequestGeneration) {
        transcriptionAbort = null;
        recordingState = 'idle';
        if (!pendingRecording) restoreMedia(context.draftKey);
      }
    }
  }

  const cancelActiveRecording = () => {
    recorderRequestGeneration += 1;
    clearTimeout(pendingRecording?.timer);
    pendingRecording?.transfer.cancel();
    pendingRecording = null;
    retryRecording = false;
    transcriptionAbort?.abort();
    transcriptionAbort = null;
    recordingState = 'idle';
    if (!activeRecorder) {
      return;
    }
    try {
      activeRecorder.cancel?.();
    } catch {
      // Track cleanup remains best-effort during component teardown.
    } finally {
      activeRecorder = null;
      recordingState = 'idle';
    }
  };

  const unsubscribeReady = onServerReady(() => {
    for (const [localId, upload] of uploads)
      if (upload.retryAvailable) void uploadFile(localId);
    if (retryRecording && !pendingRecording?.renew) void transcribeRecording();
  });

  const handleFilePickerChange = async (event) => {
    const input = event.currentTarget;
    const files = input?.files;
    await _handleFiles(files);
    if (input) {
      input.value = '';
    }
  };

  const handlePaste = async (event) => {
    const clipboardItems = Array.from(event.clipboardData?.items ?? []);
    const pastedFiles = clipboardItems
      .filter((item) => item.kind === 'file')
      .map((item) => item.getAsFile())
      .filter(Boolean)
      .map((file) => {
        if (!file.type?.startsWith('image/') || file.name?.trim()) {
          return file;
        }
        return new File([file], buildPastedImageFileName(), {
          type: file.type || 'image/png',
          lastModified: Date.now(),
        });
      });

    if (pastedFiles.length === 0) {
      return;
    }

    event.preventDefault();
    await _handleFiles(pastedFiles);
  };

  const handleDragOver = (event) => {
    if (!Array.from(event.dataTransfer?.types ?? []).includes('Files')) return;
    event.preventDefault();
    if (!context.disabled) {
      isDragOver = true;
    }
  };

  const handleDragLeave = (event) => {
    const host = event.currentTarget;
    const relatedTarget = event.relatedTarget;
    if (host?.contains?.(relatedTarget)) {
      return;
    }
    isDragOver = false;
  };

  const handleDrop = async (event) => {
    isDragOver = false;
    const files = event.dataTransfer?.files;
    if (!files?.length) return;
    event.preventDefault();
    await _handleFiles(files);
  };
  function finishDetachedSubmission() {
    awaitingAdmission = false;
    for (const [id, upload] of uploads) {
      if (!upload.request) parkUpload(id, upload);
    }
  }

  function destroy(submitting = false) {
    destroyed = true;
    awaitingAdmission = submitting;
    unsubscribeReady();
    for (const [id, upload] of uploads) {
      clearTimeout(upload.timer);
      // A first send can still move a follow-up file to the created Session.
      // Keep its original owner until the destination is known.
      const getKey = () => draftKeyHoldingAttachment(id, upload.key);
      if (!getKey()) removePendingAttachmentByLocalId('', id);
      else if (!upload.request && !awaitingAdmission) parkUpload(id, upload);
      else
        upload.releaseDetached = trackDetachedUpload(
          getKey,
          ownerGeneration,
          () => (awaitingAdmission ? null : takeUpload(id, upload)),
        );
    }
    releaseAttachmentSubscriptionIfIdle();
    if (attachmentToastTimeoutId !== null) {
      clearTimeout(attachmentToastTimeoutId);
      attachmentToastTimeoutId = null;
    }
    leaveDraft(context.draftKey);
    releasePendingAttachmentPreviews();
  }
  return {
    destroy,
    finishDetachedSubmission,
    addFiles: _handleFiles,
    leaveDraft,
    restoreMedia,
    uploadFile,
    transcribeRecording,
    get retryRecording() {
      return retryRecording;
    },
    get recordingOutcomeUnknown() {
      return recordingOutcomeUnknown;
    },
    discardRecording() {
      cancelActiveRecording();
      restoreMedia(context.draftKey);
    },
    get fileInputElement() {
      return fileInputElement;
    },
    set fileInputElement(value) {
      fileInputElement = value;
    },
    get pendingAttachments() {
      return pendingAttachments;
    },
    set pendingAttachments(value) {
      pendingAttachments = value;
    },
    get isDragOver() {
      return isDragOver;
    },
    set isDragOver(value) {
      isDragOver = value;
    },
    get attachmentToastMessage() {
      return attachmentToastMessage;
    },
    set attachmentToastMessage(value) {
      attachmentToastMessage = value;
    },
    get voiceStatus() {
      return voiceStatus;
    },
    set voiceStatus(value) {
      voiceStatus = value;
    },
    get microphoneLabel() {
      return microphoneLabel;
    },
    set microphoneLabel(value) {
      microphoneLabel = value;
    },
    get hasUploadingAttachments() {
      return hasUploadingAttachments;
    },
    set hasUploadingAttachments(value) {
      hasUploadingAttachments = value;
    },
    get voiceBusy() {
      return voiceBusy;
    },
    set voiceBusy(value) {
      voiceBusy = value;
    },
    get isRecording() {
      return isRecording;
    },
    set isRecording(value) {
      isRecording = value;
    },
    get safeRevokeObjectUrl() {
      return safeRevokeObjectUrl;
    },
    get attachmentScopeForDraftKey() {
      return attachmentScopeForDraftKey;
    },
    get attachmentsForScope() {
      return attachmentsForScope;
    },
    get hydratePendingAttachments() {
      return hydratePendingAttachments;
    },
    get updateAttachmentsForDraftKey() {
      return updateAttachmentsForDraftKey;
    },
    get hasImageMediaType() {
      return hasImageMediaType;
    },
    get hasMediaMediaType() {
      return hasMediaMediaType;
    },
    get _removeAttachment() {
      return _removeAttachment;
    },
    get handleFilePickerClick() {
      return handleFilePickerClick;
    },
    get handleMicrophoneClick() {
      return handleMicrophoneClick;
    },
    get handleFilePickerChange() {
      return handleFilePickerChange;
    },
    get handlePaste() {
      return handlePaste;
    },
    get handleDragOver() {
      return handleDragOver;
    },
    get handleDragLeave() {
      return handleDragLeave;
    },
    get handleDrop() {
      return handleDrop;
    },
  };
}
