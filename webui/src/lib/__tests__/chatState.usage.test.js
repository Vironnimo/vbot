import { describe, expect, it, vi } from 'vitest';
import {
  agentActivityStatus,
  appendRunEvent,
  contextCompactionState,
  createChatState,
  ensureSessionState,
  loadHistory,
  startRun,
  visibleTimelineItemsForRender,
} from '../chatState.js';
import { deferred, setupController } from './chatState.support.js';

describe('turn usage from Run events', () => {
  const measuredSessionUsage = {
    input_tokens: 9000,
    output_tokens: 800,
    cache_read_tokens: 7200,
    cache_write_tokens: 400,
  };
  const measuredContextUsage = { tokens: 10200, estimated: false };

  it.each([
    {
      name: 'run_completed with turn usage',
      type: 'run_completed',
      payload: {
        status: 'completed',
        usage: { input_tokens: 8432, output_tokens: 512 },
      },
      usage: { input_tokens: 8432, output_tokens: 512 },
    },
    {
      name: 'run_completed with estimated turn usage',
      type: 'run_completed',
      payload: {
        status: 'completed',
        usage: { input_tokens: 500, output_tokens: 200, estimated: true },
      },
      usage: { input_tokens: 500, output_tokens: 200, estimated: true },
    },
    {
      name: 'run_completed without usage',
      type: 'run_completed',
      payload: { status: 'completed' },
      usage: null,
    },
    {
      name: 'run_failed with Session and Context Usage',
      type: 'run_failed',
      payload: {
        status: 'failed',
        error: 'boom',
        session_usage: measuredSessionUsage,
        context_usage: measuredContextUsage,
      },
      usage: null,
      sessionUsage: measuredSessionUsage,
      contextUsage: measuredContextUsage,
    },
  ])(
    'applies usage from $name',
    ({ type, payload, usage, sessionUsage = null, contextUsage = null }) => {
      const chatState = createChatState();
      const sessionState = ensureSessionState(
        chatState,
        'alpha',
        'session-one',
      );
      expect([
        sessionState.usage,
        sessionState.sessionUsage,
        sessionState.contextUsage,
      ]).toEqual([null, null, null]);
      startRun(sessionState, {
        run_id: 'run-one',
        sse_url: '/api/runs/run-one/events',
        status: 'running',
      });

      appendRunEvent(sessionState, {
        type,
        run_id: 'run-one',
        sequence: 2,
        payload: {
          ...payload,
          notification_activity: {
            notification_revision: 1,
            notification_count: 1,
            local_unread_count: 1,
          },
        },
      });

      expect(sessionState.usage).toEqual(usage);
      expect(sessionState.sessionUsage).toEqual(sessionUsage);
      expect(sessionState.contextUsage).toEqual(contextUsage);
      expect(agentActivityStatus(chatState, 'alpha')).toBe('unread');
    },
  );

  it('updates token usage after a completed model step while the run stays active', () => {
    const sessionState = ensureSessionState(
      createChatState(),
      'alpha',
      'session-one',
    );
    startRun(sessionState, {
      run_id: 'run-one',
      sse_url: '/api/runs/run-one/events',
      status: 'running',
    });
    const sessionUsage = {
      input_tokens: 20000,
      output_tokens: 900,
    };
    const contextUsage = {
      tokens: 9459,
      estimated: true,
      provider_input_tokens: 8432,
      provider_output_tokens: 512,
      estimated_delta_tokens: 515,
    };

    appendRunEvent(sessionState, {
      type: 'model_step_usage',
      run_id: 'run-one',
      sequence: 2,
      payload: {
        usage: { input_tokens: 8432, output_tokens: 512 },
        run_usage: { input_tokens: 12000 },
        session_usage: sessionUsage,
        context_usage: contextUsage,
      },
    });

    // A late step from the other transport cannot roll any scope back.
    appendRunEvent(sessionState, {
      type: 'model_step_usage',
      run_id: 'run-one',
      sequence: 1,
      payload: {
        usage: { input_tokens: 5 },
        run_usage: { input_tokens: 5 },
        session_usage: { input_tokens: 5 },
      },
    });
    expect(sessionState.runUsage).toEqual({ input_tokens: 12000 });
    expect(sessionState.usage).toEqual({
      input_tokens: 8432,
      output_tokens: 512,
    });
    expect(sessionState.sessionUsage).toEqual(sessionUsage);
    expect(sessionState.contextUsage).toEqual(contextUsage);
    expect(sessionState.status).toBe('running');
    expect(sessionState.currentRun.status).toBe('running');
    expect(visibleTimelineItemsForRender(sessionState)).toEqual([]);
  });
});

describe('output speed', () => {
  const measured = {
    first_token_ms: 900,
    duration_ms: 4100,
    output_tokens_per_second: 62.5,
    tokens: 200,
    window_ms: 3200,
    basis: 'streaming',
    provider: { basis: 'provider', output_tokens_per_second: 80 },
  };
  const latencyOnly = { first_token_ms: 400, duration_ms: 450 };

  it('keeps a measured speed through waiting and latency-only steps until a newer measured speed arrives', () => {
    const sessionState = ensureSessionState(
      createChatState(),
      'alpha',
      'session-one',
    );
    startRun(sessionState, {
      run_id: 'run-one',
      sse_url: '/api/runs/run-one/events',
      status: 'running',
    });
    const step = (sequence, speed) =>
      appendRunEvent(sessionState, {
        type: 'model_step_usage',
        run_id: 'run-one',
        sequence,
        payload: {
          usage: { input_tokens: 10, output_tokens: 5, speed },
          model: 'openai/gpt-5',
          message_id: `step-${sequence}`,
        },
      });

    step(2, measured);
    expect(sessionState.outputSpeed).toEqual({
      ...measured,
      model: 'openai/gpt-5',
      message_id: 'step-2',
    });
    appendRunEvent(sessionState, {
      type: 'provider_request_status',
      run_id: 'run-one',
      sequence: 3,
      payload: { state: 'waiting' },
    });
    const previous = {
      ...measured,
      model: 'openai/gpt-5',
      message_id: 'step-2',
    };
    expect(sessionState.outputSpeed).toEqual(previous);
    expect(sessionState.outputLatency).toEqual(previous);
    step(5, latencyOnly);

    expect(sessionState.usage.speed).toEqual(latencyOnly);
    expect(sessionState.outputSpeed).toEqual(previous);
    expect(sessionState.outputLatency).toEqual({
      ...latencyOnly,
      model: 'openai/gpt-5',
      message_id: 'step-5',
    });
    // A later-arriving speed may be newer than the speed and older than the latency.
    step(4, { ...measured, output_tokens_per_second: 70 });
    expect(sessionState.outputSpeed.output_tokens_per_second).toBe(70);
    expect(sessionState.outputLatency.message_id).toBe('step-5');
    step(6, { ...measured, output_tokens_per_second: 80 });
    expect(sessionState.outputSpeed.output_tokens_per_second).toBe(80);
    expect(sessionState.outputLatency.message_id).toBe('step-6');
  });

  it('orders measurements from active History and live events across initial attachment', () => {
    const session = ensureSessionState(
      createChatState(),
      'alpha',
      'session-one',
    );
    const history = (sequence, rate) =>
      loadHistory(session, [], {
        items: [],
        activeRunId: 'run',
        timelineSequence: sequence,
        output_speed: { ...measured, output_tokens_per_second: rate },
        output_latency: latencyOnly,
        preserveOutputSpeed: true,
        preserveOutputLatency: true,
      });
    const live = (sequence, speed) =>
      appendRunEvent(session, {
        type: 'model_step_usage',
        run_id: 'run',
        sequence,
        payload: {
          usage: { speed },
          model: 'provider/live',
          message_id: 'live',
        },
      });
    history(20, 20);
    startRun(session, { run_id: 'run', status: 'running' });
    live(10, { ...measured, output_tokens_per_second: 10 });
    expect(session.outputSpeed.output_tokens_per_second).toBe(20);
    live(30, { ...measured, output_tokens_per_second: 30 });
    live(50, { first_token_ms: 50 });
    history(40, 40);
    expect(session.outputSpeed.output_tokens_per_second).toBe(40);
    expect(session.outputLatency.first_token_ms).toBe(50);
  });

  it('keeps the answering Model when the Run repeats its last measurement', () => {
    const sessionState = ensureSessionState(
      createChatState(),
      'alpha',
      'session-one',
    );
    startRun(sessionState, {
      run_id: 'run-one',
      sse_url: '/api/runs/run-one/events',
      status: 'running',
    });
    const usage = { input_tokens: 10, output_tokens: 5, speed: measured };

    appendRunEvent(sessionState, {
      type: 'model_step_usage',
      run_id: 'run-one',
      sequence: 2,
      payload: { usage, model: 'openai/gpt-5' },
    });
    appendRunEvent(sessionState, {
      type: 'run_completed',
      run_id: 'run-one',
      sequence: 3,
      payload: { status: 'completed', usage: structuredClone(usage) },
    });

    expect(sessionState.outputSpeed.model).toBe('openai/gpt-5');
  });

  it('restores independent authoritative measurements without raw Assistant records', () => {
    const sessionState = ensureSessionState(
      createChatState(),
      'alpha',
      'session-one',
    );
    const speed = { ...measured, model: 'openai/m1', message_id: 'm1' };
    const latency = { ...latencyOnly, model: 'openai/m2', message_id: 'm2' };
    loadHistory(
      sessionState,
      [{ id: 'user', role: 'user', content: 'New question' }],
      {
        lastUsage: { input_tokens: 10, output_tokens: 5, speed: latencyOnly },
        output_speed: speed,
        output_latency: latency,
        generation: 'first-generation',
      },
    );

    expect(sessionState.outputSpeed).toEqual(speed);
    expect(sessionState.outputLatency).toEqual(latency);
    loadHistory(sessionState, [], { incremental: true });
    expect(sessionState.outputSpeed).toEqual(speed);
    expect(sessionState.outputLatency).toEqual(latency);
    loadHistory(sessionState, [], {
      output_speed: null,
      output_latency: null,
      preserveUsage: true,
      preserveOutputSpeed: true,
      preserveOutputLatency: true,
    });
    expect(sessionState.outputLatency).toEqual(latency);
    loadHistory(sessionState, [], {
      reset: true,
      output_speed: null,
      output_latency: null,
      generation: 'new-generation',
      preserveUsage: true,
      preserveOutputSpeed: true,
      preserveOutputLatency: true,
    });
    expect(sessionState.outputSpeed).toBeNull();
    expect(sessionState.outputLatency).toBeNull();
  });

  it.each(['outputSpeed', 'outputLatency'])(
    'preserves a newer live %s while accepting the other measurement from in-flight History',
    async (liveField) => {
      const pending = deferred();
      const { chatState, controller } = setupController({
        operationOverrides: { loadChatHistory: vi.fn(() => pending.promise) },
      });
      const session = ensureSessionState(chatState, 'alpha', 'session-one');
      const speed = {
        ...measured,
        model: 'provider/prior',
        message_id: 'prior',
      };
      const latency = {
        ...latencyOnly,
        model: 'provider/prior',
        message_id: 'prior',
      };
      const loading = controller.loadHistoryForSession('alpha', 'session-one');
      const live = {
        ...(liveField === 'outputSpeed' ? speed : latency),
        model: 'provider/live',
        message_id: 'live',
      };
      session[liveField] = live;
      pending.resolve({
        messages: [],
        has_more: false,
        output_speed: speed,
        output_latency: latency,
      });
      expect(await loading).toBe(true);
      expect(session.outputSpeed).toEqual(
        liveField === 'outputSpeed' ? live : speed,
      );
      expect(session.outputLatency).toEqual(
        liveField === 'outputLatency' ? live : latency,
      );
      controller.destroy();
    },
  );
});

describe('usage from History', () => {
  it('fills Session Usage from History and keeps it when a later load has none', () => {
    const sessionState = ensureSessionState(
      createChatState(),
      'alpha',
      'session-one',
    );
    const sessionUsage = {
      input_tokens: 4200,
      output_tokens: 300,
      cache_read_tokens: 3600,
      cache_write_tokens: 120,
    };

    loadHistory(sessionState, [], { sessionUsage });
    expect(sessionState.sessionUsage).toEqual(sessionUsage);

    loadHistory(sessionState, [], {});
    expect(sessionState.sessionUsage).toEqual(sessionUsage);
  });

  it('fills Context Usage from authoritative History and clears it when absent', () => {
    const sessionState = ensureSessionState(
      createChatState(),
      'alpha',
      'session-one',
    );
    const contextUsage = { tokens: 155489, estimated: true };

    loadHistory(sessionState, [], { contextUsage });
    expect(sessionState.contextUsage).toEqual(contextUsage);

    loadHistory(sessionState, [], { contextUsage: undefined });
    expect(sessionState.contextUsage).toBeNull();
  });

  it.each([
    {
      name: 'the last assistant message usage',
      liveUsage: null,
      messages: [
        { id: 'user-one', role: 'user', content: 'Hi' },
        {
          id: 'assistant-one',
          role: 'assistant',
          content: 'Hello!',
          usage: { input_tokens: 100, output_tokens: 50 },
        },
        { id: 'user-two', role: 'user', content: 'More' },
        {
          id: 'assistant-two',
          role: 'assistant',
          content: 'Sure!',
          usage: { input_tokens: 200, output_tokens: 75 },
        },
      ],
      usage: { input_tokens: 200, output_tokens: 75 },
    },
    {
      name: 'no usage without assistant usage',
      liveUsage: null,
      messages: [
        { id: 'user-one', role: 'user', content: 'Hi' },
        { id: 'assistant-one', role: 'assistant', content: 'Hello!' },
      ],
      usage: null,
    },
    {
      name: 'windowed last-turn usage without raw assistant messages',
      messages: [{ id: 'user-one', role: 'user', content: 'Hi' }],
      options: { lastUsage: { input_tokens: 200, output_tokens: 75 } },
      usage: { input_tokens: 200, output_tokens: 75 },
    },
    {
      name: 'no usage after an authoritative empty replacement',
      liveUsage: { input_tokens: 8432, output_tokens: 512 },
      messages: [],
      options: { lastUsage: null },
      usage: null,
    },
    {
      name: 'the completed Run usage when History has none',
      liveUsage: { input_tokens: 8432, output_tokens: 512 },
      messages: [
        { id: 'user-one', role: 'user', content: 'Hi' },
        { id: 'assistant-one', role: 'assistant', content: 'Hello!' },
      ],
      usage: { input_tokens: 8432, output_tokens: 512 },
    },
  ])(
    'shows $name after loading History',
    ({ liveUsage, messages, usage, options }) => {
      const sessionState = ensureSessionState(
        createChatState(),
        'alpha',
        'session-one',
      );
      if (liveUsage) {
        startRun(sessionState, {
          run_id: 'run-one',
          sse_url: '/api/runs/run-one/events',
          status: 'running',
        });
        appendRunEvent(sessionState, {
          type: 'run_completed',
          run_id: 'run-one',
          sequence: 2,
          payload: { status: 'completed', usage: liveUsage },
        });
      }

      loadHistory(sessionState, messages, options);

      expect(sessionState.usage).toEqual(usage);
    },
  );
});

describe('contextCompactionState', () => {
  function sessionWithRun(controls) {
    const sessionState = ensureSessionState(
      createChatState(),
      'alpha',
      'session-compaction',
    );
    startRun(sessionState, {
      run_id: 'run-compaction',
      status: 'running',
      controls,
      events: [],
    });
    return sessionState;
  }

  it('offers a manual Compaction Run while no Run is active', () => {
    const sessionState = ensureSessionState(
      createChatState(),
      'alpha',
      'session-idle',
    );

    expect(contextCompactionState(sessionState)).toBe('idle');
    expect(contextCompactionState(null)).toBe('unavailable');
  });

  it.each(['pending', 'unavailable'])(
    'follows the running Run advertised %s control',
    (compaction) => {
      expect(contextCompactionState(sessionWithRun({ compaction }))).toBe(
        compaction,
      );
    },
  );

  it('reports a manual Compaction Run as running until its Compaction settles', () => {
    const sessionState = sessionWithRun({ compaction: 'unavailable' });

    appendRunEvent(sessionState, {
      type: 'compaction_started',
      run_id: 'run-compaction',
      sequence: 1,
      payload: {},
    });
    expect(contextCompactionState(sessionState)).toBe('running');

    appendRunEvent(sessionState, {
      type: 'compaction_completed',
      run_id: 'run-compaction',
      sequence: 2,
      payload: {},
    });
    expect(contextCompactionState(sessionState)).toBe('unavailable');
  });

  it('keeps the Session Compaction Policy from History and applies saved changes', async () => {
    const historyPolicy = {
      enabled: true,
      trigger: { type: 'context_ratio', threshold: 0.6 },
      strategy: { type: 'continuation' },
    };
    const loadChatHistory = vi
      .fn()
      .mockResolvedValueOnce({
        has_more: false,
        messages: [],
        compaction_policy: historyPolicy,
      })
      .mockResolvedValueOnce({ has_more: false, messages: [] });
    const { chatState, controller } = setupController({
      isDisplayedSession: () => true,
      operationOverrides: { loadChatHistory },
    });
    const sessionState = ensureSessionState(chatState, 'alpha', 'session-one');
    expect(sessionState.compactionPolicy).toBeNull();

    await controller.loadHistoryForSession('alpha', 'session-one');
    expect(sessionState.compactionPolicy).toEqual(historyPolicy);

    // An older-page style response without a Policy keeps the known one.
    await controller.loadHistoryForSession('alpha', 'session-one');
    expect(sessionState.compactionPolicy).toEqual(historyPolicy);

    const savedPolicy = { ...historyPolicy, enabled: false };
    controller.applySessionCompactionPolicy(
      'alpha',
      'session-one',
      savedPolicy,
    );
    expect(sessionState.compactionPolicy).toEqual(savedPolicy);
    controller.applySessionCompactionPolicy('alpha', 'other', historyPolicy);
    expect(chatState.sessions['alpha::other']).toBeUndefined();
  });
});
