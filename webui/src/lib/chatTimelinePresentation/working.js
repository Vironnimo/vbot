import { formatDurationMs, timestampToMs } from './time.js';
import { t } from '$lib/i18n.js';
import {
  toolDurationMs,
  toolNameForRunTool,
  toolStartedTimestamp,
} from './toolFacts.js';
import { reasoningDurationMs, visibleRunChildren } from './activity.js';
import { isShowWidgetTool } from './widgets.js';
import { isPortalTool } from './portals.js';
import { isSubAgentSpawnTool } from './subagents.js';

// Speech, widgets and Portal cards are output for the user, like an Agent
// message. Keep their rows outside Working from the start of the call so
// arriving media never moves or remounts a player inside a folded group.
const isWorkingChild = (child) =>
  child.type === 'reasoning' ||
  (child.type === 'tool_call' &&
    toolNameForRunTool(child) !== 'generate_speech' &&
    !isShowWidgetTool(child) &&
    !isPortalTool(child));

// The server puts a program's calls immediately after it. Match only this
// occurrence: a later step can reuse the same Provider call id. A child
// without its program (early arrival or older page) stays a standalone row.
function codeModeRows(children) {
  const rows = [];
  let program = null;
  for (const child of children) {
    if (
      program &&
      child.type === 'tool_call' &&
      !child.proxied &&
      child.parentToolCallId === program.child.toolCallId
    ) {
      program.calls.push(child);
      if (!isWorkingChild(child)) program.outputs.push(child);
      continue;
    }
    const row = {
      id: `child:${child.id}`,
      type: 'child',
      child,
      calls: [],
      outputs: [],
    };
    rows.push(row);
    program =
      child.type === 'tool_call' &&
      child.toolCallId &&
      ['code_mode', 'execute_code'].includes(toolNameForRunTool(child))
        ? row
        : null;
  }
  return rows;
}

// Keep a program producing speech, a widget or a Portal outside Working
// so its output stays visible even with both disclosures closed. A child
// awaiting its parent cannot represent a separate outer call. A proxy's
// direct target takes the place of its outer call.
const isWorkingRow = ({ child, outputs }) =>
  isWorkingChild(child) &&
  !outputs.length &&
  (!child.programmatic || child.proxied);

// Compact Work details fold each contiguous span of at least two Thinking or
// Tool rows into one Working line; Assistant output, speech, widgets, Portal cards,
// user messages and every other row stay in place, and a single Thinking or
// Tool row stays inline in normal Chat. An embedded compact presentation
// can also summarize a single row.
export function groupRunChildren(
  children,
  workingMode,
  summarizeSingleSteps = false,
  cards = null,
) {
  let rows = codeModeRows(children);
  if (cards) rows = withCommandReplies(rows, cards);
  if (workingMode !== 'compact') return rows;

  const groups = [];
  let span = [];
  const flush = () => {
    if (span.length === 1 && !summarizeSingleSteps) {
      groups.push(span[0]);
    } else if (span.length) {
      // Keep all activity for the clock, approvals and media. Only the
      // outer rows contribute to the Tool count and name breakdown.
      const members = span.flatMap(({ child, calls }) => [child, ...calls]);
      groups.push({
        id: `working:${span[0].child.id}`,
        type: 'working',
        rows: span,
        children: members,
        timing: workingGroupTiming(members),
      });
    }
    span = [];
  };
  for (const row of rows) {
    if (row.type === 'child' && isWorkingRow(row)) {
      span.push(row);
      continue;
    }
    flush();
    groups.push(row);
  }
  flush();
  return groups;
}

// Command replies break a Working span but never split a program from
// the calls displayed inside it. Keep them out of the server's children.
function withCommandReplies(rows, cards) {
  const result = [];
  function appendCards(id) {
    for (const card of cards.get(id) ?? [])
      result.push({ type: 'transient_card', id: card.id, card });
  }
  appendCards(null);
  for (const row of rows) {
    result.push(row);
    appendCards(row.child.id);
    for (const call of row.calls) appendCards(call.id);
  }
  return result;
}

// A viewport boundary must not split a program from its calls in either
// mode. Compact mode also keeps the entire Working span together.
export function workingSpanStarts(run, mode) {
  const visible = mode === 'compact' ? new Set(visibleRunChildren(run)) : null;
  const starts = new Map();
  // In normal mode only a program with nested calls can span rows.
  if (!visible && !run.items?.some((child) => child.parentToolCallId))
    return starts;
  let start = null;
  for (const row of codeModeRows(run.items ?? [])) {
    const { child, calls } = row;
    if (visible?.has(child) && !isWorkingRow(row)) {
      start = null;
    } else if (start) {
      starts.set(child.id, start);
    } else if (visible?.has(child)) {
      start = child;
    }
    for (const call of calls) starts.set(call.id, start ?? child);
  }
  return starts;
}

// What one Working line says about its rows. `rowStatus(child)` is the state
// the Tool row itself shows and `toolName(child)` its displayed name; `active`
// marks the group holding a running Run's latest activity and `thinking`
// that this activity is Thinking. A separate output can take the spinner
// while a Tool is still running, so the clock is independent of the label.
// `toolKinds` lists the Tools used, most used first, for the tooltip.
export function workingGroupSummary(
  group,
  { active = false, nowMs = active ? Date.now() : null, rowStatus, toolName },
) {
  const tools = group.rows
    .map(({ child }) => child)
    .filter((child) => child.type === 'tool_call');
  const activity = group.children.filter((child) => child.type === 'tool_call');
  const callsByName = new Map();
  for (const tool of tools) {
    const name = toolName(tool);
    callsByName.set(name, (callsByName.get(name) ?? 0) + 1);
  }
  // A stable sort keeps equally used Tools in the order they were first used.
  const kinds = [...callsByName]
    .map(([name, count]) => ({ name, count }))
    .sort((a, b) => b.count - a.count);
  const { start, end, durationOnly } = group.timing;
  const until = nowMs ?? end;
  const durationMs =
    start !== null && until !== null
      ? Math.max(0, until - start)
      : durationOnly;
  return {
    active,
    thinking: active && group.children.at(-1)?.type === 'reasoning',
    toolKinds: kinds,
    toolCount: tools.length,
    thoughtCount: group.rows.length - tools.length,
    // Sub-Agents the group started; messages to existing ones do not count.
    subAgentCount: activity.filter(isSubAgentSpawnTool).length,
    failedCount: tools.filter((tool) => rowStatus(tool) === 'failed').length,
    // Work still running in a finished group: Sub-Agents and background
    // commands that outlive the step that started them.
    runningCount: active
      ? 0
      : activity.filter((tool) => rowStatus(tool) === 'running').length,
    durationLabel: durationMs === null ? '' : formatDurationMs(durationMs),
  };
}

// The tooltip behind a Working line: the counts, Thinking included, and which
// Tools ran, which the line leaves out so it stays quieter than the Agent's
// text.
export function workingGroupDetails(summary) {
  return {
    rows: [
      {
        label: t('chat.details.toolCalls'),
        value: String(summary.toolCount),
      },
      {
        label: t('chat.working.tools'),
        value: summary.toolKinds
          .map(({ name, count }) => (count > 1 ? `${name} ${count}` : name))
          .join(', '),
      },
      {
        label: t('chat.working.thoughts'),
        value: String(summary.thoughtCount),
      },
      {
        label: t('chat.working.failed'),
        value: String(summary.failedCount),
      },
      {
        label: t('chat.working.stillRunning'),
        value: String(summary.runningCount),
      },
      { label: t('chat.working.duration'), value: summary.durationLabel },
    ].filter((row) => row.value && row.value !== '0'),
  };
}

// One continuous interval, including Model waits and argument streaming.
// Parallel Tools can finish out of order. Resolve the endpoints when the
// rows change, so the shared clock never has to parse them again on a tick.
function workingGroupTiming(children) {
  let start = null;
  let end = null;
  let pendingTool = false;
  let thoughts = null;
  let longestTool = null;
  for (const child of children) {
    const tool = child.type === 'tool_call';
    // Only the foreground call extends the interval. Its spawned work can
    // remain active after the call itself has returned.
    if (tool && (child.status === 'running' || child.status === 'preparing')) {
      pendingTool = true;
    }
    const timing = child.timing;
    const from = timestampToMs(
      timing?.preview_started_at ??
        timing?.started_at ??
        child.timestamp ??
        child.startedAt,
    );
    if (from !== null) start = Math.min(start ?? from, from);
    let to = timestampToMs(
      timing?.completed_at ?? child.finishedAt ?? child.endTimestamp,
    );
    if (to === null) {
      const duration = tool
        ? toolDurationMs(child)
        : reasoningDurationMs(child);
      if (duration === null) continue;
      const began = tool
        ? (timestampToMs(toolStartedTimestamp(child)) ?? from)
        : from;
      if (began !== null) {
        to = began + duration;
      } else {
        // Duration-only records cannot locate gaps or parallel calls.
        if (tool) longestTool = Math.max(longestTool ?? 0, duration);
        else thoughts = (thoughts ?? 0) + duration;
        continue;
      }
    }
    end = Math.max(end ?? to, to);
  }
  const durationOnly =
    thoughts === null && longestTool === null
      ? null
      : (thoughts ?? 0) + (longestTool ?? 0);
  return { start, end, durationOnly, pendingTool };
}
