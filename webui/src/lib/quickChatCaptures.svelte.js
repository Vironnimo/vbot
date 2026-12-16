import { uploadAttachment } from './api.js';
import {
  createMediaTransfer,
  interruptedTransfer,
} from './api/mediaTransfers.js';
import { isDesktopDeclined } from './desktopBridge.js';
import { t } from './i18n.js';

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
export function createQuickChatCaptures(getApi) {
  let entries = $state.raw([]);
  let focusRequest = $state(0);
  const pending = $derived(entries.filter((entry) => !entry.sent));

  function update(ids) {
    for (const entry of entries) {
      if (ids.includes(entry.id)) continue;
      entry.abort.abort();
      entry.transfer?.cancel();
    }
    entries = ids.map(
      (id) =>
        entries.find((entry) => entry.id === id) ?? {
          id,
          abort: new AbortController(),
        },
    );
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
        file = pngFile(await getApi().quickChatImage(entry.id));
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
      return entry.attachment;
    });
  }

  async function sent(batch) {
    // Admission has succeeded even if the native acknowledgement fails. Keep
    // these ids suppressed while the popup still lists them.
    for (const entry of batch) entry.sent = true;
    entries = [...entries];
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
      update([]);
    },
  };
}
