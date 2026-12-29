import * as defaultApi from './api.js';
import { createRelayAudio } from './liveAudio.js';
import { createCallActivity, isText } from './liveVoice/activity.js';
import {
  createCallMedia,
  failure,
  LiveVoiceFailure,
  mediaKind,
  stopTracks,
} from './liveVoice/media.js';
import { liveUiOperation, uiErrorCode } from './liveUiRequests.js';
import { isPlainObject } from './values.js';

// Live voice accessor controller. The server owns the provider call, delegated
// reasoning and every data operation; this page owns only the microphone and
// speaker media, UI requests the server sends over the call's owner socket,
// and the displayed call state. Media is either WebRTC directly to the
// provider or PCM relayed through the server on the owner socket; the bound
// target decides (`live.status` -> `media`).

const STARTUP_TIMEOUT_MS = 45000;
// Stop keeps the socket and peer only to receive the final `closed` frame;
// the server waits up to 8 s for the provider to confirm the close.
const CLOSE_TIMEOUT_MS = 12000;
// The server keeps a call through a short owner-socket loss; reattach within it.
const SOCKET_REATTACH_WINDOW_MS = 8000;
const SOCKET_REATTACH_DELAY_MS = 500;
// The server sends a heartbeat at least every 25 s; a socket silent for
// longer than this is half-open and gets replaced.
const SOCKET_SILENCE_LIMIT_MS = 60000;
const SOCKET_WATCHDOG_INTERVAL_MS = 10000;
// Call endings the server names, as notices; others are a plain `ended`.
const ENDED_NOTICES = { hung_up: 'hung_up', idle: 'idle', expired: 'expired' };
function checkStatus(status) {
  if (status?.configured !== true) throw failure('not_configured');
  if (status.usable !== true)
    throw failure(
      status.reason === 'conversation_unavailable'
        ? status.reason
        : 'not_usable',
    );
}

export function createLiveVoiceState() {
  return {
    // off | connecting | live | closing
    phase: 'off',
    callId: null,
    muted: false,
    busy: false,
    activityLabel: null,
    // The assistant is silenced by the user; the call goes on.
    speakerMuted: false,
    // Epoch milliseconds: when the call went live, when the provider ends it,
    // and when the server ends an idle call; null when not known.
    liveSince: null,
    expiresAt: null,
    idleEndsAt: null,
    // Bounded transient captions: {seq, role: 'user'|'assistant', text, final}.
    captions: [],
    // What the operator did, oldest first, bounded: {seq, tool, ok,
    // arguments, result, links: [{ref, kind, label, agent_id?, session_id?,
    // generation_id?, terminal_id?}]}. Captions and actions share `seq`, their order of arrival.
    // Both stay after the call until the next start.
    actions: [],
    // The voice Session and either an ordinary Chat Session (work) or a
    // private backend Session. Kept after the call until the next start.
    sessions: { voice: null, backend: null, work: null },
    switching: false,
    // Last error code that ended a call; kept until the next start.
    error: '',
    // The call is held (microphone and assistant audio off) for something
    // else that uses the microphone, independent of the user's mute.
    held: false,
    reconnecting: false,
    closeReason: null,
    usage: null,
  };
}

// `uiActions` execute server UI requests:
// `open({view, agent_id?, session_id?, project_id?}, guard)` (false when not
// applied) and `terminalView({op, terminal_id?, group_id?}, guard)`.
// `guard.isCurrent()` turns false once the requesting call stops.
// `reportContext(context)` tells the running call what the app shows
// (`{view, selected_agent_id, selected_project_id, chat_session}`); the call
// sends it whenever its socket opens. `onNotice({code, severity, retryAfter?, announcements?})`
// reports errors ('error'/'warn') and call endings the user did not request
// ('info'). An optional `checkMicrophoneAccess()` runs before the microphone
// opens and resolves a notice code that ends the start, or null to continue.
// `wakePhrases()` returns the wake phrases that address other Agents during
// the call; they are sent with each start request.
export function createLiveVoice({
  state,
  api = defaultApi,
  mediaDevices = globalThis.navigator?.mediaDevices,
  checkMicrophoneAccess = null,
  wakePhrases = () => [],
  createPeer = () => new RTCPeerConnection(),
  audio = null,
  createAudio = createRelayAudio,
  uiActions = {},
  onActive = () => {},
  onNotice = () => {},
  now = () => Date.now(),
}) {
  // The current call attempt. Its identity is the generation token: every
  // asynchronous step re-checks it, so Stop or a newer call silences late work.
  let current = null;
  // What the app shows, as last reported; every owner socket receives it.
  let appContext = null;
  const isCurrent = (call) => call !== null && call === current;
  const notify = (code, severity, retryAfter) => {
    const notice = { code, severity };
    if (Number.isFinite(retryAfter) && retryAfter > 0)
      notice.retryAfter = Math.ceil(retryAfter);
    onNotice(notice);
  };

  const media = createCallMedia({
    state,
    api,
    mediaDevices,
    createPeer,
    audio,
    createAudio,
    wakePhrases,
    isCurrent,
    schedule,
    cancel,
    fail,
  });

  function schedule(call, callback, delay) {
    const timer = setTimeout(() => {
      call.timers.delete(timer);
      if (isCurrent(call)) callback();
    }, delay);
    call.timers.add(timer);
    return timer;
  }

  function cancel(call, timer) {
    if (!timer) return;
    clearTimeout(timer);
    call.timers.delete(timer);
  }

  function armStartupTimer(call) {
    cancel(call, call.startupTimer);
    call.startupTimer = schedule(
      call,
      () => fail(call, 'connection_timeout'),
      STARTUP_TIMEOUT_MS,
    );
  }

  function finish(call) {
    if (!isCurrent(call)) return;
    current = null;
    for (const timer of call.timers) clearTimeout(timer);
    call.timers.clear();
    media.releaseMedia(call);
    media.releasePeer(call);
    const { socket } = call;
    call.socket = null;
    socket?.close();
    call.holds.clear();
    Object.assign(state, {
      phase: 'off',
      callId: null,
      switching: false,
      muted: false,
      held: false,
      reconnecting: false,
      busy: false,
      activityLabel: null,
      speakerMuted: false,
      liveSince: null,
      expiresAt: null,
      idleEndsAt: null,
    });
    if (call.announcedActive) onActive(false);
  }

  // Ends the server call once. The server answers `stopping: false` for a call
  // it no longer holds; then no `closed` frame will follow.
  function requestStop(call) {
    if (call.stopRequested || !call.callId) return;
    call.stopRequested = true;
    const callId = call.callId;
    Promise.resolve()
      .then(() => api.stopLiveCall(callId))
      .then(
        (result) => {
          if (isCurrent(call) && result?.stopping !== true) finish(call);
        },
        () => {
          if (isCurrent(call)) finish(call);
        },
      );
  }

  function fail(call, code) {
    if (!isCurrent(call) || call.closing) return;
    state.error = code;
    notify(code, 'error');
    requestStop(call);
    finish(call);
  }

  // Microphone and speaker stop at once; socket and peer wait for `closed`,
  // which a lost socket or the close timeout stands in for.
  function beginClosing(call) {
    if (call.closing) return;
    call.closing = true;
    state.phase = 'closing';
    state.busy = false;
    state.idleEndsAt = null;
    media.releaseMedia(call);
    cancel(call, call.startupTimer);
    cancel(call, call.disconnectTimer);
    cancel(call, call.reattachTimer);
    schedule(call, () => applyClosed(call, {}), CLOSE_TIMEOUT_MS);
  }

  function attachSocket(call) {
    let connection = null;
    const owns = () => isCurrent(call) && call.socket === connection;
    try {
      connection = api.openLiveCallSocket(call.callId, {
        onOpen: () => {
          if (!owns()) return;
          cancel(call, call.reattachTimer);
          call.reattachTimer = null;
          call.socketHeardAt = now();
          sendContext(call);
          if (call.relay) {
            call.socket.sendJson({
              type: 'playback',
              ...call.playback,
              enabled: !media.silenced(call),
            });
            media.applyOutput(call);
            call.relay.report();
          }
        },
        onEvent: (frame) => {
          if (!owns()) return;
          call.socketHeardAt = now();
          handleFrame(frame, call);
        },
        onAudio: (frame) => {
          if (!owns()) return;
          call.socketHeardAt = now();
          if (!call.closing) call.relay?.play(frame);
        },
        onClose: (_event, outcome) => {
          if (owns()) socketLost(call, outcome);
        },
      });
    } catch {
      socketLost(call);
      return;
    }
    call.socket = connection;
    call.socketHeardAt = now();
    if (!call.socketWatchdog) watchSocket(call);
  }

  function sendContext(call) {
    if (appContext) call.socket?.sendJson({ type: 'context', ...appContext });
  }

  function reportContext(context) {
    appContext = isPlainObject(context) ? { ...context } : null;
    if (current) sendContext(current);
  }

  // A half-open socket delivers nothing, not even heartbeats: replace it.
  function watchSocket(call) {
    call.socketWatchdog = schedule(
      call,
      () => {
        const connection = call.socket;
        if (
          connection &&
          !call.closing &&
          now() - call.socketHeardAt >= SOCKET_SILENCE_LIMIT_MS
        ) {
          call.socket = null;
          connection.close();
          socketLost(call);
        }
        watchSocket(call);
      },
      SOCKET_WATCHDOG_INTERVAL_MS,
    );
  }

  // Only a lagging or dropped socket may reattach. The server closes it for
  // good once the call ended, when it no longer knows the call, when a newer
  // owner socket replaced this one, and when this page lost its access.
  function socketLost(call, outcome = 'lost') {
    call.socket = null;
    call.relay?.setEnabled(false);
    if (call.closing || outcome === 'ended') {
      applyClosed(call, {});
      return;
    }
    if (outcome === 'replaced') {
      state.closeReason = 'replaced';
      notify('replaced', 'info');
      finish(call);
      return;
    }
    if (outcome === 'unknown_call' || outcome === 'signed_out') {
      fail(call, call.reachedLive ? 'connection_lost' : 'connection_failed');
      return;
    }
    // One deadline covers all retries, including a stalled opening handshake
    // that delivers neither an open nor another close event.
    call.reattachTimer ??= schedule(
      call,
      () =>
        fail(call, call.reachedLive ? 'connection_lost' : 'connection_failed'),
      SOCKET_REATTACH_WINDOW_MS,
    );
    schedule(call, () => attachSocket(call), SOCKET_REATTACH_DELAY_MS);
  }

  function applyPhase(call, phase) {
    if (phase === 'live') {
      if (call.closing || call.reachedLive) return;
      call.reachedLive = true;
      cancel(call, call.startupTimer);
      state.phase = 'live';
      state.liveSince = now();
      call.announcedActive = true;
      onActive(true);
    } else if (phase === 'failed') {
      call.failed = true;
      beginClosing(call);
    } else if (phase === 'closing' || phase === 'closed') {
      beginClosing(call);
    }
  }

  // Seconds from now as epoch milliseconds; null for anything else.
  function deadline(seconds) {
    return Number.isFinite(seconds) && seconds >= 0
      ? now() + seconds * 1000
      : null;
  }

  function applyError(call, frame) {
    if (call.stopRequested) return;
    const code = isText(frame.code) ? frame.code : 'provider_error';
    if (frame.fatal !== true) {
      const announcements =
        code === 'notification_failed' && Array.isArray(frame.announcements)
          ? frame.announcements.filter(isText)
          : [];
      if (announcements.length)
        onNotice({ code, severity: 'warn', announcements });
      else notify(code, 'warn');
      return;
    }
    if (call.errorReported) return;
    call.errorReported = true;
    state.error = code;
    notify(code, 'error', frame.retry_after);
    beginClosing(call);
    requestStop(call);
  }

  function applyClosed(call, frame) {
    state.usage = isPlainObject(frame.usage) ? frame.usage : null;
    state.closeReason = isText(frame.reason) ? frame.reason : null;
    if (!call.stopRequested && !call.errorReported) {
      const notice = Object.hasOwn(ENDED_NOTICES, state.closeReason)
        ? ENDED_NOTICES[state.closeReason]
        : null;
      if (state.closeReason === 'replaced') notify('replaced', 'info');
      else if (notice) notify(notice, 'info');
      else if (call.failed || !call.reachedLive) {
        const code = call.failed ? 'call_failed' : 'connection_failed';
        state.error = code;
        notify(code, 'error');
      } else notify('ended', 'info');
    }
    finish(call);
  }

  function handleUiRequest(call, frame) {
    const requestId = frame.request_id;
    if (!isText(requestId) || call.requests.has(requestId)) return;
    call.requests.add(requestId);
    const answer = (outcome) => {
      // A stopped call has no server-side request left to answer.
      if (!isCurrent(call)) return;
      // Best effort: an unanswered request times out on the server, which
      // tells the voice Model the action's outcome is unknown.
      Promise.resolve()
        .then(() => api.sendLiveUiResult(call.callId, requestId, outcome))
        .catch(() => {});
    };
    if (call.closing) {
      answer({ error: 'call_closing' });
      return;
    }
    let operation;
    try {
      operation = liveUiOperation(uiActions, frame.action, frame.args, {
        isCurrent: () => isCurrent(call) && !call.closing,
      });
    } catch (error) {
      answer({ error: uiErrorCode(error) });
      return;
    }
    Promise.resolve()
      .then(operation)
      .then(
        (result) => answer({ result: isPlainObject(result) ? result : {} }),
        (error) => {
          if (!isCurrent(call)) return;
          answer({ error: uiErrorCode(error) });
          if (!call.closing) notify('ui_action_failed', 'warn');
        },
      );
  }

  function handleFrame(frame, call = current) {
    if (!isCurrent(call) || !isPlainObject(frame)) return;
    switch (frame.type) {
      case 'state':
        applyPhase(call, frame.phase);
        break;
      case 'caption':
        call.activity.applyCaption(frame);
        break;
      case 'activity':
        state.busy = frame.busy === true && !call.closing;
        state.activityLabel = isText(frame.label) ? frame.label : null;
        break;
      case 'playback_clear':
        // The user talks over the assistant: drop its queued speech at once.
        call.relay?.clear(frame.generation);
        break;
      case 'action':
        call.activity.applyAction(frame);
        break;
      case 'sessions':
        call.activity.applySessions(frame);
        break;
      case 'expiry':
        state.expiresAt = deadline(frame.seconds);
        break;
      case 'idle': {
        // A warning names when the call ends; `ends_in: null` withdraws it.
        const warned = state.idleEndsAt !== null;
        state.idleEndsAt = call.closing ? null : deadline(frame.ends_in);
        if (!warned && state.idleEndsAt !== null)
          notify('idle_warning', 'warn');
        break;
      }
      case 'error':
        applyError(call, frame);
        break;
      case 'connection': {
        if (call.closing || typeof frame.reconnecting !== 'boolean') break;
        if (state.reconnecting === frame.reconnecting) break;
        state.reconnecting = frame.reconnecting;
        if (frame.reconnecting) {
          hold('provider_connection');
          notify('reconnecting', 'warn');
        } else {
          release('provider_connection');
          notify('reconnected', 'info');
        }
        break;
      }
      case 'closed':
        applyClosed(call, frame);
        break;
      case 'ui_request':
        handleUiRequest(call, frame);
        break;
      default:
        // Frames added by newer servers are ignored.
        break;
    }
  }

  // An access check that fails does not block the call.
  async function microphoneAccessNotice() {
    if (typeof checkMicrophoneAccess !== 'function') return null;
    try {
      return (await checkMicrophoneAccess()) || null;
    } catch {
      return null;
    }
  }

  function abandonLateCall(result) {
    if (!isText(result?.call_id)) return;
    Promise.resolve()
      .then(() => api.stopLiveCall(result.call_id))
      .catch(() => {});
  }

  async function start(conversation = null) {
    if (current) return;
    const call = {
      // Keep the Chat selected at click time across permissions and retries.
      // The sidebar and Desktop requests leave selection to the server.
      destination: conversation ? { conversation: { ...conversation } } : {},
      callId: null,
      activity: createCallActivity(state),
      microphone: null,
      peer: null,
      channel: null,
      socket: null,
      relay: null,
      playback: { generation: 0, played_samples: 0, enabled: true },
      timers: new Set(),
      requests: new Set(),
      startupTimer: null,
      cancelIceGathering: null,
      disconnectTimer: null,
      reattachTimer: null,
      socketHeardAt: 0,
      socketWatchdog: null,

      closing: false,
      stopRequested: false,
      errorReported: false,
      failed: false,
      reachedLive: false,
      announcedActive: false,
      playing: false,
      outputMuted: false,
      // Hold count per reason; see hold().
      holds: new Map(),
    };
    current = call;
    Object.assign(state, createLiveVoiceState(), { phase: 'connecting' });
    armStartupTimer(call);
    try {
      let status = await api.getLiveVoiceStatus(call.destination);
      if (!isCurrent(call)) return;
      checkStatus(status);

      const blocked = await microphoneAccessNotice();
      if (!isCurrent(call)) return;
      if (blocked) throw failure(blocked);
      // A browser permission prompt can wait for the user indefinitely.
      cancel(call, call.startupTimer);
      call.startupTimer = null;
      const microphone = await media.openMicrophone();
      if (!isCurrent(call)) {
        stopTracks(microphone);
        return;
      }
      call.microphone = microphone;
      armStartupTimer(call);
      media.applyMicrophone(call);
      for (const track of microphone.getAudioTracks()) {
        track.addEventListener('ended', () => {
          if (isCurrent(call) && !call.closing)
            fail(call, 'microphone_unavailable');
        });
      }

      // The binding may change between status and start; the server then
      // answers `media_mismatch`. Fallbacks may also change the required media
      // before a call starts; re-prepare it once per new target, never a live call.
      const preparedTargets = new Set();
      for (let attempt = 1; ; attempt += 1) {
        const kind = mediaKind(status);
        const result = await media.request(call, kind);
        if (!isCurrent(call)) {
          abandonLateCall(result);
          return;
        }
        const identity = `${status.target ?? ''}:${kind}`;
        if (
          result?.error === 'media_mismatch' &&
          attempt < 9 &&
          !preparedTargets.has(identity)
        ) {
          preparedTargets.add(identity);
          media.resetTarget(call);
          status = await api.getLiveVoiceStatus(call.destination);
          if (!isCurrent(call)) return;
          checkStatus(status);
          continue;
        }
        if (result?.error)
          throw failure(isText(result.error) ? result.error : 'provider_error');
        if (!isText(result?.call_id)) throw failure('connection_failed');
        call.callId = result.call_id;
        state.callId = call.callId;
        // Attach immediately: the server buffers call updates only briefly.
        attachSocket(call);
        await media.connect(call, kind, result.media);
        return;
      }
    } catch (error) {
      fail(
        call,
        error instanceof LiveVoiceFailure ? error.code : 'connection_failed',
      );
    }
  }

  // Only a sessions event changes the displayed work Session. The user can
  // also switch by voice, and the reply may arrive after a newer switch.
  async function focus(conversation) {
    const call = current;
    if (
      !call?.reachedLive ||
      call.closing ||
      state.reconnecting ||
      !state.sessions.work ||
      state.switching
    )
      return;
    state.switching = true;
    try {
      const result = await api.focusLiveCall(call.callId, conversation);
      if (!isCurrent(call) || call.closing || result?.ok === true) return;
      const code = result?.error;
      notify(
        code === 'conversation_unavailable' || code === 'no_live_call'
          ? code
          : 'focus_failed',
        'warn',
      );
    } catch {
      if (isCurrent(call) && !call.closing) notify('focus_failed', 'warn');
    } finally {
      if (isCurrent(call)) state.switching = false;
    }
  }

  function stop() {
    const call = current;
    if (!call) return;
    // Still starting: a call created later is stopped when its start returns.
    if (!call.callId) {
      finish(call);
      return;
    }
    beginClosing(call);
    requestStop(call);
    // Between reattach attempts there is no socket left to await a close on.
    if (!call.socket) finish(call);
  }

  function mute(muted = !state.muted) {
    const call = current;
    if (!call || call.closing) return;
    state.muted = muted === true;
    media.applyMicrophone(call);
  }

  // Silence or restore the assistant; the microphone and the call go on.
  function muteSpeaker(muted = !state.speakerMuted) {
    const call = current;
    if (!call || call.closing) return;
    state.speakerMuted = muted === true;
    media.applyOutput(call);
  }

  // Keep a call the server warned about idling.
  function stay() {
    const call = current;
    if (!call || call.closing) return false;
    return call.socket?.sendJson?.({ type: 'stay' }) === true;
  }

  // Hold the running call for `reason`: the microphone stops sending and the
  // assistant goes silent (queued relay audio is dropped) until every hold of
  // every reason is released. Holds count per reason, are independent of the
  // user's mute and end with the call. Returns whether the hold was taken.
  function hold(reason) {
    const call = current;
    if (!call || call.closing || !isText(reason)) return false;
    const wasHeld = media.isHeld(call);
    call.holds.set(reason, (call.holds.get(reason) ?? 0) + 1);
    if (!wasHeld) {
      state.held = true;
      media.applyMicrophone(call);
      media.applyOutput(call);
    }
    return true;
  }

  function release(reason) {
    const call = current;
    const count = call?.holds.get(reason);
    if (!count) return;
    if (count > 1) {
      call.holds.set(reason, count - 1);
      return;
    }
    call.holds.delete(reason);
    if (media.isHeld(call)) return;
    state.held = false;
    media.applyMicrophone(call);
    media.applyOutput(call);
  }

  // Whether the current call is held for `reason`, or for any reason.
  function held(reason) {
    const call = current;
    if (!call) return false;
    return reason === undefined ? media.isHeld(call) : call.holds.has(reason);
  }

  function destroy() {
    const call = current;
    if (!call) return;
    requestStop(call);
    finish(call);
  }

  return {
    start,
    focus,
    stop,
    mute,
    muteSpeaker,
    stay,
    hold,
    release,
    held,
    reportContext,
    active: () => state.phase === 'live',

    destroy,
    handleFrame: (frame) => handleFrame(frame),
  };
}
