import { accessLossFromClose } from '../api.js';
import { t } from '../i18n.js';
import { reconnectBackoffDelay } from '../backoff.js';
import { createPtyFrameSanitizer } from './protocol.js';
import { clampTerminalGrid } from './state.js';

const RECONNECT_INITIAL_DELAY_MS = 500;

const RECONNECT_MAX_DELAY_MS = 8_000;

const RESIZE_DEBOUNCE_MS = 100;

const INPUT_FLUSH_DELAY_MS = 24;

const INPUT_CHUNK_CHARS = 32_768;

// Pipeline ordinary typing, but never start the next part of a paste until
// the server confirms the previous part reached the PTY.
const MAX_INPUTS_IN_FLIGHT = 4;

// Input typed while the socket reconnects waits for it, up to the server's
// per-message limit; reject a larger insertion whole, with visible feedback.
const INPUT_BACKLOG_CHARS = 65_536;

// The stream is usable only after its initial snapshot, even if the socket
// handshake has already completed.
const CONNECT_TIMEOUT_MS = 8_000;

/**
 * The live connection of one Terminal Session: its WebSocket, the ordered
 * event stream, and the operator's input and resize requests, which travel
 * over the same socket in the order the operator made them.
 *
 * Server events: `terminal_ready` (a full snapshot that restarts the
 * sequence), then `terminal_output`, `terminal_snapshot` and `terminal_state`
 * with consecutive sequences. A gap reconnects for a fresh snapshot. Replies
 * to requests carry no sequence: `input_done`, `input_failed`, `resize_done` and
 * `resize_failed`.
 */
export function createTerminalConnection({
  terminalId,
  subscribe,
  canConnect,
  onStatus,
  onReady,
  onOutput,
  onSnapshot,
  onState,
  onInputFailed,
  onInputWarning,
  onResized,
  onResizeFailed,
  onResizeSettled,
  setTimeoutFn = globalThis.setTimeout,
  clearTimeoutFn = globalThis.clearTimeout,
}) {
  let connection = null;
  let ready = false;
  let closed = false;
  let ended = false;
  let lastSequence = 0;
  let reconnectTimer = null;
  let reconnectAttempt = 0;
  let connectTimer = null;
  let sanitizer = createPtyFrameSanitizer();
  let inputTimer = null;
  let inputAck = false;
  let inputRequest = 0;
  const inputsInFlight = new Set();
  let pasteInFlight = null;
  const inputs = [];
  let bufferedChars = 0;
  let resizeTimer = null;
  let pendingResize = null;
  let resizeInFlight = null;
  let resizeRequest = 0;

  function connect() {
    if (closed || ended || !canConnect()) {
      return;
    }
    clearReconnectTimer();
    onStatus(reconnectAttempt > 0 ? 'reconnecting' : 'connecting');
    try {
      connection = subscribe(terminalId, {
        onEvent: handleEvent,
        onError: (error) => {
          if (!closed) onStatus('error', error);
        },
        onClose: handleClose,
      });
      connectTimer = setTimeoutFn(() => {
        connectTimer = null;
        if (ready || closed || ended) return;
        dropSocket();
        scheduleReconnect(0);
      }, CONNECT_TIMEOUT_MS);
    } catch (error) {
      onStatus('error', error);
      scheduleReconnect();
    }
  }

  function handleEvent(event) {
    if (closed || !event || typeof event !== 'object') {
      return;
    }
    switch (event.type) {
      case 'input_done':
      case 'input_failed':
        settleInput(event);
        return;
      case 'resize_done':
      case 'resize_failed':
        settleResize(event);
        return;
      default:
        break;
    }
    const sequence = Number.isInteger(event.sequence) ? event.sequence : null;
    if (event.type === 'terminal_ready') {
      if (sequence === null || typeof event.ansi !== 'string') {
        reconnectForGap();
        return;
      }
      // Fresh stream: any partially-held frame tail from the previous socket
      // is dead and must not bleed into the rebuilt buffer.
      sanitizer = createPtyFrameSanitizer();
      clearConnectTimer();
      lastSequence = sequence;
      reconnectAttempt = 0;
      inputAck = event.input_ack === true;
      ready = true;
      onReady(event.ansi, event.terminal);
      clearResizeTimer();
      flushRequests();
      return;
    }
    if (sequence === null || sequence <= lastSequence) {
      return;
    }
    if (sequence !== lastSequence + 1) {
      reconnectForGap();
      return;
    }
    lastSequence = sequence;
    if (event.type === 'terminal_output' && typeof event.data === 'string') {
      const sanitized = sanitizer.next(event.data);
      // A viewer whose startup buffer filled needs the same fresh snapshot
      // as a viewer that missed an event on the wire.
      if (sanitized && onOutput(sanitized) === false) reconnectForGap();
    } else if (
      event.type === 'terminal_snapshot' &&
      typeof event.ansi === 'string'
    ) {
      // The snapshot includes the current escape prefix. Replaying a held
      // tail on top of it would feed xterm that prefix twice.
      sanitizer = createPtyFrameSanitizer();
      onSnapshot(event.ansi, event.terminal);
    } else if (event.type === 'terminal_state') {
      onState(event.terminal);
    }
  }

  function handleClose(event) {
    if (closed) {
      return;
    }
    connection = null;
    ready = false;
    clearConnectTimer();
    interruptWrites(event?.code === 1013);
    requeueResizeInFlight();
    if (accessLossFromClose(event)) {
      // The server refused this page's access; the access gate takes over.
      clearReconnectTimer();
      onStatus('error');
      return;
    }
    if (ended || !canConnect() || reconnectTimer !== null) {
      return;
    }
    onStatus('reconnecting');
    scheduleReconnect();
  }

  function reconnectForGap() {
    onStatus('reconnecting', null, 'gap');
    dropSocket('terminals-view-gap');
    scheduleReconnect(0);
  }

  function dropSocket(reason) {
    const current = connection;
    connection = null;
    ready = false;
    clearConnectTimer();
    interruptWrites();
    requeueResizeInFlight();
    if (reason) current?.close(1000, reason);
    else current?.close();
  }

  function scheduleReconnect(explicitDelay) {
    if (closed || ended || !canConnect()) {
      return;
    }
    clearReconnectTimer();
    const delay =
      explicitDelay ??
      reconnectBackoffDelay(reconnectAttempt, {
        initialDelayMs: RECONNECT_INITIAL_DELAY_MS,
        maxDelayMs: RECONNECT_MAX_DELAY_MS,
      });
    reconnectAttempt += 1;
    reconnectTimer = setTimeoutFn(() => {
      reconnectTimer = null;
      connect();
    }, delay);
  }

  function send(message) {
    if (!ready || !connection?.send) {
      return false;
    }
    return connection.send(message) === true;
  }

  // -- input --------------------------------------------------------------

  function queueInput(data, { immediate = false } = {}) {
    if (ended || closed || typeof data !== 'string' || !data) {
      return;
    }
    if (bufferedChars + data.length > INPUT_BACKLOG_CHARS) flushRequests();
    // The active paste already passed admission. The bounded backlog after
    // it still accepts ordinary keystrokes while its chunks drain.
    const active = ready && inputs[0]?.multipart ? inputs[0].data.length : 0;
    if (
      (!ready || bufferedChars) &&
      bufferedChars - active + data.length > INPUT_BACKLOG_CHARS
    ) {
      onInputFailed(t('terminals.inputBacklogFull'));
      return;
    }
    // Keep each multipart paste separate from subsequent keys, including
    // Enter. Do not batch across the position of a pending resize.
    const tail = inputs.at(-1);
    if (
      tail &&
      !tail.multipart &&
      pendingResize?.inputsBefore !== inputs.length &&
      tail.data.length + data.length <= INPUT_CHUNK_CHARS
    ) {
      tail.data += data;
    } else {
      inputs.push({
        data,
        multipart: data.length > INPUT_CHUNK_CHARS,
        started: false,
      });
    }
    bufferedChars += data.length;
    if (immediate || bufferedChars >= INPUT_CHUNK_CHARS) {
      flushRequests();
      return;
    }
    if (inputTimer === null) {
      inputTimer = setTimeoutFn(flushRequests, INPUT_FLUSH_DELAY_MS);
    }
  }

  function flushRequests() {
    clearInputTimer();
    while (ready && !ended && pasteInFlight === null) {
      if (pendingResize?.inputsBefore === 0) {
        if (resizeInFlight || (resizeTimer !== null && !inputs.length)) return;
        if (!sendResize()) return;
      }
      const input = inputs[0];
      if (
        !input ||
        inputsInFlight.size >= MAX_INPUTS_IN_FLIGHT ||
        (input.multipart && inputsInFlight.size)
      )
        return;
      let end = Math.min(input.data.length, INPUT_CHUNK_CHARS);
      // Keep a UTF-16 surrogate pair in one JSON message.
      if (
        end < input.data.length &&
        /[\uD800-\uDBFF]/.test(input.data[end - 1])
      )
        end -= 1;
      const data = input.data.slice(0, end);
      const message = { type: 'input', data };
      if (inputAck) message.request = ++inputRequest;
      if (!send(message)) return;
      if (inputAck) {
        inputsInFlight.add(message.request);
        if (input.multipart) pasteInFlight = message.request;
      }
      bufferedChars -= end;
      input.started = true;
      input.data = input.data.slice(end);
      if (!input.data) {
        inputs.shift();
        if (pendingResize) pendingResize.inputsBefore -= 1;
      }
    }
  }

  function settleInput(event) {
    if (ended) return;
    if (inputAck && !inputsInFlight.delete(event.request)) return;
    if (event.type === 'input_failed') {
      if (inputAck) interruptWrites(true);
      onInputFailed(String(event.message ?? ''));
    } else if (pasteInFlight === event.request) {
      pasteInFlight = null;
    }
    if (inputTimer === null) flushRequests();
  }

  function interruptWrites(uncertain = false) {
    if (ended || (!uncertain && !inputsInFlight.size && !inputs[0]?.started))
      return;
    // The program may have consumed part of an insertion. Never replay it
    // or feed it a suffix (or Enter) without the preceding text.
    discardInput();
    onInputWarning(t('terminals.inputUnconfirmed'));
  }

  function discardInput() {
    clearInputTimer();
    inputs.length = 0;
    bufferedChars = 0;
    inputsInFlight.clear();
    pasteInFlight = null;
    if (pendingResize) pendingResize.inputsBefore = 0;
  }

  // -- resize -------------------------------------------------------------

  // `current` is the terminal's authoritative grid.
  function resize(columns, rows, { current, immediate = false } = {}) {
    if (
      ended ||
      closed ||
      !Number.isInteger(columns) ||
      !Number.isInteger(rows)
    ) {
      return;
    }
    // The server bounds are enforced here, at the single place every fitted
    // grid passes through; the viewer can never emit a rejected size.
    const fitted = clampTerminalGrid(columns, rows);
    // Drop a size already in effect or on the way, and any intermediate
    // intent it superseded. Do not leave keystrokes waiting behind it.
    const target = resizeInFlight ?? current;
    if (target?.columns === fitted.columns && target.rows === fitted.rows) {
      clearPendingResize();
      if (bufferedChars && inputTimer === null) flushRequests();
      return;
    }
    // Earlier inputs must finish sending before this resize. Later ones
    // wait behind it, even when the previous resize has not answered yet.
    pendingResize = { ...fitted, inputsBefore: inputs.length };
    clearResizeTimer();
    if (resizeInFlight) {
      return;
    }
    if (immediate) {
      flushRequests();
      return;
    }
    // The debounce absorbs remount transients: a tab revisit measures its
    // settling layout several times within this window, and only the final
    // size reaches the PTY.
    resizeTimer = setTimeoutFn(() => {
      resizeTimer = null;
      flushRequests();
    }, RESIZE_DEBOUNCE_MS);
  }

  function sendResize() {
    clearResizeTimer();
    resizeRequest += 1;
    const inFlight = { ...pendingResize, request: resizeRequest };
    if (
      !send({
        type: 'resize',
        request: inFlight.request,
        columns: inFlight.columns,
        rows: inFlight.rows,
      })
    ) {
      // Not connected: the size is requested once the stream is ready.
      return false;
    }
    pendingResize = null;
    resizeInFlight = inFlight;
    return true;
  }

  function settleResize(event) {
    if (!resizeInFlight || event.request !== resizeInFlight.request) {
      return;
    }
    resizeInFlight = null;
    if (ended) {
      return;
    }
    if (event.type === 'resize_done') {
      onResized(event.terminal);
    } else {
      onResizeFailed(String(event.message ?? ''));
    }
    if (pendingResize) {
      flushRequests();
    } else {
      // Report the settled grid: a rejected request leaves the PTY at its
      // old size, which the viewer must mirror again.
      onResizeSettled();
    }
  }

  function requeueResizeInFlight() {
    // A request whose socket closed may not have arrived; a newer intent
    // replaces it, otherwise it goes out again once the stream is ready.
    if (resizeInFlight && !pendingResize) {
      pendingResize = {
        columns: resizeInFlight.columns,
        rows: resizeInFlight.rows,
        inputsBefore: 0,
      };
    }
    resizeInFlight = null;
  }

  // True while this viewer's own resize has not reached the PTY yet.
  function resizeSettling() {
    return Boolean(
      resizeTimer !== null || pendingResize !== null || resizeInFlight !== null,
    );
  }

  // -- lifecycle ----------------------------------------------------------

  function interruptedInputWarning() {
    if (inputsInFlight.size || inputs[0]?.started)
      return t('terminals.inputUnconfirmed');
    return bufferedChars ? t('terminals.inputDiscarded') : '';
  }

  // An offline Computer can return on the same socket. Do not send stale
  // input or sizes when it does.
  function discardRequests() {
    const warning = !ended && interruptedInputWarning();
    if (warning) onInputWarning(warning);
    discardInput();
    clearPendingResize();
    resizeInFlight = null;
  }

  // The process ended: keep the socket's last snapshot, drop what was not
  // sent, and never reconnect.
  function finish() {
    ended = true;
    discardRequests();
    clearReconnectTimer();
  }

  function close() {
    const warning = interruptedInputWarning();
    closed = true;
    finish();
    const current = connection;
    connection = null;
    ready = false;
    current?.close(1000, 'terminals-view-close');
    return warning;
  }

  function clearPendingResize() {
    clearResizeTimer();
    pendingResize = null;
  }

  function clearResizeTimer() {
    if (resizeTimer !== null) {
      clearTimeoutFn(resizeTimer);
      resizeTimer = null;
    }
  }

  function clearInputTimer() {
    if (inputTimer !== null) {
      clearTimeoutFn(inputTimer);
      inputTimer = null;
    }
  }

  function clearReconnectTimer() {
    if (reconnectTimer !== null) {
      clearTimeoutFn(reconnectTimer);
      reconnectTimer = null;
    }
    clearConnectTimer();
  }

  function clearConnectTimer() {
    if (connectTimer !== null) {
      clearTimeoutFn(connectTimer);
      connectTimer = null;
    }
  }

  return {
    terminalId,
    connect,
    close,
    finish,
    discardRequests,
    queueInput,
    resize,
    resizeSettling,
    get ended() {
      return ended;
    },
  };
}
