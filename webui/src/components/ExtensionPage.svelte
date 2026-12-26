<script module>
  const loadSessionView = () => import('./SessionView.svelte');
</script>

<script>
  import '$lib/i18n/installViews.js';
  import { getContext, onDestroy, onMount, tick } from 'svelte';
  import { frameEnvelope, isPlainObject } from '$lib/extensionPageProtocol.js';
  import {
    captureDescriptor,
    descriptorIdentity,
    newNonce,
    pageUrl,
    receiveMessage,
    requestFailure,
    safeId,
    sendMessage,
    validCall,
    validListing,
    validRelatedAgent,
    searchIndex,
  } from './extensionPage/messages.js';
  import { createPageHistory } from './extensionPage/history.js';
  import { createPageInvalidations } from './extensionPage/invalidations.js';
  import { t } from '$lib/i18n.js';
  import { formatAgentAddress } from '$lib/agentAddress.js';
  import { noteExtensionPageInvalidation } from '$lib/clientMetrics.js';
  import {
    isDesktopAccessor,
    openDesktopExternalUrl,
  } from '$lib/desktopBridge.js';
  import Banner from './ui/Banner.svelte';
  import Button from './ui/Button.svelte';
  import LazyContent from './ui/LazyContent.svelte';
  import { holdOpenDialog } from './ui/modalFocus.js';
  import { createExtensionSessionEmbeds } from '$lib/extensionSessionEmbeds.svelte.js';
  import {
    sessionPresentations,
    validPageChatContext,
  } from '$lib/extensionChatContext.js';
  import { getAppChats } from '$lib/appChats.svelte.js';
  import { readPaneWidths, writePaneWidth } from '$lib/extensionPaneWidths.js';
  import { useViewMemories } from '$lib/viewMemory.svelte.js';
  import { useAutosaveContext } from '$lib/autosave.js';
  import {
    createStandaloneNavigation,
    useNavigation,
  } from '$lib/navigation.svelte.js';
  import {
    invokeExtensionPageOperation,
    invokeExtensionPageService,
    listModelFavorites,
    openExtensionPageSpecialist,
    listServerDirectory,
    setModelFavorite,
  } from '$lib/api.js';

  let {
    descriptor,
    navigation = createStandaloneNavigation(),
    theme = {},
    locale = 'en',
    timezone = 'UTC',
    subscribeInvalidations = null,
    onToast = () => {},
    onOpenSession = () => {},
    onOpenAgent = () => {},
    uiContext = {},
    apiCapabilities = { version: null, features: [] },
    onUiCommand = null,
    embedded = false,
  } = $props();
  // The page's route spells its navigation place (`/swarms/<id>`), or is ''
  // at the page's start. Back/Forward and the main navigation change the
  // place; the page changes it with `route.push` (a step) or `route.replace`
  // (a correction of the current entry).
  const route = $derived(
    navigation.place.length ? `/${navigation.place.join('/')}` : '',
  );
  const placeFromRoute = (value) => value.split('/').filter(Boolean);
  // The App navigator: its Back/Forward first close registered layers, and
  // the page's frame forwards the Back/Forward input it handles.
  const shell = useNavigation();
  const appChats = getAppChats();
  const sessionViewEvents = getContext('sessionViewEvents');
  let frame = $state.raw(null);
  let frameContext = $state.raw(null);
  let disposed = false;
  let observedDescriptor = '';
  let observedUiScope = '';
  let pageLayerOpen = $state(false);
  let offerLayerExit = $state(false);
  let layerCloseTimer;
  let contentHeight = $state(null);
  let searchEntries = $state([]);
  const embeds = createExtensionSessionEmbeds(
    (context, slot, href) => {
      post(context, {
        ...contextPayload(context),
        type: 'vbot.extension.session.reference',
        slot,
        href,
      });
    },
    (context, slot, binding) => {
      post(context, {
        ...contextPayload(context),
        type: 'vbot.extension.session.resolved',
        slot,
        binding,
      });
    },
  );
  const unregisterAutosave = useAutosaveContext().register({
    hasPending: () => frameContext?.autosavePending === true,
    flush: flushAutosave,
    release: releaseAutosave,
  });

  // Asks the current frame to save its editor; transitions share the flush
  // that runs. Every flush sent stays answerable until its result, a reload
  // or its deadline.
  function flushAutosave() {
    const context = frameContext;
    if (!context?.autosavePending) return Promise.resolve(true);
    if (context.autosaveFlush) return context.autosaveFlush.promise;
    const id = newNonce();
    let finish;
    const promise = new Promise((resolve) => {
      const timer = setTimeout(() => finish(false), 35_000);
      finish = (saved) => {
        clearTimeout(timer);
        context.autosaveFlushes.delete(id);
        if (context.autosaveFlush?.id === id) context.autosaveFlush = null;
        resolve(saved === true && frameContext === context);
      };
    });
    context.autosaveFlush = { id, promise, finish };
    context.autosaveFlushes.set(id, finish);
    post(context, {
      ...contextPayload(context),
      type: 'vbot.extension.autosave.flush',
      id,
    });
    return promise;
  }

  // The user left while the frame saves: later transitions no longer share
  // the running flush but ask the frame again, and the frame's editor stops
  // holding them for its running write unless the draft changed after that
  // write started.
  function releaseAutosave() {
    const context = frameContext;
    if (!context) return;
    context.autosaveFlush = null;
    if (!context.autosavePending) return;
    post(context, {
      ...contextPayload(context),
      type: 'vbot.extension.autosave.release',
    });
  }

  // The page's last reported state, kept by App while it lives and handed back
  // with every init, so a revisited page renders its previous state before its
  // first read returns. A new registration epoch starts empty.
  const viewMemories = useViewMemories();
  const viewMemoryKey = (captured) =>
    `extension:${captured.owner}:${captured.page}:${captured.epoch}`;

  function post(context, data, fallback = null) {
    if (disposed || frameContext !== context || !context.window) return;
    sendMessage(context, data, fallback);
  }

  // The owning page projects the editor's related identities in bounded reads.
  // Only this fixed operation runs, always for the original frame registration.
  async function readProfileTargets(context, scope, after) {
    if (frameContext !== context)
      throw new Error(t('extensions.page.invalidLink'));
    const result = await invokeExtensionPageOperation(
      context.descriptor.owner,
      'agent.profile_targets',
      after ? { scope, after } : { scope },
      { id: context.descriptor.page, epoch: context.descriptor.epoch },
    );
    if (
      frameContext !== context ||
      !Array.isArray(result?.agents) ||
      !result.agents.every(validRelatedAgent) ||
      (result.next_after != null && !safeId(result.next_after))
    )
      throw new Error(t('extensions.page.invalidLink'));
    return result;
  }

  function contextPayload(context) {
    return {
      type: 'vbot.extension.context',
      ...frameEnvelope(context),
      route,
      theme: isPlainObject(theme) ? theme : {},
      locale: typeof locale === 'string' && locale ? locale : 'en',
      timezone: typeof timezone === 'string' && timezone ? timezone : 'UTC',
      ui: isPlainObject(uiContext) ? uiContext : {},
      api: apiCapabilities,
    };
  }

  // While the page reports an open dialog or menu, it holds one layer of the
  // App navigation; Back/Forward then ask the page to close its topmost one.
  function showPageLayers(context, open) {
    clearTimeout(layerCloseTimer);
    layerCloseTimer = undefined;
    offerLayerExit = false;
    pageLayerOpen = open;
    if (open === Boolean(context.releaseLayer)) return;
    if (!open) {
      context.releaseLayer();
      context.releaseLayer = null;
      return;
    }
    const releaseDialog = holdOpenDialog();
    const releaseShellLayer =
      shell?.registerLayer({
        close: () => {
          // An unresponsive frame can cover the shell with its embedded dialog.
          // Keep a host-owned way out after Back has asked the page to close.
          layerCloseTimer ??= setTimeout(() => {
            offerLayerExit = true;
          }, 2000);
          post(context, {
            type: 'vbot.extension.layers.close',
            ...frameEnvelope(context),
          });
        },
      }) ?? (() => {});
    context.releaseLayer = () => {
      releaseShellLayer();
      releaseDialog();
    };
  }

  function invalidateContext(reason) {
    const previous = frameContext;
    frameContext = null;
    contentHeight = null;
    embeds.slots.clear();
    previous?.specialist?.close();
    searchEntries = [];
    if (previous) showPageLayers(previous, false);
    previous?.history.dispose();
    for (const finish of previous?.autosaveFlushes.values() ?? []) {
      finish(false);
    }
    if (previous?.window) {
      noteExtensionPageInvalidation(reason);
      previous.window.postMessage(
        {
          type: 'vbot.extension.invalidate',
          ...frameEnvelope(previous),
          reason,
        },
        '*',
      );
    }
  }

  function onFrameLoad() {
    invalidateContext('reload');
    const captured = captureDescriptor(descriptor);
    const child = frame?.contentWindow;
    if (disposed || !captured || !child) return;
    const context = {
      window: child,
      nonce: newNonce(),
      descriptor: captured,
      services: Array.isArray(descriptor.services)
        ? [...descriptor.services]
        : [],
      ready: false,
      allowedUrls: new Set(),
      historyScope: { key: null },
      autosaveFlushes: new Map(),
      // What changed while the browser tab was hidden (`{revision, change}`),
      // delivered once it shows again.
      heldInvalidation: null,
      // Where the App moves on the Back/Forward keys and mouse buttons (the
      // Desktop app), the page forwards the ones pressed inside its frame,
      // which never reach the App window.
      forwardsHistoryInput: shell?.handlesInput === true,
    };
    context.history = createPageHistory(context, {
      isCurrent: () => frameContext === context,
      post,
      contextPayload,
    });
    frameContext = context;
    post(context, {
      ...contextPayload(context),
      type: 'vbot.extension.init',
      forwardHistoryInput: context.forwardsHistoryInput,
      paneWidths: readPaneWidths(captured.owner),
      viewMemory: viewMemories.read(viewMemoryKey(captured)) ?? null,
    });
  }

  async function onMessage(event) {
    const context = frameContext;
    const data = receiveMessage(event, context);
    if (!data) return;
    if (data.type === 'vbot.extension.ready') {
      context.ready = true;
      post(context, contextPayload(context));
      return;
    }
    if (
      context.ready &&
      embedded &&
      uiContext.surface === 'settings.sections' &&
      data.type === 'vbot.extension.content.height' &&
      Number.isSafeInteger(data.height) &&
      data.height > 0
    ) {
      contentHeight = Math.min(data.height, 1600);
      return;
    }
    if (
      context.ready &&
      data.type === 'vbot.extension.autosave.state' &&
      typeof data.pending === 'boolean'
    ) {
      context.autosavePending = data.pending;
      return;
    }
    if (
      context.ready &&
      data.type === 'vbot.extension.view_memory' &&
      isPlainObject(data.value)
    ) {
      viewMemories.write(viewMemoryKey(context.descriptor), data.value);
      return;
    }
    if (context.ready && data.type === 'vbot.extension.pane.width') {
      writePaneWidth(context.descriptor.owner, data.key, data.width);
      return;
    }
    if (
      context.ready &&
      data.type === 'vbot.extension.layers.state' &&
      typeof data.open === 'boolean'
    ) {
      showPageLayers(context, data.open);
      return;
    }
    if (
      context.ready &&
      context.forwardsHistoryInput &&
      data.type === 'vbot.extension.history.move' &&
      (data.direction === 'back' || data.direction === 'forward')
    ) {
      if (data.direction === 'back') shell.back();
      else shell.forward();
      return;
    }
    if (
      context.ready &&
      data.type === 'vbot.extension.autosave.result' &&
      context.autosaveFlushes.has(data.id) &&
      typeof data.saved === 'boolean'
    ) {
      context.autosaveFlushes.get(data.id)(data.saved);
      return;
    }
    if (context.ready && data.type === 'vbot.extension.session.bounds') {
      embeds.position(data.slot, data.bounds);
      return;
    }
    if (context.ready && data.type === 'vbot.extension.session.references') {
      embeds.setReferences(data.slot, data.references);
      return;
    }
    if (context.ready && data.type === 'vbot.extension.session.release') {
      embeds.slots.delete(data.slot);
      return;
    }
    if (context.ready && data.type === 'vbot.extension.chat.context') {
      context.chat = validPageChatContext(data.value) ? data.value : null;
      context.chatRoute = route;
      return;
    }
    if (!context.ready || !validCall(data)) return;
    try {
      let result;
      if (data.method.startsWith('service.')) {
        const kind = data.method.slice('service.'.length);
        if (
          kind !== 'describe' &&
          (typeof data.params.name !== 'string' ||
            !isPlainObject(data.params.params))
        )
          throw new Error(t('extensions.page.requestInvalid'));
        result = await invokeExtensionPageService(
          context.descriptor.owner,
          context.descriptor.page,
          context.descriptor.epoch,
          kind,
          data.params.name ?? '',
          data.params.params ?? {},
        );
      } else if (data.method === 'search.index') {
        searchEntries = searchIndex(data.params.entries);
        result = {};
      } else if (data.method === 'ui.command') {
        if (
          !onUiCommand ||
          typeof data.params.name !== 'string' ||
          !isPlainObject(data.params.params)
        )
          throw new Error(t('extensions.page.requestInvalid'));
        result = await onUiCommand(data.params.name, data.params.params);
      } else if (
        ['external.open', 'link.open', 'media.open'].includes(data.method)
      ) {
        const external = data.method === 'external.open';
        const url = pageUrl(context, data.params.url, external);
        if (external && isDesktopAccessor())
          await openDesktopExternalUrl(url.href);
        else window.open(url.href, '_blank', 'noopener,noreferrer');
        result = {};
      } else if (
        data.method === 'operation' &&
        typeof data.params.operation === 'string' &&
        data.params.operation &&
        isPlainObject(data.params.arguments)
      )
        result = await invokeExtensionPageOperation(
          context.descriptor.owner,
          data.params.operation,
          data.params.arguments,
          { id: context.descriptor.page, epoch: context.descriptor.epoch },
        );
      else if (
        data.method.startsWith('history.') ||
        data.method.startsWith('run.')
      ) {
        result = await context.history.request(data);
      } else if (
        data.method === 'directory.list' &&
        validListing(data.params)
      ) {
        // Path fields of the page browse the server's folders, as in the app.
        result = await listServerDirectory({
          path: data.params.path ?? null,
          root: data.params.root,
          include_files: data.params.include_files === true,
          prefix: data.params.prefix ?? null,
        });
      } else if (
        (data.method === 'route.push' || data.method === 'route.replace') &&
        typeof data.params.route === 'string'
      ) {
        // A guarded navigation can wait for autosave or a user's decision.
        // Deliver its resulting context before the page continues after await.
        const place = placeFromRoute(data.params.route);
        if (data.method === 'route.push') await navigation.navigate(place);
        else await navigation.replace(place);
        await tick();
        result = {};
      } else if (data.method === 'session.embed') {
        await embeds.mount(context, data.params);
        result = {};
      } else if (
        data.method === 'chat.open_specialist' ||
        data.method === 'chat.open_app'
      ) {
        const shared = data.method === 'chat.open_app';
        const { profile, presentation = 'conversation' } = data.params;
        if (
          !appChats ||
          document.activeElement !== frame ||
          !navigator.userActivation?.isActive ||
          !sessionPresentations.includes(presentation) ||
          (shared
            ? Object.keys(data.params).length !== 0
            : typeof profile !== 'string' ||
              !/^[a-z0-9][a-z0-9_-]{0,63}$/.test(profile))
        )
          throw new Error(t('extensions.page.requestInvalid'));
        const { owner, page, epoch } = context.descriptor;
        context.specialist = appChats.openSpecialist({
          profile: shared ? 'app' : `extension:${owner}:${profile}`,
          presentation,
          title: descriptor.title,
          key: JSON.stringify([owner, page, epoch, shared ? null : profile]),
          createSession: shared
            ? undefined
            : (id) => {
                if (frameContext !== context)
                  throw new Error(t('extensions.page.reloaded'));
                return openExtensionPageSpecialist(
                  owner,
                  { id: page, epoch },
                  profile,
                  id,
                );
              },
          getUiContext: () => {
            if (frameContext !== context)
              throw new Error(t('extensions.page.reloaded'));
            return {
              view: `extension:${owner}:${page}`,
              ...(route ? { page: route.slice(0, 256) } : {}),
              ...(context.chatRoute === route ? context.chat : null),
            };
          },
        });
        result = {};
      } else if (data.method === 'agent.open') {
        const {
          agent_id: id,
          expected_incarnation: expected,
          related_scope: scope,
        } = data.params;
        if (
          !safeId(id) ||
          (expected !== undefined && !safeId(expected)) ||
          (scope !== undefined && !safeId(scope))
        )
          throw new Error(t('extensions.page.invalidLink'));
        onOpenAgent(id, {
          expectedIncarnation: expected,
          readRelatedAgents: scope
            ? (after) => readProfileTargets(context, scope, after)
            : undefined,
        });
        result = {};
      } else if (data.method === 'session.open') {
        const address = data.params.address;
        if (
          !isPlainObject(address) ||
          Object.keys(address).some(
            (key) => !['agent_id', 'project_id', 'session_id'].includes(key),
          ) ||
          !safeId(address.agent_id) ||
          !safeId(address.session_id) ||
          (address.project_id != null && !safeId(address.project_id))
        )
          throw new Error(t('extensions.page.invalidLink'));
        onOpenSession({
          agentId: formatAgentAddress(address.agent_id, address.project_id),
          sessionId: address.session_id,
        });
        result = {};
      } else if (
        data.method === 'toast' &&
        typeof data.params.message === 'string'
      ) {
        onToast(data.params.message, data.params.variant);
        result = {};
      } else if (data.method === 'favorite_models.list') {
        result = await listModelFavorites();
      } else if (
        data.method === 'favorite_models.set' &&
        typeof data.params.model === 'string' &&
        typeof data.params.favorite === 'boolean'
      ) {
        result = await setModelFavorite(
          data.params.model,
          data.params.favorite,
        );
      } else throw new Error('Extension capability is unavailable');
      post(context, {
        type: 'vbot.extension.result',
        ...frameEnvelope(context),
        id: data.id,
        result,
      });
    } catch (error) {
      post(context, {
        type: 'vbot.extension.error',
        ...frameEnvelope(context),
        id: data.id,
        error: error.message,
        ...requestFailure(error, data.method),
      });
    }
  }

  $effect.pre(() => {
    const identity = descriptorIdentity(descriptor);
    if (observedDescriptor && observedDescriptor !== identity)
      invalidateContext('descriptor_changed');
    observedDescriptor = identity;
  });

  // A retained inline view must not apply a queued action to another Session
  // or Tool row. A new scope starts a fresh handshake without reloading assets.
  $effect.pre(() => {
    const next = JSON.stringify([
      uiContext?.context?.agent_id,
      uiContext?.context?.session_id,
      uiContext?.context?.project_id,
      uiContext?.context?.run_id,
      uiContext?.context?.tool_call_id,
      uiContext?.context?.message_id,
      uiContext?.context?.editor_mode,
    ]);
    if (observedUiScope && next !== observedUiScope && frameContext)
      onFrameLoad();
    observedUiScope = next;
  });

  // Sends route and display changes to the ready frame. The payload is read
  // before the readiness check: `ready` is a plain field, so an effect that
  // first ran before the frame's Ready would otherwise never rerun.
  $effect(() => {
    const context = frameContext;
    if (!context) return;
    const payload = contextPayload(context);
    if (context.ready) post(context, payload);
  });

  const { forwardInvalidation, onVisibilityChange } = createPageInvalidations({
    getContext: () => frameContext,
    post,
    refreshEmbeds: () => embeds.refresh(),
  });
  $effect(() => subscribeInvalidations?.(forwardInvalidation));

  onMount(() => {
    window.addEventListener('message', onMessage);
    document.addEventListener('visibilitychange', onVisibilityChange);
  });
  onDestroy(() => {
    disposed = true;
    unregisterAutosave();
    invalidateContext('disposed');
    window.removeEventListener('message', onMessage);
    document.removeEventListener('visibilitychange', onVisibilityChange);
  });
</script>

{#if descriptor?.entry_url}
  {#each searchEntries as entry (entry.id)}
    <button
      type="button"
      hidden
      data-search-label={entry.label}
      data-search-terms={entry.terms}
      data-extension-search
      onclick={() => {
        if (!frameContext?.ready) return;
        post(frameContext, {
          ...contextPayload(frameContext),
          type: 'vbot.extension.search.reveal',
          id: entry.id,
        });
        frame?.focus({ preventScroll: true });
      }}>{entry.label}</button
    >
  {/each}
  <div
    class="extension-page"
    style:height={contentHeight ? `${contentHeight}px` : undefined}
  >
    <iframe
      class:extension-page--layer={embedded && pageLayerOpen}
      bind:this={frame}
      title={descriptor.title}
      sandbox="allow-scripts"
      allow="clipboard-write *"
      src={descriptor.entry_url}
      onload={onFrameLoad}
    ></iframe>
    {#if offerLayerExit}
      <div class="extension-layer-exit" class:embedded>
        <Button onClick={() => showPageLayers(frameContext, false)}
          >{t('extensions.page.returnToApp')}</Button
        >
      </div>
    {/if}
    {#each embeds.slots as [slot, view] (slot)}
      {#if (view.address || view.draft) && view.bounds}
        {@const bounds = view.bounds}
        <div
          class="session-embed"
          hidden={!view.visible || pageLayerOpen}
          style:left={`${bounds.x}px`}
          style:top={`${bounds.y}px`}
          style:width={`${bounds.width}px`}
          style:height={`${bounds.height}px`}
          style:clip-path={`inset(${bounds.clip.map((n) => n + 'px').join(' ')})`}
        >
          {#if view.error}
            <Banner variant="error" role="alert">
              {view.error}
              {#if view.replaced && sessionViewEvents?.()?.onNavigateToSession}
                <Button
                  variant="tertiary"
                  onClick={() =>
                    view.refresh({
                      openReplacement: sessionViewEvents().onNavigateToSession,
                    })}>{t('chat.openReplacementInChat')}</Button
                >
              {:else if !view.replaced}
                <Button variant="tertiary" onClick={() => view.refresh()}
                  >{t('common.retry')}</Button
                >
              {/if}
            </Banner>
          {:else}
            <LazyContent load={loadSessionView}>
              {#snippet children(View)}
                <View
                  address={view.address}
                  presentation={view.presentation}
                  active={Boolean(view.visible && !pageLayerOpen)}
                  readOnly={!view.draft && !view.writable}
                  draft={view.draft}
                  monitor={view.monitor}
                  references={view.references}
                />
              {/snippet}
            </LazyContent>
          {/if}
        </div>
      {/if}
    {/each}
  </div>
{:else}
  <Banner variant="error">{t('extensions.pageUnavailable')}</Banner>
{/if}

<style>
  .extension-page {
    position: relative;
    width: 100%;
    height: var(--contribution-height, 100%);
    min-height: 0;
    overflow: clip;
  }
  .session-embed {
    position: absolute;
    overflow: hidden;
    contain: strict;
    background: var(--surface);
  }
  iframe {
    display: block;
    width: 100%;
    height: 100%;
    min-height: 0;
    border: 0;
    background: var(--surface);
  }
  .extension-page--layer {
    position: fixed;
    inset: 0;
    z-index: 1200;
    width: 100vw;
    height: 100dvh;
  }
  .extension-layer-exit {
    position: absolute;
    inset-block-start: var(--space-md);
    inset-inline-end: var(--space-md);
  }
  .extension-layer-exit.embedded {
    position: fixed;
    z-index: 1201;
  }
</style>
