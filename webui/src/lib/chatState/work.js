import { qualifyAgentAddress } from '../agentAddress.js';
import { createCoalescedRefresh } from '../sessionInvalidation.js';

// chat.work covers the entire subtree. Only direct Sub-Agents and the
// displayed Session's own background commands have top-level task rows.
function projectWork(work, session) {
  const subAgents = [];
  const commands = [];
  const subAgentCommands = [];
  for (const entry of work.running ?? []) {
    const address = qualifyAgentAddress(entry.agent_id, entry.project_id);
    if (entry.kind === 'subagent' && !entry.parent_id) {
      subAgents.push({
        ...entry,
        agent_id: address,
        title: entry.label,
        status: entry.status === 'running' ? 'working' : entry.status,
      });
    } else if (entry.kind === 'command' && entry.direct_subagent_id) {
      subAgentCommands.push({
        subAgentId: entry.direct_subagent_id,
        sessionId: entry.session_id,
        commandId: entry.id,
        label: entry.label,
      });
    } else if (
      entry.kind === 'command' &&
      !entry.subagent_id &&
      address === session.agentId &&
      entry.session_id === session.sessionId
    ) {
      commands.push({
        id: entry.id,
        label: entry.label,
        status: entry.status,
        stillRunning: entry.still_running,
      });
    }
  }
  return {
    run_active: work.run_active,
    background_work_running: work.background_work_running,
    subAgents,
    commands,
    subAgentCommands,
  };
}

// Internal to the Chat controller. The server owns which work belongs to the
// complete Session subtree; loaded Timeline rows are only a presentation.
export function createChatWork({
  operations,
  chatState,
  reconcileSubAgentTree,
}) {
  let selected = null;

  function release() {
    if (!selected) return;
    clearTimeout(selected.retryTimer);
    selected.refresh.destroy();
    selected = null;
  }

  function invalidate(entry) {
    entry.version += 1;
    entry.retryAttempt = 0;
    clearTimeout(entry.retryTimer);
  }

  function select(sessionState) {
    if (!sessionState?.agentId || !sessionState?.sessionId) {
      release();
      return;
    }
    const { key, generationEpoch } = sessionState;
    if (
      selected?.sessionState === sessionState &&
      selected.key === key &&
      selected.generationEpoch === generationEpoch
    ) {
      invalidate(selected);
      selected.refresh.schedule();
      return;
    }
    release();
    const entry = {
      key,
      generationEpoch,
      sessionState,
      version: 0,
      retryAttempt: 0,
      retryTimer: null,
      refresh: createCoalescedRefresh(read),
    };
    selected = entry;
    void entry.refresh.run();

    async function read() {
      const version = entry.version;
      const current = () =>
        selected === entry &&
        version === entry.version &&
        sessionState.key === key &&
        sessionState.generationEpoch === generationEpoch;
      try {
        const previousStatuses = chatState.subAgentStatuses;
        const work = await operations.getSessionWork(
          sessionState.agentId,
          sessionState.sessionId,
        );
        if (!current()) return;
        if (typeof work?.background_work_running !== 'boolean') return;
        const { subAgentCommands, ...projection } = projectWork(
          work,
          sessionState,
        );
        // The same exact Run/Queue selection drives Stop, even before the
        // slower Session-info tree or the Tool that started it arrives.
        reconcileSubAgentTree(
          projection.subAgents,
          previousStatuses,
          sessionState.workProjection?.subAgents,
        );
        // Both History and chat.work report the complete list. A command
        // below the Session can start without adding anything to its History.
        if (Array.isArray(work.running))
          sessionState.subAgentBackgroundCommands = subAgentCommands;
        sessionState.workProjection = projection;
        entry.retryAttempt = 0;
      } catch {
        // Keep the last accepted projection on an unavailable read, and retry
        // even if idle work produces no further lifecycle event to wake us.
        if (!current()) return;
        const delay = Math.min(10000, 1000 * 2 ** entry.retryAttempt);
        entry.retryAttempt += 1;
        entry.retryTimer = setTimeout(() => {
          entry.retryTimer = null;
          if (current()) entry.refresh.schedule();
        }, delay);
      }
    }
  }

  return {
    sync: select,
    refresh(sessionState) {
      if (!selected || selected.key !== sessionState?.key) return;
      invalidate(selected);
      void selected.refresh.run();
    },
    destroy: release,
  };
}
