<script>
  import { readTextPreview } from '$lib/api.js';
  import { t } from '$lib/i18n.js';
  import { markdownHeadingLine } from '$lib/markdown.js';
  import { fileLocationSuffix } from '$lib/mediaUrls.js';
  import { tooltip } from '$lib/tooltip.js';
  import Banner from '../ui/Banner.svelte';
  import Button from '../ui/Button.svelte';
  import EmptyState from '../ui/EmptyState.svelte';

  let { file, active = true, onDownload, workspaceActions } = $props();
  let reload = $state(0);
  let failed = $state(false);
  let page = $state.raw(null);
  let viewport = $state(null);

  // Keep the number of DOM nodes bounded even in a file of blank lines.
  const MAX_LINES = 2000;
  function pageFor({ text, truncated }, line, heading) {
    const target = heading
      ? markdownHeadingLine(text, heading, truncated)
      : line;
    const lines = text.split(/\r\n?|\n/);
    if (lines.at(-1) === '') lines.pop();
    const missing = heading ? !target : target > lines.length;
    const start =
      target && !missing
        ? Math.max(
            0,
            Math.min(target - 1 - MAX_LINES / 2, lines.length - MAX_LINES),
          )
        : 0;
    return {
      start,
      target,
      lines: lines.slice(start, start + MAX_LINES),
      missing,
      truncated: truncated || lines.length > MAX_LINES,
    };
  }

  $effect(() => {
    reload;
    const { url, line, heading } = file;
    const controller = new AbortController();
    page = null;
    failed = false;
    readTextPreview(url, { signal: controller.signal }).then(
      (data) => {
        if (!controller.signal.aborted) page = pageFor(data, line, heading);
      },
      () => {
        if (!controller.signal.aborted) failed = true;
      },
    );
    return () => controller.abort();
  });

  $effect(() => {
    if (!active || !page || !viewport) return;
    // Scroll this pane only. scrollIntoView can move the Chat around it.
    const target = viewport.querySelector('[aria-current]');
    if (target) {
      viewport.scrollTop =
        target.offsetTop - (viewport.clientHeight - target.offsetHeight) / 2;
    }
  });
</script>

<div class="text-preview" hidden={!active}>
  <div class="text-preview__toolbar">
    <span
      class="text-preview__filename"
      use:tooltip={{
        text: file.path || file.filename,
        mono: true,
        selectable: true,
      }}
    >
      {file.filename}{fileLocationSuffix(file)}
    </span>
    <Button
      variant="tertiary"
      icon
      ariaLabel={t('preview.download')}
      tooltip={t('preview.download')}
      onClick={() => onDownload(file)}
    >
      <svg
        width="16"
        height="16"
        viewBox="0 0 24 24"
        fill="none"
        stroke="currentColor"
        stroke-width="1.6"
        aria-hidden="true"
      >
        <path d="M12 3v12m-5-5 5 5 5-5M4 16v5h16v-5" />
      </svg>
    </Button>
    {#if !file.attachment}
      <Button
        variant="tertiary"
        icon
        ariaLabel={t('preview.reload')}
        tooltip={t('preview.reload')}
        onClick={() => reload++}
      >
        <svg
          width="16"
          height="16"
          viewBox="0 0 24 24"
          fill="none"
          stroke="currentColor"
          stroke-width="1.6"
          aria-hidden="true"
        >
          <path d="M20 11a8 8 0 1 0-2 6M20 4v7h-7" />
        </svg>
      </Button>
    {/if}
    {@render workspaceActions?.()}
  </div>
  {#if failed}
    <Banner variant="error" role="alert" class="text-preview__feedback">
      {t('preview.textUnavailable')}
      <Button onClick={() => reload++}>{t('common.retry')}</Button>
    </Banner>
  {:else if !page}
    <Banner role="status" class="text-preview__feedback"
      >{t('preview.loading')}</Banner
    >
  {:else if !page.lines.length}
    <EmptyState fill role="status" title={t('preview.textEmpty')} />
  {:else}
    {#if page.missing}
      <Banner variant="warn" role="status" class="text-preview__feedback">
        {file.heading
          ? t('preview.textMissingHeading', { heading: file.heading })
          : t('preview.textMissingLine', { line: file.line })}
      </Banner>
    {:else if page.truncated}
      <Banner role="status" class="text-preview__feedback">
        {t('preview.textPartial')}
      </Banner>
    {/if}
    <!-- svelte-ignore a11y_no_noninteractive_tabindex (Scrollable code must be keyboard-accessible.) -->
    <div
      bind:this={viewport}
      class="text-preview__viewport"
      role="region"
      aria-label={file.filename}
      tabindex="0"
    >
      <div class="text-preview__lines">
        {#each page.lines as text, index (index)}
          {@const number = page.start + index + 1}
          <div
            class="text-preview__line"
            aria-current={number === page.target ? 'location' : undefined}
            data-line={number}
          >
            {text}
          </div>
        {/each}
      </div>
    </div>
  {/if}
</div>

<style>
  .text-preview {
    display: flex;
    flex-direction: column;
    flex: 1;
    min-width: 0;
    min-height: 0;
    background: var(--bg);
  }
  .text-preview[hidden] {
    display: none;
  }
  .text-preview__toolbar {
    display: flex;
    align-items: center;
    gap: 6px;
    min-height: 42px;
    padding: 4px 12px;
    background: var(--surface);
    border-bottom: 1px solid var(--border);
  }
  .text-preview__filename {
    flex: 1;
    overflow: hidden;
    text-overflow: ellipsis;
    white-space: nowrap;
    font: var(--fs-mono-xs) var(--font-mono);
    color: var(--text-hi);
  }
  :global(.text-preview__feedback) {
    margin: 10px;
  }
  .text-preview__viewport {
    position: relative;
    overflow: auto;
    overscroll-behavior: contain;
    flex: 1;
  }
  .text-preview__lines {
    width: max-content;
    min-width: 100%;
    padding-block: 12px;
    font: var(--fs-mono-body)/1.65 var(--font-mono);
    color: var(--text-body);
    tab-size: 4;
  }
  .text-preview__line {
    padding-right: 12px;
    white-space: pre;
  }
  .text-preview__line::before {
    content: attr(data-line);
    display: inline-block;
    width: 7ch;
    padding-right: 1.5ch;
    margin-right: 1.5ch;
    text-align: right;
    color: var(--text-lo);
    border-right: 1px solid var(--border);
    user-select: none;
  }
  .text-preview__line[aria-current] {
    background: var(--accent-12);
    color: var(--text-hi);
  }
  .text-preview__line[aria-current]::before {
    color: var(--accent);
    border-color: var(--accent);
  }
</style>
