import { trimmedString, parseJsonValue } from './values.js';
import { activeLocaleTag, formatFileSize, t } from '$lib/i18n.js';
import { formatMoment } from '$lib/timeText.js';
import { isPlainObject } from '$lib/values.js';
import { hasReasoningText } from '$lib/markdown/reasoning.js';
import { toolNameForRunTool } from './toolFacts.js';
import {
  dateKeyInApplicationZone,
  dateTimePrefs,
} from '$lib/dateTimePrefs.svelte.js';
import {
  dateKeyForTimestamp,
  timestampToMs,
  formatDurationMs,
} from './time.js';
import { attachmentUrl, isSpeechPlaybackUrl } from '$lib/mediaUrls.js';
import { toolDisplayRecordsError } from '$lib/chatToolDetails.js';
import { isPermissionDeniedResult } from '$lib/permissionRules.js';
import { isVisibleRunChild } from './activity.js';

export const isUserItem = (item) =>
  item.type === 'assistant_run'
    ? false
    : item.type === 'message'
      ? item.message.role === 'user'
      : item.event.type === 'user_message_persisted';

export const isAssistantItem = (item) =>
  item.type === 'assistant_run'
    ? true
    : item.type === 'message'
      ? item.message.role === 'assistant'
      : [
          'assistant_output',
          'reasoning',
          'tool_call_started',
          'tool_call_result',
        ].includes(item.event.type);

export const shouldRenderMessage = (message) =>
  hasUserContentBlocks(message) ||
  Boolean(textFromMessage(message)) ||
  hasReadableReasoning(message);

// Channel and Session messages carry a sender; the display name is data,
// not a translatable UI string.
const senderDisplayName = (message) =>
  trimmedString(message?.sender?.display_name);

// The prompt of a Run an Automation started, named while the Automation exists.
const automationLabel = ({ kind, name }) => {
  const named = trimmedString(name);
  if (kind === 'schedule') {
    return named
      ? t('chat.role.scheduleNamed', { name: named })
      : t('chat.role.schedule');
  }
  if (kind === 'task_input') {
    return named
      ? t('chat.role.taskInputNamed', { name: named })
      : t('chat.role.taskInput');
  }
  return '';
};

// A User-role message identifies an Automation prompt, another Session or a
// Channel sender and whether Live voice passed it on; the user's own typed
// message needs no label.
const userLabel = (message) => {
  const automation = message?.automation
    ? automationLabel(message.automation)
    : '';
  if (automation) return automation.toUpperCase();
  const sender = senderDisplayName(message);
  if (message?.sender?.kind === 'session') {
    return (
      sender
        ? t('chat.role.sessionSender', { name: sender })
        : t('chat.role.session')
    ).toUpperCase();
  }
  if (message?.input_origin === 'live_voice') {
    return t('chat.role.userViaLive', {
      name: sender || t('chat.role.user'),
    }).toUpperCase();
  }
  return sender.toUpperCase();
};

export const labelForMessage = (message) => {
  if (message.role === 'user') {
    return userLabel(message);
  }
  if (message.role === 'assistant') {
    return t('chat.role.assistant').toUpperCase();
  }
  if (message.role === 'system') {
    return t('chat.role.system').toUpperCase();
  }
  if (message.role === 'tool') {
    return t('chat.event.toolResult').toUpperCase();
  }
  if (message.role === 'error') {
    return t('chat.role.error').toUpperCase();
  }
  return t('common.unknown').toUpperCase();
};

export const labelForEvent = (event) => {
  if (event.type === 'reasoning') {
    return t('chat.event.thinking').toUpperCase();
  }
  if (event.type === 'tool_call_started') {
    return t('chat.event.toolStarted').toUpperCase();
  }
  if (event.type === 'tool_call_result') {
    return t('chat.event.toolResult').toUpperCase();
  }
  if (event.type === 'assistant_output') {
    return t('chat.role.assistant').toUpperCase();
  }
  if (event.type === 'run_completed') {
    return t('chat.event.completed');
  }
  if (event.type === 'run_failed') {
    return t('chat.event.failed');
  }
  if (event.type === 'run_cancelled') {
    return t('chat.event.cancelled');
  }
  if (event.type === 'run_interrupted') {
    return t('chat.event.interrupted');
  }
  if (event.type === 'user_message_persisted') {
    return userLabel(messageFromEvent(event));
  }
  return t('common.unknown').toUpperCase();
};

export const textFromMessage = (message) =>
  typeof message.content === 'string' ? message.content : '';

// Provider errors are persisted as "<prefix>: <status> <json-body>" with the
// human-readable message buried inside the JSON (usually `error.message`,
// sometimes top-level `message`). Splits such a text into a readable summary
// and the pretty-printed raw body for a collapsible details block. Texts
// without a parseable embedded JSON object stay summary-only. In-band errors
// are persisted as "<message>: <json-body>"; a prefix the summary message
// already starts with is shown only once.
export const errorMessagePresentation = (text, kind) => {
  switch (kind) {
    case 'claude_agent_login_required':
      return { summary: t('chat.claudeCodeLoginRequired'), details: '' };
    case 'claude_agent_permission_denied':
      return { summary: t('chat.claudeCodePermissionDenied'), details: '' };
    case 'claude_agent_model_unavailable':
      return { summary: t('chat.claudeCodeModelUnavailable'), details: '' };
    case 'claude_agent_billing_error':
      return { summary: t('chat.claudeCodeBillingError'), details: '' };
    case 'claude_agent_account_on_hold':
      return { summary: t('chat.claudeCodeAccountOnHold'), details: '' };
  }
  const fullText = typeof text === 'string' ? text.trim() : '';
  const jsonStart = fullText.indexOf('{');
  if (jsonStart === -1) {
    return { summary: fullText, details: '' };
  }

  let parsedBody;
  try {
    parsedBody = JSON.parse(fullText.slice(jsonStart));
  } catch {
    return { summary: fullText, details: '' };
  }
  if (!isPlainObject(parsedBody)) {
    return { summary: fullText, details: '' };
  }

  const prefix = fullText.slice(0, jsonStart).trim();
  const lead = prefix.replace(/:$/, '').trimEnd();
  const errorBody = isPlainObject(parsedBody.error)
    ? parsedBody.error
    : parsedBody;
  const metadata = isPlainObject(errorBody.metadata) ? errorBody.metadata : {};
  const summaryMessage = embeddedSummaryMessage(
    embeddedErrorMessage(parsedBody),
    metadata,
  );
  let summary = lead || fullText;
  if (summaryMessage) {
    summary =
      lead && summaryMessage.startsWith(lead)
        ? summaryMessage
        : [prefix, summaryMessage].filter(Boolean).join(' ');
  }

  return { summary, details: JSON.stringify(parsedBody, null, 2) };
};

// The router's upstream detail (OpenRouter's `metadata.raw` names the real
// cause — which upstream model failed and why) replaces the often-generic
// router message ("Provider returned error") in the directly visible summary,
// so rate limits and upstream outages are readable without expanding details.
// Long remedy hints stay details-only; the upstream provider name is appended.
function embeddedSummaryMessage(providerMessage, metadata) {
  const upstreamDetail =
    typeof metadata.raw === 'string' && metadata.raw.trim()
      ? metadata.raw.trim()
      : '';
  const providerName =
    typeof metadata.provider_name === 'string' && metadata.provider_name.trim()
      ? metadata.provider_name.trim()
      : '';
  if (!upstreamDetail && !providerName) {
    return providerMessage;
  }
  const base = upstreamDetail || providerMessage;
  if (!providerName || base.includes(providerName)) {
    return base;
  }
  return `${base} ${t('chat.errorViaProvider', { name: providerName })}`;
}

function embeddedErrorMessage(value) {
  if (!isPlainObject(value)) {
    return '';
  }
  const nested = embeddedErrorMessage(value.error);
  if (nested) {
    return nested;
  }
  if (typeof value.message === 'string' && value.message.trim()) {
    return value.message.trim();
  }
  return '';
}

export const userContentBlocks = (message) => {
  if (!Array.isArray(message?.content)) {
    return [];
  }
  return message.content.filter((block) => isRenderableUserContentBlock(block));
};

export const hasUserContentBlocks = (message) =>
  message?.role === 'user' && userContentBlocks(message).length > 0;

export const isTextContentBlock = (block) =>
  isPlainObject(block) &&
  block.type === 'text' &&
  typeof block.text === 'string' &&
  block.text.trim() !== '';

export const isMediaContentBlock = (block) =>
  isPlainObject(block) &&
  block.type === 'media' &&
  trimmedString(block.attachment_id) !== '';

export const isImageMediaContentBlock = (block) =>
  isMediaContentBlock(block) &&
  trimmedString(block.media_type).startsWith('image/');

export const isAudioMediaContentBlock = (block) =>
  isMediaContentBlock(block) &&
  trimmedString(block.media_type).startsWith('audio/');

// What a voice message said: speech-to-text stores it with the message.
export const audioTranscription = (block) =>
  trimmedString(block?.transcription);

export const isFileContentBlock = (block) =>
  isPlainObject(block) &&
  block.type === 'file' &&
  trimmedString(block.attachment_id) !== '';

export const isFileMentionContentBlock = (block) =>
  isPlainObject(block) &&
  block.type === 'file_mention' &&
  trimmedString(block.path) !== '';

// Status hint for a degraded mention snapshot; an inlined one needs none —
// the chip itself says the file rode along.
export const fileMentionStatusLabel = (block) => {
  if (block?.status === 'too_large') {
    return t('chat.fileMention.tooLarge');
  }
  if (block?.status === 'not_text') {
    return t('chat.fileMention.notText');
  }
  if (block?.status === 'unreadable') {
    return t('chat.fileMention.unreadable');
  }
  if (block?.status === 'missing') {
    return t('chat.fileMention.missing');
  }
  return '';
};

/**
 * Tooltip details of a mentioned file: its complete path and, when its text
 * went into the message, that it did and how large it was. A file that was
 * only referenced shows why beside its name.
 */
export const fileMentionDetails = (block) => {
  const rows = [
    {
      label: t('chat.fileMention.path'),
      value: trimmedString(block?.path),
      mono: true,
    },
  ];
  if (block?.status === 'inlined') {
    const size = formatFileSize(block.size_bytes);
    rows.push({
      label: t('chat.fileMention.content'),
      value: size
        ? t('chat.fileMention.inlinedSize', { size })
        : t('chat.fileMention.inlined'),
    });
  }
  return { title: t('chat.fileMention.label'), rows };
};

export const attachmentUrlForBlock = (block) =>
  attachmentUrlForId(block?.attachment_id);

export const attachmentFilename = (block) =>
  trimmedString(block?.filename) || t('chat.attachment.fileLabel');

export const imageReferenceLabel = (block) => {
  const reference = block?.image_reference;
  if (Number.isInteger(reference) && reference > 0) {
    return t('chat.attachment.imageReference', {
      number: reference,
    });
  }
  return attachmentFilename(block);
};

export const attachmentPreviewLabel = (block) =>
  trimmedString(block?.filename) || t('chat.attachment.preview');

export const hasReadableReasoning = (message) =>
  message?.role === 'assistant' &&
  hasReasoningText(message.reasoning, message.reasoning_summary);

export const messageFromEvent = (event) => event.payload?.message ?? null;

export const toolCallFromEvent = (event) => event.payload?.tool_call ?? null;

export const textFromEvent = (event) => {
  const message = messageFromEvent(event);
  if (event.type === 'reasoning') {
    return hasReadableReasoning(message) ? message.reasoning : '';
  }
  if (message) {
    return textFromMessage(message);
  }
  if (event.payload?.error) {
    return event.payload.error;
  }
  return event.payload?.status ?? '';
};

export const toolNameForEvent = (event) => {
  const toolCall = toolCallFromEvent(event);
  const message = messageFromEvent(event);
  return toolCall?.name ?? message?.name ?? t('common.unknown');
};

export const toolResultValueForEvent = (event) =>
  event.payload?.result ??
  event.payload?.error ??
  messageFromEvent(event)?.content;

// Live Run events carry the Tool result envelope as an object, while Session
// history carries the persisted Tool message content as its JSON text.
function speechArtifactFromEnvelope(rawResult) {
  const result = parseJsonValue(rawResult);
  if (!isPlainObject(result) || result.ok !== true) {
    return null;
  }
  const artifact =
    (Array.isArray(result.artifacts) &&
      result.artifacts.find(
        (item) => item?.kind === 'speech' && typeof item.url === 'string',
      )) ||
    result.data?.artifact;
  if (
    !isPlainObject(artifact) ||
    artifact.kind !== 'speech' ||
    typeof artifact.url !== 'string'
  ) {
    return null;
  }
  return artifact;
}

const speechResultForEvent = (event) =>
  event.payload?.result ?? messageFromEvent(event)?.content;

export const isTextToSpeechResult = (event) =>
  toolNameForEvent(event) === 'generate_speech' &&
  speechArtifactFromEnvelope(speechResultForEvent(event)) !== null;

export const speechArtifactFromResult = (event) =>
  speechArtifactFromEnvelope(speechResultForEvent(event));

export const isTextToSpeechTool = (tool) =>
  toolNameForRunTool(tool) === 'generate_speech' &&
  (speechArtifactFromEnvelope(tool.result) !== null ||
    isSpeechPlaybackUrl(tool.speechPlayback));

export const speechArtifactFromTool = (tool) =>
  speechArtifactFromEnvelope(tool.result);

export function timestampForItem(item) {
  if (item.type === 'message') {
    return item.message.timestamp;
  }
  if (item.type === 'assistant_run') {
    return item.timestamp ?? item.startTimestamp ?? item.endTimestamp;
  }
  if (
    item.type === 'compaction_separator' ||
    item.type === 'takeover_separator' ||
    item.type === 'goal_event' ||
    item.type === 'subagent_message' ||
    item.type === 'widget_state'
  ) {
    return item.timestamp;
  }
  return item.event?.timestamp;
}

// Streaming replaces Run objects while their timestamp normally stays put.
// Reuse the date projection while timestamps, timezone and today's fallback
// day match. No date conversions or per-row allocations on a normal delta.
export function createTimelineDates() {
  let timestamps = [];
  let zone;
  let day = null;
  let dates = { keys: [], multiple: false };
  return (items) => {
    const today = day === null ? null : dateKeyForTimestamp(null);
    if (
      zone === dateTimePrefs.timeZone &&
      day === today &&
      items.length === timestamps.length &&
      items.every((item, index) => timestampForItem(item) === timestamps[index])
    )
      return dates;
    timestamps = items.map(timestampForItem);
    day = null;
    const keys = timestamps.map((stamp) => {
      const key = stamp && dateKeyInApplicationZone(stamp);
      if (key) return key;
      return (day ??= dateKeyForTimestamp(null));
    });
    dates = { keys, multiple: keys.some((key) => key !== keys[0]) };
    zone = dateTimePrefs.timeZone;
    return dates;
  };
}

// Transient command-output cards (/status, /help) interleaved with the
// timeline. A card renders after the timeline item it was anchored to at
// creation. When that anchor item is gone — a history reload replaces live
// Run ids with history ids — the card keeps its chronological position by
// creation time instead: after the last item whose timestamp predates the
// command. Cards created on an empty timeline stay at the top; cards with a
// lost anchor and no usable creation time fall back to the timeline end.
export function groupTransientCards(items, cards) {
  const groups = {
    leading: [],
    byItemId: new Map(),
    byItemIndex: new Map(),
    byRunPart: new Map(),
    trailing: [],
  };
  if (!cards?.length) return groups;
  // A settled Run may occupy several viewport rows. Cards requested after
  // it belong after its last part, also when more history has been loaded.
  const anchorIds = new Map();
  for (const [index, item] of (items ?? []).entries()) {
    anchorIds.set(item.id, index);
    if (item.sourceItemId) anchorIds.set(item.sourceItemId, index);
  }
  for (const card of cards ?? []) {
    // Compaction can be the Run's sole child and render on its own.
    const index =
      anchorIds.get(card?.anchorId) ?? anchorIds.get(card?.anchorChildId);
    if (index !== undefined) {
      let target = groups.byItemId;
      let anchorId = items[index].id;
      if (
        card.anchorChildId !== undefined &&
        items[index].type === 'assistant_run'
      ) {
        const [partId, childId] = runCardPosition(items, index, card);
        if (!groups.byRunPart.has(partId))
          groups.byRunPart.set(partId, new Map());
        target = groups.byRunPart.get(partId);
        anchorId = childId;
      }
      const anchored = target.get(anchorId) ?? [];
      anchored.push(card);
      target.set(anchorId, anchored);
      continue;
    }
    if (card?.anchorId == null) {
      groups.leading.push(card);
      continue;
    }
    const anchorIndex = transientCardAnchorIndex(items, card.createdAt);
    if (anchorIndex < 0) {
      groups.trailing.push(card);
      continue;
    }
    const anchored = groups.byItemIndex.get(anchorIndex) ?? [];
    anchored.push(card);
    groups.byItemIndex.set(anchorIndex, anchored);
  }
  return groups;
}

// Follow the child's stable id across viewport splits, paging and settlement.
// If a reload omitted the original row, use the nearest earlier visible
// step, or the start of the Run when it has no such step.
function runCardPosition(items, index, card) {
  let first = index;
  while (items[first - 1]?.sourceItemId === card.anchorId) first--;
  if (card.anchorChildId !== null) {
    for (let i = index; i >= first; i--) {
      const part = items[i];
      const child = part.items.findLast(
        (child) => child.id === card.anchorChildId,
      );
      if (child && isVisibleRunChild(child)) return [part.id, child.id];
    }
    for (let i = index; i >= first; i--) {
      const prior = items[i].items.findLast(
        (child) =>
          child.type === 'history_gap' ||
          (isVisibleRunChild(child) &&
            (timestampToMs(child.timestamp) ?? Infinity) <= card.createdAt),
      );
      if (prior) return [items[i].id, prior.id];
    }
  }
  return [items[first].id, null];
}

function transientCardAnchorIndex(items, createdAt) {
  const createdAtMs = timestampToMs(createdAt);
  if (createdAtMs === null) {
    return -1;
  }
  let anchorIndex = -1;
  for (const [index, item] of (items ?? []).entries()) {
    const itemMs = timestampToMs(timestampForItem(item));
    if (itemMs !== null && itemMs <= createdAtMs) {
      anchorIndex = index;
    }
  }
  return anchorIndex;
}

// Compose the label for an `agent_takeover` divider. The persisted message's
// `content` is a JSON string `{"from":"<address>","to":"<address>"}` where each
// address is a bare id (identity agent) or `agent@project` (team agent). The
// addresses are raw data, not translatable strings — only the surrounding
// phrase is localized, with the two addresses woven in. Falls back to a plain
// label when either address is missing so a malformed entry still renders.
export const takeoverSeparatorLabel = (message) => {
  const { from, to } = parseTakeoverContent(message?.content);
  if (from && to) {
    return t('chat.takenOver', { from, to });
  }
  return t('chat.takenOverGeneric');
};

// Goal changes and pause reasons whose row needs no facts. A change or reason
// missing here, such as one a newer server sends, reads as a plain row.
const GOAL_ROW_EVENTS = [
  'resumed',
  'reactivated',
  'blocked',
  'complete',
  'cleared',
];
const GOAL_ROW_PAUSE_REASONS = [
  'user',
  'agent',
  'stop',
  'run_failed',
  'limit',
  'restart',
  'takeover',
];

// Compose the status row of one Session goal change: a Run child or a History
// `goal_event` record, both carrying `event` and its optional facts.
export const goalEventLabel = (goal) => {
  const max = Number.isInteger(goal?.max_turns) ? goal.max_turns : null;
  switch (goal?.event) {
    case 'set':
      if (goal.objective && max) {
        return t('chat.goalRow.setWithLimit', {
          objective: goal.objective,
          max,
        });
      }
      return goal.objective
        ? t('chat.goalRow.set', { objective: goal.objective })
        : t('chat.goalRow.setGeneric');
    case 'turn':
      return Number.isInteger(goal.turn) && max
        ? t('chat.goalRow.turn', { turn: goal.turn, max })
        : t('chat.goalRow.turnGeneric');
    case 'paused':
      if (goal.reason === 'limit' && max) {
        return t('chat.goalRow.pausedAtLimit', { max });
      }
      return GOAL_ROW_PAUSE_REASONS.includes(goal.reason)
        ? t(`chat.goalRow.paused.${goal.reason}`)
        : t('chat.goalRow.paused');
    default:
      return GOAL_ROW_EVENTS.includes(goal?.event)
        ? t(`chat.goalRow.event.${goal.event}`)
        : t('chat.goalRow.updated');
  }
};

// Compact Context token display: 254224 -> "254k", 1500000 -> "1.5m". The
// separator line is about the Context, so the unit word is omitted.
const formatCompactTokens = (value) => {
  if (!Number.isFinite(value) || value < 0) {
    return null;
  }
  if (value < 1000) {
    return String(value);
  }
  if (value < 1_000_000) {
    return `${Math.round(value / 1000)}k`;
  }
  return `${(value / 1_000_000).toFixed(1)}m`;
};

export const compactionSeparatorLabel = (item) => {
  if (item?.status === 'failed') {
    return t('chat.compactionFailed');
  }
  if (item?.status === 'running') {
    return t('chat.compactingCurrentConversation');
  }

  const usage = item?.message?.usage ?? {};
  const before =
    item?.contextTokensBefore ?? usage.context_tokens_before ?? null;
  const after = item?.contextTokensAfter ?? usage.context_tokens_after ?? null;
  const beforeLabel = formatCompactTokens(before);
  const afterLabel = formatCompactTokens(after);
  const durationLabel = formatDurationMs(item?.durationMs);
  if (durationLabel && beforeLabel && afterLabel) {
    return t('chat.compactedWithTimingTokens', {
      duration: durationLabel,
      before: beforeLabel,
      after: afterLabel,
    });
  }
  if (durationLabel) {
    return t('chat.compactedWithTiming', {
      duration: durationLabel,
    });
  }
  if (beforeLabel && afterLabel) {
    return t('chat.compactedWithTokens', {
      before: beforeLabel,
      after: afterLabel,
    });
  }
  return t('chat.compacted');
};

/**
 * Tooltip details of a completed Compaction: the exact Context sizes before
 * and after, the share it saved, and when it happened.
 */
export const compactionSeparatorDetails = (item, nowMs = Date.now()) => {
  if (item?.status === 'running' || item?.status === 'failed') {
    return null;
  }
  const usage = item?.message?.usage ?? {};
  const before =
    item?.contextTokensBefore ?? usage.context_tokens_before ?? null;
  const after = item?.contextTokensAfter ?? usage.context_tokens_after ?? null;
  const rows = [];
  if (Number.isFinite(before) && Number.isFinite(after) && before > 0) {
    const numbers = new Intl.NumberFormat(activeLocaleTag());
    rows.push(
      {
        label: t('chat.compaction.before'),
        value: t('chat.compaction.tokens', { count: numbers.format(before) }),
      },
      {
        label: t('chat.compaction.after'),
        value: t('chat.compaction.tokens', { count: numbers.format(after) }),
      },
      {
        label: t('chat.compaction.saved'),
        value: new Intl.NumberFormat(activeLocaleTag(), {
          style: 'percent',
        }).format(Math.max(0, before - after) / before),
      },
    );
  }
  const moment = formatMoment(timestampForItem(item), { nowMs });
  if (moment) {
    rows.push({ label: t('chat.compaction.when'), value: moment });
  }
  return rows.length > 0 ? { rows } : null;
};

export const compactionSummaryText = (item) =>
  typeof item?.message?.content === 'string' ? item.message.content : '';

function parseTakeoverContent(content) {
  const parsed = parseJsonValue(content);
  if (!isPlainObject(parsed)) {
    return { from: '', to: '' };
  }
  return {
    from: trimmedString(parsed.from),
    to: trimmedString(parsed.to),
  };
}

export const metaForEvent = (event) => {
  if (event.type === 'run_failed') {
    return t('chat.runStatus.failed');
  }
  if (event.type === 'run_cancelled') {
    return t('chat.runStatus.cancelled');
  }
  if (event.type === 'run_completed') {
    return t('chat.runStatus.completed');
  }
  if (event.type === 'run_interrupted') {
    return t('chat.runStatus.interrupted');
  }
  return '';
};

export const isToolEvent = (event) =>
  event.type === 'tool_call_started' || event.type === 'tool_call_result';

export const isTerminalEvent = (event) => event.type.startsWith('run_');

function isRenderableUserContentBlock(block) {
  return (
    isTextContentBlock(block) ||
    isMediaContentBlock(block) ||
    isFileContentBlock(block) ||
    isFileMentionContentBlock(block)
  );
}

function attachmentUrlForId(attachmentId) {
  const normalizedId = trimmedString(attachmentId);
  return normalizedId ? attachmentUrl(normalizedId) : '';
}

// Standalone Tool events have no Run row carrying the server's _tool_status.
export function toolResultStatus(event) {
  const result = parseJsonValue(
    event.payload?.result ?? messageFromEvent(event)?.content,
  );
  const name = toolNameForEvent(event);
  if (result?.error?.code === 'cancelled_by_user') return 'cancelled';
  if (isPermissionDeniedResult(result)) return 'refused';
  if (
    (name === 'bash' || name === 'code_mode' || name === 'execute_code') &&
    result?.ok === true &&
    result.data?.status === 'stopped'
  ) {
    return 'cancelled';
  }
  if (
    event.payload?.error ||
    result?.error ||
    result?.ok === false ||
    result?.success === false ||
    ['error', 'failed'].includes(result?.status) ||
    ((name === 'code_mode' || name === 'execute_code') &&
      ['failed', 'timed_out'].includes(result?.data?.status))
  ) {
    return 'failed';
  }
  const display =
    event.payload?.display ?? messageFromEvent(event)?.tool_display;
  return isPlainObject(result) && toolDisplayRecordsError(display)
    ? 'partial'
    : 'success';
}
