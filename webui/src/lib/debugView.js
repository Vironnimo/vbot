import { asOptionalText, asText, isPlainObject } from './values.js';
import { activeLocaleTag, t } from './i18n.js';
import { formatMoment } from './timeText.js';

export function createDebugViewState() {
  return {
    traces: [],
    selectedTrace: null,
    loading: false,
    error: '',
    modelProbeProviders: [],
    modelProbeProvider: '',
    modelProbeConnection: '',
    modelProbeResult: null,
    modelProbeLoading: false,
    modelProbeError: '',
  };
}

export function applyTraceList(state, result) {
  const rawTraces = Array.isArray(result?.traces) ? result.traces : [];
  state.traces = normalizeTraceEntries(rawTraces);
  state.selectedTrace = retainSelectedTrace(state);
  state.loading = false;
  state.error = '';
  return state.traces;
}

export function applyTraceDetail(state, result) {
  const trace = isPlainObject(result?.trace) ? result.trace : null;
  state.selectedTrace = trace;
  return state.selectedTrace;
}

export function selectTrace(state, traceId) {
  const normalizedId = asOptionalText(traceId);
  const traces = Array.isArray(state?.traces) ? state.traces : [];
  const selectedTrace =
    normalizedId === null
      ? null
      : (traces.find((trace) => trace.trace_id === normalizedId) ?? null);

  state.selectedTrace = selectedTrace;
  return state.selectedTrace;
}

export function clearTracesApplied(state) {
  state.traces = [];
  state.selectedTrace = null;
  return state.traces;
}

export function normalizeDebugStatus(result) {
  return {
    enabled: resolveBoolean(result?.enabled, false),
    traceLimit: resolvePositiveInteger(result?.trace_limit, 50),
    traceCount: resolveNonNegativeInteger(result?.trace_count, 0),
    dataDirectory: asText(result?.data_directory),
  };
}

export function applyModelProbeProviders(state, providers) {
  state.modelProbeProviders = providers;

  if (
    state.modelProbeProvider &&
    !state.modelProbeProviders.some((p) => p.id === state.modelProbeProvider)
  ) {
    selectModelProbeProvider(state, '');
  } else if (state.modelProbeConnection && !modelProbeCanProbe(state)) {
    selectModelProbeConnection(state, '');
  }

  return state.modelProbeProviders;
}

export function selectModelProbeProvider(state, providerId) {
  const normalizedId = asOptionalText(providerId);
  const providers = Array.isArray(state?.modelProbeProviders)
    ? state.modelProbeProviders
    : [];
  const provider =
    normalizedId !== null
      ? (providers.find((p) => p.id === normalizedId) ?? null)
      : null;

  state.modelProbeProvider = provider ? provider.id : '';
  state.modelProbeConnection = '';
  state.modelProbeResult = null;
  state.modelProbeError = '';

  return state.modelProbeProvider;
}

export function selectModelProbeConnection(state, connectionId) {
  const normalizedId = asOptionalText(connectionId);
  const provider = resolveSelectedProbeProvider(state);

  const connection = provider?.connections.find((c) => c.id === normalizedId);

  state.modelProbeConnection = connection ? connection.id : '';
  state.modelProbeResult = null;
  state.modelProbeError = '';

  return state.modelProbeConnection;
}

export function applyModelProbeResult(state, result) {
  state.modelProbeLoading = false;
  state.modelProbeError = '';

  if (!isPlainObject(result)) {
    state.modelProbeResult = null;
    return state.modelProbeResult;
  }

  const normalizedResult = {
    raw: asText(result.raw_response),
    statusCode: resolveNullableInteger(result.status_code),
    durationMs: resolveNonNegativeInteger(result.duration_ms, 0),
    traceId: asText(result.trace_id),
    normalized: isPlainObject(result.model_preview)
      ? normalizeProbePreview(result.model_preview)
      : null,
  };

  state.modelProbeResult = normalizedResult;
  return state.modelProbeResult;
}

export function modelProbeCanProbe(state) {
  const provider = resolveSelectedProbeProvider(state);
  if (!provider) {
    return false;
  }

  const connectionId = asOptionalText(state?.modelProbeConnection);
  if (connectionId === null) {
    return false;
  }

  const connections = Array.isArray(provider.connections)
    ? provider.connections
    : [];
  return connections.some((c) => c.id === connectionId);
}

export function modelProbeConnectionOptions(state) {
  const provider = resolveSelectedProbeProvider(state);
  if (!provider) {
    return [];
  }

  const connections = Array.isArray(provider.connections)
    ? provider.connections
    : [];

  return connections.map((connection) => ({
    value: connection.id,
    label: asText(connection.name) || connection.id,
  }));
}

function normalizeTraceEntries(traces) {
  return traces
    .map((trace) => normalizeTraceEntry(trace))
    .filter((trace) => trace !== null);
}

function normalizeTraceEntry(trace) {
  const traceId = asOptionalText(trace?.trace_id);
  if (traceId === null) {
    return null;
  }

  return {
    trace_id: traceId,
    timestamp: asText(trace?.timestamp),
    provider_id: asText(trace?.provider_id),
    model_id: asText(trace?.model_id),
    method: asText(trace?.method),
    url: asText(trace?.url),
    status_code: resolveNullableInteger(trace?.status_code),
    duration_ms: resolveNullableInteger(trace?.duration_ms),
    slow_ms: resolveNullableInteger(trace?.slow_ms),
    type: asOptionalText(trace?.type),
  };
}

export function modelProbeProviders(settings) {
  const providers = settings?.providers?.items;
  if (!Array.isArray(providers)) return [];
  const available = [];
  for (const provider of providers) {
    const id = asOptionalText(provider?.id);
    if (!id || !Array.isArray(provider.connections)) continue;
    const connections = [];
    for (const connection of provider.connections) {
      const connectionId = asOptionalText(connection?.id);
      if (!connectionId) continue;
      if (!(connection.model_probe_available ?? provider.models_endpoint))
        continue;
      connections.push({
        id: connectionId,
        name:
          asOptionalText(connection.name || connection.label) ?? connectionId,
      });
    }
    if (connections.length) {
      available.push({
        id,
        name: asOptionalText(provider.name) ?? id,
        connections,
      });
    }
  }
  return available;
}

function normalizeProbePreview(normalized) {
  const error = asOptionalText(normalized.error);
  if (error) return { error };
  const modelCount = resolveNullableInteger(normalized.model_count);
  if (modelCount === null || modelCount < 0) return null;
  const rawPreview = Array.isArray(normalized.models) ? normalized.models : [];

  const preview = rawPreview
    .map((model) => {
      if (!isPlainObject(model)) {
        return null;
      }

      const modelId = asOptionalText(model.id);
      if (modelId === null) {
        return null;
      }

      return {
        id: modelId,
        name: asOptionalText(model.name) ?? modelId,
      };
    })
    .filter((model) => model !== null);

  return {
    modelCount,
    preview,
  };
}

function resolveSelectedProbeProvider(state) {
  const providerId = asOptionalText(state?.modelProbeProvider);
  if (providerId === null) {
    return null;
  }

  const providers = Array.isArray(state?.modelProbeProviders)
    ? state.modelProbeProviders
    : [];

  return providers.find((p) => p.id === providerId) ?? null;
}

function retainSelectedTrace(state) {
  const traces = state.traces;
  const currentSelection = state?.selectedTrace;
  const selectedId = asOptionalText(currentSelection?.trace_id);
  if (selectedId === null) {
    return null;
  }
  return traces.some((trace) => trace.trace_id === selectedId)
    ? currentSelection
    : null;
}

function parseBodyText(value) {
  if (!value) return undefined;
  try {
    return JSON.parse(value, (_key, item, context) => {
      if (typeof item !== 'number') return item;
      // Keep the exact token when a Number would round it or change its
      // spelling. Older WebViews can still show the unmodified Raw body.
      if (!context?.source) {
        if (Number.isSafeInteger(item)) return item;
        throw new RangeError('JSON number source unavailable');
      }
      if (context.source === String(item)) return item;
      return JSON.rawJSON(context.source);
    });
  } catch {
    return undefined;
  }
}

export function debugJsonEntries(value) {
  return value !== null && typeof value === 'object' && !JSON.isRawJSON?.(value)
    ? Object.entries(value)
    : null;
}

export function rawBodyText(body) {
  if (body === null || body === undefined) {
    return '';
  }
  if (typeof body === 'string') {
    return body;
  }
  if (typeof body === 'object') {
    return safeStringify(body);
  }
  return String(body);
}

export function formattedBodyText(body) {
  if (typeof body !== 'string') return rawBodyText(body);
  const parsed = parseBodyText(body);
  return parsed === undefined ? body : JSON.stringify(parsed, null, 2);
}

function utf8BodyBytes(raw) {
  let bytes = raw.length;
  const first = raw.search(/[\u0080-\uFFFF]/);
  if (first < 0) return bytes;
  for (let i = first; i < raw.length; i++) {
    const point = raw.codePointAt(i);
    if (point >= 0x80) bytes += point < 0x800 ? 1 : 2;
    if (point > 0xffff) i++;
  }
  return bytes;
}

export function inspectDebugBody(body) {
  const raw = rawBodyText(body);
  const parsed = parseBodyText(raw);
  let formatted;
  return {
    raw,
    parsed,
    bytes: utf8BodyBytes(raw),
    get formatted() {
      return (formatted ??=
        parsed === undefined ? raw : JSON.stringify(parsed, null, 2));
    },
  };
}

export function formatHeadersForDisplay(headers) {
  if (!isPlainObject(headers)) {
    return '';
  }
  const entries = Object.entries(headers);
  if (entries.length === 0) {
    return '';
  }
  return entries
    .map(([name, value]) => `${name}: ${formatHeaderValue(value)}`)
    .join('\n');
}

function formatHeaderValue(value) {
  if (value === null || value === undefined) {
    return '';
  }
  if (typeof value === 'string') {
    return value;
  }
  if (Array.isArray(value)) {
    return value.map((item) => formatHeaderValue(item)).join(', ');
  }
  if (typeof value === 'object') {
    return safeStringify(value);
  }
  return String(value);
}

function safeStringify(value) {
  try {
    return JSON.stringify(value, null, 2);
  } catch {
    return '';
  }
}

function resolveBoolean(value, fallback) {
  return typeof value === 'boolean' ? value : fallback;
}

function resolvePositiveInteger(value, fallback) {
  const numberValue = Number(value);
  return Number.isInteger(numberValue) && numberValue > 0
    ? numberValue
    : fallback;
}

function resolveNonNegativeInteger(value, fallback) {
  const numberValue = Number(value);
  return Number.isInteger(numberValue) && numberValue >= 0
    ? numberValue
    : fallback;
}

function resolveNullableInteger(value) {
  if (value === null || value === undefined || value === '') return null;
  const numberValue = Number(value);
  return Number.isInteger(numberValue) ? numberValue : null;
}

// The list index does not contain capture errors: a missing status is unknown,
// and even a 2xx/101 response may have failed later while streaming.
export function traceStatusTone(status) {
  if (status === null || status === undefined) return 'unknown';
  if (status >= 400) return 'error';
  if ((status >= 200 && status < 300) || status === 101) return 'ok';
  return 'unknown';
}

export function filterTraces(
  traces,
  query = '',
  status = 'all',
  provider = '',
) {
  const words = query.trim().toLowerCase().split(/\s+/).filter(Boolean);
  return traces.filter((trace) => {
    if (provider && trace.provider_id !== provider) return false;
    if (status === 'slow') {
      if (trace.slow_ms == null) return false;
    } else if (
      status !== 'all' &&
      traceStatusTone(trace.status_code) !== status
    )
      return false;
    const haystack = [
      trace.trace_id,
      trace.provider_id,
      trace.model_id,
      trace.method,
      trace.url,
      trace.timestamp,
      trace.status_code,
      trace.type,
    ]
      .join(' ')
      .toLowerCase();
    return words.every((word) => haystack.includes(word));
  });
}

export function bodyMatchOffsets(text, query) {
  if (!query) return [];
  const matches = [];
  // Case-sensitive matching keeps offsets exact even for Unicode case mappings.
  for (
    let at = text.indexOf(query);
    at !== -1;
    at = text.indexOf(query, at + query.length)
  ) {
    matches.push(at);
  }
  return matches;
}

// ---------------------------------------------------------------------------
// Trace names and the trace details card. A list entry carries `url`,
// `method` and `status_code`; a trace detail carries them under `request` and
// `response`. Both shapes read the same here.

const TRACE_TYPE_LABELS = Object.freeze({
  provider_request: () => t('debug.providerRequest'),
  model_probe: () => t('debug.modelProbe'),
});

// Standard reason phrases for the status codes Provider APIs commonly return.
const HTTP_REASON_PHRASES = Object.freeze({
  101: 'Switching Protocols',
  200: 'OK',
  201: 'Created',
  202: 'Accepted',
  204: 'No Content',
  301: 'Moved Permanently',
  302: 'Found',
  304: 'Not Modified',
  400: 'Bad Request',
  401: 'Unauthorized',
  402: 'Payment Required',
  403: 'Forbidden',
  404: 'Not Found',
  405: 'Method Not Allowed',
  408: 'Request Timeout',
  409: 'Conflict',
  413: 'Payload Too Large',
  415: 'Unsupported Media Type',
  422: 'Unprocessable Entity',
  429: 'Too Many Requests',
  500: 'Internal Server Error',
  502: 'Bad Gateway',
  503: 'Service Unavailable',
  504: 'Gateway Timeout',
  529: 'Overloaded',
});

const STATUS_ROW_TONES = Object.freeze({ ok: 'success', error: 'danger' });

function traceUrl(trace) {
  return asText(trace?.url) || asText(trace?.request?.url);
}

function traceMethod(trace) {
  return asText(trace?.method) || asText(trace?.request?.method);
}

function traceStatusCode(trace) {
  return resolveNullableInteger(
    trace?.status_code ?? trace?.response?.status_code,
  );
}

function urlPath(url) {
  if (!url) return '';
  try {
    return new URL(url).pathname;
  } catch {
    return '';
  }
}

/** A trace type as a readable label; unknown types stay raw. */
export function traceTypeLabel(type) {
  const code = asText(type);
  return Object.hasOwn(TRACE_TYPE_LABELS, code)
    ? TRACE_TYPE_LABELS[code]()
    : code;
}

/**
 * The name a trace goes by: its Model id, "Model Probe", or the request path
 * of a Provider request without a Model. `mono` marks the request path.
 */
export function traceLabel(trace) {
  const modelId = asText(trace?.model_id);
  if (modelId) return { text: modelId, mono: false };
  if (trace?.type === 'model_probe') {
    return { text: t('debug.modelProbe'), mono: false };
  }
  const path = urlPath(traceUrl(trace));
  return path
    ? { text: path, mono: true }
    : {
        text: traceTypeLabel(trace?.type) || t('debug.providerRequest'),
        mono: false,
      };
}

/** An HTTP status with its reason phrase, such as "429 Too Many Requests". */
export function formatTraceStatus(status) {
  const code = resolveNullableInteger(status);
  if (code === null) return '';
  const reason = HTTP_REASON_PHRASES[code];
  return reason ? `${code} ${reason}` : String(code);
}

/**
 * The details card of one trace: its name, what kind of request it was, and
 * the request line, status, start, exact duration and ids as rows.
 */
export function traceTooltip(trace, nowMs = Date.now()) {
  if (!trace) return '';
  const label = traceLabel(trace);
  const typeLabel = traceTypeLabel(trace.type);
  const status = traceStatusCode(trace);
  const duration = resolveNullableInteger(trace.duration_ms);
  return {
    title: label.text,
    text: typeLabel && typeLabel !== label.text ? typeLabel : '',
    rows: [
      {
        label: t('debug.modelProbe.provider'),
        value: asText(trace.provider_id),
      },
      {
        label: t('debug.request'),
        value: [traceMethod(trace), traceUrl(trace)].filter(Boolean).join(' '),
        mono: true,
      },
      {
        label: t('debug.responseStatus'),
        value: formatTraceStatus(status),
        tone: STATUS_ROW_TONES[traceStatusTone(status)] ?? '',
      },
      {
        label: t('debug.finished'),
        value: formatMoment(trace.timestamp, { nowMs, seconds: true }),
      },
      {
        label: t('debug.duration'),
        value:
          duration === null
            ? ''
            : `${new Intl.NumberFormat(activeLocaleTag()).format(duration)} ms`,
      },
      { label: t('debug.traceType'), value: asText(trace.type), mono: true },
      { label: t('debug.traceId'), value: asText(trace.trace_id), mono: true },
    ],
    placement: 'right',
  };
}
