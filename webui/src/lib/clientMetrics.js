// Lean always-on browser measurements, batched into the server's performance
// sink about once a minute.
//
// The server already times every RPC it serves and counts the events it
// publishes. The browser adds what only it can see: how long RPCs take
// including its own connection queue, which invalidation started a wave of
// RPCs, main-thread Long Tasks and slow frames with what filled them, how
// long the user waited for a Session or an answer to appear, and how often
// the Extension host invalidated an open page. Waits and frames that overlap
// a hidden page are left out: the browser throttles it and nobody waited. Names and buckets follow the server's report contract
// (performance.md); the server skips names it does not know. Until
// `startClientMetrics` runs, every note is a no-op.

const REPORT_INTERVAL_MS = 60_000;
// RPCs starting this soon after an invalidation count as its first wave.
export const INVALIDATION_WAVE_MS = 250;
const MAX_REPORT_NAMES = 200;

// The server's histogram buckets: 10% steps from 0.01 ms up to one hour, with
// an underflow bucket 0 and an overflow bucket after the last step.
const BUCKET_FACTOR = 1.1;
const MIN_BUCKET_MS = 0.01;
const MAX_BUCKET_MS = 3_600_000;
const LOG_FACTOR = Math.log(BUCKET_FACTOR);
const BUCKET_COUNT = Math.ceil(
  Math.log(MAX_BUCKET_MS / MIN_BUCKET_MS) / LOG_FACTOR,
);

const LONG_TASK_ENTRY = 'longtask';
const LONG_ANIMATION_FRAME_ENTRY = 'long-animation-frame';
const SCRIPT_CAUSES = {
  'event-listener': 'event_listener',
  'user-callback': 'callback',
  'resolve-promise': 'promise',
  'reject-promise': 'promise',
  'classic-script': 'script_load',
  'module-script': 'script_load',
};

let active = null;

export function bucketIndex(ms) {
  if (!(ms >= MIN_BUCKET_MS)) return 0;
  if (ms >= MAX_BUCKET_MS) return BUCKET_COUNT + 1;
  return Math.min(
    Math.floor(Math.log(ms / MIN_BUCKET_MS) / LOG_FACTOR) + 1,
    BUCKET_COUNT,
  );
}

// Start measuring and reporting through `report(payload, { signal })`; returns
// the stop function. Failed or stalled reports drop their batch.
export function startClientMetrics({
  report,
  intervalMs = REPORT_INTERVAL_MS,
  now = () => globalThis.performance.now(),
  Observer = globalThis.PerformanceObserver,
  page = globalThis.document,
} = {}) {
  active?.stop();
  const collector = {
    now,
    histograms: new Map(),
    counters: new Map(),
    sources: new Map(),
    lastInvalidation: null,
    // The latest stretch without a visible page; `visibleAt` is Infinity
    // while it lasts.
    hiddenAt: Infinity,
    visibleAt: -Infinity,
    awaitedAnswer: null,
    reporting: null,
    stop: null,
  };
  const noteVisibility = () => {
    if (page.visibilityState === 'hidden') {
      collector.hiddenAt = now();
      collector.visibleAt = Infinity;
    } else if (collector.visibleAt === Infinity) collector.visibleAt = now();
  };
  if (page?.visibilityState === 'hidden') noteVisibility();
  page?.addEventListener('visibilitychange', noteVisibility);
  const observers = [
    observeEntries(Observer, LONG_TASK_ENTRY, 'webui.long_task', collector),
    observeEntries(
      Observer,
      LONG_ANIMATION_FRAME_ENTRY,
      'webui.long_animation_frame',
      collector,
      frameCauses,
    ),
  ].filter(Boolean);
  const timer = setInterval(() => flush(collector, report), intervalMs);
  collector.stop = () => {
    clearInterval(timer);
    collector.reporting?.abort();
    page?.removeEventListener('visibilitychange', noteVisibility);
    for (const observer of observers) observer.disconnect();
    if (active === collector) active = null;
  };
  active = collector;
  return collector.stop;
}

// Note one RPC starting now; call the returned function with its outcome.
export function trackRpc(method) {
  const collector = active;
  if (!collector) return noop;
  const startedAt = collector.now();
  const wave = collector.lastInvalidation;
  if (wave && startedAt - wave.at <= INVALIDATION_WAVE_MS) {
    addCount(collector, `webui.invalidation_rpcs.${wave.kind}.${method}`);
  }
  return (ok) => {
    if (active !== collector) return;
    addDuration(collector, 'webui.rpc', collector.now() - startedAt);
    if (!ok) addCount(collector, 'webui.rpc_errors');
  };
}

// Note a `resource_changed` invalidation before its handlers run.
export function noteInvalidation(kind) {
  const collector = active;
  if (!collector || typeof kind !== 'string' || !kind) return;
  addCount(collector, `webui.invalidations.${kind}`);
  collector.lastInvalidation = { kind, at: collector.now() };
}

// Note that the Extension host told an open page to refresh its data.
export function noteExtensionPageInvalidation(reason) {
  const collector = active;
  if (!collector) return;
  addCount(collector, `webui.extension_page.invalidations.${reason}`);
}

// Note that the user opened a Session, before the view renders it. Call the
// returned function once its History is in place; the wait ends with the next
// painted frame. `source` says where the History comes from: `kept` in the
// page or `loaded` from the server.
export function trackSessionOpen(source) {
  const collector = active;
  if (!collector) return noop;
  const startedAt = collector.now();
  let done = false;
  return () => {
    if (done) return;
    done = true;
    addWait(collector, 'webui.session_open', startedAt, source);
  };
}

// Note that the user sent a message. Call the returned function with the Run
// it started; a queued message starts none and is not measured. Only the
// latest sent message is waited for.
export function trackAnswer() {
  const collector = active;
  if (!collector) return noop;
  const startedAt = collector.now();
  return (runId) => {
    collector.awaitedAnswer = { runId, startedAt };
  };
}

export function isAnswerAwaited(runId) {
  return active?.awaitedAnswer?.runId === runId;
}

// Note the first visible part of the awaited Run: `reasoning`, `tool_call` or
// `assistant_output`. Without one, the Run ended or left the view unanswered.
export function noteAnswer(runId, source = '') {
  if (!isAnswerAwaited(runId)) return;
  const collector = active;
  const { startedAt } = collector.awaitedAnswer;
  collector.awaitedAnswer = null;
  if (source) addWait(collector, 'webui.first_answer', startedAt, source);
}

function addWait(collector, metric, startedAt, source) {
  globalThis.requestAnimationFrame?.(() => {
    // The frame is painted after its callbacks, before the next task.
    setTimeout(() => {
      const endedAt = collector.now();
      if (active !== collector || hiddenDuring(collector, startedAt, endedAt))
        return;
      addDuration(collector, metric, endedAt - startedAt);
      addSource(collector, metric, source, endedAt - startedAt);
    });
  });
}

function hiddenDuring(collector, from, to) {
  return from < collector.visibleAt && to > collector.hiddenAt;
}

// Split a slow frame into script time by what started it, style and layout
// work, and the rest: painting, garbage collection, and pages of other
// origins, whose scripts the browser does not name.
function frameCauses({ startTime, duration, styleAndLayoutStart, scripts }) {
  const causes = {
    layout: styleAndLayoutStart
      ? startTime + duration - styleAndLayoutStart
      : 0,
  };
  for (const script of scripts ?? []) {
    const forcedLayout = script.forcedStyleAndLayoutDuration ?? 0;
    const cause = SCRIPT_CAUSES[script.invokerType] ?? 'callback';
    causes.layout += forcedLayout;
    causes[cause] = (causes[cause] ?? 0) + script.duration - forcedLayout;
  }
  const known = Object.values(causes).reduce((sum, ms) => sum + ms, 0);
  return { ...causes, other: duration - known };
}

function observeEntries(Observer, entryType, metric, collector, causesOf) {
  if (!Observer?.supportedEntryTypes?.includes(entryType)) return null;
  const observer = new Observer((list) => {
    for (const entry of list.getEntries()) {
      const { startTime, duration } = entry;
      if (hiddenDuring(collector, startTime, startTime + duration)) continue;
      addDuration(collector, metric, duration);
      for (const [cause, ms] of Object.entries(causesOf?.(entry) ?? {})) {
        if (ms >= 1) addSource(collector, metric, cause, ms);
      }
    }
  });
  observer.observe({ type: entryType });
  return observer;
}

function hasRoom(collector, name, map) {
  return (
    map.has(name) ||
    collector.histograms.size + collector.counters.size < MAX_REPORT_NAMES
  );
}

function addCount(collector, name) {
  if (!hasRoom(collector, name, collector.counters)) return;
  collector.counters.set(name, (collector.counters.get(name) ?? 0) + 1);
}

function addDuration(collector, name, ms) {
  if (!hasRoom(collector, name, collector.histograms)) return;
  const value = Number.isFinite(ms) && ms > 0 ? ms : 0;
  let histogram = collector.histograms.get(name);
  if (!histogram) {
    histogram = { count: 0, sum: 0, min: value, max: value, buckets: {} };
    collector.histograms.set(name, histogram);
  }
  histogram.count += 1;
  histogram.sum += value;
  histogram.min = Math.min(histogram.min, value);
  histogram.max = Math.max(histogram.max, value);
  const index = bucketIndex(value);
  histogram.buckets[index] = (histogram.buckets[index] ?? 0) + 1;
}

function addSource(collector, metric, source, ms) {
  const sources = collector.sources.get(metric) ?? {};
  collector.sources.set(metric, sources);
  const total = (sources[source] ??= { count: 0, sum_ms: 0, max_ms: 0 });
  total.count += 1;
  total.sum_ms += ms;
  total.max_ms = Math.max(total.max_ms, ms);
}

async function flush(collector, report) {
  collector.reporting?.abort();
  if (collector.histograms.size === 0 && collector.counters.size === 0) return;
  const payload = {
    histograms: Object.fromEntries(
      [...collector.histograms].map(([name, histogram]) => [
        name,
        {
          count: histogram.count,
          sum_ms: histogram.sum,
          min_ms: histogram.min,
          max_ms: histogram.max,
          buckets: histogram.buckets,
        },
      ]),
    ),
    counters: Object.fromEntries(collector.counters),
    ...(collector.sources.size
      ? { sources: Object.fromEntries(collector.sources) }
      : {}),
  };
  collector.histograms = new Map();
  collector.counters = new Map();
  collector.sources = new Map();
  const request = new AbortController();
  collector.reporting = request;
  try {
    await report(payload, { signal: request.signal });
  } catch {
    // A later interval sends only its own batch.
  } finally {
    if (collector.reporting === request) collector.reporting = null;
  }
}

function noop() {}
