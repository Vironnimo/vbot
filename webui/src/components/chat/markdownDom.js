import { mount, unmount } from 'svelte';
import { t } from '$lib/i18n.js';
import { imagePreviewUrl, isSignedFileUrl } from '$lib/mediaUrls.js';
import { tooltip } from '$lib/tooltip.js';
import CopyButton from '../ui/CopyButton.svelte';

// Reconcile only Markdown-owned nodes. The source tree stays separate from
// the displayed tree: CopyButtons, file actions and tooltips decorate the
// latter, and must survive an unchanged block or growing text node.
// HTML comes exclusively from the Markdown renderer, which disables raw HTML.
function createMarkdownDom(target) {
  let stable = [];
  let active = [];
  let prefix = null;
  let previousDocument;
  let previousReferences;
  let previousPreviewImages;
  const sourceByNode = new WeakMap();

  function parse(html, references, previewImages) {
    if (!html) return [];
    const template = document.createElement('template');
    template.innerHTML = html;
    references?.decorate(template.content);
    // Rewrite signed image sources before nodes leave the inert template.
    // Assigning the original to a live image first can start a full transfer.
    if (previewImages && html.includes('/api/files/')) {
      for (const image of template.content.querySelectorAll('img[src]')) {
        const src = image.getAttribute('src');
        if (!isSignedFileUrl(src)) continue;
        image.dataset.originalSrc = src;
        image.setAttribute('src', imagePreviewUrl(src, 640));
      }
    }
    const sources = [...template.content.childNodes];
    return sources;
  }

  // Equal children can still belong to a changed block. Let every retained
  // record release its previous source tree, including its parent links.
  function adoptSource(record, source) {
    record.source = source;
    sourceByNode.set(record.node, source);
    for (let i = 0; i < record.children.length; i++)
      adoptSource(record.children[i], source.childNodes[i]);
  }

  function reconcile(parent, previous, sources) {
    // A host can replace text with richer references (for example Swarm's
    // post links). On a changed subtree, rebuild children whose original
    // nodes no longer belong here instead of updating detached nodes. An
    // unchanged subtree never reaches this path and keeps its decorations.
    if (previous.some((record) => record.node.parentNode !== parent)) {
      parent.replaceChildren();
      previous = [];
    }
    const next = [];
    for (let index = 0; index < sources.length; index += 1) {
      const source = sources[index];
      const record = previous[index];
      if (
        record &&
        record.source.nodeType === source.nodeType &&
        record.source.nodeName === source.nodeName
      ) {
        if (!record.source.isEqualNode(source)) {
          if (source.nodeType === Node.ELEMENT_NODE) {
            for (const attribute of record.source.attributes) {
              if (!source.hasAttribute(attribute.name)) {
                record.node.removeAttribute(attribute.name);
              }
            }
            for (const attribute of source.attributes) {
              if (
                record.source.getAttribute(attribute.name) !== attribute.value
              ) {
                record.node.setAttribute(attribute.name, attribute.value);
              }
            }
            record.children = reconcile(record.node, record.children, [
              ...source.childNodes,
            ]);
          } else if (record.node.nodeValue !== source.nodeValue) {
            record.node.nodeValue = source.nodeValue;
          }
          record.source = source;
          sourceByNode.set(record.node, source);
        } else {
          adoptSource(record, source);
        }
        next.push(record);
      } else {
        const node = source.cloneNode(false);
        const children = reconcile(node, [], [...source.childNodes]);
        if (record) record.node.replaceWith(node);
        else parent.append(node);
        sourceByNode.set(node, source);
        next.push({ source, node, children });
      }
    }
    for (const record of previous.slice(sources.length)) record.node.remove();
    return next;
  }

  return {
    sourceAttribute: (node, name) => sourceByNode.get(node)?.getAttribute(name),
    update(rendered, references, previewImages) {
      const sameProjection =
        references === previousReferences &&
        previewImages === previousPreviewImages;
      if (rendered === previousDocument && sameProjection) return [];
      const nextPrefix = rendered.prefix ?? null;
      const reuse =
        sameProjection &&
        active.every((record) => record.node.parentNode === target) &&
        (prefix === nextPrefix || (nextPrefix && rendered.base === prefix));
      const previous = reuse ? active : [...stable, ...active];
      if (!reuse) stable = [];
      const added = parse(
        reuse && prefix === nextPrefix
          ? ''
          : reuse
            ? rendered.addedHtml
            : nextPrefix?.html,
        references,
        previewImages,
      );
      const tail = parse(
        rendered.tailHtml ?? rendered.html,
        references,
        previewImages,
      );
      const next = reconcile(target, previous, [...added, ...tail]);
      for (let index = 0; index < added.length; index++)
        stable.push(next[index]);
      active = next.slice(added.length);
      prefix = nextPrefix;
      previousDocument = rendered;
      previousReferences = references;
      previousPreviewImages = previewImages;
      return [...new Set([...previous, ...next].map((record) => record.node))];
    },
  };
}

function isDeliveredFile(link) {
  return (
    link.origin === window.location.origin &&
    /^\/api\/files\/[A-Za-z0-9_.-]+$/.test(link.pathname)
  );
}

// Where a link leads, read at hover so a growing link costs nothing while it
// streams. The resolved address, not the text, is what a click follows. A
// Markdown title moves here from the native bubble. Text that already spells
// the address leaves nothing to show.
function addressHintContent(link, title) {
  const text = link.textContent.trim();
  if (!title && (text === link.getAttribute('href') || text === link.href)) {
    return '';
  }
  return { title, text: link.href, mono: true, selectable: true };
}

function addressHint(link, dom) {
  const title = dom.sourceAttribute(link, 'title') ?? '';
  return {
    signature: JSON.stringify(['address', title]),
    mount() {
      link.removeAttribute('title');
      const hint = tooltip(link, () => addressHintContent(link, title));
      return () => {
        hint.destroy();
        const current = dom.sourceAttribute(link, 'title');
        if (current !== null && current !== undefined)
          link.setAttribute('title', current);
      };
    },
  };
}

function signedImageFallback(image) {
  const original = image.dataset.originalSrc;
  const filename = image.alt || t('chat.image.alt');
  return {
    signature: JSON.stringify(['image', original, filename]),
    mount() {
      let fallback;
      const link = image.closest('a');
      const replaced =
        link?.firstChild === image && link.childNodes.length === 1
          ? link
          : image;
      function showFallback() {
        if (fallback) return;
        fallback = document.createElement('a');
        fallback.href = original;
        fallback.target = '_blank';
        fallback.rel = 'noopener noreferrer';
        fallback.dataset.imageFallback = filename;
        fallback.setAttribute('aria-haspopup', 'dialog');
        fallback.textContent = t('chat.image.openOriginal', { filename });
        (link ?? image).after(fallback);
        replaced.hidden = true;
      }

      image.addEventListener('error', showFallback);
      if (image.complete && !image.naturalWidth) showFallback();
      return () => {
        image.removeEventListener('error', showFallback);
        if (fallback) {
          fallback.remove();
          replaced.hidden = false;
        }
      };
    },
  };
}

// Svelte action: rendering and decoration share one lifetime, so a streaming
// update only mounts/destroys controls whose own content actually changed.
export function renderMarkdownDom(target, options) {
  const dom = createMarkdownDom(target);
  const decorationsByRoot = new Map();
  let previousOptions;
  let caret;

  let currentReferences;
  function activateReference(event) {
    const link = event.target.closest?.('a[data-session-reference]');
    if (!link || !currentReferences) return;
    event.preventDefault();
    currentReferences.open(link.getAttribute('href'));
  }

  function update(options) {
    if (!currentReferences && options.references)
      target.addEventListener('click', activateReference);
    if (currentReferences && !options.references)
      target.removeEventListener('click', activateReference);
    currentReferences = options.references;
    const changed = dom.update(
      options.document,
      currentReferences,
      options.previewImages,
    );
    // A locale or file-link mode change also refreshes the stable controls.
    const roots =
      previousOptions &&
      [
        'copyLabel',
        'copiedLabel',
        'fileLinks',
        'previewHint',
        'actionsHint',
        'externalLabel',
      ].every((key) => previousOptions[key] === options[key])
        ? changed
        : new Set([...changed, ...target.children]);
    previousOptions = options;
    for (const root of roots) {
      if (root.nodeType !== Node.ELEMENT_NODE || root === caret) continue;
      const decorations = decorationsByRoot.get(root) ?? new Map();
      if (root.parentNode === target) decorateRoot(root, decorations, options);
      else {
        for (const decoration of decorations.values()) decoration.destroy();
        decorations.clear();
      }
      if (decorations.size) decorationsByRoot.set(root, decorations);
      else decorationsByRoot.delete(root);
    }
    if (options.caret) {
      if (!caret) {
        caret = document.createElement('span');
        caret.className = 'streaming-caret';
        caret.setAttribute('aria-hidden', 'true');
      }
      if (target.lastChild !== caret) target.append(caret);
    } else {
      caret?.remove();
    }
  }

  function decorateRoot(root, decorations, options) {
    const {
      document: rendered,
      fileLinks,
      copyLabel,
      copiedLabel,
      previewImages,
    } = options;
    const wanted = new Map();
    if (previewImages) {
      for (const image of root.querySelectorAll('img[data-original-src]')) {
        wanted.set(image, signedImageFallback(image));
      }
    }
    for (const slot of root.querySelectorAll('[data-markdown-code-index]')) {
      const block = rendered.codeBlocks[Number(slot.dataset.markdownCodeIndex)];
      if (!block?.copyable || !block.text) continue;
      wanted.set(slot, {
        signature: block.text,
        copyLabel,
        copiedLabel,
        mount() {
          const button = mount(CopyButton, {
            target: slot,
            props: {
              text: block.text,
              label: copyLabel,
              copiedLabel,
              class: 'msg-code__copy',
            },
          });
          return () => void unmount(button);
        },
      });
    }
    for (const link of root.querySelectorAll(
      'a:not([data-file-external], [data-image-fallback])',
    )) {
      const href = link.getAttribute('href') || '';
      // A link within the page leads nowhere to show; its host owns its hint
      // (Swarm's post, Wiki page and participant references).
      if (href.startsWith('#')) {
        const label = link.dataset.sessionReference;
        if (label)
          wanted.set(link, {
            signature: JSON.stringify(['reference', label]),
            mount: () => {
              const hint = tooltip(link, label);
              return () => hint.destroy();
            },
          });
        continue;
      }
      if (!fileLinks || !isDeliveredFile(link)) {
        wanted.set(link, addressHint(link, dom));
        continue;
      }
      const filename = link.textContent.trim();
      const path = dom.sourceAttribute(link, 'title') ?? '';
      const previewable = /\.html?$/i.test(filename);
      const actionHint = previewable
        ? options.previewHint
        : options.actionsHint;
      const externalLabel = options.externalLabel(filename);
      wanted.set(link, {
        signature: JSON.stringify([
          'file',
          href,
          filename,
          path,
          actionHint,
          externalLabel,
        ]),
        mount() {
          link.dataset.deliveredFile = href;
          link.dataset.fileName = filename;
          link.dataset.filePath = path;
          link.setAttribute('aria-haspopup', 'menu');
          link.removeAttribute('title');
          const pathHint = tooltip(link, {
            text: path,
            mono: true,
            selectable: true,
            rows: [{ value: actionHint, tone: 'muted' }],
          });
          let external;
          let externalHint;
          if (previewable) {
            link.dataset.previewFile = href;
            external = document.createElement('a');
            external.href = href;
            external.target = '_blank';
            external.rel = 'noopener noreferrer';
            external.dataset.fileExternal = '';
            external.dataset.previewFile = href;
            external.dataset.deliveredFile = href;
            external.dataset.fileName = filename;
            external.dataset.filePath = path;
            external.setAttribute('aria-label', externalLabel);
            external.textContent = '↗';
            link.after(external);
            externalHint = tooltip(external, externalLabel);
          }
          return () => {
            pathHint.destroy();
            externalHint?.destroy();
            external?.remove();
            delete link.dataset.deliveredFile;
            delete link.dataset.fileName;
            delete link.dataset.previewFile;
            delete link.dataset.filePath;
            link.removeAttribute('aria-haspopup');
            link.removeAttribute('aria-expanded');
            const title = dom.sourceAttribute(link, 'title');
            if (title !== null && title !== undefined)
              link.setAttribute('title', title);
          };
        },
      });
    }
    for (const [node, decoration] of decorations) {
      const next = wanted.get(node);
      if (
        next &&
        next.signature === decoration.signature &&
        next.copyLabel === decoration.copyLabel &&
        next.copiedLabel === decoration.copiedLabel
      )
        continue;
      decoration.destroy();
      decorations.delete(node);
    }
    for (const [node, decoration] of wanted) {
      if (decorations.has(node)) continue;
      decorations.set(node, {
        signature: decoration.signature,
        copyLabel: decoration.copyLabel,
        copiedLabel: decoration.copiedLabel,
        destroy: decoration.mount(),
      });
    }
  }

  update(options);
  return {
    update,
    destroy() {
      target.removeEventListener('click', activateReference);
      for (const decorations of decorationsByRoot.values()) {
        for (const decoration of decorations.values()) decoration.destroy();
      }
      decorationsByRoot.clear();
    },
  };
}
