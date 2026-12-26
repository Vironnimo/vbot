// @vitest-environment jsdom
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { flushSync, mount, unmount } from 'svelte';
import { createSpeechAudio } from '../../lib/speechAudio.svelte.js';
import * as speechPlayback from '../../lib/speechPlayback.js';
import { reactiveProps } from './reactiveProps.support.svelte.js';
import { t } from '../../lib/i18n.js';

vi.mock(
  'svelte',
  async () => import('../../../node_modules/svelte/src/index-client.js'),
);
const { default: Host } = await import('./SpeechPlaybackHost.support.svelte');
let owner;
let component;
let play;
let streams;

function speechEvent(id = 'one', kind = 'speech_playback') {
  return {
    type: 'run_output',
    payload: {
      run_id: `run-${id}`,
      agent_id: `agent-${id}`,
      session_id: `session-${id}`,
      run_event_type: kind,
      output:
        kind === 'speech_playback'
          ? { tool_call_id: `call-${id}`, url: `/api/speech/playback/${id}` }
          : {
              tool_call: { id: `call-${id}`, name: 'generate_speech' },
              result: {
                ok: true,
                data: {
                  artifact: {
                    kind: 'speech',
                    url: `/api/speech/artifacts/${id}`,
                  },
                },
              },
            },
    },
  };
}
async function flush() {
  for (let i = 0; i < 5; i++) {
    await Promise.resolve();
    flushSync();
  }
}
beforeEach(() => {
  streams = [];
  vi.spyOn(HTMLMediaElement.prototype, 'load').mockImplementation(() => {});
  vi.spyOn(HTMLMediaElement.prototype, 'pause').mockImplementation(function () {
    this.dispatchEvent(new Event('pause'));
  });
  play = vi
    .spyOn(HTMLMediaElement.prototype, 'play')
    .mockImplementation(function () {
      this.dispatchEvent(new Event('play'));
      this.dispatchEvent(new Event('playing'));
      return Promise.resolve();
    });
  vi.spyOn(speechPlayback, 'createSpeechPlayback').mockImplementation(
    ({ onState }) => {
      const state = {
        paused: true,
        loading: false,
        currentTime: 0,
        duration: 0,
      };
      const report = (patch) => onState(Object.assign(state, patch));
      const stream = {
        report,
        play: vi.fn(() => report({ paused: false })),
        pause: vi.fn(() => report({ paused: true })),
        setVolume: vi.fn(),
        stop: vi.fn(),
      };
      streams.push(stream);
      return stream;
    },
  );
  owner = createSpeechAudio();
});
afterEach(async () => {
  if (component) await unmount(component);
  component = null;
  owner.destroy();
  document.body.innerHTML = '';
  vi.restoreAllMocks();
});

it('starts unseen Session speech, keeps it through navigation and shares controls without replay', async () => {
  const onOpenSession = vi.fn();
  const props = reactiveProps({ owner, visible: false, onOpenSession });
  component = mount(Host, { target: document.body, props });
  owner.handleServerEvent(speechEvent());
  await flush();
  expect(streams[0].play).toHaveBeenCalledOnce();
  expect(
    document.querySelector(`[aria-label="${t('audio.pause')}"]`),
  ).toBeTruthy();
  document.querySelector(`[aria-label="${t('audio.openSession')}"]`).click();
  expect(onOpenSession).toHaveBeenCalledWith(
    expect.objectContaining({ agentId: 'agent-one', sessionId: 'session-one' }),
  );

  streams[0].report({ currentTime: 4 });
  props.visible = true;
  await flush();
  expect(document.querySelector('.audio-player__time').textContent).toContain(
    '0:04',
  );
  expect(streams[0].stop).not.toHaveBeenCalled();
  document.querySelector(`[aria-label="${t('audio.pause')}"]`).click();
  await flush();
  expect(streams[0].pause).toHaveBeenCalledOnce();
  props.visible = false;
  await flush();
  document.querySelector(`[aria-label="${t('audio.play')}"]`).click();
  await flush();
  expect(streams[0].play).toHaveBeenCalledTimes(2);

  owner.handleServerEvent(speechEvent('one', 'tool_call_result'));
  owner.handleServerEvent(speechEvent()); // reconnect replay
  owner.handleServerEvent({
    type: 'run_completed',
    payload: { run_id: 'run-one' },
  });
  props.src = '/api/speech/artifacts/one';
  props.visible = true;
  await flush();
  expect(streams).toHaveLength(1);
  expect(streams[0].play).toHaveBeenCalledTimes(2);
  expect(streams[0].stop).not.toHaveBeenCalled();
  streams[0].report({ ended: true, paused: true, currentTime: 8, duration: 8 });
  await flush();
  expect(owner.active).toBeNull();
  expect(
    document.querySelector(`[aria-label="${t('audio.seek')}"]`).disabled,
  ).toBe(false);
  props.visible = false;
  await flush();
  props.visible = true;
  await flush();
  expect(document.querySelector('.audio-player__time').textContent).toContain(
    '0:08',
  );
  expect(play).not.toHaveBeenCalled();
});

it('ignores replay after eviction while keeping history playback available', () => {
  const first = speechEvent('0', 'tool_call_result');
  for (let i = 0; i <= 128; i++) {
    owner.handleServerEvent(speechEvent(String(i), 'tool_call_result'));
    owner.active.resource.audio.dispatchEvent(new Event('ended'));
  }
  const load = HTMLMediaElement.prototype.load;
  load.mockClear();
  owner.handleServerEvent(first);
  owner.handleServerEvent(speechEvent('0'));
  expect(owner.active).toBeNull();
  expect(owner.pending).toBe(0);
  expect(load).not.toHaveBeenCalled();
  expect(streams).toHaveLength(0);

  const resource = owner.acquire('run-0:call-0');
  resource.update({ src: first.payload.output.result.data.artifact.url });
  expect(load).toHaveBeenCalledOnce();
  owner.release('run-0:call-0');
});

it('plays simultaneous Session outputs in order and uses durable audio after waiting', async () => {
  const fileOnly = speechEvent('manual', 'tool_call_result');
  fileOnly.payload.output.result.data.artifact.autoplay = false;
  owner.handleServerEvent(fileOnly);
  expect(owner.active).toBeNull();
  owner.handleServerEvent(speechEvent('one'));
  owner.handleServerEvent(fileOnly);
  owner.handleServerEvent(speechEvent('two'));
  expect(streams[0].play).toHaveBeenCalledOnce();
  expect(streams[1].play).not.toHaveBeenCalled();
  expect(owner.pending).toBe(1);
  owner.handleServerEvent(speechEvent('two', 'tool_call_result'));
  expect(streams[1].stop).toHaveBeenCalledOnce();
  streams[0].report({ ended: true, paused: true, currentTime: 5, duration: 5 });
  await flush();
  expect(owner.active.sessionId).toBe('session-two');
  expect(owner.pending).toBe(0);
  expect(play).toHaveBeenCalledOnce();
  expect(play.mock.instances[0].getAttribute('src')).toBe(
    '/api/speech/artifacts/two',
  );
});

it.each(['file', 'stream'])(
  'ends loading when both speech sources fail (%s first)',
  async (first) => {
    owner.handleServerEvent(speechEvent());
    streams[0].report({ currentTime: 4 });
    owner.handleServerEvent(speechEvent('one', 'tool_call_result'));
    const { audio, state } = owner.active.resource;
    const failFile = () => audio.dispatchEvent(new Event('error'));
    if (first === 'file') {
      failFile();
      expect(state.streaming).toBe(true);
      expect(state.error).toBe('');
    }
    streams[0].report({ error: 'lost', paused: true, currentTime: 4 });
    if (first === 'stream') failFile();
    await flush();
    expect(state.error).toBe(t('audio.loadFailed'));
    expect(state.paused).toBe(true);
    expect(state.loading).toBe(false);
    expect(play).not.toHaveBeenCalled();
    owner.handleServerEvent(speechEvent('two'));
    expect(owner.active.sessionId).toBe('session-two');
    expect(owner.pending).toBe(0);
  },
);

it('continues from the last live position on a replacement for a failed file', async () => {
  owner.handleServerEvent(speechEvent());
  streams[0].report({ currentTime: 4 });
  owner.handleServerEvent(speechEvent('one', 'tool_call_result'));
  const resource = owner.active.resource;
  const { audio } = resource;
  audio.dispatchEvent(new Event('error'));
  resource.update({ src: '/api/speech/artifacts/replacement' });
  expect(streams[0].stop).not.toHaveBeenCalled();
  streams[0].report({ error: 'lost', paused: true, currentTime: 4 });
  expect(play).not.toHaveBeenCalled();
  audio.dispatchEvent(new Event('canplay'));
  audio.dispatchEvent(new Event('canplay'));
  await flush();
  expect(play).toHaveBeenCalledOnce();
  expect(audio.currentTime).toBe(4);
});

it('waits for files after two recovered streams, then tries live playback again', async () => {
  const now = vi.spyOn(Date, 'now').mockReturnValue(5000);
  for (const id of ['one', 'two']) {
    owner.handleServerEvent(speechEvent(id));
    streams
      .at(-1)
      .report({ error: 'lost stream', paused: true, currentTime: 3 });
    owner.handleServerEvent(speechEvent(id, 'tool_call_result'));
    const audio = owner.active.resource.audio;
    audio.dispatchEvent(new Event('canplay'));
    await flush();
    expect(audio.currentTime).toBe(3);
    audio.dispatchEvent(new Event('ended'));
  }
  owner.handleServerEvent(speechEvent('three'));
  expect(streams).toHaveLength(2);
  owner.handleServerEvent(speechEvent('three', 'tool_call_result'));
  owner.active.resource.audio.dispatchEvent(new Event('canplay'));
  await flush();
  expect(play.mock.instances.at(-1).getAttribute('src')).toBe(
    '/api/speech/artifacts/three',
  );
  now.mockReturnValue(5000 + 5 * 60_000);
  owner.handleServerEvent(speechEvent('four'));
  expect(streams).toHaveLength(3);
});

it('removes active and waiting speech on cancellation and ignores replay after it', async () => {
  owner.handleServerEvent(speechEvent());
  const second = speechEvent('two');
  second.payload.run_id = 'run-one';
  owner.handleServerEvent(second);
  owner.handleServerEvent({
    type: 'run_cancelled',
    payload: { run_id: 'run-one' },
  });
  owner.handleServerEvent(speechEvent('one', 'tool_call_result'));
  await flush();
  expect(owner.active).toBeNull();
  expect(owner.pending).toBe(0);
  expect(streams[0].stop).toHaveBeenCalledOnce();
  expect(streams[1].stop).toHaveBeenCalledOnce();
  expect(play).not.toHaveBeenCalled();
});

it.each(['run_failed', 'run_interrupted'])(
  'plays active and waiting speech to the end after %s',
  async (type) => {
    owner.handleServerEvent(speechEvent());
    const second = speechEvent('two');
    second.payload.run_id = 'run-one';
    owner.handleServerEvent(second);
    owner.handleServerEvent({ type, payload: { run_id: 'run-one' } });
    await flush();
    expect(streams[0].stop).not.toHaveBeenCalled();
    expect(owner.pending).toBe(1);
    streams[0].report({
      ended: true,
      paused: true,
      currentTime: 5,
      duration: 5,
    });
    await flush();
    expect(owner.active.key).toBe('run-one:call-two');
    expect(owner.pending).toBe(0);
    expect(streams[1].play).toHaveBeenCalled();
  },
);

it('keeps historical speech paused and stops all background speech from the shared control', async () => {
  component = mount(Host, {
    target: document.body,
    props: {
      owner,
      visible: true,
      src: '/api/speech/artifacts/one',
    },
  });
  await flush();
  expect(play).not.toHaveBeenCalled();
  await unmount(component);
  component = mount(Host, { target: document.body, props: { owner } });
  owner.handleServerEvent(speechEvent('two'));
  owner.handleServerEvent(speechEvent('three'));
  await flush();
  document.querySelector(`[aria-label="${t('audio.stopSpeech')}"]`).click();
  await flush();
  expect(owner.active).toBeNull();
  expect(owner.pending).toBe(0);
  expect(streams[0].stop).toHaveBeenCalledOnce();
  owner.handleServerEvent(speechEvent('three', 'tool_call_result'));
  expect(play).not.toHaveBeenCalled();
});

it('names the shown Session as the origin of speech replayed from history', async () => {
  component = mount(Host, {
    target: document.body,
    props: {
      owner,
      visible: true,
      src: '/api/speech/artifacts/one',
      origin: { agentId: 'agent-one', sessionId: 'session-one' },
    },
  });
  await flush();
  document.querySelector(`[aria-label="${t('audio.play')}"]`).click();
  await flush();
  expect(owner.active.agentId).toBe('agent-one');
  expect(owner.active.sessionId).toBe('session-one');
});

it('lets a fresh speech take over from one the user paused part of the way', async () => {
  owner.handleServerEvent(speechEvent('one'));
  streams[0].report({ paused: true, currentTime: 2, duration: 5 });
  owner.handleServerEvent(speechEvent('two'));
  await flush();
  expect(owner.active.sessionId).toBe('session-two');
  expect(owner.pending).toBe(0);
  expect(streams[1].play).toHaveBeenCalledOnce();
  expect(streams[0].stop).not.toHaveBeenCalled();
});

it('releases speech on a server replacement and on App teardown', () => {
  owner.handleServerEvent({ type: 'connection_ready', epoch: 'first' });
  owner.handleServerEvent(speechEvent());
  owner.handleServerEvent({ type: 'connection_ready', epoch: 'second' });
  expect(streams[0].stop).toHaveBeenCalledOnce();
  expect(owner.active).toBeNull();
  owner.handleServerEvent(speechEvent('two'));
  owner.destroy();
  expect(streams[1].stop).toHaveBeenCalledOnce();
  expect(owner.active).toBeNull();
});

it('keeps a failed background output visible for retry without starting the waiting output', async () => {
  play.mockRejectedValueOnce(new Error('Audio output unavailable'));
  component = mount(Host, { target: document.body, props: { owner } });
  owner.handleServerEvent(speechEvent('one', 'tool_call_result'));
  owner.handleServerEvent(speechEvent('two', 'tool_call_result'));
  await flush();
  expect(document.body.textContent).toContain(t('audio.playFailed'));
  expect(owner.active.sessionId).toBe('session-one');
  expect(owner.pending).toBe(1);
  expect(play).toHaveBeenCalledOnce();
  document.querySelector(`[aria-label="${t('audio.play')}"]`).click();
  await flush();
  expect(document.body.textContent).not.toContain(t('audio.playFailed'));
  expect(play).toHaveBeenCalledTimes(2);
  owner.active.resource.audio.dispatchEvent(new Event('ended'));
  await flush();
  expect(owner.active.sessionId).toBe('session-two');
  expect(owner.pending).toBe(0);
  expect(play).toHaveBeenCalledTimes(3);
});
