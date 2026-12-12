<script>
  import brandMark from '../assets/vbot-mark.webp?inline';
  import { t } from '$lib/i18n.js';
  import { isAndroidAccessor } from '$lib/clientIdentity.js';
  import Button from './ui/Button.svelte';
  import ContributionSurface from './extensions/ContributionSurface.svelte';
  import ContributionIcon from './extensions/ContributionIcon.svelte';
  import ContextMenu from './ui/ContextMenu.svelte';
  import { tooltip } from '$lib/tooltip.js';
  import { onMount, tick, untrack } from 'svelte';
  import {
    CONNECTION_STATUS_CONNECTED,
    CONNECTION_STATUS_RECONNECTING,
    CONNECTION_STATUS_DISCONNECTED,
  } from '$lib/connectionState.js';
  import { createDesktopContextMenu } from './shell/menu.svelte.js';
  import { voiceIndicator } from './voice/voiceLabels.js';
  import { formatMoment } from '$lib/timeText.js';
  import { useNavigation } from '$lib/navigation.svelte.js';
  import { createPaneWidth } from '$lib/paneWidth.svelte.js';
  import PaneResizeHandle from './ui/PaneResizeHandle.svelte';

  let {
    items = [],
    // A view's indicator on its Main menu entry, by view id: `{count, tone,
    // label}` with tone 'unread' (blue) or 'running' (amber) and a label
    // saying in words what the count means.
    indicators = {},
    activeViewId,
    onSelectView,
    connectionStatus = CONNECTION_STATUS_RECONNECTING,
    serverUnavailable = false,
    serverNoticeState = '',
    showServerNotice = true,
    onRetryConnection = () => {},
    canSwitchServer = false,
    onSwitchServer = () => {},
    desktopContextMenuEnabled = false,
    // Desktop Voice: whether this Desktop offers it, and its status snapshot.
    voiceAvailable = false,
    voiceStatus = null,
    onNavigateToVoiceSettings = () => {},
    onStopVoiceRecording = () => {},
    onToast = () => {},
    // The shown content needs the room of the expanded menu (Chat with its
    // Session list open): the menu shows its compact rail meanwhile without
    // changing the saved preference. Expanding the menu by hand then calls
    // `onReleaseCompact`, so the content gives that room back.
    compactForContent = false,
    onReleaseCompact = () => {},
    sidebarFooter,
    // Shown below the destinations while the menu is expanded (not on
    // phones); receives `{ dismiss }`, which closes the tablet overlay after
    // a choice that does not change the view.
    sidebarSessions,
    children,
  } = $props();
  const navigation = useNavigation();
  const menu = createDesktopContextMenu({
    get desktopContextMenuEnabled() {
      return desktopContextMenuEnabled;
    },
    get onToast() {
      return onToast;
    },
  });

  const SIDEBAR_COLLAPSED_STORAGE_KEY = 'vbot.sidebar.collapsed.v1';

  // The expanded menu's width on desktop, which the user drags at its edge.
  // The separator and the pane use the same viewport-dependent bounds.
  let viewportWidth = $state(0);
  const menuWidth = createPaneWidth({
    key: 'vbot.mainMenu.width',
    bounds: {
      min: 210,
      default: 210,
      get max() {
        return Math.max(
          this.min,
          Math.min(400, Math.floor(viewportWidth * 0.3)),
        );
      },
    },
  });
  let menuResizing = $state(false);
  let sidebarElement = $state(null);

  // Phone layouts show these destinations directly in the bottom bar; every
  // other destination stays one tap away in the More sheet.
  const MOBILE_PRIMARY_VIEW_IDS = new Set([
    'chat',
    'terminals',
    'agents',
    'calendar',
  ]);

  const MOBILE_NAV_MEDIA_QUERY = '(max-width: 640px)';
  // Tablet widths keep the Main menu as the compact rail so content keeps its
  // room; the rail toggle opens the full menu as an overlay instead.
  const TABLET_NAV_MEDIA_QUERY = '(min-width: 641px) and (max-width: 960px)';

  const viewportQuery = (query) =>
    typeof window !== 'undefined' && typeof window.matchMedia === 'function'
      ? window.matchMedia(query)
      : null;

  let sidebarCollapsed = $state(false);
  let mobileNavOpen = $state(false);
  let tabletLayout = $state(
    Boolean(viewportQuery(TABLET_NAV_MEDIA_QUERY)?.matches),
  );
  let tabletMenuOpen = $state(false);
  let mobileLayout = $state(
    Boolean(viewportQuery(MOBILE_NAV_MEDIA_QUERY)?.matches),
  );
  let shellElement = $state(null);
  let navigationElement = $state(null);
  let moreButton = $state(null);

  // The persisted preference applies only from desktop width upward; tablet
  // widths always show the rail unless its overlay is open. Content that
  // needs the room folds the expanded menu for as long as it does.
  const railCompact = $derived(
    tabletLayout ? !tabletMenuOpen : sidebarCollapsed || compactForContent,
  );

  const activeInMobileSheet = $derived(
    Boolean(activeViewId) && !MOBILE_PRIMARY_VIEW_IDS.has(activeViewId),
  );

  const sidebarToggleLabel = $derived(
    railCompact
      ? t('navigation.expandSidebar')
      : t('navigation.collapseSidebar'),
  );

  const setSidebarCollapsed = (collapsed) => {
    sidebarCollapsed = collapsed;
    try {
      localStorage.setItem(
        SIDEBAR_COLLAPSED_STORAGE_KEY,
        collapsed ? 'true' : 'false',
      );
    } catch {
      // A blocked storage area should not prevent navigation from working.
    }
  };

  const handleSelectView = (viewId) => {
    mobileNavOpen = false;
    tabletMenuOpen = false;
    if (onSelectView) {
      onSelectView(viewId);
    }
  };

  const focusCurrentDestination = () => {
    const target =
      shellElement?.querySelector(
        '.app-shell__sidebar .app-shell__nav-item[aria-current="page"]',
      ) ?? navigationElement?.querySelector('.app-shell__nav-item');
    target?.focus();
  };

  // The More sheet moves focus to the current destination (or the first one)
  // when it opens and returns it to More when dismissed from the keyboard.
  const toggleMobileNav = async () => {
    mobileNavOpen = !mobileNavOpen;
    if (!mobileNavOpen) return;
    await tick();
    focusCurrentDestination();
  };

  const sidebarToggleElement = () =>
    shellElement?.querySelector('.app-shell__sidebar-toggle') ?? null;

  // The tablet overlay behaves like the More sheet: focus moves into it on
  // open, and a keyboard dismissal returns it to the rail toggle.
  const openTabletMenu = async () => {
    tabletMenuOpen = true;
    await tick();
    focusCurrentDestination();
  };

  const closeTabletMenu = ({ restoreFocus = false } = {}) => {
    tabletMenuOpen = false;
    if (restoreFocus) sidebarToggleElement()?.focus();
  };

  // Expanding a menu the content folded swaps the two: the content gives its
  // room back and the expanded menu becomes the saved preference.
  const toggleSidebar = () => {
    if (!tabletLayout) {
      if (railCompact && compactForContent) onReleaseCompact();
      setSidebarCollapsed(!railCompact);
    } else if (tabletMenuOpen) {
      closeTabletMenu();
    } else {
      void openTabletMenu();
    }
  };

  const handleWindowKeydown = (event) => {
    // A floating layer that consumed Escape (a context menu, a pinned hint,
    // a picker) dismisses only itself.
    if (event.key === 'Escape' && !event.defaultPrevented) {
      if (mobileNavOpen) {
        mobileNavOpen = false;
        moreButton?.focus();
        return;
      }
      if (tabletMenuOpen) {
        closeTabletMenu({ restoreFocus: true });
        return;
      }
    }
  };

  // Back closes an open More sheet or tablet overlay before it navigates.
  $effect(() => {
    if (!mobileNavOpen && !tabletMenuOpen) return;
    return navigation?.registerLayer({
      close: () => {
        mobileNavOpen = false;
        tabletMenuOpen = false;
      },
    });
  });

  // Any navigation - including history and deep links - dismisses the sheet
  // and the tablet overlay.
  $effect(() => {
    void activeViewId;
    untrack(() => {
      mobileNavOpen = false;
      tabletMenuOpen = false;
    });
  });

  // The sidebar groups navigation by subject: the daily places, then
  // Agents, Planning and System, each set apart by a hairline; the group
  // names reach assistive technology only. Order and membership come from
  // each item's `section` field (set in App.svelte); a group with no visible
  // items does not render. Settings sits in the sidebar footer beside the
  // status icons; only the phone's More sheet lists it as a destination.
  const NAV_SECTIONS = [
    { id: 'main' },
    { id: 'agents', label: () => t('nav.section.agents') },
    { id: 'planning', label: () => t('nav.section.planning') },
    { id: 'system', label: () => t('nav.section.system') },
    { id: 'settings' },
  ];
  const FOOTER_SECTION = 'settings';

  // An entry with an indicator names it, since the badge alone is a number.
  function navItemName(item, compact) {
    const indicator = indicators[item.id];
    if (indicator) {
      return t('navigation.itemIndicator', {
        label: item.label(),
        indicator: indicator.label,
      });
    }
    return compact ? item.label() : undefined;
  }

  function navItemTooltip(item, compact) {
    const indicator = indicators[item.id];
    if (compact) {
      return navItemName(item, compact);
    }
    return indicator?.label ?? '';
  }

  const navGroups = $derived(
    NAV_SECTIONS.filter(
      (section) => mobileLayout || section.id !== FOOTER_SECTION,
    )
      .map((section) => ({
        ...section,
        items: items.filter((item) => item.section === section.id),
      }))
      .filter((group) => group.items.length > 0),
  );

  const footerItems = $derived(
    mobileLayout ? [] : items.filter((item) => item.section === FOOTER_SECTION),
  );

  const statusIconClass = $derived(
    connectionStatus === CONNECTION_STATUS_CONNECTED
      ? 'conn-icon--connected'
      : connectionStatus === CONNECTION_STATUS_DISCONNECTED
        ? 'conn-icon--disconnected'
        : 'conn-icon--placeholder',
  );

  const statusLabel = $derived(
    connectionStatus === CONNECTION_STATUS_CONNECTED
      ? t('status.connected')
      : connectionStatus === CONNECTION_STATUS_DISCONNECTED
        ? t('status.notReachable')
        : t('status.reconnecting'),
  );

  // When the shown connection state began: the first state counts from
  // when the page loaded.
  let statusSince = $state(Date.now());
  let statusSinceFor = untrack(() => connectionStatus);
  $effect(() => {
    if (connectionStatus !== statusSinceFor) {
      statusSinceFor = connectionStatus;
      statusSince = Date.now();
    }
  });

  // The footer's connection card: the state, which server the page talks
  // to, and since when the state holds.
  function connectionDetails() {
    return {
      title: statusLabel,
      rows: [
        {
          label: t('status.details.server'),
          value: window.location?.host || '',
          mono: true,
        },
        {
          label: t('status.details.since'),
          value: formatMoment(statusSince),
        },
      ],
      placement: 'right',
    };
  }

  // The microphone's state, and what a click does (a recording's own text
  // already says it).
  function micDetails() {
    return micIndicator.recording
      ? { text: micIndicator.tooltip, placement: 'right' }
      : {
          title: micIndicator.tooltip,
          text: t('voice.mic.openSettingsHint'),
          placement: 'right',
        };
  }

  const statusAriaLabel = $derived(
    connectionStatus === CONNECTION_STATUS_CONNECTED
      ? t('status.connected')
      : connectionStatus === CONNECTION_STATUS_DISCONNECTED
        ? t('status.notReachable')
        : t('status.reconnecting'),
  );

  // Voice indicator — lives in the sidebar footer so it is visible across
  // every view, not just the Chat tab. Only shown when the Desktop accessor
  // offers Desktop Voice.
  const micIndicator = $derived(voiceIndicator(voiceStatus));

  // A status at rest is only its colored icon beside Settings; one with
  // something to say - a problem, or a recording in progress - adds its words
  // on a row of its own above.
  const micAnnounced = $derived(
    micIndicator.tone !== 'off' && micIndicator.tone !== 'listening',
  );
  const connectionAnnounced = $derived(
    connectionStatus !== CONNECTION_STATUS_CONNECTED,
  );

  const handleMicIndicatorClick = () => {
    if (micIndicator.recording) {
      onStopVoiceRecording();
    } else {
      onNavigateToVoiceSettings();
    }
  };

  const serverRestored = $derived(serverNoticeState === 'restored');

  onMount(() => {
    try {
      sidebarCollapsed =
        localStorage.getItem(SIDEBAR_COLLAPSED_STORAGE_KEY) === 'true';
    } catch {
      // Privacy settings can disable storage; use the expanded default then.
    }

    // Leaving the phone or tablet layout while its navigation overlay is open
    // must not leave hidden state behind (an inert content area or a
    // swallowed Escape).
    const stopWatchingMobile = watchViewport(
      MOBILE_NAV_MEDIA_QUERY,
      (matches) => {
        mobileLayout = matches;
        if (!matches) mobileNavOpen = false;
      },
    );
    const stopWatchingTablet = watchViewport(
      TABLET_NAV_MEDIA_QUERY,
      (matches) => {
        tabletLayout = matches;
        if (!matches) tabletMenuOpen = false;
      },
    );
    return () => {
      stopWatchingMobile();
      stopWatchingTablet();
    };
  });

  function watchViewport(query, onChange) {
    const media = viewportQuery(query);
    if (!media) return () => {};
    const handleChange = (event) => onChange(event.matches);
    onChange(media.matches);
    media.addEventListener?.('change', handleChange);
    return () => media.removeEventListener?.('change', handleChange);
  }
</script>

{#snippet navItemButton(item, extraClass = '')}
  <button
    class:app-shell__nav-item--active={item.id === activeViewId}
    class:app-shell__nav-item--mobile-secondary={!MOBILE_PRIMARY_VIEW_IDS.has(
      item.id,
    )}
    class="app-shell__nav-item {extraClass}"
    type="button"
    aria-current={item.id === activeViewId ? 'page' : undefined}
    aria-label={navItemName(item, railCompact)}
    use:tooltip={{
      text: navItemTooltip(item, railCompact),
      placement: 'right',
    }}
    onclick={() => handleSelectView(item.id)}
  >
    {#if item.icon && (typeof item.icon === 'object' || ['network', 'panel', 'grid', 'sparkles', 'factory'].includes(item.icon))}
      <ContributionIcon icon={item.icon} size={15} />
    {:else}
      <svg
        class="app-shell__nav-icon"
        viewBox="0 0 16 16"
        aria-hidden="true"
        style="width: 15px; height: 15px; flex-shrink: 0"
      >
        {#if item.id === 'chat'}
          <path d="M2 3h12v8H9l-4 3v-3H2z" />
        {:else if item.id === 'agents'}
          <circle cx="8" cy="5" r="2.5" />
          <path d="M2 14c0-3.3 2.7-6 6-6s6 2.7 6 6" />
        {:else if item.id === 'terminals'}
          <rect x="1.5" y="2.5" width="13" height="11" rx="1.5" />
          <path d="m4 6 2 2-2 2m4 0h3.5" />
        {:else if item.id === 'skills'}
          <path d="M4 2h8v12l-4-2.5L4 14z" />
        {:else if item.id === 'projects'}
          <path d="M2 12.5V4h4l1.5 1.5h6.5v7z" />
        {:else if item.id === 'calendar'}
          <rect x="2" y="3" width="12" height="11" rx="1.5" />
          <path d="M2 6.5h12M5.5 1.5v3m5-3v3" />
        {:else if item.id === 'cron'}
          <circle cx="8" cy="8" r="6" />
          <path d="M8 4.5V8l2.5 2.5" />
        {:else if item.id === 'settings'}
          <path
            d="M6.88 3.13 7.02 1.47h1.96l.14 1.66a5 5 0 0 1 1.53.63l1.28-1.07 1.38 1.38-1.07 1.28a5 5 0 0 1 .63 1.53l1.66.14v1.96l-1.66.14a5 5 0 0 1-.63 1.53l1.07 1.28-1.38 1.38-1.28-1.07a5 5 0 0 1-1.53.63l-.14 1.66H7.02l-.14-1.66a5 5 0 0 1-1.53-.63l-1.28 1.07-1.38-1.38 1.07-1.28a5 5 0 0 1-.63-1.53l-1.66-.14V7.02l1.66-.14a5 5 0 0 1 .63-1.53L2.69 4.07l1.38-1.38 1.28 1.07a5 5 0 0 1 1.53-.63z"
          />
          <circle cx="8" cy="8" r="2" />
        {:else if item.id === 'statistics'}
          <path d="M2.5 13.5h11" />
          <path d="M4.5 13.5V10.5M8 13.5V8M11.5 13.5V5" />
        {:else}
          <path d="m7 5-3 5m5-5 3 5M5 12h6" />
          <circle cx="8" cy="3" r="2" />
          <circle cx="3" cy="12" r="2" />
          <circle cx="13" cy="12" r="2" />
        {/if}
      </svg>
    {/if}
    <span class="app-shell__nav-label">
      {item.label()}
    </span>
    {#if indicators[item.id]}
      {@const indicator = indicators[item.id]}
      <span
        class="count-badge app-shell__nav-indicator app-shell__nav-indicator--{indicator.tone}"
        aria-hidden="true"
      >
        {indicator.count > 99 ? '99+' : indicator.count}
      </span>
    {/if}
  </button>
{/snippet}

{#snippet navigationContribution()}
  <nav
    bind:this={navigationElement}
    class="app-shell__navigation"
    aria-label={t('navigation.sections')}
  >
    {#each navGroups as group (group.id)}
      <div
        class="app-shell__nav-group"
        role={group.label ? 'group' : undefined}
        aria-label={group.label?.()}
      >
        {#each group.items as item (item.id)}
          {@render navItemButton(item)}
          {#if item.id === 'settings' && isAndroidAccessor()}
            <a
              class="app-shell__nav-item app-shell__nav-item--mobile-secondary"
              href="vbot://settings"
              aria-label={t('settings.access.androidSettings')}
              use:tooltip={{
                text: t('settings.access.androidSettings'),
                placement: 'right',
              }}
              onclick={() => {
                mobileNavOpen = false;
                tabletMenuOpen = false;
              }}
            >
              <svg
                class="app-shell__nav-icon"
                width="15"
                height="15"
                viewBox="0 0 16 16"
                aria-hidden="true"
              >
                <rect x="4" y="1" width="8" height="14" rx="1.5" />
                <path d="M7 12.5h2" />
              </svg>
              <span class="app-shell__nav-label"
                >{t('settings.access.androidSettings')}</span
              >
            </a>
          {/if}
        {/each}
      </div>
    {/each}
    <button
      bind:this={moreButton}
      class:app-shell__nav-more--active={activeInMobileSheet}
      class="app-shell__nav-more"
      type="button"
      aria-expanded={mobileNavOpen}
      onclick={toggleMobileNav}
    >
      <svg
        class="app-shell__nav-icon"
        viewBox="0 0 16 16"
        aria-hidden="true"
        style="width: 15px; height: 15px; flex-shrink: 0"
      >
        {#if mobileNavOpen}
          <path d="m4 4 8 8m0-8-8 8" />
        {:else}
          <circle cx="3.5" cy="8" r="1" />
          <circle cx="8" cy="8" r="1" />
          <circle cx="12.5" cy="8" r="1" />
        {/if}
      </svg>
      <span class="app-shell__nav-label">
        {mobileNavOpen ? t('common.close') : t('navigation.more')}
      </span>
    </button>
  </nav>
{/snippet}

{#snippet sessionsContribution()}
  {@render sidebarSessions?.({
    dismiss: () => {
      tabletMenuOpen = false;
    },
  })}
{/snippet}

{#snippet liveVoiceContribution()}
  {@render sidebarFooter?.()}
{/snippet}

{#snippet voiceStatusContribution()}
  {#if voiceAvailable}
    <button
      type="button"
      class:sidebar-footer__status--announced={micAnnounced}
      class="sidebar-footer__status sidebar-footer__mic"
      use:tooltip={micDetails}
      aria-label={micIndicator.tooltip}
      onclick={handleMicIndicatorClick}
    >
      <svg
        class="mic-icon mic-icon--{micIndicator.tone}"
        viewBox="0 0 16 16"
        aria-hidden="true"
      >
        <rect x="6" y="2" width="4" height="7.5" rx="2" />
        <path d="M3.5 9.5a4.5 4.5 0 0 0 9 0" />
        <path d="M8 14v1.5" />
      </svg>
      {#if micAnnounced}
        <span class="sidebar-footer__label">{micIndicator.label}</span>
      {/if}
    </button>
  {/if}
{/snippet}

{#snippet connectionContribution()}
  <div
    class:sidebar-footer__status--announced={connectionAnnounced}
    class="sidebar-footer__status sidebar-footer__connection"
    role="img"
    aria-label={statusAriaLabel}
    use:tooltip={connectionDetails}
  >
    <svg
      class="conn-icon {statusIconClass}"
      viewBox="0 0 16 16"
      aria-hidden="true"
    >
      <path d="M5 1.5v3.5M11 1.5v3.5" />
      <rect x="3.5" y="5" width="9" height="5.5" rx="1.2" />
      <path d="M8 10.5V14" />
    </svg>
    {#if connectionAnnounced}
      <span class="footer-text" aria-hidden="true">{statusLabel}</span>
    {/if}
  </div>
{/snippet}

<svelte:window
  bind:innerWidth={viewportWidth}
  oncontextmenu={menu.handleContextMenu}
  onkeydown={handleWindowKeydown}
/>

<div
  bind:this={shellElement}
  class="app-shell"
  data-server-unavailable={serverUnavailable ? 'true' : undefined}
  data-sidebar-collapsed={railCompact ? 'true' : undefined}
  data-mobile-nav-open={mobileNavOpen ? 'true' : undefined}
  data-tablet-menu-open={tabletMenuOpen ? 'true' : undefined}
  data-menu-resizing={menuResizing ? 'true' : undefined}
  style:--main-menu-width={`${menuWidth.value}px`}
>
  {#if mobileNavOpen || tabletMenuOpen}
    <div
      class="app-shell__nav-backdrop"
      aria-hidden="true"
      onclick={() => {
        mobileNavOpen = false;
        tabletMenuOpen = false;
      }}
    ></div>
  {/if}

  <aside
    bind:this={sidebarElement}
    class="app-shell__sidebar"
    aria-label={t('navigation.primary')}
  >
    <div class="app-shell__sidebar-header">
      <div class="app-shell__brand" aria-label={t('app.title')}>
        <img
          class="app-shell__brand-mark"
          src={brandMark}
          alt=""
          width="30"
          height="30"
        />
        <div>
          <h1>{t('app.title')}</h1>
        </div>
      </div>
      <Button
        variant="tertiary"
        icon={true}
        class="app-shell__sidebar-toggle"
        ariaLabel={sidebarToggleLabel}
        tooltip={sidebarToggleLabel}
        aria-pressed={tabletLayout ? undefined : railCompact}
        aria-expanded={tabletLayout ? tabletMenuOpen : undefined}
        onClick={toggleSidebar}
      >
        <svg viewBox="0 0 16 16" aria-hidden="true">
          {#if railCompact}
            <path d="m5 3.75 5.5 4.25L5 12.25" />
          {:else}
            <path d="m11 3.75-5.5 4.25 5.5 4.25" />
          {/if}
        </svg>
      </Button>
    </div>

    <ContributionSurface
      surface="shell.sidebar"
      context={{
        connected: connectionStatus === CONNECTION_STATUS_CONNECTED,
        view: activeViewId,
      }}
      builtins={[
        {
          id: 'core:sidebar.navigation',
          title: t('navigation.sections'),
          order: 10,
          render: navigationContribution,
        },
        ...(sidebarSessions && !railCompact && !mobileLayout
          ? [
              {
                id: 'core:sidebar.sessions',
                title: t('navigation.recentSessions'),
                order: 20,
                render: sessionsContribution,
              },
            ]
          : []),
      ]}
    />

    <div class="sidebar-footer app-shell__footer">
      {#each footerItems as item (item.id)}
        {@render navItemButton(item, 'sidebar-footer__destination')}
      {/each}
      <ContributionSurface
        surface="shell.status"
        context={{
          connected: connectionStatus === CONNECTION_STATUS_CONNECTED,
          view: activeViewId,
        }}
        builtins={[
          {
            id: 'core:status.live-voice',
            title: t('contributions.liveVoice'),
            order: 10,
            render: liveVoiceContribution,
          },
          {
            id: 'core:status.voice',
            title: t('contributions.voiceStatus'),
            order: 20,
            render: voiceStatusContribution,
          },
          {
            id: 'core:status.connection',
            title: t('contributions.connection'),
            order: 30,
            render: connectionContribution,
          },
        ]}
      />
    </div>
  </aside>
  {#if !railCompact && !tabletLayout && !mobileLayout}
    <PaneResizeHandle
      width={menuWidth}
      pane={sidebarElement}
      label={t('navigation.resizeMenu')}
      bind:resizing={menuResizing}
      class="app-shell__sidebar-resize"
    />
  {/if}

  <main
    class="app-shell__content"
    inert={serverUnavailable || mobileNavOpen || tabletMenuOpen
      ? true
      : undefined}
  >
    {@render children?.()}
  </main>

  {#if serverNoticeState && showServerNotice}
    <aside
      class:server-availability-notice--restored={serverRestored}
      class="server-availability-notice"
      role={serverRestored ? 'status' : 'alert'}
      aria-live={serverRestored ? 'polite' : 'assertive'}
      aria-atomic="true"
    >
      <span class="server-availability-notice__signal" aria-hidden="true">
        <span></span>
      </span>
      <div class="server-availability-notice__content">
        <p class="server-availability-notice__eyebrow">
          {serverRestored
            ? t('status.connectionRestored')
            : t('status.connectionInterrupted')}
        </p>
        <h2>
          {serverRestored
            ? t('status.serverRestoredTitle')
            : t('status.serverUnavailableTitle')}
        </h2>
        <p class="server-availability-notice__message">
          {serverRestored
            ? t('status.serverRestoredMessage')
            : t('status.serverUnavailableMessage')}
        </p>
        {#if !serverRestored}
          <details class="server-availability-notice__details">
            <summary>{t('common.details')}</summary>
            <p>
              {t('status.serverUnavailableDetails')}
            </p>
          </details>
        {/if}
      </div>
      {#if !serverRestored}
        <div class="server-availability-notice__actions">
          <Button variant="secondary" onClick={onRetryConnection}>
            {t('status.retryNow')}
          </Button>
          {#if canSwitchServer}
            <Button variant="primary" onClick={onSwitchServer}>
              {t('status.switchServer')}
            </Button>
          {/if}
        </div>
      {/if}
    </aside>
  {/if}

  <ContextMenu
    menu={menu.contextMenu}
    onClose={menu.closeContextMenu}
    icon={desktopMenuIcon}
  />
</div>

{#snippet desktopMenuIcon(item)}
  {#if item.id === 'copy-link'}
    <svg viewBox="0 0 16 16" width="16" height="16" aria-hidden="true">
      <path
        d="M6.5 9.5 9.5 6.5M5.2 11.8l-1 .9a2.3 2.3 0 0 1-3.2-3.2l2.6-2.6a2.3 2.3 0 0 1 3.2 0M10.8 4.2l1-.9A2.3 2.3 0 0 1 15 6.5l-2.6 2.6a2.3 2.3 0 0 1-3.2 0"
      />
    </svg>
  {:else if item.id === 'open-link'}
    <svg viewBox="0 0 16 16" width="16" height="16" aria-hidden="true">
      <path d="M9 2h5v5M14 2 7.5 8.5" />
      <path
        d="M12.5 9.5v3a1.5 1.5 0 0 1-1.5 1.5H3.5A1.5 1.5 0 0 1 2 12.5V5a1.5 1.5 0 0 1 1.5-1.5h3"
      />
    </svg>
  {:else if item.id === 'cut'}
    <svg viewBox="0 0 16 16" width="16" height="16" aria-hidden="true">
      <circle cx="4" cy="12" r="2.2" />
      <circle cx="12" cy="12" r="2.2" />
      <path d="m5.8 10.7 6.4-8.2M10.2 10.7 3.8 2.5M7.1 7.8 8 9" />
    </svg>
  {:else if item.id === 'paste'}
    <svg viewBox="0 0 16 16" width="16" height="16" aria-hidden="true">
      <path d="M5.5 4H3.8A1.3 1.3 0 0 0 2.5 5.3v8.2h9v-2" />
      <rect x="5.5" y="2" width="5" height="3" rx="1" />
      <path d="M8 8h5.5M11 5.5 13.5 8 11 10.5" />
    </svg>
  {:else}
    <svg viewBox="0 0 16 16" width="16" height="16" aria-hidden="true">
      <rect x="5" y="5" width="8" height="9" rx="1.5" />
      <path
        d="M3 11H2.5A1.5 1.5 0 0 1 1 9.5v-7A1.5 1.5 0 0 1 2.5 1h7A1.5 1.5 0 0 1 11 2.5V3"
      />
    </svg>
  {/if}
{/snippet}

<style>
  .sidebar-footer__mic {
    border: none;
    background: none;
    color: var(--text-lo);
    font: inherit;
    font-size: var(--fs-label-sm);
    text-align: left;
    cursor: pointer;
    transition:
      color 0.15s,
      background 0.15s;
  }

  .sidebar-footer__mic:hover {
    background: var(--surface-2);
  }

  .sidebar-footer__mic:hover .sidebar-footer__label {
    color: var(--text-hi);
  }

  .sidebar-footer__mic:focus-visible {
    outline: none;
    box-shadow: var(--focus-ring);
  }

  .mic-icon {
    width: 14px;
    height: 14px;
    flex-shrink: 0;
  }

  .mic-icon--off {
    color: var(--text-lo);
  }

  .mic-icon--listening {
    animation: mic-pulse 1.6s ease-in-out infinite;
    color: var(--green);
  }

  .mic-icon--recording {
    color: var(--amber);
  }

  .mic-icon--processing {
    animation: mic-spin 1s linear infinite;
    color: var(--amber);
  }

  .mic-icon--warning {
    color: var(--amber);
  }

  .mic-icon--error {
    color: var(--red);
  }

  @keyframes mic-pulse {
    0%,
    100% {
      opacity: 1;
    }
    50% {
      opacity: 0.35;
    }
  }

  @keyframes mic-spin {
    0% {
      opacity: 1;
    }
    25% {
      opacity: 0.5;
    }
    50% {
      opacity: 0.2;
    }
    75% {
      opacity: 0.5;
    }
    100% {
      opacity: 1;
    }
  }

  @media (prefers-reduced-motion: reduce) {
    .mic-icon--listening,
    .mic-icon--processing {
      animation: none;
    }
  }
</style>
