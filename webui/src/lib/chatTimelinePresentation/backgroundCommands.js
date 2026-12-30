import {
  formatDurationMs,
  elapsedSinceTimestamp,
  executionDetailRows,
} from './time.js';
import { t } from '$lib/i18n.js';
import { isPlainObject } from '$lib/values.js';
import {
  toolNameForRunTool,
  shellCommandPresentation,
  toolStatus,
  toolStartedTimestamp,
  executionStateTitle,
} from './toolFacts.js';
import { trimmedString, parseJsonValue, truncateToolLabel } from './values.js';
import { toolStatusDetails, toolStatusLabel } from './toolRows.js';

const MAX_BACKGROUND_COMMAND_LABEL_LENGTH = 96;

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
// id, label }`: those its last History or chat.work read listed (`{ subAgentId,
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
    callEnded: Boolean(callEnd),
    ...commandOutcome(state),
  };
};

// Without the Tool row chat.work supplies a short label, which can be a
// description or a truncated command. Never offer it as a command to copy.
export function commandWithoutTool(command, backgroundStatuses, liveStatuses) {
  const state = laterCommandState(
    liveStatuses?.[command.id] ?? command,
    backgroundStatuses?.[command.id],
  );
  if (!state || (state.status !== 'running' && !state.stillRunning))
    return null;
  return {
    commandId: command.id,
    description: command.label,
    command: '',
    fullCommand: '',
    needsRaw: false,
    callEnded: false,
    ...commandOutcome(state),
  };
}

function commandOutcome(state) {
  return {
    dotStatus: state.stillRunning
      ? 'running'
      : COMMAND_DOT_STATUSES[state.status],
    outcomeDotStatus: COMMAND_DOT_STATUSES[state.status],
    stillRunning: state.stillRunning,
    processes: state.stillRunning ? (state.processes ?? []) : [],
  };
}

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
    const data = parseJsonValue(tool?.result)?.data;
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
