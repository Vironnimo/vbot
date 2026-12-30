import { afterEach, describe, expect, it, vi } from 'vitest';
import {
  appendRunEvent,
  ensureSessionState,
  loadHistory,
  startRun,
  visibleTimelineItemsForRender,
} from '../chatState.js';
import { ApiClientError } from '../api/transport.js';
import { sessionGenerationKey } from '../chatState/sessionState.js';
import { applyTimelineEvent } from '../chatTimeline.js';
import { t } from '../i18n.js';
import {
  changedWidgetStates,
  pendingWidgetStates,
  reportWidgetState,
  resetWidgetStates,
} from '../widgetStates.svelte.js';
import {
  assistantRun,
  messageItem,
  outputItem,
  toolItem,
} from '../../components/__tests__/timelineItems.support.js';
import {
  applyOutputSnapshot,
  countTimelineTextOccurrences,
  deferred,
  setupController,
} from './chatState.support.js';

afterEach(() => vi.unstubAllGlobals());

describe('send and edit admission', () => {
  it.each(
    [
      'Inspect',
      [
        { type: 'text', text: '/compact' },
        {
          type: 'file',
          attachment_id: 'att_notes',
          filename: 'notes.txt',
          media_type: 'text/plain',
        },
      ],
    ].map((content) => [content]),
  )(
    'retries an uncertain acknowledgment once with identical prepared input: %j',
    async (content) => {
      const startChatRun = vi
        .fn()
        .mockRejectedValueOnce(
          new ApiClientError('network_error', 'Disconnected'),
        )
        .mockResolvedValue({ run_id: 'once', sse_url: '/events/once' });
      const { chatState, controller } = setupController({
        operationOverrides: { startChatRun },
      });
      const session = ensureSessionState(chatState, 'alpha', 'one');

      expect(
        await controller.sendMessage(session, content, {
          fileMentions: ['notes.md'],
        }),
      ).toMatchObject({ kind: 'started', runId: 'once' });
      expect(startChatRun).toHaveBeenCalledTimes(2);
      expect(startChatRun.mock.calls[0][0]).toEqual(
        startChatRun.mock.calls[1][0],
      );
      expect(startChatRun.mock.calls[0][0].input_id).toEqual(
        expect.any(String),
      );
    },
  );

  it.each([' ', '\n', '\t'])(
    'keeps key-bearing retries in memory and purges restored copies after %j',
    async (separator) => {
      const key = `ghp_${'a'.repeat(36)}`;
      const storageKey = 'vbot.pending-chat-inputs';
      const values = new Map([
        [
          storageKey,
          JSON.stringify([
            {
              scope: 'old',
              request: JSON.stringify({
                content: [{ type: 'text', text: `use${separator}${key}` }],
              }),
              inputId: 'old',
            },
          ]),
        ],
      ]);
      vi.stubGlobal('sessionStorage', {
        getItem: (name) => values.get(name) ?? null,
        setItem: (name, value) => values.set(name, value),
        removeItem: (name) => values.delete(name),
      });
      const startChatRun = vi
        .fn()
        .mockRejectedValue(new ApiClientError('network_error', 'Disconnected'));
      const { chatState, controller } = setupController({
        operationOverrides: { startChatRun },
      });
      const session = ensureSessionState(chatState, 'alpha', 'one');
      await controller.sendMessage(session, `use${separator}${key}`);
      expect(startChatRun).toHaveBeenCalledTimes(2);
      expect(startChatRun.mock.calls[0][0]).toEqual(
        startChatRun.mock.calls[1][0],
      );
      expect([...values.values()].join('')).not.toContain(key);
      controller.destroy();
      const restored = setupController({
        operationOverrides: { startChatRun },
      });
      expect([...values.values()].join('')).not.toContain(key);
      restored.controller.destroy();
    },
  );

  it('retains an uncertain new-session input across page restoration without resubmitting it', async () => {
    const values = new Map();
    vi.stubGlobal('sessionStorage', {
      getItem: (key) => values.get(key) ?? null,
      setItem: (key, value) => values.set(key, value),
      removeItem: (key) => values.delete(key),
    });
    const startChatRun = vi
      .fn()
      .mockRejectedValue(new ApiClientError('network_error', 'Disconnected'));
    const first = setupController({ operationOverrides: { startChatRun } });
    const draft = { agentAddress: 'alpha', key: 'alpha::~draft-0' };
    expect(
      await first.controller.sendToNewSession(draft, 'Once'),
    ).toMatchObject({ kind: 'failed' });
    const original = startChatRun.mock.calls[0][0];
    first.controller.destroy();
    const onSessionCreated = vi.fn();
    startChatRun.mockResolvedValue({
      accepted: true,
      input_state: 'run',
      session_id: 'old',
      session_available: false,
    });
    const restored = setupController({
      operationOverrides: { startChatRun },
      onSessionCreated,
    });
    expect(startChatRun).toHaveBeenCalledTimes(2);
    expect(
      await restored.controller.sendToNewSession(draft, 'Once'),
    ).toMatchObject({ kind: 'accepted' });
    expect(startChatRun.mock.calls[2][0]).toEqual(original);
    expect(onSessionCreated).not.toHaveBeenCalled();

    await restored.controller.sendToNewSession(draft, 'Once');
    expect(startChatRun.mock.calls[3][0].input_id).not.toBe(original.input_id);
    expect(values.size).toBe(0);
  });

  it.each(
    [
      '/secret credential -- sensitive',
      [
        { type: 'text', text: '/secret credential -- sensitive' },
        {
          type: 'file',
          attachment_id: 'att_notes',
          filename: 'notes.txt',
          media_type: 'text/plain',
        },
      ],
    ].map((content) => [content]),
  )(
    'keeps changed input distinct and never retries slash Commands: %j',
    async (secretContent) => {
      const values = new Map();
      values.set(
        'vbot.pending-chat-inputs',
        JSON.stringify([
          {
            scope: 'old',
            request: JSON.stringify({ content: secretContent }),
            inputId: 'old',
          },
        ]),
      );
      vi.stubGlobal('sessionStorage', {
        getItem: (key) => values.get(key) ?? null,
        setItem: (key, value) => values.set(key, value),
        removeItem: (key) => values.delete(key),
      });
      const startChatRun = vi
        .fn()
        .mockRejectedValue(new ApiClientError('network_error', 'Disconnected'));
      const { chatState, controller } = setupController({
        operationOverrides: { startChatRun },
      });
      const session = ensureSessionState(chatState, 'alpha', 'changed');
      await controller.sendMessage(session, 'First');
      await controller.sendMessage(session, 'Changed');
      await controller.sendMessage(session, secretContent);

      expect(startChatRun).toHaveBeenCalledTimes(5);
      expect(startChatRun.mock.calls[0][0].input_id).not.toBe(
        startChatRun.mock.calls[2][0].input_id,
      );
      expect(startChatRun.mock.calls[4][0].input_id).toEqual(
        expect.any(String),
      );
      expect([...values.values()].join('')).not.toContain('sensitive');
    },
  );

  it('keeps an ordinary slash message identity for explicit retry without replaying or persisting Commands', async () => {
    const values = new Map();
    vi.stubGlobal('sessionStorage', {
      getItem: (key) => values.get(key) ?? null,
      setItem: (key, value) => values.set(key, value),
      removeItem: (key) => values.delete(key),
    });
    const startChatRun = vi
      .fn()
      .mockRejectedValueOnce(
        new ApiClientError('network_error', 'Acknowledgment lost'),
      )
      .mockResolvedValue({ accepted: true, session_available: false });
    const { chatState, controller } = setupController({
      operationOverrides: { startChatRun },
    });
    const session = ensureSessionState(chatState, 'alpha', 'slash');
    const content = '/tmp/file explain this path';
    expect(await controller.sendMessage(session, content)).toMatchObject({
      kind: 'failed',
    });
    expect(startChatRun).toHaveBeenCalledTimes(1);
    expect(values.size).toBe(0);
    expect(await controller.sendMessage(session, content)).toMatchObject({
      kind: 'accepted',
    });
    expect(startChatRun.mock.calls[0][0].input_id).toEqual(expect.any(String));
    expect(startChatRun.mock.calls[1][0]).toEqual(
      startChatRun.mock.calls[0][0],
    );
    expect(values.size).toBe(0);
  });

  it('retains separate pending identities for two Chat areas across rename and page restoration', async () => {
    const values = new Map();
    vi.stubGlobal('sessionStorage', {
      getItem: (key) => values.get(key) ?? null,
      setItem: (key, value) => values.set(key, value),
      removeItem: (key) => values.delete(key),
    });
    const startChatRun = vi
      .fn()
      .mockRejectedValue(new ApiClientError('network_error', 'Disconnected'));
    const areas = [];
    for (const submissionScope of ['left', 'right']) {
      const { chatState, controller } = setupController({
        submissionScope,
        operationOverrides: { startChatRun },
      });
      areas.push(controller);
      const session = ensureSessionState(chatState, 'alpha', 'same');
      session.historyGeneration = 'original';
      await controller.sendMessage(session, 'Same text', {
        uiContext: { view: 'settings', field: submissionScope },
      });
    }
    for (const controller of areas) {
      controller.renameAgent('alpha', 'beta');
      controller.destroy();
    }
    const leftId = startChatRun.mock.calls[0][0].input_id;
    const rightId = startChatRun.mock.calls[2][0].input_id;
    expect(leftId).not.toBe(rightId);
    startChatRun.mockResolvedValue({
      accepted: true,
      session_available: false,
    });
    for (const [submissionScope, expectedId] of [
      ['left', leftId],
      ['right', rightId],
    ]) {
      const { chatState, controller } = setupController({
        submissionScope,
        operationOverrides: { startChatRun },
      });
      const session = ensureSessionState(chatState, 'beta', 'same');
      session.historyGeneration = 'original';
      expect(
        await controller.sendMessage(session, 'Same text', {
          uiContext: { view: 'settings', field: 'changed' },
        }),
      ).toMatchObject({ kind: 'accepted' });
      expect(startChatRun.mock.lastCall[0]).toMatchObject({
        agent_id: 'alpha',
        input_id: expectedId,
        ui_context: { view: 'settings', field: submissionScope },
      });
      controller.destroy();
    }
    expect(values.size).toBe(0);
  });

  it('replays only the exact request after renames, even when the server has no receipt', async () => {
    const startChatRun = vi
      .fn()
      .mockRejectedValue(new ApiClientError('network_error', 'Disconnected'));
    const { chatState, controller } = setupController({
      operationOverrides: { startChatRun },
    });
    const session = ensureSessionState(chatState, 'alpha', 'one');
    session.historyGeneration = 'original';
    const send = () =>
      controller.sendMessage(session, 'Inspect', {
        fileMentions: ['notes.md'],
      });
    expect(await send()).toMatchObject({ kind: 'failed' });
    const first = startChatRun.mock.calls[0][0];
    controller.renameAgent('alpha', 'beta');
    controller.renameAgent('beta', 'gamma');
    expect(startChatRun).toHaveBeenCalledTimes(2);

    startChatRun.mockRejectedValue(new ApiClientError('domain_error', 'Stale'));
    expect(await send()).toMatchObject({ kind: 'failed' });
    expect(startChatRun.mock.calls).toEqual([[first], [first], [first]]);
  });

  it.each([
    { reason: 'an unknown generation', before: '' },
    { reason: 'a replacement Session', after: 'other' },
    { reason: 'a Command', content: '/status' },
    { reason: 'an unrelated Agent', rename: false },
  ])(
    'keeps a separate input for $reason',
    async ({
      before = 'original',
      after = before,
      content = 'Inspect',
      rename = true,
    }) => {
      const startChatRun = vi
        .fn()
        .mockRejectedValue(new ApiClientError('network_error', 'Disconnected'));
      const { chatState, controller } = setupController({
        operationOverrides: { startChatRun },
      });
      const session = ensureSessionState(chatState, 'alpha', 'one');
      session.historyGeneration = before;
      await controller.sendMessage(session, content);
      const first = startChatRun.mock.lastCall[0];
      if (rename) controller.renameAgent('alpha', 'beta');
      const target = ensureSessionState(chatState, 'beta', 'one');
      target.historyGeneration = after;
      await controller.sendMessage(target, content);
      expect(startChatRun.mock.lastCall[0].agent_id).toBe('beta');
      expect(startChatRun.mock.lastCall[0].input_id).not.toBe(first.input_id);
    },
  );

  it('retires the shared retry identity in both an embed and Open in Chat', async () => {
    const values = new Map();
    let cleanupBlocked = true;
    vi.stubGlobal('sessionStorage', {
      getItem: (key) => values.get(key) ?? null,
      setItem: (key, value) => values.set(key, value),
      removeItem(key) {
        if (cleanupBlocked) throw new Error('Storage unavailable');
        values.delete(key);
      },
    });
    const startChatRun = vi
      .fn()
      .mockRejectedValue(
        new ApiClientError('network_error', 'Acknowledgment lost'),
      );
    function sender(submissionScope) {
      const { chatState, controller } = setupController({
        submissionScope,
        operationOverrides: { startChatRun },
      });
      const session = ensureSessionState(chatState, 'alpha', 'same');
      session.historyGeneration = 'gen';
      session.ownedInput = { writable: true, generation_id: 'gen' };
      return () => controller.sendMessage(session, 'Continue');
    }
    const embed = sender('embed');
    const main = sender('main');
    expect(await embed()).toMatchObject({ kind: 'failed' });
    const first = startChatRun.mock.lastCall[0];
    startChatRun.mockResolvedValue({ accepted: true, session_available: true });
    expect(await main()).toMatchObject({ kind: 'accepted' });
    expect(startChatRun.mock.lastCall[0]).toEqual(first);
    // A stale browser record must not turn the next deliberate Send into a retry.
    expect(values.size).toBe(1);
    cleanupBlocked = false;
    expect(await embed()).toMatchObject({ kind: 'accepted' });
    expect(startChatRun.mock.lastCall[0].input_id).not.toBe(first.input_id);
    expect(values.size).toBe(0);
  });

  it('reconciles a retained acceptance from History and Queue without attaching an old Run', async () => {
    const loadChatHistory = vi
      .fn()
      .mockResolvedValue({ messages: [], runs: [] });
    const startChatRun = vi.fn().mockResolvedValue({
      accepted: true,
      input_state: 'removed',
      session_available: true,
      session_id: 'one',
    });
    const { chatState, controller, runStream, listQueue } = setupController({
      operationOverrides: { startChatRun, loadChatHistory },
      isDisplayedSession: () => true,
    });
    const session = ensureSessionState(chatState, 'alpha', 'one');
    expect(
      await controller.sendMessage(session, 'Already accepted'),
    ).toMatchObject({ kind: 'accepted' });
    expect(loadChatHistory).toHaveBeenCalledTimes(1);
    expect(listQueue).toHaveBeenCalledTimes(1);
    expect(runStream.subscribeToRun).not.toHaveBeenCalled();
    expect(session.status).not.toBe('running');

    startChatRun.mockResolvedValueOnce({
      accepted: true,
      input_state: 'unavailable',
      session_available: true,
      session_id: 'one',
    });
    expect(await controller.sendMessage(session, 'Refused')).toEqual({
      kind: 'failed',
      error: expect.stringContaining(t('chat.inputUndeliverable')),
    });
    expect(loadChatHistory).toHaveBeenCalledTimes(1);
    expect(startChatRun).toHaveBeenCalledTimes(2);
  });

  it.each(['existing', 'first'])(
    'reconciles the canonical destination of a moved receipt for an %s send',
    async (kind) => {
      const startChatRun = vi
        .fn()
        .mockRejectedValueOnce(
          new ApiClientError('network_error', 'Disconnected'),
        )
        .mockResolvedValue({
          accepted: true,
          agent_id: 'writer@vbot',
          session_id: 'one',
          generation_id: 'original',
          session_moved: true,
          session_available: true,
          input_state: 'started',
          run_id: 'old-run',
        });
      const loadChatHistory = vi.fn().mockResolvedValue({
        messages: [],
        runs: [],
        history_generation: 'original',
      });
      const onSessionCreated = vi.fn();
      const { chatState, controller, runStream } = setupController({
        operationOverrides: { startChatRun, loadChatHistory },
        onSessionCreated,
      });
      const source = ensureSessionState(chatState, 'alpha', 'one');
      source.historyGeneration = 'original';
      const send =
        kind === 'existing'
          ? controller.sendMessage(source, 'Once')
          : controller.sendToNewSession(
              { agentAddress: 'alpha', key: 'draft' },
              'Once',
            );

      expect(await send).toMatchObject({ kind: 'accepted', runId: 'old-run' });
      expect(startChatRun.mock.calls[0][0]).toEqual(
        startChatRun.mock.calls[1][0],
      );
      expect(loadChatHistory).toHaveBeenCalledTimes(1);
      expect(loadChatHistory).toHaveBeenCalledWith(
        expect.objectContaining({ agent_id: 'writer@vbot', session_id: 'one' }),
      );
      expect(onSessionCreated).not.toHaveBeenCalled();
      expect(runStream.subscribeToRun).not.toHaveBeenCalled();
      expect(source.currentRun).toBeNull();
    },
  );

  it('reconciles queued and started send outcomes into Session state', async () => {
    const startChatRun = vi
      .fn()
      .mockResolvedValueOnce({
        queued: true,
        item: { id: 'queued-two', content: 'Later' },
      })
      .mockResolvedValueOnce({
        run_id: 'run-one',
        sse_url: '/events/run-one',
      });
    const { chatState, controller, runStream } = setupController({
      isDisplayedSession: () => true,
      operationOverrides: {
        startChatRun,
        listQueue: vi.fn().mockResolvedValue({
          items: [{ id: 'queued-two', content: 'Later' }],
        }),
      },
    });
    const sessionState = ensureSessionState(chatState, 'alpha', 'session-one');

    expect(await controller.sendMessage(sessionState, 'Later')).toMatchObject({
      kind: 'queued',
    });
    expect(sessionState.queue).toMatchObject([
      { id: 'queued-two', content: 'Later' },
    ]);

    expect(await controller.sendMessage(sessionState, 'Now')).toMatchObject({
      kind: 'started',
      runId: 'run-one',
    });
    expect(sessionState.currentRun?.runId).toBe('run-one');
    expect(runStream.subscribeToRun).toHaveBeenCalledWith(
      sessionState,
      '/events/run-one',
      { afterSequence: 0 },
    );
  });

  it.each(
    [
      'Apply',
      '/status please explain',
      '/needs-argument',
      [
        { type: 'text', text: '/status' },
        {
          type: 'file',
          attachment_id: 'att_notes',
          filename: 'notes.txt',
          media_type: 'text/plain',
        },
      ],
    ].map((content) => [content]),
  )(
    'sends changed widget states with a message and settles them only once it is accepted: %j',
    async (content) => {
      resetWidgetStates();
      const startChatRun = vi
        .fn()
        .mockResolvedValueOnce({
          command_handled: true,
          output: 'transient',
          reply: 'Status',
          data: { command: 'status' },
        })
        .mockRejectedValueOnce(
          new ApiClientError('invalid_request', 'Unknown widget'),
        )
        .mockResolvedValueOnce({
          run_id: 'run-one',
          sse_url: '/events/run-one',
        });
      const { chatState, controller } = setupController({
        operationOverrides: { startChatRun },
      });
      chatState.availableSkills = [
        { name: 'status', type: 'command', argument: 'none' },
        { name: 'needs-argument', type: 'command', argument: 'required' },
      ];
      const sessionState = ensureSessionState(
        chatState,
        'alpha',
        'session-one',
      );
      sessionState.historyGeneration = 'widget-generation';
      const key = sessionGenerationKey(
        sessionState.key,
        sessionState.historyGeneration,
      );
      reportWidgetState(key, 'w1', {
        state: { size: 1 },
        initial: true,
      });
      reportWidgetState(key, 'w1', { state: { size: 2 } });
      const widgetStates = pendingWidgetStates(key);

      // A command carries no widget states; the server would refuse them.
      await controller.sendMessage(sessionState, '/status', { widgetStates });
      expect(startChatRun).toHaveBeenLastCalledWith({
        agent_id: 'alpha',
        session_id: 'session-one',
        content: '/status',
        expected_generation_id: 'widget-generation',
        input_id: expect.any(String),
      });
      expect(changedWidgetStates(key)).toHaveLength(1);

      expect(
        await controller.sendMessage(sessionState, content, { widgetStates }),
      ).toMatchObject({ kind: 'failed' });
      expect(changedWidgetStates(key)).toHaveLength(1);

      await controller.sendMessage(sessionState, content, { widgetStates });
      expect(startChatRun).toHaveBeenLastCalledWith({
        agent_id: 'alpha',
        session_id: 'session-one',
        content,
        expected_generation_id: 'widget-generation',
        input_id: expect.any(String),
        widget_states: [{ widget_id: 'w1', state: { size: 2 } }],
      });
      expect(changedWidgetStates(key)).toEqual([]);
      resetWidgetStates();
    },
  );

  it('creates the Session of a draft with its first send and announces it before the Run attaches', async () => {
    const startChatRun = vi
      .fn()
      .mockResolvedValueOnce({
        command_handled: true,
        output: 'transient',
        reply: 'Status',
        data: { command: 'status', session_id: null },
      })
      .mockResolvedValueOnce({
        run_id: 'run-one',
        session_id: 'created',
        sse_url: '/events/run-one',
      })
      .mockRejectedValueOnce(new Error('provider down'));
    let displayedKey = '';
    const onSessionCreated = vi.fn((sessionState) => {
      displayedKey = sessionState.key;
    });
    const { chatState, controller, runStream } = setupController({
      isDisplayedSession: (agentId, sessionId) =>
        `${agentId}::${sessionId}` === displayedKey,
      onSessionCreated,
      operationOverrides: { startChatRun },
    });
    const draft = { agentAddress: 'builder@vbot', key: 'builder@vbot::~d' };

    // A command that needs no Session leaves the draft in place.
    expect(await controller.sendToNewSession(draft, '/status')).toEqual({
      kind: 'transient',
      reply: 'Status',
      sessionState: null,
    });
    expect(onSessionCreated).not.toHaveBeenCalled();

    // Widget states belong to an existing Session's widgets: a new one
    // carries none.
    const outcome = await controller.sendToNewSession(draft, 'Hello', {
      fileMentions: ['notes.md'],
      expectedFileRoot: '/work',
      widgetStates: [{ widget_id: 'w1', state: { size: 2 } }],
    });
    expect(startChatRun).toHaveBeenLastCalledWith({
      agent_id: 'builder@vbot',
      new_session: {},
      content: 'Hello',
      input_id: expect.any(String),
      file_mentions: ['notes.md'],
      expected_file_root: '/work',
    });
    const created = chatState.sessions['builder@vbot::created'];
    expect(onSessionCreated).toHaveBeenCalledWith(created);
    expect(outcome).toEqual({
      kind: 'started',
      runId: 'run-one',
      sessionState: created,
    });
    expect(created.currentRun?.runId).toBe('run-one');
    expect(runStream.subscribeToRun).toHaveBeenCalledWith(
      created,
      '/events/run-one',
      { afterSequence: 0 },
    );

    // Without a Session, a failure reports beside the draft's composer.
    expect(await controller.sendToNewSession(draft, 'Again')).toEqual({
      kind: 'failed',
      error: `${t('chat.sendError')} provider down`,
    });
  });

  it('attaches send admission errors only to the addressed Session', async () => {
    const startChatRun = vi.fn().mockRejectedValue(new Error('provider down'));
    const { chatState, controller } = setupController({
      operationOverrides: { startChatRun },
    });
    const addressed = ensureSessionState(chatState, 'alpha', 'session-one');
    const other = ensureSessionState(chatState, 'alpha', 'session-two');

    expect(await controller.sendMessage(addressed, 'Hello')).toEqual({
      kind: 'failed',
      error: `${t('chat.sendError')} provider down`,
    });
    expect(addressed.error).toBeNull();
    expect(addressed.status).toBe('idle');
    expect(other.actionError).toBe('');
    expect(chatState.actionError).toBe('');
  });

  it.each(['run_completed', 'run_failed', 'run_cancelled', 'run_interrupted'])(
    'keeps %s authoritative when the send response arrives late',
    async (type) => {
      const response = deferred();
      const { controller, chatState } = setupController({
        operationOverrides: { startChatRun: vi.fn(() => response.promise) },
      });
      const session = ensureSessionState(chatState, 'alpha', 'session');
      const sending = controller.sendMessage(session, 'Hello');
      appendRunEvent(session, {
        run_id: 'one',
        sequence: 1,
        type: 'run_started',
      });
      applyOutputSnapshot(session, 'one', 2, 'Reply');
      const terminal = {
        run_id: 'one',
        sequence: 3,
        type,
        payload: { iteration_count: 2 },
      };
      appendRunEvent(session, terminal);
      response.resolve({
        run_id: 'one',
        status: 'running',
        sse_url: '/one',
        events: [],
      });
      await sending;
      appendRunEvent(session, terminal);
      expect(session.status).toBe(type.slice(4));
      expect(session.currentRun.status).toBe(type.slice(4));
      expect(session.currentRun.iterationCount).toBe(2);
      expect(
        countTimelineTextOccurrences(
          visibleTimelineItemsForRender(session),
          'Reply',
        ),
      ).toBe(1);
      controller.destroy();
    },
  );

  it.each(['send', 'edit'])(
    'keeps a Run settled when History overtakes its %s acknowledgement',
    async (operation) => {
      const response = deferred();
      const { controller, chatState, runStream } = setupController({
        isDisplayedSession: () => true,
        operationOverrides: {
          startChatRun: () => response.promise,
          editChatMessage: () => response.promise,
          loadChatHistory: async () => ({
            runs: [{ run_id: 'one', status: 'failed', complete: true }],
            retry_run_id: 'one',
          }),
        },
      });
      const session = ensureSessionState(chatState, 'alpha', 'session');
      const pending =
        operation === 'send'
          ? controller.sendMessage(session, 'Hello')
          : controller.editMessage(session, 'original', 'Hello');
      startRun(session, { run_id: 'one' });
      appendRunEvent(session, {
        run_id: 'one',
        sequence: 2,
        type: 'run_failed',
      });
      await controller.reconcileRunSession(session, 'one');
      response.resolve({ run_id: 'one', status: 'running', sse_url: '/one' });
      expect(await pending).toEqual({ kind: 'started', runId: 'one' });
      expect(session.currentRun).toBeNull();
      expect(session.retryRunId).toBe('one');
      expect(runStream.subscribeToRun).not.toHaveBeenCalled();
      controller.destroy();
    },
  );

  it('keeps a successor Run when an older send response arrives', async () => {
    const response = deferred();
    const { controller, chatState, runStream } = setupController({
      operationOverrides: { startChatRun: vi.fn(() => response.promise) },
    });
    const session = ensureSessionState(chatState, 'alpha', 'session');
    const sending = controller.sendMessage(session, 'Hello');
    appendRunEvent(session, {
      run_id: 'one',
      sequence: 1,
      type: 'run_started',
    });
    appendRunEvent(session, {
      run_id: 'one',
      sequence: 2,
      type: 'run_completed',
    });
    appendRunEvent(session, {
      run_id: 'two',
      sequence: 1,
      type: 'run_started',
    });
    applyOutputSnapshot(session, 'two', 2, 'New');
    response.resolve({
      run_id: 'one',
      status: 'running',
      sse_url: '/one',
      events: [],
    });
    await sending;
    expect(session.currentRun.runId).toBe('two');
    expect(
      countTimelineTextOccurrences(
        visibleTimelineItemsForRender(session),
        'New',
      ),
    ).toBe(1);
    expect(runStream.subscribeToRun).not.toHaveBeenCalled();
    controller.destroy();
  });

  it.each([
    ['Hello', { run_id: 'old', status: 'running', sse_url: '/old' }],
    ['/new', { command_handled: true, data: { command: 'new' } }],
    ['edit', { run_id: 'old', status: 'running', sse_url: '/old' }],
  ])(
    'keeps an accepted %s out of a later Session at the same address',
    async (content, acknowledgment) => {
      const response = deferred();
      const { controller, chatState, runStream } = setupController({
        operationOverrides: {
          startChatRun: () => response.promise,
          editChatMessage: () => response.promise,
        },
      });
      const session = ensureSessionState(chatState, 'alpha', 'session');
      if (content !== 'edit')
        loadHistory(session, [], { generation: 'original' });
      const sending =
        content === 'edit'
          ? controller.editMessage(session, 'target', 'Edit')
          : controller.sendMessage(session, content);
      // The first snapshot identifying the edited Session can arrive late.
      if (content === 'edit')
        loadHistory(session, [], { generation: 'original' });
      const replacement = [{ id: 'target', role: 'user', content: 'New' }];
      loadHistory(session, replacement, { generation: 'replacement' });
      response.resolve(acknowledgment);

      expect(await sending).toMatchObject({ kind: 'accepted' });
      expect(session.messages).toEqual(replacement);
      expect(session.currentRun).toBeNull();
      expect(runStream.subscribeToRun).not.toHaveBeenCalled();
      controller.destroy();
    },
  );

  it('restarts from an edited message only after server admission succeeds', async () => {
    const editChatMessage = vi.fn().mockResolvedValue({
      run_id: 'run-edit',
      sse_url: '/events/run-edit',
    });
    const { chatState, controller, runStream } = setupController({
      isDisplayedSession: () => true,
      operationOverrides: { editChatMessage },
    });
    const sessionState = ensureSessionState(chatState, 'alpha', 'session-one');
    sessionState.messages = [
      { id: 'kept', role: 'assistant', content: 'Earlier context' },
      { id: 'target', role: 'user', content: 'Original request' },
      { id: 'discarded', role: 'assistant', content: 'Old answer' },
    ];
    sessionState.sessionUsage = { input_tokens: 100, output_tokens: 20 };
    sessionState.contextUsage = { input_tokens: 80 };

    await expect(
      controller.editMessage(sessionState, 'target', 'Edited request'),
    ).resolves.toEqual({ kind: 'started', runId: 'run-edit' });

    expect(editChatMessage).toHaveBeenCalledWith({
      agent_id: 'alpha',
      session_id: 'session-one',
      message_id: 'target',
      content: 'Edited request',
    });
    expect(sessionState.messages).toEqual([
      { id: 'kept', role: 'assistant', content: 'Earlier context' },
    ]);
    expect(sessionState.sessionUsage).toEqual({
      input_tokens: 100,
      output_tokens: 20,
    });
    expect(sessionState.contextUsage).toBeNull();
    expect(sessionState.currentRun?.runId).toBe('run-edit');
    expect(runStream.subscribeToRun).toHaveBeenCalledWith(
      sessionState,
      '/events/run-edit',
      { afterSequence: 0 },
    );
  });

  it('keeps the visible lineage untouched when edit admission fails', async () => {
    const editChatMessage = vi.fn().mockRejectedValue(new Error('busy'));
    const { chatState, controller } = setupController({
      operationOverrides: { editChatMessage },
    });
    const sessionState = ensureSessionState(chatState, 'alpha', 'session-one');
    const messages = [
      { id: 'target', role: 'user', content: 'Original request' },
      { id: 'answer', role: 'assistant', content: 'Old answer' },
    ];
    sessionState.messages = messages;

    await expect(
      controller.editMessage(sessionState, 'target', 'Edited request'),
    ).resolves.toEqual({ kind: 'failed' });

    expect(sessionState.messages).toBe(messages);
    expect(sessionState.currentRun).toBeNull();
    expect(sessionState.actionError).toBe(`${t('chat.editError')} busy`);
  });

  it.each(['history', 'snapshot Steer'])(
    'preserves accepted edit events that arrived before its response (%s)',
    async (source) => {
      const response = deferred();
      const { controller, chatState } = setupController({
        operationOverrides: { editChatMessage: vi.fn(() => response.promise) },
      });
      const session = ensureSessionState(chatState, 'alpha', 'session');
      const earlier = {
        id: 'target',
        role: 'user',
        content: 'Earlier',
        history_sequence: 8,
      };
      const previous = {
        ...earlier,
        content: 'Old',
        editable: true,
        history_sequence: 11,
      };
      const stored = source === 'history';
      session.messages = stored ? [earlier, previous] : [earlier];
      const steer = {
        id: 'steer',
        type: 'user_message',
        message: previous,
      };
      session.timelineItems = [
        messageItem(earlier, { id: 'earlier' }),
        ...(stored ? [messageItem(previous)] : []),
        assistantRun('old', [
          ...(stored ? [] : [steer]),
          outputItem('Old reply'),
        ]),
      ];
      const editing = controller.editMessage(session, 'target', 'New');
      appendRunEvent(session, {
        run_id: 'edit',
        sequence: 1,
        type: 'run_started',
      });
      applyTimelineEvent(session, 'timeline_snapshot', {
        run_id: 'edit',
        sequence: 2,
        items: [
          messageItem(
            { id: 'new-input', role: 'user', content: 'New' },
            { run_id: 'edit' },
          ),
          assistantRun('edit', [outputItem('Reply')]),
        ],
      });
      response.resolve({
        run_id: 'edit',
        status: 'running',
        sse_url: '/edit',
        events: [],
      });
      await editing;
      expect(session.currentRun.runId).toBe('edit');
      expect(session.timelineItems.map((item) => item.id)).toEqual([
        'earlier',
        'new-input',
        'assistant-run-edit',
      ]);
      expect(
        applyTimelineEvent(session, 'timeline_update', {
          run_id: 'edit',
          sequence: 3,
          base_sequence: 2,
          run: { id: 'assistant-run-edit' },
          child_updates: [{ id: 'output-one', append: { content: '!' } }],
        }),
      ).toBe(true);
      expect(
        countTimelineTextOccurrences(
          visibleTimelineItemsForRender(session),
          'Reply!',
        ),
      ).toBe(1);
      expect(session.messages).toEqual([earlier]);
      controller.destroy();
    },
  );

  it('reconciles an accepted edit without replacing its live successor Run', async () => {
    const response = deferred();
    const history = deferred();
    const loadChatHistory = vi.fn(() => history.promise);
    const { controller, chatState, runStream } = setupController({
      isDisplayedSession: () => true,
      operationOverrides: {
        editChatMessage: vi.fn(() => response.promise),
        loadChatHistory,
      },
    });
    const session = ensureSessionState(chatState, 'alpha', 'session');
    session.messages = [{ id: 'target', role: 'user', content: 'Old' }];
    const editing = controller.editMessage(session, 'target', 'New');
    appendRunEvent(session, {
      run_id: 'edit',
      sequence: 1,
      type: 'run_started',
    });
    appendRunEvent(session, {
      run_id: 'edit',
      sequence: 2,
      type: 'run_completed',
    });
    appendRunEvent(session, {
      run_id: 'next',
      sequence: 1,
      type: 'run_started',
    });
    applyOutputSnapshot(session, 'next', 2, 'Successor output');
    response.resolve({
      run_id: 'edit',
      status: 'running',
      sse_url: '/edit',
      events: [],
    });
    await vi.waitFor(() => expect(loadChatHistory).toHaveBeenCalledOnce());
    expect(session.currentRun.runId).toBe('next');
    expect(
      countTimelineTextOccurrences(
        visibleTimelineItemsForRender(session),
        'Successor output',
      ),
    ).toBe(1);
    history.resolve({
      messages: [{ id: 'replacement', role: 'user', content: 'New' }],
      active_run: { run_id: 'next', status: 'running', sse_url: '/next' },
    });
    await editing;
    expect(session.messages).toMatchObject([{ id: 'replacement' }]);
    expect(session.currentRun.runId).toBe('next');
    expect(runStream.subscribeToRun).not.toHaveBeenCalled();
    expect(runStream.attachRunStream).toHaveBeenCalledWith(
      session,
      expect.objectContaining({ run_id: 'next' }),
    );
    controller.destroy();
  });

  it.each(['send', 'edit'])(
    'does not reopen a hidden Session stream when %s admission returns after navigation',
    async (action) => {
      const response = deferred();
      let displayedSessionId = 'one';
      const { chatState, controller, runStream } = setupController({
        isDisplayedSession: (_agentId, sessionId) =>
          sessionId === displayedSessionId,
        operationOverrides: {
          startChatRun: vi.fn(() => response.promise),
          editChatMessage: vi.fn(() => response.promise),
        },
      });
      const session = ensureSessionState(chatState, 'alpha', 'one');
      session.messages = [{ id: 'target', role: 'user', content: 'Old' }];
      const admission =
        action === 'send'
          ? controller.sendMessage(session, 'New')
          : controller.editMessage(session, 'target', 'New');
      displayedSessionId = 'two';
      response.resolve({ run_id: 'run-one', sse_url: '/events/run-one' });
      await expect(admission).resolves.toEqual({
        kind: 'started',
        runId: 'run-one',
      });
      expect(session.currentRun.runId).toBe('run-one');
      expect(runStream.subscribeToRun).not.toHaveBeenCalled();
    },
  );
});

describe('Queue', () => {
  it.each(['run_started', 'user_message_persisted', 'history-reconciled'])(
    'does not resurrect an item when its send response follows %s',
    async (observed) => {
      const response = deferred();
      const { chatState, controller } = setupController({
        operationOverrides: {
          startChatRun: vi.fn(() => response.promise),
          listQueue: vi.fn().mockResolvedValue({ items: [] }),
        },
      });
      const session = ensureSessionState(chatState, 'alpha', 'one');
      const pending = controller.sendMessage(session, 'Already executed');
      if (observed !== 'history-reconciled') {
        appendRunEvent(session, {
          type: observed,
          run_id: 'run',
          sequence: 1,
          payload: {
            queue_item_id: 'consumed',
            message: { id: 'user', role: 'user', content: 'Already executed' },
          },
        });
      } else {
        session.messages = [
          { id: 'user', role: 'user', content: 'Already executed' },
        ];
      }
      response.resolve({
        queued: true,
        item: { id: 'consumed', content: 'Already executed' },
      });
      expect(await pending).toEqual({ kind: 'queued' });
      expect(session.queue).toEqual([]);
    },
  );
  it('steers into the active Run and reconciles a consumed item without starting another Run', async () => {
    const steerQueueItem = vi.fn().mockResolvedValue({});
    const listQueue = vi.fn().mockResolvedValue({ items: [] });
    const { chatState, controller, runStream } = setupController({
      operationOverrides: { steerQueueItem, listQueue },
    });
    const session = ensureSessionState(chatState, 'coder@project', 'one');
    session.currentRun = { runId: 'r', status: 'running' };
    session.queue = [{ id: 'q', content: 'Correction', steerable: true }];
    expect(await controller.steerQueued(session, 'q')).toBe(true);
    expect(steerQueueItem).toHaveBeenCalledWith('coder@project', 'one', 'q');
    expect(session.queue).toEqual([]);
    expect(session.currentRun.runId).toBe('r');
    expect(runStream.attachRunStream).not.toHaveBeenCalled();
  });

  it.each(['steerQueued', 'removeQueued', 'updateQueued'])(
    'ignores an old %s refusal during a replacement Session Steer',
    async (operation) => {
      const old = deferred();
      const current = deferred();
      const change = vi
        .fn()
        .mockReturnValueOnce(old.promise)
        .mockReturnValueOnce(current.promise);
      const { chatState, controller, listQueue } = setupController({
        operationOverrides: {
          steerQueueItem: change,
          updateQueueItem: change,
          removeFromQueue: change,
        },
      });
      const session = ensureSessionState(chatState, 'alpha', 'one');
      loadHistory(session, [], { items: [], generation: 'old' });
      startRun(session, { run_id: 'early' });
      session.queue = [{ id: 'old', content: 'First', steerable: true }];
      const pending = controller[operation](session, 'old', 'Edited');
      const message = { id: 'fresh', role: 'user', content: 'New turn' };
      loadHistory(session, [message], { items: [], generation: 'new' });
      startRun(session, { run_id: 'later' });
      session.queue = [{ id: 'new', content: 'Second', steerable: true }];
      const steering = controller.steerQueued(session, 'new');
      expect(session.steeringRequests).toEqual(['new']);
      old.reject(new Error('old-error'));
      expect(await pending).toBe(false);
      expect(session.actionError).toBe('');
      expect(listQueue).not.toHaveBeenCalled();
      expect(session.steeringRequests).toEqual(['new']);
      expect(session.messages).toEqual([message]);
      current.resolve({});
      expect(await steering).toBe(true);
    },
  );

  it('applies each connection snapshot object only once', () => {
    const { controller, runStream } = setupController();
    const snapshot = { active_runs: [] };

    expect(controller.applyConnectionSnapshot(snapshot)).toBe(true);
    expect(controller.applyConnectionSnapshot(snapshot)).toBe(false);
    expect(runStream.applyConnectionSnapshot).toHaveBeenCalledOnce();
  });

  it('re-syncs only the exact Project Agent matching a scoped Queue invalidation', async () => {
    const loadChatHistory = vi.fn().mockResolvedValue({
      history_generation: 'gen',
      incremental: true,
      owned_input: { generation_id: 'gen', writable: false },
    });
    const { chatState, controller, listQueue } = setupController({
      operationOverrides: { loadChatHistory },
      isDisplayedSession: (agentId, sessionId) =>
        agentId === 'builder@project-one' && sessionId === 'session-one',
    });
    const target = ensureSessionState(
      chatState,
      'builder@project-one',
      'session-one',
    );
    const other = ensureSessionState(
      chatState,
      'builder@project-two',
      'session-one',
    );
    other.queue = [{ id: 'held', content: 'Held' }];
    const scope = {
      agentId: 'builder',
      projectId: 'project-one',
      sessionId: 'session-one',
    };

    target.ownedInput = { generation_id: 'gen', writable: true };
    target.historyGeneration = 'gen';
    target.historyAfter = 'after';
    expect(controller.applyQueueInvalidation(scope)).toBe(true);
    expect(controller.applyQueueInvalidation(scope)).toBe(false);
    await vi.waitFor(() => expect(target.ownedInput.writable).toBe(false));
    expect(loadChatHistory).toHaveBeenCalledExactlyOnceWith(
      expect.objectContaining({ after: 'after' }),
    );
    await vi.waitFor(() => expect(listQueue).toHaveBeenCalledOnce());

    expect(listQueue).toHaveBeenCalledWith(
      'builder@project-one',
      'session-one',
    );
    expect(target.queue).toEqual([
      {
        id: 'queued-one',
        content: 'Next',
        editable: true,
        created_at: null,
        steerable: false,
        steering: false,
      },
    ]);
  });

  it.each([
    {
      change: 'its Run ended',
      refresh: (controller, sessionState) =>
        controller.refreshSessionQueue(sessionState),
    },
    {
      change: 'another window changed it',
      refresh: (controller, sessionState) =>
        controller.applyQueueInvalidation({
          agentId: sessionState.agentId,
          sessionId: sessionState.sessionId,
        }),
    },
  ])(
    'reads the Queue again after $change only where it is shown or holds items',
    async ({ refresh }) => {
      const { chatState, controller, listQueue } = setupController({
        isDisplayedSession: (agentId, sessionId) =>
          agentId === 'alpha' && sessionId === 'shown',
      });
      const shown = ensureSessionState(chatState, 'alpha', 'shown');
      const holding = ensureSessionState(chatState, 'alpha', 'holding');
      holding.queue = [{ id: 'next', content: 'Next' }];
      const background = ensureSessionState(chatState, 'worker', 'background');

      for (const sessionState of [shown, holding, background]) {
        refresh(controller, sessionState);
      }
      await vi.waitFor(() => expect(listQueue).toHaveBeenCalledTimes(2));

      expect(listQueue.mock.calls).toEqual([
        ['alpha', 'shown'],
        ['alpha', 'holding'],
      ]);
      expect(background.queue).toEqual([]);
    },
  );

  it('authoritatively replaces held Queue projections from a connection snapshot', () => {
    const { chatState, controller, onRestartQueueDiscarded } =
      setupController();
    const identitySession = ensureSessionState(
      chatState,
      'alpha',
      'session-one',
    );
    const projectSession = ensureSessionState(
      chatState,
      'builder@project-one',
      'session-two',
    );
    identitySession.queue = [
      { id: 'lost-one', content: 'Lost one' },
      { id: 'lost-two', content: 'Lost two' },
    ];
    projectSession.queue = [{ id: 'kept', content: 'Old text' }];

    controller.applyConnectionSnapshot({
      replay_status: 'epoch_changed',
      active_runs: [],
      queues: [
        {
          project_id: 'project-one',
          agent_id: 'builder',
          session_id: 'session-two',
          items: [{ id: 'kept', content: 'Server text', editable: true }],
        },
      ],
    });

    expect(identitySession.queue).toEqual([]);
    expect(projectSession.queue).toEqual([
      {
        id: 'kept',
        content: 'Server text',
        editable: true,
        created_at: null,
        steerable: false,
        steering: false,
      },
    ]);
    expect(onRestartQueueDiscarded).toHaveBeenCalledWith(2);
  });

  it('does not report Queue loss for a same-epoch replay gap', () => {
    const { chatState, controller, onRestartQueueDiscarded } =
      setupController();
    const sessionState = ensureSessionState(chatState, 'alpha', 'session-one');
    sessionState.queue = [{ id: 'stale', content: 'May have run' }];

    controller.applyConnectionSnapshot({
      replay_status: 'gap',
      active_runs: [],
      queues: [],
    });

    expect(sessionState.queue).toEqual([]);
    expect(onRestartQueueDiscarded).not.toHaveBeenCalled();
  });

  it('invalidates a pending Queue read when a newer connection snapshot arrives', async () => {
    const response = deferred();
    const { controller, chatState } = setupController({
      operationOverrides: { listQueue: vi.fn(() => response.promise) },
    });
    const session = ensureSessionState(chatState, 'alpha', 'session');
    const syncing = controller.syncSessionQueue(session);
    controller.applyConnectionSnapshot({ active_runs: [], queues: [] });
    response.resolve({ items: [{ id: 'obsolete', content: 'old' }] });
    await syncing;
    expect(session.queue).toEqual([]);
    controller.destroy();
  });

  it('reports Queue sync failures and closes subscriptions on destroy', async () => {
    const { chatState, controller, listQueue, runStream } = setupController();
    const sessionState = ensureSessionState(chatState, 'alpha', 'session-one');
    const error = new Error('offline');
    listQueue.mockRejectedValueOnce(error);

    await controller.syncSessionQueue(sessionState);
    expect(sessionState.queueSyncError).toBe(`${t('queue.syncError')} offline`);
    sessionState.actionError = 'another action';
    listQueue.mockResolvedValueOnce({ items: [] });
    await controller.syncSessionQueue(sessionState);
    controller.destroy();

    expect(sessionState.queueSyncError).toBe('');
    expect(sessionState.actionError).toBe('another action');
    expect(chatState.actionError).toBe('');
    expect(runStream.closeSubscriptions).toHaveBeenCalledOnce();
  });

  it('ignores an older Queue response that settles after a newer sync', async () => {
    const older = deferred();
    const newer = deferred();
    const listQueue = vi
      .fn()
      .mockReturnValueOnce(older.promise)
      .mockReturnValueOnce(newer.promise);
    const { chatState, controller } = setupController({
      operationOverrides: { listQueue },
    });
    const sessionState = ensureSessionState(chatState, 'alpha', 'session-one');

    const olderSync = controller.syncSessionQueue(sessionState);
    const newerSync = controller.syncSessionQueue(sessionState);
    newer.resolve({
      items: [{ id: 'new', content: 'Newest', editable: true }],
    });
    await newerSync;
    older.resolve({
      items: [{ id: 'old', content: 'Stale', editable: true }],
    });
    await olderSync;

    expect(sessionState.queue).toEqual([
      {
        id: 'new',
        content: 'Newest',
        editable: true,
        created_at: null,
        steerable: false,
        steering: false,
      },
    ]);
  });

  it('returns whether a Queue edit was saved and preserves failed edits', async () => {
    const content = 'With @notes.md and `@hidden.md`';
    const listFiles = vi
      .fn()
      .mockRejectedValueOnce(new Error('listing unavailable'))
      .mockResolvedValueOnce({ root: '/work', files: [] })
      .mockResolvedValueOnce({
        root: '/other',
        entries: [{ kind: 'file', name: 'notes.md' }],
      })
      .mockResolvedValueOnce({
        root: '/work',
        files: ['notes.md', 'hidden.md'],
      });
    const updateQueueItem = vi
      .fn()
      .mockResolvedValueOnce({ ok: true })
      .mockRejectedValueOnce(new Error('offline'));
    const { chatState, controller } = setupController({
      operationOverrides: {
        listFiles,
        updateQueueItem,
        listQueue: vi.fn().mockResolvedValue({
          items: [{ id: 'queued-one', content, editable: false }],
        }),
      },
    });
    const sessionState = ensureSessionState(chatState, 'alpha', 'session-one');
    sessionState.queue = [
      { id: 'queued-one', content: 'Original', editable: true },
    ];

    expect(
      await controller.updateQueued(sessionState, 'queued-one', content),
    ).toBe(false);
    expect(updateQueueItem).not.toHaveBeenCalled();
    expect(sessionState.queue[0].content).toBe('Original');
    expect(sessionState.actionError).toContain('listing unavailable');
    expect(
      await controller.updateQueued(sessionState, 'queued-one', content),
    ).toBe(false);
    expect(updateQueueItem).not.toHaveBeenCalled();
    expect(sessionState.queue[0].content).toBe('Original');
    expect(
      await controller.updateQueued(
        sessionState,
        'queued-one',
        content,
        'Original',
      ),
    ).toBe(true);
    expect(listFiles).toHaveBeenCalledWith('alpha', {
      sessionId: 'session-one',
    });
    expect(updateQueueItem).toHaveBeenCalledWith(
      'alpha',
      'session-one',
      'queued-one',
      content,
      {
        fileMentions: ['notes.md'],
        expectedFileRoot: '/work',
        expectedContent: 'Original',
      },
    );
    expect(sessionState.queue[0]).toMatchObject({
      content,
      editable: false,
    });

    expect(
      await controller.updateQueued(sessionState, 'queued-one', 'Unsaved'),
    ).toBe(false);
    expect(sessionState.queue[0].content).toBe(content);
    expect(sessionState.actionError).toBe(`${t('queue.editError')} offline`);
  });

  it.each(['invalidation', 'reconnect'])(
    'keeps a newer authoritative Queue from %s when an older edit reply arrives',
    async (snapshot) => {
      const acknowledgement = deferred();
      const reconciliation = deferred();
      let stored = { id: 'queued-one', content: 'Original', editable: true };
      let holdNextRead = false;
      const listQueue = vi.fn(() => {
        if (holdNextRead) {
          holdNextRead = false;
          return reconciliation.promise;
        }
        return Promise.resolve({ items: [structuredClone(stored)] });
      });
      const updateQueueItem = vi.fn((_agent, _session, _id, content) => {
        stored = { ...stored, content };
        return updateQueueItem.mock.calls.length === 1
          ? acknowledgement.promise
          : Promise.resolve({ ok: true });
      });
      const { chatState, controller } = setupController({
        isDisplayedSession: () => true,
        operationOverrides: { updateQueueItem, listQueue },
      });
      const session = ensureSessionState(chatState, 'alpha', 'one');
      session.queue = [structuredClone(stored)];
      const editing = controller.updateQueued(session, stored.id, 'Window A');
      stored = { ...stored, content: 'Window B' };
      if (snapshot === 'invalidation') {
        controller.applyQueueInvalidation({
          agentId: 'alpha',
          sessionId: 'one',
        });
        await Promise.resolve();
      } else {
        controller.applyConnectionSnapshot({
          active_runs: [],
          queues: [{ agent_id: 'alpha', session_id: 'one', items: [stored] }],
        });
      }
      expect(session.queue[0].content).toBe('Window B');

      holdNextRead = true;
      acknowledgement.resolve({ ok: true });
      await Promise.resolve();
      // Even while the replacement read is pending, the old submitted text
      // must never reappear (and seed a later editor with a stale value).
      expect(session.queue[0].content).toBe('Window B');
      reconciliation.resolve({ items: [structuredClone(stored)] });
      expect(await editing).toBe(true);
      expect(session.queue[0].content).toBe('Window B');

      expect(
        await controller.updateQueued(session, stored.id, 'Window B continued'),
      ).toBe(true);
      expect(session.queue[0].content).toBe('Window B continued');
      controller.destroy();
    },
  );

  it('reconciles independent Queue edits whose replies arrive in reverse order', async () => {
    const first = deferred();
    const second = deferred();
    const stored = [
      { id: 'first', content: 'Original first', editable: true },
      { id: 'second', content: 'Original second', editable: true },
    ];
    const { chatState, controller } = setupController({
      operationOverrides: {
        updateQueueItem: vi.fn((_agent, _session, id, content) => {
          stored.find((item) => item.id === id).content = content;
          return (id === 'first' ? first : second).promise;
        }),
        listQueue: vi.fn(() =>
          Promise.resolve({ items: structuredClone(stored) }),
        ),
      },
    });
    const session = ensureSessionState(chatState, 'alpha', 'one');
    session.queue = structuredClone(stored);
    const edits = [
      controller.updateQueued(session, 'first', 'Edited first'),
      controller.updateQueued(session, 'second', 'Edited second'),
    ];
    second.resolve({ ok: true });
    expect(await edits[1]).toBe(true);
    expect(session.queue).toMatchObject(stored);
    first.resolve({ ok: true });
    expect(await edits[0]).toBe(true);
    expect(session.queue).toMatchObject(stored);
    controller.destroy();
  });

  it.each(['edit', 'remove'])(
    'explains a Queue %s rejected because the item is being steered',
    async (mutation) => {
      const steering = Object.assign(new Error('raw server text'), {
        code: 'queue_item_steering',
      });
      const listQueue = vi.fn().mockResolvedValue({
        items: [{ id: 'old', content: 'Original', steering: true }],
      });
      const { chatState, controller } = setupController({
        operationOverrides: {
          listQueue,
          updateQueueItem: vi.fn().mockRejectedValue(steering),
          removeFromQueue: vi.fn().mockRejectedValue(steering),
        },
      });
      const session = ensureSessionState(chatState, 'alpha', 'one');
      session.queue = [{ id: 'old', content: 'Original', editable: true }];

      if (mutation === 'edit') {
        expect(await controller.updateQueued(session, 'old', 'Edited')).toBe(
          false,
        );
      } else {
        await controller.removeQueued(session, 'old');
      }

      expect(session.actionError).toBe(t('queue.steeringLocked'));
      expect(listQueue).toHaveBeenCalledOnce();
      expect(session.queue[0]).toMatchObject({ id: 'old', steering: true });
    },
  );

  it.each(['edit', 'remove', 'enqueue'])(
    'keeps an accepted Queue %s when an earlier list response arrives later',
    async (mutation) => {
      const stale = deferred();
      const original = { id: 'old', content: 'Original', editable: true };
      const added = { id: 'new', content: 'New queued text', editable: true };
      let serverItems = [original, added];
      const { chatState, controller } = setupController({
        operationOverrides: {
          listQueue: vi
            .fn()
            .mockReturnValueOnce(stale.promise)
            .mockImplementation(async () => ({ items: serverItems })),
          updateQueueItem: vi.fn(async () => {
            serverItems = [{ ...original, content: 'Edited' }, added];
            return { ok: true };
          }),
          removeFromQueue: vi.fn(async () => {
            serverItems = [added];
            return { ok: true };
          }),
          startChatRun: vi.fn().mockResolvedValue({
            queued: true,
            item: added,
          }),
        },
      });
      const session = ensureSessionState(chatState, 'alpha', 'one');
      session.queue = [structuredClone(original)];
      const pendingSync = controller.syncSessionQueue(session);
      if (mutation === 'edit')
        await controller.updateQueued(session, 'old', 'Edited');
      if (mutation === 'remove') await controller.removeQueued(session, 'old');
      if (mutation === 'enqueue')
        await controller.sendMessage(session, 'New queued text');
      const accepted = structuredClone(session.queue);
      expect(accepted).toMatchObject(serverItems);

      stale.resolve({ items: [original] });
      await pendingSync;

      expect(session.queue).toEqual(accepted);
    },
  );
});

describe('Run controls and cancellation', () => {
  it.each([
    'new generation',
    'new generation after a live start',
    'History reset',
    'History reset after a live start',
    'local edit',
  ])(
    'retires pending controls and their replies on replacement by a %s',
    async (replacement) => {
      const failed = deferred();
      const accepted = deferred();
      const next = deferred();
      const nextCancel = deferred();
      const controlRun = vi
        .fn()
        .mockReturnValueOnce(failed.promise)
        .mockReturnValueOnce(next.promise);
      const { controller, chatState, runStream } = setupController({
        operationOverrides: {
          controlRun,
          cancelToolCall: () => failed.promise,
          stopCommand: () => failed.promise,
          cancelRun: (id) =>
            id === 'run-two' ? nextCancel.promise : accepted.promise,
          stopAll: () => accepted.promise,
          editChatMessage: async () => {
            // The stream can announce the edited Run before admission returns.
            startRun(session, { run_id: 'run-two' });
            return { run_id: 'run-two' };
          },
        },
      });
      const session = ensureSessionState(chatState, 'alpha', 'one');
      startRun(session, { run_id: 'run-one', status: 'running' });
      // A Run can be announced before its first History identifies the Session.
      const cancelling = controller.cancelActiveRun(session);
      const message = { id: 'original', role: 'user', content: 'Original' };
      loadHistory(session, [message], {
        generation: 'first',
        activeRunId: 'run-one',
      });
      expect(session.cancellingRunIds).toEqual(['run-one']);
      const pending = [
        cancelling,
        controller.controlRun(session, 'compact'),
        controller.cancelTool({
          sessionState: session,
          runId: 'run-one',
          toolCallId: 'tool',
        }),
        controller.stopCommand({ sessionState: session, commandId: 'command' }),
        controller.stopAll(session),
      ];
      session.actionError = 'first error';
      const earlyStart = replacement.endsWith('after a live start');
      if (replacement === 'local edit' || earlyStart) {
        appendRunEvent(session, {
          run_id: 'run-one',
          sequence: 2,
          type: 'run_completed',
        });
      }
      let cancel;
      if (earlyStart) {
        startRun(session, { run_id: 'run-two' });
        cancel = controller.cancelActiveRun(session);
      }
      if (replacement === 'local edit') {
        await controller.editMessage(session, 'original', 'Edited');
      } else {
        const newGeneration = replacement.startsWith('new generation');
        loadHistory(session, [], {
          generation: newGeneration ? 'second' : 'first',
          activeRunId: 'run-two',
          reset: !newGeneration,
        });
        startRun(session, { run_id: 'run-two', status: 'running' });
      }
      expect(session.actionError).toBe('');
      expect(session.cancellingRunIds).toEqual(earlyStart ? ['run-two'] : []);
      expect(session.stoppingAll).toBe(false);
      const compact = controller.controlRun(session, 'compact');
      expect(controlRun).toHaveBeenCalledTimes(2);
      session.actionError = 'second error';
      accepted.resolve({ run_id: 'run-one', stopped: 1 });
      failed.reject(new Error('former Session'));
      await Promise.all(pending);
      expect(runStream.mergeRunResponse).not.toHaveBeenCalled();
      expect(session.actionError).toBe('second error');
      expect(session.pendingRunControls.compact).toBe(true);
      if (earlyStart) {
        expect(session.cancellingRunIds).toEqual(['run-two']);
        nextCancel.reject(new Error('cancel failed'));
        await cancel;
        expect(session.cancellingRunIds).toEqual([]);
        expect(session.actionError).toContain('cancel failed');
      }
      next.resolve({ run_id: 'run-two' });
      await compact;
      controller.destroy();
    },
  );

  it('submits controls to the captured Session and coalesces clicks', async () => {
    let resolve;
    const controlRun = vi.fn(
      () =>
        new Promise((done) => {
          resolve = done;
        }),
    );
    const { controller, chatState, runStream } = setupController({
      operationOverrides: { controlRun },
    });
    const session = ensureSessionState(chatState, 'agent@project', 'session');
    startRun(session, { run_id: 'one', status: 'running' });
    const pending = controller.controlRun(session, 'compact');
    loadHistory(session, [], { reset: true, activeRunId: 'one' });
    await controller.controlRun(session, 'compact');
    expect(controlRun).toHaveBeenCalledTimes(1);
    expect(controlRun).toHaveBeenCalledWith({
      agentId: 'agent@project',
      sessionId: 'session',
      runId: 'one',
      action: 'compact',
      toolCallId: undefined,
    });
    const response = { run_id: 'one', controls: { compaction: 'pending' } };
    resolve(response);
    await pending;
    expect(runStream.mergeRunResponse).toHaveBeenCalledWith(session, response);
    expect(session.pendingRunControls).toEqual({});
    controller.destroy();
  });

  it('merges a terminal cancel response and reconciles durable Tool history', async () => {
    const cancelledRun = {
      run_id: 'run-cancelled',
      status: 'cancelled',
      events: [
        {
          type: 'run_cancelled',
          run_id: 'run-cancelled',
          sequence: 2,
          payload: { status: 'cancelled' },
        },
      ],
    };
    const cancelRun = vi.fn().mockResolvedValue(cancelledRun);
    const loadChatHistory = vi.fn().mockResolvedValue({
      runs: [{ run_id: 'run-cancelled', status: 'cancelled', complete: true }],
      active_run: null,
      items: [
        assistantRun(
          'run-cancelled',
          [
            toolItem({
              id: 'call-one',
              name: 'bash',
              arguments: { command: 'first command' },
              status: 'cancelled',
            }),
            toolItem({
              id: 'call-two',
              name: 'bash',
              arguments: { command: 'second command' },
              status: 'cancelled',
            }),
          ],
          { status: 'cancelled', source: 'history' },
        ),
      ],
      messages: [
        {
          id: 'assistant-tools',
          role: 'assistant',
          run_id: 'run-cancelled',
          tool_calls: [
            {
              id: 'call-one',
              name: 'bash',
              arguments: { command: 'first command' },
            },
            {
              id: 'call-two',
              name: 'bash',
              arguments: { command: 'second command' },
            },
          ],
        },
        {
          id: 'run-summary',
          role: 'run_summary',
          run_id: 'run-cancelled',
          status: 'cancelled',
        },
      ],
    });
    const { chatState, controller, runStream } = setupController({
      operationOverrides: { cancelRun, loadChatHistory },
    });
    runStream.mergeRunResponse.mockImplementation((state, run) => {
      for (const event of run.events) {
        appendRunEvent(state, event);
      }
      return true;
    });
    const sessionState = ensureSessionState(chatState, 'alpha', 'session-one');
    startRun(sessionState, {
      run_id: 'run-cancelled',
      status: 'running',
      sse_url: '/api/runs/run-cancelled/events',
    });

    await controller.cancelActiveRun(sessionState);

    expect(cancelRun).toHaveBeenCalledWith('run-cancelled', {
      reason: 'user',
    });
    expect(runStream.mergeRunResponse).toHaveBeenCalledWith(
      sessionState,
      cancelledRun,
    );
    expect(loadChatHistory).toHaveBeenCalledWith({
      agent_id: 'alpha',
      session_id: 'session-one',
      limit: 100,
      child_limit: 100,
    });
    expect(sessionState.currentRun).toBeNull();
    expect(visibleTimelineItemsForRender(sessionState)[0].tools).toEqual([
      expect.objectContaining({
        toolCallId: 'call-one',
        status: 'cancelled',
      }),
      expect.objectContaining({
        toolCallId: 'call-two',
        status: 'cancelled',
      }),
    ]);
    expect(sessionState.cancellingRunIds).toEqual([]);
  });

  it('keeps pending cancellation on its exact Session and Run across navigation and successors', async () => {
    const first = deferred();
    const second = deferred();
    const successor = deferred();
    const cancelRun = vi
      .fn()
      .mockReturnValueOnce(first.promise)
      .mockReturnValueOnce(second.promise)
      .mockReturnValueOnce(successor.promise);
    const { chatState, controller } = setupController({
      operationOverrides: { cancelRun },
    });
    const a = ensureSessionState(chatState, 'alpha', 'one');
    const b = ensureSessionState(chatState, 'beta', 'two');
    a.currentRun = { runId: 'a', status: 'running' };
    b.currentRun = { runId: 'b', status: 'running' };
    const cancellingA = controller.cancelActiveRun(a);
    await controller.cancelActiveRun(a);
    expect(cancelRun).toHaveBeenCalledTimes(1);
    expect(a.cancellingRunIds).toEqual(['a']);
    expect(b.cancellingRunIds).toEqual([]);
    const cancellingB = controller.cancelActiveRun(b);
    a.currentRun = { runId: 'a-next', status: 'running' };
    expect(a.cancellingRunIds).not.toContain('a-next');
    const cancellingNext = controller.cancelActiveRun(a);
    first.reject(new Error('old cancellation failed'));
    await cancellingA;
    expect(a.actionError).toBe('');
    expect(a.cancellingRunIds).toEqual(['a-next']);
    expect(b.cancellingRunIds).toEqual(['b']);
    second.reject(new Error('cancel b failed'));
    successor.reject(new Error('cancel successor failed'));
    await Promise.all([cancellingB, cancellingNext]);
    expect(a.cancellingRunIds).toEqual([]);
    expect(b.cancellingRunIds).toEqual([]);
    expect(cancelRun.mock.calls.map(([id]) => id)).toEqual([
      'a',
      'b',
      'a-next',
    ]);
  });

  const running = { status: 'running', stillRunning: false };
  const lingering = { status: 'completed', stillRunning: true };
  it.each([
    [
      'shows the status it reports at once',
      running,
      () => Promise.resolve({ stopped: true, status: 'stopped' }),
      { status: 'stopped', stillRunning: false },
      '',
    ],
    [
      'shows that nothing of an ended command runs any longer',
      lingering,
      () => Promise.resolve({ stopped: true, status: 'completed' }),
      { status: 'completed', stillRunning: false },
      '',
    ],
    [
      'shows a command the server no longer knows as ended',
      running,
      () =>
        Promise.reject(
          new ApiClientError('command_not_found', 'Unknown command'),
        ),
      { status: 'ended', stillRunning: false },
      '',
    ],
    [
      'reports a failed stop and keeps the known state',
      lingering,
      () => Promise.reject(new ApiClientError('network_error', 'Offline')),
      lingering,
      `${t('chat.cancelBackgroundTaskError')} Offline`,
    ],
  ])(
    'stops a background command by its command id and %s',
    async (_label, known, reply, shown, actionError) => {
      const stopCommand = vi.fn(reply);
      const { chatState, controller } = setupController({
        operationOverrides: { stopCommand },
      });
      const sessionState = ensureSessionState(
        chatState,
        'builder@project-one',
        'session-one',
      );
      controller.applyCommandStatuses({
        cmd_one: { ...known, sessionId: 'session-one' },
      });

      await expect(
        controller.stopCommand({ sessionState, commandId: 'cmd_one' }),
      ).resolves.toBe(!actionError);

      expect(stopCommand).toHaveBeenCalledWith('session-one', 'cmd_one');
      expect(chatState.commandStatuses).toEqual({
        'session-one': { cmd_one: shown },
      });
      expect(sessionState.actionError).toBe(actionError);
    },
  );

  it("reads a command's output, follows its state and tells when the command is gone", async () => {
    const loadCommandOutput = vi
      .fn()
      .mockResolvedValueOnce({
        status: 'completed',
        still_running: true,
        output: 'done',
      })
      .mockRejectedValueOnce(
        new ApiClientError('command_not_found', 'Unknown command'),
      )
      .mockRejectedValueOnce(new ApiClientError('network_error', 'Offline'));
    const { chatState, controller } = setupController({
      operationOverrides: { loadCommandOutput },
    });
    const sessionState = ensureSessionState(
      chatState,
      'builder@project-one',
      'session-one',
    );
    const read = (commandId) =>
      controller.loadCommandOutput({ sessionState, commandId });

    await expect(read('cmd_one')).resolves.toEqual({
      ok: true,
      status: 'completed',
      stillRunning: true,
      output: 'done',
    });
    expect(loadCommandOutput).toHaveBeenCalledWith('session-one', 'cmd_one');
    await expect(read('cmd_two')).resolves.toEqual({
      ok: false,
      error: 'Unknown command',
      gone: true,
    });
    await expect(read('cmd_three')).resolves.toEqual({
      ok: false,
      error: 'Offline',
      gone: false,
    });
    expect(chatState.commandStatuses).toEqual({
      'session-one': {
        cmd_one: { status: 'completed', stillRunning: true },
        cmd_two: { status: 'ended', stillRunning: false },
      },
    });
  });
});
