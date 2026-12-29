import { mount, unmount } from 'svelte';
import DeliveredFile from './DeliveredFile.svelte';
import UnavailableFile from './UnavailableFile.svelte';
import { prepareMarkdownLinks, installMarkdownLinks } from './markdownLinks.js';
import { tooltip } from '$lib/tooltip.js';
import CopyButton from '../ui/CopyButton.svelte';

// Reserved local fragments in Assistant Markdown only describe an inert
// placeholder. Keep them out of signed previews and ordinary user Markdown.
const missingFiles = new Map([
  ['#vbot:file-unavailable', { kind: 'file', error: 'unavailable' }],
  ['#vbot:image-unavailable', { kind: 'image', error: 'unavailable' }],
  ['#vbot:file-too-large', { kind: 'file', error: 'too_large' }],
]);

// A paragraph may contain several lines separated by Markdown hard breaks.
// A missing image belongs in a card only when its line contains no prose.
function aloneOnLine(node) {
  do {
    for (const direction of ['previousSibling', 'nextSibling']) {
      for (
        let sibling = node[direction];
        sibling;
        sibling = sibling[direction]
      ) {
        if (sibling.localName === 'br') break;
        if (sibling.nodeType !== Node.TEXT_NODE || sibling.textContent.trim())
          return false;
      }
    }
    node = node.parentElement;
  } while (node?.matches('strong, em, s'));
  return true;
}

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
  let previousFileLinks;
  let showPlaceholders;
  let files;
  const sourceByNode = new WeakMap();

  function parse(html, references, fileLinks) {
    if (!html) return [];
    const template = document.createElement('template');
    template.innerHTML = html;
    references?.decorate(template.content);
    files = prepareMarkdownLinks(template.content, fileLinks ?? []);
    // Only the inert template sees Markdown href/src values. DeliveredFile
    // owns the preview transfer, playback, focus and controls as one unit.
    if (files.size || showPlaceholders) {
      for (const node of template.content.querySelectorAll(
        'a[href], img[src]',
      )) {
        const image = node.localName === 'img';
        const url = node.getAttribute(image ? 'src' : 'href');
        const file =
          files.get(url) ?? (showPlaceholders && missingFiles.get(url));
        if (!file || !template.content.contains(node)) continue;
        const slot = template.ownerDocument.createElement('span');
        slot.dataset.delivery = url;
        slot.dataset.label = image ? node.alt : node.textContent.trim();
        const target = node.closest('a') ?? node;
        if (
          file.error
            ? aloneOnLine(target)
            : image || target.parentElement?.childNodes.length === 1
        )
          slot.dataset.card = '';
        target.replaceWith(slot);
      }
    }
    return [...template.content.childNodes];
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
    fileFor: (slot) =>
      files.get(slot.dataset.delivery) ??
      missingFiles.get(slot.dataset.delivery),
    sourceAttribute: (node, name) => sourceByNode.get(node)?.getAttribute(name),
    update(rendered, references, fileLinks, placeholders) {
      const sameProjection =
        references === previousReferences &&
        fileLinks === previousFileLinks &&
        placeholders === showPlaceholders;
      if (rendered === previousDocument && sameProjection) return [];
      showPlaceholders = placeholders;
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
        fileLinks,
      );
      const tail = parse(
        rendered.tailHtml ?? rendered.html,
        references,
        fileLinks,
      );
      const next = reconcile(target, previous, [...added, ...tail]);
      for (let index = 0; index < added.length; index++)
        stable.push(next[index]);
      active = next.slice(added.length);
      prefix = nextPrefix;
      previousDocument = rendered;
      previousReferences = references;
      previousFileLinks = fileLinks;
      return [...new Set([...previous, ...next].map((record) => record.node))];
    },
  };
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

// Svelte action: rendering and decoration share one lifetime, so a streaming
// update only mounts/destroys controls whose own content actually changed.
export function renderMarkdownDom(target, options) {
  const dom = createMarkdownDom(target);
  const removeLinks = installMarkdownLinks(target);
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
      options.fileLinks,
      options.placeholders,
    );
    // A locale or file-link mode change also refreshes the stable controls.
    const roots =
      previousOptions &&
      ['copyLabel', 'copiedLabel', 'fileLinks'].every(
        (key) => previousOptions[key] === options[key],
      )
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
    const { document: rendered, copyLabel, copiedLabel } = options;
    const wanted = new Map();
    for (const slot of root.querySelectorAll('[data-delivery]')) {
      const file = dom.fileFor(slot);
      if (!file) continue;
      const label = slot.dataset.label;
      const card = slot.hasAttribute('data-card');
      wanted.set(slot, {
        signature: JSON.stringify([file, label, card]),
        mount() {
          const widget = mount(file.error ? UnavailableFile : DeliveredFile, {
            target: slot,
            context: options.context,
            props: { file, label, card },
          });
          return () => void unmount(widget);
        },
      });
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
    for (const link of root.querySelectorAll('a[href]')) {
      if (link.closest('[data-delivery]')) continue;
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
      wanted.set(link, addressHint(link, dom));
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
      removeLinks();
      target.removeEventListener('click', activateReference);
      for (const decorations of decorationsByRoot.values()) {
        for (const decoration of decorations.values()) decoration.destroy();
      }
      decorationsByRoot.clear();
    },
  };
}
