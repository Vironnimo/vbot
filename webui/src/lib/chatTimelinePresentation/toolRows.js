import {
  toolCallFromEvent,
  toolNameForEvent,
  toolResultStatus,
} from './messages.js';
import {
  toolDisplayFromEvent,
  toolStatus,
  isToolPreparing,
  toolDurationMs,
  toolStartedTimestamp,
  toolArguments,
  toolNameForRunTool,
  toolDisplay,
  shellCommandPresentation,
  executionStateTitle,
} from './toolFacts.js';
import { t } from '$lib/i18n.js';
import {
  formatDurationMs,
  elapsedSinceTimestamp,
  executionDetailRows,
} from './time.js';
import { trimmedString } from './values.js';
import { isPlainObject } from '$lib/values.js';
import { subAgentToolLabel } from './subagents.js';

// Row summaries for started calls without a server display payload. `write`, `edit`,
// `glob` and `grep` are retired Tools that older Sessions still contain.
const TOOL_DISPLAY_ARGS = {
  read: ['path'],
  write: ['path'],
  edit: ['path'],
  bash: ['command'],
  glob: ['pattern'],
  grep: ['pattern', 'path'],
  subagent: ['action', 'id', 'agent_id', 'content'],
  web_fetch: ['url'],
  web_search: ['query'],
  cron: ['name', 'id', 'target', 'schedule'],
  channel_send: ['channel_id', 'message'],
  skill: ['name'],
};

const TOOL_NO_SUMMARY_NAMES = new Set(['status']);

const DEFAULT_TOOL_PRIMARY_MAX_CHARACTERS = 64;

const TOOL_PATH_SEGMENT_LIMIT = 3;

const SUBAGENT_TOOL_NAMES = new Set(['subagent']);

export const toolRowFromEvent = (event) => {
  const resultEvent = event?.type === 'tool_call_result' ? event : null;
  return {
    name: toolNameForEvent(event),
    toolCall: toolCallFromEvent(event),
    display: toolDisplayFromEvent(event),
    started: true,
    startedAt: resultEvent ? null : (event?.timestamp ?? null),
    finished: Boolean(resultEvent),
    finishedAt: resultEvent?.timestamp ?? null,
    result: resultEvent?.payload?.result,
    timing: resultEvent?.payload?.timing ?? null,
    status: resultEvent ? toolResultStatus(resultEvent) : 'running',
  };
};

export const toolStatusLabel = (tool, nowMs = Date.now()) => {
  if (toolStatus(tool) === 'cancelled') {
    const duration = formatDurationMs(toolDurationMs(tool));
    return [t('chat.toolCancelled'), duration].filter(Boolean).join(' · ');
  }
  if (toolStatus(tool) === 'interrupted') {
    return t('chat.toolInterrupted');
  }
  if (toolStatus(tool) === 'refused') {
    return t('chat.toolRefused');
  }
  if (toolStatus(tool) === 'running') {
    if (isToolPreparing(tool)) {
      return '';
    }
    return formatDurationMs(
      elapsedSinceTimestamp(toolStartedTimestamp(tool), nowMs),
    );
  }
  const duration = formatDurationMs(toolDurationMs(tool));
  if (toolStatus(tool) === 'partial') {
    return [t('chat.toolPartial'), duration].filter(Boolean).join(' · ');
  }
  if (toolStatus(tool) === 'failed') {
    return [t('chat.toolFailed'), duration].filter(Boolean).join(' · ');
  }
  return duration;
};

/**
 * Tooltip details behind a Tool row's status dot and time: the state in
 * words, when the call started and finished, and how long it ran.
 */
export const toolStatusDetails = (tool, nowMs = Date.now()) => {
  if (isToolPreparing(tool)) {
    return {
      title: t('chat.toolState.preparing'),
      text: t('chat.toolState.preparingHint'),
    };
  }
  const status = toolStatus(tool);
  const running = status === 'running';
  const startedAt = toolStartedTimestamp(tool);
  return {
    title: executionStateTitle(status),
    text:
      status === 'partial'
        ? t('chat.toolState.partialHint')
        : status === 'interrupted'
          ? t('chat.toolState.interruptedHint')
          : status === 'refused'
            ? t('chat.toolState.refusedHint')
            : '',
    rows: executionDetailRows({
      startedAt,
      finishedAt: tool?.timing?.completed_at ?? tool?.finishedAt ?? '',
      durationMs: running
        ? elapsedSinceTimestamp(startedAt, nowMs)
        : toolDurationMs(tool),
      running,
      nowMs,
    }),
  };
};

export const toolRowPresentation = (tool) => {
  const display = toolDisplay(tool);
  const shellCommand =
    toolNameForRunTool(tool) === 'bash' ? shellCommandPresentation(tool) : null;
  const structuredPrimary = Array.isArray(display?.primary)
    ? display.primary
        .map((part) => toolPrimaryPart(part, shellCommand))
        .filter(Boolean)
        .slice(0, 2)
    : [];
  const displaySummary = trimmedString(display?.summary);
  // A call the Model is still writing shows only the server's display of its
  // completed fields, so the row never switches from a guess to that display.
  const legacySummary =
    displaySummary ||
    (isToolPreparing(tool)
      ? ''
      : humanReadableToolLabel(toolNameForRunTool(tool), toolArguments(tool)));
  const primary =
    structuredPrimary.length > 0
      ? structuredPrimary
      : legacySummary
        ? [
            toolPrimaryPart({
              kind: 'text',
              value: legacySummary,
              full_value: legacySummary,
              truncate: 'end',
              tooltip: 'truncated',
              max_characters: DEFAULT_TOOL_PRIMARY_MAX_CHARACTERS,
            }),
          ].filter(Boolean)
        : [];
  const facts = Array.isArray(display?.facts)
    ? display.facts.map(toolFactPresentation).filter(Boolean)
    : [];
  return { primary, facts, secretsUsed: toolSecretsUsed(tool) };
};

// The Secrets a call's arguments used, from the display its result carries
// (`secrets_used`: `NAME.field (sink)`), as `{ reference, sink }` without
// repeats. The server keeps the ones an earlier display of the call named.
const SECRET_USE = /^(.+?) \(([a-z_]+)\)$/;

function toolSecretsUsed(tool) {
  const displays = [tool?.display, tool?.toolCall?.display];
  const labels = [];
  for (const display of displays) {
    if (!Array.isArray(display?.secrets_used)) continue;
    for (const label of display.secrets_used) {
      const text = trimmedString(label);
      if (text && !labels.includes(text)) labels.push(text);
    }
  }
  return labels.map((label) => {
    const match = SECRET_USE.exec(label);
    return match
      ? { reference: match[1], sink: match[2] }
      : { reference: label, sink: '' };
  });
}

// Value kinds shown in the mono face inside tooltips and cards; a quoted
// query is prose (a web search), an unquoted one a pattern.
const CODE_LIKE_VALUE_KINDS = new Set(['command', 'identifier', 'path', 'url']);

const COPY_LABELS = {
  command: () => [t('chat.copyCommand'), t('chat.commandCopied')],
  path: () => [t('chat.copyPath'), t('chat.pathCopied')],
  url: () => [t('chat.copyUrl'), t('chat.urlCopied')],
};

function isCodeLike(kind, quoted = false) {
  return CODE_LIKE_VALUE_KINDS.has(kind) || (kind === 'query' && !quoted);
}

/**
 * One primary argument of a Tool row. `reveal` (null when the value is never
 * revealed) describes the complete value shown on hover and focus: `value`,
 * an optional leading `title` (the description a Bash command stands for),
 * `mono` for code-like values, `whenTruncated` when it shows only while the
 * row clips the visible text, and `copy` labels when a card offers Copy.
 */
function toolPrimaryPart(part, shellCommand) {
  if (!isPlainObject(part)) {
    return null;
  }
  const fullText = trimmedString(part.full_value) || trimmedString(part.value);
  if (!fullText) {
    return null;
  }
  const kind = trimmedString(part.kind) || 'text';
  const truncate = ['start', 'end', 'middle', 'never'].includes(part.truncate)
    ? part.truncate
    : 'end';
  const maxCharacters =
    Number.isInteger(part.max_characters) && part.max_characters > 0
      ? part.max_characters
      : DEFAULT_TOOL_PRIMARY_MAX_CHARACTERS;
  const sourceValue =
    kind === 'path' ? compactToolPath(trimmedString(part.value)) : fullText;
  const text = truncateSemanticValue(sourceValue, truncate, maxCharacters);
  return {
    kind,
    text,
    truncate,
    reveal: toolPrimaryReveal(part, kind, text, fullText, shellCommand),
  };
}

function toolPrimaryReveal(part, kind, text, fullText, shellCommand) {
  const tooltipMode = ['always', 'none', 'truncated'].includes(part.tooltip)
    ? part.tooltip
    : 'truncated';
  const detail = trimmedString(part.detail);
  if (tooltipMode === 'none' && !detail) {
    return null;
  }
  const valueKind = detail ? trimmedString(part.detail_kind) || 'text' : kind;
  const command = valueKind === 'command' ? shellCommand : null;
  const copyLabels = COPY_LABELS[valueKind]?.() ?? [
    t('chat.copyToolValue'),
    t('chat.toolValueCopied'),
  ];
  return {
    title: detail ? fullText : '',
    value: command?.command || detail || fullText,
    ...(command?.needsRaw ? { needsRaw: true } : {}),
    mono: isCodeLike(valueKind, !detail && part.quote === true),
    whenTruncated: !detail && tooltipMode === 'truncated' && text === fullText,
    copy:
      part.copyable === true
        ? { label: copyLabels[0], copiedLabel: copyLabels[1] }
        : null,
  };
}

// Singular and plural label of each counted tool-fact unit.
const COUNT_FACT_LABELS = {
  directories: [
    (count) => t('chat.toolFact.directory', { count }),
    (count) => t('chat.toolFact.directories', { count }),
  ],
  edits: [
    (count) => t('chat.toolFact.edit', { count }),
    (count) => t('chat.toolFact.edits', { count }),
  ],
  failures: [
    (count) => t('chat.toolFact.failure', { count }),
    (count) => t('chat.toolFact.failures', { count }),
  ],
  files: [
    (count) => t('chat.toolFact.file', { count }),
    (count) => t('chat.toolFact.files', { count }),
  ],
  lines: [
    (count) => t('chat.toolFact.line', { count }),
    (count) => t('chat.toolFact.lineCount', { count }),
  ],
  matches: [
    (count) => t('chat.toolFact.match', { count }),
    (count) => t('chat.toolFact.matches', { count }),
  ],
  results: [
    (count) => t('chat.toolFact.result', { count }),
    (count) => t('chat.toolFact.results', { count }),
  ],
};

function toolFactPresentation(fact) {
  if (
    isPlainObject(fact) &&
    fact.kind === 'line_range' &&
    Number.isInteger(fact.start) &&
    fact.start >= 1 &&
    Number.isInteger(fact.end) &&
    fact.end >= fact.start
  ) {
    return {
      kind: 'line_range',
      text: t('chat.toolFact.lines', {
        start: fact.start,
        end: fact.end,
      }),
      variant: 'neutral',
    };
  }
  if (
    isPlainObject(fact) &&
    fact.kind === 'line_change' &&
    Number.isInteger(fact.value) &&
    fact.value >= 0 &&
    ['added', 'removed'].includes(fact.change)
  ) {
    return {
      kind: 'line_change',
      text: `${fact.change === 'added' ? '+' : '-'}${fact.value}`,
      variant: fact.change,
    };
  }
  if (
    !isPlainObject(fact) ||
    fact.kind !== 'count' ||
    !Number.isInteger(fact.value) ||
    fact.value < 0 ||
    !Object.hasOwn(COUNT_FACT_LABELS, fact.unit)
  ) {
    return null;
  }
  const count = `${fact.value}${fact.at_least === true ? '+' : ''}`;
  const singular = fact.value === 1 && fact.at_least !== true;
  const [singularLabel, pluralLabel] = COUNT_FACT_LABELS[fact.unit];
  const label = singular ? singularLabel(count) : pluralLabel(count);
  return { kind: 'count', text: label, variant: 'neutral' };
}

function compactToolPath(value) {
  const normalized = trimmedString(value).replaceAll('\\', '/');
  if (!normalized) {
    return '';
  }
  const segments = normalized.split('/').filter(Boolean);
  if (segments.length <= TOOL_PATH_SEGMENT_LIMIT) {
    return normalized;
  }
  return `…/${segments.slice(-TOOL_PATH_SEGMENT_LIMIT).join('/')}`;
}

function truncateSemanticValue(
  value,
  mode,
  maxCharacters = DEFAULT_TOOL_PRIMARY_MAX_CHARACTERS,
) {
  const text = typeof value === 'string' ? value : '';
  if (
    mode === 'never' ||
    !Number.isInteger(maxCharacters) ||
    maxCharacters < 1 ||
    text.length <= maxCharacters
  ) {
    return text;
  }
  if (maxCharacters === 1) {
    return '…';
  }
  if (mode === 'start') {
    return `…${text.slice(-(maxCharacters - 1))}`;
  }
  if (mode === 'middle') {
    const available = maxCharacters - 1;
    const prefixLength = Math.ceil(available / 2);
    const suffixLength = Math.floor(available / 2);
    return `${text.slice(0, prefixLength)}…${text.slice(-suffixLength)}`;
  }
  return `${text.slice(0, maxCharacters - 1)}…`;
}

function humanReadableToolLabel(toolName, argumentsValue) {
  let args = argumentsValue;
  if (typeof args === 'string') {
    try {
      args = JSON.parse(args);
    } catch {
      return args;
    }
  }

  if (!args || typeof args !== 'object' || Array.isArray(args)) {
    return typeof argumentsValue === 'string' ? argumentsValue.trim() : '';
  }

  if (TOOL_NO_SUMMARY_NAMES.has(toolName)) {
    return '';
  }

  if (toolName === 'search_files') {
    return searchFilesLabel(args);
  }

  if (toolName === 'glob') {
    return searchToolLabel(args, false) ?? '';
  }

  if (toolName === 'grep') {
    return searchToolLabel(args, true) ?? '';
  }

  if (SUBAGENT_TOOL_NAMES.has(toolName)) {
    return subAgentToolLabel(toolName, args) ?? '';
  }

  if (toolName === 'telegram') {
    const detail = ['text', 'caption', 'question', 'topic_name']
      .map((key) => trimmedString(args[key]))
      .find(Boolean);
    return [
      trimmedString(args.action),
      trimmedString(args.channel_id),
      Number.isSafeInteger(args.chat_id)
        ? String(args.chat_id)
        : trimmedString(args.chat_id),
      detail,
    ]
      .filter(Boolean)
      .join(' · ');
  }

  if (toolName === 'cron') {
    const action = trimmedString(args.action);
    if (action) {
      const detail = ['name', 'id', 'target', 'schedule']
        .map((key) => trimmedString(args[key]))
        .find(Boolean);
      return [action, detail].filter(Boolean).join(' · ');
    }
  }

  const displayArgs = TOOL_DISPLAY_ARGS[toolName];
  if (displayArgs) {
    for (const key of displayArgs) {
      const value = args[key];
      if (typeof value === 'string' && value.trim() !== '') {
        return value;
      }
    }
  }

  return '';
}

// Older Sessions can contain search_files calls saved without a display payload.
function searchFilesLabel(args) {
  const {
    pattern,
    query,
    patterns,
    path,
    paths,
    glob,
    include,
    output,
    output_mode,
    context,
    context_lines,
    args: flags,
    argv,
    options,
    limit,
    offset,
    action,
    ...extra
  } = args;
  const items = (value) =>
    (Array.isArray(value) ? value : [value]).filter(
      (item) => typeof item === 'string',
    );
  const terms = items(pattern ?? query ?? patterns);
  const term = terms[0] ?? '';
  const searchText =
    terms.length > 1
      ? '[' + terms.map((item) => JSON.stringify(item)).join(', ') + ']'
      : terms.length && (!term || term.trim() !== term)
        ? JSON.stringify(term)
        : term;
  const named = (key, value) => (value == null ? '' : key + '=' + value);
  const names = (value) =>
    items(value)
      .filter(Boolean)
      .map((item) => (item.trim() === item ? item : JSON.stringify(item)))
      .join(', ');
  const fields = [
    searchText,
    names(path ?? paths),
    names(glob ?? include),
    named('output', output ?? output_mode),
    named('context', context ?? context_lines),
    items(flags ?? argv ?? options)
      .map((flag) => (!flag || /\s/.test(flag) ? JSON.stringify(flag) : flag))
      .join(' '),
    named('limit', limit),
    named('offset', offset),
    ...Object.entries(extra).map(([key, value]) =>
      value === true && key.startsWith('-')
        ? key
        : named(key, typeof value === 'object' ? JSON.stringify(value) : value),
    ),
  ];
  return (
    fields.filter(Boolean).join(' · ') ||
    trimmedString(action) ||
    t('chat.listWorkingDirectoryFiles')
  );
}

function searchToolLabel(args, includePath) {
  const pattern = trimmedString(args.pattern);
  if (!pattern) {
    return null;
  }

  const path = includePath ? trimmedString(args.path) : '';
  return path ? `${pattern} · ${path}` : pattern;
}

// Tool rows show one icon per category so long Runs can be scanned by shape
// (user decision 2026-11-20). Unknown and MCP Tools fall back to `other`.
const TOOL_CATEGORIES = new Map([
  ['read', 'read'],
  ...['edit', 'write', 'apply_patch'].map((name) => [name, 'change']),
  ...[
    'bash',
    'powershell',
    'code_mode',
    'execute_code',
    'terminal',
    'background_tasks',
  ].map((name) => [name, 'run']),
  ['session_search', 'search'],
  ...['web_search', 'web_fetch'].map((name) => [name, 'web']),
  ...[
    'analyze_image',
    'generate_image',
    'generate_music',
    'generate_speech',
    'generate_video',
  ].map((name) => [name, 'media']),
  ...['subagent', 'message_parent', 'peer_session', 'message_session'].map(
    (name) => [name, 'agent'],
  ),
]);

export function toolCategory(name) {
  return TOOL_CATEGORIES.get(String(name ?? '')) ?? 'other';
}
