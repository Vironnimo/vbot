<script>
  // Text field for a path on the vBot server's filesystem. The server may run
  // on another computer, so every listing comes from it, one directory at a
  // time: typing completes folder by folder (like a shell's Tab completion)
  // and Browse… opens PathBrowserDialog. `listDirectory` takes and returns the
  // `filesystem.list` params and result; the App supplies it through context, and an
  // isolated Extension page passes its host bridge instead.
  // `createDirectory` (filesystem.create_directory params and result) lets the
  // dialog make new folders; the App supplies it through context only together with
  // the default listing, so a page that passes its own listing and no
  // creation gets a dialog without New folder.
  //
  // `mode` ('directory' | 'file' | 'any') says what can be chosen. With an
  // absolute `root`, completion and browsing stay inside it and chosen values
  // are relative to it; typing an absolute path stays possible.
  // `projectShortcuts` adds the configured Projects to the dialog's places.
  // `onSelect` reports a confirmed browser choice or a completed file
  // suggestion, after onInput; typing and completing folders do not select.
  // onSelectMany receives a collection's browser selection together;
  // rememberLocation scopes its remembered folder and createFile opts into
  // creating an empty file. Completions still use the scalar callback.
  // `browseLabel` gives Browse... a visible text label instead of an icon.
  // `startPath` is where an empty field starts: Browse… opens at its nearest
  // folder that lists, and ArrowDown offers that folder to complete from,
  // while the value stays empty (Re-point starts near a missing folder).
  // Other props reach the TextField input (`id`, `aria-*`, `onkeydown`): the
  // field handles its own keys first and passes the rest on, so Enter still
  // submits or adds unless it picks a highlighted suggestion. Without focus,
  // a path longer than the field shows its end, the folder or file it names.
  import { getContext, onDestroy, tick } from 'svelte';

  import { computePanelPosition, portal } from '$lib/dropdownPanel.js';
  import { t } from '$lib/i18n.js';
  import { isImeComposing } from '$lib/keyboard.js';
  import {
    browseStartPaths,
    completeTypedPath,
    createListingCache,
    extendPrefix,
    listingErrorReason,
    listingFailureText,
    listingPathFor,
    matchingEntries,
    needsServerSeparator,
    parentMayList,
    splitTypedPath,
    toNativePath,
    trimTrailingSeparator,
  } from '$lib/pathPicker.js';
  import Button from './Button.svelte';
  import PathBrowserDialog from './PathBrowserDialog.svelte';
  import TextField from './TextField.svelte';

  const host = getContext('pathServices');
  const noop = () => {};
  const LISTING_DELAY_MS = 150;
  const MAX_SUGGESTIONS = 100;
  const componentId = $props.id();

  let {
    value = '',
    onInput = noop,
    onSelect = noop,
    browseLabel = '',
    mode = 'directory',
    root = '',
    startPath = '',
    listDirectory = null,
    createDirectory = null,
    createFile = null,
    onSelectMany = null,
    rememberLocation = '',
    projectShortcuts = false,
    id = '',
    variant = 'default',
    placeholder = '',
    disabled = false,
    invalid = false,
    ariaLabel = '',
    class: className = '',
    inputClass = '',
    onkeydown: callerKeydown = undefined,
    onfocus: callerFocus = undefined,
    onblur: callerBlur = undefined,
    ...rest
  } = $props();

  // The cache belongs to one filesystem even when Escape has dismissed
  // the suggestions and there is no active search to invalidate.
  const readDirectory = $derived.by(() => {
    const read = listDirectory ?? host?.listDirectory;
    if (typeof read === 'function') return read;
    return () => {
      throw new Error(t('pathPicker.failure.failed'));
    };
  });
  const listings = $derived(createListingCache(readDirectory));

  let rootElement = $state();
  let panelElement = $state();
  let browsing = $state(false);
  // A new search replaces the whole result, even during the typing delay.
  // Its context also identifies this particular read of the same text.
  let completion = $state.raw(null);
  const currentCompletion = $derived(
    completion && !disabled && matchesContext(completion.context)
      ? completion
      : null,
  );
  const matches = $derived(currentCompletion?.matches ?? []);
  const panelOpen = $derived(
    matches.length > 0 || Boolean(currentCompletion?.failure),
  );
  let activeIndex = $state(-1);
  let panelStyle = $state('');
  let listingTimer = null;
  let browserContext = null;
  // Only typing and folder completion introduce separators to drop on blur.
  // A literal backslash can be part of a confirmed POSIX name.
  let pendingTrim = null;

  function pickerContext(text = value) {
    return [
      text,
      root,
      mode,
      startPath,
      readDirectory,
      createDirectory,
      createFile,
      rememberLocation,
      Boolean(onSelectMany),
    ];
  }

  function matchesContext(previous, current = pickerContext()) {
    return previous?.every((entry, index) => entry === current[index]);
  }

  let listboxId = $derived(`${id || componentId}-suggestions`);
  let showsOptions = $derived(matches.length > 0);
  let fieldClass = $derived(
    ['path-field', className].filter(Boolean).join(' '),
  );

  const optionId = (index) => `${listboxId}-${index}`;

  function inputElement() {
    return rootElement?.querySelector('input') ?? null;
  }

  function isFocused() {
    const input = inputElement();
    return Boolean(input) && input.ownerDocument.activeElement === input;
  }

  // Scrolls an unfocused field to the end of its path; a focused one keeps
  // the caret where the user put it.
  function showPathEnd() {
    const input = inputElement();
    if (input && !isFocused()) input.scrollLeft = input.scrollWidth;
  }

  // The server lists only the names the typed prefix can complete to, so a
  // huge folder still offers them; the cache answers longer prefixes.
  function listingParams(text) {
    // The places read reports the server's separator without guessing a
    // directory. A wrongly split path might not exist or might name a peer.
    if (!listings.separator && needsServerSeparator(text, root))
      return { path: null };
    const { parent, prefix } = splitTypedPath(text, listings.separator);
    const path = listingPathFor(parent, {
      root,
      nativeSeparator: listings.separator,
    });
    if (path === null) return null;
    return {
      path,
      ...(root ? { root } : {}),
      include_files: mode !== 'directory',
      ...(prefix ? { prefix } : {}),
    };
  }

  function beginCompletion(text) {
    stopSuggesting();
    const context = pickerContext(text);
    completion = { context };
    return context;
  }

  function scheduleListing(text, { immediate = false } = {}) {
    const context = beginCompletion(text);
    const params = listingParams(text);
    if (!params) return;
    if (immediate) {
      void showSuggestions(params, context);
      return;
    }
    listingTimer = setTimeout(() => {
      listingTimer = null;
      void showSuggestions(params, context);
    }, LISTING_DELAY_MS);
  }

  async function showSuggestions(params, context) {
    let listing = null;
    let reason = '';
    try {
      if (params.path === null) {
        if (!listings.separator) await listings.list(params);
        if (
          context !== currentCompletion?.context ||
          !isFocused() ||
          !listings.separator
        )
          return;
        params = listingParams(value);
        if (!params) return;
      }
      listing = await listings.list(params);
    } catch (error) {
      reason = listingErrorReason(error);
    }
    if (context !== currentCompletion?.context || !isFocused()) return;

    if (reason) {
      // A folder still being typed is not an error worth showing; one the
      // server cannot read or reach is.
      if (reason !== 'unreadable' && reason !== 'timeout') return;
      completion = { context, failure: listingFailureText(reason) };
    } else {
      const found = matchingEntries(listing?.entries ?? [], params.prefix, {
        mode,
      });
      completion = {
        context,
        matches: found.slice(0, MAX_SUGGESTIONS),
        extension:
          listing?.truncated || found.length < 2
            ? ''
            : extendPrefix(found, params.prefix ?? ''),
        moreAvailable:
          found.length > MAX_SUGGESTIONS || Boolean(listing?.truncated),
      };
    }
    await tick();
    positionPanel();
  }

  // Completion and Browse must resolve ambiguous starts against the same
  // server syntax before either tries the folder or any of its parents.
  async function pathSyntax(text) {
    if (!listings.separator && needsServerSeparator(text, root)) {
      try {
        await listings.list({ path: null });
      } catch {
        return null;
      }
      if (!listings.separator) return null;
    }
    return { root, nativeSeparator: listings.separator };
  }

  // An empty field offers the nearest folder of `startPath` that lists, as
  // the one suggestion to complete from.
  async function offerStartFolder() {
    const context = beginCompletion(value);
    const syntax = await pathSyntax(startPath);
    if (!syntax || context !== currentCompletion?.context || !isFocused())
      return;
    for (const { path } of browseStartPaths(startPath, syntax)) {
      let listing = null;
      let reason = '';
      try {
        listing = await listings.list({
          path,
          ...(root ? { root } : {}),
          include_files: mode !== 'directory',
        });
      } catch (error) {
        reason = listingErrorReason(error);
      }
      if (context !== currentCompletion?.context || !isFocused()) return;
      if (reason) {
        if (parentMayList(reason)) continue;
        return;
      }
      // Inside a root, the root itself is what the empty field names.
      if (root && path === '') return;
      const separator = root || listing?.separator !== '\\' ? '/' : '\\';
      const shown = toNativePath(path, separator);
      const matches = [
        {
          name: shown.endsWith(separator) ? shown : `${shown}${separator}`,
          kind: 'directory',
          link: false,
          hidden: false,
        },
      ];
      completion = { context, matches };
      await tick();
      positionPanel();
      return;
    }
  }

  function positionPanel() {
    const input = inputElement();
    if (!panelOpen || !input || !panelElement) {
      panelStyle = '';
      return;
    }
    const { left, width, verticalRule, optionsMaxHeight } =
      computePanelPosition(input, {
        contentHeight: panelElement.scrollHeight,
      });
    panelStyle = [
      `left: ${left}px`,
      verticalRule,
      `width: ${width}px`,
      `max-height: ${optionsMaxHeight}px`,
    ].join('; ');
  }

  function stopSuggesting() {
    completion = null;
    clearTimeout(listingTimer);
    listingTimer = null;
    activeIndex = -1;
    panelStyle = '';
  }

  function setText(next) {
    onInput(next);
    const input = inputElement();
    // The caller's value lands on the next render; keep the caret at the end.
    void tick().then(() =>
      input?.setSelectionRange?.(next.length, next.length),
    );
  }

  function accept(entry) {
    if (!matches.includes(entry)) return;
    const next = completeTypedPath(value, entry, listings.separator);
    pendingTrim = entry.kind === 'directory' ? next : null;
    setText(next);
    if (entry.kind === 'directory') {
      scheduleListing(next, { immediate: true });
    } else {
      stopSuggesting();
      onSelect(next);
    }
  }

  function moveActive(step) {
    const count = matches.length;
    activeIndex =
      activeIndex < 0
        ? step > 0
          ? 0
          : count - 1
        : (activeIndex + step + count) % count;
    void tick().then(() =>
      document
        .getElementById(optionId(activeIndex))
        ?.scrollIntoView?.({ block: 'nearest' }),
    );
  }

  // Returns true when the key completed, moved or closed the suggestions.
  function handlePickerKey(event) {
    if (event.altKey || event.ctrlKey || event.metaKey) {
      return false;
    }
    switch (event.key) {
      case 'ArrowDown':
      case 'ArrowUp':
        if (showsOptions) {
          moveActive(event.key === 'ArrowDown' ? 1 : -1);
          return true;
        }
        if (event.key === 'ArrowDown' && listingParams(value)) {
          scheduleListing(value, { immediate: true });
          return true;
        }
        if (event.key === 'ArrowDown' && !value && startPath) {
          void offerStartFolder();
          return true;
        }
        return false;
      case 'Enter':
        if (!showsOptions || activeIndex < 0) return false;
        accept(matches[activeIndex]);
        return true;
      case 'Tab': {
        // Like a shell, Tab completes while there is something to complete:
        // offered entries keep it in the field, even when they share no
        // longer start (Escape closes them, then Tab moves on).
        if (!showsOptions || event.shiftKey) return false;
        if (
          activeIndex >= 0 ||
          (matches.length === 1 && !currentCompletion.moreAvailable)
        ) {
          accept(matches[Math.max(activeIndex, 0)]);
          return true;
        }
        const { parent, prefix } = splitTypedPath(value, listings.separator);
        const extended = currentCompletion.extension;
        if (extended && extended !== prefix) {
          setText(`${parent}${extended}`);
          scheduleListing(`${parent}${extended}`, { immediate: true });
        }
        return true;
      }
      case 'Escape':
        if (!panelOpen) return false;
        stopSuggesting();
        return true;
      default:
        return false;
    }
  }

  function handleKeydown(event) {
    if (isImeComposing(event)) return;
    if (handlePickerKey(event)) {
      // Also tells an enclosing Modal that Escape closed only the list.
      event.preventDefault();
      return;
    }
    callerKeydown?.(event);
  }

  function handleInput(next, event) {
    pendingTrim = next;
    onInput(next, event);
    if (isFocused()) scheduleListing(next);
  }

  function handleFocus(event) {
    // Listings stay for one visit to the field.
    listings.clear();
    callerFocus?.(event);
  }

  function handleBlur(event) {
    stopSuggesting();
    // A folder accepted while typing ends with a separator; the value does
    // not, once focus moves on. A window losing focus keeps the field focused
    // and the text as typed.
    if (!isFocused()) {
      if (pendingTrim === value) {
        // Blur can beat the first places reply. Only '/' is unambiguous then.
        const separator =
          listings.separator ??
          (needsServerSeparator(value, root) ? '/' : undefined);
        const trimmed = trimTrailingSeparator(value, separator);
        if (trimmed !== value) onInput(trimmed);
      }
      pendingTrim = null;
      // Once the browser has moved the text back to its start.
      setTimeout(showPathEnd);
    }
    callerBlur?.(event);
  }

  function handleWindowScroll(event) {
    if (event.target instanceof Node && panelElement?.contains(event.target)) {
      return;
    }
    stopSuggesting();
  }

  function openBrowser() {
    stopSuggesting();
    browserContext = pickerContext();
    browsing = true;
  }

  function chooseFromBrowser(paths) {
    if (disabled || !matchesContext(browserContext)) return;
    browsing = false;
    if (onSelectMany) {
      onSelectMany(paths);
      return;
    }
    pendingTrim = null;
    const next = paths[0];
    onInput(next);
    onSelect(next);
  }

  async function loadProjectShortcuts() {
    const result = await host?.listProjects?.();
    const projects = Array.isArray(result?.projects) ? result.projects : [];
    return projects
      .filter(
        (project) =>
          !project?.ssh_directory &&
          typeof project?.cwd === 'string' &&
          project.cwd,
      )
      .map((project) => ({
        label: project.display_name || project.project_id || project.cwd,
        path: project.cwd,
      }));
  }

  // Suggestions and browser rows belong to the value and filesystem that
  // opened them. A reloaded form or changed root must not reuse that choice.
  $effect(() => {
    const current = pickerContext();
    if (disabled || (completion && !currentCompletion)) {
      listings.clear();
      stopSuggesting();
    }
    if (browsing && (disabled || !matchesContext(browserContext, current))) {
      browsing = false;
      browserContext = null;
    }
  });

  // A value set from outside (a chosen or loaded path) shows its end.
  $effect(() => {
    void value;
    showPathEnd();
  });

  // So does a field whose width changes with the window or its layout.
  $effect(() => {
    const input = inputElement();
    if (!input || typeof ResizeObserver !== 'function') return undefined;
    const observer = new ResizeObserver(showPathEnd);
    observer.observe(input);
    return () => observer.disconnect();
  });

  $effect(() => {
    if (!panelOpen) return undefined;
    window.addEventListener('scroll', handleWindowScroll, true);
    return () => window.removeEventListener('scroll', handleWindowScroll, true);
  });

  onDestroy(stopSuggesting);
</script>

<svelte:window onresize={positionPanel} />

<div bind:this={rootElement} class={fieldClass}>
  <TextField
    {...rest}
    id={id || undefined}
    {variant}
    {value}
    {placeholder}
    {disabled}
    {invalid}
    {ariaLabel}
    code
    class={inputClass}
    role="combobox"
    autocomplete="off"
    spellcheck="false"
    aria-autocomplete="list"
    aria-expanded={showsOptions}
    aria-controls={showsOptions ? listboxId : undefined}
    aria-activedescendant={showsOptions && activeIndex >= 0
      ? optionId(activeIndex)
      : undefined}
    onInput={handleInput}
    onkeydown={handleKeydown}
    onfocus={handleFocus}
    onblur={handleBlur}
  />
  <Button
    variant="secondary"
    icon={!browseLabel}
    class="path-field__browse"
    ariaLabel={browseLabel || t('pathPicker.browse')}
    tooltip={t('pathPicker.browseHint')}
    {disabled}
    onClick={openBrowser}
  >
    {#if browseLabel}
      {browseLabel}
    {:else}
      <svg viewBox="0 0 16 16" width="15" height="15" aria-hidden="true">
        <path
          d="M1.75 3.5h4.1l1.5 1.6h6.9v7.4H1.75z"
          fill="none"
          stroke="currentColor"
          stroke-width="1.3"
          stroke-linejoin="round"
        />
      </svg>
    {/if}
  </Button>
</div>

{#if panelOpen}
  <!-- Pressing inside the list must not take focus from the field. -->
  <div
    bind:this={panelElement}
    use:portal
    class="dropdown-list path-field__panel"
    data-positioning="fixed"
    style={panelStyle}
    role="presentation"
    onmousedown={(event) => event.preventDefault()}
  >
    {#if matches.length > 0}
      <div
        id={listboxId}
        class="path-field__options"
        role="listbox"
        aria-label={t('pathPicker.suggestions')}
      >
        {#each matches as entry, index (entry.name)}
          <button
            id={optionId(index)}
            type="button"
            tabindex="-1"
            class="dropdown-option path-field__option"
            class:active={index === activeIndex}
            class:path-field__option--hidden={entry.hidden}
            role="option"
            aria-selected={index === activeIndex}
            aria-label={entry.kind === 'directory'
              ? t('pathPicker.folder', { name: entry.name })
              : t('pathPicker.file', { name: entry.name })}
            onmouseenter={() => (activeIndex = index)}
            onclick={() => accept(entry)}
          >
            <span class="path-field__name"
              >{entry.name}{entry.kind === 'directory' &&
              !/[\\/]$/.test(entry.name)
                ? '/'
                : ''}</span
            >
          </button>
        {/each}
      </div>
    {/if}
    {#if currentCompletion?.failure}
      <p class="path-field__note" role="status">{currentCompletion.failure}</p>
    {:else if currentCompletion?.moreAvailable}
      <p class="path-field__note">{t('pathPicker.keepTyping')}</p>
    {/if}
  </div>
{/if}

{#if browsing}
  <PathBrowserDialog
    {mode}
    {root}
    {value}
    {startPath}
    {pathSyntax}
    multiple={Boolean(onSelectMany)}
    {rememberLocation}
    {createFile}
    listDirectory={readDirectory}
    createDirectory={createDirectory ??
      (listDirectory ? null : host?.createDirectory)}
    loadShortcuts={projectShortcuts ? loadProjectShortcuts : null}
    onSelect={chooseFromBrowser}
    onClose={() => (browsing = false)}
  />
{/if}

<style>
  .path-field {
    display: flex;
    min-width: 0;
    align-items: center;
    gap: 6px;
  }

  .path-field > :global(input) {
    flex: 1;
    min-width: 0;
  }

  .path-field > :global(.path-field__browse) {
    flex: none;
  }

  .path-field__panel {
    display: flex;
    flex-direction: column;
  }

  .path-field__option {
    justify-content: flex-start;
    font-family: var(--font-mono);
    font-size: var(--fs-mono-body);
  }

  .path-field__name {
    overflow: hidden;
    text-overflow: ellipsis;
    white-space: nowrap;
  }

  .path-field__option--hidden {
    color: var(--text-lo);
  }

  .path-field__note {
    margin: 0;
    padding: 7px 12px;
    color: var(--text-lo);
    font-size: var(--fs-body-sm);
  }

  .path-field__options + .path-field__note {
    border-top: 1px solid var(--border);
  }
</style>
