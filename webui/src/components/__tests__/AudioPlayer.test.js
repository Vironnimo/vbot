// @vitest-environment jsdom
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { flushSync, mount, unmount } from 'svelte';
import {
  appendRunEvent,
  createChatState,
  ensureSessionState,
  loadHistory,
  startRun,
  visibleTimelineItemsForRender,
} from '../../lib/chatState.js';
import { applyTimelineEvent } from '../../lib/chatTimeline.js';
import { t } from '../../lib/i18n.js';
import { reactiveProps } from './reactiveProps.support.svelte.js';
import {
  assistantRun,
  messageItem,
  outputItem,
  reasoningItem,
  toolItem,
} from './timelineItems.support.js';
import * as speechPlayback from '../../lib/speechPlayback.js';

vi.mock(
  'svelte',
  async () => import('../../../node_modules/svelte/src/index-client.js'),
);
const { default: AudioPlayer } = await import('../ui/AudioPlayer.svelte');
const { default: ChatAssistantRun } =
  await import('../chat/ChatAssistantRun.svelte');
const { default: ChatTimelineEntry } =
  await import('../chat/ChatTimelineEntry.svelte');
const { default: ChatTimelineHost } =
  await import('./ChatTimelineHost.support.svelte');
let components = [];
let play;
let pause;
let load;

beforeEach(() => {
  play = vi
    .spyOn(HTMLMediaElement.prototype, 'play')
    .mockImplementation(function () {
      Object.defineProperty(this, 'paused', {
        configurable: true,
        value: false,
      });
      this.dispatchEvent(new Event('play'));
      this.dispatchEvent(new Event('playing'));
      return Promise.resolve();
    });
  pause = vi
    .spyOn(HTMLMediaElement.prototype, 'pause')
    .mockImplementation(function () {
      Object.defineProperty(this, 'paused', {
        configurable: true,
        value: true,
      });
      this.dispatchEvent(new Event('pause'));
    });
  load = vi
    .spyOn(HTMLMediaElement.prototype, 'load')
    .mockImplementation(() => {});
});
afterEach(async () => {
  for (const component of components) await unmount(component);
  components = [];
  document.body.innerHTML = '';
  vi.restoreAllMocks();
});
async function flush() {
  for (let i = 0; i < 5; i++) {
    await Promise.resolve();
    flushSync();
  }
}
function render(props = {}, Component = AudioPlayer) {
  const component = mount(Component, { target: document.body, props });
  components.push(component);
  flushSync();
  return component;
}
function control(key, root = document) {
  return root.querySelector(`[aria-label="${t(key)}"]`);
}
function ready(audio = document.querySelector('audio'), seconds = 125) {
  Object.defineProperty(audio, 'duration', {
    configurable: true,
    value: seconds,
  });
  audio.dispatchEvent(new Event('loadedmetadata'));
  audio.dispatchEvent(new Event('canplay'));
  flushSync();
  return audio;
}

it('keeps native chrome hidden and plays, pauses, seeks and replays through media state', async () => {
  render({ src: '/test.wav' });
  const audio = ready();
  expect(audio.controls).toBe(false);
  expect(play).not.toHaveBeenCalled();
  control('audio.play').click();
  await flush();
  expect(control('audio.pause')).toBeTruthy();
  const seek = control('audio.seek');
  seek.value = '65';
  seek.dispatchEvent(new Event('input', { bubbles: true }));
  await flush();
  expect(audio.currentTime).toBe(65);
  expect(seek.getAttribute('aria-valuetext')).toBe('1:05 of 2:05');
  control('audio.pause').click();
  await flush();
  audio.dispatchEvent(new Event('canplay'));
  await flush();
  expect(play).toHaveBeenCalledTimes(1);
  expect(control('audio.play')).toBeTruthy();
  Object.defineProperty(audio, 'ended', { configurable: true, value: true });
  audio.dispatchEvent(new Event('ended'));
  control('audio.play').click();
  await flush();
  expect(audio.currentTime).toBe(0);
  expect(play).toHaveBeenCalledTimes(2);
});

it('attempts autoplay only once and respects a pause after subsequent canplay events', async () => {
  render({ src: '/test.wav', autoplay: true });
  const audio = ready();
  await flush();
  control('audio.pause').click();
  await flush();
  audio.dispatchEvent(new Event('canplay'));
  audio.dispatchEvent(new Event('canplay'));
  await flush();
  expect(play).toHaveBeenCalledTimes(1);
  expect(control('audio.play')).toBeTruthy();
});

it('leaves blocked autoplay playable and exposes actual load failures with retry', async () => {
  play.mockRejectedValueOnce(new DOMException('blocked', 'NotAllowedError'));
  render({ src: '/test.wav', autoplay: true });
  const audio = ready();
  await flush();
  expect(document.querySelector('[role="alert"]')).toBeNull();
  expect(control('audio.play')).toBeTruthy();
  Object.defineProperty(audio, 'error', {
    configurable: true,
    value: { code: 4 },
  });
  audio.dispatchEvent(new Event('error'));
  await flush();
  expect(document.querySelector('[role="alert"]')).toBeTruthy();
  expect(control('audio.seek').disabled).toBe(true);
  const previousLoads = load.mock.calls.length;
  control('audio.play').click();
  await flush();
  expect(load.mock.calls.length).toBe(previousLoads + 1);
  expect(control('audio.pause')).toBeTruthy();
});

it('shows manual playback failures and ignores old failures after replacing a source', async () => {
  play.mockRejectedValueOnce(
    new DOMException('unsupported', 'NotSupportedError'),
  );
  const props = reactiveProps({ src: '/first.wav' });
  render(props);
  ready();
  control('audio.play').click();
  await flush();
  expect(document.querySelector('[role="alert"]')).toBeTruthy();
  let reject;
  play.mockImplementationOnce(
    () =>
      new Promise((_, fail) => {
        reject = fail;
      }),
  );
  control('audio.play').click();
  await flush();
  props.src = '/second.wav';
  await flush();
  reject(new DOMException('late failure', 'NotSupportedError'));
  await flush();
  expect(document.querySelector('audio').getAttribute('src')).toBe(
    '/second.wav',
  );
  expect(document.querySelector('[role="alert"]')).toBeNull();
  expect(control('audio.seek').disabled).toBe(true);
});

it('supports volume, mute, zero-volume recovery, speed selection and download', async () => {
  render({ src: '/test.wav' });
  const audio = ready();
  const slider = control('audio.volume');
  slider.value = '0.4';
  slider.dispatchEvent(new Event('input', { bubbles: true }));
  await flush();
  expect(audio.volume).toBe(0.4);
  control('audio.mute').click();
  await flush();
  expect(audio.muted).toBe(true);
  control('audio.unmute').click();
  await flush();
  expect(audio.volume).toBe(0.4);
  slider.value = '0';
  slider.dispatchEvent(new Event('input', { bubbles: true }));
  await flush();
  control('audio.unmute').click();
  await flush();
  expect(audio.volume).toBe(1);
  control('audio.speed').click();
  await flush();
  [...document.querySelectorAll('[role="option"]')]
    .find((node) => node.textContent.trim() === '1.5×')
    .click();
  await flush();
  expect(audio.playbackRate).toBe(1.5);
  const click = vi
    .spyOn(HTMLAnchorElement.prototype, 'click')
    .mockImplementation(function () {
      expect(this.getAttribute('href')).toBe('/test.wav');
      expect(this.hasAttribute('download')).toBe(true);
    });
  control('audio.download').click();
  expect(click).toHaveBeenCalledOnce();
});

it('keeps unknown and nonfinite durations out of the seek range', async () => {
  render({ src: '/test.wav' });
  const audio = ready(undefined, Infinity);
  expect(control('audio.seek').disabled).toBe(true);
  expect(document.body.textContent).not.toMatch(/NaN|Infinity/);
  ready(audio, 3661);
  expect(control('audio.seek').max).toBe('3661');
  expect(control('audio.seek').getAttribute('aria-valuetext')).toBe(
    '0:00 of 1:01:01',
  );
});

it('pauses the previous player and releases its media and listener on unmount', async () => {
  const removeListener = vi.spyOn(document, 'removeEventListener');
  const first = render({ src: '/first.wav' });
  render({ src: '/second.wav' });
  const players = document.querySelectorAll('.audio-player');
  const audios = document.querySelectorAll('audio');
  ready(audios[0]);
  ready(audios[1]);
  control('audio.play', players[0]).click();
  await flush();
  control('audio.play', players[1]).click();
  await flush();
  expect(control('audio.play', players[0])).toBeTruthy();
  expect(control('audio.pause', players[1])).toBeTruthy();
  const previousPauses = pause.mock.calls.length;
  await unmount(first);
  components.shift();
  expect(pause.mock.calls.length).toBeGreaterThan(previousPauses);
  expect(audios[0].hasAttribute('src')).toBe(false);
  expect(removeListener).toHaveBeenCalledWith(
    'vbot-audio-play',
    expect.any(Function),
  );
});

it.each([
  ['run', true],
  ['event', true],
  ['run', false],
  ['event', false],
])(
  'renders the %s Chat player with automatic playback %s',
  async (kind, autoplay) => {
    const artifact = { kind: 'speech', url: '/chat.wav' };
    if (!autoplay) artifact.autoplay = false;
    const result = {
      ok: true,
      data: { artifact },
    };
    const toolCall = {
      id: 'call-speech',
      name: 'generate_speech',
      arguments: { text: 'test-owned speech' },
    };
    const event = {
      type: 'tool_call_result',
      payload: { tool_call: toolCall, result },
    };
    const item =
      kind === 'run'
        ? {
            type: 'assistant_run',
            id: 'run-speech',
            runId: 'run-speech',
            source: 'live',
            status: 'completed',
            items: [
              {
                ...toolCall,
                type: 'tool_call',
                toolCallId: toolCall.id,
                status: 'success',
                result,
                finished: true,
              },
            ],
          }
        : { type: 'event', id: 'event-speech', event };
    render({ item }, kind === 'run' ? ChatAssistantRun : ChatTimelineEntry);
    const audio = document.querySelector('audio');
    expect(audio?.getAttribute('src')).toBe('/chat.wav');
    expect(audio.controls).toBe(false);
    ready(audio);
    await flush();
    if (!autoplay) {
      expect(play).not.toHaveBeenCalled();
      control('audio.play').click();
      await flush();
    }
    expect(control('audio.pause')).toBeTruthy();
    expect(control('audio.download')).toBeTruthy();
  },
);

it.each(['completed', 'failed'])(
  'restores a paused, playable player for speech read back from a %s Run',
  async (status) => {
    // The server projects the persisted Tool result into a completed Run.
    const url = '/api/speech/artifacts/aud_history';
    const envelope = {
      ok: true,
      error: null,
      data: { artifact: { media_type: 'audio/wav', size_bytes: 24 } },
      artifacts: [{ id: 'aud_history', kind: 'speech', url }],
    };
    const sessionState = ensureSessionState(
      createChatState(),
      'alpha',
      'session-speech',
    );
    loadHistory(
      sessionState,
      [
        { id: 'user-one', role: 'user', content: 'Read it aloud' },
        {
          id: 'assistant-one',
          role: 'assistant',
          tool_calls: [
            {
              id: 'call-speech',
              name: 'generate_speech',
              arguments: { text: 'test-owned speech' },
            },
          ],
        },
        {
          id: 'tool-one',
          role: 'tool',
          tool_call_id: 'call-speech',
          name: 'generate_speech',
          content: JSON.stringify(envelope),
        },
        { id: 'assistant-two', role: 'assistant', content: 'Spoken.' },
      ].map((message, index) => ({
        ...message,
        history_run_id: 'run-speech',
        history_sequence: index + 1,
      })),
      {
        items: [
          assistantRun(
            'run-speech',
            [
              toolItem({
                id: 'call-speech',
                name: 'generate_speech',
                arguments: { text: 'test-owned speech' },
                result: envelope,
              }),
              outputItem('Spoken.'),
            ],
            { status, source: 'history' },
          ),
        ],
      },
    );
    const item = visibleTimelineItemsForRender(sessionState).find(
      (entry) => entry.type === 'assistant_run',
    );
    render({ item }, ChatAssistantRun);
    const player = document.querySelector(
      `[role="group"][aria-label="${t('audio.label')}"]`,
    );
    const audio = player?.querySelector('audio');
    expect(audio?.getAttribute('src')).toBe(url);
    ready(audio);
    await flush();
    expect(play).not.toHaveBeenCalled();
    control('audio.play', player).click();
    await flush();
    expect(play).toHaveBeenCalledOnce();
  },
);

it('keeps a requested automatic start when autoplay is withdrawn before the audio can play', async () => {
  const props = reactiveProps({ src: '/test.wav', autoplay: true });
  render(props);
  props.autoplay = false;
  await flush();
  ready();
  await flush();
  expect(play).toHaveBeenCalledTimes(1);
  expect(control('audio.pause')).toBeTruthy();
});

it('keeps successive speech players visible and independent as compact Working groups grow', async () => {
  const streams = [];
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
  const work = (id) => [
    reasoningItem('Prepare speech.', { id: `thinking-${id}` }),
    toolItem({ id: `read-${id}`, result: { ok: true, data: {} } }),
  ];
  const speech = (id, fields = {}) =>
    toolItem({ id, name: 'generate_speech', ...fields });
  const props = reactiveProps({
    item: assistantRun('run-speech', [...work('first'), speech('first')]),
    chatWorkingMode: 'compact',
  });
  render(props, ChatAssistantRun);
  // The call is outside Working even before its playback URL arrives.
  const firstRow = document.querySelector('.tool-event');
  expect(firstRow).not.toBeNull();
  expect(firstRow.closest('.working-block')).toBeNull();

  const first = speech('first', {
    speechPlayback: '/api/speech/playback/first',
  });
  props.item = assistantRun('run-speech', [...work('first'), first]);
  await flush();
  expect(document.querySelector('.tool-event')).toBe(firstRow);
  const firstPlayer = document.querySelector('.audio-player');
  const firstAudio = firstPlayer.querySelector('audio');
  streams[0].report({ currentTime: 2 });
  await flush();

  const second = speech('second', {
    speechPlayback: '/api/speech/playback/second',
  });
  props.item = assistantRun('run-speech', [
    ...work('first'),
    first,
    ...work('second'),
    second,
  ]);
  await flush();
  const players = [...document.querySelectorAll('.audio-player')];
  expect(players).toHaveLength(2);
  expect(players[0]).toBe(firstPlayer);
  expect(players[0].querySelector('audio')).toBe(firstAudio);
  for (const player of players) expect(player.closest('details')).toBeNull();
  expect(control('audio.play', players[0])).toBeTruthy();
  expect(control('audio.pause', players[1])).toBeTruthy();
  streams[1].report({ currentTime: 4 });
  await flush();
  expect(
    players.map(
      (player) => player.querySelector('.audio-player__time span').textContent,
    ),
  ).toEqual(['0:02', '0:04']);

  const completed = [first, second].map((tool, index) => {
    streams[index].report({
      paused: true,
      ended: true,
      currentTime: 6,
      duration: 6,
    });
    return speech(tool.id, {
      status: 'success',
      result: {
        ok: true,
        data: {
          artifact: { kind: 'speech', url: `/api/speech/artifacts/${tool.id}` },
        },
      },
    });
  });
  props.item = assistantRun('run-speech', [
    ...work('first'),
    completed[0],
    ...work('second'),
    completed[1],
    ...work('after'),
  ]);
  await flush();
  expect([...document.querySelectorAll('.audio-player')]).toEqual(players);
  for (const [index, player] of players.entries()) {
    expect(player.closest('details')).toBeNull();
    expect(player.querySelector('audio').getAttribute('src')).toBe(
      `/api/speech/artifacts/${completed[index].id}`,
    );
    expect(control('audio.seek', player).disabled).toBe(false);
    expect(streams[index].play).toHaveBeenCalledOnce();
    expect(streams[index].stop).not.toHaveBeenCalled();
  }
});

it.each([false, true])(
  'keeps speech visible beside closed Working groups through History handoff (early streaming: %s)',
  async (early) => {
    const stream = {
      play: vi.fn(),
      pause: vi.fn(),
      setVolume: vi.fn(),
      stop: vi.fn(),
    };
    if (early)
      vi.spyOn(speechPlayback, 'createSpeechPlayback').mockImplementation(
        ({ onState }) => {
          stream.play.mockImplementation(() =>
            onState({
              paused: false,
              loading: false,
              currentTime: 0.1,
              duration: 0,
            }),
          );
          return stream;
        },
      );
    const url = '/api/speech/artifacts/aud_live';
    const envelope = {
      ok: true,
      error: null,
      data: { artifact: { id: 'aud_live', kind: 'speech', url } },
      artifacts: [],
    };
    const toolCall = {
      id: 'call-speech',
      name: 'generate_speech',
      arguments: { text: 'test-owned speech' },
    };
    const messages = [
      { id: 'user-one', role: 'user', content: 'Read it aloud' },
      {
        id: 'assistant-one',
        role: 'assistant',
        reasoning: 'Read it aloud.',
        tool_calls: [toolCall],
      },
      {
        id: 'tool-one',
        role: 'tool',
        tool_call_id: toolCall.id,
        name: toolCall.name,
        content: JSON.stringify(envelope),
      },
      { id: 'assistant-two', role: 'assistant', content: 'Spoken.' },
    ];
    const props = reactiveProps({
      sessionState: ensureSessionState(
        createChatState(),
        'alpha',
        'session-speech-handoff',
      ),
      agentName: 'Alpha',
      chatWorkingMode: 'compact',
    });
    const { sessionState } = props;
    const completedTool = toolItem({ ...toolCall, result: envelope });
    const timelineItems = (speech, outputs = [], options = {}) => [
      messageItem(messages[0], { runId: 'run-speech' }),
      assistantRun(
        'run-speech',
        [
          reasoningItem(messages[1].reasoning),
          toolItem({ id: 'call-read', result: { ok: true, data: {} } }),
          speech,
          ...outputs,
        ],
        options,
      ),
    ];
    startRun(sessionState, { run_id: 'run-speech', status: 'running' });
    applyTimelineEvent(sessionState, 'timeline_snapshot', {
      run_id: 'run-speech',
      sequence: 1,
      items: timelineItems(
        early
          ? toolItem({
              ...toolCall,
              speechPlayback: '/api/speech/playback/early',
            })
          : completedTool,
      ),
    });
    render(props, ChatTimelineHost);
    const working = document.querySelector('.working-block');
    expect(working.open).toBe(false);
    expect(working.querySelector('.reasoning-block')).toBeNull();
    const audio = document.querySelector('audio');
    expect(audio.closest('details')).toBeNull();
    if (!early) {
      expect(audio?.getAttribute('src')).toBe(url);
      ready(audio);
    }
    await flush();
    expect(play).toHaveBeenCalledTimes(early ? 0 : 1);
    const pausesWhilePlaying = pause.mock.calls.length;

    for (const open of [true, false]) {
      working.open = open;
      working.dispatchEvent(new Event('toggle'));
      await flush();
      expect(document.querySelector('audio')).toBe(audio);
      expect(audio.closest('details')).toBeNull();
    }

    if (early) {
      // History may contain the final Tool result before SSE delivers it.
      loadHistory(
        sessionState,
        messages.slice(0, 3).map((message, index) => ({
          ...message,
          history_run_id: 'run-speech',
          history_sequence: index + 1,
        })),
        {
          items: timelineItems(completedTool),
          activeRunId: 'run-speech',
          timelineSequence: 2,
        },
      );
      await flush();
      expect(document.querySelector('audio')).toBe(audio);
      expect(audio.getAttribute('src')).toBe(url);
      expect(stream.stop).not.toHaveBeenCalled();
    }

    applyTimelineEvent(sessionState, 'timeline_snapshot', {
      run_id: 'run-speech',
      sequence: 3,
      items: timelineItems(completedTool, [outputItem('Spoken.')], {
        status: 'completed',
      }),
    });
    appendRunEvent(sessionState, {
      type: 'run_completed',
      run_id: 'run-speech',
      sequence: 4,
      payload: { status: 'completed' },
    });
    await flush();
    expect(sessionState.currentRun.status).toBe('completed');
    expect(document.querySelector('audio')).toBe(audio);

    loadHistory(
      sessionState,
      messages.map((message, index) => ({
        ...message,
        history_run_id: 'run-speech',
        history_sequence: index + 1,
      })),
      {
        items: timelineItems(completedTool, [outputItem('Spoken.')], {
          status: 'completed',
          source: 'history',
        }),
        runs: [{ run_id: 'run-speech', complete: true }],
      },
    );
    await flush();

    expect(sessionState.runEvents).toEqual([]);
    expect(document.querySelector('audio')).toBe(audio);
    expect(audio.getAttribute('src')).toBe(url);
    expect(audio.closest('details')).toBeNull();
    expect(pause.mock.calls.length).toBe(pausesWhilePlaying);
    expect(play).toHaveBeenCalledTimes(early ? 0 : 1);
    if (early) {
      expect(stream.play).toHaveBeenCalledOnce();
      expect(stream.stop).not.toHaveBeenCalled();
    }
    expect(control('audio.pause')).toBeTruthy();
  },
);

it.each([
  { outcome: 'ended', seekTo: null, artifact: 'ready' },
  { outcome: 'failed', seekTo: null, artifact: 'ready' },
  { outcome: 'failed', seekTo: null, artifact: 'pending-source' },
  { outcome: 'failed-paused', seekTo: null, artifact: 'pending-source' },
  { outcome: 'cancelled', seekTo: null, artifact: 'ready' },
  { outcome: 'ended', seekTo: 30, artifact: 'ready' },
  { outcome: 'ended', seekTo: 30, artifact: 'pending-metadata' },
  { outcome: 'ended', seekTo: 30, artifact: 'pending-source' },
])(
  'continues or replays early speech after $outcome with seek=$seekTo and artifact=$artifact',
  async ({ outcome, seekTo, artifact }) => {
    let report;
    const stream = {
      play: vi.fn(() =>
        report({
          paused: false,
          loading: false,
          currentTime: 0.1,
          duration: 0,
        }),
      ),
      pause: vi.fn(() =>
        report({ paused: true, loading: false, currentTime: 0.1, duration: 0 }),
      ),
      setVolume: vi.fn(),
      stop: vi.fn(),
    };
    const create = vi
      .spyOn(speechPlayback, 'createSpeechPlayback')
      .mockImplementation(({ onState }) => {
        report = onState;
        return stream;
      });
    const props = reactiveProps({
      src: '',
      playback: '/api/speech/playback/early',
      autoplay: true,
    });
    render(props);
    await flush();
    const audio = document.querySelector('audio');
    expect(stream.play).toHaveBeenCalledOnce();
    expect(control('audio.pause')).toBeTruthy();
    expect(control('audio.seek').disabled).toBe(true);
    load.mockImplementation(function () {
      this.currentTime = 0;
    });
    if (artifact !== 'pending-source') {
      props.src = '/api/speech/artifacts/final';
      props.playback = '';
    }
    props.autoplay = false;
    await flush();
    if (artifact === 'ready') ready(audio, 60);
    await flush();
    expect(document.querySelector('audio')).toBe(audio);
    expect(stream.stop).not.toHaveBeenCalled();
    expect(create).toHaveBeenCalledOnce();
    expect(play).not.toHaveBeenCalled();
    control('audio.pause').click();
    await flush();
    expect(stream.pause).toHaveBeenCalledOnce();
    control('audio.play').click();
    await flush();
    expect(stream.play).toHaveBeenCalledTimes(2);
    if (outcome === 'failed-paused') {
      control('audio.pause').click();
      await flush();
    }
    if (outcome === 'cancelled') props.cancelled = true;
    else
      report({
        paused: true,
        loading: false,
        currentTime: outcome.startsWith('failed') ? 3.5 : 60,
        duration: 60,
        ended: outcome === 'ended',
        error: outcome.startsWith('failed')
          ? new Error('test-owned stream failure')
          : undefined,
      });
    await flush();
    if (outcome === 'failed') {
      if (artifact === 'pending-source') {
        expect(play).not.toHaveBeenCalled();
        props.src = '/api/speech/artifacts/final';
        props.playback = '';
        await flush();
        ready(audio, 60);
        await flush();
      }
      expect(play).toHaveBeenCalledOnce();
      expect(audio.currentTime).toBe(3.5);
      return;
    }
    expect(play).not.toHaveBeenCalled();
    if (seekTo !== null) {
      const seek = control('audio.seek');
      expect(seek.disabled).toBe(false);
      seek.value = String(seekTo);
      seek.dispatchEvent(new Event('input', { bubbles: true }));
      await flush();
      expect(control('audio.play')).toBeTruthy();
      expect(seek.value).toBe(String(seekTo));
    }
    if (artifact === 'pending-source') {
      props.src = '/api/speech/artifacts/final';
      props.playback = '';
      await flush();
    }
    control('audio.play').click();
    await flush();
    expect(audio.getAttribute('src')).toBe(props.src);
    expect(play).toHaveBeenCalledOnce();
    const position = seekTo ?? (outcome === 'failed-paused' ? 3.5 : 0);
    expect(audio.currentTime).toBe(position);
    if (artifact !== 'ready') {
      ready(audio, 60);
      await flush();
      expect(audio.currentTime).toBe(position);
      expect(control('audio.seek').value).toBe(String(position));
      expect(play).toHaveBeenCalledOnce();
    }
  },
);

it('pauses early speech when another shared player starts and releases it on teardown', async () => {
  let report;
  const stream = {
    play: vi.fn(() =>
      report({ paused: false, loading: false, currentTime: 0, duration: 0 }),
    ),
    pause: vi.fn(() =>
      report({ paused: true, loading: false, currentTime: 0, duration: 0 }),
    ),
    setVolume: vi.fn(),
    stop: vi.fn(),
  };
  vi.spyOn(speechPlayback, 'createSpeechPlayback').mockImplementation(
    ({ onState }) => {
      report = onState;
      return stream;
    },
  );
  const first = render({
    playback: '/api/speech/playback/early',
    autoplay: true,
  });
  render({ src: '/second.wav' });
  await flush();
  const players = document.querySelectorAll('.audio-player');
  ready(players[1].querySelector('audio'));
  control('audio.play', players[1]).click();
  await flush();
  expect(stream.pause).toHaveBeenCalledOnce();
  await unmount(first);
  components.shift();
  expect(stream.stop).toHaveBeenCalledOnce();
});

it.each([false, true])(
  'allows seeking before Play after an unused stream (autoplay requested: %s)',
  async (autoplay) => {
    const stream = {
      play: vi.fn(),
      pause: vi.fn(),
      setVolume: vi.fn(),
      stop: vi.fn(),
    };
    vi.spyOn(speechPlayback, 'createSpeechPlayback').mockReturnValue(stream);
    const props = reactiveProps({
      src: '',
      playback: '/api/speech/playback/early',
      autoplay,
    });
    render(props);
    await flush();
    props.src = '/api/speech/artifacts/final';
    await flush();
    const audio = ready();
    expect(stream.stop).toHaveBeenCalledOnce();
    expect(play).not.toHaveBeenCalled();
    const seek = control('audio.seek');
    expect(seek.disabled).toBe(false);
    expect(seek.max).toBe('125');
    seek.value = '60';
    seek.dispatchEvent(new Event('input', { bubbles: true }));
    control('audio.play').click();
    await flush();
    expect(audio.currentTime).toBe(60);
    expect(play).toHaveBeenCalledOnce();
    expect(stream.play).toHaveBeenCalledTimes(autoplay ? 1 : 0);
  },
);
