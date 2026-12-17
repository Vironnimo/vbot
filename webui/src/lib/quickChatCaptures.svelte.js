import { uploadAttachment } from './api.js';
import {
  createMediaTransfer,
  interruptedTransfer,
} from './api/mediaTransfers.js';
import { isDesktopDeclined } from './desktopBridge.js';
import { t } from './i18n.js';
import { containsPotentialApiKey } from './secretDetection.js';

function pngFile(encoded) {
  if (!encoded) throw new Error(t('chat.attachment.uploadFailed'));
  let bytes;
  if (Uint8Array.fromBase64) {
    bytes = Uint8Array.fromBase64(encoded);
  } else {
    const raw = atob(encoded);
    bytes = new Uint8Array(raw.length);
    for (let i = 0; i < raw.length; i++) bytes[i] = raw.charCodeAt(i);
  }
  return new File([bytes], 'screenshot.png', { type: 'image/png' });
}

// The native popup owns screenshots and their previews. Keep only handles here
// until the user sends, independently of the composer's shared draft storage.
export function createQuickChatCaptures(getApi, windowId) {
  let entries = $state.raw([]);
  let focusRequest = $state(0);
  const pending = $derived(entries.filter((entry) => !entry.sent));
  const storageKey = `vbot.quickChat.uploads.${windowId}`;
  let destroyed = false;

  // A fresh upload gets a different attachment id and would turn an unchanged
  // retry after reload into a second message. Keep the approved window details
  // with each receipt until admission. The native window owns the PNGs.
  function rememberUploads() {
    if (!windowId || destroyed) return;
    const uploads = entries
      .filter(
        ({ attachment, source }) =>
          attachment &&
          !Object.values(source ?? {}).some(containsPotentialApiKey),
      )
      .map(({ id, attachment, source, sent }) => ({
        id,
        attachment,
        source,
        sent,
      }));
    try {
      if (uploads.length)
        sessionStorage.setItem(storageKey, JSON.stringify(uploads));
      else sessionStorage.removeItem(storageKey);
    } catch {
      // Storage disabled. This mount still retains the upload receipts.
    }
  }

  function restoreUploads() {
    if (!windowId) return [];
    try {
      const uploads = JSON.parse(sessionStorage.getItem(storageKey));
      return Array.isArray(uploads) ? uploads : [];
    } catch {
      return [];
    }
  }

  let restored = restoreUploads();
  function update(ids) {
    for (const entry of entries) {
      if (ids.includes(entry.id)) continue;
      entry.abort.abort();
      entry.transfer?.cancel();
    }
    entries = ids.map((id) => {
      const current = entries.find((entry) => entry.id === id);
      if (current) return current;
      const entry = { id, abort: new AbortController() };
      const saved = restored.find((upload) => upload?.id === id);
      const attachment = saved?.attachment;
      if (
        typeof attachment?.attachment_id === 'string' &&
        attachment.attachment_id &&
        typeof attachment.filename === 'string' &&
        attachment.media_type === 'image/png'
      ) {
        entry.attachment = attachment;
        if (saved.sent === true)
          entry.sent = entry.acknowledgementFailed = true;
        else entry.source = saved.source;
      }
      return entry;
    });
    restored = [];
    rememberUploads();
  }

  async function approve(batch) {
    const ids = batch
      .filter((entry) => !entry.attachment)
      .map((entry) => entry.id);
    if (ids.length) {
      try {
        await getApi().quickChatApprove(ids);
      } catch (error) {
        throw new Error(
          isDesktopDeclined(error)
            ? t('quickChat.sharingDeclined')
            : t('chat.attachment.uploadFailed'),
          { cause: error },
        );
      }
    }
  }

  async function upload(batch) {
    // Read one image at a time. A retry reuses completed attachment references
    // and interrupted transfer tickets, without retaining local image copies.
    for (const entry of batch) {
      const { signal } = entry.abort;
      signal.throwIfAborted();
      if (entry.attachment) continue;
      let file;
      try {
        const api = getApi();
        const capture = api.quickChatCapture
          ? await api.quickChatCapture(entry.id)
          : { base64: await api.quickChatImage(entry.id) };
        file = pngFile(capture.base64);
        entry.source = capture.quick_chat;
      } catch (error) {
        throw new Error(t('chat.attachment.uploadFailed'), { cause: error });
      }
      signal.throwIfAborted();
      entry.transfer ??= createMediaTransfer('attachment');
      try {
        entry.attachment = await uploadAttachment(file, {
          transfer: entry.transfer,
          signal,
        });
        if (!signal.aborted) rememberUploads();
      } catch (error) {
        if (!interruptedTransfer(error)) {
          entry.transfer.cancel();
          entry.transfer = null;
        }
        throw error;
      }
    }
    return batch.map((entry) => {
      entry.abort.signal.throwIfAborted();
      return entry.source
        ? { ...entry.attachment, quick_chat: entry.source }
        : entry.attachment;
    });
  }

  async function sent(batch) {
    // Admission has succeeded even if the native acknowledgement fails. Keep
    // these ids suppressed while the popup still lists them.
    for (const entry of batch) {
      entry.sent = true;
      delete entry.source;
    }
    entries = [...entries];
    rememberUploads();
    try {
      await getApi().quickChatSent(batch.map((entry) => entry.id));
    } catch {
      for (const entry of batch) entry.acknowledgementFailed = true;
      entries = [...entries];
    }
  }

  return {
    update,
    approve,
    upload,
    sent,
    get pending() {
      return pending;
    },
    get acknowledgementFailed() {
      return entries.some((entry) => entry.acknowledgementFailed);
    },
    focus() {
      focusRequest++;
    },
    get focusRequest() {
      return focusRequest;
    },
    destroy() {
      destroyed = true;
      update([]);
    },
  };
}
