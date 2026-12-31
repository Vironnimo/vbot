import {
  agentActivityStatus,
  agentUnreadResults,
  visibleTimelineItemsForRender,
} from '$lib/chatState.js';
import { timelineToolRuns } from '$lib/chatTimeline.js';
import {
  SESSION_WAITING,
  SESSION_WORKING,
  agentSessionActivity,
} from '$lib/sessionActivity.js';
import {
  backgroundTasks,
  currentPlan,
  laterCommandState,
  runningSubAgentCommands,
} from '$lib/chatTimelinePresentation.js';
import { formatAgentAddress, qualifyAgentAddress } from '$lib/agentAddress.js';
import { agentActivityState } from '../agentActivityTooltip.js';
import { untrack } from 'svelte';
import { approvalSessions } from '$lib/permissionApprovals.js';
import { t } from '$lib/i18n.js';

// One displayed-work projection feeds every Chat surface and unread indicator.
export function createChatViewActivity(context) {
  const { chatState, target } = context;
  // Leave a frame for the initial Timeline before starting the tree reads.
  // The panel and status recovery should still share a single tree request.
  let readySession = $state.raw(null);
  $effect(() => {
    const session = target.activeSessionState;
    if (!context.active || !session || target.openingHistory) return;
    let frame = requestAnimationFrame(() => {
      frame = requestAnimationFrame(() => {
        readySession = session;
      });
    });
    return () => {
      cancelAnimationFrame(frame);
      readySession = null;
    };
  });

  // The displayed Session's rendered rows, projected once per update and
  // shared by the timeline, the Activity panel and Sub-Agent reconciliation.
  let activeTimelineItems = $derived(
    visibleTimelineItemsForRender(target.activeSessionState),
  );
  // The plan pinned above the composer: the Session's stored plan.
  const runPlan = $derived.by(() => {
    const key = target.activeSessionState?.key;
    const state = key ? chatState.sessionActivity?.[key]?.state : null;
    return currentPlan(context.storedPlan, {
      working: state === SESSION_WORKING,
      waiting: state === SESSION_WAITING,
    });
  });
  let previousToolRuns = [];
  const toolRuns = $derived.by(() => {
    previousToolRuns = timelineToolRuns(activeTimelineItems, previousToolRuns);
    return previousToolRuns;
  });
  // The live state of the displayed Session's own background commands; a
  // fork's History names its source's commands, which never run for it.
  let displayedCommandStatuses = $derived.by(() => {
    const session = target.activeSessionState;
    const live = chatState.commandStatuses[session?.sessionId] ?? {};
    const commands = session?.workProjection?.commands;
    if (!commands?.length) return live;
    const statuses = { ...live };
    for (const command of commands)
      statuses[command.id] = laterCommandState(live[command.id], command);
    return statuses;
  });
  // The background commands the displayed Session's Sub-Agents (at every
  // depth) still run, by the id of its own Sub-Agent above them; each follows
  // the live state of the Session that runs it.
  let displayedSubAgentCommands = $derived(
    runningSubAgentCommands(
      target.activeSessionState?.subAgentBackgroundCommands,
      chatState.commandStatuses,
    ),
  );
  // The server covers all work, including directly opened Terminals and
  // descendants absent from the loaded History. Local rows bridge the first
  // read only; an accepted empty projection retires stale local work hints.
  // A Session waiting for work that will wake it (App's Session activity)
  // offers Stop all too.
  let backgroundWorkRunning = $derived.by(() => {
    const key = target.activeSessionState?.key;
    if (key && chatState.sessionActivity?.[key]?.state === SESSION_WAITING) {
      return true;
    }
    const work = target.activeSessionState?.workProjection;
    if (work) return work.background_work_running || work.run_active;
    return (
      Object.keys(displayedSubAgentCommands).length > 0 ||
      backgroundTasks(
        toolRuns,
        chatState.subAgentStatuses,
        target.activeSessionState?.backgroundCommandStatuses,
        displayedCommandStatuses,
      ).some((task) => task.dotStatus === 'running')
    );
  });
  // Every Agent the picker offers: Identity Agents, then each Project Team.
  let pickerAgentAddresses = $derived([
    ...chatState.agents.map((agent) => agent.id),
    ...target.projectGroups.flatMap((group) =>
      group.members.map((member) =>
        formatAgentAddress(member.agent_id, group.projectId),
      ),
    ),
  ]);

  // The Agent addresses with a Tool call waiting for the user's approval.
  let approvalAddresses = $derived(
    (context.approvalRequests ?? []).flatMap((request) =>
      approvalSessions(request).map((session) =>
        qualifyAgentAddress(session.agent_id, session.project_id),
      ),
    ),
  );
  const approvalCount = $derived((context.approvalRequests ?? []).length);

  // Group the held Sessions once for the Agent bar and both badges. Keep
  // the Session objects reactive and server activity complete: work can
  // belong to a Session this Chat has never opened.
  const sessionsByAgent = $derived.by(() => {
    const groups = Object.create(null);
    for (const [key, session] of Object.entries(chatState.sessions)) {
      const group = (groups[session.agentId] ??= Object.create(null));
      group[key] = session;
    }
    return groups;
  });
  const activityFor = (address) => ({
    sessions: sessionsByAgent[address],
    sessionActivity: chatState.sessionActivity,
  });

  // Per Agent address: its status dot, unread results and what its working
  // or waiting Sessions do together (`work`, null while idle). A Tool call
  // waiting for the user's approval outranks every other state.
  let pickerAgentActivity = $derived.by(() => {
    const displayedSessionKey = target.displayedSessionKey();
    return Object.fromEntries(
      pickerAgentAddresses.map((address) => {
        const activity = activityFor(address);
        const unreadResults = agentUnreadResults(
          activity,
          address,
          displayedSessionKey,
        );
        return [
          address,
          {
            status: approvalAddresses.includes(address)
              ? 'approval'
              : agentActivityStatus(activity, address, displayedSessionKey),
            unreadCount: unreadResults.count,
            latestUnreadAt: unreadResults.latestAt,
            work: agentSessionActivity(activity.sessionActivity, address),
          },
        ];
      }),
    );
  });

  // The held Sessions' unread state over the Session list's rows; whether a
  // row works or waits comes from App's Session activity.
  let sessionDrawerActivity = $derived.by(() =>
    Object.values(chatState.sessions).map((sessionState) => ({
      agent_address: sessionState.agentId,
      session_id: sessionState.sessionId,
      unread_marker: sessionState.unreadMarker,
      notification_generation_id: sessionState.notificationGeneration,
      notification_revision: sessionState.notificationRevision,
    })),
  );

  // Unread results across every Agent on the Agent bar and in its All agents
  // list. While this Chat is shown, the displayed Session's result is being
  // read and does not count, like on the Agent bar.
  const countUnreadResults = (displayedSessionKey) =>
    pickerAgentAddresses.reduce(
      (count, address) =>
        count +
        agentUnreadResults(activityFor(address), address, displayedSessionKey)
          .count,
      0,
    );
  let unreadResultCount = $derived(
    countUnreadResults(context.active ? target.displayedSessionKey() : ''),
  );
  // The same count with the displayed Session's result included: what is
  // unread while nobody looks at the page (the Desktop's taskbar badge).
  let unattendedResultCount = $derived(countUnreadResults(''));

  $effect(() => {
    const count = unattendedResultCount + approvalCount;
    untrack(() => context.onUnattendedResults(count));
  });

  $effect(() => {
    const count = unreadResultCount + approvalCount;
    const approvalLabel =
      approvalCount === 1
        ? t('approvals.pendingOne')
        : t('approvals.pendingMany', { count: approvalCount });
    const indicator =
      count > 0
        ? {
            count,
            tone: approvalCount ? 'running' : 'unread',
            label: approvalCount
              ? [
                  approvalLabel,
                  unreadResultCount
                    ? agentActivityState('unread', unreadResultCount)
                    : '',
                ]
                  .filter(Boolean)
                  .join(' · ')
              : agentActivityState('unread', count),
          }
        : null;
    untrack(() => context.onNavigationIndicator(indicator));
  });
  return {
    get readySession() {
      return readySession === target.activeSessionState ? readySession : null;
    },
    get timelineItems() {
      return activeTimelineItems;
    },
    get toolRuns() {
      return toolRuns;
    },
    get runPlan() {
      return runPlan;
    },
    get commandStatuses() {
      return displayedCommandStatuses;
    },
    get subAgentCommands() {
      return displayedSubAgentCommands;
    },
    get backgroundWorkRunning() {
      return backgroundWorkRunning;
    },
    get pickerAgentAddresses() {
      return pickerAgentAddresses;
    },
    get pickerAgentActivity() {
      return pickerAgentActivity;
    },
    get sessionDrawerActivity() {
      return sessionDrawerActivity;
    },
  };
}
