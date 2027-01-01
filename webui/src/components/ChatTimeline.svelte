<script>
  import ContributionSurface from './extensions/ContributionSurface.svelte';
  import { setContext, tick, untrack } from 'svelte';

  import {
    conversationTimelineRows,
    createTimelineDates,
    formatDate,
    groupTransientCards,
    groupRunChildren,
    visibleRunChildren,
    userContentBlocks,
    labelForEvent,
    latestLiveClockStart,
    createRunSpanLookup,
    timestampForItem,
  } from '$lib/chatTimelinePresentation.js';
  import { t } from '$lib/i18n.js';
  import { createChatScrollController } from '$lib/chatScroll.js';
  import { timelineRowsForViewport } from '$lib/chatTimeline.js';
  import { locateSearchHit } from '$lib/chatState/sessionSearch.svelte.js';
  import { searchRange } from './chat/searchHighlight.svelte.js';
  import { nestedScrollConsumes } from '$lib/boundedScroll.js';
  import { provideMountHold } from '$lib/mountHold.js';

  import ChatAssistantRun from './chat/ChatAssistantRun.svelte';
  import ChatTimelineEntry from './chat/ChatTimelineEntry.svelte';
  import { createTimelineAnnouncer } from './chat/timelineAnnouncer.js';
  import {
    createTimelineViewState,
    provideTimelineViewState,
  } from './chat/timelineViewState.svelte.js';
  import { selectedFileText } from './chat/deliveredFiles.js';
  import MediaLightbox from './MediaLightbox.svelte';
  import Banner from './ui/Banner.svelte';
  import Button from './ui/Button.svelte';
  import ContextMenu from './ui/ContextMenu.svelte';
  import { contextMenuAnchor } from './ui/contextMenu.js';
  import CopyButton from './ui/CopyButton.svelte';
  import EmptyState from './ui/EmptyState.svelte';
  import SessionKindIcon from './sessions/SessionKindIcon.svelte';
  import { sessionKindIcon } from './sessions/kindIcons.js';

  let {
    uiContext = {},
    active = true,
    onToast = () => {},
    onPreviewFile = null,
    // The displayed Session's rendered rows, projected once by the owner
    // through `visibleTimelineItemsForRender()`.
    timelineItems: sourceTimelineItems = [],
    // Key of the displayed Session: per-Session scroll memory and follow
    // requests.
    sessionKey = '',
    historyGeneration = '',
    searchTarget = null,
    // The displayed Session's current Run; while it runs, its Tool rows offer
    // the server-advertised Move to background action.
    currentRun = null,
    runRetry = null,
    agentName = '',
    chatWorkingMode = 'normal',
    presentation = 'full',
    readOnly = false,
    transientCards = [],
    submittedTurnScrollKey = 0,
    // Explicit navigation through a Sub-Agent row starts that Session as a
    // live tail even when its ordinary per-Session viewport was saved higher
    // in History. Passive restoration does not send this request.
    followSessionRequest = null,
    subAgentStatuses = {},
    backgroundCommandStatuses = {},
    commandStatuses = {},
    // The Session waits for work that will wake it (Session activity); its
    // latest Run's footer says so.
    sessionWaiting = false,
    // When the Session's current work span began while it is working or
    // waiting (Session activity), else null; its latest Run's footer counts
    // from there.
    sessionWorkStartedAt = null,
    sessionWorkSpanId = null,
    onNavigateToSubAgent = () => {},
    forkSource = null,
    onNavigateToParentSession = () => {},
    // Open in split view for Sub-Agent links (`{ label, open(target) }`, with
    // the link's `{ agentId, sessionId }` target); null offers no link menu.
    otherArea = null,
    onCancelToolCall = null,
    onStopBackgroundCommand = null,
    onBackgroundToolCall = () => {},
    onCancelSubAgent = () => {},
    // Why User messages cannot be edited right now; '' allows editing.
    messageEditingDisabledReason = '',
    onEditMessage = async () => false,
    onChooseModel = null,
    onClaudeCodeLogin = null,
    hasOlderHistory = false,
    loadingOlderHistory = false,
    olderHistoryError = '',
    // Whether to show initial History loading feedback; the owner may delay it.
    loadingHistory = false,
    // Only resolved History (or a draft with no Session) can be called empty,
    // independently of when loading feedback becomes visible.
    historyLoaded = true,
    onLoadOlder = async () => false,
    onLoadRunHistory = async () => false,
    runHistoryError = () => '',
    // Reads the complete arguments and result of a Tool row: { runId, toolId }.
    onLoadToolCall = null,
    // Reports the scroller's real scrollbar width (0 with overlay
    // scrollbars) so ChatView can keep the floating composer stack clear of
    // the scrollbar column.
    onScrollbarWidthChange = () => {},
  } = $props();

  const conversation = $derived(presentation === 'conversation');
  const workingMode = $derived(
    presentation === 'compact' ? 'compact' : chatWorkingMode,
  );
  const presentedItems = $derived(
    conversation
      ? conversationTimelineRows(sourceTimelineItems)
      : sourceTimelineItems,
  );
  const timelineItems = $derived(
    timelineRowsForViewport(presentedItems, workingMode),
  );
  // Keyed by source item id: every viewport part of a Run carries its Run's.
  const latestRun = $derived(
    sourceTimelineItems.findLast((item) => item.type === 'assistant_run'),
  );
  const latestRunItemId = $derived(latestRun?.id ?? null);
  const retryItemId = $derived(
    runRetry && latestRun?.runId === runRetry.runId ? latestRunItemId : null,
  );
  const firstRunWithOlderHistory = $derived(
    hasOlderHistory
      ? sourceTimelineItems.find((item) => item.type === 'assistant_run')
      : null,
  );
  const spanLookup = createRunSpanLookup();
  const runSpanFor = $derived(
    spanLookup(sourceTimelineItems, sessionWorkStartedAt, sessionWorkSpanId),
  );

  let nowMs = $state(Date.now());

  // The open Sub-Agent link menu (./ui/ContextMenu.svelte), or null.
  let subAgentMenu = $state(null);

  function openSubAgentMenu(event, target) {
    event.preventDefault();
    subAgentMenu = {
      ...contextMenuAnchor(event),
      label: t('chat.subagent.openSession'),
      items: [
        {
          id: 'open-in-other-area',
          label: otherArea.label,
          onSelect: () => otherArea.open(target),
        },
      ],
    };
  }
  // Transient cards interleaved with the timeline: each renders after the
  // item it was anchored to; a card whose anchor is gone after a history
  // reload keeps its chronological position by creation time (see
  // `groupTransientCards`).
  const emptyTransientGroups = groupTransientCards([], []);
  let transientCardGroups = $derived(
    transientCards.length
      ? groupTransientCards(timelineItems, transientCards)
      : emptyTransientGroups,
  );
  const datesFor = createTimelineDates();
  const dates = $derived(datesFor(timelineItems));
  let scrollContainer = $state();
  let timelineContent = $state();
  let lightboxImage = $state(null);
  setContext('chatFiles', {
    get active() {
      return active;
    },
    get onPreviewFile() {
      return onPreviewFile;
    },
    onToast: (toast) => onToast(toast),
    showMedia: ({ kind, url, filename }, onDownload) => {
      lightboxImage = { kind, src: url, filename, onDownload };
    },
  });
  // Disclosure and pending-action state of the rows, per displayed Session;
  // rows read it through context so it outlives their components.
  const viewState = provideTimelineViewState(
    createTimelineViewState(
      () => readOnly,
      () => searchTarget,
    ),
  );
  // Text of the polite live region: only genuinely new content (see
  // `timelineAnnouncer.js`), never rows the window mounts while scrolling.
  const announcer = createTimelineAnnouncer();
  let announcement = $state('');
  let announcedSessionKey = null;
  // Bumped whenever the scroll controller changes which rows to mount.
  let windowVersion = $state(0);
  let controllerReady = $state(false);
  // The rows and spacers to mount, decided by the scroll controller: every
  // row until the timeline has shown layout, then the rows in and around the
  // viewport plus held rows, with spacers standing in for the rest. Nothing
  // before the controller exists; it is created as soon as the scroller
  // binds, within the same update.
  let renderEntries = $derived.by(() => {
    windowVersion;
    const items = timelineItems;
    const key = sessionScrollKey;
    return controller ? controller.renderPlan(items, key) : [];
  });
  // The running Run's row stays mounted while the user reads elsewhere, so
  // its live output (a fresh speech result starting to play) does not depend
  // on the scroll position.
  let runningRowId = $derived(
    currentRun?.status === 'running'
      ? (timelineItems.findLast(
          (item) =>
            item.type === 'assistant_run' && item.runId === currentRun.runId,
        )?.id ?? '')
      : '',
  );
  let showJumpToLatest = $state(false);
  let transientCardIds = $derived(
    transientCards.map((card) => card.id).join(','),
  );
  let sessionScrollKey = $state(null);
  let handledFollowSessionRequestId = 0;
  // Owns follow/reading modes, per-Session viewports, programmatic writes,
  // and user-scroll classification. Created once the scroll container binds.
  let controller = null;

  function showsWaitingFooter(item) {
    return sessionWaiting && (item.sourceItemId ?? item.id) === latestRunItemId;
  }

  // Only mounted rows can display a clock. A completed Run may still own
  // a waiting footer, a running Sub-Agent or a background command.
  const clockStarts = $derived(
    Object.fromEntries(
      renderEntries.flatMap(({ item }) => {
        if (item?.type !== 'assistant_run') return [];
        const start = latestLiveClockStart(
          [item],
          subAgentStatuses,
          backgroundCommandStatuses,
          commandStatuses,
          {
            waiting: showsWaitingFooter(item),
            workStartedAt: sessionWorkStartedAt,
          },
        );
        return start === null ? [] : [[item.id, start]];
      }),
    ),
  );
  const clockStart = $derived.by(() => {
    const times = Object.values(clockStarts);
    return times.length ? Math.max(...times) : null;
  });
  $effect(() => {
    const latestStart = clockStart;
    if (latestStart === null) return;

    let timeoutId = null;
    let disposed = false;
    const clearClock = () => {
      if (timeoutId !== null) {
        clearTimeout(timeoutId);
        timeoutId = null;
      }
    };
    const scheduleClock = () => {
      clearClock();
      if (disposed || document.hidden) {
        return;
      }
      // Match formatDurationMs's precision. Align to the time being shown
      // so callback delays never accumulate into missed tenths or seconds.
      const elapsed = Math.max(0, Date.now() - latestStart);
      const interval = elapsed < 10_000 ? 100 : 1000;
      const delay = interval - (elapsed % interval);
      timeoutId = setTimeout(() => {
        timeoutId = null;
        nowMs = Date.now();
        scheduleClock();
      }, delay);
    };
    const handleVisibilityChange = () => {
      if (document.hidden) {
        clearClock();
        return;
      }
      nowMs = Date.now();
      scheduleClock();
    };

    document.addEventListener('visibilitychange', handleVisibilityChange);
    nowMs = Date.now();
    scheduleClock();
    return () => {
      disposed = true;
      clearClock();
      document.removeEventListener('visibilitychange', handleVisibilityChange);
    };
  });

  // Runs before every DOM update so a session switch saves the outgoing
  // viewport against the still-mounted content. The controller itself is
  // created here too, guaranteeing it exists before any consumer runs.
  $effect.pre(() => {
    const container = scrollContainer;
    if (!container || !timelineContent) {
      return;
    }
    if (!controller) {
      controller = createChatScrollController(container, {
        content: timelineContent,
        onViewChanged: syncJumpToLatestVisibility,
        onWindowChanged: () => {
          windowVersion += 1;
        },
        shouldLoadOlder: shouldLoadOlderHistory,
        hasOlderHistoryError: () =>
          Boolean(olderHistoryError && hasOlderHistory),
        requestLoadOlder: () => onLoadOlder?.(),
        requestLoadRunHistory: ({ runId, before }) =>
          onLoadRunHistory?.({ run_id: runId, before }),
      });
      controllerReady = true;
      windowVersion += 1;
    }
    const key = viewState.setSession(sessionKey, historyGeneration);
    if (key !== untrack(() => sessionScrollKey)) {
      sessionScrollKey = key;
      subAgentMenu = null;
      lightboxImage = null;
      controller.sessionChanged(key);
    }
  });

  $effect(() => {
    return () => {
      controller?.destroy();
      controller = null;
    };
  });

  // Measure window changes synchronously. At initial mount the contribution
  // can still be waiting for its first rows when this parent effect runs.
  $effect(() => {
    const entries = renderEntries;
    untrack(() => {
      if (entries.length && !timelineContent?.firstElementChild) {
        tick().then(() => {
          if (controller && entries === renderEntries) controller.rendered();
        });
      } else controller?.rendered();
    });
  });

  $effect(() => {
    const items = presentedItems;
    const cards = transientCards;
    const key = sessionScrollKey;
    const text = announcer.update(items, cards, key, {
      loading: loadingHistory,
    });
    untrack(() => {
      if (key !== announcedSessionKey) {
        announcedSessionKey = key;
        announcement = '';
      }
      if (text) {
        announcement = text;
      }
    });
  });

  $effect(() => {
    // A Fork can share the Run id but has a different window.
    sessionScrollKey;
    const id = runningRowId;
    if (!controllerReady || !id) {
      return undefined;
    }
    return untrack(() => controller?.hold(id));
  });

  // Row content with ongoing interaction (a playing player, an inline edit)
  // keeps its row mounted while it is scrolled out of the window.
  provideMountHold((element) => {
    const id = element?.closest?.('[data-timeline-item-id]')?.dataset
      .timelineItemId;
    return (id !== undefined && controller?.hold(id)) || (() => {});
  });

  $effect(() => {
    const requestId = followSessionRequest?.requestId ?? 0;
    const targetSessionKey = followSessionRequest?.sessionKey ?? '';
    if (
      requestId <= handledFollowSessionRequestId ||
      !targetSessionKey ||
      targetSessionKey !== sessionKey
    ) {
      return;
    }
    handledFollowSessionRequestId = requestId;
    const scope = sessionScrollKey;
    // Overrides whatever passive restore was prepared for this session:
    // an explicit Sub-Agent visit always opens at the bottom, following.
    // Deferred so the read sees the controller even when this effect runs
    // ahead of its creation during mount.
    tick().then(() => {
      if (scope !== sessionScrollKey) return;
      controller?.forceFollowOnNextRestore();
      controller?.contentChanged();
    });
  });

  // A submitted turn pins the viewport to the bottom so the incoming
  // response is always visible. The controller follows the live tail as
  // content streams in.
  let lastSubmittedTurnScrollKey = 0;
  $effect(() => {
    if (submittedTurnScrollKey > lastSubmittedTurnScrollKey) {
      lastSubmittedTurnScrollKey = submittedTurnScrollKey;
      const scope = sessionScrollKey;
      tick().then(() => {
        if (scope === sessionScrollKey) controller?.pinToBottom();
      });
    }
  });

  // Content changes (streaming deltas, history pages, transient cards)
  // re-run the coordination. Rows are immutable (`chatTimeline.js`): every
  // change arrives as a new rows array, so its identity is the change signal.
  // The controller coalesces through one animation frame — the same frame
  // boundary the browser scrolls on. Deferred so the read sees the controller
  // even when this effect runs ahead of its creation during mount.
  $effect(() => {
    timelineItems;
    transientCardIds;
    // A bounded History page can have a cursor but no visible rows.
    historyLoaded;
    hasOlderHistory;
    loadingOlderHistory;
    tick().then(() => controller?.contentChanged());
  });

  // Delegated click handling is needed because Markdown images are rendered
  // through {@html}. Input listeners feed real-user signals to the scroll
  // controller before the browser scrolls, so a concurrent render cannot
  // undo the movement.
  $effect(() => {
    const container = scrollContainer;
    if (!container) {
      return undefined;
    }
    let touchY = null;
    // Input that a nested scroll box (Tool output, diffs) moves leaves the
    // timeline where it is, so it must not release the follow pin.
    const noteMotion = (event, delta) => {
      const upward = delta < 0;
      if (!delta || nestedScrollConsumes(event.target, container, upward))
        return;
      controller?.noteUserInput({ upward });
    };
    const handleWheel = (event) => noteMotion(event, event.deltaY);
    const handleTouchStart = (event) => {
      controller?.noteUserInput();
      touchY = event.touches?.[0]?.clientY ?? null;
    };
    const handleTouchMove = (event) => {
      const nextTouchY = event.touches?.[0]?.clientY ?? null;
      if (touchY !== null && nextTouchY !== null)
        noteMotion(event, touchY - nextTouchY);
      touchY = nextTouchY;
    };
    const handleKeyDown = (event) => {
      const target = event.target;
      if (
        event.defaultPrevented ||
        target?.isContentEditable ||
        target?.closest?.('textarea, input, select, [role="textbox"]') ||
        (event.key === ' ' &&
          target?.closest?.('button, summary, [role="button"]'))
      )
        return;
      if (['ArrowUp', 'PageUp', 'Home'].includes(event.key))
        noteMotion(event, -1);
      else if (['ArrowDown', 'PageDown', 'End'].includes(event.key))
        noteMotion(event, 1);
      else if (event.key === ' ') noteMotion(event, event.shiftKey ? -1 : 1);
    };
    // A native selection normally also puts HTML (including signed href and
    // src attributes) on the clipboard. Keep just the reader's selected text
    // if it touches a delivered file, even when it starts outside that link.
    const copySelection = (event) => {
      if (event.defaultPrevented || !event.clipboardData) return;
      for (const file of container.querySelectorAll('[data-delivery]')) {
        const text = selectedFileText(file);
        if (text === null) continue;
        event.preventDefault();
        event.clipboardData.setData('text/plain', text);
        break;
      }
    };
    document.addEventListener('copy', copySelection);
    container.addEventListener('click', handleTimelineClick);
    container.addEventListener('wheel', handleWheel, {
      passive: true,
    });
    container.addEventListener('touchstart', handleTouchStart, {
      passive: true,
    });
    container.addEventListener('touchmove', handleTouchMove, {
      passive: true,
    });
    container.addEventListener('pointerdown', handlePointerDown);
    container.addEventListener('keydown', handleKeyDown);
    return () => {
      document.removeEventListener('copy', copySelection);
      container.removeEventListener('click', handleTimelineClick);
      container.removeEventListener('wheel', handleWheel);
      container.removeEventListener('touchstart', handleTouchStart);
      container.removeEventListener('touchmove', handleTouchMove);
      container.removeEventListener('pointerdown', handlePointerDown);
      container.removeEventListener('keydown', handleKeyDown);
    };
  });

  function handlePointerDown(event) {
    controller?.noteUserInput({ pointer: event });
  }

  // The scroller's real scrollbar width (0 with overlay scrollbars), so the
  // floating composer stack can end before the scrollbar column instead of
  // covering it. Observe the container itself because loading History can
  // introduce a classic scrollbar without resizing the window; that shrinks
  // the content box and must update the overlay inset immediately.
  $effect(() => {
    const container = scrollContainer;
    if (!container) {
      return undefined;
    }
    const reportWidth = () => {
      onScrollbarWidthChange(container.offsetWidth - container.clientWidth);
    };
    reportWidth();
    const observer =
      typeof ResizeObserver === 'function'
        ? new ResizeObserver(reportWidth)
        : null;
    observer?.observe(container);
    window.addEventListener('resize', reportWidth);
    return () => {
      observer?.disconnect();
      window.removeEventListener('resize', reportWidth);
    };
  });

  function handleTimelineClick(event) {
    const target = event.target;
    // Let the reader start at the first call even when the timeline was
    // following the bottom. Only a user toggle should move the reading point.
    const calls = target.closest?.('.tool-code-calls > summary')?.parentElement;
    if (calls) {
      calls.addEventListener(
        'toggle',
        async () => {
          await tick();
          if (calls.isConnected)
            controller?.noteUserInput({ disclosure: true });
        },
        { once: true },
      );
      return;
    }
    const image = target instanceof HTMLImageElement ? target : null;
    if (target.closest?.('[data-delivery]')) return;
    const attachment = image?.closest('a.inline-attachment');
    if (!attachment && !image?.closest('[data-external-image]')) {
      return;
    }
    // Let modifier clicks follow the original attachment link.
    if (event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) {
      return;
    }
    event.preventDefault();
    lightboxImage = {
      kind: 'image',
      src: attachment?.href ?? (image.currentSrc || image.src),
      filename: image.alt,
    };
  }

  function closeLightbox() {
    lightboxImage = null;
  }

  function isReasoningOpen(id) {
    return viewState.isOpen(`reasoning:${id}`);
  }

  export async function revealSearchHit(destination, current) {
    const scope = sessionScrollKey;
    await tick();
    if (!current() || !controller || scope !== sessionScrollKey) return false;
    const found = locateSearchHit(
      timelineItems,
      destination.hit,
      destination.itemId,
    );
    if (!found) return false;
    const { row, child, message } = found;
    if (child && workingMode === 'compact') {
      const group = groupRunChildren(
        visibleRunChildren(row),
        workingMode,
        presentation === 'compact',
        transientCardGroups.byRunPart.get(row.id),
      ).find((group) => group.children?.includes(child));
      if (group) viewState.setOpen(group.id, true);
    }
    if (message.role === 'user') {
      // Steer renders its own message entry inside the Run.
      const key = child?.id ?? row.id;
      viewState.setOpen(`user-text:${key}`, true);
      userContentBlocks(message).forEach((block, index) =>
        viewState.setOpen(
          `${block.type === 'text' ? 'user-text' : 'user-transcription'}-${index}:${key}`,
          true,
        ),
      );
    }
    controller.revealRow(row.id);
    await tick();
    if (!current() || !controller || scope !== sessionScrollKey) return false;
    const rowElement = Array.from(
      timelineContent.querySelectorAll('[data-timeline-item-id]'),
    ).find((el) => el.dataset.timelineItemId === row.id);
    const element = Array.from(
      rowElement?.querySelectorAll('[data-search-message]') ?? [],
    ).find((el) => el.dataset.searchMessage === (child?.id ?? row.id));
    if (!rowElement) return false;
    // A contribution can hide the built-in Markdown body. Its timeline
    // row is still a valid destination for this persisted message.
    const anchor = element ?? rowElement;
    controller.alignSearchMatch(anchor, searchRange(anchor));
    if (!window.matchMedia?.('(prefers-reduced-motion: reduce)').matches)
      anchor.animate?.(
        [
          { backgroundColor: 'var(--surface-2)' },
          { backgroundColor: 'transparent' },
        ],
        { duration: 800 },
      );
    return true;
  }

  function setReasoningOpen(id, isOpen) {
    viewState.setOpen(`reasoning:${id}`, isOpen);
  }

  function shouldRenderTimelineDateSeparator(itemIndex) {
    if (!dates.multiple || itemIndex === undefined) {
      return false;
    }

    const currentDateKey = dates.keys[itemIndex];
    return Boolean(
      currentDateKey && currentDateKey !== dates.keys[itemIndex - 1],
    );
  }

  function syncJumpToLatestVisibility() {
    showJumpToLatest = Boolean(
      sessionScrollKey &&
      scrollContainer &&
      controller &&
      !controller.isNearBottom(),
    );
  }

  function jumpToLatest() {
    if (!sessionScrollKey || !scrollContainer) {
      return;
    }
    controller?.pinToBottom();
  }

  function shouldLoadOlderHistory() {
    return (
      historyLoaded &&
      hasOlderHistory &&
      !loadingOlderHistory &&
      Boolean(scrollContainer)
    );
  }
</script>

{#snippet historyGap(gap)}
  {@const error = runHistoryError(gap)}
  <div
    class="run-history-gap"
    aria-hidden={error ? undefined : 'true'}
    data-history-gap={gap.run_id}
    data-history-gap-before={gap.before}
  >
    {#if error}
      <Banner variant="error" role="alert">
        <span>{error}</span>
        <Button
          variant="tertiary"
          onClick={() => controller?.retryRunHistory(gap)}
          >{t('common.retry')}</Button
        >
      </Banner>
    {/if}
  </div>
{/snippet}

{#snippet timelineContribution()}
  {#if olderHistoryError && hasOlderHistory}
    <Banner variant="error" role="alert">
      <span>{olderHistoryError}</span>
      <Button variant="tertiary" onClick={() => controller?.retryOlderHistory()}
        >{t('common.retry')}</Button
      >
    </Banner>
  {/if}
  {#if timelineItems.length === 0 && transientCards.length === 0}
    {#if loadingHistory}
      <!-- While history is loading, a quiet placeholder — flashing the
               "No messages yet" empty state would be a lie for a session whose
               messages just have not arrived yet. -->
      <Banner variant="neutral" class="chat-timeline-loading">
        {t('loading.history')}
      </Banner>
    {:else if historyLoaded && !hasOlderHistory}
      <EmptyState
        fill
        class="chat-timeline-empty"
        title={conversation && sourceTimelineItems.length
          ? t('chat.noConversationMessages')
          : t('chat.historyEmptyTitle')}
        description={readOnly || sourceTimelineItems.length
          ? ''
          : t('chat.historyEmpty')}
      >
        {#snippet icon()}
          <svg viewBox="0 0 32 32" width="38" height="38">
            <path d="M5 7h22v14H16l-6 5v-5H5z" />
          </svg>
        {/snippet}
      </EmptyState>
    {/if}
  {:else}
    <!-- A Fork inherits the row ids, never an editor or Widget frame. -->
    {#key sessionScrollKey}
      {#each transientCardGroups.leading as card (card.id)}
        {@render transientCard(card)}
      {/each}
      {#each renderEntries as entry (entry.key)}
        {#if entry.spacer}
          <div
            class="timeline-spacer"
            data-timeline-spacer
            aria-hidden="true"
            style:height={`${entry.height}px`}
          ></div>
        {:else}
          {@render timelineRow(entry.item, entry.index)}
        {/if}
      {/each}
      {#each transientCardGroups.trailing as card (card.id)}
        {@render transientCard(card)}
      {/each}
    {/key}
  {/if}
{/snippet}

<div class="chat-timeline">
  <section class="messages" bind:this={scrollContainer}>
    <div class="messages__range">
      <div class="messages__content" bind:this={timelineContent}>
        <ContributionSurface
          surface="chat.timeline"
          context={{
            ...uiContext,
            run_id: currentRun?.runId ?? uiContext.run_id ?? '',
            run_active:
              uiContext.run_active ?? currentRun?.status === 'running',
          }}
          data={{ items: presentedItems }}
          commands={{ 'timeline.latest': () => jumpToLatest() }}
          builtins={[
            {
              id: 'core:chat.timeline',
              title: t('chat.title'),
              order: 10,
              render: timelineContribution,
            },
          ]}
        />
      </div>
    </div>
  </section>
  {#if showJumpToLatest}
    <Button
      variant="secondary"
      icon
      class="chat-timeline__jump-latest"
      ariaLabel={t('chat.jumpToLatest')}
      tooltip={t('chat.jumpToLatest')}
      onClick={jumpToLatest}
    >
      <svg viewBox="0 0 24 24" width="16" height="16" aria-hidden="true">
        <path d="m6 9 6 6 6-6M12 4v11" />
      </svg>
    </Button>
  {/if}
  <div class="chat-timeline__announcer" role="status" aria-live="polite">
    {announcement}
  </div>
</div>

<ContextMenu menu={subAgentMenu} onClose={() => (subAgentMenu = null)} />

{#snippet retryButton()}
  {#if runRetry}
    <Button
      variant="secondary"
      tooltip={t('chat.retryRunHint')}
      loading={runRetry.pending}
      onClick={runRetry.submit}
    >
      {t('chat.retryRun')}
    </Button>
  {/if}
{/snippet}

{#snippet timelineRow(item, itemIndex)}
  <div
    class="timeline-item"
    class:timeline-item--inherited={item.inherited}
    data-timeline-item-id={item.id}
  >
    {#if shouldRenderTimelineDateSeparator(itemIndex)}
      <div class="date-sep">
        {formatDate(timestampForItem(item))}
      </div>
    {/if}
    {#if item.type === 'run_status'}
      <div class="run-footer">
        {item.status === 'running'
          ? t('chat.working.active')
          : labelForEvent({ type: `run_${item.status}` })}
        {#if item.id === retryItemId}
          {@render retryButton()}
        {/if}
      </div>
    {:else if item.type === 'history_gap'}
      {@render historyGap(item)}
    {:else if item.type === 'assistant_run'}
      <ChatAssistantRun
        {historyGap}
        {transientCard}
        commandReplies={transientCardGroups.byRunPart.get(item.id)}
        {uiContext}
        {item}
        {agentName}
        chatWorkingMode={workingMode}
        summarizeSingleSteps={presentation === 'compact'}
        {subAgentStatuses}
        {backgroundCommandStatuses}
        {commandStatuses}
        sessionWaiting={showsWaitingFooter(item)}
        retryButton={(item.sourceItemId ?? item.id) === retryItemId
          ? retryButton
          : null}
        sessionWorkStartedAt={(item.sourceItemId ?? item.id) === latestRunItemId
          ? sessionWorkStartedAt
          : null}
        footerRuns={runSpanFor(item.sourceItemId ?? item.id)?.footerRuns ??
          null}
        headerRuns={runSpanFor(item.sourceItemId ?? item.id)?.headerRuns ??
          null}
        {firstRunWithOlderHistory}
        nowMs={Object.hasOwn(clockStarts, item.id) ? nowMs : undefined}
        {isReasoningOpen}
        onReasoningOpenChange={setReasoningOpen}
        {onNavigateToSubAgent}
        onSubAgentContextMenu={otherArea ? openSubAgentMenu : null}
        {onCancelToolCall}
        {onStopBackgroundCommand}
        {onBackgroundToolCall}
        loadToolCall={onLoadToolCall}
        backgroundToolCallIds={currentRun?.runId === item.runId &&
        currentRun.status === 'running'
          ? (currentRun.controls?.background_tool_call_ids ?? [])
          : []}
        {onCancelSubAgent}
        {messageEditingDisabledReason}
        {onEditMessage}
      />
    {:else}
      <ChatTimelineEntry
        {uiContext}
        {item}
        {agentName}
        {isReasoningOpen}
        onReasoningOpenChange={setReasoningOpen}
        {messageEditingDisabledReason}
        {onEditMessage}
        {onChooseModel}
        {onClaudeCodeLogin}
        {onNavigateToSubAgent}
        onSubAgentContextMenu={otherArea ? openSubAgentMenu : null}
      />
    {/if}
    {#if item.inherited && !timelineItems[itemIndex + 1]?.inherited}
      <div class="date-sep fork-sep">
        <span class="fork-sep__label">
          <SessionKindIcon icon={sessionKindIcon({ kind: 'fork' })} />
          {#if forkSource}
            {t('chat.continuedFrom')}
            <Button
              variant="tertiary"
              class="fork-sep__source"
              tooltip={{ text: forkSource.displayName, whenTruncated: true }}
              onClick={() => onNavigateToParentSession(forkSource.target)}
            >
              {forkSource.displayName}
            </Button>
          {:else}
            {t('chat.continuedFromAnotherSession')}
          {/if}
        </span>
      </div>
    {/if}
    {#each transientCardGroups.byItemId.get(item.id) ?? [] as card (card.id)}
      {@render transientCard(card)}
    {/each}
    {#each transientCardGroups.byItemIndex.get(itemIndex) ?? [] as card (card.id)}
      {@render transientCard(card)}
    {/each}
  </div>
{/snippet}

{#snippet transientCard(card)}
  <div
    class="transient-card"
    role="note"
    aria-label={t('chat.transientCard.label')}
  >
    <div class="transient-card__header">
      <span class="transient-card__label">
        {t('chat.transientCard.label')}
      </span>
      <CopyButton
        text={card.text}
        class="chat-copy-action transient-card__copy"
        label={t('chat.copyCommandOutput')}
        copiedLabel={t('chat.commandOutputCopied')}
      />
    </div>
    <pre class="transient-card__body">{card.text}</pre>
  </div>
{/snippet}

{#if lightboxImage}
  <MediaLightbox items={[lightboxImage]} onClose={closeLightbox} />
{/if}
