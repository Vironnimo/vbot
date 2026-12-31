import { createSessionInfo } from './sessionInfo.svelte.js';
import { untrack } from 'svelte';
import { isImeComposing } from '$lib/keyboard.js';
import { latestSearchMessage } from '$lib/chatState/sessionSearch.svelte.js';

// The two panels occupy the same space. Search can close Session information
// temporarily without changing the user's saved preference.
export function createChatViewPanels(context) {
  const { target, search, navigation, navigator, chatTitleId } = context;

  let sessionEdits = $state(0);
  const sessionInfo = createSessionInfo({
    target,
    get ready() {
      return context.active && Boolean(context.activity.readySession);
    },
    chatController: context.chatController,
    get sessionsRefreshToken() {
      return `${context.sessionSettings.view?.revision}:${sessionEdits}`;
    },
    get timelineItems() {
      return context.activity.timelineItems;
    },
    get sessionUsage() {
      return target.activeSessionState?.sessionUsage;
    },
    get subAgentActivityRevision() {
      return context.chatState.subAgentActivityRevision;
    },
    get subAgentStatuses() {
      return context.chatState.subAgentStatuses;
    },
  });
  let activityPanelOpen = $state(untrack(() => context.initialInfoPanelOpen));
  let runningCount = $state(0);
  let searchPanel = $state(null);
  function setInfoPanelOpen(open) {
    if (activityPanelOpen === open) return;
    activityPanelOpen = open;
    context.onInfoPanelOpenChange(open);
  }
  const searchOpen = $derived(
    Boolean(
      search.key &&
      context.active &&
      !context.staleGeneration &&
      search.isOpenFor(target.activeSessionState),
    ),
  );
  const latestSearchId = $derived(
    searchOpen && search.query
      ? latestSearchMessage(target.activeSessionState?.timelineItems ?? [])
      : '',
  );
  $effect(() => {
    if (search.key && !searchOpen) untrack(search.close);
  });
  $effect(() => {
    if (!searchOpen) return;
    return navigator?.registerLayer({ close: closeSearch });
  });
  $effect(() => {
    latestSearchId;
    target.activeSessionState?.historyAfter;
    target.activeSessionState?.historyEditVersion;
    if (searchOpen) untrack(() => search.refresh());
  });

  function openSearch() {
    const session = target.activeSessionState;
    if (!session?.sessionId) return;
    activityPanelOpen = false;
    search.open(session);
    searchPanel?.focusField();
  }
  function closeSearch() {
    search.close();
    document
      .getElementById(`${chatTitleId}-search`)
      ?.focus({ preventScroll: true });
  }

  function handleChatShortcut(event) {
    if (
      !context.active ||
      !context.interactive ||
      context.boundSession ||
      event.defaultPrevented ||
      document.querySelector('[aria-modal="true"]')
    )
      return;

    const command = event.ctrlKey || event.metaKey;
    if (!context.staleGeneration && !isImeComposing(event)) {
      if (event.key === 'Escape' && searchOpen) {
        event.preventDefault();
        closeSearch();
        return;
      }
      if (
        command &&
        !event.shiftKey &&
        !event.altKey &&
        event.key?.toLowerCase() === 'f' &&
        target.activeSessionState?.sessionId &&
        !searchPanel?.fieldFocused()
      ) {
        event.preventDefault();
        openSearch();
        return;
      }
    }

    // New Session remains available when the displayed Session was replaced.
    if (
      command &&
      !event.altKey &&
      event.shiftKey &&
      event.key?.toLowerCase() === 'o'
    ) {
      event.preventDefault();
      if (!context.newSessionDisabled) void navigation.handleNewSession();
    }
  }

  return {
    sessionInfo,
    get sessionEdits() {
      return sessionEdits;
    },
    onSessionEdited() {
      sessionEdits += 1;
    },
    get searchOpen() {
      return searchOpen;
    },
    get searchPanel() {
      return searchPanel;
    },
    set searchPanel(value) {
      searchPanel = value;
    },
    get infoOpen() {
      return activityPanelOpen;
    },
    setInfoPanelOpen,
    get runningCount() {
      return runningCount;
    },
    set runningCount(value) {
      runningCount = value;
    },
    toggleInfo() {
      search.close();
      setInfoPanelOpen(!activityPanelOpen);
    },
    closeSearch,
    toggleSearch() {
      if (searchOpen) closeSearch();
      else openSearch();
    },
    handleChatShortcut,
  };
}
