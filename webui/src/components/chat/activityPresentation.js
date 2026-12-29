import {
  subAgentSessionStatusDetails,
  subAgentStatusDetails,
} from '$lib/chatTimelinePresentation.js';
import { t } from '$lib/i18n.js';
import { formatMoment } from '$lib/timeText.js';

export const statusLabel = (status) => {
  if (status === 'running') {
    return t('chat.activity.status.running');
  }
  if (status === 'success' || status === 'completed') {
    return t('chat.activity.status.completed');
  }
  if (status === 'failed') {
    return t('chat.activity.status.failed');
  }
  if (status === 'cancelled') {
    return t('chat.activity.status.cancelled');
  }
  if (status === 'interrupted') {
    return t('chat.activity.status.interrupted');
  }
  if (status === 'ended') {
    return t('chat.activity.status.ended');
  }
  if (status === 'idle') {
    return t('chat.activity.status.idle');
  }
  return t('chat.activity.status.unknown');
};

// The panel's status icons key off the shared dot vocabulary; reflection
// rows arrive with run-status words, so they map onto the same symbols.
export const reflectionDotStatus = (status) =>
  status === 'running'
    ? 'running'
    : status === 'completed'
      ? 'success'
      : status;

export const reflectionScopeLabel = (row) => {
  if (row.scope === 'memory') {
    return t('chat.activity.reflectionScope.memory');
  }
  if (row.scope === 'skill') {
    return t('chat.activity.reflectionScope.skill');
  }
  return t('chat.activity.reflectionScope.combined');
};

export const reflectionStatusDetails = (row) => {
  const started = formatMoment(row?.startedAt, { seconds: true });
  return {
    title: statusLabel(row?.status),
    rows: started ? [{ label: t('chat.details.started'), value: started }] : [],
  };
};

export const reflectionRowLabel = (row) =>
  t('chat.activity.reflectionOpenAria', {
    scope: reflectionScopeLabel(row),
    status: statusLabel(row.status),
  });

export const taskLabel = (task) => {
  if (task.kind === 'command') {
    return t('chat.activity.commandTaskAria', {
      command: task.label,
      status: task.rowState?.stillRunning
        ? t('chat.activity.status.stillRunning')
        : statusLabel(task.dotStatus),
    });
  }
  return t('chat.activity.taskAria', {
    agent: task.agentId,
    status: task.workRunning
      ? t('chat.activity.status.commandsRunning')
      : statusLabel(task.dotStatus),
  });
};

// The Session info card follows the selected Run. A new Run can start
// before the next inspection, while background work outlives either Run.
export function subAgentRowDetails(task, statuses, work) {
  const commands = task.runningCommands ?? [];
  const commandIds = new Set(commands.map((command) => command.id));
  const remaining = [
    ...commands,
    ...(work?.running ?? []).filter(
      (entry) => entry.kind !== 'command' || !commandIds.has(entry.id),
    ),
  ];
  const details = task.sessionEntry
    ? subAgentSessionStatusDetails(
        task.sessionEntry,
        statuses,
        Date.now(),
        remaining,
      )
    : subAgentStatusDetails(
        task.tool,
        task.runDotStatus,
        statuses,
        Date.now(),
        remaining,
      );
  const rows = [
    { label: t('chat.details.agent'), value: work?.agentId || task.agentId },
  ];
  const key = `${task.agentId}::${task.target.sessionId}`;
  const selected =
    statuses[`sessionRun:${key}`] ??
    task.sessionEntry?.run_id ??
    task.sessionEntry?.last_run_id;
  if (work && work.runId === selected) {
    if (work.model) {
      rows.push({ label: t('chat.details.model'), value: work.model });
      if (typeof work.thinkingEffort === 'string') {
        rows.push({
          label: t('chat.details.thinkingEffort'),
          value: work.thinkingEffort || t('chat.details.providerDefault'),
        });
      }
    }
    if (work.repliesToUser) {
      rows.push({
        label: t('chat.details.replyTarget'),
        value: t('chat.role.user'),
      });
    }
  }
  const queued =
    (statuses[`session:${key}`] ?? task.sessionEntry?.status) === 'queued';
  return {
    title: task.workRunning
      ? t('chat.activity.status.commandsRunning')
      : queued
        ? t('chat.activity.status.queued')
        : details.title,
    text: task.description,
    rows: [...rows, ...details.rows],
    placement: 'left',
  };
}
