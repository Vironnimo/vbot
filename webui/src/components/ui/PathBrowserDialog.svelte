<script>
  // Browse dialog of PathField: walks the vBot server's folders through
  // `listDirectory` (filesystem.list params and result), one directory at a
  // time. Without a `root` it starts at the places (filesystem roots, home,
  // and the shortcuts `loadShortcuts` returns) and chooses absolute paths in
  // the server's own separators; with a `root` it never leaves that folder
  // and chooses paths relative to it. It opens at the nearest folder of
  // `value` that lists (the value itself or an ancestor, highlighting the
  // entry it came from), or of `startPath` when the value names none.
  //
  // Collection fields support desktop range and additive selection within a folder.
  // Double click or Enter opens a directory. Its trailing arrow also opens it
  // with a single click. Navigation, filtering and creation stay in the same dialog.
  // The dialog is moved to <body> before it renders, so the form dialog it
  // may open from neither styles nor submits it; Modal keeps only the newest
  // dialog answering Escape and Tab.
  import { onDestroy, onMount, tick } from 'svelte';

  import { portal } from '$lib/dropdownPanel.js';
  import { t } from '$lib/i18n.js';
  import { tooltip } from '$lib/tooltip.js';
  import { toNativePath } from '$lib/pathPicker.js';
  import { createPathBrowser } from './pathBrowser.svelte.js';
  import PathBrowserToolbar from './PathBrowserToolbar.svelte';
  import PathBrowserRows from './PathBrowserRows.svelte';
  import Button from './Button.svelte';
  import Modal from './Modal.svelte';
  import TextField from './TextField.svelte';
  import { isImeComposing } from '$lib/keyboard.js';

  const noop = () => {};
  const componentId = $props.id();

  let {
    mode = 'directory',
    root = '',
    value = '',
    startPath = '',
    pathSyntax,
    listDirectory,
    createDirectory = null,
    createFile = null,
    multiple = false,
    rememberLocation = '',
    loadShortcuts = null,
    onSelect = noop,
    onClose = noop,
  } = $props();

  let portaled = $state(false);
  let listElement = $state();
  let initialFocusDone = false;
  const browser = createPathBrowser(
    {
      get mode() {
        return mode;
      },
      get root() {
        return root;
      },
      get value() {
        return value;
      },
      get startPath() {
        return startPath;
      },
      get pathSyntax() {
        return pathSyntax;
      },
      get listDirectory() {
        return listDirectory;
      },
      get multiple() {
        return multiple;
      },
      get rememberLocation() {
        return rememberLocation;
      },
      get createFile() {
        return createFile;
      },
      get createDirectory() {
        return createDirectory;
      },
      get loadShortcuts() {
        return loadShortcuts;
      },
      get onSelect() {
        return onSelect;
      },
    },
    {
      focusList,
      revealActive,
      onEditPath: focusPathInput,
      onEditNewName: focusNewName,
    },
  );
  onDestroy(() => browser.dispose());

  function focusPathInput(text) {
    void tick().then(() => {
      const input = document.getElementById(pathInputId);
      input?.focus();
      if (text === null) input?.select();
      else input?.setSelectionRange(text.length, text.length);
    });
  }

  function focusNewName() {
    void tick().then(() => {
      const input = document.getElementById(newNameId);
      input?.focus();
      input?.select();
    });
  }

  const rowId = (index) => `${componentId}-row-${index}`;
  const pathInputId = `${componentId}-path`;
  const newNameId = `${componentId}-new-name`;

  // Navigation replaces the row or crumb that was clicked, which would drop
  // keyboard focus to the page: the list takes it, so arrow keys and
  // Backspace keep working. The filter keeps it while the user types there.
  function focusList() {
    const focused = listElement?.ownerDocument.activeElement;
    if (focused?.classList.contains('path-browser__filter')) return;
    listElement?.focus();
  }

  function handleNewNameKey(event) {
    if (isImeComposing(event) || browser.createBusy) return;
    if (event.key === 'Enter') {
      void browser.create();
    } else if (event.key === 'Escape') {
      // The row closes; the dialog stays.
      browser.cancelCreate();
    } else {
      return;
    }
    event.preventDefault();
  }

  // Shortcuts anywhere in the dialog's body, as in desktop file dialogs.
  function handleBodyKey(event) {
    if (isImeComposing(event) || event.defaultPrevented) return;
    const command = event.ctrlKey || event.metaKey;
    if (event.key === 'F5' && !command && !event.altKey) {
      browser.refresh();
    } else if (command && !event.altKey && event.key.toLowerCase() === 'l') {
      browser.startPathEdit();
    } else if (event.altKey && !command && event.key === 'ArrowUp') {
      browser.goUp();
    } else {
      return;
    }
    event.preventDefault();
  }

  async function revealActive() {
    await tick();
    const index = browser.rows.findIndex(
      (row) => row.key === browser.activeKey,
    );
    if (index >= 0) {
      document
        .getElementById(rowId(index))
        ?.scrollIntoView?.({ block: 'nearest' });
    }
  }

  // Keys shared by the filter field and the list.
  function handleNavigationKey(event, { inList = false } = {}) {
    if (event.altKey || isImeComposing(event)) return;
    const command = event.ctrlKey || event.metaKey;
    const activeRow = browser.rows[browser.activeIndex];
    if (inList && multiple && command && event.key.toLowerCase() === 'a') {
      browser.selectAll();
      event.preventDefault();
      return;
    }
    if (
      command &&
      !(inList && multiple && ['ArrowUp', 'ArrowDown', ' '].includes(event.key))
    )
      return;
    const movement = { extend: multiple && event.shiftKey, focusOnly: command };
    switch (event.key) {
      case 'ArrowDown':
      case 'ArrowUp':
        browser.moveActive(event.key === 'ArrowDown' ? 1 : -1, movement);
        break;
      case 'Home':
      case 'End':
        if (!inList) return;
        browser.moveActive(event.key === 'End' ? 1 : -1, {
          edge: true,
          ...movement,
        });
        break;
      case ' ':
        if (!inList || !multiple || !activeRow?.entry) return;
        browser.mark(activeRow, { toggle: true });
        break;
      case 'Enter':
        // Ctrl+Arrow moves focus without changing the confirmed selection.
        if (
          multiple &&
          (browser.selectedPaths.length > 1 ||
            (browser.selectedPaths.length && activeRow?.entry?.kind === 'file'))
        ) {
          browser.choose();
        } else if (activeRow) {
          browser.open(activeRow);
        } else if (!browser.filter.trim() && browser.chosenPath !== null) {
          // A filter without matches chooses nothing.
          browser.choose();
        } else {
          return;
        }
        break;
      case 'Backspace':
        if (!inList && browser.filter) return;
        browser.goUp();
        break;
      default:
        return;
    }
    event.preventDefault();
  }

  function portalThenRender(node) {
    const placement = portal(node);
    portaled = true;
    return placement;
  }

  $effect(() => {
    if (!listElement || initialFocusDone) return;
    initialFocusDone = true;
    // After Modal has focused its own box.
    void tick().then(() => listElement?.focus());
  });

  onMount(() => {
    void browser.start();
  });
</script>

<div class="path-browser-host" use:portalThenRender>
  {#if portaled}
    <Modal title={browser.title} size="lg" class="path-browser" {onClose}>
      {#snippet body()}
        <!-- Shortcuts only: every key it handles has a control too. -->
        <!-- svelte-ignore a11y_no_static_element_interactions -->
        <div class="modal-body path-browser__body" onkeydown={handleBodyKey}>
          <PathBrowserToolbar
            {browser}
            {root}
            {createFile}
            {pathInputId}
            onFilterKey={handleNavigationKey}
          />
          <div class="path-browser__panel">
            {#if browser.status === 'loading'}
              <p class="path-browser__state" role="status">
                {t('common.loading')}
              </p>
            {:else if browser.status === 'error'}
              <div class="path-browser__state" role="alert">
                <p>{browser.failure}</p>
                {#if browser.retryable}
                  <Button variant="secondary" onClick={browser.refresh}
                    >{t('common.retry')}</Button
                  >
                {/if}
              </div>
            {/if}
            {#if browser.creating && browser.folderReady}
              <div class="path-browser__new">
                <div class="path-browser__new-row">
                  <svg
                    class="path-browser__icon"
                    viewBox="0 0 16 16"
                    width="14"
                    height="14"
                    aria-hidden="true"
                  >
                    <path
                      d={browser.creating === 'file'
                        ? 'M3.5 1.75h6l3 3v9.5h-9z M9.5 1.75v3h3'
                        : 'M1.75 3.5h4.1l1.5 1.6h6.9v7.4H1.75z'}
                      fill="none"
                      stroke="currentColor"
                      stroke-width="1.3"
                      stroke-linejoin="round"
                    />
                  </svg>
                  <TextField
                    id={newNameId}
                    variant="modal"
                    code
                    class="path-browser__new-name"
                    value={browser.newName}
                    ariaLabel={browser.creating === 'file'
                      ? t('pathPicker.fileName')
                      : t('pathPicker.newFolderName')}
                    placeholder={browser.creating === 'file'
                      ? t('pathPicker.fileName')
                      : undefined}
                    disabled={browser.createBusy}
                    invalid={Boolean(browser.createFailure)}
                    onInput={browser.setNewName}
                    onkeydown={handleNewNameKey}
                  />
                  <Button
                    variant="primary"
                    loading={browser.createBusy}
                    disabled={!browser.newName.trim()}
                    onClick={browser.create}>{t('pathPicker.create')}</Button
                  >
                  <Button
                    variant="tertiary"
                    icon
                    ariaLabel={t('common.cancel')}
                    tooltip={t('common.cancel')}
                    disabled={browser.createBusy}
                    onClick={browser.cancelCreate}
                  >
                    <svg
                      viewBox="0 0 16 16"
                      width="14"
                      height="14"
                      aria-hidden="true"
                    >
                      <path
                        d="M4 4l8 8M12 4l-8 8"
                        fill="none"
                        stroke="currentColor"
                        stroke-width="1.4"
                        stroke-linecap="round"
                      />
                    </svg>
                  </Button>
                </div>
                {#if browser.createFailure}
                  <p class="path-browser__error" role="alert">
                    {browser.createFailure}
                  </p>
                {/if}
              </div>
            {:else if browser.emptyText}
              <p class="path-browser__state">{browser.emptyText}</p>
            {/if}
            <!-- Stays while folders load, so keyboard focus stays too. -->
            <div
              bind:this={listElement}
              class="path-browser__list"
              role="listbox"
              tabindex="0"
              aria-label={browser.view === 'places'
                ? t('pathPicker.places')
                : t('pathPicker.contents', {
                    path: root
                      ? browser.target
                      : toNativePath(browser.target, browser.separator),
                  })}
              aria-busy={browser.status === 'loading' || undefined}
              aria-multiselectable={multiple && browser.view === 'folder'
                ? 'true'
                : undefined}
              aria-describedby={multiple && browser.folderReady
                ? componentId + '-selection-help'
                : undefined}
              aria-activedescendant={browser.activeIndex >= 0
                ? rowId(browser.activeIndex)
                : undefined}
              onkeydown={(event) =>
                handleNavigationKey(event, { inList: true })}
            >
              <PathBrowserRows {browser} {multiple} {rowId} {focusList} />
            </div>
          </div>

          {#if multiple && browser.folderReady}
            <p
              id={componentId + '-selection-help'}
              class="path-browser__notice path-browser__selection-help"
            >
              <span>{t('pathPicker.selectHint')}</span><span
                >{t('pathPicker.touchHint')}</span
              >
            </p>
          {/if}
          {#if browser.folderReady && browser.unrenderedCount > 0}
            <p class="path-browser__notice">
              {t('pathPicker.moreRows', { count: browser.unrenderedCount })}
            </p>
          {/if}
          {#if browser.folderReady && browser.listing?.truncated}
            <p class="path-browser__notice">{t('pathPicker.truncated')}</p>
          {/if}
        </div>
      {/snippet}
      {#snippet footer()}
        {@const paths = browser.selectedPaths}
        {@const choice =
          paths.length > 1
            ? t('pathPicker.selectedCount', { count: paths.length })
            : paths[0] || browser.chosenValue}
        {#if choice}
          <!-- A long path loses its start; the tooltip shows it whole. -->
          <code
            class="path-browser__choice"
            use:tooltip={{
              text: choice,
              mono: true,
              whenTruncated: true,
            }}><bdi>{choice}</bdi></code
          >
        {/if}
        <Button variant="secondary" onClick={onClose}
          >{t('common.cancel')}</Button
        >
        <Button
          variant="primary"
          disabled={Boolean(browser.creating) ||
            (!paths.length && browser.chosenPath === null)}
          onClick={browser.choose}
        >
          {paths.length > 1
            ? t('pathPicker.selectCount', { count: paths.length })
            : mode === 'file' || browser.chosenKind === 'file'
              ? t('pathPicker.selectFile')
              : t('pathPicker.selectFolder')}
        </Button>
      {/snippet}
    </Modal>
  {/if}
</div>

<style>
  /* One height for the places and every folder, whatever tools and notices
     show; the list takes the room they leave. */
  .path-browser__body {
    height: min(460px, 64vh);
    min-height: 0;
    gap: 10px;
  }

  .path-browser__selection-help span + span {
    display: none;
  }
  @media (pointer: coarse) {
    .path-browser__selection-help span:first-child {
      display: none;
    }
    .path-browser__selection-help span + span {
      display: inline;
    }
  }
  .path-browser__list:focus-visible :global(.path-browser__cursor) {
    outline: 1px solid var(--text-med);
    outline-offset: -1px;
  }
  .path-browser__panel {
    display: flex;
    min-height: 0;
    flex: 1;
    flex-direction: column;
    overflow-y: auto;
    border: 1px solid var(--border-2);
    border-radius: var(--r-md);
    background: var(--field-surface);
  }

  .path-browser__panel:has(.path-browser__list:focus-visible) {
    border-color: var(--accent);
    box-shadow: var(--field-focus-ring);
  }

  .path-browser__list {
    flex: 1 0 auto;
    padding: 4px;
    outline: none;
  }

  /* A path or folder name that did not work, under its field. */
  .path-browser__body :global(.path-browser__error) {
    display: flex;
    align-items: baseline;
    gap: 6px;
    margin: 0;
    color: var(--red);
    font-size: var(--fs-body-sm);
    line-height: 1.4;
  }

  .path-browser__body :global(.path-browser__error)::before {
    content: '×';
    font-weight: 600;
  }

  .path-browser__new {
    display: flex;
    flex-direction: column;
    gap: 6px;
    padding: 6px 10px;
    border-bottom: 1px solid var(--border-2);
  }

  .path-browser__new-row {
    display: flex;
    align-items: center;
    gap: 8px;
  }

  .path-browser__new :global(.path-browser__new-name) {
    min-width: 0;
    flex: 1;
  }

  .path-browser__icon {
    flex: none;
    color: var(--text-lo);
  }

  .path-browser__state {
    display: flex;
    flex-direction: column;
    align-items: flex-start;
    gap: 10px;
    margin: 0;
    padding: 14px 12px;
    color: var(--text-lo);
    font-size: var(--fs-body-sm);
  }

  .path-browser__state p {
    margin: 0;
    color: var(--text-med);
  }

  .path-browser__notice {
    margin: 0;
    color: var(--text-lo);
    font-size: var(--fs-body-sm);
  }

  /* Right-to-left only to clip the start; the path itself stays isolated
     left-to-right, so its separators keep their places. */
  .path-browser__choice {
    min-width: 0;
    flex: 1;
    overflow: hidden;
    color: var(--text-med);
    font-family: var(--font-mono);
    font-size: var(--fs-mono-xs);
    text-align: left;
    text-overflow: ellipsis;
    white-space: nowrap;
    direction: rtl;
  }

  /* On a phone the buttons share the footer row, so the chosen path takes
     its own line above them. */
  @media (max-width: 640px) {
    :global(.modal-footer):has(> .path-browser__choice) {
      flex-wrap: wrap;
    }

    .path-browser__choice {
      flex-basis: 100%;
    }
  }
</style>
