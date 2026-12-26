import { trackRpc } from '../clientMetrics.js';
import { isPlainObject } from '../values.js';
import { reportRefusedResponse } from './accessLoss.js';

const RPC_ENDPOINT = '/api/rpc';

import {
  ApiClientError,
  RPC_ERROR_INVALID_CLIENT_REQUEST,
  RPC_ERROR_NETWORK,
  RPC_ERROR_HTTP,
  RPC_ERROR_RESPONSE,
} from '../apiErrors.js';
export {
  ApiClientError,
  RPC_ERROR_INVALID_CLIENT_REQUEST,
  RPC_ERROR_NETWORK,
  RPC_ERROR_HTTP,
  RPC_ERROR_RESPONSE,
} from '../apiErrors.js';

export function createRpcEnvelope(method, params = {}) {
  if (typeof method !== 'string' || method.length === 0) {
    throw new ApiClientError(
      RPC_ERROR_INVALID_CLIENT_REQUEST,
      'RPC method must be a non-empty string',
    );
  }
  if (!isPlainObject(params)) {
    throw new ApiClientError(
      RPC_ERROR_INVALID_CLIENT_REQUEST,
      'RPC params must be an object',
      {
        method,
      },
    );
  }
  return { method, params };
}

export function agentProfileRpc(
  method,
  params,
  { expected_incarnation, ...options } = {},
) {
  if (expected_incarnation === undefined) return rpc(method, params, options);
  return rpc(method, { ...params, expected_incarnation }, options);
}

export async function rpc(method, params = {}, options = {}) {
  const envelope = createRpcEnvelope(method, params);
  // `untracked` keeps the client metrics report out of its own measurements.
  if (options.untracked) return sendRpc(envelope, options);
  const finish = trackRpc(method);
  let ok = false;
  try {
    const result = await sendRpc(envelope, options);
    ok = true;
    return result;
  } finally {
    finish(ok);
  }
}

async function sendRpc(envelope, options) {
  const { method } = envelope;
  const fetchFunction = options.fetch ?? globalThis.fetch;
  if (typeof fetchFunction !== 'function') {
    throw new ApiClientError(RPC_ERROR_NETWORK, 'fetch is not available', {
      method,
    });
  }

  let body;
  try {
    body = JSON.stringify(envelope);
  } catch (cause) {
    // Callers can recover an interrupted write. A local encoding failure
    // never reached the server, so it must not start that recovery.
    throw new ApiClientError(
      RPC_ERROR_INVALID_CLIENT_REQUEST,
      'RPC request must be JSON-serializable',
      { method, cause },
    );
  }

  let response;
  try {
    response = await fetchFunction(
      buildHttpUrl(options.rpcPath ?? RPC_ENDPOINT, options.baseUrl),
      {
        method: 'POST',
        headers: {
          'content-type': 'application/json',
          ...(options.headers ?? {}),
        },
        body,
        signal: options.signal,
      },
    );
  } catch (error) {
    throw new ApiClientError(
      RPC_ERROR_NETWORK,
      'RPC request failed before a response arrived',
      {
        method,
        cause: error,
      },
    );
  }

  const payload = await readRpcPayload(response, method);
  if (!response.ok) {
    reportRefusedResponse(
      response.status,
      payload,
      response.headers?.get?.('retry-after'),
    );
    throw normalizeRpcError(payload?.error, {
      method,
      status: response.status,
      fallbackCode: RPC_ERROR_HTTP,
      fallbackMessage: `RPC request failed with HTTP ${response.status}`,
    });
  }
  if (
    !isPlainObject(payload) ||
    typeof payload.ok !== 'boolean' ||
    (payload.ok && !Object.hasOwn(payload, 'result'))
  ) {
    throw new ApiClientError(
      RPC_ERROR_RESPONSE,
      'RPC response must include an ok flag and a result on success',
      {
        method,
        status: response.status,
        details: payload,
      },
    );
  }
  if (!payload.ok) {
    throw normalizeRpcError(payload.error, { method, status: response.status });
  }
  return payload.result;
}

export function normalizeRpcError(error, options = {}) {
  const code = isNonEmptyString(error?.code)
    ? error.code
    : (options.fallbackCode ?? 'rpc_error');
  const message = isNonEmptyString(error?.message)
    ? error.message
    : (options.fallbackMessage ?? 'RPC request failed');
  return new ApiClientError(code, message, {
    status: options.status,
    method: options.method,
    details: isPlainObject(error) ? error : null,
  });
}

async function readRpcPayload(response, method) {
  try {
    return await response.json();
  } catch (cause) {
    // Fetch resolves as soon as headers arrive. The body can still fail.
    if (cause?.name === 'TypeError' || cause?.name === 'AbortError') {
      throw new ApiClientError(
        RPC_ERROR_NETWORK,
        'RPC response was interrupted',
        { method, status: response.status, cause },
      );
    }
    // Proxies and HTTP guards can answer without an RPC envelope.
    if (!response.ok) return null;
    throw new ApiClientError(
      RPC_ERROR_RESPONSE,
      'RPC response body must be valid JSON',
      { method, status: response.status, cause },
    );
  }
}

export async function readJsonHttpPayload(response, method) {
  try {
    return await response.json();
  } catch (error) {
    throw new ApiClientError(
      RPC_ERROR_RESPONSE,
      'HTTP response body must be valid JSON',
      {
        method,
        status: response.status,
        cause: error,
      },
    );
  }
}

export function buildHttpUrl(path, baseUrl) {
  if (!baseUrl) {
    return path;
  }
  return new URL(path, baseUrl).toString();
}

export function buildHttpUrlWithAfterSequence(path, afterSequence = 0) {
  if (afterSequence <= 0) {
    return path;
  }
  const url = new URL(path, 'http://vbot.local');
  url.searchParams.set('after_sequence', String(afterSequence));
  if (path.startsWith('http://') || path.startsWith('https://')) {
    return url.toString();
  }
  return `${url.pathname}${url.search}${url.hash}`;
}

export function buildWebSocketUrl(
  path,
  baseUrl,
  afterSequence = 0,
  epoch,
  connectionId,
  accessor,
) {
  const params = {};
  if (afterSequence > 0) {
    params.after_sequence = String(afterSequence);
  }
  if (isNonEmptyString(epoch)) {
    params.epoch = epoch;
  }
  if (isNonEmptyString(connectionId)) {
    params.connection_id = connectionId;
  }
  if (isNonEmptyString(accessor)) {
    params.accessor = accessor;
  }
  return buildWebSocketUrlWithParams(path, baseUrl, params);
}

export function buildWebSocketUrlWithParams(path, baseUrl, params = {}) {
  if (path.startsWith('ws://') || path.startsWith('wss://')) {
    const url = new URL(path);
    appendSearchParams(url, params);
    return url.toString();
  }

  const browserBaseUrl = baseUrl ?? browserOrigin();
  if (!browserBaseUrl) {
    const url = new URL(path, 'ws://vbot.local');
    appendSearchParams(url, params);
    return `${url.pathname}${url.search}${url.hash}`;
  }

  const url = new URL(path, browserBaseUrl);
  url.protocol = url.protocol === 'https:' ? 'wss:' : 'ws:';
  appendSearchParams(url, params);
  return url.toString();
}

function appendSearchParams(url, params) {
  for (const [key, value] of Object.entries(params)) {
    if (value == null || value === '') {
      continue;
    }
    url.searchParams.set(key, String(value));
  }
}

function browserOrigin() {
  if (globalThis.location?.origin) {
    return globalThis.location.origin;
  }
  return null;
}

export function requireNonEmptyString(value, message, method) {
  if (!isNonEmptyString(value)) {
    throw new ApiClientError(RPC_ERROR_INVALID_CLIENT_REQUEST, message, {
      method,
    });
  }
  return value;
}

// A delete sends `permanent` only when it deletes permanently.
export function permanentFlag(permanent) {
  return permanent === true ? { permanent: true } : {};
}

export function requireOrder(ids, expectedRevision, label, method) {
  if (!Array.isArray(ids) || ids.some((id) => typeof id !== 'string' || !id)) {
    throw new ApiClientError(
      RPC_ERROR_INVALID_CLIENT_REQUEST,
      `${label} order must be a list of non-empty ids`,
      { method },
    );
  }
  if (!Number.isInteger(expectedRevision) || expectedRevision < 0) {
    throw new ApiClientError(
      RPC_ERROR_INVALID_CLIENT_REQUEST,
      `${label} order revision must be a non-negative integer`,
      { method },
    );
  }
}

export function requirePositiveInteger(value, label, method) {
  if (!Number.isInteger(value) || value <= 0) {
    throw new ApiClientError(
      RPC_ERROR_INVALID_CLIENT_REQUEST,
      `${label} must be a positive integer`,
      { method },
    );
  }
}

export function requirePlainObject(value, message, method) {
  if (!isPlainObject(value)) {
    throw new ApiClientError(RPC_ERROR_INVALID_CLIENT_REQUEST, message, {
      method,
    });
  }
  return value;
}

export function isNonEmptyString(value) {
  return typeof value === 'string' && value.length > 0;
}
