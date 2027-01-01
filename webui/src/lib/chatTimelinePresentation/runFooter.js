import {
  formatDurationMs,
  timestampToMs,
  elapsedSinceTimestamp,
  executionDetailRows,
  formatTime,
} from './time.js';
import { t } from '$lib/i18n.js';
import { trimmedString } from './values.js';

// Runs of one work span (the Session's whole piece of work: a Run, the
// Runs that background results woke, and the waiting between them) show as
// one piece of work: one footer, on the span's last Run, and one header for
// each stretch of the span's Runs that follow each other directly in the
// timeline. Terminal timing and live Session activity carry the work span id.
// Clock corrections can give different spans identical start times. For older
// Runs without ids compare exact UTC markers or, when missing, compare the
// previous end with the span start. Returns, by Run
// item id, `{ footerRuns, headerRuns }`: the Runs whose footer the Run shows
// (the whole span for its last Run, else empty), and the Runs whose header
// it shows (itself and the span's Runs right after it, else empty when a Run
// of its span directly precedes it, whose header covers it).
export const runSpanGroups = (
  timelineItems,
  { workStartedAt = null, workSpanId = null } = {},
) => {
  const items = timelineItems ?? [];
  const runs = items.filter((item) => item?.type === 'assistant_run');
  const spanOf = new Map();
  const footers = new Map();
  let group = [];
  let spanStart = null;
  let spanId = null;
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
    const marker = run.timing?.work_started_at;
    const current = marker == null && index === runs.length - 1;
    const id = run.timing?.work_span_id ?? (current ? workSpanId : null);
    if (group.length > 0) {
      if (id !== null || spanId !== null) {
        if (id !== spanId) flush();
      } else if (marker != null) {
        if (marker !== spanStart) flush();
      } else {
        const startMs = timestampToMs(spanStart);
        const endMs = timestampToMs(run.endTimestamp);
        if (startMs === null || endMs === null || startMs > endMs) flush();
      }
    }
    if (group.length === 0) {
      spanStart = marker ?? (current ? workStartedAt : null);
      spanId = id;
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
// change the footer and header Runs; only its span markers can change which
// Runs share them. Keep all other entries in that case.
export function createRunSpanLookup() {
  let previousItems = [];
  let previousStart;
  let previousSpanId;
  let groups = new Map();
  return (items, workStartedAt, workSpanId) => {
    const tail = items.at(-1);
    const previous = previousItems.at(-1);
    if (
      tail?.type === 'assistant_run' &&
      previous?.type === 'assistant_run' &&
      tail.id === previous.id &&
      tail.timing?.work_started_at === previous.timing?.work_started_at &&
      tail.timing?.work_span_id === previous.timing?.work_span_id &&
      workStartedAt === previousStart &&
      workSpanId === previousSpanId &&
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
    groups = runSpanGroups(items, { workStartedAt, workSpanId });
    previousItems = items;
    previousStart = workStartedAt;
    previousSpanId = workSpanId;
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
