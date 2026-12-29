import { t } from '$lib/i18n.js';
import { isSignedFileUrl, textPreviewBaseUrl } from '$lib/mediaUrls.js';

// Keep app endpoints out of arbitrary Markdown, including absolute spellings
// of the current origin. A delivered file has an exact per-message reference.
function webLink(href) {
  try {
    const url = new URL(href, window.location.href);
    if (
      !['https:', 'http:'].includes(url.protocol) ||
      url.username ||
      url.password
    )
      return null;
    if (
      url.origin === window.location.origin &&
      /^\/(?:api|auth|ws|_vbot|health)(?:\/|$)/.test(
        decodeURIComponent(url.pathname),
      )
    )
      return null;
    return url;
  } catch {
    return null;
  }
}

function externalImage(image, url) {
  const button = image.ownerDocument.createElement('button');
  button.type = 'button';
  button.className = 'md-external-image';
  button.dataset.externalImage = url.href;
  button.dataset.alt = image.alt;
  button.textContent = t('chat.image.loadExternal', { host: url.host });
  const link = image.closest('a');
  if (link) {
    // Never put a load control inside a link. The image and its destination
    // can refer to completely different hosts.
    link.before(button, ' ');
    image.replaceWith(image.alt || t('chat.image.openLink'));
  } else {
    if (image.alt) {
      const alt = image.ownerDocument.createElement('bdi');
      alt.textContent = image.alt;
      button.append(' ', alt);
    }
    image.replaceWith(button);
  }
}

export function prepareMarkdownLinks(fragment, fileLinks) {
  const files = new Map();
  for (const file of Array.isArray(fileLinks) ? fileLinks : []) {
    if (
      typeof file?.url === 'string' &&
      isSignedFileUrl(textPreviewBaseUrl(file.url))
    )
      files.set(file.url, file);
  }
  for (const link of fragment.querySelectorAll('a[href]')) {
    const href = link.getAttribute('href');
    if (!href.startsWith('#') && !files.has(href) && !webLink(href))
      link.replaceWith(...link.childNodes);
  }
  for (const image of fragment.querySelectorAll('img[data-markdown-image]')) {
    const src = image.dataset.markdownImage;
    delete image.dataset.markdownImage;
    image.removeAttribute('title');
    const file = files.get(src);
    if (file?.kind === 'image') {
      image.setAttribute('src', src);
      continue;
    }
    if (file && !image.closest('a')) {
      const link = image.ownerDocument.createElement('a');
      link.setAttribute('href', src);
      link.target = '_blank';
      link.rel = 'noopener noreferrer';
      link.textContent = image.alt || file.filename;
      image.replaceWith(link);
      continue;
    }
    const url = /^https?:\/\//i.test(src) && webLink(src);
    if (
      url &&
      (url.protocol === 'https:' || window.location.protocol === 'http:')
    )
      externalImage(image, url);
    else image.replaceWith(image.alt || t('chat.image.unavailable'));
  }
  return files;
}

// Replace only the button's children. Markdown reconciliation keeps a loaded
// image across a streaming append, but rebuilds the children (and permission
// prompt) when a later reference definition changes that button's URL.
export function installMarkdownLinks(target) {
  function activate(event) {
    const button = event.target.closest?.('button[data-external-image]');
    if (!button) return;
    const current = button.querySelector('img');
    if (current) {
      if (event.target === button) current.click();
      return;
    }
    const image = document.createElement('img');
    image.alt = button.dataset.alt || t('chat.image.alt');
    image.referrerPolicy = 'no-referrer';
    button.replaceChildren(image);
    image.src = button.dataset.externalImage;
  }
  function failed(event) {
    const image = event.target;
    const button = image.closest?.('button[data-external-image]');
    if (!button) return;
    button.textContent = t('chat.image.retryExternal', {
      host: new URL(button.dataset.externalImage).host,
    });
  }
  target.addEventListener('click', activate);
  target.addEventListener('error', failed, true);
  return () => {
    target.removeEventListener('click', activate);
    target.removeEventListener('error', failed, true);
  };
}
