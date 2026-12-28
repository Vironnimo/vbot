import {
  RPC_ERROR_INVALID_CLIENT_REQUEST,
  RPC_ERROR_NETWORK,
  ApiClientError,
  buildWebSocketUrlWithParams,
  isNonEmptyString,
  requireNonEmptyString,
  rpc,
} from './transport.js';
import {
  WEBSOCKET_CLOSE_ACCESS_DENIED,
  WEBSOCKET_CLOSE_AUTH_REQUIRED,
  WEBSOCKET_CLOSE_DEVICES_UNAVAILABLE,
  reportClosedSocket,
} from './accessLoss.js';
import { isPlainObject } from '../values.js';

// Live voice call transport. The server owns the provider call; the page
// exchanges its WebRTC offer/answer or relays PCM audio over the owner socket,
// receives call updates there and answers UI requests.
const LIVE_WEBSOCKET_ENDPOINT = '/ws/live';
const LIVE_MEDIA_KINDS = new Set(['webrtc', 'relay']);
// Microphone audio waiting in the socket beyond this (2 s of PCM16 mono
// 24 kHz) is dropped: late speech only confuses the voice model.
const LIVE_AUDIO_BUFFER_LIMIT_BYTES = 96000;
// Outbound relay PCM starts with uint32 LE generation + source sample offset.
const LIVE_AUDIO_HEADER_BYTES = 8;
// `live.start` accepts at most this many wake phrases.
const LIVE_WAKE_PHRASES_MAX = 8;
// Server close codes of the owner socket, named by what the caller should do:
// `lagged` and any other close (`lost`) may reattach; the rest end the call.
// `signed_out`: the server no longer accepts this page's access.
const LIVE_SOCKET_CLOSE_OUTCOMES = new Map([
  [1000, 'ended'],
  [1008, 'unknown_call'],
  [1013, 'lagged'],
  [4000, 'replaced'],
  [WEBSOCKET_CLOSE_AUTH_REQUIRED, 'signed_out'],
  [WEBSOCKET_CLOSE_ACCESS_DENIED, 'signed_out'],
  [WEBSOCKET_CLOSE_DEVICES_UNAVAILABLE, 'signed_out'],
]);

export const LIVE_SOCKET_ERROR_RESPONSE = 'invalid_live_event';

function liveConversation(value, method) {
  const { agent_id, session_id, generation_id } = value ?? {};
  requireNonEmptyString(
    agent_id,
    'Live conversation requires an Agent',
    method,
  );
  requireNonEmptyString(
    session_id,
    'Live conversation requires a Session',
    method,
  );
  if (generation_id === undefined) return { agent_id, session_id };
  requireNonEmptyString(
    generation_id,
    'Live conversation generation must be a non-empty string',
    method,
  );
  return { agent_id, session_id, generation_id };
}

export function getLiveVoiceStatus({ conversation, ...options } = {}) {
  const params =
    conversation === undefined
      ? {}
      : { conversation: liveConversation(conversation, 'live.status') };
  return rpc('live.status', params, options);
}

// `media` is the kind the page prepared: `webrtc` with its SDP offer, or
// `relay` (audio over the owner socket, no offer). `wakePhrases` name the
// Desktop wake phrases that address other Agents during the call; none are
// sent when the list is empty.
export function startLiveCall(
  { media, sdp, wakePhrases = [], conversation } = {},
  options = {},
) {
  if (!LIVE_MEDIA_KINDS.has(media)) {
    throw new ApiClientError(
      RPC_ERROR_INVALID_CLIENT_REQUEST,
      'Live media must be webrtc or relay',
      { method: 'live.start' },
    );
  }
  if (
    !Array.isArray(wakePhrases) ||
    wakePhrases.length > LIVE_WAKE_PHRASES_MAX ||
    !wakePhrases.every(isNonEmptyString)
  ) {
    throw new ApiClientError(
      RPC_ERROR_INVALID_CLIENT_REQUEST,
      `Live wake phrases must be at most ${LIVE_WAKE_PHRASES_MAX} non-empty strings`,
      { method: 'live.start' },
    );
  }
  const params = { media };
  if (conversation !== undefined)
    params.conversation = liveConversation(conversation, 'live.start');
  if (media === 'webrtc') {
    requireNonEmptyString(
      sdp,
      'SDP offer must be a non-empty string',
      'live.start',
    );
    params.sdp = sdp;
  }
  if (wakePhrases.length > 0) params.wake_phrases = [...wakePhrases];
  return rpc('live.start', params, options);
}

export function focusLiveCall(callId, conversation, options = {}) {
  requireNonEmptyString(
    callId,
    'Live call id must be a non-empty string',
    'live.focus',
  );
  return rpc(
    'live.focus',
    {
      call_id: callId,
      ...liveConversation(conversation, 'live.focus'),
    },
    options,
  );
}

export function stopLiveCall(callId, options = {}) {
  requireNonEmptyString(
    callId,
    'Live call id must be a non-empty string',
    'live.stop',
  );
  return rpc('live.stop', { call_id: callId }, options);
}

// `outcome` is exactly one of `{ result }` (a JSON object) or `{ error }` (a
// stable error code).
export function sendLiveUiResult(callId, requestId, outcome, options = {}) {
  requireNonEmptyString(
    callId,
    'Live call id must be a non-empty string',
    'live.ui_result',
  );
  requireNonEmptyString(
    requestId,
    'Live UI request id must be a non-empty string',
    'live.ui_result',
  );
  const hasResult = isPlainObject(outcome) && Object.hasOwn(outcome, 'result');
  const hasError = isPlainObject(outcome) && Object.hasOwn(outcome, 'error');
  if (
    hasResult === hasError ||
    (hasResult && !isPlainObject(outcome.result)) ||
    (hasError && !isNonEmptyString(outcome.error))
  ) {
    throw new ApiClientError(
      RPC_ERROR_INVALID_CLIENT_REQUEST,
      'Live UI outcome must be either a result object or an error code',
      { method: 'live.ui_result' },
    );
  }
  return rpc(
    'live.ui_result',
    {
      call_id: callId,
      request_id: requestId,
      ...(hasResult ? { result: outcome.result } : { error: outcome.error }),
    },
    options,
  );
}

// Owner socket for one Live call. Text frames are JSON objects for `onEvent`;
// a malformed frame reaches `onError` without closing the socket. Binary
// frames are relay audio for `onAudio` ({generation, start_samples, buffer}). While the socket is
// open, `sendAudio` sends microphone audio and `sendJson` one JSON report. `onClose` receives the
// close event and its outcome: `ended` (after the `closed` frame),
// `unknown_call`, `replaced` (a newer owner socket took over; do not reattach),
// `signed_out` (access lost; do not reattach), `lagged` (the socket fell
// behind; reattach) or `lost`.
export function openLiveCallSocket(callId, handlers = {}, options = {}) {
  requireNonEmptyString(callId, 'Live call id must be a non-empty string');

  const WebSocketClass = options.WebSocket ?? globalThis.WebSocket;
  if (typeof WebSocketClass !== 'function') {
    throw new ApiClientError(RPC_ERROR_NETWORK, 'WebSocket is not available');
  }

  const path = `${options.path ?? LIVE_WEBSOCKET_ENDPOINT}/${encodeURIComponent(callId)}`;
  const socket = new WebSocketClass(
    buildWebSocketUrlWithParams(path, options.baseUrl),
  );
  socket.binaryType = 'arraybuffer';
  const openState = WebSocketClass.OPEN ?? 1;
  const cleanupCallbacks = [];
  let closed = false;

  const listen = (eventName, listener) => {
    if (typeof listener !== 'function') return;
    socket.addEventListener(eventName, listener);
    cleanupCallbacks.push(() =>
      socket.removeEventListener(eventName, listener),
    );
  };

  listen('open', handlers.onOpen);
  listen('error', handlers.onError);
  listen('close', reportClosedSocket);
  if (typeof handlers.onClose === 'function') {
    listen('close', (event) =>
      handlers.onClose(
        event,
        LIVE_SOCKET_CLOSE_OUTCOMES.get(event?.code) ?? 'lost',
      ),
    );
  }
  listen('message', (event) => {
    if (event.data instanceof ArrayBuffer) {
      const buffer = event.data;
      if (
        buffer.byteLength <= LIVE_AUDIO_HEADER_BYTES ||
        buffer.byteLength % 2
      ) {
        handlers.onError?.(
          new ApiClientError(
            LIVE_SOCKET_ERROR_RESPONSE,
            'Invalid Live audio frame',
          ),
          event,
        );
        return;
      }
      const header = new DataView(buffer);
      handlers.onAudio?.(
        {
          generation: header.getUint32(0, true),
          start_samples: header.getUint32(4, true),
          buffer: buffer.slice(LIVE_AUDIO_HEADER_BYTES),
        },
        event,
      );
      return;
    }
    let frame;
    try {
      frame = JSON.parse(event.data);
    } catch (error) {
      handlers.onError?.(
        new ApiClientError(
          LIVE_SOCKET_ERROR_RESPONSE,
          'Live call event data must be JSON',
          { cause: error, details: event.data },
        ),
        event,
      );
      return;
    }
    if (!isPlainObject(frame)) {
      handlers.onError?.(
        new ApiClientError(
          LIVE_SOCKET_ERROR_RESPONSE,
          'Live call event must be a JSON object',
          { details: event.data },
        ),
        event,
      );
      return;
    }
    handlers.onEvent?.(frame, event);
  });

  const close = (code, reason) => {
    if (closed) return;
    closed = true;
    for (const cleanup of cleanupCallbacks) cleanup();
    socket.close(code, reason);
  };

  // Audio is live data: nothing is queued while the socket is not open.
  const sendAudio = (data) => {
    if (closed || socket.readyState !== openState) return false;
    if (socket.bufferedAmount > LIVE_AUDIO_BUFFER_LIMIT_BYTES) return false;
    socket.send(data);
    return true;
  };

  // A JSON report for the server; dropped while the socket is not open.
  const sendJson = (frame) => {
    if (closed || socket.readyState !== openState) return false;
    socket.send(JSON.stringify(frame));
    return true;
  };

  return { close, sendAudio, sendJson, socket };
}
