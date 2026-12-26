import { parseAgentAddress } from '$lib/agentAddress.js';
import { setAgents } from '$lib/chatState.js';

export function createSessionDeletion(context, navigation) {
  // A Session deleted from the other Chat area of the workspace or reported
  // deleted by the server (another window, or this window's own deletion
  // echoed back): release this area's pointer to it too, without a history
  // entry or composer focus.
  let handledSiblingDeletionId = 0;
  $effect(() => {
    const deletion = context.siblingSessionDeletion;
    const requestId = deletion?.requestId ?? 0;
    if (!requestId || requestId === handledSiblingDeletionId) {
      return;
    }
    handledSiblingDeletionId = requestId;
    void handleSessionDeleted(deletion, { passive: true });
  });

  // A session was deleted from the drawer (or passively: from the other Chat
  // area, or reported by the server). The area first releases its own pointer
  // to it: this area keeps its Session selection across roster refreshes
  // (`preserveSessionSelection`), so an identity Agent's current pointer would
  // otherwise keep naming the archived Session, and a Project Agent's locally
  // held Session would reopen it on the next agent selection. The server
  // re-aimed the identity pointer to the landing it returned (#2:
  // most-recently-active remaining, else none: the Agent shows a draft). If
  // this area was viewing the deleted Session (current or override), it then
  // navigates to that landing; otherwise it stays put and lets the list
  // refresh.
  //
  // The server's deletion event and the drawer's delete response arrive in
  // either order. When the event came first, this area already followed
  // passively; the drawer's deletion then completes the deliberate part
  // (composer focus) instead of finding nothing to do. Either way the deleted
  // Session's history entry is corrected to its landing, never a new step.
  let passiveDeletionFollow = null;
  let localDeletionFocus = null;
  const beginSessionDeletion = ({ sessionId, agentAddress }) => {
    const intent = { sessionId, agentAddress };
    localDeletionFocus = intent;
    return {
      focusAfterLoad: context.layout.captureComposerFocus(),
      release() {
        if (localDeletionFocus === intent) localDeletionFocus = null;
      },
    };
  };
  const handleSessionDeleted = async (
    { deletedSessionId, nextSessionId, agentAddress } = {},
    { passive = false, focusAfterLoad } = {},
  ) => {
    const removedId = String(deletedSessionId ?? '').trim();
    const landingId = String(nextSessionId ?? '').trim();
    const ownerAddress =
      String(agentAddress ?? '').trim() ||
      context.target.activeAddressing().agentAddress;
    if (!removedId || !ownerAddress) {
      return;
    }
    const viewedSessionId =
      navigation.viewingSessionId ||
      context.target.activeAgent?.current_session_id ||
      '';
    const viewedOwner = context.target.activeAddressing().agentAddress;
    if (passive) {
      // The server echo is part of this area's confirmed deletion. It may
      // land first without retiring the focus captured at confirmation.
      if (
        viewedSessionId === removedId &&
        viewedOwner === ownerAddress &&
        (localDeletionFocus?.sessionId !== removedId ||
          localDeletionFocus.agentAddress !== ownerAddress)
      ) {
        context.layout.cancelComposerFocus();
      }
    } else {
      focusAfterLoad ??= context.layout.captureComposerFocus();
    }
    releaseDeletedSession(ownerAddress, removedId, landingId);
    if (!passive) {
      context.onSessionDeleted?.({
        deletedSessionId: removedId,
        nextSessionId: landingId,
        agentAddress: ownerAddress,
      });
    }
    const followed = passiveDeletionFollow;
    if (
      !passive &&
      followed?.removedId === removedId &&
      followed.ownerAddress === ownerAddress &&
      viewedOwner === ownerAddress &&
      followed.landingId === viewedSessionId
    ) {
      passiveDeletionFollow = null;
      await followed.loaded;
      focusAfterLoad?.();
      return;
    }
    if (viewedSessionId !== removedId || viewedOwner !== ownerAddress) {
      return;
    }
    if (passive) {
      // Another area's or window's action: follow it without stealing
      // composer focus.
      const loaded = followDeletionLanding(ownerAddress, landingId);
      passiveDeletionFollow = { ownerAddress, removedId, landingId, loaded };
      await loaded;
      return;
    }
    passiveDeletionFollow = null;
    // The deleted Session's entry now names its landing.
    await followDeletionLanding(ownerAddress, landingId);
    focusAfterLoad?.();
  };

  // Without a landing the owner has no Session left and shows a draft; a
  // deleted foreign override returns to the active Agent's own view.
  const followDeletionLanding = async (ownerAddress, landingId) => {
    if (landingId) {
      navigation.setViewedSession(ownerAddress, landingId, false);
      await context.loadHistoryForSession(ownerAddress, landingId);
      return;
    }
    if (ownerAddress === context.target.activeOwnAgentAddress()) {
      navigation.showDraft(ownerAddress);
      return;
    }
    navigation.clearSessionOverride();
    await navigation.loadActiveOwnHistory();
  };

  const releaseDeletedSession = (agentAddress, removedId, landingId) => {
    const projectSessions = context.target.projectAgentSessions;
    if (projectSessions[agentAddress] === removedId) {
      context.target.projectAgentSessions = {
        ...projectSessions,
        [agentAddress]: landingId,
      };
    }
    const { agentId, projectId } = parseAgentAddress(agentAddress);
    if (projectId) {
      return;
    }
    const agents = context.chatState.agents;
    context.chatState.unlistedAgentSessions =
      context.chatState.unlistedAgentSessions.map(([id, held]) => [
        id,
        id === agentId && held === removedId ? landingId : held,
      ]);
    if (
      agents.some(
        (agent) =>
          agent.id === agentId && agent.current_session_id === removedId,
      )
    ) {
      setAgents(
        context.chatState,
        agents.map((agent) =>
          agent.id === agentId
            ? { ...agent, current_session_id: landingId }
            : agent,
        ),
      );
    }
  };

  return { beginSessionDeletion, handleSessionDeleted };
}
