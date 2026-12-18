import {
  formatDurationMs,
  timestampToMs,
  elapsedSinceTimestamp,
  executionDetailRows,
  formatTime,
} from './time.js';
import { t } from '$lib/i18n.js';
import { isPlainObject } from '$lib/values.js';
import { hasReasoningText } from '$lib/markdown/reasoning.js';
import {
  toolNameForRunTool,
  shellCommandPresentation,
  toolStatus,
  isToolPreparing,
  toolStartedTimestamp,
  executionStateTitle,
} from './toolFacts.js';
import { trimmedString, parseJsonValue, truncateToolLabel } from './values.js';
import { toolStatusDetails, toolStatusLabel } from './toolRows.js';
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
} from './subagents.js';

const MAX_BACKGROUND_COMMAND_LABEL_LENGTH = 96;

function isVisibleRunChild(child) {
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

// Runs of one work span (the Session's whole piece of work: a Run, the
// Runs that background results woke, and the waiting between them) show as
// one piece of work: one footer, on the span's last Run, and one header for
// each stretch of the span's Runs that follow each other directly in the
// timeline. A Run records its span start as `timing.work_started_at`; the
// latest Run of a Session that is still working or waiting takes it from
// Session activity (`workStartedAt`). An earlier Run belongs to a later Run's
// span when that span had begun before the earlier Run ended. Returns, by Run
// item id, `{ footerRuns, headerRuns }`: the Runs whose footer the Run shows
// (the whole span for its last Run, else empty), and the Runs whose header
// it shows (itself and the span's Runs right after it, else empty when a Run
// of its span directly precedes it, whose header covers it).
export const runSpanGroups = (timelineItems, { workStartedAt = null } = {}) => {
  const items = timelineItems ?? [];
  const runs = items.filter((item) => item?.type === 'assistant_run');
  const spanOf = new Map();
  const footers = new Map();
  let group = [];
  let spanStartMs = null;
  const flush = () => {
    group.reverse();
    group.forEach((run, index) => {
      spanOf.set(run.id, group);
      footers.set(run.id, index === group.length - 1 ? group : []);
    });
    group = [];
  };
  for (let index = runs.length - 1; index >= 0; index -= 1) {
    const run = runs[index];
    const endMs = timestampToMs(run.endTimestamp);
    if (
      group.length > 0 &&
      !(spanStartMs !== null && endMs !== null && spanStartMs <= endMs)
    ) {
      flush();
    }
    if (group.length === 0) {
      spanStartMs = timestampToMs(
        run.timing?.work_started_at ??
          (index === runs.length - 1 ? workStartedAt : null),
      );
    }
    group.push(run);
  }
  flush();

  const groups = new Map();
  let headerRuns = null;
  let previous = null;
  for (const item of items) {
    if (item?.type !== 'assistant_run') {
      previous = item;
      continue;
    }
    const continues =
      previous?.type === 'assistant_run' &&
      spanOf.get(previous.id) === spanOf.get(item.id);
    if (continues) {
      headerRuns.push(item);
    } else {
      headerRuns = [item];
    }
    groups.set(item.id, {
      footerRuns: footers.get(item.id),
      headerRuns: continues ? [] : headerRuns,
    });
    previous = item;
  }
  return groups;
};

// Streaming normally replaces just the final Run. Its content and counts
// change the footer and header Runs; only its span start can change which
// Runs share them. Keep all other entries in that case.
export function createRunSpanLookup() {
  let previousItems = [];
  let previousStart;
  let groups = new Map();
  return (items, workStartedAt) => {
    const tail = items.at(-1);
    const previous = previousItems.at(-1);
    if (
      tail?.type === 'assistant_run' &&
      previous?.type === 'assistant_run' &&
      tail.id === previous.id &&
      tail.timing?.work_started_at === previous.timing?.work_started_at &&
      workStartedAt === previousStart &&
      items.length === previousItems.length &&
      items.every(
        (item, index) =>
          index === items.length - 1 || item === previousItems[index],
      )
    ) {
      const withTail = (runs) =>
        runs.at(-1)?.id === tail.id ? runs.with(-1, tail) : runs;
      const replaced = new Map();
      for (const [id, entry] of groups) {
        if (
          entry.footerRuns.at(-1)?.id === tail.id ||
          entry.headerRuns.at(-1)?.id === tail.id
        ) {
          replaced.set(id, {
            footerRuns: withTail(entry.footerRuns),
            headerRuns: withTail(entry.headerRuns),
          });
        }
      }
      return (id) => replaced.get(id) ?? groups.get(id);
    }
    groups = runSpanGroups(items, { workStartedAt });
    previousItems = items;
    previousStart = workStartedAt;
    return (id) => groups.get(id);
  };
}

// Footer line for an assistant run: status · duration · end
// time. The duration ticks live while the work is going on (driven by the
// shared nowMs clock); the end time appears once it reached a terminal
// state (completion, cancellation, failure) and uses the same clock-time
// formatting as the message header timestamp. This is the stable first line
// of run-level meta information; the message header shows only the start
// timestamp. File-change statistics are appended to this same line via
// `changeStatsParts`, while transient problem notices (provider liveness)
// render on a separate line below via `runFooterNotice` so they can never
// push the stable parts onto a wrap line. See `runFooter` for the options.
export const runFooterParts = (assistantRun, nowMs = Date.now(), options) => {
  const footer = runFooter(assistantRun, nowMs, options);
  const parts = [runStatusLabel(footer.status)];
  const duration = formatDurationMs(footer.durationMs);
  if (duration) {
    parts.push(duration);
  }
  const endTimeLabel = formatTime(footer.endTimestamp);
  if (endTimeLabel) {
    parts.push(endTimeLabel);
  }
  return parts;
};

// The counts cover the same Runs as the footer, including Tool calls
// outside the loaded child window. Only sum a metric all of those Runs report.
export const runFooterDetails = (assistantRun, nowMs = Date.now(), options) => {
  const footer = runFooter(assistantRun, nowMs, options);
  const rows = executionDetailRows({
    startedAt: footer.startTimestamp,
    finishedAt: footer.endTimestamp,
    durationMs: footer.durationMs,
    running: footer.live,
    nowMs,
  });
  if (footer.runs.length > 1) {
    rows.push({
      label: t('chat.details.runs'),
      value: String(footer.runs.length),
    });
  }
  for (const [field, label] of [
    ['iterationCount', t('chat.details.modelResponses')],
    ['toolCallCount', t('chat.details.toolCalls')],
  ]) {
    const counts = footer.runs.map((run) => run[field]);
    if (counts.every((count) => Number.isInteger(count) && count >= 0)) {
      rows.push({
        label,
        value: String(counts.reduce((sum, count) => sum + count, 0)),
      });
    }
  }
  // Read the settings actually recorded on responses. The Session's current
  // settings may be different, especially after an Automation's temporary
  // override or a fallback. Keep distinct Model/effort pairs in response order.
  const seenModels = new Set();
  for (const run of footer.runs) {
    for (const child of run.items ?? []) {
      if (child.type !== 'assistant_output') continue;
      for (const message of child.messages ?? []) {
        const model = trimmedString(message.model);
        if (!model) continue;
        const effort = message.thinking_effort;
        const hasEffort = typeof effort === 'string';
        const key = JSON.stringify([model, hasEffort ? effort : null]);
        if (seenModels.has(key)) continue;
        seenModels.add(key);
        rows.push({
          label: hasEffort
            ? t('chat.details.modelAndThinking')
            : t('chat.details.model'),
          value: hasEffort
            ? `${model} · ${effort || t('chat.details.providerDefault')}`
            : model,
        });
      }
    }
  }
  const partialSpan =
    footer.spanBeganEarlier &&
    options?.firstRunWithOlderHistory === footer.runs[0];
  return {
    title: runStatusLabel(footer.status),
    ...(partialSpan ? { text: t('chat.details.loadedRunsOnly') } : {}),
    rows,
  };
};

// SSE keepalive comments from gateways like OpenRouter arrive every few
// seconds even while Model deltas stream, so a heartbeat with a tiny idle
// value is normal streaming traffic, not a problem. The notice only appears
// once a full minute passes without Model output. Short reasoning pauses and
// the start of an ordinary request do not need a second status line.
const PROVIDER_IDLE_NOTICE_THRESHOLD_SECONDS = 60;

// One recorded approval request as `Tool (what it asked for)`.
const approvalRequestLabel = (request) => {
  const shown = (request?.requirements ?? [])
    .map((requirement) => requirement?.shown)
    .filter((value) => typeof value === 'string' && value);
  const tool = request?.tool_name || t('approvals.title');
  return shown.length ? `${tool} (${shown.join(', ')})` : tool;
};

// The accesses a Run refused without asking anybody, or ''.
const refusedApprovalsNotice = (refused) => {
  const accesses = Array.isArray(refused?.accesses) ? refused.accesses : [];
  if (!accesses.length) return '';
  const omitted = Number.isInteger(refused.omitted) ? refused.omitted : 0;
  const listed = accesses.map(approvalRequestLabel).join('; ');
  return t('approvals.refusedWithoutAsking', {
    accesses: omitted
      ? t('approvals.refusedMore', { accesses: listed, count: omitted })
      : listed,
  });
};

// Transient problem/liveness notice for an assistant run, rendered on its own
// line below the footer. Returns '' when there is nothing to report.
export const runFooterNotice = (assistantRun, nowMs = Date.now()) => {
  // A restart dropped the approval request this Run waited for.
  const unanswered = assistantRun.runSummaryMessage?.unanswered_approval;
  if (assistantRun.status === 'interrupted' && unanswered) {
    return t('approvals.unansweredAtRestart', {
      request: approvalRequestLabel(unanswered),
    });
  }
  const request = assistantRun.providerRequestStatus;
  if (assistantRun.status === 'running' && request) {
    const waitingMs = elapsedSinceTimestamp(request.timestamp, nowMs);
    if (
      request.state !== 'retrying' &&
      !request.error_kind &&
      (waitingMs === null ||
        waitingMs < PROVIDER_IDLE_NOTICE_THRESHOLD_SECONDS * 1000)
    ) {
      return '';
    }
    const providerRetry = request.source === 'provider';
    const retrySecondsLeft =
      providerRetry &&
      waitingMs !== null &&
      Number.isFinite(request.delay_seconds)
        ? Math.ceil(request.delay_seconds - waitingMs / 1000)
        : 0;
    const reason =
      request.error_kind === 'timeout'
        ? t('chat.requestTimeout')
        : request.error_kind === 'rate_limit'
          ? t('chat.requestRateLimit')
          : request.error_kind === 'network_error'
            ? t('chat.requestNetwork')
            : providerRetry && request.error_kind === 'provider_overloaded'
              ? t('chat.requestOverloaded')
              : request.error_kind
                ? t('chat.requestFailed')
                : '';
    let status = t('chat.requestWaiting');
    if (request.state === 'retrying') {
      if (retrySecondsLeft > 0) {
        status = t('chat.providerRequestRetriesIn', {
          seconds: retrySecondsLeft,
        });
      } else {
        status = providerRetry
          ? t('chat.providerRequestRetrying')
          : t('chat.requestRetrying');
      }
    }
    let attempt = '';
    if (
      Number.isInteger(request.attempt) &&
      Number.isInteger(request.max_attempts)
    ) {
      attempt = providerRetry
        ? t('chat.providerRequestRetryNumber', {
            attempt: request.attempt,
            total: request.max_attempts,
          })
        : t('chat.requestAttempt', {
            attempt: request.attempt,
            total: request.max_attempts,
          });
    }
    return [reason, status, attempt].filter(Boolean).join(' ');
  }
  const idleSeconds = assistantRun.providerHeartbeat?.idleSeconds;
  if (
    assistantRun.status === 'running' &&
    Number.isFinite(idleSeconds) &&
    idleSeconds >= PROVIDER_IDLE_NOTICE_THRESHOLD_SECONDS
  ) {
    return t('chat.providerWorking', { seconds: Math.round(idleSeconds) });
  }
  // Information only: the Session chose to refuse instead of asking.
  return refusedApprovalsNotice(
    assistantRun.runSummaryMessage?.refused_approvals,
  );
};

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
  nowMs = Date.now(),
  subAgentTree = [],
) => {
  const tasks = [];
  let order = 0;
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
        tasks.push({
          subAgentId,
          id: subAgentId
            ? `subagent:${subAgentId}`
            : `${item.id ?? itemIndex}:${child.id ?? child.toolCallId ?? childIndex}`,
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
          timeLabel: workRunning
            ? t('chat.subAgentCommandsRunning')
            : subAgentToolStatusLabel(child, runDotStatus, subAgentStatuses),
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
      if (!commandRowState) {
        continue;
      }
      tasks.push({
        id: `command:${commandRowState.commandId}`,
        kind: 'command',
        tool: child,
        dotStatus: commandRowState.dotStatus,
        label: commandRowState.description || commandRowState.command,
        description: commandRowState.description,
        command: commandRowState.command,
        fullCommand: commandRowState.fullCommand,
        runId: item.runId,
        commandId: commandRowState.commandId,
        rowState: commandRowState,
        target: null,
        timeLabel: backgroundCommandToolStatusLabel(
          child,
          commandRowState,
          nowMs,
        ),
        order,
      });
      order += 1;
    }
  }

  // A retained live Run can overlap its persisted History until reconciliation
  // confirms the full Run. Both describe the same Sub-Agent or background
  // command; the panel must show it once, otherwise its keyed rows cannot mount
  // when opened. Prefer the latest occurrence, keeping its current Tool
  // projection and order.
  const byId = new Map(tasks.map((task) => [task.id, task]));
  // The durable tree supplies every direct child, including those whose
  // spawn call is outside both History windows. A known child follows its
  // current Session, including later Runs; new live calls appear before the
  // tree refreshes. The original Tool remains available as provenance only.
  for (const entry of subAgentTree ?? []) {
    if (entry?.parent_id || !entry?.id || !entry.agent_id || !entry.session_id)
      continue;
    const id = `subagent:${entry.id}`;
    const existing = byId.get(id);
    const state = subAgentSessionPresentation(entry, subAgentStatuses, nowMs);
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
      timeLabel: workRunning
        ? t('chat.subAgentCommandsRunning')
        : state.timeLabel,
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

// How far a background command got: still running, ended in an unknown way
// (`ended`, the WebUI's own state), or ended with a known status. A command
// never runs again once it ended, and processes it left running never start
// again, so of two reports of one command the further one is newer.
const COMMAND_PROGRESS = {
  running: 0,
  ended: 1,
  completed: 2,
  failed: 2,
  stopped: 2,
};
const COMMAND_ENDED_WITH_STATUS = 2;

// Dot status of a background command by its status.
const COMMAND_DOT_STATUSES = {
  running: 'running',
  ended: 'ended',
  completed: 'success',
  failed: 'failed',
  stopped: 'cancelled',
};
// A background command without a reported status has ended: the server
// reports every command it still runs or knows the end of, so one it no longer
// knows (an old command, or one vBot forgot after its end) never runs again.
// Only how it ended is unknown.
const COMMAND_DOT_ENDED = 'ended';
const COMMAND_STATE_ENDED = { status: 'ended', stillRunning: false };
const COMMAND_STATE_RUNNING = { status: 'running', stillRunning: false };

function commandState(value) {
  if (!isPlainObject(value)) {
    return null;
  }
  const status = trimmedString(value.status);
  if (!Object.hasOwn(COMMAND_PROGRESS, status)) {
    return null;
  }
  return {
    status,
    stillRunning:
      COMMAND_PROGRESS[status] === COMMAND_ENDED_WITH_STATUS &&
      value.stillRunning === true,
    ...(Array.isArray(value.processes)
      ? {
          processes: [
            ...new Set(value.processes.map(trimmedString).filter(Boolean)),
          ],
          processesObservedAt: Number.isFinite(value.processesObservedAt)
            ? value.processesObservedAt
            : 0,
        }
      : {}),
  };
}

// The newer of two reports of one background command's state
// (`{ status, stillRunning }`, where `stillRunning` marks processes it
// started that still run after its shell exited), or null when neither is
// one. Live events, the History's statuses and the replies of stop and
// output reads arrive in no common order; the state that got further wins.
export function laterCommandState(left, right) {
  const leftState = commandState(left);
  const rightState = commandState(right);
  if (!leftState || !rightState) {
    return leftState ?? rightState;
  }
  const progress =
    COMMAND_PROGRESS[leftState.status] - COMMAND_PROGRESS[rightState.status];
  if (progress !== 0) {
    return progress > 0 ? leftState : rightState;
  }
  const processState = !leftState.processes
    ? rightState
    : !rightState.processes
      ? leftState
      : leftState.processesObservedAt > rightState.processesObservedAt
        ? leftState
        : rightState;
  return {
    status: leftState.status,
    stillRunning: leftState.stillRunning && rightState.stillRunning,
    ...(processState.processes
      ? {
          processes: processState.processes,
          processesObservedAt: processState.processesObservedAt,
        }
      : {}),
  };
}

// The background commands a Session's Sub-Agents (at every depth) still run,
// by the id of the Session's own Sub-Agent above them, as `{ kind: 'command',
// id, label }`: those its last History read listed (`{ subAgentId,
// sessionId, commandId, label }`, all running or leaving processes running
// then) that no live state of their own Session (`commandStatuses`, by
// Session id) shows ended since.
export const runningSubAgentCommands = (entries, commandStatuses = {}) => {
  const bySubAgent = {};
  for (const entry of Array.isArray(entries) ? entries : []) {
    const state = laterCommandState(
      COMMAND_STATE_RUNNING,
      commandStatuses?.[entry?.sessionId]?.[entry?.commandId],
    );
    if (state.status === 'running' || state.stillRunning) {
      (bySubAgent[entry.subAgentId] ??= []).push({
        kind: 'command',
        id: entry.commandId,
        label: entry.label,
      });
    }
  }
  return bySubAgent;
};

// The end a `bash` result shows itself: a call that returned once its shell
// exited names a command only when processes it started still ran.
function callEndState(data) {
  if (data.status === 'stopped') {
    return { status: 'stopped', stillRunning: false };
  }
  if (data.status === 'exited') {
    return {
      status: data.exit_code === 0 ? 'completed' : 'failed',
      stillRunning: false,
    };
  }
  return null;
}

// A `bash` Tool row that names a background command represents that command,
// not only the call: a command that went on running in the background after
// the call returned, or one whose shell exited while processes it started
// still ran. The row state resolves the command id and the command's state
// from the live statuses (`command_status_changed` and the replies of stop
// and output reads) and the durable ones from History, whichever got further,
// so the row's status label follows the command. Processes still running
// keep `dotStatus` `running` for Activity and stop availability, while
// `outcomeDotStatus` preserves the timeline outcome; a handed-off command
// with no status has ended (`dotStatus` `ended`). Returns null for every
// other Tool row, and in a view that follows no command statuses (both maps
// null, such as the Swarm page's Activity): there the row stays a plain Tool
// row. Both maps hold `{ status, stillRunning, processes? }` by command id.
export const backgroundCommandRowState = (
  tool,
  backgroundCommandStatuses = {},
  commandStatuses = {},
) => {
  if (
    toolNameForRunTool(tool) !== 'bash' ||
    (!isPlainObject(backgroundCommandStatuses) &&
      !isPlainObject(commandStatuses))
  ) {
    return null;
  }
  const envelope = parseJsonValue(tool.result);
  const data = isPlainObject(envelope?.data) ? envelope.data : {};
  const commandId = trimmedString(data.command_id);
  const callEnd = callEndState(data);
  if (!commandId || (data.status !== 'running' && !callEnd)) {
    return null;
  }
  const known = laterCommandState(
    commandStatuses?.[commandId],
    backgroundCommandStatuses?.[commandId],
  );
  const state =
    known && COMMAND_PROGRESS[known.status] === COMMAND_ENDED_WITH_STATUS
      ? known
      : (callEnd ?? known ?? COMMAND_STATE_ENDED);
  const {
    command: fullCommand,
    description,
    needsRaw,
  } = shellCommandPresentation(tool);
  return {
    commandId,
    command: commandPreview(fullCommand),
    fullCommand,
    description: description.replace(/\s+/g, ' '),
    needsRaw,
    dotStatus: state.stillRunning
      ? 'running'
      : COMMAND_DOT_STATUSES[state.status],
    outcomeDotStatus: COMMAND_DOT_STATUSES[state.status],
    stillRunning: state.stillRunning,
    processes: state.stillRunning ? (state.processes ?? []) : [],
    callEnded: Boolean(callEnd),
  };
};

function commandPreview(command) {
  return (
    truncateToolLabel(
      command.replace(/\s+/g, ' '),
      MAX_BACKGROUND_COMMAND_LABEL_LENGTH,
    ) || t('chat.activity.commandFallback')
  );
}

// Tooltip details behind a background command row's status: the command's
// state in words, its start and runtime while it or processes it started
// run, the call's own timing once a call that ran to its end has nothing left
// running, and the command id.
export const backgroundCommandStatusDetails = (
  tool,
  rowState,
  nowMs = Date.now(),
) => {
  if (!isPlainObject(rowState)) {
    return null;
  }
  const running = rowState.dotStatus === 'running' && !rowState.stillRunning;
  const startedAt = toolStartedTimestamp(tool);
  const rows = running
    ? executionDetailRows({
        startedAt,
        durationMs: elapsedSinceTimestamp(startedAt, nowMs),
        running,
        nowMs,
      })
    : rowState.callEnded
      ? [...(toolStatusDetails(tool, nowMs).rows ?? [])]
      : [];
  rows.push({
    label: t('chat.details.commandId'),
    value: rowState.commandId,
    mono: true,
  });
  if (rowState.stillRunning && rowState.processes.length) {
    rows.push({
      label: t('chat.toolState.stillRunning'),
      value: rowState.processes.join(', '),
      mono: true,
    });
  }
  return {
    title: rowState.stillRunning
      ? executionStateTitle(rowState.outcomeDotStatus)
      : running
        ? t('chat.toolState.background')
        : executionStateTitle(rowState.dotStatus),
    text: rowState.stillRunning
      ? t('chat.toolState.stillRunningHint')
      : running
        ? t('chat.toolState.backgroundHint')
        : rowState.dotStatus === COMMAND_DOT_ENDED
          ? t('chat.toolState.endedHint')
          : '',
    rows,
  };
};

// Status label for a background command row. While the command runs the label
// ticks from the Tool call's own start timestamp (the command starts with the
// call, and this internal timing never reaches the Model); after the shell
// exited it combines the outcome with the count of remaining processes.
// A call that ran to its end shows its own label once nothing of it runs. A
// handed-off command that was stopped reads as cancelled and one that failed
// as failed; otherwise the label stays empty, since the command's runtime is
// unknown and the call's own duration would mislead.
export const backgroundCommandToolStatusLabel = (
  tool,
  rowState,
  nowMs = Date.now(),
) => {
  if (!isPlainObject(rowState)) {
    return '';
  }
  if (rowState.stillRunning) {
    const data = parseJsonValue(tool.result)?.data;
    const status = executionStateTitle(rowState.outcomeDotStatus);
    const outcome =
      data?.status === 'exited' && Number.isFinite(data.exit_code)
        ? t('chat.commandOutcomeWithCode', { status, code: data.exit_code })
        : status;
    const count = rowState.processes.length;
    const processes =
      count === 1
        ? t('chat.toolStillRunningOne')
        : count > 1
          ? t('chat.toolStillRunningCount', { count })
          : t('chat.toolStillRunning');
    return t('chat.commandWithProcesses', { outcome, processes });
  }
  if (rowState.dotStatus === 'running') {
    return formatDurationMs(
      elapsedSinceTimestamp(toolStartedTimestamp(tool), nowMs),
    );
  }
  if (rowState.callEnded) {
    // A shell that exited non-zero failed even though its call succeeded.
    const label = toolStatusLabel(tool, nowMs);
    return rowState.dotStatus === 'failed' && toolStatus(tool) !== 'failed'
      ? [t('chat.toolFailed'), label].filter(Boolean).join(' · ')
      : label;
  }
  if (rowState.dotStatus === 'cancelled') {
    return t('chat.toolCancelled');
  }
  if (rowState.dotStatus === 'failed') {
    return t('chat.toolFailed');
  }
  return '';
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

function runStatusLabel(status) {
  if (status === 'waiting') {
    return t('chat.runStatus.waiting');
  }
  if (status === 'failed') {
    return t('chat.runStatus.failed');
  }
  if (status === 'cancelled') {
    return t('chat.runStatus.cancelled');
  }
  if (status === 'interrupted') {
    return t('chat.runStatus.interrupted');
  }
  if (status === 'completed' || status === 'success') {
    return t('chat.runStatus.completed');
  }
  return t('chat.runStatus.working');
}

// What the footer of `assistantRun` says about the work it ends. `runs` are
// the Runs of its work span (`runSpanGroups`), ending with it; `waiting`
// and `workStartedAt` come from Session activity for the Session's latest
// Run. The status is `working` while the last Run runs, `waiting` while it
// completed but the Session waits for background work it started, else the
// last Run's own. The duration spans from the work's start to the last Run's
// end, ticking while working or waiting; a lone Run keeps its own recorded
// duration.
function runFooter(
  assistantRun,
  nowMs,
  { waiting = false, workStartedAt = null, runs = [assistantRun] } = {},
) {
  const last = runs.at(-1) ?? assistantRun;
  const first = runs[0] ?? assistantRun;
  const completed = last.status === 'completed' || last.status === 'success';
  const status =
    last.status === 'running'
      ? 'working'
      : waiting && completed
        ? 'waiting'
        : last.status;
  const live = status === 'working' || status === 'waiting';
  const firstStart = first.startTimestamp ?? first.timestamp;
  const firstStartMs = timestampToMs(firstStart);
  const spanStart = last.timing?.work_started_at ?? workStartedAt;
  const spanStartMs = timestampToMs(spanStart);
  // The span can begin before the first loaded Run, when older History is
  // not loaded yet.
  const spanBeganEarlier =
    spanStartMs !== null &&
    (firstStartMs === null || spanStartMs < firstStartMs);
  const startTimestamp = spanBeganEarlier ? spanStart : firstStart;
  const startMs = spanBeganEarlier ? spanStartMs : firstStartMs;
  const endMs = timestampToMs(last.endTimestamp);
  let durationMs;
  if (live) {
    durationMs = startMs === null ? null : Math.max(0, nowMs - startMs);
  } else if (
    (runs.length === 1 && !spanBeganEarlier) ||
    startMs === null ||
    endMs === null ||
    endMs < startMs
  ) {
    durationMs = runDurationMs(last, nowMs);
  } else {
    durationMs = endMs - startMs;
  }
  return {
    runs,
    status,
    live,
    startTimestamp,
    spanBeganEarlier,
    endTimestamp: live ? null : last.endTimestamp,
    durationMs,
  };
}

function runDurationMs(assistantRun, nowMs = Date.now()) {
  if (
    Number.isFinite(assistantRun.durationMs) &&
    assistantRun.durationMs >= 0
  ) {
    return assistantRun.durationMs;
  }
  const start = timestampToMs(
    assistantRun.startTimestamp ?? assistantRun.timestamp,
  );
  const end = timestampToMs(assistantRun.endTimestamp);
  if (start === null) {
    return null;
  }
  if (assistantRun.status === 'running') {
    return Math.max(0, nowMs - start);
  }
  if (end === null || end < start) {
    return null;
  }
  return end - start;
}
