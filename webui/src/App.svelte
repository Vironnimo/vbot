<script module>
  const loadContributionPreferences = () =>
    import('./components/extensions/ContributionPreferences.svelte');
  import { t } from '$lib/i18n.js';

  const loadSessionPopup = () =>
    import('./components/chat/SessionPopup.svelte');
  const loadChangelogDialog = () => import('./app/ChangelogDialog.svelte');
  const loadOnboardingView = () => import('./components/OnboardingView.svelte');
  const loadExtensionPage = () => import('./components/ExtensionPage.svelte');
  const loadAgentsView = () => import('./components/AgentsView.svelte');
  const loadTerminalsView = () => import('./components/TerminalsView.svelte');
  const loadProjectsView = () => import('./components/ProjectsView.svelte');
  const loadCalendarView = () => import('./components/CalendarView.svelte');
  const loadCronView = () => import('./components/CronView.svelte');
  const loadSkillsView = () => import('./components/skills/SkillsView.svelte');
  const loadSettingsView = () => import('./components/SettingsView.svelte');
  const loadStatisticsView = () => import('./components/StatisticsView.svelte');
  const loadDesktopConnectionSettings = () =>
    import('./components/settings/DesktopConnectionSettings.svelte');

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
  import AppShell from './components/AppShell.svelte';
  import Button from './components/ui/Button.svelte';
  import LazyContent from './components/ui/LazyContent.svelte';
  import ExtensionRequests from './components/ExtensionRequests.svelte';
  import NewToolsDialog from './components/tools/NewToolsDialog.svelte';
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
  import {
    CLAUDE_CODE_LOGIN_CONTEXT,
    claudeCodeAuth,
    claudeCodeLoginNeeded,
    claudeCodeWarningDelay,
    describeClaudeCodeLogin,
  } from '$lib/claudeCodeLogin.js';
  import Modal from './components/ui/Modal.svelte';
  import ConfirmDialog from './components/ui/ConfirmDialog.svelte';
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
  import { createAppNotices } from './app/notices.svelte.js';
  import { createLiveUiActions } from './app/liveUiActions.js';
  import { createAppAutosave } from './app/autosave.svelte.js';
  import AutosaveTransitionPrompt from './app/AutosaveTransitionPrompt.svelte';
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
  const claudeAuth = $derived(
    claudeCodeAuth(setup.settings?.providers?.items ?? []),
  );
  let claudeLoginOpen = $state(false);
  const openClaudeCodeLogin = () => (claudeLoginOpen = true);
  setContext(CLAUDE_CODE_LOGIN_CONTEXT, {
    nativeAvailable: () =>
      desktop.desktopCapabilities?.claudeCodeLogin === true,
    open: openClaudeCodeLogin,
  });
  let warnedClaudeExpiry = null;
  let reportedClaudeSignOut = false;
  let claudeNotice = null;

  $effect(() => {
    const auth = claudeAuth;
    const expiresAt = auth?.login_expires_at;
    const signedOut = claudeCodeLoginNeeded(auth);
    const suppressNotice = setup.onboardingActive || claudeLoginOpen;
    if (!auth || auth.connected === true) reportedClaudeSignOut = false;
    const noticeKey = signedOut ? 'signed-out' : expiresAt;
    let timer;
    function showLoginNotice() {
      const delay = claudeCodeWarningDelay(auth);
      if (
        claudeNotice &&
        (suppressNotice ||
          claudeNotice.key !== noticeKey ||
          (!signedOut && delay === null))
      ) {
        untrack(() => desktop.dismissAppToast(claudeNotice.id));
        claudeNotice = null;
      }
      if (suppressNotice) return;
      if (signedOut) {
        if (reportedClaudeSignOut) return;
        reportedClaudeSignOut = true;
      } else {
        if (delay === null || warnedClaudeExpiry === expiresAt) return;
        if (delay > 0) {
          timer = setTimeout(
            showLoginNotice,
            Math.min(delay, 24 * 60 * 60 * 1000),
          );
          return;
        }
        warnedClaudeExpiry = expiresAt;
      }
      const id = untrack(() =>
        desktop.showToast({
          title: signedOut
            ? describeClaudeCodeLogin(auth)
            : t('claudeCodeLogin.warningTitle'),
          message: signedOut ? '' : t('claudeCodeLogin.warningBody'),
          variant: 'warn',
          autoDismiss: false,
          actions: [
            {
              label: t('claudeCodeLogin.open'),
              onClick: openClaudeCodeLogin,
            },
          ],
        }),
      );
      claudeNotice = { key: noticeKey, id };
    }
    showLoginNotice();
    return () => clearTimeout(timer);
  });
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
  let layoutEditorOpen = $state(false);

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
  // Cron is unmounted as well; a changed new job waits here until its form
  // opens again.
  let cronNewJobDraft = $state.raw(null);
  let restartDiscardConfirmOpen = $state(false);

  let modelsRefreshToken = $derived(appControllerState.modelsRefreshToken);
  let recallIndexStatus = $derived(appControllerState.recallIndexStatus);
  let backgroundActivity = $derived(appControllerState.backgroundActivity);
  let secretStore = $derived(appControllerState.secretStore);
  let memoriesRefreshToken = $derived(appControllerState.memoriesRefreshToken);
  let projectsRefreshToken = $derived(appControllerState.projectsRefreshToken);
  let sessionsRefreshToken = $derived(appControllerState.sessionsRefreshToken);
  let archiveRefreshToken = $derived(appControllerState.archiveRefreshToken);
  let dataStoreIncident = $derived(appControllerState.dataStoreIncident);
  let sessionDeletion = $derived(appControllerState.sessionDeletion);
  let clientsRefreshToken = $derived(appControllerState.clientsRefreshToken);
  let devicesRefreshToken = $derived(appControllerState.devicesRefreshToken);
  let credentialsRefreshToken = $derived(
    appControllerState.credentialsRefreshToken,
  );
  let agentSecretsRefreshToken = $derived(
    appControllerState.agentSecretsRefreshToken,
  );
  let channelsRefreshToken = $derived(appControllerState.channelsRefreshToken);
  let cronRefreshToken = $derived(appControllerState.cronRefreshToken);
  let calendarRefreshToken = $derived(appControllerState.calendarRefreshToken);
  let skillsRefreshToken = $derived(appControllerState.skillsRefreshToken);
  let debugTracesRefreshToken = $derived(
    appControllerState.debugTracesRefreshToken,
  );
  let terminalsRefreshToken = $derived(
    appControllerState.terminalsRefreshToken,
  );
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

  // Another view chose a different Agent: Chat follows the shared selection
  // when it is shown next instead of returning to its old place.
  const selectAgentFromView = (agentOrId) => {
    const agentId =
      typeof agentOrId === 'string' ? agentOrId : (agentOrId?.id ?? '');
    if (agentId && agentId !== selection.selectedAgentId) {
      navigator.forget('chat');
    }
    selection.selectAgent(agentId);
  };

  // Open chat on an Agent row: Chat shows that Agent, at its last place when
  // the Agent was already selected, else at its current Session.
  let extensionProfile = $state.raw(null);

  function editExtensionAgent(agentId, options) {
    const revision = navigator.location.revision;
    autosave.requestTransition(() => {
      if (revision === navigator.location.revision) {
        extensionProfile = { agentId, ...options, revision };
      }
    });
  }

  const openAgentChat = (agentId) => {
    if (!agentId) return false;
    selectAgentFromView(agentId);
    return openView('chat');
  };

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

  const openCronJobFromCalendar = (jobId) =>
    navigator.navigate('cron', typeof jobId === 'string' ? [jobId] : []);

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

  const rememberSettingsScrollPosition = (position) => {
    settingsScrollPosition = position;
  };

  const navigateToVoiceSettings = () => {
    navigateToSettingsPanel('voice');
  };

  // Deep-link to the System Prompt editor in Agents with a given Agent's
  // scope; it falls back to the default scope when that scope does not exist.
  const navigateToAgentPromptScope = (agentId) =>
    navigator.navigate('agents', [
      '~system-prompt',
      'edit',
      ...(agentId ? [`agent:${agentId}`] : []),
    ]);

  // Deep-link to one Skill's page in the Skills manager, seen from an Agent.
  const navigateToAgentSkill = (agentId, skillId) =>
    navigator.navigate('skills', [`agent:${agentId}`, skillId]);

  const navigateToProjectSkill = (projectId, skillId) =>
    navigator.navigate('skills', [`project:${projectId}`, skillId]);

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
      {#if activeViewId.startsWith('extension:')}
        {@const page = extensions.extensionPages.find(
          (item) => item.route === activeViewId,
        )}
        <LazyContent load={loadExtensionPage}>
          {#snippet children(Component)}
            <Component
              descriptor={page}
              apiCapabilities={extensions.apiCapabilities}
              navigation={navigator.view(activeViewId)}
              theme={{ ...extensions.extensionPageTheme }}
              locale={setup.settings?.appearance?.language ?? 'en'}
              timezone={dateTimePrefs.timeZone}
              subscribeInvalidations={extensions.subscribeInvalidations}
              onToast={(message, variant) =>
                desktop.showToast({ title: message, variant })}
              onOpenSession={(address) =>
                chatNavigation.openSessionLink(address)}
              onOpenAgent={editExtensionAgent}
            />
          {/snippet}
        </LazyContent>
        {#if extensionProfile && extensionProfile.revision === navigator.location.revision}
          {#key extensionProfile}
            <Modal
              title={t('agents.profile.edit')}
              size="xl"
              variant="sheet"
              onClose={() =>
                autosave.requestTransition(() => (extensionProfile = null))}
            >
              {#snippet body()}
                <LazyContent load={loadAgentsView}>
                  {#snippet children(Component)}
                    <Component
                      profile={extensionProfile}
                      agentsRefreshToken={selection.agentsRefreshToken}
                      {memoriesRefreshToken}
                      {modelsRefreshToken}
                      {projectsRefreshToken}
                      {skillsRefreshToken}
                      onToast={desktop.showToast}
                      onNavigateToSettingsPanel={navigateToSettingsPanel}
                      onNavigateToAgentPrompt={navigateToAgentPromptScope}
                      onOpenSkill={navigateToAgentSkill}
                    />
                  {/snippet}
                </LazyContent>
              {/snippet}
            </Modal>
          {/key}
        {/if}
      {:else if activeViewId === 'agents'}
        <LazyContent load={loadAgentsView}>
          {#snippet children(Component)}
            <Component
              navigation={navigator.view('agents')}
              sharedSelectedAgentId={selection.selectedAgentId}
              onAgentsChanged={selection.refreshAgents}
              onAgentSelected={selectAgentFromView}
              onOpenChat={openAgentChat}
              onOpenInSplit={chatNavigation.openAgentInSplit}
              onToast={desktop.showToast}
              onNavigateToSettingsPanel={navigateToSettingsPanel}
              onNavigateToAgentPrompt={navigateToAgentPromptScope}
              onOpenSkill={navigateToAgentSkill}
              subscribeAgentRenames={selection.subscribeAgentRenames}
              agentsRefreshToken={selection.agentsRefreshToken}
              {memoriesRefreshToken}
              {modelsRefreshToken}
              {projectsRefreshToken}
              {skillsRefreshToken}
            />
          {/snippet}
        </LazyContent>
      {:else if activeViewId === 'terminals'}
        <LazyContent load={loadTerminalsView}>
          {#snippet children(Component)}
            <Component
              bind:this={terminalsView}
              navigation={navigator.view('terminals')}
              {terminalsRefreshToken}
              {serverUnavailable}
              onToast={desktop.showToast}
              onOpenSession={chatNavigation.navigateToSession}
            />
          {/snippet}
        </LazyContent>
      {:else if activeViewId === 'projects'}
        <LazyContent load={loadProjectsView}>
          {#snippet children(Component)}
            <Component
              navigation={navigator.view('projects')}
              selectedProjectId={selection.managedProjectId}
              {memoriesRefreshToken}
              onProjectSelected={selection.selectManagedProject}
              onToast={desktop.showToast}
              onNavigateToSettingsPanel={navigateToSettingsPanel}
              onOpenSkill={navigateToProjectSkill}
              agentsRefreshToken={selection.agentsRefreshToken}
              {modelsRefreshToken}
              {projectsRefreshToken}
              {skillsRefreshToken}
            />
          {/snippet}
        </LazyContent>
      {:else if activeViewId === 'calendar'}
        <LazyContent load={loadCalendarView}>
          {#snippet children(Component)}
            <Component
              navigation={navigator.view('calendar')}
              onToast={desktop.showToast}
              {serverUnavailable}
              {calendarRefreshToken}
              {cronRefreshToken}
              subscribeAgentRenames={selection.subscribeAgentRenames}
              agentsRefreshToken={selection.agentsRefreshToken}
              onOpenCronJob={openCronJobFromCalendar}
              onOpenSession={chatNavigation.navigateToSession}
            />
          {/snippet}
        </LazyContent>
      {:else if activeViewId === 'cron'}
        <LazyContent load={loadCronView}>
          {#snippet children(Component)}
            <Component
              navigation={navigator.view('cron')}
              {modelsRefreshToken}
              subscribeAgentRenames={selection.subscribeAgentRenames}
              bind:newJobDraft={cronNewJobDraft}
              scheduleActivity={schedules.jobs}
              activityError={schedules.error}
              onRefreshActivity={schedules.refresh}
              onOpenSession={chatNavigation.navigateToSession}
              onToast={desktop.showToast}
              {serverUnavailable}
              {cronRefreshToken}
              agentsRefreshToken={selection.agentsRefreshToken}
              {projectsRefreshToken}
            />
          {/snippet}
        </LazyContent>
      {:else if activeViewId === 'skills'}
        <LazyContent load={loadSkillsView}>
          {#snippet children(Component)}
            <Component
              navigation={navigator.view('skills')}
              onToast={desktop.showToast}
              settings={setup.settings}
              onSettingsCommit={setup.acceptEditorSettings}
              onOpenSession={chatNavigation.navigateToSession}
              {skillsRefreshToken}
              agentsRefreshToken={selection.agentsRefreshToken}
              {projectsRefreshToken}
            />
          {/snippet}
        </LazyContent>
      {:else if activeViewId === 'settings'}
        <LazyContent load={loadSettingsView}>
          {#snippet children(Component)}
            <Component
              bind:this={settingsView}
              navigation={navigator.view('settings')}
              onSettingsCommit={setup.acceptEditorSettings}
              onNavigateToAgentDefaults={navigateToAgentDefaults}
              {providerAuthEvent}
              onToast={desktop.showToast}
              agents={selection.agents}
              projects={selection.projects}
              desktopCapabilities={desktop.desktopCapabilities}
              desktopVoice={desktop.desktopVoice}
              desktopZoom={desktop.desktopZoom}
              quickChatRevision={desktop.quickChatRevision}
              {debugTracesRefreshToken}
              onOpenSetupGuide={setup.reopenOnboarding}
              {modelsRefreshToken}
              {recallIndexStatus}
              {backgroundActivity}
              {secretStore}
              {clientsRefreshToken}
              {devicesRefreshToken}
              {credentialsRefreshToken}
              {agentSecretsRefreshToken}
              {channelsRefreshToken}
              {archiveRefreshToken}
              agentsRefreshToken={selection.agentsRefreshToken}
              {projectsRefreshToken}
              {sessionsRefreshToken}
              {skillsRefreshToken}
              onOpenSession={chatNavigation.navigateToSession}
              initialScrollPosition={settingsScrollPosition}
              onScrollPositionChange={rememberSettingsScrollPosition}
              subscribeExtensionInvalidations={extensions.subscribeInvalidations}
            />
          {/snippet}
        </LazyContent>
      {:else if activeViewId === 'statistics'}
        <LazyContent load={loadStatisticsView}>
          {#snippet children(Component)}
            <Component
              navigation={navigator.view('statistics')}
              refreshToken={appControllerState.statisticsRefreshToken}
            />
          {/snippet}
        </LazyContent>
      {/if}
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
  {#if claudeLoginOpen}
    <ClaudeCodeLoginDialog
      auth={claudeAuth}
      onClose={() => (claudeLoginOpen = false)}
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

{#if contributions.customized}
  <div class="interface-layout-recovery">
    <Button variant="secondary" onClick={() => (layoutEditorOpen = true)}>
      {t('contributions.title')}
    </Button>
  </div>
{/if}
{#if layoutEditorOpen}
  <Modal
    title={t('contributions.title')}
    size="lg"
    onClose={() => (layoutEditorOpen = false)}
  >
    {#snippet body()}
      <div class="modal-body">
        <LazyContent load={loadContributionPreferences}>
          {#snippet children(Component)}
            <div class="s-group"><Component /></div>
          {/snippet}
        </LazyContent>
      </div>
    {/snippet}
  </Modal>
{/if}

<ExtensionRequests
  subscribeInvalidations={extensions.subscribeInvalidations}
  onNoticeChange={(notice) => (extensionNotice = notice)}
/>

<NewToolsDialog
  onToast={desktop.showToast}
  refreshToken={`${appControllerState.newToolsRefreshToken}:${selection.agentsRefreshToken}:${serverRecoveryGeneration}`}
  paused={setup.onboardingActive}
/>

{#if dataStoreIncident}
  <!-- Data may be missing, so this is confirmed, not closed. -->
  <Modal title={t('dataStore.recoveredTitle')} closeDisabled>
    {#snippet body()}
      <div class="modal-body app-data-store-incident" role="alert">
        <p>{t('dataStore.recoveredMessage')}</p>
        <p class="app-data-store-incident__meta">
          {t('dataStore.database')}: {dataStoreIncident.database}
          · {t('dataStore.snapshot')}: {dataStoreIncident.restored_snapshot_id}
          · {t('dataStore.possibleLoss')}: {dataStoreIncident
            .possible_loss_interval?.start}
          → {dataStoreIncident.possible_loss_interval?.end}
        </p>
      </div>
    {/snippet}
    {#snippet footer()}
      <Button variant="primary" onClick={acknowledgeDataStoreRecovery}>
        {t('dataStore.acknowledge')}
      </Button>
    {/snippet}
  </Modal>
{/if}

<AutosaveTransitionPrompt transition={autosave} />

{#if restartDiscardConfirmOpen}
  <ConfirmDialog
    title={t('app.desktopRestart.cronDraftTitle')}
    body={t('app.desktopRestart.cronDraftBody')}
    confirmLabel={t('app.desktopRestart.cronDraftConfirm')}
    onConfirm={confirmRestartDiscardingCronDraft}
    onCancel={() => (restartDiscardConfirmOpen = false)}
  />
{/if}

{#if serverSwitcherOpen}
  <Modal
    title={t('settings.desktop.switchModalTitle')}
    labelledById="desktop-server-switch-title"
    size="lg"
    onClose={() => (serverSwitcherOpen = false)}
  >
    {#snippet body()}
      <div class="modal-body">
        <LazyContent load={loadDesktopConnectionSettings}>
          {#snippet children(Component)}
            <Component
              idPrefix="desktop-outage-server"
              onToast={desktop.showToast}
            />
          {/snippet}
        </LazyContent>
      </div>
    {/snippet}
  </Modal>
{/if}

<style>
  .interface-layout-recovery {
    position: fixed;
    right: var(--space-md);
    bottom: var(--space-md);
    z-index: 1050;
  }

  .app-data-store-incident p {
    margin: 0;
    color: var(--text-med);
    font-size: var(--fs-body-sm);
  }

  .app-data-store-incident .app-data-store-incident__meta {
    margin-top: var(--space-sm);
    overflow-wrap: anywhere;
    font-size: var(--fs-caption);
  }
</style>
