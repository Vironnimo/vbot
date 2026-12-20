import { untrack } from 'svelte';
import { identityAgentRename, parseAgentAddress } from '$lib/agentAddress.js';
import { sameLocation } from '$lib/navigation.svelte.js';

// Synchronizes ChatWorkspace's chosen area with shell locations and external
// Session links, including drafts, hidden reports, split requests and renames.
export function createAppChatNavigation({ navigator, selection, openChat }) {
  // Chat reports every place it moves to. App turns places it
  // did not choose itself (Back/Forward, deep links, the main navigation)
  // into a restore request for Chat.
  const chatNavigation = navigator.view('chat');
  const activeViewId = $derived(navigator.location.view);
  let chatShownSession = $state(null);
  let pendingSessionNavigation = $state(null);
  let chatRestoreRequestId = 0;
  let lastChatLocation = null;
  let acceptedLink = null;
  const linkedSession = $derived.by(() => {
    const { view, place, origin } = navigator.location;
    return view === 'chat' && place[0] && place[1]
      ? { agentId: place[0], sessionId: place[1], preload: origin !== 'view' }
      : null;
  });

  // A copied Project link has no selection metadata. Wait until its Team is
  // known before deciding whether it selects a member or views a hidden owner.
  const chatLinkWaitingForProjects = (location) =>
    !selection.projectsLoaded &&
    !selection.projectsSettled &&
    !location.extra?.selection &&
    Boolean(parseAgentAddress(location.place[0]).projectId);

  // Restores wait for the Agent roster, so an entry's Agent is known when
  // Chat applies it.
  $effect.pre(() => {
    const location = navigator.location;
    if (location.view !== 'chat') {
      pendingSessionNavigation = null;
      lastChatLocation = null;
      return;
    }
    if (!selection.agentsLoaded || chatLinkWaitingForProjects(location)) return;
    untrack(() => {
      const previous = lastChatLocation;
      lastChatLocation = location;
      if (location.origin === 'view' || sameLocation(previous, location)) {
        return;
      }
      // Chat names its first shown Session itself once it resolves; when it
      // already resolved while hidden, the start place is corrected below.
      if (
        !previous &&
        !chatShownSession &&
        location.place.length === 0 &&
        !location.extra
      ) {
        return;
      }
      const [agentId = '', sessionId = ''] = location.place;
      const subAgent = location.extra?.subAgent === true;
      const shown = chatShownSession;
      const requestedSelection = location.extra?.selection;
      const currentSelection = selection.currentNavigationSelection();
      // A pending Project restore can already have changed the selection
      // while the previous Session is still on screen.
      if (
        shown?.agentId === agentId &&
        shown.sessionId === sessionId &&
        shown.subAgent === subAgent &&
        shown.generationId === location.extra?.generationId &&
        requestedSelection &&
        requestedSelection.agentId === currentSelection.agentId &&
        requestedSelection.projectId === currentSelection.projectId &&
        requestedSelection.projectAgentId === currentSelection.projectAgentId
      ) {
        pendingSessionNavigation = null;
        acceptedLink = linkedSession;
        return;
      }
      chatRestoreRequestId += 1;
      // A place naming only an Agent is that Agent's unsaved draft.
      pendingSessionNavigation = {
        ...(agentId && sessionId
          ? {
              agentId,
              sessionId,
              ...(location.extra?.generationId
                ? { generationId: location.extra.generationId }
                : {}),
              subAgent,
              followSession: subAgent && location.origin === 'app',
            }
          : agentId
            ? { agentId, draft: true }
            : { returnToCurrent: true }),
        selection: location.extra?.selection ?? null,
        requestId: chatRestoreRequestId,
      };
    });
  });

  const chatExtra = (subAgent, generationId) => ({
    ...(generationId ? { generationId } : {}),
    selection: selection.currentNavigationSelection(),
    subAgent: subAgent === true,
  });

  // Chat reports its current place as `{agentId, sessionId, subAgent}`.
  // A draft has an empty `sessionId` and its place names only the Agent.
  // A report while Chat is hidden corrects the place Chat returns to
  // and never pulls the app back to Chat.
  const handleChatSessionNavigation = (session, { replace = false } = {}) => {
    chatShownSession = session ?? null;
    if (!session) return false;
    if (
      replace &&
      activeViewId === 'chat' &&
      (chatLinkWaitingForProjects(navigator.location) ||
        (linkedSession?.preload &&
          linkedSession !== acceptedLink &&
          (session.agentId !== linkedSession.agentId ||
            session.sessionId !== linkedSession.sessionId)))
    )
      return false;
    acceptedLink = linkedSession;
    const place = [session.agentId, session.sessionId];
    const extra = chatExtra(session.subAgent, session.generationId);
    return replace || activeViewId !== 'chat'
      ? chatNavigation.replace(place, { extra })
      : chatNavigation.navigate(place, { extra });
  };

  const navigateToSession = (
    agentId,
    sessionId,
    subAgent = false,
    generationId,
  ) => {
    if (!agentId || !sessionId) return false;
    return navigator.navigate('chat', [agentId, sessionId], {
      extra: chatExtra(subAgent, generationId),
    });
  };

  // Open in split view on an Agent row: Chat shows that Agent beside the area
  // it shows now. A request whose switch to Chat did not happen (an autosave
  // prompt, then another view) is dropped instead of applying later.
  let chatSplitRequest = $state(null);
  const openAgentInSplit = (agentId) => {
    if (!agentId) return false;
    chatSplitRequest = {
      target: { agentAddress: agentId },
      requestId: (chatSplitRequest?.requestId ?? 0) + 1,
      revision: navigator.location.revision,
    };
    return openChat();
  };
  $effect(() => {
    const location = navigator.location;
    if (
      chatSplitRequest &&
      location.view !== 'chat' &&
      location.revision !== untrack(() => chatSplitRequest.revision)
    ) {
      chatSplitRequest = null;
    }
  });

  // A remembered Location with an Identity Agent's old id replaced by its
  // new one.
  function renameAgentInLocation(location, rename) {
    const { fromAgent: oldAgentId, toAgent: newAgentId } = rename;
    const resolve = (agentId) =>
      agentId === oldAgentId ? newAgentId : agentId;
    const remapScope = (segment) =>
      segment.startsWith('agent:')
        ? `agent:${resolve(segment.slice('agent:'.length))}`
        : segment;
    if (location.view === 'chat') {
      const [agentId, ...rest] = location.place;
      if (agentId === oldAgentId && !rename.moves(agentId, rest[0]))
        return location;
      const chatSelection = location.extra?.selection;
      return {
        ...location,
        place:
          agentId && !agentId.includes('@')
            ? [resolve(agentId), ...rest]
            : location.place,
        extra: chatSelection
          ? {
              ...location.extra,
              selection: {
                ...chatSelection,
                agentId: rename.movesSelection(
                  chatSelection.agentId,
                  { agentId, sessionId: rest[0] },
                  selection.agents,
                )
                  ? newAgentId
                  : chatSelection.agentId,
              },
            }
          : location.extra,
      };
    }
    // The System Prompt inside Agents names Agents as scopes.
    if (location.view === 'agents' && location.place[0] === '~system-prompt') {
      return { ...location, place: location.place.map(remapScope) };
    }
    if (location.view === 'agents' && location.place[0]) {
      return {
        ...location,
        place: [resolve(location.place[0]), ...location.place.slice(1)],
      };
    }
    if (location.view === 'skills') {
      return { ...location, place: location.place.map(remapScope) };
    }
    return location;
  }

  const navigateToSubAgent = (target) =>
    navigateToSession(target?.agentId, target?.sessionId, true);

  // Opens one Session from outside the page, the way Live UI's `open` action
  // does: a startup link or a request of the Desktop app.
  const openSessionLink = ({ agentId, sessionId }) =>
    navigateToSession(agentId, sessionId);

  function remapIdentityAgentId(oldAgentId, newAgentId, replayActiveRuns) {
    const rename = identityAgentRename(
      oldAgentId,
      newAgentId,
      replayActiveRuns,
      selection.serverAgents,
    );
    if (rename.moves(chatShownSession?.agentId, chatShownSession?.sessionId)) {
      chatShownSession = { ...chatShownSession, agentId: newAgentId };
    }
    navigator.remapAll((location) => renameAgentInLocation(location, rename));
  }

  return {
    get linkedSession() {
      return linkedSession;
    },
    get shownSession() {
      return chatShownSession;
    },
    get pendingSessionNavigation() {
      return pendingSessionNavigation;
    },
    get splitRequest() {
      return chatSplitRequest;
    },
    handleSessionNavigation: handleChatSessionNavigation,
    navigateToSession,
    navigateToSubAgent,
    openSessionLink,
    openAgentInSplit,
    remapIdentityAgentId,
  };
}
