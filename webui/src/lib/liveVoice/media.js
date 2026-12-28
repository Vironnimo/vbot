import { isRelayAudioFormat } from '../liveAudio.js';
import { isText } from './activity.js';

// Non-trickle ICE: wait for complete gathering, then offer whatever candidates
// exist. The provider answers with its own reachable candidates, so a slow
// local interface must not block the call.
const ICE_GATHERING_TIMEOUT_MS = 5000;
const PEER_DISCONNECT_GRACE_MS = 5000;
const MICROPHONE_CONSTRAINTS = Object.freeze({
  audio: {
    echoCancellation: true,
    noiseSuppression: true,
    autoGainControl: true,
  },
});
const MEDIA_WEBRTC = 'webrtc';
const MEDIA_RELAY = 'relay';

export class LiveVoiceFailure extends Error {
  constructor(code) {
    super(code);
    this.name = 'LiveVoiceFailure';
    this.code = code;
  }
}

export const failure = (code) => new LiveVoiceFailure(code);
export function stopTracks(stream) {
  for (const track of stream?.getTracks?.() ?? []) {
    track.enabled = false;
    track.stop();
  }
}

export const mediaKind = (status) =>
  status?.media === MEDIA_RELAY ? MEDIA_RELAY : MEDIA_WEBRTC;

// Relay playback is not a WebRTC track, so its echo is cancelled against the
// device output where the browser supports that ("all", Chrome 141+). Best
// effort: the regular echo cancellation stays when it is unavailable.
async function cancelEchoOfAllOutput(microphone) {
  for (const track of microphone.getAudioTracks?.() ?? []) {
    const supported = track.getCapabilities?.()?.echoCancellation;
    if (!Array.isArray(supported) || !supported.includes('all')) continue;
    try {
      await track.applyConstraints({
        ...MICROPHONE_CONSTRAINTS.audio,
        echoCancellation: 'all',
      });
    } catch {
      // Keep the default echo cancellation.
    }
  }
}

function waitForIceGathering(call, peer) {
  if (peer.iceGatheringState === 'complete') return Promise.resolve();
  return new Promise((resolve) => {
    const done = () => {
      call.cancelIceGathering = null;
      clearTimeout(timer);
      peer.removeEventListener('icegatheringstatechange', check);
      resolve();
    };
    const check = () => {
      if (peer.iceGatheringState === 'complete') done();
    };
    const timer = setTimeout(done, ICE_GATHERING_TIMEOUT_MS);
    call.cancelIceGathering = done;
    peer.addEventListener('icegatheringstatechange', check);
  });
}

// A call may change media before the server starts it. Keep the microphone
// across attempts and discard peer or relay resources from the old target.
export function createCallMedia({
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
}) {
  function releaseRelayAudio(call) {
    const relay = call.relay;
    call.relay = null;
    relay?.close();
  }

  function releaseMedia(call) {
    stopTracks(call.microphone);
    call.microphone = null;
    releaseRelayAudio(call);
    if (call.playing && audio) {
      audio.pause?.();
      audio.srcObject = null;
    }
    call.playing = false;
    if (call.outputMuted && audio) audio.muted = false;
    call.outputMuted = false;
  }

  const isHeld = (call) => call.holds.size > 0;
  const microphoneEnabled = (call) => !state.muted && !isHeld(call);

  // The microphone sends only while neither the user nor a hold mutes it.
  function applyMicrophone(call) {
    const enabled = microphoneEnabled(call);
    for (const track of call.microphone?.getAudioTracks?.() ?? [])
      track.enabled = enabled;
  }

  const silenced = (call) => isHeld(call) || state.speakerMuted;

  // Relay mute clears inside the worklet, which reports exactly what rendered
  // before the clear. WebRTC plays through the audio element.
  function applyOutput(call) {
    const muted = silenced(call);
    call.relay?.setEnabled(!muted && call.socket !== null);
    if (!audio || call.outputMuted === muted) return;
    call.outputMuted = muted;
    audio.muted = muted;
  }

  function releasePeer(call) {
    const { channel, peer } = call;
    call.cancelIceGathering?.();
    cancel(call, call.disconnectTimer);
    call.disconnectTimer = null;
    call.channel = null;
    call.peer = null;
    channel?.close();
    peer?.close();
  }

  function wirePeer(call, peer) {
    const ownsMedia = () =>
      isCurrent(call) && call.peer === peer && !call.closing;
    const playbackFailed = (error) => {
      if (ownsMedia() && error?.name !== 'AbortError')
        fail(call, 'playback_blocked');
    };
    peer.addEventListener('track', (event) => {
      if (!ownsMedia() || !audio) return;
      audio.srcObject = event.streams?.[0] ?? new MediaStream([event.track]);
      call.playing = true;
      applyOutput(call);
      let playback;
      try {
        playback = audio.play();
      } catch (error) {
        playbackFailed(error);
        return;
      }
      playback?.catch?.(playbackFailed);
    });
    peer.addEventListener('connectionstatechange', () => {
      if (!ownsMedia()) return;
      const connectionState = peer.connectionState;
      if (connectionState === 'connected') {
        cancel(call, call.disconnectTimer);
        call.disconnectTimer = null;
      } else if (connectionState === 'failed' || connectionState === 'closed') {
        fail(call, call.reachedLive ? 'connection_lost' : 'connection_failed');
      } else if (connectionState === 'disconnected' && !call.disconnectTimer) {
        call.disconnectTimer = schedule(
          call,
          () => fail(call, 'connection_lost'),
          PEER_DISCONNECT_GRACE_MS,
        );
      }
    });
  }

  async function openMicrophone() {
    if (typeof mediaDevices?.getUserMedia !== 'function')
      throw failure('microphone_unavailable');
    try {
      return await mediaDevices.getUserMedia(MICROPHONE_CONSTRAINTS);
    } catch (error) {
      throw failure(
        error?.name === 'NotAllowedError' || error?.name === 'SecurityError'
          ? 'microphone_denied'
          : 'microphone_unavailable',
      );
    }
  }

  // WebRTC media: the offer goes to the server, the provider's answer comes
  // back with the call.
  async function requestWebrtcCall(call) {
    const peer = createPeer();
    call.peer = peer;
    wirePeer(call, peer);
    for (const track of call.microphone.getAudioTracks()) {
      peer.addTrack(track, call.microphone);
    }
    // The provider expects this channel in the offer. Its events duplicate
    // what the server already receives, so the page ignores them.
    call.channel = peer.createDataChannel('oai-events');
    const offer = await peer.createOffer();
    if (!isCurrent(call)) return null;
    await peer.setLocalDescription(offer);
    if (!isCurrent(call)) return null;
    await waitForIceGathering(call, peer);
    if (!isCurrent(call)) return null;
    return api.startLiveCall({
      ...call.destination,
      media: MEDIA_WEBRTC,
      sdp: peer.localDescription.sdp,
      wakePhrases: currentWakePhrases(),
    });
  }

  async function connectWebrtc(call, media) {
    if (media?.type !== MEDIA_WEBRTC || !isText(media.sdp))
      throw failure('connection_failed');
    await call.peer.setRemoteDescription({ type: 'answer', sdp: media.sdp });
  }

  // Relay media: capture and playback run before the call exists, so an
  // unsupported browser or blocked audio fails without a provider call.
  async function requestRelayCall(call) {
    await cancelEchoOfAllOutput(call.microphone);
    if (!isCurrent(call)) return null;
    let relay;
    try {
      relay = await createAudio({
        microphone: call.microphone,
        onFrame: (pcm) => {
          if (call.relay === relay) sendAudio(call, pcm);
        },
        onPlayback: (report) => {
          if (!isCurrent(call) || call.relay !== relay || call.closing) return;
          const { generation, played_samples, enabled } = report;
          call.playback = { generation, played_samples, enabled };
          call.socket?.sendJson({ type: 'playback', ...report });
        },
      });
    } catch (error) {
      throw failure(isText(error?.code) ? error.code : 'audio_unsupported');
    }
    if (!isCurrent(call)) {
      relay.close();
      return null;
    }
    call.relay = relay;
    applyOutput(call);
    return api.startLiveCall({
      ...call.destination,
      media: MEDIA_RELAY,
      wakePhrases: currentWakePhrases(),
    });
  }

  function connectRelay(_call, media) {
    if (media?.type !== MEDIA_RELAY || !isRelayAudioFormat(media.audio))
      throw failure('connection_failed');
  }

  // Microphone audio flows only while the call is live; the server drops
  // earlier audio anyway.
  function sendAudio(call, pcm) {
    if (!isCurrent(call) || !call.reachedLive || call.closing) return;
    // A worklet frame may already be queued when the microphone track is
    // disabled. Keep sending silence for the provider's speech detector.
    call.socket?.sendAudio?.(
      microphoneEnabled(call) ? pcm : new ArrayBuffer(pcm.byteLength),
    );
  }

  function currentWakePhrases() {
    try {
      const phrases = wakePhrases();
      return Array.isArray(phrases) ? phrases : [];
    } catch {
      return [];
    }
  }

  function resetTarget(call) {
    releasePeer(call);
    releaseRelayAudio(call);
  }

  function request(call, kind) {
    return kind === MEDIA_RELAY
      ? requestRelayCall(call)
      : requestWebrtcCall(call);
  }

  function connect(call, kind, media) {
    return kind === MEDIA_RELAY
      ? connectRelay(call, media)
      : connectWebrtc(call, media);
  }

  return {
    openMicrophone,
    applyMicrophone,
    applyOutput,
    silenced,
    isHeld,
    request,
    connect,
    resetTarget,
    releaseMedia,
    releasePeer,
  };
}
