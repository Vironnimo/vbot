import { formatDurationMs, timestampToMs } from './time.js';
import { t } from '$lib/i18n.js';
import { isPlainObject } from '$lib/values.js';
import { hasReasoningText } from '$lib/markdown/reasoning.js';
import {
  toolStatus,
  isToolPreparing,
  toolStartedTimestamp,
} from './toolFacts.js';
import { trimmedString } from './values.js';
import {
  subAgentRunStartedAt,
  isSubAgentSpawnTool,
  isSubAgentTargetTool,
  subAgentDotStatus,
  subAgentLastToolName,
  subAgentToolStatusLabel,
  subAgentAgentId,
  subAgentDescription,
  subAgentResultData,
  subAgentNavigationTarget,
  subAgentSessionPresentation,
  subAgentRuntimeLabel,
} from './subagents.js';
import {
  backgroundCommandRowState,
  backgroundCommandToolStatusLabel,
  commandWithoutTool,
} from './backgroundCommands.js';

export function isVisibleRunChild(child) {
  if (child.type === 'reasoning') {
    return hasReasoningText(child.content, child.reasoningSummary);
  }
  if (child.type === 'tool_call') {
    return shouldRenderToolCall(child);
  }
  if (
    child.type === 'compaction_separator' ||
    child.type === 'history_gap' ||
    child.type === 'goal_event' ||
    child.type === 'subagent_message' ||
    child.type === 'widget_state' ||
    child.type === 'usage_limit_warning'
  ) {
    return true;
  }
  return Boolean(child.content);
}

export const visibleRunChildren = (assistantRun) =>
  (assistantRun.items ?? []).filter(isVisibleRunChild);

// The running Run's latest visible child, or null once the Run ended. A
// viewport part of a long Run (`chatTimeline.js` `timelineRowsForViewport`)
// holds only some children and carries the whole Run's as `runItems`, so a
// part never mistakes its own last child for the Run's current activity.
export function latestRunActivity(assistantRun) {
  if (assistantRun?.status !== 'running') return null;
  return (
    (assistantRun.runItems ?? assistantRun.items)?.findLast(
      isVisibleRunChild,
    ) ?? null
  );
}

// `streaming` means a text section still comes from transient deltas and may
// later be replaced by its stable message. It does not mean that section is
// still the Run's current activity: once a later visible child exists, the
// stream has advanced and only that later child may carry the working caret.
export function isRunChildWorking(assistantRun, child) {
  if (assistantRun?.status !== 'running' || !child?.streaming || !child?.id) {
    return false;
  }
  return latestRunActivity(assistantRun)?.id === child.id;
}

// Prefer the measured first-to-last Reasoning delta span, then the live
// estimate at the latest delta. Only a stream without either uses the clock.
// Returns '' when nothing is measurable (no timing, no streamed start time).
export function reasoningDurationLabel(child, nowMs = Date.now()) {
  return formatDurationMs(reasoningDurationMs(child, nowMs));
}

export function reasoningDurationMs(child, nowMs = null) {
  const durationMs = child?.durationMs;
  if (Number.isFinite(durationMs) && durationMs >= 0) {
    return durationMs;
  }
  const estimateMs = child?.durationEstimateMs;
  if (Number.isFinite(estimateMs) && estimateMs >= 0) {
    return estimateMs;
  }
  if (!child?.streaming || nowMs === null) {
    return null;
  }
  const start = timestampToMs(child.timestamp);
  if (start === null) {
    return null;
  }
  return Math.max(0, nowMs - start);
}

export const latestLiveClockStart = (
  timelineItems,
  subAgentStatuses = {},
  backgroundCommandStatuses = {},
  commandStatuses = {},
  { waiting = false, workStartedAt = null } = {},
) => {
  let latest = null;
  function include(timestamp) {
    const ms = timestampToMs(timestamp);
    if (ms !== null && (latest === null || ms > latest)) latest = ms;
  }
  for (const assistantRun of timelineItems ?? []) {
    if (assistantRun?.type !== 'assistant_run' || assistantRun.inherited) {
      continue;
    }
    if (
      (assistantRun.status === 'running' || waiting) &&
      assistantRun.segment_tail !== false
    ) {
      include(
        assistantRun.startTimestamp ??
          assistantRun.timestamp ??
          assistantRun.timing?.work_started_at ??
          workStartedAt,
      );
    }
    // Thinking can start well into a Run. In compact mode the latest row
    // also keeps its Working group ticking while writing Tool arguments or
    // waiting for the next Model response. Its start bounds the group's start.
    const activity = latestRunActivity(assistantRun);
    if (
      activity &&
      (!assistantRun.runItems || assistantRun.items.includes(activity))
    ) {
      if (activity.type === 'reasoning') {
        include(activity.timing?.started_at ?? activity.timestamp);
      } else if (activity.type === 'tool_call') {
        include(activity.timestamp ?? toolStartedTimestamp(activity));
      }
    }
    // A long Run's viewport parts share the full tools collection. Only
    // the part containing a live row needs that row's clock.
    const tools = assistantRun.runItems
      ? assistantRun.items
      : (assistantRun.tools ?? assistantRun.items ?? []);
    for (const tool of tools) {
      if (tool?.type !== 'tool_call') {
        continue;
      }
      if (assistantRun.status === 'running' && isToolPreparing(tool)) {
        include(tool.timestamp);
      }
      if (isSubAgentSpawnTool(tool)) {
        if (subAgentDotStatus(tool, subAgentStatuses) === 'running') {
          include(subAgentRunStartedAt(tool, subAgentStatuses));
        }
      } else {
        const commandRowState = backgroundCommandRowState(
          tool,
          backgroundCommandStatuses,
          commandStatuses,
        );
        if (commandRowState) {
          // Processes left running show no ticking time.
          if (
            commandRowState.dotStatus === 'running' &&
            !commandRowState.stillRunning
          ) {
            include(toolStartedTimestamp(tool));
          }
        } else if (toolStatus(tool) === 'running' && !isToolPreparing(tool)) {
          include(toolStartedTimestamp(tool));
        }
      }
    }
  }
  return latest;
};

// Single source of truth for whether a tool/sub-agent row should render a
// per-row cancel control. The row shape is intentionally narrow so the rule
// stays testable and easy to extend (e.g. when other tools gain a cancel).
export const isRowCancellable = (row) => {
  if (!isPlainObject(row)) {
    return false;
  }
  if (row.kind === 'tool_call') {
    // A streaming row only previews a tool call the model is still writing;
    // there is no dispatched call to cancel yet.
    return (
      row.toolName === 'bash' &&
      row.toolStatus === 'running' &&
      row.streaming !== true
    );
  }
  if (row.kind === 'sub_agent') {
    return row.dotStatus === 'running';
  }
  return false;
};

// A Sub-Agent's task stays running while background commands it or its own
// Sub-Agents started still run after its Run (`subAgentCommands`, from
// `runningSubAgentCommands`); `workRunning` marks that only those run, and
// `runDotStatus` is the state of its Run alone.
export const backgroundTasks = (
  timelineItems,
  subAgentStatuses = {},
  backgroundCommandStatuses = {},
  commandStatuses = {},
  subAgentCommands = {},
  subAgentTree = [],
  sessionWork = null,
) => {
  // The live Run and History can overlap. Keep the latest Tool per public
  // id and use the same key when work arrives before its Tool.
  const byId = new Map();
  let order = 0;
  function addCommand(rowState, tool = null, runId = null) {
    const id = `command:${rowState.commandId}`;
    byId.set(id, {
      id,
      kind: 'command',
      tool,
      dotStatus: rowState.dotStatus,
      label: rowState.description || rowState.command,
      description: rowState.description,
      command: rowState.command,
      fullCommand: rowState.fullCommand,
      runId,
      commandId: rowState.commandId,
      rowState,
      target: null,
      order: order++,
    });
  }
  for (const [itemIndex, item] of (timelineItems ?? []).entries()) {
    if (item?.type !== 'assistant_run') {
      continue;
    }
    for (const [childIndex, child] of visibleRunChildren(item).entries()) {
      if (child?.type !== 'tool_call') {
        continue;
      }
      // A refused `run` started no Sub-Agent; only started ones are work.
      if (isSubAgentSpawnTool(child) && subAgentNavigationTarget(child)) {
        const runDotStatus = subAgentDotStatus(child, subAgentStatuses);
        const subAgentId = trimmedString(subAgentResultData(child).id);
        const runningCommands =
          (subAgentId && subAgentCommands?.[subAgentId]) || [];
        const workRunning =
          runDotStatus !== 'running' && runningCommands.length > 0;
        const id = subAgentId
          ? `subagent:${subAgentId}`
          : `${item.id ?? itemIndex}:${child.id ?? child.toolCallId ?? childIndex}`;
        byId.set(id, {
          subAgentId,
          id,
          kind: 'subagent',
          tool: child,
          dotStatus: workRunning ? 'running' : runDotStatus,
          runDotStatus,
          workRunning,
          runningCommands,
          label: subAgentAgentId(child),
          agentId: subAgentAgentId(child),
          description: subAgentDescription(child),
          target: subAgentNavigationTarget(child),
          lastToolName:
            runDotStatus === 'running'
              ? subAgentLastToolName(child, subAgentStatuses)
              : '',
          order,
        });
        order += 1;
        continue;
      }
      const commandRowState = backgroundCommandRowState(
        child,
        backgroundCommandStatuses,
        commandStatuses,
      );
      if (commandRowState) addCommand(commandRowState, child, item.runId);
    }
  }

  // A program can start work outside the loaded window of Run children.
  // The Session work snapshot also feeds the closed panel's indicator.
  for (const command of sessionWork?.commands ?? []) {
    if (byId.has(`command:${command.id}`)) continue;
    const row = commandWithoutTool(
      command,
      backgroundCommandStatuses,
      commandStatuses,
    );
    if (row) addCommand(row);
  }
  // The durable tree supplies every direct child, including those whose
  // spawn call is outside both History windows. A known child follows its
  // current Session, including later Runs; new live calls appear before the
  // tree refreshes. The original Tool remains available as provenance only.
  const tree = sessionWork?.subAgents?.length
    ? [...sessionWork.subAgents, ...(subAgentTree ?? [])]
    : (subAgentTree ?? []);
  for (const entry of tree) {
    if (entry?.parent_id || !entry?.id || !entry.agent_id || !entry.session_id)
      continue;
    const id = `subagent:${entry.id}`;
    const existing = byId.get(id);
    const state = subAgentSessionPresentation(entry, subAgentStatuses);
    const runningCommands = subAgentCommands?.[entry.id] ?? [];
    const workRunning =
      state.dotStatus !== 'running' && runningCommands.length > 0;
    byId.set(id, {
      id,
      kind: 'subagent',
      subAgentId: entry.id,
      sessionEntry: entry,
      tool: existing?.tool ?? null,
      target: { agentId: entry.agent_id, sessionId: entry.session_id },
      agentId: entry.agent_id,
      label: entry.agent_id,
      description: entry.title || '',
      startedAt: toolStartedTimestamp(existing?.tool) || state.startedAt,
      dotStatus: workRunning ? 'running' : state.dotStatus,
      runDotStatus: state.dotStatus,
      workRunning,
      runningCommands,
      runStartedAt: state.startedAt,
      durationMs: state.durationMs,
      order: existing?.order ?? order++,
    });
  }
  return [...byId.values()]
    .sort((left, right) => {
      const activeDifference =
        Number(right.dotStatus === 'running') -
        Number(left.dotStatus === 'running');
      return activeDifference || right.order - left.order;
    })
    .map(({ order: _order, ...task }) => task);
};

// Only rendered running rows follow the clock. A tick must not rebuild
// the complete task list, parse old Tools or sort finished work.
export function backgroundTaskTimeLabel(task, statuses, nowMs) {
  if (task.kind === 'command') {
    return backgroundCommandToolStatusLabel(task.tool, task.rowState, nowMs);
  }
  if (task.workRunning) return t('chat.subAgentCommandsRunning');
  return task.sessionEntry
    ? subAgentRuntimeLabel(
        task.dotStatus,
        task.runStartedAt,
        task.durationMs,
        nowMs,
      )
    : subAgentToolStatusLabel(task.tool, task.runDotStatus, statuses, nowMs);
}

// The Session-info panel lists all background work in two sections: what still
// runs, then what finished. Sub-Agents, commands and Reflections mix within
// each, newest start first; entries without a known start sink to the end in
// their incoming order.
export const activitySections = (tasks = [], reflectionRows = []) => {
  const entries = [
    ...(tasks ?? []).map((task) => ({
      key: task.id,
      kind: task.kind,
      task,
      running: task.dotStatus === 'running',
      startedMs: timestampToMs(
        task.startedAt || toolStartedTimestamp(task.tool),
      ),
    })),
    ...(reflectionRows ?? []).map((row) => ({
      key: `reflection:${row.runId}`,
      kind: 'reflection',
      row,
      running: row.status === 'running',
      startedMs: timestampToMs(row.startedAt),
    })),
  ].sort(
    (left, right) =>
      (right.startedMs ?? -Infinity) - (left.startedMs ?? -Infinity) || 0,
  );
  return {
    running: entries.filter((entry) => entry.running),
    finished: entries.filter((entry) => !entry.running),
  };
};

// A Sub-Agent row appears once it names its Sub-Agent's Session (the live
// start event or the result), or once the call ended without one.
function shouldRenderToolCall(tool) {
  if (isSubAgentTargetTool(tool)) {
    return Boolean(
      subAgentNavigationTarget(tool) ||
      tool.finished ||
      ['failed', 'cancelled', 'interrupted'].includes(toolStatus(tool)),
    );
  }
  return Boolean(
    tool.started || tool.finished || tool.output || tool.streaming,
  );
}
