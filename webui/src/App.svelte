<script module>
  import { t } from '$lib/i18n.js';

  const loadSessionPopup = () =>
    import('./components/chat/SessionPopup.svelte');
  const loadChangelogDialog = () => import('./app/ChangelogDialog.svelte');
  const loadOnboardingView = () => import('./components/OnboardingView.svelte');
  export const NAVIGATION_ITEMS = Object.freeze([
    {
      id: 'chat',
      label: () => t('navigation.chat'),
      section: 'main',
    },
    {
      id: 'terminals',
      label: () => t('navigation.terminals'),
      section: 'main',
    },
    {
      id: 'agents',
      label: () => t('navigation.agents'),
      section: 'agents',
    },
    {
      id: 'skills',
      label: () => t('navigation.skills'),
      section: 'agents',
    },
    {
      id: 'projects',
      label: () => t('navigation.projects'),
      section: 'agents',
    },
    {
      id: 'cron',
      label: () => t('navigation.cron'),
      section: 'planning',
    },
    {
      id: 'calendar',
      label: () => t('navigation.calendar'),
      section: 'planning',
    },
    {
      id: 'statistics',
      label: () => t('navigation.statistics'),
      section: 'system',
    },
    {
      id: 'settings',
      label: () => t('navigation.settings'),
      section: 'settings',
    },
  ]);

  // Former main menu destinations whose content now lives inside another
  // view: their links and remembered history entries open it there.
  const RETIRED_VIEWS = Object.freeze({
    'system-prompt': (place) => ['agents', ['~system-prompt', ...place]],
    logs: (place) => ['statistics', ['logs', ...place]],
  });

  export function relocateRetiredView(location) {
    if (!Object.hasOwn(RETIRED_VIEWS, location?.view)) return null;
    const [view, place] = RETIRED_VIEWS[location.view](location.place ?? []);
    return { view, place, extra: location.extra ?? null };
  }
</script>

<script>
  import {
    getSettings,
    listServerDirectory,
    createServerDirectory,
    listProjects,
  } from '$lib/api.js';
  import { readSpeechPlayback, resolvePermissionApproval } from '$lib/api.js';
  import MainViews, { loadTerminalsView } from './app/MainViews.svelte';
  import AppDialogs from './app/AppDialogs.svelte';
  import AppShell from './components/AppShell.svelte';
  import LazyContent from './components/ui/LazyContent.svelte';
  import LiveVoice from './components/voice/LiveVoiceHost.svelte';
  import ChatWorkspace from './components/ChatWorkspace.svelte';
  import { isAndroidAccessor } from '$lib/clientIdentity.js';
  import RecentSessions from './components/sessions/RecentSessions.svelte';
  import { createAppChats, provideAppChats } from '$lib/appChats.svelte.js';
  import { qualifyAgentAddress } from '$lib/agentAddress.js';
  import { appearancePrefs } from '$lib/appearancePrefs.svelte.js';
  import { dateTimePrefs } from '$lib/dateTimePrefs.svelte.js';
  import ToastStack from './components/ToastStack.svelte';
  import ClaudeCodeLoginDialog from './components/ClaudeCodeLoginDialog.svelte';
  import { onDestroy, onMount, setContext, tick, untrack } from 'svelte';
  import {
    createSpeechAudio,
    provideSpeechAudio,
  } from '$lib/speechAudio.svelte.js';
  import SpeechPlaybackBar from './components/SpeechPlaybackBar.svelte';
  import {
    CONNECTION_STATUS_DISCONNECTED,
    handleVisibilityChange,
  } from '$lib/connectionState.js';
  import { createScheduleActivity } from './app/scheduleActivity.svelte.js';
  import { createComputers, provideComputers } from '$lib/computers.svelte.js';
  import {
    createViewMemory,
    provideViewMemory,
  } from '$lib/viewMemory.svelte.js';
  import {
    createAppController,
    createAppControllerState,
  } from '$lib/appController.js';
  import { getServedWebuiBuild, reportClientMetrics } from '$lib/api.js';
  import { startClientMetrics } from '$lib/clientMetrics.js';
  import { loadComponent } from '$lib/lazyContent.js';
  import { isWebuiOutdated } from '$lib/webuiBuild.js';
  import { readyUpdate } from '$lib/applicationUpdate.js';
  import { provideAutosaveContext } from '$lib/autosave.js';
  import {
    flushComposerMemory,
    renameComposerAgent,
  } from '$lib/composerMemory.js';
  import { renameWidgetStatesAgent } from '$lib/widgetStates.svelte.js';
  import {
    invalidatePortals,
    sessionPortals,
    watchPortals,
    closePortal,
  } from '$lib/portals.svelte.js';
  import {
    isDesktopAccessor,
    onDesktopOpenSession,
    onDesktopRestartRequest,
  } from '$lib/desktopBridge.js';
  import {
    createNavigator,
    provideNavigation,
  } from '$lib/navigation.svelte.js';
  import { createAppSelection } from './app/selection.svelte.js';
  import { createAppSetup } from './app/setup.svelte.js';
  import { createAppDesktop } from './app/desktop.svelte.js';
  import { createDesktopBadge } from './app/desktopBadge.svelte.js';
  import { createAppExtensions } from './app/extensions.svelte.js';
  import {
    createContributions,
    provideContributions,
  } from '$lib/contributions.svelte.js';
  import {
    createAppNotices,
    createClaudeCodeLogin,
  } from './app/notices.svelte.js';
  import { createLiveUiActions } from './app/liveUiActions.js';
  import { createAppAutosave } from './app/autosave.svelte.js';
  import { createAppChatNavigation } from './app/chatNavigation.svelte.js';
  import './styles/shell.css';

  const navigationItems = NAVIGATION_ITEMS;
  setContext('pathServices', {
    listDirectory: (...args) => listServerDirectory(...args),
    createDirectory: (...args) => createServerDirectory(...args),
    listProjects: (...args) => listProjects(...args),
  });
  setContext('portals', { sessionPortals, watchPortals, closePortal });
  const selection = createAppSelection();
  const computers = provideComputers(createComputers());
  provideViewMemory(createViewMemory());
  onDestroy(() => computers.destroy());
  const speechAudio = provideSpeechAudio(
    createSpeechAudio({ readAudio: (...args) => readSpeechPlayback(...args) }),
  );
  onDestroy(() => speechAudio.destroy());
  const setup = createAppSetup({
    get modelsRefreshToken() {
      return modelsRefreshToken;
    },
    get setupRefreshToken() {
      return appControllerState.setupRefreshToken;
    },
    get selectView() {
      return openView;
    },
  });
  onDestroy(() => setup.destroy());
  const desktop = createAppDesktop({
    get connectionState() {
      return connectionState;
    },
  });
  setContext('desktopCapabilities', () => desktop.desktopCapabilities);
  const claudeLogin = createClaudeCodeLogin({ setup, desktop });
  const extensions = createAppExtensions({
    get navigationItems() {
      return navigationItems;
    },
    get selectView() {
      return openView;
    },
    // A startup link to an Extension page resolves once its route is known.
    onPagesLoaded: () => navigator.resolvePendingStart(),
    showToast: desktop.showToast,
    dismissToast: desktop.dismissAppToast,
    openPage: (view, place) => navigator.navigate(view, place),
  });

  const visibleNavigationItems = $derived(extensions.allNavigationItems);

  const contributions = provideContributions(
    createContributions({
      get entries() {
        return extensions.contributions;
      },
      get apiCapabilities() {
        return extensions.apiCapabilities;
      },
      get pages() {
        return extensions.extensionPages;
      },
      get theme() {
        return extensions.extensionPageTheme;
      },
      get locale() {
        return setup.settings?.appearance?.language ?? 'en';
      },
      get timezone() {
        return dateTimePrefs.timeZone;
      },
      subscribe: extensions.subscribeInvalidations,
      readSettings: setup.readSettings,
      reloadSettings: getSettings,
      onSettingsCommit: setup.acceptLayoutSettings,
      notifyError: (error) =>
        desktop.showToast({ title: error.message, variant: 'error' }),
      toast: (message, variant) =>
        desktop.showToast({ title: message, variant }),
      openSession: (address) => chatNavigation.openSessionLink(address),
      commands: {
        'navigation.open': ({ view, place = [] }) => {
          if (
            !extensions.allNavigationItems.some((item) => item.id === view) ||
            !Array.isArray(place) ||
            place.some((item) => typeof item !== 'string')
          )
            throw new Error('Navigation target is unavailable');
          return navigator.navigate(view, place);
        },
      },
    }),
  );
  onMount(() => contributions.connect());

  // Main menu indicators by view id (`{count, tone, label}`), each reported
  // by the view that owns its meaning.
  const navigationIndicators = $state({});

  const isKnownView = (viewId) =>
    extensions.allNavigationItems.some((item) => item.id === viewId);

  const appControllerState = $state(createAppControllerState());
  setContext('permissionApprovals', {
    resolve: (...args) => resolvePermissionApproval(...args),
    get requests() {
      return appControllerState.permissionApprovals.requests;
    },
  });
  const autosave = createAppAutosave({
    onStay: () => navigator.cancelPendingMove(),
  });
  provideAutosaveContext(autosave);
  onDestroy(autosave.register(contributions.participant));
  let appController;

  let terminalsView = $state();
  let onboardingView = $state();

  // Settings is unmounted when another main view opens. Keep its reading
  // anchor in the long-lived App shell so a normal tab return resumes exactly
  // where the user left the document.
  let settingsScrollPosition = $state(null);
  let settingsView = $state(null);
  let extensionProfile = $state.raw(null);
  // Cron is unmounted as well; a changed new job waits here until its form
  // opens again.
  let cronNewJobDraft = $state.raw(null);
  let restartDiscardConfirmOpen = $state(false);

  let modelsRefreshToken = $derived(appControllerState.modelsRefreshToken);
  let sessionsRefreshToken = $derived(appControllerState.sessionsRefreshToken);
  let dataStoreIncident = $derived(appControllerState.dataStoreIncident);
  let sessionDeletion = $derived(appControllerState.sessionDeletion);
  let cronRefreshToken = $derived(appControllerState.cronRefreshToken);
  let connectionState = $derived(appControllerState.connectionState);
  let serverNoticeState = $derived(appControllerState.serverNoticeState);
  let serverRecoveryGeneration = $derived(
    appControllerState.serverRecoveryGeneration,
  );
  let serverUnavailable = $derived(
    connectionState.status === CONNECTION_STATUS_DISCONNECTED,
  );

  let providerAuthEvent = $derived(appControllerState.providerAuthEvent);
  let connectionSnapshot = $derived(appControllerState.connectionSnapshot);

  const schedules = createScheduleActivity({
    get refreshToken() {
      return `${cronRefreshToken}:${sessionsRefreshToken}`;
    },
    get connection() {
      return connectionSnapshot;
    },
    get unavailable() {
      return serverUnavailable;
    },
  });
  $effect(() => {
    navigationIndicators.cron =
      schedules.count > 0
        ? {
            count: schedules.count,
            tone: 'unread',
            label: t('cron.runs.unread', { count: schedules.count }),
          }
        : null;
  });
  // Chat's unread results with the displayed Session's included.
  let chatUnattendedResults = $state(0);
  createDesktopBadge({
    get supported() {
      return desktop.desktopCapabilities?.taskbarBadge === true;
    },
    // What the Main menu counts as unread: Chat and Automations.
    get attendedCount() {
      return serverUnavailable
        ? 0
        : (navigationIndicators.chat?.count ?? 0) + schedules.count;
    },
    get unattendedCount() {
      return serverUnavailable ? 0 : chatUnattendedResults + schedules.count;
    },
  });
  let serverSwitcherOpen = $state(false);

  $effect(() => {
    if (!serverUnavailable) {
      serverSwitcherOpen = false;
    }
  });

  // Every navigation - a click, a deep link, Back or Forward - waits for
  // pending edits here. Leaving Settings also keeps its reading position:
  // captured while Settings still owns its DOM, because scroll events alone
  // must not decide the navigation boundary.
  const navigationGate = (action) =>
    autosave.requestTransition(() => {
      if (activeViewId === 'settings') {
        const position = settingsView?.getScrollPosition?.();
        if (position) {
          settingsScrollPosition = position;
        }
      }
      return action();
    });

  // A Desktop restart into a new version replaces this page. The Restart
  // button and the Desktop's request both come here. The user's restart saves
  // pending edits through the navigation's autosave gate (with its Retry /
  // Discard dialog) and asks before it discards an unsaved new Cron job. The
  // Desktop's request follows an update the user started and is never
  // declined: it saves pending edits for at most the time a navigation waits
  // before it offers to leave, then restarts without any UI (an unsaved new
  // Cron job is discarded, a Live voice call ends).
  const restartDesktopApp = async ({
    interactive = false,
    discardCronDraft = false,
  } = {}) => {
    const restart = () => {
      // Unsent Chat composer text survives in the new window.
      flushComposerMemory();
      return desktop.requestRestart({ interactive });
    };
    if (interactive) {
      if (cronNewJobDraft && !discardCronDraft) {
        restartDiscardConfirmOpen = true;
        return false;
      }
      return autosave.requestTransition(restart);
    }
    // A slower save keeps running and may still land before the handoff.
    if (autosave.hasPending()) await autosave.flushWithinLimit();
    return restart();
  };

  const confirmRestartDiscardingCronDraft = () => {
    restartDiscardConfirmOpen = false;
    void restartDesktopApp({ interactive: true, discardCronDraft: true });
  };

  const desktopAccessor = isDesktopAccessor();
  const navigator = createNavigator({
    defaultView: navigationItems[0].id,
    isKnownView,
    relocate: relocateRetiredView,
    gate: navigationGate,
    guardExit: desktopAccessor,
    handleInput: desktopAccessor,
  });
  provideNavigation(navigator);
  let activeViewId = $derived(navigator.location.view);
  const chatNavigation = createAppChatNavigation({
    navigator,
    selection,
    openChat: () => openView('chat'),
  });
  const appChats = provideAppChats(createAppChats(() => activeViewId));
  $effect(() => {
    const deletion = sessionDeletion;
    if (deletion) untrack(() => appChats.forgetSession(deletion));
  });
  $effect(() => {
    // A popup receives live context from its opening view until that view retires.
    if (
      appChats.popup &&
      (appChats.popup.view !== activeViewId || setup.onboardingActive)
    ) {
      appChats.close();
    }
  });
  function openFullSession(address) {
    return chatNavigation.navigateToSession(
      qualifyAgentAddress(address.agent_id, address.project_id),
      address.session_id,
      false,
      address.generation_id,
    );
  }
  function expandSessionPopup(address) {
    const popup = appChats.popup;
    const moved = openFullSession(address);
    void Promise.resolve(moved).then((result) => {
      if (
        appChats.popup === popup &&
        (result ||
          (activeViewId === 'chat' &&
            navigator.location.place[0] ===
              qualifyAgentAddress(address.agent_id, address.project_id) &&
            navigator.location.place[1] === address.session_id))
      )
        appChats.close();
    });
  }

  // Automations has a dashboard entrance. Other views reopen their last place.
  const openView = (viewId) => {
    const open = () =>
      viewId === 'cron'
        ? navigator.navigate('cron', [])
        : navigator.open(viewId);
    if (setup.onboardingActive) {
      if (onboardingView) return onboardingView.leaveFor(open);
      // Still loading the guide, or its import failed.
      return setup
        .dismissOnboarding()
        .then(open)
        .catch((error) => {
          desktop.showToast({ title: error.message, variant: 'error' });
          return false;
        });
    }
    return open();
  };

  let liveChatAction = $state.raw(null);
  const liveUiActions = createLiveUiActions({
    selection,
    navigator,
    navigateToSession: chatNavigation.navigateToSession,
    activeView: () => activeViewId,
    requestTransition: autosave.requestTransition,
    chatSelection: () => chatNavigation.shownSession,
    terminalsView: () => terminalsView,
    afterRender: async () => {
      // A voice layout request can be the first opening of Terminals.
      // Wait for its code as well as the render that binds its controller.
      await loadComponent(loadTerminalsView);
      await tick();
    },
  });

  const acknowledgeDataStoreRecovery = async () => {
    try {
      await appController.acknowledgeDataStoreRecovery();
    } catch (error) {
      desktop.showToast({
        title: t('dataStore.acknowledgeFailedTitle'),
        message: error?.message ?? t('dataStore.acknowledgeFailed'),
        variant: 'error',
      });
    }
  };

  let webuiBuildCheckRevision = 0;
  // Every (re)connection may follow an update that replaced the served WebUI.
  const checkWebuiBuild = async (servedBuildId) => {
    const revision = ++webuiBuildCheckRevision;
    const version = appControllerState.connectionSnapshot?.server?.version;
    appNotices.connectionOpened();
    try {
      const outdated = await isWebuiOutdated(
        servedBuildId ? () => servedBuildId : getServedWebuiBuild,
      );
      if (revision !== webuiBuildCheckRevision) return;
      appControllerState.webuiOutdated = outdated;
      if (!outdated && !desktop.restartOffered) {
        appNotices.sawVersion(version);
      }
    } catch {
      // Keep the last answer when the served build cannot be read.
    }
  };

  const connectServerEvents = () => appController.connectServerEvents();

  const navigateToAgentModel = () =>
    navigator.navigate('agents', [selection.selectedAgentId]);

  const navigateToProjects = () => openView('projects');

  // Recent Sessions read from the Chat area App follows. An open Session
  // list in Chat folds the menu. Expanding it by hand closes the lists again.
  let menuSessions = $state.raw(null);
  let chatSessionListShown = $state(false);
  let sessionListRelease = $state.raw(null);
  const releaseSessionLists = () => {
    sessionListRelease = {
      requestId: (sessionListRelease?.requestId ?? 0) + 1,
    };
  };
  const saveProjectOrder = (projectIds) =>
    selection.saveProjectOrder(projectIds).catch((error) => {
      desktop.showToast({
        key: 'project-order-error',
        title: t('projects.order.saveError'),
        message: error?.message,
        variant: 'error',
      });
    });

  // Shared defaults have one owner in Agents, including links from Projects;
  // 'agent' names the selected Agent's own editor.
  const navigateToAgentDefaults = (panelId = 'defaults') =>
    navigator.navigate(
      'agents',
      panelId === 'agent'
        ? [selection.selectedAgentId]
        : ['~defaults', ...(panelId === 'defaults' ? [] : [panelId])],
    );

  // Settings resolves a page or section id to its canonical place; a section
  // link scrolls to its section.
  const navigateToSettingsPanel = (panelId) => {
    if (panelId === 'defaults' || panelId === 'compaction')
      return navigateToAgentDefaults(panelId);
    return navigator.navigate('settings', [panelId]);
  };

  const navigateToProviders = () => navigateToSettingsPanel('providers');

  const navigateToVoiceSettings = () => {
    navigateToSettingsPanel('voice');
  };

  appController = createAppController({
    state: appControllerState,
    onAppError: (message) => {
      desktop.showToast({
        title: t('errors.appError'),
        message,
        variant: 'error',
      });
    },
    onLoadProjects: selection.loadProjects,
    onConnectionReady: selection.resetReplayRoster,
    canRemountViews: () => !autosave.hasPending(),
    onAgentIdChanged: (oldAgentId, newAgentId, replayActiveRuns) => {
      if (cronNewJobDraft?.agent_id === oldAgentId) {
        cronNewJobDraft = { ...cronNewJobDraft, agent_id: newAgentId };
      }
      const change = [
        oldAgentId,
        newAgentId,
        replayActiveRuns,
        selection.serverAgents,
      ];
      renameComposerAgent(...change);
      appChats.renameAgent(...change);
      renameWidgetStatesAgent(...change);
      speechAudio.renameAgent(...change);
      desktop.renameAgent(...change);
      // Re-key the place Chat reported along with the areas' Sessions so
      // the remapped place reads as already shown.
      selection.remapIdentityAgentId(
        oldAgentId,
        newAgentId,
        replayActiveRuns,
        chatNavigation.shownSession,
      );
      chatNavigation.remapIdentityAgentId(
        oldAgentId,
        newAgentId,
        replayActiveRuns,
      );
    },
    onReloadAgents: selection.reloadAgentsFromServer,
    onRecoverInitialAgents: selection.recoverInitialAgents,
    onReloadExtensionPages: extensions.loadExtensionPages,
    onExtensionChange: extensions.publishChange,
    onPublicResourceChange(kind) {
      if (kind === 'settings') void setup.refreshSettings();
      extensions.publicChange(kind);
    },
    onScheduleSessionChange: schedules.sessionChanged,
    onExtensionResourceChange: extensions.publishResourceChange,
    onExtensionNotification: extensions.notify,
    onPortalsChanged: invalidatePortals,
    onCheckWebuiBuild: checkWebuiBuild,
    onSpeechEvent: speechAudio.handleServerEvent,
    onComputersChanged: computers.refresh,
  });
  const sessionViewEvents = $derived({
    ...appController.sessionViewEvents(),
    providers: setup.settings?.providers?.items ?? [],
    chatWorkingMode: appearancePrefs.chatWorkingMode,
    subscribeAgentRenames: selection.subscribeAgentRenames,
    onNavigateToSession: openFullSession,
  });
  setContext('sessionViewEvents', () => sessionViewEvents);
  navigator.start();

  onMount(() => {
    if (!isAndroidAccessor()) return;
    window.vbotAndroidCloseLayer = navigator.closeTopLayer;
    window.vbotAndroidOpenChat = () => {
      if (!setup.onboardingActive) void openView('chat');
    };
    return () => {
      delete window.vbotAndroidCloseLayer;
      delete window.vbotAndroidOpenChat;
    };
  });

  onMount(() => {
    if (navigator.takeChangelogLink()) openChangelog();
    const stopClientMetrics = startClientMetrics({
      report: reportClientMetrics,
    });
    const sessionLink = navigator.takeSessionLink();
    if (sessionLink) {
      chatNavigation.openSessionLink(sessionLink);
    }
    const stopDesktopSessionRequests = isDesktopAccessor()
      ? onDesktopOpenSession(chatNavigation.openSessionLink)
      : () => {};
    // This page always takes over the Desktop's restart request, so it saves
    // pending edits before the Desktop would restart on its own.
    const stopDesktopRestartRequests = isDesktopAccessor()
      ? onDesktopRestartRequest(() => {
          void restartDesktopApp();
        })
      : () => {};
    connectServerEvents();

    const onVisibilityChange = () => {
      handleVisibilityChange(appControllerState.connectionState);
    };
    document.addEventListener('visibilitychange', onVisibilityChange);

    // Load the project list for the chat dropdown (best-effort; the chat works
    // identity-only when this fails).
    void selection.loadProjects();
    // Voice routing and other non-Chat views also consume the shared Agent
    // roster, so seed it at app mount instead of relying on ChatView having
    // mounted first.
    void selection.seedAgentsFromServer();

    // Seed app-wide appearance preferences and the operational state that
    // drives first-run onboarding. Chat appearance preferences are passed to
    // ChatView; the language seed closes the startup-language gap.
    if (navigator.takeSetupLink()) setup.reopenOnboarding();
    void setup.loadAppSettings();

    return () => {
      webuiBuildCheckRevision += 1;
      autosave.destroy();
      stopDesktopSessionRequests();
      stopDesktopRestartRequests();
      selection.destroy();
      document.removeEventListener('visibilitychange', onVisibilityChange);
      appController.destroy();
      navigator.destroy();
      stopClientMetrics();
    };
  });
  // Unsaved edits and an unsaved new Cron job ask before the page unloads.
  // A Desktop restart in progress already asked about the Cron job.
  function protectPendingEdits(event) {
    const cronDraftAtRisk =
      Boolean(cronNewJobDraft) && !desktop.update?.restarting;
    if (!autosave.hasPending() && !cronDraftAtRisk) return;
    event.preventDefault();
    event.returnValue = '';
  }

  let extensionNotice = $state.raw(null);
  let changelogRequest = $state.raw(null);
  function openChangelog(request = {}) {
    changelogRequest = request;
  }
  setContext('openChangelog', openChangelog);
  const appNotices = createAppNotices({
    openChangelog,
    get updateStatus() {
      return appControllerState.applicationUpdate;
    },
    get approvalRequests() {
      return serverUnavailable
        ? []
        : appControllerState.permissionApprovals.requests;
    },
    openSession: (target) => chatNavigation.openSessionLink(target),
    get applicationUpdate() {
      return readyUpdate(appControllerState.applicationUpdate);
    },
    get webuiOutdated() {
      return appControllerState.webuiOutdated;
    },
    get restartOffered() {
      return desktop.restartOffered;
    },
    get restartFailed() {
      return Boolean(desktop.update?.failed);
    },
    get restartBusy() {
      return Boolean(desktop.update?.restarting) || desktop.restartRequesting;
    },
    restart: () => restartDesktopApp({ interactive: true }),
    get extensionNotice() {
      return extensionNotice;
    },
  });
</script>

{#if changelogRequest}
  {#key changelogRequest}
    <LazyContent load={loadChangelogDialog}>
      {#snippet children(ChangelogDialog)}
        <ChangelogDialog
          request={changelogRequest}
          onClose={() => (changelogRequest = null)}
        />
      {/snippet}
    </LazyContent>
  {/key}
{/if}

<svelte:window onbeforeunload={protectPendingEdits} />

{#snippet recentSessionsMenu({ dismiss })}
  <RecentSessions
    source={menuSessions}
    chatShown={activeViewId === 'chat'}
    onOpenSession={(session) => {
      chatNavigation.navigateToSession(
        session.agent_address,
        session.id,
        session.is_subagent_session,
      );
      dismiss();
    }}
    onOpenInSplit={(target) => {
      chatNavigation.openInSplit(target);
      dismiss();
    }}
    onNewSession={() => {
      menuSessions.newSession();
      openView('chat');
      dismiss();
    }}
  />
{/snippet}

<AppShell
  items={visibleNavigationItems}
  indicators={{ ...navigationIndicators, ...extensions.pageIndicators }}
  {activeViewId}
  onSelectView={openView}
  connectionStatus={connectionState.status}
  {serverUnavailable}
  {serverNoticeState}
  showServerNotice={!serverSwitcherOpen}
  onRetryConnection={connectServerEvents}
  canSwitchServer={Boolean(desktop.desktopCapabilities?.serverSelection)}
  onSwitchServer={() => (serverSwitcherOpen = true)}
  desktopContextMenuEnabled={Boolean(desktop.desktopCapabilities?.contextMenu)}
  voiceAvailable={desktop.voiceAvailable}
  voiceStatus={desktop.voiceStatus}
  onNavigateToVoiceSettings={navigateToVoiceSettings}
  onStopVoiceRecording={desktop.handleStopVoiceRecording}
  onToast={desktop.showToast}
  compactForContent={activeViewId === 'chat' && chatSessionListShown}
  onReleaseCompact={releaseSessionLists}
  sidebarSessions={menuSessions ? recentSessionsMenu : null}
>
  {#snippet sidebarFooter()}
    <LiveVoice
      configured={Boolean(setup.settings?.model_tasks?.live_voice?.target)}
      uiActions={liveUiActions}
      onChatAction={(action) => (liveChatAction = action)}
      {serverUnavailable}
      voiceStatus={desktop.voiceStatus}
      onToast={desktop.showToast}
    />
  {/snippet}
  {#key serverRecoveryGeneration}
    {#if setup.onboardingActive}
      <LazyContent load={loadOnboardingView}>
        {#snippet children(Component)}
          <Component
            bind:this={onboardingView}
            {providerAuthEvent}
            {modelsRefreshToken}
            initialSetup={setup.state}
            onSetupChange={setup.acceptState}
            onComplete={setup.completeOnboarding}
            onDismiss={setup.closeOnboarding}
            onToast={desktop.showToast}
          />
        {/snippet}
      </LazyContent>
    {:else}
      <ChatWorkspace
        {...sessionViewEvents}
        {liveChatAction}
        {modelsRefreshToken}
        onToast={desktop.showToast}
        active={activeViewId === 'chat'}
        sharedRoster={selection}
        sharedSelectedAgentId={selection.selectedAgentId}
        chatWidth={appearancePrefs.chatWidth}
        projects={selection.projects}
        projectsLoaded={selection.projectsLoaded}
        selectedProjectId={selection.selectedProjectId}
        onProjectSelected={selection.selectProject}
        sharedSelectedProjectAgentId={selection.selectedProjectAgentId}
        onProjectAgentSelected={selection.selectProjectAgent}
        onNavigateToProjects={navigateToProjects}
        onReorderProjects={saveProjectOrder}
        agentsRefreshToken={selection.agentsRefreshToken}
        onAgentsChanged={selection.syncAgents}
        onAgentSelected={selection.selectAgent}
        navigateToSubAgent={chatNavigation.navigateToSubAgent}
        preloadSession={chatNavigation.linkedSession}
        pendingSessionNavigation={chatNavigation.pendingSessionNavigation}
        onSessionNavigation={chatNavigation.handleSessionNavigation}
        {sessionDeletion}
        splitRequest={chatNavigation.splitRequest}
        subscribeExtensionInvalidations={extensions.subscribeInvalidations}
        hasConnectedProvider={setup.settings === null
          ? null
          : setup.operational}
        onConnectProvider={navigateToProviders}
        onPickModel={navigateToAgentModel}
        onNavigationIndicator={(indicator) =>
          (navigationIndicators.chat = indicator)}
        onUnattendedResults={(count) => (chatUnattendedResults = count)}
        {sessionListRelease}
        onSessionListShownChange={(shown) => (chatSessionListShown = shown)}
        onMenuSessionsSource={(source) => (menuSessions = source)}
      />
      <MainViews
        {appControllerState}
        {serverUnavailable}
        {setup}
        {selection}
        {desktop}
        {schedules}
        {extensions}
        {chatNavigation}
        {openView}
        {navigateToSettingsPanel}
        {navigateToAgentDefaults}
        bind:extensionProfile
        bind:settingsScrollPosition
        bind:terminalsView
        bind:settingsView
        bind:cronNewJobDraft
      />
    {/if}
  {/key}
  <ToastStack
    toasts={desktop.toastState.toasts}
    notices={appNotices.list}
    onDismiss={desktop.dismissAppToast}
  >
    {#if speechAudio.active && (activeViewId !== 'chat' || chatNavigation.shownSession?.agentId !== speechAudio.active.agentId || chatNavigation.shownSession?.sessionId !== speechAudio.active.sessionId)}
      <SpeechPlaybackBar
        owner={speechAudio}
        onOpenSession={(entry) => chatNavigation.openSessionLink(entry)}
      />
    {/if}
  </ToastStack>
  {#if claudeLogin.isOpen}
    <ClaudeCodeLoginDialog
      auth={claudeLogin.auth}
      onClose={claudeLogin.close}
    />
  {/if}
  {#each appChats.popups as popup (popup.instance)}
    <LazyContent load={loadSessionPopup}>
      {#snippet children(SessionPopup)}
        <SessionPopup
          {popup}
          active={popup === appChats.popup}
          onClose={() => appChats.dismiss(popup.instance)}
          onOpenFull={expandSessionPopup}
        />
      {/snippet}
    </LazyContent>
  {/each}
</AppShell>

<AppDialogs
  {desktop}
  {acknowledgeDataStoreRecovery}
  {dataStoreIncident}
  {autosave}
  {confirmRestartDiscardingCronDraft}
  bind:restartDiscardConfirmOpen
  bind:serverSwitcherOpen
  customized={contributions.customized}
  subscribeInvalidations={extensions.subscribeInvalidations}
  onExtensionNotice={(notice) => (extensionNotice = notice)}
  newToolsRefreshToken={`${appControllerState.newToolsRefreshToken}:${selection.agentsRefreshToken}:${serverRecoveryGeneration}`}
  onboardingActive={setup.onboardingActive}
/>
