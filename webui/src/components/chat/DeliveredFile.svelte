<script>
  import { getContext } from 'svelte';
  import { showInExplorer } from '$lib/desktopBridge.js';
  import { t } from '$lib/i18n.js';
  import { imagePreviewUrl, fileLocationSuffix } from '$lib/mediaUrls.js';
  import { mountHold } from '$lib/mountHold.js';
  import { tooltip } from '$lib/tooltip.js';
  import AudioPlayer from '../ui/AudioPlayer.svelte';
  import Button from '../ui/Button.svelte';
  import ContextMenu from '../ui/ContextMenu.svelte';
  import CopyButton from '../ui/CopyButton.svelte';
  import { contextMenuAnchor, isContextMenuKey } from '../ui/contextMenu.js';
  import {
    copyFileText,
    openFile,
    selectedFileText,
  } from './deliveredFiles.js';

  let { file, label, card } = $props();
  const chat = getContext('chatFiles');
  const desktopCapabilities = getContext('desktopCapabilities');
  const hold = mountHold();
  let menu = $state.raw(null);
  let failed = $state(false);
  let video = $state();
  let audio = $state();
  let playing = $state(false);
  const player = $derived(['audio', 'video'].includes(file.kind));
  const media = $derived(player || file.kind === 'image');
  const sidePreview = $derived(
    ['html', 'text'].includes(file.kind) || Boolean(file.line),
  );
  const preview = $derived(
    media ? chat?.showMedia : sidePreview && chat?.onPreviewFile,
  );
  const path = $derived(file.attachment ? '' : file.path);
  const canReveal = $derived(
    !file.remote &&
      /^[a-z]:\\/i.test(path) &&
      desktopCapabilities?.()?.showInExplorer === true,
  );
  const suffix = $derived(fileLocationSuffix(file));
  const name = $derived(file.filename + suffix);
  const status = $derived(
    file.attachment
      ? t('chat.fileLink.attachment')
      : file.remote
        ? t('chat.fileLink.remote')
        : t('chat.fileLink.live'),
  );
  const hint = $derived({
    title: status,
    text: (path || file.filename) + suffix,
    mono: true,
    selectable: true,
    rows: [
      {
        value: preview
          ? t('chat.fileLink.previewHint')
          : t('chat.fileLink.actionsHint'),
        tone: 'muted',
      },
    ],
  });
  const actions = $derived(
    t('preview.fileActions', { filename: file.filename }),
  );

  $effect(() => {
    if (playing && video) return hold(video);
  });

  $effect(() => {
    if (chat?.active === false) menu = null;
  });

  function download() {
    openFile(file, chat?.onToast, true);
  }
  function browser() {
    openFile(file, chat?.onToast);
  }
  async function reveal() {
    if (!canReveal) return;
    try {
      await showInExplorer(path);
    } catch {
      chat?.onToast?.({
        title: t('chat.fileLink.explorerFailed'),
        variant: 'error',
      });
    }
  }
  function showPreview() {
    video?.pause();
    audio?.pause();
    preview(file, download);
  }
  function activate(event) {
    if (event.metaKey || event.ctrlKey || event.shiftKey || event.altKey)
      return;
    event.preventDefault();
    if (preview) showPreview();
    else if (file.kind === 'file') download();
    else browser();
  }

  function showMenu(event) {
    event.preventDefault();
    if (event.type === 'click' && menu) {
      menu = null;
      return;
    }
    const group = event.currentTarget.closest('.file-link');
    const text = selectedFileText(group);
    const items = [];
    if (preview)
      items.push({
        id: 'preview',
        label: t('split.showPreview'),
        onSelect: showPreview,
      });
    if (file.kind !== 'file')
      items.push({
        id: 'browser',
        label: t('preview.openBrowser'),
        onSelect: browser,
      });
    items.push({
      id: 'download',
      label: t('preview.download'),
      onSelect: download,
    });
    if (canReveal)
      items.push({
        id: 'explorer',
        label: t('chat.fileLink.showInExplorer'),
        onSelect: reveal,
      });
    function copy(id, label, value, isPath = false) {
      items.push({
        id,
        label,
        group: 'copy',
        onSelect: () => copyFileText(value, chat?.onToast, isPath),
      });
    }
    if (text) copy('selection', t('chat.fileLink.copySelection'), text);
    copy('name', t('chat.fileLink.copyName'), file.filename);
    if (path) {
      copy('path', t('files.copyPath'), path, true);
      if (file.line)
        copy('line', t('chat.fileLink.copyLine'), path + suffix, true);
      if (file.heading)
        copy('heading', t('chat.fileLink.copyHeading'), path + suffix, true);
    }
    menu = {
      ...contextMenuAnchor(event),
      toggleButton: group.querySelector('.file-menu'),
      returnFocus:
        event.target.closest('a,button,video') ??
        event.currentTarget.querySelector('a'),
      label: actions,
      items,
    };
  }
</script>

<!-- The file group delegates keyboard and pointer menus for its controls. -->
<!-- svelte-ignore a11y_no_noninteractive_element_interactions -->
<span
  class="file-link"
  class:card={card || player}
  class:player
  role="group"
  aria-label={status}
  oncontextmenu={showMenu}
  onkeydown={(event) => {
    if (isContextMenuKey(event)) showMenu(event);
  }}
>
  {#if file.kind === 'image' && card}
    <a
      class="image"
      href={file.url}
      target="_blank"
      rel="noopener noreferrer"
      aria-haspopup="dialog"
      onclick={activate}
    >
      <img
        src={imagePreviewUrl(file.url, 640)}
        alt={label || file.filename}
        hidden={failed}
        onerror={() => (failed = true)}
      />
      {#if failed}
        <span data-image-fallback
          >{t('chat.image.openOriginal', { filename: file.filename })}</span
        >
      {/if}
    </a>
  {:else if file.kind === 'audio'}
    <AudioPlayer
      bind:this={audio}
      src={file.url}
      ariaLabel={file.filename}
      onDownload={download}
    />
  {:else if file.kind === 'video'}
    {#if failed}
      <span role="status">{t('chat.toolMedia.videoUnavailable')}</span>
    {:else}
      <!-- Delivered videos have no separate caption track. -->
      <!-- svelte-ignore a11y_media_has_caption -->
      <video
        bind:this={video}
        src={file.url}
        controls
        playsinline
        preload="metadata"
        aria-label={file.filename}
        onplay={() => (playing = true)}
        onpause={() => (playing = false)}
        onerror={() => (failed = true)}
      ></video>
    {/if}
  {/if}
  <span class="file-row">
    <span class="title">
      <a
        href={file.url}
        target="_blank"
        rel="noopener noreferrer"
        data-delivered-file
        use:tooltip={hint}
        onclick={activate}
        >{label && (file.heading || label !== file.filename) ? label : name}</a
      >
      {#if card || player}
        <span class="detail">
          {#if label && label !== name && label !== file.filename}<bdi
              >{name}</bdi
            > ·&#32;{/if}{status}
        </span>
      {/if}
    </span>
    {#if (card || player) && file.kind !== 'audio'}
      <Button
        variant="tertiary"
        icon
        ariaLabel={t('chat.fileLink.download', { filename: file.filename })}
        tooltip={t('preview.download')}
        onClick={download}
      >
        <svg viewBox="0 0 24 24" aria-hidden="true"
          ><path d="M12 3v12m-5-5 5 5 5-5M4 15v5h16v-5" /></svg
        >
      </Button>
    {/if}
    <Button
      variant="tertiary"
      icon
      class="file-menu"
      aria-haspopup="menu"
      aria-expanded={Boolean(menu)}
      ariaLabel={actions}
      tooltip={actions}
      onClick={showMenu}
    >
      <svg viewBox="0 0 24 24" aria-hidden="true">
        {#if card || player}
          <path d="M5 12h.1m6.9 0h.1m6.9 0h.1" stroke-width="4" />
        {:else}
          <path d="m6 9 6 6 6-6" stroke-width="2.2" />
        {/if}
      </svg>
    </Button>
  </span>
  {#if path && (card || player)}
    <span class="file-location">
      <bdi dir="ltr">{path}</bdi>
      {#if canReveal}
        <Button
          variant="tertiary"
          icon
          ariaLabel={t('chat.fileLink.showInExplorer')}
          tooltip={t('chat.fileLink.showInExplorer')}
          onClick={reveal}
        >
          <svg viewBox="0 0 24 24" aria-hidden="true">
            <path
              d="M3 7V5a1 1 0 0 1 1-1h5l3 3h8a1 1 0 0 1 1 1v10a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V7Zm0 3h18"
            />
          </svg>
        </Button>
      {/if}
      <CopyButton
        text={path}
        label={t('files.copyPath')}
        copiedLabel={t('files.pathCopied')}
        onCopyError={() =>
          chat?.onToast?.({
            title: t('files.pathCopyFailed'),
            variant: 'error',
          })}
      />
    </span>
  {/if}
</span>
<ContextMenu {menu} onClose={() => (menu = null)} />

<style>
  .file-link.card {
    display: flex;
    flex-direction: column;
    gap: 6px;
    max-width: 100%;
    width: fit-content;
    margin: 0.35em 0;
    padding: 6px;
    background: var(--surface);
    border: 1px solid var(--border-2);
    border-radius: var(--r-md);
  }
  .file-link.player {
    width: min(100%, 520px);
  }
  .card .file-row,
  .file-location {
    display: flex;
    gap: 4px;
    align-items: center;
    padding-left: 6px;
  }
  .file-location {
    color: var(--text-med);
    padding-top: 4px;
    border-top: 1px solid var(--border-2);
  }
  .file-location bdi {
    flex: 1;
    min-width: 0;
    font-family: var(--font-mono);
    font-size: var(--fs-mono-xs);
    white-space: pre-wrap;
    overflow-wrap: anywhere;
    user-select: text;
  }
  .card .title {
    flex: 1;
    min-width: 0;
    overflow-wrap: anywhere;
    margin-right: 12px;
  }
  .card .title a {
    font-weight: 500;
    text-decoration: none;
  }
  .detail {
    color: var(--text-med);
    user-select: none;
    font-size: var(--fs-body-sm);
    display: block;
  }
  .image img {
    display: block;
    margin: 0;
  }
  .image img[hidden] {
    display: none;
  }
  video {
    max-width: 100%;
    max-height: 320px;
    border-radius: var(--r-sm);
  }
  .file-link:not(.card) :global(.file-menu) {
    vertical-align: middle;
    min-height: 0;
    width: 1.4em;
    height: 1.4em;
    padding: 0;
    margin-left: 0.15em;
  }
  @media (hover: hover) and (pointer: fine) {
    .file-link:not(.card) :global(.file-menu) {
      margin-left: 0;
      width: 1em;
      min-width: 0;
      vertical-align: -0.3em;
    }
    .file-link:not(.card) svg {
      width: 1em;
    }
  }
  svg {
    width: 16px;
    height: 16px;
    stroke: currentColor;
    fill: none;
    stroke-width: 1.8;
    stroke-linecap: round;
    stroke-linejoin: round;
  }
</style>
