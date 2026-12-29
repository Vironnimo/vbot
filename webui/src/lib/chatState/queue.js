import { extractMentionTokens, resolveMentionFiles } from '../fileMentions.js';
import { t } from '../i18n.js';
import { formatAgentAddress } from '../agentAddress.js';
import {
  sessionKey,
  isRunActive,
  supersedeRenamedSessionKey,
  syncQueueFromServer,
  removeQueuedMessage,
} from './sessionState.js';

const RPC_ERROR_QUEUE_ITEM_STEERING = 'queue_item_steering';

// Authoritative Queue reads and mutations share one freshness boundary.
export function createChatQueue({
  chatState,
  operations,
  isDisplayedSession,
  refreshSessionHistory,
  errorMessage,
  onRestartQueueDiscarded,
}) {
  const queueSyncVersions = new Map();
  let handledQueueInvalidation = null;

  function invalidateQueueSync(sessionState) {
    const version = (queueSyncVersions.get(sessionState.key) ?? 0) + 1;
    queueSyncVersions.set(sessionState.key, version);
    return version;
  }

  // Removing the last queued input can make a failed Run retryable without
  // appending any History. Only a fresh timeline can authorize that action.
  function refreshRetryAfterDrain(session) {
    if (
      session.queue.length ||
      isRunActive(session) ||
      !isDisplayedSession(session.agentId, session.sessionId)
    )
      return false;
    const last = session.timelineItems.findLast(
      (item) => item.type === 'assistant_run',
    );
    if (!['failed', 'interrupted'].includes(last?.status)) return false;
    void refreshSessionHistory(session.agentId, session.sessionId);
    return true;
  }

  function replaceQueue(session, items) {
    const hadItems = session.queue.length > 0;
    syncQueueFromServer(session, items);
    session.queueSyncError = '';
    if (hadItems) refreshRetryAfterDrain(session);
  }

  // Reads a Session's Queue again after its Run ended or another window
  // changed it, where the Queue is shown or still holds items. Any other
  // Session reads its Queue when opened.
  async function refreshSessionQueue(sessionState) {
    if (
      isDisplayedSession(sessionState?.agentId, sessionState?.sessionId) ||
      sessionState?.queue?.length > 0
    ) {
      return syncSessionQueue(sessionState);
    }
  }

  async function syncSessionQueue(sessionState) {
    if (!sessionState?.agentId || !sessionState?.sessionId) {
      return;
    }
    const requestVersion = invalidateQueueSync(sessionState);
    const isLatestRequest = () =>
      queueSyncVersions.get(sessionState.key) === requestVersion;
    try {
      const result = await operations.listQueue(
        sessionState.agentId,
        sessionState.sessionId,
      );
      if (!isLatestRequest()) {
        return;
      }
      replaceQueue(sessionState, result?.items ?? []);
    } catch (error) {
      if (!isLatestRequest()) {
        return;
      }
      sessionState.queueSyncError = `${t('queue.syncError')} ${errorMessage(error)}`;
      return false;
    }
  }

  async function steerQueued(sessionState, itemId) {
    if (!sessionState || sessionState.steeringRequests.includes(itemId))
      return false;
    sessionState.actionError = '';
    sessionState.steeringRequests.push(itemId);
    try {
      await operations.steerQueueItem(
        sessionState.agentId,
        sessionState.sessionId,
        itemId,
      );
      // Keep the accepted selection visible even if the follow-up read fails.
      const accepted = sessionState.queue.find((item) => item.id === itemId);
      if (accepted) accepted.steering = true;
      await syncSessionQueue(sessionState);
      return true;
    } catch (error) {
      sessionState.actionError = `${t('queue.steerError')} ${errorMessage(error)}`;
      void syncSessionQueue(sessionState);
      return false;
    } finally {
      sessionState.steeringRequests = sessionState.steeringRequests.filter(
        (id) => id !== itemId,
      );
    }
  }

  async function removeQueued(sessionState, queuedMessageId) {
    if (!sessionState) {
      return false;
    }
    sessionState.actionError = '';
    try {
      await operations.removeFromQueue(
        sessionState.agentId,
        sessionState.sessionId,
        queuedMessageId,
      );
      const removed = removeQueuedMessage(sessionState, queuedMessageId);
      // History also resyncs the Queue, retiring earlier reads.
      if (!removed || !refreshRetryAfterDrain(sessionState))
        await syncSessionQueue(sessionState);
      return true;
    } catch (error) {
      if (await reportQueueItemSteering(sessionState, error)) return false;
      await syncSessionQueue(sessionState);
      sessionState.actionError = `${t('queue.removeError')} ${errorMessage(error)}`;
      return false;
    }
  }

  // The item is already bound for the running Run; refresh the Queue so its
  // steering state (or its delivery) replaces the stale local controls.
  async function reportQueueItemSteering(sessionState, error) {
    if (error?.code !== RPC_ERROR_QUEUE_ITEM_STEERING) return false;
    sessionState.actionError = t('queue.steeringLocked');
    await syncSessionQueue(sessionState);
    return true;
  }

  async function updateQueued(
    sessionState,
    queuedMessageId,
    newContent,
    expectedContent,
  ) {
    if (!sessionState) {
      return false;
    }
    sessionState.actionError = '';
    try {
      const { agentId, sessionId } = sessionState;
      const tokens = extractMentionTokens(newContent);
      const roots = new Set();
      const fileMentions = tokens.length
        ? await resolveMentionFiles(tokens, {
            listFiles: (request) =>
              operations.listFiles(agentId, { sessionId, ...request }),
            checkRoot: (root) => roots.add(root),
          })
        : [];
      // Directory lookups can race a change to the Project after the index read.
      const [expectedFileRoot] = roots;
      if (fileMentions.length && (roots.size !== 1 || !expectedFileRoot))
        throw new Error(t('queue.fileRootChanged'));
      await operations.updateQueueItem(
        agentId,
        sessionId,
        queuedMessageId,
        newContent,
        { fileMentions, expectedFileRoot, expectedContent },
      );
      // Acceptance proves this edit was saved, not that it is still current:
      // another window may have changed or consumed the item before this reply.
      // The fresh read also retires any Queue read that predates acceptance.
      await syncSessionQueue(sessionState);
      return true;
    } catch (error) {
      if (await reportQueueItemSteering(sessionState, error)) return false;
      if (error?.code === 'queue_item_changed') {
        await syncSessionQueue(sessionState);
        return false;
      }
      sessionState.actionError = `${t('queue.editError')} ${errorMessage(error)}`;
      return false;
    }
  }

  function applyConnectionSnapshot(snapshot) {
    if (Array.isArray(snapshot.queues)) {
      const queueItemsBySession = new Map();
      for (const queueScope of snapshot.queues) {
        if (
          typeof queueScope?.agent_id !== 'string' ||
          typeof queueScope?.session_id !== 'string'
        ) {
          continue;
        }
        queueItemsBySession.set(
          sessionKey(
            formatAgentAddress(queueScope.agent_id, queueScope.project_id),
            queueScope.session_id,
          ),
          Array.isArray(queueScope.items) ? queueScope.items : [],
        );
      }

      let discardedCount = 0;
      for (const sessionState of Object.values(chatState.sessions)) {
        const serverItems = queueItemsBySession.get(sessionState.key) ?? [];
        if (snapshot.replay_status === 'epoch_changed') {
          const serverItemIds = new Set(
            serverItems.map((item) => item?.id).filter(Boolean),
          );
          discardedCount += sessionState.queue.filter(
            (item) => item?.id && !serverItemIds.has(item.id),
          ).length;
        }
        invalidateQueueSync(sessionState);
        replaceQueue(sessionState, serverItems);
      }
      if (discardedCount > 0) {
        onRestartQueueDiscarded(discardedCount);
      }
    }
  }

  function applyQueueInvalidation(scope) {
    if (!scope || scope === handledQueueInvalidation) {
      return false;
    }
    handledQueueInvalidation = scope;
    if (!scope.sessionId) {
      return true;
    }
    const key = sessionKey(
      formatAgentAddress(scope.agentId, scope.projectId),
      scope.sessionId,
    );
    const sessionState = chatState.sessions[key];
    // Owner availability changes invalidate this Queue too. The displayed
    // Session's incremental History carries write access and refreshes the
    // Queue itself, even if it has no new messages.
    if (
      sessionState?.ownedInput &&
      isDisplayedSession(sessionState.agentId, sessionState.sessionId)
    )
      void refreshSessionHistory(sessionState.agentId, sessionState.sessionId);
    else if (sessionState) void refreshSessionQueue(sessionState);
    return true;
  }

  return {
    refreshSessionQueue,
    syncSessionQueue,
    steerQueued,
    removeQueued,
    updateQueued,
    applyQueueInvalidation,
    applyConnectionSnapshot,
    renameSession(oldKey, newKey) {
      supersedeRenamedSessionKey(queueSyncVersions, oldKey, newKey);
    },
    destroy() {
      queueSyncVersions.clear();
    },
  };
}
