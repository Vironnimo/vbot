// @vitest-environment jsdom
import { describe, expect, it, vi } from 'vitest';

import {
  applyConnectionSnapshotMock,
  cancelRunMock,
  closeSubscriptionForMock,
  createAgent,
  createChatRpcMock,
  findCancelRunButton,
  findNewSessionButton,
  flushSync,
  historyReads,
  listQueueMock,
  listedSessions,
  message,
  openSessionList,
  rpcCalls,
  rpcMock,
  runEventSource,
  runServerEvent,
  runningRun,
  sendComposerMessage,
  setInputValue,
  settle,
  setupChatViewTestSuite,
  subscribeRunEventsMock,
  testChatStateRefs,
  waitForCondition,
  waitForText,
} from './ChatView.support.js';
import { createChatViewParentHarness } from './ChatView.parent.support.svelte.js';
import { reactiveProps } from './reactiveProps.support.svelte.js';
import { createRunEventFeed } from '../../lib/runEventFeed.svelte.js';
import { loadHistory } from '../../lib/chatState.js';
import { sessionActivityFromSnapshot } from '../../lib/sessionActivity.js';
import { t } from '../../lib/i18n.js';
import {
  assistantRun,
  messageItem,
  outputItem,
  toolItem,
} from './timelineItems.support.js';

const alphaProps = () => ({
  sharedAgents: [createAgent()],
  sharedSelectedAgentId: 'alpha',
});

const subAgentRow = () => document.querySelector('.subagent-tool-event');
// A Sub-Agent row's state as its status label shows it: a spinner while it
// runs, otherwise the outcome the label names (none for a plain success).
const subAgentState = () => {
  const row = subAgentRow();
  if (!row) return null;
  if (row.querySelector('.te-spinner')) return 'running';
  return row.querySelector('.te-time')?.dataset.status ?? 'success';
};

async function openListedSession() {
  await openSessionList();
  await waitForCondition(() =>
    Boolean(document.querySelector('.session-row__select')),
  );
  document.querySelector('.session-row__select').click();
}

// Starts a Run from the composer and returns its event source.
async function startRun(runId, content) {
  await waitForText('Hello');
  sendComposerMessage(content);
  await waitForCondition(() => subscribeRunEventsMock.mock.calls.length === 1);
  const source = runEventSource(runId);
  source.emit('timeline_snapshot', {
    items: [assistantRun(runId, [])],
    state: { status: 'running' },
  });
  return source;
}

// The server announces the child before its spawning Tool returns.
function emitSubAgentSpawn(source, callId, spawn, { afterStart } = {}) {
  const row = toolItem({
    id: callId,
    name: 'subagent',
    arguments: {
      action: 'run',
      agent_id: 'alpha',
      content: 'Inspect the project',
    },
    subAgentSession: spawn,
  });
  source.emit('timeline_update', {
    run: { id: `assistant-run-${source.runId}` },
    children: [row],
  });
  flushSync();
  afterStart?.();
  source.emit('timeline_update', {
    run: { id: `assistant-run-${source.runId}` },
    children: [
      toolItem({
        ...row,
        result: { ok: true, data: spawn },
        status: 'success',
      }),
    ],
  });
  flushSync();
}

// Serves `sub-session-1` History from `subSessionHistory` (or fails with it
// when it is an Error) for the sub-agent status checks; the parent Run starts
// as `run-parent`.
function serveSubAgentHistory(subSessionHistory) {
  const fallback = createChatRpcMock({
    streamResponse: runningRun('run-parent'),
  });
  rpcMock.mockImplementation(async (method, params) => {
    if (method !== 'chat.timeline' || params?.session_id !== 'sub-session-1') {
      return fallback(method, params);
    }
    if (subSessionHistory instanceof Error) throw subSessionHistory;
    return subSessionHistory;
  });
}

const subSessionHistory = (overrides = {}) => ({
  session_id: 'sub-session-1',
  messages: [],
  has_more: false,
  ...overrides,
});

const statusChecks = () =>
  rpcCalls('chat.timeline').filter(
    (params) => params.session_id === 'sub-session-1' && params.limit === 20,
  ).length;

describe('ChatView Runs', () => {
  const chat = setupChatViewTestSuite();

  it('keeps the follow-up above the Agent from submission through an empty Run and its confirmed input', async () => {
    const response = Promise.withResolvers();
    rpcMock.mockImplementation(
      createChatRpcMock({ streamHandler: () => response.promise }),
    );
    const runEvents = createRunEventFeed();
    await chat.mountChat({ ...alphaProps(), runEvents });
    await waitForText('Hello');
    const users = () =>
      Array.from(
        document.querySelectorAll('.messages .msg.user .msg-content'),
        (node) => node.textContent.trim(),
      );
    const content = 'Follow up';
    sendComposerMessage(content);
    expect(document.querySelector('.msg-input').value).toBe('');
    expect(users()).toEqual([content]);
    response.resolve(runningRun('next'));
    await waitForCondition(
      () => subscribeRunEventsMock.mock.calls.length === 1,
    );
    runEvents.append(
      runServerEvent('run_started', {
        sequence: 1,
        run_id: 'next',
        agent_id: 'alpha',
        session_id: 'session-1',
        status: 'running',
      }),
    );
    const source = runEventSource('next');
    const run = assistantRun('next', []);
    source.emit('timeline_snapshot', {
      items: [run],
      state: { status: 'running' },
    });
    flushSync();
    expect(users()).toEqual([content]);
    expect(
      document
        .querySelector('.msg.user')
        .compareDocumentPosition(document.querySelector('.assistant-run')) &
        Node.DOCUMENT_POSITION_FOLLOWING,
    ).toBeTruthy();
    source.emit('timeline_snapshot', {
      items: [
        messageItem(message('confirmed', content, 'user'), { runId: 'next' }),
        run,
      ],
    });
    flushSync();
    expect(users()).toEqual([content]);
    expect(
      document.querySelector('[data-search-message="confirmed"]'),
    ).toBeTruthy();
  });

  it.each(['queue first', 'timeline first'])(
    'keeps a Steer at the tail through Tool calls until delivery (%s)',
    async (order) => {
      const request = Promise.withResolvers();
      const item = {
        id: 'correct',
        content: 'Check both',
        steerable: true,
        editable: true,
      };
      const other = {
        id: 'later',
        content: 'For later',
        steerable: true,
        editable: true,
      };
      const repeated = { ...item, id: 'repeat', steering: true };
      listQueueMock.mockResolvedValue({ items: [item, other, repeated] });
      const base = createChatRpcMock({
        activeRuns: { 'session-1': runningRun('active') },
      });
      rpcMock.mockImplementation((method, params) =>
        method === 'chat.queue_steer' ? request.promise : base(method, params),
      );
      await chat.mountChat(alphaProps());
      await waitForText(other.content);
      const source = runEventSource('active');
      const draw = (children) => {
        source.emit('timeline_snapshot', {
          items: [assistantRun('active', children)],
          state: { status: 'running' },
        });
        flushSync();
      };
      draw([]);
      const tail = () => document.querySelector('.messages .msg.user');
      const tray = () => document.querySelector('.queued-messages');
      const steer = Array.from(
        document.querySelectorAll('.queued-messages button'),
      ).find((node) => node.textContent.trim() === t('queue.steer'));
      steer.click();
      flushSync();
      expect(tray().textContent).not.toContain(item.content);
      expect(tray().textContent).toContain(other.content);
      expect(tail().textContent).toContain(item.content);
      const tool = toolItem();
      draw([tool]);
      expect(tail().querySelector('[role=status]')).toBeTruthy();
      expect(
        document
          .querySelector('.assistant-run')
          .compareDocumentPosition(tail()) & Node.DOCUMENT_POSITION_FOLLOWING,
      ).toBeTruthy();
      const confirmQueue = async () => {
        listQueueMock.mockResolvedValue({ items: [other, repeated] });
        request.resolve({});
        await settle();
      };
      if (order === 'queue first') await confirmQueue();
      expect(tail().textContent).toContain(item.content);
      draw([
        tool,
        {
          id: 'confirmed',
          type: 'user_message',
          queueItemId: item.id,
          content: item.content,
          message: message('confirmed', item.content, 'user'),
        },
      ]);
      const rows = () =>
        Array.from(document.querySelectorAll('.messages .msg.user'));
      expect(rows()).toHaveLength(2);
      expect(rows()[0].querySelector('[role=status]')).toBeNull();
      expect(rows()[1].querySelector('[role=status]')).toBeTruthy();
      if (order === 'timeline first') await confirmQueue();
      expect(rows()).toHaveLength(2);
      expect(
        rows().every((row) => row.textContent.includes(item.content)),
      ).toBe(true);
    },
  );

  it.each(['queued', 'removed', 'steering'])(
    'reconciles a refused Steer with the server state (%s)',
    async (state) => {
      const item = {
        id: 'retry',
        content: 'Stick to the plan',
        steerable: true,
        editable: true,
      };
      const request = Promise.withResolvers();
      listQueueMock.mockResolvedValue({ items: [item] });
      const base = createChatRpcMock({
        activeRuns: { 'session-1': runningRun('active') },
      });
      rpcMock.mockImplementation((method, params) =>
        method === 'chat.queue_steer' ? request.promise : base(method, params),
      );
      const props = reactiveProps(alphaProps());
      await chat.mountChat(props);
      await waitForText(item.content);
      document.querySelector('.queued-messages__actions button').click();
      flushSync();
      expect(document.querySelector('.messages .msg.user')).toBeTruthy();
      const refresh = async (items) => {
        listQueueMock.mockResolvedValue({ items });
        props.queueInvalidation = { agentId: 'alpha', sessionId: 'session-1' };
        flushSync();
        await settle(2);
      };
      // Another window may have removed this item or steered it first.
      if (state === 'steering') await refresh([{ ...item, steering: true }]);
      if (state !== 'queued') await refresh([]);
      request.reject(new Error('Refused'));
      await waitForCondition(() =>
        Boolean(testChatStateRefs[0].sessions['alpha::session-1'].actionError),
      );
      const preview = document.querySelector('.messages .msg.user');
      if (state === 'steering')
        expect(preview.textContent).toContain(item.content);
      else expect(preview).toBeNull();
      const queue = document.querySelector('.queued-messages');
      if (state === 'queued') {
        expect(
          queue.querySelector('.queued-messages__actions button'),
        ).toBeTruthy();
        expect(queue.textContent).toContain(item.content);
      } else expect(queue).toBeNull();
    },
  );

  it('continues only the offered Run without submitting the draft and reconciles a refusal', async () => {
    const pending = Promise.withResolvers();
    const history = {
      history_generation: 'generation-1',
      retry_run_id: null,
      items: [
        assistantRun('older', [], { status: 'failed' }),
        assistantRun('failed', [], { status: 'failed' }),
      ],
    };
    const fallback = createChatRpcMock();
    rpcMock.mockImplementation(async (method, params) => {
      if (method === 'chat.retry') {
        if (params.run_id === 'failed') return pending.promise;
        history.retry_run_id = null;
        throw new Error('Already continued elsewhere');
      }
      const result = await fallback(method, params);
      return method === 'chat.timeline' ? { ...result, ...history } : result;
    });
    const props = reactiveProps(alphaProps());
    const retries = () =>
      [...document.querySelectorAll('.run-footer button')].filter(
        (button) => button.textContent.trim() === t('chat.retryRun'),
      );
    listQueueMock.mockResolvedValueOnce({
      items: [{ id: 'queued', content: 'Next' }],
    });
    await chat.mountChat(props, { ready: null });
    await waitForCondition(() =>
      Boolean(document.querySelector('.run-footer')),
    );
    expect(retries()).toHaveLength(0);
    history.retry_run_id = 'failed';
    props.queueInvalidation = { agentId: 'alpha', sessionId: 'session-1' };
    await waitForCondition(() => retries().length === 1);

    const input = document.querySelector('.msg-input');
    setInputValue(input, 'Unsent draft');
    const [retry] = retries();
    retry.click();
    retry.click();
    flushSync();
    expect(retry.disabled).toBe(true);
    expect(rpcCalls('chat.retry')).toEqual([
      {
        agent_id: 'alpha',
        session_id: 'session-1',
        run_id: 'failed',
        expected_generation_id: 'generation-1',
      },
    ]);
    pending.resolve(runningRun('continuation'));
    await waitForCondition(
      () => subscribeRunEventsMock.mock.calls.length === 1,
    );
    expect(retries()).toHaveLength(0);
    expect(rpcCalls('chat.stream')).toEqual([]);
    expect(input.value).toBe('Unsent draft');

    const interrupted = assistantRun('continuation', [], {
      status: 'interrupted',
    });
    history.items = [...history.items, interrupted];
    history.retry_run_id = 'continuation';
    runEventSource('continuation').emit('timeline_snapshot', {
      terminal: true,
      items: [interrupted],
      state: { status: 'interrupted' },
    });
    await waitForCondition(() => retries().length === 1);
    retries()[0].click();
    await waitForText('Already continued elsewhere');
    await waitForCondition(() => retries().length === 0);
    expect(input.value).toBe('Unsent draft');
  });

  it('sends from the displayed Session generation and keeps a refused draft', async () => {
    const generation = 'displayed-generation';
    const refusal = 'The original Session is no longer at this address.';
    const fallback = createChatRpcMock({
      streamHandler: (params) => {
        if (params.expected_generation_id === generation)
          throw new Error(refusal);
        return runningRun('replacement-run');
      },
    });
    rpcMock.mockImplementation(async (method, params) => {
      const result = await fallback(method, params);
      return method === 'chat.timeline'
        ? { ...result, history_generation: generation }
        : result;
    });
    await chat.mountChat(alphaProps(), { ready: null });
    await waitForText('Hello');

    const draft = 'Send only to this Session';
    sendComposerMessage(draft);
    await waitForCondition(() => rpcCalls('chat.stream').length > 0);
    expect(rpcCalls('chat.stream')).toMatchObject([
      { session_id: 'session-1', expected_generation_id: generation },
    ]);
    await waitForText(refusal);
    expect(document.querySelector('.messages').textContent).not.toContain(
      draft,
    );
    expect(document.querySelector('.msg-input').value).toBe(draft);
    expect(subscribeRunEventsMock).not.toHaveBeenCalled();
  });

  it('keeps a newer draft and offers the refused text for copying', async () => {
    const response = Promise.withResolvers();
    rpcMock.mockImplementation(
      createChatRpcMock({ streamHandler: () => response.promise }),
    );
    await chat.mountChat(alphaProps());
    await waitForText('Hello');
    sendComposerMessage('First message');
    const input = document.querySelector('.msg-input');
    setInputValue(input, 'Next draft');
    const clipboard = vi.fn().mockResolvedValue(undefined);
    const previous = Object.getOwnPropertyDescriptor(navigator, 'clipboard');
    Object.defineProperty(navigator, 'clipboard', {
      configurable: true,
      value: { writeText: clipboard },
    });
    try {
      response.reject(new Error('Rejected first message'));
      await waitForText('Rejected first message');
      expect(input.value).toBe('Next draft');
      document
        .querySelector(
          '[role="alert"] [aria-label="' + t('chat.copyUserMessage') + '"]',
        )
        .click();
      expect(clipboard).toHaveBeenCalledWith('First message');
    } finally {
      if (previous) Object.defineProperty(navigator, 'clipboard', previous);
      else delete navigator.clipboard;
    }
  });

  it('closes an accepted edit without applying its Run to replacement History', async () => {
    const pending = Promise.withResolvers();
    const original = { ...message('first', 'Hello', 'user'), editable: true };
    const fallback = createChatRpcMock({
      sessionMessages: { 'session-1': [original] },
    });
    rpcMock.mockImplementation(async (method, params) => {
      if (method === 'chat.edit') return pending.promise;
      const result = await fallback(method, params);
      return method === 'chat.timeline'
        ? { ...result, history_generation: 'original' }
        : result;
    });
    await chat.mountChat(alphaProps());
    document.querySelector('.message-edit').click();
    flushSync();
    const editor = document.querySelector('.message-edit-form textarea');
    setInputValue(editor, 'Edit');
    document.querySelector('.message-edit-actions .btn-primary').click();
    await waitForCondition(() => rpcCalls('chat.edit').length === 1);

    const next = { ...original, content: 'Replacement' };
    loadHistory(testChatStateRefs[0].sessions['alpha::session-1'], [next], {
      generation: 'replacement',
      items: [messageItem(next)],
    });
    flushSync();
    // The replacement owns its own rows immediately, even while the
    // previous Session's edit is waiting for acknowledgement.
    expect(editor.isConnected).toBe(false);
    expect(document.body.textContent).toContain('Replacement');
    pending.resolve(runningRun('old'));
    await settle();
    expect(document.body.textContent).toContain('Replacement');
    expect(document.querySelector('.message-edit-form')).toBeNull();
    expect(subscribeRunEventsMock).not.toHaveBeenCalled();
  });

  // A background sub-agent row whose child Run `child-run` is running. The
  // row is running as soon as the child Session starts, before the spawn
  // result arrives.
  async function mountRunningSubAgent() {
    await chat.mountChat(alphaProps(), { ready: null });
    const source = await startRun('run-parent', 'Spawn background sub-agent');
    emitSubAgentSpawn(
      source,
      'call-running',
      {
        agent_id: 'alpha',
        session_id: 'sub-session-1',
        run_id: 'child-run',
        status: 'running',
      },
      {
        afterStart: () => {
          expect(subAgentState()).toBe('running');
        },
      },
    );
    expect(subAgentState()).toBe('running');
    return source;
  }

  // A new parent-Run event re-renders the Timeline, which reconciles every
  // sub-agent row again.
  function rerenderTimeline(source, callId) {
    source.emit('timeline_update', {
      run: { id: `assistant-run-${source.runId}` },
      children: [
        toolItem({ id: callId, name: 'read', arguments: { path: 'notes.md' } }),
      ],
    });
    flushSync();
  }

  const clickSubAgentCancel = () =>
    subAgentRow().querySelector('[data-cancel="subagent"]').click();

  describe('run stream', () => {
    it('applies a live command status without a reactive update loop', async () => {
      rpcMock.mockImplementation(createChatRpcMock());
      await chat.mountChat({
        commandStatuses: {
          cmd_test: {
            status: 'completed',
            stillRunning: false,
            sessionId: 'session-one',
          },
        },
      });

      const input = document.querySelector('textarea');
      setInputValue(input, 'Continue after completion');
      flushSync();
      expect(input.value).toBe('Continue after completion');
      expect(
        document.querySelector('[aria-label="Send message"]').disabled,
      ).toBe(false);
    });

    it('renders server-batched text and applies its incremental append in the same row', async () => {
      rpcMock.mockImplementation(
        createChatRpcMock({ streamResponse: runningRun('run-batched') }),
      );
      await chat.mountChat({}, { ready: null });
      const source = await startRun('run-batched', 'Start batched stream');
      source.emit('timeline_update', {
        run: { id: 'assistant-run-run-batched' },
        children: [outputItem('Streamed ', { id: 'answer', streaming: true })],
      });
      flushSync();
      expect(document.body.textContent).toContain('Streamed');
      source.emit('timeline_update', {
        run: { id: 'assistant-run-run-batched' },
        child_updates: [{ id: 'answer', append: { content: 'answer' } }],
      });
      flushSync();
      expect(document.body.textContent).toContain('Streamed answer');
      expect(document.querySelectorAll('.assistant-run')).toHaveLength(1);
    });

    it('loads a live Bash raw result in a new Session before its first History read', async () => {
      const fullResult = {
        ok: true,
        data: { output: 'Complete Bash output from the raw call' },
      };
      const fallback = createChatRpcMock({
        streamResponse: {
          ...runningRun('run-bash'),
          session_id: 'created-alpha',
        },
      });
      rpcMock.mockImplementation((method, params) =>
        method === 'chat.tool_call'
          ? { arguments: { command: 'cat big.log' }, result: fullResult }
          : fallback(method, params),
      );
      const parent = createChatViewParentHarness();
      await chat.mountChat(parent.props(['navigation']));
      findNewSessionButton().click();
      await settle();
      sendComposerMessage('Read the log');
      await waitForCondition(
        () => subscribeRunEventsMock.mock.calls.length === 1,
      );

      const source = runEventSource('run-bash');
      source.emit('timeline_snapshot', {
        history_generation: 'created-generation',
        items: [
          assistantRun('run-bash', [
            toolItem({
              id: 'call-bash',
              name: 'bash',
              arguments: { command: 'cat big.log' },
              result: { ok: true, data: { output: 'Preview...' } },
              rawTruncated: true,
              display: {
                version: 1,
                hidden_argument_keys: [],
                primary: [],
                facts: [],
                details: [
                  { type: 'text', label: 'output', text: 'Preview...' },
                ],
              },
            }),
          ]),
        ],
        state: { status: 'running' },
      });
      // Later patches carry no generation; the initial snapshot owns it.
      source.emit('timeline_update', {
        run: { id: 'assistant-run-run-bash', iterationCount: 2 },
      });
      flushSync();
      for (const selector of [
        '.working-block',
        '.tool-event',
        '.tool-raw-call',
      ]) {
        for (const disclosure of document.querySelectorAll(selector)) {
          disclosure.open = true;
          disclosure.dispatchEvent(new Event('toggle'));
        }
        flushSync();
      }
      await waitForText(fullResult.data.output);
      expect(rpcCalls('chat.tool_call')).toEqual([
        {
          agent_id: 'alpha',
          session_id: 'created-alpha',
          run_id: 'run-bash',
          tool_id: 'call-bash',
          history_generation: 'created-generation',
        },
      ]);
      expect(historyReads('created-alpha')).toBe(0);
    });

    it('forwards a live bash row background action to the Run control RPC', async () => {
      rpcMock.mockImplementation(
        createChatRpcMock({ streamResponse: runningRun('run-bash') }),
      );
      await chat.mountChat({}, { ready: null });
      const source = await startRun('run-bash', 'Run a long command');

      source.emit('timeline_update', {
        run: { id: 'assistant-run-run-bash' },
        children: [
          toolItem({
            id: 'call-bash',
            name: 'bash',
            arguments: { command: 'sleep 60' },
          }),
        ],
        state: {
          controls: {
            compaction: 'unavailable',
            background_tool_call_ids: ['call-bash'],
          },
          controls_sequence: 2,
        },
      });
      flushSync();

      document.querySelector('[aria-label="Move to background"]').click();
      flushSync();
      await waitForCondition(() => rpcCalls('chat.control_run').length > 0);
      expect(rpcCalls('chat.control_run')).toEqual([
        {
          agent_id: 'alpha',
          session_id: 'session-1',
          run_id: 'run-bash',
          action: 'background_tool',
          tool_call_id: 'call-bash',
        },
      ]);
    });

    it('stops leftover processes from a finished Tool row without cancelling its Run', async () => {
      const fallback = createChatRpcMock({
        streamResponse: runningRun('run-bash'),
      });
      rpcMock.mockImplementation(async (method, params) =>
        method === 'chat.stop_command'
          ? { status: 'failed', stopped: true }
          : fallback(method, params),
      );
      const props = reactiveProps({
        ...alphaProps(),
        commandStatuses: {
          cmd_test: {
            status: 'failed',
            stillRunning: true,
            processes: ['vctip.exe (pid 42)'],
            sessionId: 'session-1',
          },
        },
      });
      await chat.mountChat(props, { ready: null });
      const source = await startRun('run-bash', 'Run a failing command');
      source.emit('timeline_update', {
        run: { id: 'assistant-run-run-bash' },
        children: [
          toolItem({
            id: 'call-bash',
            name: 'bash',
            status: 'success',
            arguments: { command: 'cargo test' },
            result: {
              ok: true,
              data: {
                status: 'exited',
                exit_code: 101,
                command_id: 'cmd_test',
              },
            },
          }),
        ],
      });
      await waitForCondition(() =>
        Boolean(document.querySelector('[data-cancel="command"]')),
      );
      expect(
        document.querySelector('.tool-event-line .te-time.failed'),
      ).not.toBeNull();
      document.querySelector('[data-cancel="command"]').click();
      await waitForCondition(
        () => document.querySelector('[data-cancel="command"]') === null,
      );
      expect(rpcCalls('chat.stop_command')).toEqual([
        { session_id: 'session-1', command_id: 'cmd_test' },
      ]);
      expect(rpcCalls('chat.cancel_tool_call')).toEqual([]);
      expect(cancelRunMock).not.toHaveBeenCalled();
      expect(
        document.querySelector('.tool-event-line .te-time.failed'),
      ).not.toBeNull();
      expect(
        document.querySelector('.tool-event-line .te-time')?.textContent ?? '',
      ).not.toContain(t('chat.toolStillRunningOne'));
    });

    it('coalesces repeated run stream errors into one reconnect', async () => {
      const activeRuns = {};
      rpcMock.mockImplementation(
        createChatRpcMock({
          activeRuns,
          streamResponse: runningRun('run-reconnect'),
        }),
      );
      await chat.mountChat({}, { ready: null });
      const { handlers } = await startRun(
        'run-reconnect',
        'Start reconnecting stream',
      );

      activeRuns['session-1'] = runningRun('run-reconnect');
      vi.useFakeTimers();
      // Pin reconnect jitter to its midpoint so attempt 0 fires at exactly the
      // base 500ms delay this test advances by.
      const randomSpy = vi.spyOn(Math, 'random').mockReturnValue(0.5);
      try {
        handlers.onError(new Error('first disconnect'));
        handlers.onError(new Error('second disconnect'));
        await vi.advanceTimersByTimeAsync(500);
        flushSync();

        expect(subscribeRunEventsMock).toHaveBeenCalledTimes(2);
        const [first, second] = subscribeRunEventsMock.mock.results;
        expect(first.value.close).toHaveBeenCalledTimes(1);
        expect(second.value.close).not.toHaveBeenCalled();
      } finally {
        randomSpy.mockRestore();
      }
    });
  });

  describe('attaching to active Runs', () => {
    it.each([2, 5000])(
      'opens a Session from a complete timeline snapshot at sequence %i regardless of raw replay retention',
      async (sequence) => {
        rpcMock.mockImplementation(
          createChatRpcMock({
            activeRuns: { 'sub-session-1': runningRun('active-sub-run') },
          }),
        );
        await chat.mountChat(
          {
            ...alphaProps(),
            pendingSessionNavigation: {
              agentId: 'alpha',
              sessionId: 'sub-session-1',
              subAgent: true,
            },
          },
          { ready: null },
        );
        await waitForCondition(
          () => subscribeRunEventsMock.mock.calls.length === 1,
        );
        expect(subscribeRunEventsMock).toHaveBeenCalledWith(
          '/api/runs/active-sub-run/timeline?child_limit=100',
          expect.any(Object),
          {
            eventTypes: ['timeline_snapshot', 'timeline_update'],
            closeOnTerminal: false,
          },
        );
        const source = runEventSource('active-sub-run');
        source.emit(
          'timeline_snapshot',
          {
            items: [
              assistantRun('active-sub-run', [
                outputItem('Retained ', { id: 'answer', streaming: true }),
              ]),
            ],
            state: { status: 'running' },
          },
          sequence,
        );
        source.emit('timeline_update', {
          run: { id: 'assistant-run-active-sub-run' },
          child_updates: [{ id: 'answer', append: { content: 'live' } }],
        });
        await waitForText('Retained live');
      },
    );

    it('loads an authoritative timeline when reloading the same displayed Session without opening another stream', async () => {
      const activeRuns = { 'session-1': runningRun('active-parent-run') };
      const sessionItems = {};
      rpcMock.mockImplementation(
        createChatRpcMock({ activeRuns, sessionItems }),
      );
      listedSessions('session-1');
      await chat.mountChat(alphaProps());
      await waitForCondition(
        () => subscribeRunEventsMock.mock.calls.length === 1,
      );
      sessionItems['session-1'] = [
        assistantRun('active-parent-run', [
          outputItem('Recovered draft', { streaming: true }),
        ]),
      ];
      await openListedSession();
      await waitForText('Recovered draft');
      expect(subscribeRunEventsMock).toHaveBeenCalledTimes(1);
    });

    it('attaches to SSE when a Run starts for the displayed Session', async () => {
      rpcMock.mockImplementation(createChatRpcMock());
      const runEvents = createRunEventFeed();
      await chat.mountChat({ ...alphaProps(), runEvents });
      runEvents.append(
        runServerEvent('run_started', {
          sequence: 1,
          run_id: 'pushed-run',
          agent_id: 'alpha',
          session_id: 'session-1',
          status: 'running',
        }),
      );

      await waitForCondition(
        () => subscribeRunEventsMock.mock.calls.length === 1,
      );
      expect(subscribeRunEventsMock).toHaveBeenCalledWith(
        '/api/runs/pushed-run/timeline?child_limit=100',
        expect.any(Object),
        {
          eventTypes: ['timeline_snapshot', 'timeline_update'],
          closeOnTerminal: false,
        },
      );
    });

    it('releases the composer on reconnect while final History is unavailable and sends in another Session', async () => {
      const fallback = createChatRpcMock({
        activeRuns: { 'session-1': runningRun('run-snapshot-1') },
        sessionMessages: { 'session-2': [message('two', 'Second Session')] },
        streamResponse: runningRun('run-two'),
      });
      const pending = Promise.withResolvers();
      let delayHistory = false;
      rpcMock.mockImplementation((method, params) =>
        delayHistory &&
        method === 'chat.timeline' &&
        params.session_id === 'session-1'
          ? pending.promise
          : fallback(method, params),
      );
      listedSessions('session-2');
      applyConnectionSnapshotMock.mockImplementation(function (snapshot) {
        return this.applyConnectionSnapshot(snapshot);
      });
      const parent = createChatViewParentHarness();
      const snapshot = {
        type: 'connection_ready',
        epoch: 'bus-epoch-1',
        last_sequence: 42,
        active_runs: [
          {
            run_id: 'run-snapshot-1',
            agent_id: 'alpha',
            session_id: 'session-1',
            status: 'running',
            sse_url: '/api/runs/run-snapshot-1/events',
          },
        ],
      };
      parent.setConnectionSnapshot(snapshot);
      await chat.mountChat(parent.props(['connection'], alphaProps()), {
        ready: null,
      });
      await waitForCondition(
        () => applyConnectionSnapshotMock.mock.calls.length === 1,
      );
      expect(applyConnectionSnapshotMock).toHaveBeenLastCalledWith(snapshot);
      await waitForText('Hello');
      expect(findCancelRunButton()).toBeTruthy();

      parent.setConnectionSnapshot(snapshot);
      flushSync();
      expect(applyConnectionSnapshotMock).toHaveBeenCalledTimes(1);

      delayHistory = true;
      const reconnect = {
        ...snapshot,
        replay_status: 'gap',
        last_sequence: 43,
        active_runs: [],
      };
      parent.setConnectionSnapshot(reconnect);
      flushSync();
      expect(applyConnectionSnapshotMock).toHaveBeenCalledTimes(2);
      expect(applyConnectionSnapshotMock).toHaveBeenLastCalledWith(reconnect);
      expect(findCancelRunButton()).toBeUndefined();
      expect(document.querySelector('.msg-input').disabled).toBe(false);
      expect(findNewSessionButton().disabled).toBe(false);
      await waitForText('Hello');

      await openListedSession();
      await waitForText('Second Session');
      pending.reject(new Error('Final timeline unavailable'));
      await settle();
      sendComposerMessage('Continue here');
      await waitForCondition(() => rpcCalls('chat.stream').length === 1);
      expect(rpcCalls('chat.stream')[0].session_id).toBe('session-2');
    });
  });

  describe('History reconciliation', () => {
    it.each([
      ['releases a stuck Run the History no longer reports', false],
      ['keeps a Run the History still reports', true],
    ])('%s', async (_case, stillActive) => {
      const activeRuns = { 'session-1': runningRun('run-stuck') };
      rpcMock.mockImplementation(createChatRpcMock({ activeRuns }));
      listedSessions('session-1');
      await chat.mountChat(alphaProps(), { ready: null });
      await waitForCondition(() => Boolean(findCancelRunButton()));
      expect(subscribeRunEventsMock).toHaveBeenCalledTimes(1);

      // The server lost the Run (missed terminal event, rolled bus buffer or
      // a restart) unless it is still active.
      if (!stillActive) delete activeRuns['session-1'];
      await openListedSession();
      await waitForCondition(
        () =>
          historyReads('session-1') >= 2 &&
          Boolean(findCancelRunButton()) === stillActive,
      );

      expect(findNewSessionButton().disabled).toBe(false);
      if (stillActive) {
        expect(closeSubscriptionForMock).not.toHaveBeenCalled();
      } else {
        expect(closeSubscriptionForMock).toHaveBeenCalledWith(
          'alpha::session-1',
        );
      }
      // Neither case attaches a second stream.
      expect(subscribeRunEventsMock).toHaveBeenCalledTimes(1);
    });

    it('does not reset the Session when a new Run starts during the History read', async () => {
      const history = (activeRun) => ({
        session_id: 'session-1',
        messages: [message('assistant-one', 'Hello')],
        has_more: false,
        ...(activeRun ? { active_run: activeRun } : {}),
      });
      let resolveSecondHistory;
      const responses = [
        () => history(runningRun('run-stuck')),
        () =>
          new Promise((resolve) => {
            resolveSecondHistory = resolve;
          }),
        () => history(runningRun('run-replacement')),
      ];
      const baseRpc = createChatRpcMock({ commandItems: [] });
      rpcMock.mockImplementation(async (method, params) =>
        method === 'chat.timeline'
          ? responses[historyReads('session-1') - 1]()
          : baseRpc(method, params),
      );
      listedSessions('session-1');
      await chat.mountChat(alphaProps(), { ready: null });
      await waitForCondition(() => Boolean(findCancelRunButton()));

      await openListedSession();
      await waitForCondition(() => historyReads('session-1') >= 2);

      // A new Run legitimately starts before the held response resolves.
      const chatState = testChatStateRefs.at(-1);
      const sessionState = chatState.sessions['alpha::session-1'];
      expect(sessionState.currentRun?.runId).toBe('run-stuck');
      sessionState.currentRun = {
        runId: 'run-replacement',
        sseUrl: '/api/runs/run-replacement/events',
        status: 'running',
      };
      flushSync();

      // History from before the new Run triggers a fresh read, which confirms
      // the new Run before releasing the composer and navigation controls.
      resolveSecondHistory(history(null));
      await waitForCondition(
        () => historyReads('session-1') === 3 && !chatState.loadingHistory,
      );

      expect(sessionState.status).toBe('running');
      expect(sessionState.currentRun?.runId).toBe('run-replacement');
      expect(closeSubscriptionForMock).not.toHaveBeenCalled();
      expect(findCancelRunButton()).toBeTruthy();
      expect(findNewSessionButton().disabled).toBe(false);
    });

    it('re-syncs a held Session Queue on a matching Queue signal only', async () => {
      rpcMock.mockImplementation(createChatRpcMock());
      const parent = createChatViewParentHarness();
      await chat.mountChat(parent.props(['queue'], alphaProps()), {
        ready: null,
      });
      await waitForCondition(() =>
        listQueueMock.mock.calls.some(
          ([agentId, sessionId]) =>
            agentId === 'alpha' && sessionId === 'session-1',
        ),
      );
      const callsBefore = listQueueMock.mock.calls.length;

      parent.setQueueInvalidation({ agentId: 'alpha', sessionId: 'unheld' });
      flushSync();
      expect(listQueueMock).toHaveBeenCalledTimes(callsBefore);

      parent.setQueueInvalidation({ agentId: 'alpha', sessionId: 'session-1' });
      flushSync();
      expect(listQueueMock).toHaveBeenCalledTimes(callsBefore + 1);
      expect(listQueueMock).toHaveBeenLastCalledWith('alpha', 'session-1');
    });
  });

  describe('sub-agent rows', () => {
    it.each([
      [
        'settles a stuck running row from the child Run summary',
        subSessionHistory({
          messages: [
            message('sub-assistant-original', 'Sub-agent response'),
            {
              id: 'sub-run-summary-1',
              role: 'run_summary',
              run_id: 'child-run',
              status: 'completed',
              timing: { duration_ms: 4200 },
            },
          ],
        }),
        'success',
        '4.2s',
      ],
      [
        'settles a running row as done when the child History has no trace of the Run',
        subSessionHistory({
          messages: [message('sub-assistant-original', 'Sub-agent response')],
        }),
        'success',
        null,
      ],
      [
        'keeps the row running while the child Run is active',
        subSessionHistory({ active_run: runningRun('child-run') }),
        'running',
        null,
      ],
      [
        'keeps the row running after a failed status check',
        new Error('History unavailable'),
        'running',
        null,
      ],
    ])(
      '%s and checks each child Run once',
      async (_case, history, state, time) => {
        serveSubAgentHistory(history);
        const source = await mountRunningSubAgent();

        // Recovery starts after the first paint, even for rows that stay running.
        await waitForCondition(
          () => statusChecks() > 0 && subAgentState() === state,
        );
        expect(
          subAgentRow().querySelector('.te-time')?.textContent.trim() || null,
        ).toBe(time);
        expect(statusChecks()).toBe(1);

        rerenderTimeline(source, 'call-read');
        await settle();
        expect(statusChecks()).toBe(1);
        expect(subAgentState()).toBe(state);
      },
    );

    it('cancels a started child Run through its row with reason user', async () => {
      serveSubAgentHistory(
        subSessionHistory({ active_run: runningRun('child-run') }),
      );
      await mountRunningSubAgent();

      clickSubAgentCancel();
      await waitForCondition(() => cancelRunMock.mock.calls.length === 1);
      expect(cancelRunMock).toHaveBeenCalledWith('child-run', {
        reason: 'user',
      });
    });
  });

  it('keeps Code Mode work visible and stoppable across the loaded Tool window', async () => {
    const child = {
      id: 'sub_code',
      agent_id: 'worker',
      project_id: 'demo',
      session_id: 'child',
      status: 'running',
    };
    const command = {
      kind: 'command',
      id: 'cmd_code',
      label: 'Check artifacts',
      agent_id: 'alpha',
      session_id: 'session-1',
      status: 'completed',
      still_running: true,
    };
    const running = [
      {
        ...child,
        kind: 'subagent',
        label: 'Review changes',
        generation_id: 'g',
        run_id: 'child-run',
      },
      command,
      {
        ...child,
        kind: 'subagent',
        id: 'nested',
        parent_id: child.id,
        session_id: 'nested',
      },
      { kind: 'terminal', id: 'term' },
    ];
    const fallback = createChatRpcMock();
    rpcMock.mockImplementation(async (method, params) => {
      if (method === 'chat.work')
        return { run_active: false, background_work_running: true, running };
      if (method === 'subagent.tree') return { subagents: [] };
      if (method === 'subagent.stop') return { stopped: 1 };
      if (method === 'subagent.inspect')
        return { status: 'cancelled', run_id: 'child-run' };
      if (method === 'chat.stop_command')
        return { status: 'completed', stopped: true };
      return fallback(method, params);
    });
    await chat.mountChat(alphaProps());
    const toggle = document.querySelector('.chat-header__info-toggle');
    await waitForCondition(
      () =>
        toggle.getAttribute('aria-label') ===
        t('chat.activity.openManyRunning', { count: 2 }),
    );
    toggle.click();
    await waitForText('Review changes');
    const tasks = () =>
      document.querySelectorAll(
        '.chat-activity__group--running .chat-activity__task-row',
      );
    expect(tasks()).toHaveLength(2);
    await waitForText('Check artifacts');
    document.querySelector('[data-cancel-kind="subagent"]').click();
    await waitForCondition(() => tasks().length === 1);
    expect(rpcCalls('subagent.stop')).toEqual([
      {
        id: child.id,
        agent_id: 'worker@demo',
        session_id: 'child',
        expected_generation_id: 'g',
        scope: 'turn',
        run_id: 'child-run',
      },
    ]);

    // Paging in the program adds its actual Tool details, without duplicating
    // either task or reviving the already stopped child.
    const program = { programmatic: true, parentToolCallId: 'code' };
    loadHistory(testChatStateRefs[0].sessions['alpha::session-1'], [], {
      items: [
        assistantRun(
          'parent',
          [
            toolItem({ id: 'code', name: 'code_mode', result: { ok: true } }),
            toolItem({
              ...program,
              id: 'spawn',
              name: 'subagent',
              result: { ok: true, data: child },
            }),
            toolItem({
              ...program,
              id: 'shell',
              name: 'bash',
              arguments: { command: 'check --all' },
              result: {
                ok: true,
                data: { command_id: command.id, status: 'running' },
              },
            }),
          ],
          { status: 'completed' },
        ),
      ],
    });
    flushSync();
    expect(tasks()).toHaveLength(1);
    expect(tasks()[0].textContent).toContain('check --all');
    document.querySelector('[data-cancel-kind="command"]').click();
    await waitForCondition(() => tasks().length === 0);
    expect(rpcCalls('chat.stop_command')).toEqual([
      { session_id: 'session-1', command_id: command.id },
    ]);
    document.querySelector('.chat-activity__finished-toggle').click();
    flushSync();
    expect(document.querySelectorAll('.chat-activity__task-row')).toHaveLength(
      2,
    );
  });

  it('counts a branch once while only a nested background command runs outside History', async () => {
    const child = {
      id: 'sub_code',
      agent_id: 'worker',
      session_id: 'child',
      title: 'Review changes',
      status: 'idle',
    };
    const commands = ['cmd_a', 'cmd_b'].map((id) => ({
      kind: 'command',
      id,
      status: 'running',
      label: id,
      agent_id: 'worker',
      session_id: 'deep',
      subagent_id: 'sub_deep',
      direct_subagent_id: child.id,
    }));
    const fallback = createChatRpcMock();
    rpcMock.mockImplementation(async (method, params) => {
      if (method === 'chat.work')
        return {
          run_active: false,
          background_work_running: true,
          running: commands,
        };
      if (method === 'subagent.tree') return { subagents: [child] };
      return fallback(method, params);
    });
    await chat.mountChat(alphaProps());
    const toggle = document.querySelector('.chat-header__info-toggle');
    await waitForCondition(
      () =>
        toggle.getAttribute('aria-label') === t('chat.activity.openOneRunning'),
    );
    toggle.click();
    await waitForText(t('chat.subAgentCommandsRunning'));
    const tasks = document.querySelectorAll('.chat-activity__task-row');
    expect(tasks).toHaveLength(1);
    expect(tasks[0].textContent).toContain(child.title);
    expect(
      tasks[0].querySelector('[data-cancel-kind="subagent"]'),
    ).not.toBeNull();
  });

  describe('Stop all', () => {
    const labelledButton = (label) =>
      document.querySelector(`button[aria-label="${label}"]`);
    const toastText = () =>
      document.querySelector('.chat-view__command-toast')?.textContent.trim();

    it.each([
      [0, 'chat.stopAllNothing'],
      [3, 'chat.stopAllDone'],
    ])(
      'offers only Stop during a Run, then Stop all for work left behind, and reports %i stopped',
      async (stopped, notice) => {
        const fallback = createChatRpcMock({
          streamResponse: runningRun('run-parent'),
        });
        rpcMock.mockImplementation(async (method, params) => {
          if (method === 'chat.stop_all') return { ok: true, stopped };
          if (method === 'chat.work')
            return { run_active: false, background_work_running: true };
          return fallback(method, params);
        });
        await chat.mountChat(alphaProps(), { ready: null });
        const source = await startRun('run-parent', 'Start a long run');
        await waitForCondition(() => Boolean(findCancelRunButton()));
        expect(labelledButton(t('chat.stopAll'))).toBeNull();
        // The empty field has nothing to send, so only Stop is offered.
        expect(document.querySelector('button[type="submit"]')).toBeNull();

        findCancelRunButton().click();
        await waitForCondition(() => cancelRunMock.mock.calls.length === 1);
        source.emit('run_cancelled', { run_id: 'run-parent' });
        await waitForCondition(() =>
          Boolean(labelledButton(t('chat.stopAll'))),
        );
        labelledButton(t('chat.stopAll')).click();

        await waitForCondition(() => toastText() === t(notice));
        expect(rpcCalls('chat.stop_all')).toEqual([
          { agent_id: 'alpha', session_id: 'session-1' },
        ]);
      },
    );

    it('offers Stop all for authoritative work absent from History and refreshes on lifecycle changes', async () => {
      const fallback = createChatRpcMock();
      let running = true;
      rpcMock.mockImplementation(async (method, params) => {
        if (method === 'chat.work')
          return { run_active: false, background_work_running: running };
        if (method === 'chat.stop_all') {
          running = false;
          return { stopped: 1 };
        }
        return fallback(method, params);
      });
      const feed = createRunEventFeed();
      const props = reactiveProps({
        ...alphaProps(),
        runEvents: feed,
        sessionActivity: null,
      });
      await chat.mountChat(props);
      await waitForCondition(() => Boolean(labelledButton(t('chat.stopAll'))));
      expect(findCancelRunButton()).toBeUndefined();
      labelledButton(t('chat.stopAll')).click();
      await waitForCondition(() => labelledButton(t('chat.stopAll')) === null);

      // An independently launched Terminal needs no Tool row in this History.
      running = true;
      props.terminalsRefreshToken = 1;
      await waitForCondition(() => Boolean(labelledButton(t('chat.stopAll'))));
      running = false;
      props.commandStatuses = {
        cmd_outside_page: { status: 'completed', sessionId: 'session-1' },
      };
      await waitForCondition(() => labelledButton(t('chat.stopAll')) === null);
      running = true;
      props.queueInvalidation = {
        agentId: 'worker',
        sessionId: 'child-outside-page',
      };
      await waitForCondition(() => Boolean(labelledButton(t('chat.stopAll'))));
      running = false;
      feed.append(
        runServerEvent('run_completed', {
          run_id: 'run-unloaded',
          agent_id: 'worker',
          session_id: 'child-outside-page',
          sequence: 2,
        }),
      );
      await waitForCondition(() => labelledButton(t('chat.stopAll')) === null);
      running = true;
      props.connectionSnapshot = {
        active_runs: [],
        epoch: 'new',
        last_sequence: 1,
      };
      await waitForCondition(() => Boolean(labelledButton(t('chat.stopAll'))));

      // A new Session generation at this address owns its own work.
      const session = testChatStateRefs[0].sessions['alpha::session-1'];
      session.historyGeneration = 'old';
      running = false;
      loadHistory(session, [], { generation: 'replacement', items: [] });
      flushSync();
      expect(labelledButton(t('chat.stopAll'))).toBeNull();
      await waitForCondition(
        () => session.workProjection?.background_work_running === false,
      );

      // A Session waiting for work that will wake it offers Stop all too.
      props.sessionActivity = sessionActivityFromSnapshot([
        {
          project_id: null,
          agent_id: 'alpha',
          session_id: 'session-1',
          state: 'waiting',
          work_started_at: '2026-05-09T00:00:00+00:00',
          waiting_for: { subagents: 0, commands: 0, results: 1 },
        },
      ]);
      await waitForCondition(() => Boolean(labelledButton(t('chat.stopAll'))));
      props.sessionActivity = {};
      await waitForCondition(() => labelledButton(t('chat.stopAll')) === null);
    });

    const finishedChild = subSessionHistory({
      messages: [
        {
          id: 'sub-run-summary',
          role: 'run_summary',
          run_id: 'child-run',
          status: 'completed',
        },
      ],
    });
    it.each([
      [
        'offers',
        'running',
        subSessionHistory({ active_run: runningRun('child-run') }),
        [],
      ],
      // A command the finished Sub-Agent started still runs.
      [
        'offers',
        'success',
        finishedChild,
        [
          {
            subagent_id: 'sub-worker',
            session_id: 'sub-session-1',
            command_id: 'cmd_dev',
            label: 'npm run dev',
          },
        ],
      ],
      ['does not offer', 'success', finishedChild, []],
    ])(
      '%s Stop all without a Run by whether work of a Sub-Agent of the Session runs (Run %s)',
      async (offers, state, childHistory, subAgentCommands) => {
        const fallback = createChatRpcMock({
          sessionItems: {
            'session-1': [
              assistantRun(
                'delegation',
                [
                  toolItem({
                    id: 'call-worker',
                    name: 'subagent',
                    arguments: {
                      action: 'run',
                      agent_id: 'alpha',
                      content: 'Do the work',
                    },
                    result: {
                      ok: true,
                      data: {
                        agent_id: 'alpha',
                        session_id: 'sub-session-1',
                        run_id: 'child-run',
                        status: 'running',
                      },
                    },
                  }),
                  outputItem('Hello'),
                ],
                { source: 'history', status: 'completed' },
              ),
            ],
          },
          sessionMessages: {
            'session-1': [
              message('user-1', 'Delegate the work', 'user'),
              {
                id: 'assistant-spawn',
                role: 'assistant',
                content: null,
                tool_calls: [
                  {
                    id: 'call-worker',
                    name: 'subagent',
                    arguments: {
                      action: 'run',
                      agent_id: 'alpha',
                      content: 'Do the work',
                    },
                  },
                ],
              },
              {
                id: 'spawn-result',
                role: 'tool',
                tool_call_id: 'call-worker',
                name: 'subagent',
                content: JSON.stringify({
                  ok: true,
                  data: {
                    agent_id: 'alpha',
                    session_id: 'sub-session-1',
                    run_id: 'child-run',
                    status: 'running',
                  },
                }),
              },
              message('assistant-one', 'Hello'),
            ],
          },
        });
        rpcMock.mockImplementation(async (method, params) => {
          if (method === 'chat.work')
            return {
              run_active: false,
              background_work_running: offers === 'offers',
            };
          if (method !== 'chat.timeline') return fallback(method, params);
          if (params?.session_id === 'sub-session-1') return childHistory;
          return {
            ...(await fallback(method, params)),
            subagent_background_commands: subAgentCommands,
          };
        });
        await chat.mountChat(alphaProps());
        await waitForCondition(() => statusChecks() === 1);
        await settle();

        expect(findCancelRunButton()).toBeUndefined();
        expect(subAgentState()).toBe(state);
        if (offers === 'offers') {
          labelledButton(t('chat.stopAll')).click();
          await waitForCondition(() => rpcCalls('chat.stop_all').length === 1);
        } else {
          expect(labelledButton(t('chat.stopAll'))).toBeNull();
        }
      },
    );
  });
});
