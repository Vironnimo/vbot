<script module>
  const loadHtmlPreview = () => import('./chat/HtmlPreview.svelte');
</script>

<script>
  import { onMount, tick, untrack } from 'svelte';
  import { t } from '$lib/i18n.js';
  import ChatView from './ChatView.svelte';
  import LazyContent from './ui/LazyContent.svelte';
  import Button from './ui/Button.svelte';
  import { tooltip } from '$lib/tooltip.js';
  import {
    loadSessionListFilters,
    loadSessionListOpen,
    saveSessionListFilters,
    saveSessionListOpen,
  } from '$lib/sessionListView.js';
  import { computePanelPosition, portal } from '$lib/dropdownPanel.js';
  import { useNavigation } from '$lib/navigation.svelte.js';
  import { parseAgentAddress } from '$lib/agentAddress.js';
  import { writeClipboardText } from '$lib/clipboard.js';
  import {
    isDesktopAccessor,
    openDesktopExternalUrl,
  } from '$lib/desktopBridge.js';

  let {
    active = true,
    onToast = () => {},
    sessionDeletion = null,
    // A request from another view to show an Agent beside the area shown now
    // (`{ target: { agentAddress }, requestId }`), applied once Chat shows.
    splitRequest = null,
    // The Main menu's request (`{ requestId }`) to close the shown areas'
    // Session lists, after it was expanded by hand.
    sessionListRelease = null,
    // Whether a shown Chat area has its Session list open, while Chat shows.
    onSessionListShownChange = () => {},
    // What the Main menu's Recent Sessions need from the area App follows.
    onMenuSessionsSource = null,
    ...chatProps
  } = $props();
  const id = $props.id();
  const paneIds = [0, 1];
  let root = $state(null);
  let split = $state(false);
  let secondCreated = $state(false);
  let secondChatCreated = $state(false);
  let singlePane = $state(0);
  let focusedPane = $state(0);
  let kinds = $state(['chat', 'chat']);
  let previewCreated = $state([false, false]);
  let previews = $state([null, null]);
  let sessions = $state([null, null]);
  let firstSessionFilters = $state(loadSessionListFilters(0));
  const secondSessionFilters = loadSessionListFilters(1);
  const sessionListsOpen = paneIds.map(loadSessionListOpen);
  let listsOpen = $state([...sessionListsOpen]);
  // Whether each area's Session information panel was left open; closed
  // unless stored open.
  const infoPanelsOpen = paneIds.map((index) => {
    try {
      return (
        localStorage.getItem(`vbot.chat.infoPanelOpen.${index}`) === 'true'
      );
    } catch {
      return false;
    }
  });
  function saveInfoPanelOpen(index, open) {
    try {
      localStorage.setItem(`vbot.chat.infoPanelOpen.${index}`, String(open));
    } catch {
      /* Storage is optional; the toggle keeps working in memory. */
    }
  }
  let sessionListCloseRequests = $state([null, null]);
  let sessionListSequence = 0;
  let sameSession = $derived(
    Boolean(sessions[0]?.sessionId) &&
      sessions[0]?.agentId === sessions[1]?.agentId &&
      sessions[0]?.sessionId === sessions[1]?.sessionId,
  );
  let editorPane = $derived.by(() => {
    if (!split) return singlePane;
    return kinds[0] === 'chat' ? 0 : 1;
  });
  // App normally follows the first area. A draft belongs to its mounted
  // ChatView, so when only the second draft is shown, App follows it there.
  let appPane = $state(0);
  let localSelection = $state(null);
  const localProps = $derived(
    localSelection && {
      sharedSelectedAgentId: localSelection.agentId,
      selectedProjectId: localSelection.projectId,
      sharedSelectedProjectAgentId: localSelection.projectAgentId,
      onAgentSelected: (value) => (localSelection.agentId = value),
      onProjectSelected: (value) => (localSelection.projectId = value),
      onProjectAgentSelected: (value) =>
        (localSelection.projectAgentId = value),
      preloadSession: null,
      navigateToSubAgent: navigateLocal,
    },
  );
  const places = [null, null];
  let navigations = $state.raw([null, null]);
  let navigationSequence = 0;

  function setNavigation(index, request) {
    navigations = navigations.with(index, request);
  }

  function reportPlace(index, place, options) {
    places[index] = place;
    if (appPane === index) chatProps.onSessionNavigation?.(place, options);
  }

  // A retained area may have already reported its current menu or badge.
  // Publish that value immediately when App starts following it.
  function appReport(send) {
    const values = [];
    const receive = paneIds.map((index) => (value) => {
      values[index] = value;
      // Changing the followed area must not tear down the menu subscription.
      untrack(() => {
        if (appPane === index) send(value);
      });
    });
    return { receive, publish: () => send(values[appPane]) };
  }
  const menus = appReport((source) => onMenuSessionsSource?.(source));
  const indicators = appReport((value) =>
    chatProps.onNavigationIndicator?.(value),
  );
  const unread = appReport((count) => chatProps.onUnattendedResults?.(count));

  function appSelection() {
    return {
      agentId: chatProps.sharedSelectedAgentId || '',
      projectId: chatProps.selectedProjectId || '',
      projectAgentId: chatProps.sharedSelectedProjectAgentId ?? null,
    };
  }

  function followPane(index) {
    if (index === appPane) return;
    const incoming = localSelection;
    const outgoing = appSelection();
    localSelection = outgoing;
    appPane = index;
    if (incoming.agentId !== outgoing.agentId)
      chatProps.onAgentSelected?.(incoming.agentId);
    if (incoming.projectId !== outgoing.projectId)
      chatProps.onProjectSelected?.(incoming.projectId);
    if (incoming.projectAgentId !== outgoing.projectAgentId)
      chatProps.onProjectAgentSelected?.(incoming.projectAgentId ?? '');
    chatProps.onSessionNavigation?.(places[index], { replace: true });
    menus.publish();
    indicators.publish();
    unread.publish();
  }

  // A Session deleted in one Chat area is forwarded to the other so it also
  // releases its retained pointer to that Session.
  let siblingDeletions = $state([null, null]);
  let deletionSequence = 0;
  // Open in split view: a Session or Agent chosen in one area for the other
  // (`{ target, requestId }` per area).
  let openRequests = $state([null, null]);
  let openSequence = 0;
  let otherAreas = $derived(
    paneIds.map((index) => ({
      label: split ? t('split.openInOtherArea') : t('split.openInSplit'),
      open: (target) => openInOtherArea(index, target),
    })),
  );

  // An Identity Agent rename keeps the local area on its Agent and both
  // areas' shown Sessions under the new id; each ChatView re-keys its own
  // state through the same subscription.
  $effect(() =>
    chatProps.subscribeAgentRenames?.((oldAgentId, newAgentId) => {
      if (localSelection?.agentId === oldAgentId) {
        localSelection.agentId = newAgentId;
      }
      for (const index of paneIds) {
        if (places[index]?.agentId === oldAgentId)
          places[index] = { ...places[index], agentId: newAgentId };
      }
      sessions = sessions.map((session) =>
        session?.agentId === oldAgentId
          ? { ...session, agentId: newAgentId }
          : session,
      );
    }),
  );

  function forwardSessionDeletion(fromIndex, deletion) {
    deletionSequence += 1;
    siblingDeletions[1 - fromIndex] = {
      ...deletion,
      requestId: deletionSequence,
    };
  }

  // A Session deleted in another window (or this window's own deletion echoed
  // by the server) reaches every Chat area the same way, so each releases its
  // pointer and follows the landing if it still displays that Session. A
  // deletion reported before this workspace mounted is already reflected in
  // the Session data it loads.
  let handledServerDeletion = untrack(() => sessionDeletion);
  $effect(() => {
    const deletion = sessionDeletion;
    if (!deletion || deletion === handledServerDeletion) {
      return;
    }
    handledServerDeletion = deletion;
    const chatAreas = untrack(() => (secondChatCreated ? paneIds : [0]));
    for (const index of chatAreas) {
      deletionSequence += 1;
      siblingDeletions[index] = { ...deletion, requestId: deletionSequence };
    }
  });
  let ratio = $state(50);
  let width = $state(0);
  let dragging = $state(false);
  let stacked = $derived(width > 0 && width < 760);
  let minimum = $derived(
    stacked || !width ? 25 : Math.min(45, (340 / (width - 1)) * 100),
  );
  let effectiveRatio = $derived(
    Math.max(minimum, Math.min(100 - minimum, ratio)),
  );
  let lastNavigation = null;
  let menuPane = $state(null);
  let menuFile = $state(null);
  let menuTrigger = null;
  let menu = $state(null);
  let menuStyle = $state('visibility: hidden');

  function closeMenu(restoreFocus = false) {
    menuPane = null;
    menuFile = null;
    menuTrigger?.setAttribute('aria-expanded', 'false');
    if (restoreFocus) menuTrigger?.focus();
  }

  // Back and Forward close the open file menu before navigating.
  const shell = useNavigation();
  $effect(() => {
    if (!menuFile) return;
    return shell?.registerLayer({ close: () => closeMenu(true) });
  });

  async function toggleMenu(index, trigger, file = null, point = null) {
    if (!point && menuPane === index && menuTrigger === trigger) {
      closeMenu(true);
      return;
    }
    closeMenu();
    menuTrigger = trigger;
    menuTrigger.setAttribute('aria-expanded', 'true');
    menuPane = index;
    menuFile = file;
    menuStyle = 'visibility: hidden';
    await tick();
    if (menuPane !== index || menuTrigger !== trigger || !menu) return;
    const anchor = point
      ? {
          getBoundingClientRect: () => ({
            left: point.x,
            right: point.x,
            top: point.y,
            bottom: point.y,
            width: 0,
          }),
        }
      : trigger;
    const position = computePanelPosition(anchor, {
      panelWidth: 200,
      contentHeight: menu.scrollHeight,
    });
    menuStyle = `left: ${position.left}px; ${position.verticalRule}; width: ${position.width}px; max-height: ${position.optionsMaxHeight}px`;
    menu.querySelector('[role="menuitem"]')?.focus();
  }

  function menuKeydown(event) {
    if (event.key === 'Escape') {
      event.preventDefault();
      closeMenu(true);
      return;
    }
    if (event.key === 'Tab') {
      closeMenu(true);
      return;
    }
    const items = [...menu.querySelectorAll('[role="menuitem"]')];
    const current = items.indexOf(document.activeElement);
    let next;
    if (event.key === 'ArrowDown') next = (current + 1) % items.length;
    else if (event.key === 'ArrowUp')
      next = (current - 1 + items.length) % items.length;
    else if (event.key === 'Home') next = 0;
    else if (event.key === 'End') next = items.length - 1;
    else return;
    event.preventDefault();
    items[next]?.focus();
  }

  function changeContent(index, kind) {
    closeMenu();
    kinds[index] = kind;
    if (kind === 'preview') previewCreated[index] = true;
    if (index === 1 && kind === 'chat') secondChatCreated = true;
    focusArea(index);
  }

  $effect(() => {
    if (!active) closeMenu();
  });

  onMount(() => {
    try {
      const stored = Number(localStorage.getItem('vbot.chat.splitRatio') || 50);
      if (Number.isFinite(stored)) ratio = Math.max(25, Math.min(75, stored));
    } catch {
      /* Storage is optional; the live layout remains usable. */
    }
    if (!root || typeof ResizeObserver !== 'function') return;
    width = root.clientWidth;
    const observer = new ResizeObserver(() => {
      width = root.clientWidth;
    });
    observer.observe(root);
    return () => observer.disconnect();
  });

  function saveRatio() {
    try {
      localStorage.setItem('vbot.chat.splitRatio', String(ratio));
    } catch {
      /* Storage is optional. */
    }
  }

  // The second area starts on the first area's selection, or on the Identity
  // Agent it is opened for.
  function createSecond(agentId = '') {
    if (secondCreated) return;
    localSelection = agentId
      ? { agentId, projectId: '', projectAgentId: '' }
      : appSelection();
    secondCreated = true;
  }

  function showBoth() {
    split = true;
    followPane(0);
  }

  // Shows `target` (`{ agentAddress, sessionId?, subAgent? }`: a Session, or
  // an Agent at its current Session) in the area beside `fromIndex`, opening
  // the split view when it is closed. That area applies it like a choice in
  // its own Session list or Agent bar.
  function openInOtherArea(fromIndex, target) {
    if (!target?.agentAddress) return;
    closeMenu();
    const index = 1 - fromIndex;
    if (index === 1) {
      const owner = target.subAgent ? '' : target.agentAddress;
      createSecond(parseAgentAddress(owner).projectId ? '' : owner);
      secondChatCreated = true;
    }
    kinds[index] = 'chat';
    showBoth();
    focusedPane = index;
    openSequence += 1;
    openRequests[index] = { target, requestId: openSequence };
  }

  // Another view's request opens beside the area shown now, or in the second
  // area when both are shown.
  let handledSplitRequest = untrack(() => splitRequest);
  $effect(() => {
    const request = splitRequest;
    if (!active || !request || request === handledSplitRequest) return;
    handledSplitRequest = request;
    untrack(() => openInOtherArea(split ? 0 : singlePane, request.target));
  });

  function openSplit() {
    closeMenu();
    createSecond();
    if (kinds[1] === 'chat') secondChatCreated = true;
    showBoth();
    focusedPane = 1 - singlePane;
    focusArea(focusedPane);
  }

  function closePane(index) {
    closeMenu();
    split = false;
    dragging = false;
    singlePane = 1 - index;
    if (index === 0 && kinds[1] === 'chat' && places[1]) {
      if (places[1].sessionId) continueSecondInFirst();
      else followPane(1);
    }
    focusedPane = singlePane;
    focusArea(singlePane);
    // Owners stay mounted: closing the area must not discard a composer or Run.
  }

  // The first area takes over the second area's Session and selection like a
  // restore, so its report corrects the current entry instead of adding one.
  function continueSecondInFirst() {
    setNavigation(0, {
      ...places[1],
      selection: {
        ...localSelection,
        projectAgentId: localSelection.projectAgentId ?? '',
      },
      requestId: `close-${++navigationSequence}`,
    });
    kinds[0] = 'chat';
    singlePane = 0;
  }

  function focusArea(index) {
    void tick().then(() => {
      const area = root?.querySelectorAll('.chat-workspace__pane')[index];
      const surface = area?.querySelector(
        '.chat-workspace__body:not([hidden])',
      );
      surface?.querySelector('[data-workspace-action]')?.focus();
    });
  }

  function openPreview(index, source) {
    closeMenu();
    const target = 1 - index;
    createSecond();
    showBoth();
    previewCreated[target] = true;
    kinds[target] = 'preview';
    previews[target] = { source };
  }

  function interceptFiles(node, index) {
    const handleClick = (event) => {
      const external = event.target.closest?.('a[data-file-external]');
      if (external) {
        openExternal(event, external.href);
        return;
      }
      if (
        event.defaultPrevented ||
        event.button !== 0 ||
        event.metaKey ||
        event.ctrlKey ||
        event.shiftKey ||
        event.altKey
      )
        return;
      const anchor = event.target.closest?.('a[data-preview-file]');
      if (!anchor) return;
      event.preventDefault();
      openPreview(index, anchor.dataset.previewFile);
    };
    const handleContext = (event) => {
      const link = event.target.closest?.('a[data-delivered-file]');
      if (!link) return;
      event.preventDefault();
      event.stopPropagation();
      void toggleMenu(
        index,
        link,
        {
          source: link.dataset.deliveredFile,
          filename: link.dataset.fileName,
          path: link.dataset.filePath,
          preview: Boolean(link.dataset.previewFile),
        },
        event.type === 'contextmenu' && (event.clientX || event.clientY)
          ? { x: event.clientX, y: event.clientY }
          : null,
      );
    };
    const handleKey = (event) => {
      if (
        event.key === 'ContextMenu' ||
        (event.shiftKey && event.key === 'F10')
      )
        handleContext(event);
    };
    node.addEventListener('click', handleClick);
    node.addEventListener('contextmenu', handleContext);
    node.addEventListener('keydown', handleKey);
    return {
      destroy: () => {
        node.removeEventListener('click', handleClick);
        node.removeEventListener('contextmenu', handleContext);
        node.removeEventListener('keydown', handleKey);
      },
    };
  }

  function openExternal(event, url) {
    if (!isDesktopAccessor()) return;
    event.preventDefault();
    void openDesktopExternalUrl(new URL(url, window.location.href).href).catch(
      () => {
        onToast({
          title: t('preview.externalFailed'),
          variant: 'error',
        });
      },
    );
  }

  async function copyFilePath() {
    const path = menuFile.path;
    closeMenu(true);
    try {
      await writeClipboardText(path);
      onToast({
        title: t('files.pathCopied'),
        variant: 'success',
      });
    } catch {
      onToast({
        title: t('files.pathCopyFailed'),
        variant: 'error',
      });
    }
  }

  function downloadUrl(source) {
    const url = new URL(source, window.location.href);
    url.searchParams.set('download', 'true');
    return `${url.pathname}${url.search}${url.hash}`;
  }

  function moveDivider(event) {
    if (!dragging || !root) return;
    const bounds = root.getBoundingClientRect();
    const position = stacked
      ? event.clientY - bounds.top
      : event.clientX - bounds.left;
    const length = stacked ? bounds.height : bounds.width;
    if (length > 0)
      ratio = Math.max(
        minimum,
        Math.min(100 - minimum, (position / length) * 100),
      );
  }

  function startDrag(event) {
    if (event.button !== 0) return;
    event.preventDefault();
    event.currentTarget.focus();
    event.currentTarget.setPointerCapture(event.pointerId);
    dragging = true;
    moveDivider(event);
  }

  function stopDrag() {
    dragging = false;
    saveRatio();
  }

  function resizeWithKeyboard(event) {
    const delta = event.shiftKey ? 10 : 2;
    let next;
    if (event.key === (stacked ? 'ArrowUp' : 'ArrowLeft'))
      next = effectiveRatio - delta;
    else if (event.key === (stacked ? 'ArrowDown' : 'ArrowRight'))
      next = effectiveRatio + delta;
    else if (event.key === 'Home') next = minimum;
    else if (event.key === 'End') next = 100 - minimum;
    else if (event.key === 'Enter') next = 50;
    else return;
    event.preventDefault();
    ratio = Math.max(minimum, Math.min(100 - minimum, next));
    saveRatio();
  }

  $effect(() => {
    const navigation = chatProps.pendingSessionNavigation ?? null;
    if (navigation === lastNavigation) return;
    untrack(() => {
      if (!navigation) {
        const index = navigations.indexOf(lastNavigation);
        if (index !== -1) setNavigation(index, null);
        lastNavigation = null;
        return;
      }
      lastNavigation = navigation;
      setNavigation(appPane, navigation);
      singlePane = appPane;
      kinds[appPane] = 'chat';
      focusedPane = appPane;
    });
  });

  function navigateLocal({ agentId, sessionId }) {
    setNavigation(1 - appPane, {
      agentId,
      sessionId,
      subAgent: true,
      followSession: true,
      requestId: `local-${++navigationSequence}`,
    });
  }

  // A Chat area on screen, as opposed to a retained or preview one.
  const chatAreaShown = (index) =>
    (index === 0 || secondChatCreated) &&
    kinds[index] === 'chat' &&
    (split || singlePane === index);

  // The Main menu folds while a shown area's Session list needs its room.
  let sessionListShown = $derived(
    active && paneIds.some((index) => chatAreaShown(index) && listsOpen[index]),
  );
  $effect(() => onSessionListShownChange(sessionListShown));

  function changeSessionListOpen(index, open) {
    listsOpen[index] = open;
    saveSessionListOpen(index, open);
  }

  let handledSessionListRelease = untrack(() => sessionListRelease);
  $effect(() => {
    const release = sessionListRelease;
    if (!release || release === handledSessionListRelease) return;
    handledSessionListRelease = release;
    untrack(() => {
      for (const index of paneIds) {
        if (chatAreaShown(index) && listsOpen[index]) {
          sessionListSequence += 1;
          sessionListCloseRequests[index] = { requestId: sessionListSequence };
        }
      }
    });
  });
</script>

<svelte:window onresize={() => closeMenu()} />
<svelte:document
  onpointerdown={(event) => {
    if (
      menuPane !== null &&
      !menu?.contains(event.target) &&
      !menuTrigger?.contains(event.target)
    )
      closeMenu();
  }}
/>

{#snippet areaActions(index, inChat = true)}
  <Button
    variant={inChat ? 'secondary' : 'tertiary'}
    icon
    class={inChat ? 'chat-header__action' : ''}
    data-workspace-action
    ariaLabel={split ? t('split.close') : t('split.open')}
    tooltip={split ? t('split.close') : t('split.open')}
    onClick={() => (split ? closePane(index) : openSplit())}
  >
    {#if split}
      <svg
        width="16"
        height="16"
        viewBox="0 0 24 24"
        fill="none"
        stroke="currentColor"
        stroke-width="1.6"
        aria-hidden="true"
      >
        <path d="M6 6l12 12M18 6 6 18" />
      </svg>
    {:else}
      <svg
        width="16"
        height="16"
        viewBox="0 0 24 24"
        fill="none"
        stroke="currentColor"
        stroke-width="1.6"
        aria-hidden="true"
      >
        <rect x="3" y="4" width="18" height="16" rx="2" /><path d="M12 4v16" />
      </svg>
    {/if}
  </Button>
  {#if kinds[index] === 'preview' || previews[index]}
    <Button
      variant={inChat ? 'secondary' : 'tertiary'}
      icon
      class={inChat ? 'chat-header__action' : ''}
      ariaLabel={kinds[index] === 'chat'
        ? t('split.showPreview')
        : t('split.backToChat')}
      tooltip={kinds[index] === 'chat'
        ? t('split.showPreview')
        : t('split.backToChat')}
      onClick={() =>
        changeContent(index, kinds[index] === 'chat' ? 'preview' : 'chat')}
    >
      {#if kinds[index] === 'chat'}
        <svg
          width="16"
          height="16"
          viewBox="0 0 24 24"
          fill="none"
          stroke="currentColor"
          stroke-width="1.6"
          aria-hidden="true"
        >
          <path d="M2 12s3.5-7 10-7 10 7 10 7-3.5 7-10 7-10-7-10-7Z" /><circle
            cx="12"
            cy="12"
            r="3"
          />
        </svg>
      {:else}
        <svg
          width="16"
          height="16"
          viewBox="0 0 24 24"
          fill="none"
          stroke="currentColor"
          stroke-width="1.6"
          aria-hidden="true"
        >
          <path
            d="M21 15a2 2 0 0 1-2 2H7l-4 4V5a2 2 0 0 1 2-2h14a2 2 0 0 1 2 2Z"
          />
        </svg>
      {/if}
    </Button>
  {/if}
{/snippet}

{#if menuFile}
  <div
    bind:this={menu}
    use:portal
    class="chat-workspace__menu"
    id={`${id}-actions`}
    role="menu"
    tabindex="-1"
    aria-label={t('preview.fileActions', {
      filename: menuFile.filename,
    })}
    style={menuStyle}
    onkeydown={menuKeydown}
  >
    {#if menuFile.preview}
      <Button
        variant="tertiary"
        role="menuitem"
        onClick={() => openPreview(menuPane, menuFile.source)}
        >{t('split.showPreview')}</Button
      >{/if}
    {#if menuFile.path}
      <Button variant="tertiary" role="menuitem" onClick={copyFilePath}>
        {t('files.copyPath')}
      </Button>
    {/if}
    <a
      role="menuitem"
      href={menuFile.source}
      target="_blank"
      rel="noopener noreferrer"
      onclick={(event) => {
        openExternal(event, menuFile.source);
        closeMenu(true);
      }}>{t('preview.openBrowser')}</a
    >
    <a
      role="menuitem"
      href={downloadUrl(menuFile.source)}
      target="_blank"
      rel="noopener noreferrer"
      download={menuFile.filename}
      onclick={(event) => {
        openExternal(event, downloadUrl(menuFile.source));
        closeMenu(true);
      }}>{t('preview.download')}</a
    >
  </div>
{/if}

<div
  bind:this={root}
  class="chat-workspace"
  class:split
  class:stacked
  class:dragging
  hidden={!active}
  style:--pane-ratio={`${effectiveRatio}%`}
>
  {#each paneIds as index (index)}
    {#snippet chatActions()}{@render areaActions(index)}{/snippet}
    {#snippet previewActions()}{@render areaActions(index, false)}{/snippet}
    {#if index === 0 || secondCreated}
      {#if index === 1 && split}
        <!-- svelte-ignore a11y_no_noninteractive_tabindex -->
        <!-- svelte-ignore a11y_no_noninteractive_element_interactions -->
        <div
          class="chat-workspace__divider"
          role="separator"
          tabindex="0"
          aria-label={t('split.resize')}
          aria-orientation={stacked ? 'horizontal' : 'vertical'}
          aria-valuemin={Math.round(minimum)}
          aria-valuemax={Math.round(100 - minimum)}
          aria-valuenow={Math.round(effectiveRatio)}
          aria-controls={`${id}-pane-0 ${id}-pane-1`}
          use:tooltip={t('split.resizeHint')}
          onpointerdown={startDrag}
          onpointermove={moveDivider}
          onpointerup={stopDrag}
          onpointercancel={stopDrag}
          onlostpointercapture={stopDrag}
          onkeydown={resizeWithKeyboard}
          ondblclick={() => {
            ratio = 50;
            saveRatio();
          }}
        >
          <span></span>
        </div>
      {/if}
      <section
        class="chat-workspace__pane"
        id={`${id}-pane-${index}`}
        hidden={!split && singlePane !== index}
        aria-label={index === 0 ? t('split.firstArea') : t('split.secondArea')}
        onfocusin={() => (focusedPane = index)}
        onpointerdowncapture={() => (focusedPane = index)}
        use:interceptFiles={index}
      >
        <div class="chat-workspace__body" hidden={kinds[index] !== 'chat'}>
          {#if index === 0 || secondChatCreated}
            <ChatView
              {...chatProps}
              {...index === appPane ? {} : localProps}
              pendingSessionNavigation={navigations[index]}
              onSessionNavigation={(place, options) =>
                reportPlace(index, place, options)}
              onMenuSessionsSource={menus.receive[index]}
              onNavigationIndicator={indicators.receive[index]}
              onUnattendedResults={unread.receive[index]}
              workspaceActions={chatActions}
              active={active && chatAreaShown(index)}
              interactive={focusedPane === index}
              composerAvailable={!sameSession || editorPane === index}
              preserveSessionSelection
              draftScope={index}
              otherArea={otherAreas[index]}
              openRequest={openRequests[index]}
              siblingSessionDeletion={siblingDeletions[index]}
              onSessionDeleted={(deletion) =>
                forwardSessionDeletion(index, deletion)}
              initialSessionFilters={index === 0
                ? firstSessionFilters
                : (secondSessionFilters ?? firstSessionFilters)}
              onSessionFiltersChange={(filters) => {
                if (index === 0) firstSessionFilters = filters;
                saveSessionListFilters(index, filters);
              }}
              initialSessionListOpen={sessionListsOpen[index]}
              onSessionListOpenChange={(open) =>
                changeSessionListOpen(index, open)}
              initialInfoPanelOpen={infoPanelsOpen[index]}
              onInfoPanelOpenChange={(open) => saveInfoPanelOpen(index, open)}
              sessionListCloseRequest={sessionListCloseRequests[index]}
              onDisplayedSession={(session) => (sessions[index] = session)}
            />
          {/if}
        </div>
        <div class="chat-workspace__body" hidden={kinds[index] !== 'preview'}>
          {#if previewCreated[index]}
            <LazyContent load={loadHtmlPreview}>
              {#snippet children(HtmlPreview)}
                <HtmlPreview
                  active={active &&
                    kinds[index] === 'preview' &&
                    (split || singlePane === index)}
                  workspaceActions={previewActions}
                  request={previews[index]}
                />
              {/snippet}
            </LazyContent>
          {/if}
        </div>
      </section>
    {/if}
  {/each}
</div>

<style>
  .chat-workspace {
    --bg: var(--chat-bg);
    display: flex;
    flex: 1;
    min-width: 0;
    min-height: 0;
    overflow: hidden;
    background: var(--bg);
  }
  .chat-workspace[hidden],
  .chat-workspace__pane[hidden],
  .chat-workspace__body[hidden] {
    display: none;
  }
  .chat-workspace__pane {
    display: flex;
    flex: 1;
    min-width: 0;
    min-height: 0;
    flex-direction: column;
    overflow: hidden;
    container-type: inline-size;
  }
  .split .chat-workspace__pane:first-child {
    flex: 0 0 calc(var(--pane-ratio) - 0.5px);
  }
  .chat-workspace__menu {
    position: fixed;
    z-index: var(--z-floating);
    display: flex;
    flex-direction: column;
    padding: 4px;
    overflow-y: auto;
    border: 1px solid var(--border-2);
    border-radius: var(--r-md);
    background: var(--surface-2);
    box-shadow: var(--dropdown-elevation);
  }
  .chat-workspace__menu :global(button),
  .chat-workspace__menu a {
    display: flex;
    align-items: center;
    justify-content: flex-start;
    min-height: 36px;
    padding: 8px 12px;
    font-family: var(--font-ui);
    text-transform: none;
    text-decoration: none;
    color: var(--text-med);
    font-size: var(--fs-body-sm);
    border-radius: var(--r-sm);
  }
  .chat-workspace__menu a:hover,
  .chat-workspace__menu a:focus-visible {
    color: var(--text-hi);
    background: var(--surface-3);
  }
  .chat-workspace__body {
    display: flex;
    flex: 1;
    min-width: 0;
    min-height: 0;
    overflow: hidden;
  }
  .chat-workspace__body :global(.chat-view) {
    width: 100%;
    min-width: 0;
  }
  /* A hairline between the areas. The invisible grab zone stays 9px wide and
     extends mainly into the second area, because the first area's scrollbar
     sits flush against the line. The grip appears only on hover, keyboard
     focus, or while dragging. */
  .chat-workspace__divider {
    position: relative;
    z-index: 5;
    flex: 0 0 1px;
    cursor: col-resize;
    touch-action: none;
    background: var(--border);
  }
  .chat-workspace__divider::before {
    content: '';
    position: absolute;
    inset-block: 0;
    inset-inline: -2px -6px;
  }
  .chat-workspace__divider:focus-visible {
    outline: none;
    background: var(--accent);
  }
  .chat-workspace__divider span {
    position: absolute;
    width: 3px;
    height: 32px;
    left: -1px;
    top: calc(50% - 16px);
    border-radius: 2px;
    background: var(--text-lo);
    opacity: 0;
    pointer-events: none;
    transition: opacity 120ms ease;
  }
  .chat-workspace__divider:hover span,
  .chat-workspace__divider:focus-visible span,
  .dragging .chat-workspace__divider span {
    opacity: 1;
  }
  .chat-workspace__divider:focus-visible span,
  .dragging .chat-workspace__divider span {
    background: var(--accent);
  }
  .dragging {
    user-select: none;
  }
  .dragging :global(iframe) {
    pointer-events: none;
  }
  .stacked.split {
    flex-direction: column;
  }
  .stacked .chat-workspace__divider {
    cursor: row-resize;
  }
  .stacked .chat-workspace__divider::before {
    inset-inline: 0;
    inset-block: -4px;
  }
  .stacked .chat-workspace__divider span {
    height: 3px;
    width: 32px;
    top: -1px;
    left: calc(50% - 16px);
  }
  @media (prefers-reduced-motion: reduce) {
    .chat-workspace__divider span {
      transition: none;
    }
  }
  @container (max-width: 560px) {
    .chat-workspace__body :global(.chat-header) {
      padding-inline: 10px;
      gap: 4px;
    }
    .chat-workspace__body :global(.agent-tab) {
      padding-inline: 8px;
    }
    .chat-workspace__body :global(.chat-header__project-dropdown) {
      max-width: 145px;
    }
    .chat-workspace__body :global(.chat-activity-panel) {
      max-width: calc(100% - 24px);
    }
  }
</style>
