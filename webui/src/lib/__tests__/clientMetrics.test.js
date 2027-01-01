import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import { reportClientMetrics } from '../api/performance.js';
import { rpc } from '../api/transport.js';
import {
  INVALIDATION_WAVE_MS,
  bucketIndex,
  noteExtensionPageInvalidation,
  noteInvalidation,
  startClientMetrics,
  trackRpc,
  trackSessionOpen,
} from '../clientMetrics.js';

class FakeObserver {
  static supportedEntryTypes = ['longtask', 'long-animation-frame'];
  static instances = [];

  constructor(callback) {
    this.callback = callback;
    this.disconnected = false;
    FakeObserver.instances.push(this);
  }

  observe(options) {
    this.type = options.type;
  }

  disconnect() {
    this.disconnected = true;
  }

  emit(...durations) {
    this.emitEntries(...durations.map((duration) => ({ duration })));
  }

  emitEntries(...entries) {
    this.callback({ getEntries: () => entries });
  }
}

function okFetch() {
  return vi.fn(async () => ({
    ok: true,
    status: 200,
    json: async () => ({ ok: true, result: {} }),
  }));
}

describe('client metrics', () => {
  let clock;
  let reports;
  let stop;
  let page;

  function setVisibility(state) {
    page.visibilityState = state;
    page.dispatchEvent(new Event('visibilitychange'));
  }

  beforeEach(() => {
    vi.useFakeTimers();
    vi.stubGlobal('requestAnimationFrame', (paint) => setTimeout(paint, 16));
    clock = 1000;
    reports = [];
    FakeObserver.instances = [];
    page = new EventTarget();
    page.visibilityState = 'visible';
    stop = startClientMetrics({
      report: async (payload) => reports.push(payload),
      intervalMs: 60_000,
      now: () => clock,
      Observer: FakeObserver,
      page,
    });
  });

  afterEach(() => {
    stop();
    vi.unstubAllGlobals();
    vi.useRealTimers();
  });

  async function flush() {
    await vi.advanceTimersByTimeAsync(60_000);
  }

  it('sorts durations into the server histogram buckets', () => {
    // Indexes from core.performance._metrics.bucket_index.
    const cases = [
      [0.005, 0],
      [0.01, 1],
      [1, 49],
      [2.5, 58],
      [16.6, 78],
      [50, 90],
      [1234.5, 124],
      [3_600_000, 208],
    ];
    expect(cases.map(([ms]) => bucketIndex(ms))).toEqual(
      cases.map(([, index]) => index),
    );
  });

  it('reports RPC timing, first-wave causes, Long Tasks and page invalidations once per interval', async () => {
    noteInvalidation('extensions');
    clock += 100;
    const inWave = trackRpc('extensions.pages');
    clock += 40;
    inWave(true);
    clock += INVALIDATION_WAVE_MS;
    const afterWave = trackRpc('extensions.pages');
    clock += 10;
    afterWave(false);
    FakeObserver.instances[0].emit(80, 120);
    noteExtensionPageInvalidation('change');

    await flush();
    await flush();

    expect(FakeObserver.instances.map((observer) => observer.type)).toEqual([
      'longtask',
      'long-animation-frame',
    ]);
    expect(reports).toEqual([
      {
        histograms: {
          'webui.rpc': {
            count: 2,
            sum_ms: 50,
            min_ms: 10,
            max_ms: 40,
            buckets: { [bucketIndex(10)]: 1, [bucketIndex(40)]: 1 },
          },
          'webui.long_task': {
            count: 2,
            sum_ms: 200,
            min_ms: 80,
            max_ms: 120,
            buckets: { [bucketIndex(80)]: 1, [bucketIndex(120)]: 1 },
          },
        },
        counters: {
          'webui.invalidations.extensions': 1,
          'webui.invalidation_rpcs.extensions.extensions.pages': 1,
          'webui.rpc_errors': 1,
          'webui.extension_page.invalidations.change': 1,
        },
      },
    ]);
  });

  it('splits a slow frame by cause and leaves out frames of a hidden page', async () => {
    const frames = FakeObserver.instances[1];
    frames.emitEntries({
      startTime: 1000,
      duration: 300,
      styleAndLayoutStart: 1250,
      scripts: [
        {
          invokerType: 'event-listener',
          duration: 120,
          forcedStyleAndLayoutDuration: 40,
        },
        { invokerType: 'user-callback', duration: 60 },
      ],
    });
    clock = 2000;
    setVisibility('hidden');
    clock = 20_000;
    setVisibility('visible');
    frames.emitEntries({ startTime: 1900, duration: 18_200 });

    await flush();

    expect(reports[0].histograms['webui.long_animation_frame'].count).toBe(1);
    const once = (ms) => ({ count: 1, sum_ms: ms, max_ms: ms });
    expect(reports[0].sources['webui.long_animation_frame']).toEqual({
      layout: once(90),
      event_listener: once(80),
      callback: once(60),
      other: once(70),
    });
  });

  it('measures a Session open until its History is painted, unless the page was hidden', async () => {
    const shown = trackSessionOpen('loaded');
    clock += 400;
    shown();
    shown();
    clock += 20;
    await vi.advanceTimersByTimeAsync(100);
    const hidden = trackSessionOpen('kept');
    setVisibility('hidden');
    clock += 5000;
    setVisibility('visible');
    hidden();

    await flush();

    expect(reports[0].histograms['webui.session_open']).toMatchObject({
      count: 1,
      sum_ms: 420,
    });
    expect(reports[0].sources['webui.session_open']).toEqual({
      loaded: { count: 1, sum_ms: 420, max_ms: 420 },
    });
  });

  it('measures RPCs through the transport, except untracked ones', async () => {
    const fetch = okFetch();

    await rpc('settings.get', {}, { fetch });
    await rpc('performance.client_report', {}, { fetch, untracked: true });
    await flush();

    expect(fetch).toHaveBeenCalledTimes(2);
    expect(reports).toHaveLength(1);
    expect(reports[0].histograms['webui.rpc'].count).toBe(1);
  });

  it('stops observing and reporting when stopped', async () => {
    stop();
    noteInvalidation('agents');
    trackRpc('agent.list')(true);
    await flush();

    expect(FakeObserver.instances[0].disconnected).toBe(true);
    expect(reports).toEqual([]);
  });

  it('cancels a stalled report at the next interval and on teardown', async () => {
    const requests = [];
    const fetch = (_url, { body, signal }) =>
      new Promise((_resolve, reject) => {
        requests.push({ body: JSON.parse(body), signal });
        signal?.addEventListener('abort', () => reject(signal.reason), {
          once: true,
        });
      });
    stop = startClientMetrics({
      report: (payload, options) =>
        reportClientMetrics(payload, { ...options, fetch }),
      Observer: FakeObserver,
    });
    noteInvalidation('agents');
    await flush();
    expect(requests).toHaveLength(1);
    expect(requests[0].signal?.aborted).toBe(false);

    noteInvalidation('projects');
    await flush();
    expect(requests).toHaveLength(2);
    expect(requests[0].signal.aborted).toBe(true);
    expect(requests[1].body.params.counters).toEqual({
      'webui.invalidations.projects': 1,
    });
    expect(requests[1].signal.aborted).toBe(false);

    stop();
    expect(requests[1].signal.aborted).toBe(true);
  });
});
