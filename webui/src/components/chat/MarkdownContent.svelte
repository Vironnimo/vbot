<script>
  import { getAllContexts, getContext } from 'svelte';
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
    fileLinks = null,
    placeholders = false,
  } = $props();

  const context = getAllContexts();
  const getReferences = getContext('sessionMarkdownReferences');
  const message = $derived(
    !reasoning && className.split(/\s+/).includes('msg-markdown'),
  );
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
    context,
    fileLinks: message ? fileLinks : null,
    placeholders: message && placeholders,
    references: message ? getReferences?.() : null,
    copyLabel: t('chat.copyCode'),
    copiedLabel: t('chat.codeCopied'),
    caret,
  }}
></div>
