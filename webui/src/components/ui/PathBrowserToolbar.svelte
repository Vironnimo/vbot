<script>
  import { t } from '$lib/i18n.js';
  import { isImeComposing } from '$lib/keyboard.js';
  import { isAbsolutePath } from '$lib/pathPicker.js';
  import { tooltip } from '$lib/tooltip.js';
  import Button from './Button.svelte';
  import TextField from './TextField.svelte';
  import ContextMenu from './ContextMenu.svelte';
  import { contextMenuAnchor } from './contextMenu.js';

  let { browser, root, createFile, pathInputId, onFilterKey } = $props();
  let trailElement = $state();

  let menu = $state.raw(null);
  function openActions(event, kind) {
    const items = [];
    let label;
    if (kind === 'new') {
      label = t('pathPicker.new');
      if (browser.canCreate)
        items.push({
          id: 'directory',
          label: t('pathPicker.newFolder'),
          onSelect: () => browser.startCreate('directory'),
        });
      items.push({
        id: 'file',
        label: t('pathPicker.newFile'),
        onSelect: () => browser.startCreate('file'),
      });
    } else {
      label = t('pathPicker.view');
      items.push({
        id: 'hidden',
        label: browser.showHidden
          ? t('pathPicker.hideHidden')
          : t('pathPicker.showHidden'),
        onSelect: () => browser.setShowHidden(!browser.showHidden),
      });
    }
    menu = { ...contextMenuAnchor(event), kind, label, items };
  }

  function handlePathKey(event) {
    if (isImeComposing(event)) return;
    if (event.key === 'Enter') {
      void browser.goToTypedPath();
    } else if (event.key === 'Escape') {
      // The field closes; the dialog stays.
      browser.endPathEdit();
    } else {
      return;
    }
    event.preventDefault();
  }

  // A deep folder's trail shows its end: the folder that is open.
  $effect(() => {
    void browser.crumbs;
    if (trailElement) trailElement.scrollLeft = trailElement.scrollWidth;
  });
</script>

<div class="path-browser__bar">
  <Button
    variant="tertiary"
    icon
    ariaLabel={t('pathPicker.up')}
    tooltip={t('pathPicker.up')}
    disabled={!browser.canGoUp}
    onClick={browser.goUp}
  >
    <svg viewBox="0 0 16 16" width="15" height="15" aria-hidden="true">
      <path
        d="M8 13V3M3.5 7.5 8 3l4.5 4.5"
        fill="none"
        stroke="currentColor"
        stroke-width="1.4"
        stroke-linecap="round"
        stroke-linejoin="round"
      />
    </svg>
  </Button>
  {#if browser.editingPath}
    <TextField
      id={pathInputId}
      variant="modal"
      code
      class="path-browser__path"
      value={browser.pathText}
      ariaLabel={t('pathPicker.pathInput')}
      invalid={Boolean(browser.pathFailure)}
      onInput={browser.setPathText}
      onkeydown={handlePathKey}
      onblur={browser.blurPathEdit}
    />
  {:else}
    <div class="path-browser__address">
      <nav
        bind:this={trailElement}
        class="path-browser__trail"
        aria-label={t('pathPicker.trail')}
      >
        <ol>
          {#if !root}
            <li>
              {#if browser.view === 'places'}
                <span class="path-browser__crumb" aria-current="location"
                  >{t('pathPicker.places')}</span
                >
              {:else}
                <button
                  type="button"
                  class="path-browser__crumb"
                  onclick={() => browser.openPlaces()}
                  >{t('pathPicker.places')}</button
                >
              {/if}
            </li>
          {/if}
          {#each browser.crumbs as crumb, index (crumb.path)}
            <li>
              {#if index === browser.crumbs.length - 1}
                <span
                  class="path-browser__crumb path-browser__crumb--path"
                  aria-current="location">{crumb.label}</span
                >
              {:else}
                <button
                  type="button"
                  class="path-browser__crumb path-browser__crumb--path"
                  onclick={() => browser.openFolder(crumb.path)}
                  >{crumb.label}</button
                >
              {/if}
            </li>
          {/each}
        </ol>
      </nav>
      <!-- The trail's free space, as in an address bar. -->
      <button
        type="button"
        tabindex="-1"
        class="path-browser__type-path"
        aria-label={t('pathPicker.editPath')}
        use:tooltip={{ text: t('pathPicker.editPathHint') }}
        onclick={() => browser.startPathEdit()}
      ></button>
    </div>
  {/if}
  <Button
    variant="tertiary"
    icon
    ariaLabel={t('pathPicker.refresh')}
    tooltip={t('pathPicker.refresh')}
    disabled={browser.status === 'loading'}
    onClick={browser.refresh}
  >
    <svg viewBox="0 0 16 16" width="15" height="15" aria-hidden="true">
      <path
        d="M13 8a5 5 0 1 1-1.46-3.54M13 2.5v2.5h-2.5"
        fill="none"
        stroke="currentColor"
        stroke-width="1.4"
        stroke-linecap="round"
        stroke-linejoin="round"
      />
    </svg>
  </Button>
</div>
{#if browser.editingPath && browser.pathFailure}
  <p class="path-browser__error" role="alert">
    {browser.pathFailure}
  </p>
{/if}

{#if browser.view === 'folder'}
  <div class="path-browser__tools">
    <TextField
      variant="modal"
      class="path-browser__filter"
      value={browser.filter}
      placeholder={t('pathPicker.filterPlaceholder')}
      ariaLabel={t('pathPicker.filter')}
      disabled={!browser.folderReady}
      onInput={(next, event) => {
        // A path typed or pasted here is one to go to.
        if (isAbsolutePath(next.trim(), browser.separator)) {
          event.currentTarget.value = browser.filter;
          browser.startPathEdit(next.trim());
          return;
        }
        browser.setFilter(next);
      }}
      onkeydown={onFilterKey}
    />
    {#if createFile || browser.canCreate}
      <Button
        variant="secondary"
        ariaLabel={createFile ? t('pathPicker.new') : t('pathPicker.newFolder')}
        aria-haspopup={createFile ? 'menu' : undefined}
        aria-expanded={createFile ? menu?.kind === 'new' : undefined}
        disabled={!browser.folderReady || Boolean(browser.creating)}
        onClick={(event) =>
          createFile
            ? openActions(event, 'new')
            : browser.startCreate('directory')}
      >
        <svg
          width="15"
          height="15"
          viewBox="0 0 16 16"
          fill="none"
          stroke="currentColor"
          stroke-width="1.5"
          aria-hidden="true"><path d="M8 3v10M3 8h10" /></svg
        >
        {createFile ? t('pathPicker.new') : t('pathPicker.newFolder')}
      </Button>
    {/if}
    <Button
      variant="tertiary"
      icon
      ariaLabel={t('pathPicker.view')}
      tooltip={t('pathPicker.view')}
      aria-haspopup="menu"
      aria-expanded={menu?.kind === 'view'}
      onClick={(event) => openActions(event, 'view')}
    >
      <svg
        width="16"
        height="16"
        viewBox="0 0 16 16"
        fill="none"
        stroke="currentColor"
        stroke-width="1.4"
        aria-hidden="true"
        ><path d="M2 5h4m3 0h5M2 11h7m3 0h2" /><circle
          cx="7.5"
          cy="5"
          r="1.5"
        /><circle cx="10.5" cy="11" r="1.5" /></svg
      >
    </Button>
  </div>
{/if}

<ContextMenu {menu} onClose={() => (menu = null)} />

<style>
  /* As tall as the path field, so typing a path moves nothing below. */
  .path-browser__bar {
    display: flex;
    min-width: 0;
    min-height: 34px;
    align-items: center;
    gap: 6px;
  }

  .path-browser__address {
    display: flex;
    min-width: 0;
    flex: 1;
    align-self: stretch;
  }

  .path-browser__trail {
    display: flex;
    min-width: 0;
    flex: 0 1 auto;
    align-items: center;
    overflow-x: auto;
  }

  .path-browser__type-path {
    min-width: 24px;
    flex: 1;
    padding: 0;
    border: 0;
    border-radius: var(--r-sm);
    background: transparent;
    cursor: text;
  }

  .path-browser__type-path:hover {
    background: var(--surface-3);
  }

  .path-browser__bar :global(.path-browser__path) {
    min-width: 0;
    flex: 1;
  }

  .path-browser__trail ol {
    display: flex;
    align-items: center;
    margin: 0;
    padding: 0;
    list-style: none;
    white-space: nowrap;
  }

  .path-browser__trail li + li::before {
    padding: 0 2px;
    color: var(--text-faint);
    content: '/';
  }

  .path-browser__crumb {
    padding: 3px 5px;
    border: 0;
    border-radius: var(--r-sm);
    color: var(--text-med);
    background: transparent;
    font-size: var(--fs-body-sm);
  }

  .path-browser__crumb--path {
    font-family: var(--font-mono);
    font-size: var(--fs-mono-body);
  }

  button.path-browser__crumb:hover {
    color: var(--text-hi);
    background: var(--surface-3);
  }

  span.path-browser__crumb {
    color: var(--text-hi);
  }

  .path-browser__tools {
    display: flex;
    align-items: center;
    flex-wrap: wrap;
    gap: 6px;
  }
  .path-browser__tools :global(.path-browser__filter) {
    min-width: 9ch;
    flex: 1;
  }
</style>
