<script>
  import { getContext } from 'svelte';
  import { t } from '$lib/i18n.js';
  import {
    renderMarkdownDocument,
    createMarkdownStreamRenderer,
    renderReasoningMarkdownDocument,
    reasoningMarkdownSource,
  } from '$lib/markdown.js';
  import { renderMarkdownDom } from './markdownDom.js';

  let {
    source = '',
    streaming = false,
    reasoning = false,
    caret = false,
    class: className = '',
    contentId = undefined,
    previewImages = false,
  } = $props();

  const getReferences = getContext('sessionMarkdownReferences');
  const message = $derived(
    !reasoning && className.split(/\s+/).includes('msg-markdown'),
  );
  const externalLabel = (filename) => t('preview.openExternal', { filename });
  let streamRenderer;
  let renderedDocument = $derived.by(() => {
    const options = { plainLanguageLabel: t('chat.codeLanguagePlain') };
    if (streaming) {
      streamRenderer ??= createMarkdownStreamRenderer();
      return streamRenderer(
        reasoning ? reasoningMarkdownSource(source) : source,
        options,
      );
    }
    streamRenderer = null;
    return reasoning
      ? renderReasoningMarkdownDocument(source, options)
      : renderMarkdownDocument(source, options);
  });
</script>

<div
  class={className}
  data-timeline-content-id={contentId}
  use:renderMarkdownDom={{
    document: renderedDocument,
    fileLinks: message,
    references: message ? getReferences?.() : null,
    previewImages,
    copyLabel: t('chat.copyCode'),
    copiedLabel: t('chat.codeCopied'),
    previewHint: t('chat.fileLink.previewHint'),
    actionsHint: t('chat.fileLink.actionsHint'),
    externalLabel,
    caret,
  }}
></div>

<style>
  :global(.msg-markdown a[data-file-external]) {
    display: inline;
    margin-left: 0.25em;
    color: var(--text-med);
    text-decoration: none;
    font: inherit;
    vertical-align: baseline;
  }
  :global(.msg-markdown a[data-file-external]:hover),
  :global(.msg-markdown a[data-file-external]:focus-visible) {
    color: var(--text-hi);
    opacity: 1;
  }
</style>
