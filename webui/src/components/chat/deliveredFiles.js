import { t } from '$lib/i18n.js';
import { writeClipboardText } from '$lib/clipboard.js';
import {
  hasDesktopExternalBrowser,
  openDesktopExternalUrl,
} from '$lib/desktopBridge.js';

export function selectedFileText(element) {
  const selection = window.getSelection();
  if (!selection || selection.isCollapsed) return null;
  for (let i = 0; i < selection.rangeCount; i++) {
    if (selection.getRangeAt(i).intersectsNode(element))
      return selection.toString();
  }
  return null;
}

// A line is a preview location. Always retrieve the full original file.
export function openFile(file, onToast, download = false) {
  const url = new URL(file.url, window.location.href);
  if (download) {
    url.hash = '';
    url.searchParams.set('download', 'true');
  }
  if (hasDesktopExternalBrowser()) {
    void openDesktopExternalUrl(url.href).catch(() =>
      onToast?.({ title: t('preview.externalFailed'), variant: 'error' }),
    );
    return;
  }
  const link = document.createElement('a');
  link.href = url.href;
  link.rel = 'noopener noreferrer';
  if (download) link.download = file.filename;
  else link.target = '_blank';
  link.click();
}

export async function copyFileText(text, onToast, path = false) {
  try {
    await writeClipboardText(text);
    onToast?.({
      title: path ? t('files.pathCopied') : t('common.copied'),
      variant: 'success',
    });
  } catch {
    onToast?.({
      title: path ? t('files.pathCopyFailed') : t('chat.fileLink.copyFailed'),
      variant: 'error',
    });
  }
}
