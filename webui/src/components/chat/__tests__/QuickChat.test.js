// @vitest-environment jsdom
import { afterEach, describe, expect, it, vi } from 'vitest';
import {
  createChatRpcMock,
  flushSync,
  rpcCalls,
  rpcMock,
  sendComposerMessage,
  setInputValue,
  setupChatViewTestSuite,
  subscribeServerEventsMock,
  uploadAttachmentMock,
  waitForCondition,
  waitForText,
} from '../../__tests__/ChatView.support.js';
import { mockScrollGeometry } from '../../__tests__/ChatTimeline.support.js';
import { getHistory, resetComposerMemory } from '$lib/composerMemory.js';
import { t } from '$lib/i18n.js';

const { default: QuickChat } = await import('../QuickChat.svelte');
const initial = {
  version: 1,
  agent: 'alpha',
  mode: 'ephemeral',
  session: '',
  captures: ['first'],
  visible: true,
  pinned: false,
};

function bridge(overrides = {}) {
  const api = {
    quickChatReady: vi.fn(async () => ({ ...initial, ...overrides })),
    quickChatPin: vi.fn(async (value) => value),
    quickChatOpen: vi.fn(async () => true),
    quickChatApprove: vi.fn(async () => null),
    quickChatImage: vi.fn(async () => 'AQID'),
    quickChatSent: vi.fn(),
  };
  window.pywebview = { api };
  return api;
}

function source(title) {
  return {
    computer: 'PC',
    app: 'Editor',
    title,
    process: 'editor.exe',
    captured_at: '2026-12-17T12:30:45Z',
    computer_id: 'server',
    receipt: `proof-${title}`,
  };
}

function push(state) {
  window.dispatchEvent(
    new CustomEvent('vbot-quick-chat', {
      detail: { ...initial, ...state },
    }),
  );
  flushSync();
}

const input = () => document.querySelector('.msg-input');
const pin = () => document.querySelector('button[aria-pressed]');
const open = () =>
  [...document.querySelectorAll('header button')].find((button) =>
    button.textContent.includes(t('quickChat.openFull')),
  );

describe('Desktop Quick Chat', () => {
  const chat = setupChatViewTestSuite();
  afterEach(() => {
    delete window.pywebview;
    resetComposerMemory();
    sessionStorage.clear();
    window.history.replaceState(null, '', '/');
  });

  it.each(['ephemeral', 'new'])(
    'starts a %s Session only on Send and keeps its exact address through hide, capture and handoff',
    async (mode) => {
      rpcMock.mockImplementation(
        createChatRpcMock({
          streamHandler: ({ session_id }) => ({
            run_id: session_id ? 'followup' : 'started',
            session_id: 'session-1',
            sse_url: '/api/runs/started/events',
          }),
        }),
      );
      uploadAttachmentMock.mockResolvedValue({
        attachment_id: 'saved',
        filename: 'screenshot.png',
        media_type: 'image/png',
      });
      const api = bridge({ mode });
      chat.mount({ target: document.body }, QuickChat);
      await waitForCondition(
        () => input() && input() === document.activeElement,
      );
      expect(api.quickChatImage).not.toHaveBeenCalled();
      expect(rpcCalls('chat.stream')).toEqual([]);
      expect(open()).toBeUndefined();
      sendComposerMessage('Explain this');
      await waitForText('Hello');
      expect(api.quickChatSent).toHaveBeenCalledWith(['first']);
      expect(rpcCalls('chat.stream')).toEqual([
        expect.objectContaining({
          agent_id: 'alpha',
          new_session: mode === 'new' ? {} : { ephemeral: true },
          content: [
            { type: 'text', text: 'Explain this' },
            expect.objectContaining({ type: 'media', attachment_id: 'saved' }),
          ],
        }),
      ]);
      push({ mode, version: 2, visible: false, captures: [] });
      push({ mode, version: 9, captures: 'invalid' });
      push({ mode, version: 9, captures: ['duplicate', 'duplicate'] });
      push({ mode, version: 3, captures: ['second'] });
      push({ mode, version: 1, captures: ['stale'] });
      await waitForCondition(
        () => input() && input() === document.activeElement,
      );
      const scroller = mockScrollGeometry(document.querySelector('.messages'));
      pin().focus();
      sendComposerMessage('Next');
      await waitForCondition(() => api.quickChatSent.mock.calls.length === 2);
      expect(document.activeElement).toBe(input());
      await waitForCondition(() => scroller.currentScrollTop() === 2000);
      expect(api.quickChatImage.mock.calls).toEqual([['first'], ['second']]);
      expect(getHistory('alpha')).toEqual(
        mode === 'new' ? ['Next', 'Explain this'] : [],
      );
      expect(rpcCalls('chat.stream')[1].session_id).toBe('session-1');
      expect(subscribeServerEventsMock).toHaveBeenCalledOnce();
      open().click();
      expect(api.quickChatOpen).toHaveBeenCalledWith('alpha', 'session-1');
    },
  );

  it('restores drafts and Sessions only inside the same native window after reload', async () => {
    const agents = [
      { id: 'alpha', current_session_id: 'session-1' },
      { id: 'beta' },
    ];
    rpcMock.mockImplementation(
      createChatRpcMock({
        agents,
        streamResponse: {
          run_id: 'first',
          session_id: 'session-1',
          accepted: true,
        },
      }),
    );
    bridge({ captures: [] });
    const launch = async (id) => {
      await chat.unmount();
      window.history.replaceState(
        null,
        '',
        `/?quick_chat=1&desktop_session=${id}`,
      );
      chat.mount({ target: document.body }, QuickChat);
      await waitForCondition(() => input() && !input().disabled);
    };
    await launch('first');
    setInputValue(input(), 'draft');
    await launch('first');
    expect(input().value).toBe('draft');
    sendComposerMessage('Question');
    await waitForText('Hello');
    // The old roster lists both names, but beta was vacated offline.
    // Replay arrives before either roster read can settle.
    const { onEvent } = subscribeServerEventsMock.mock.calls.at(-1)[0];
    onEvent({
      type: 'connection_ready',
      replay_status: 'resumed',
      last_sequence: 2,
      active_runs: [],
    });
    onEvent({
      type: 'resource_changed',
      sequence: 1,
      payload: {
        kind: 'agents',
        scope: { old_agent_id: 'beta', new_agent_id: 'delta' },
      },
    });
    onEvent({
      type: 'resource_changed',
      sequence: 2,
      payload: {
        kind: 'agents',
        scope: { old_agent_id: 'alpha', new_agent_id: 'beta' },
      },
    });
    agents.splice(0, 2, { id: 'beta' }, { id: 'delta' });
    await launch('first');
    expect(open()).toBeTruthy();
    expect(rpcCalls('chat.timeline').at(-1)).toMatchObject({
      agent_id: 'beta',
      session_id: 'session-1',
    });
    bridge({ agent: 'beta', captures: [] });
    await launch('second');
    expect(open()).toBeUndefined();
    expect(input().value).toBe('');
    expect(rpcCalls('chat.stream')).toHaveLength(1);
  });

  it('retries an unacknowledged screenshot send after reload with its original input id', async () => {
    window.history.replaceState(
      null,
      '',
      '/?quick_chat=1&desktop_session=retry',
    );
    const api = bridge({ captures: ['first', 'second'] });
    api.quickChatCapture = vi.fn(async (id) => ({
      base64: btoa('private screenshot'),
      quick_chat: source(id),
    }));
    uploadAttachmentMock.mockImplementation(async () => ({
      attachment_id: `saved-${uploadAttachmentMock.mock.calls.length}`,
      filename: 'screenshot.png',
      media_type: 'image/png',
    }));
    const streamHandler = vi
      .fn()
      .mockRejectedValueOnce({ code: 'network_error' })
      .mockRejectedValueOnce({ code: 'network_error' })
      .mockResolvedValue({ accepted: true, session_id: 'session-1' });
    rpcMock.mockImplementation(createChatRpcMock({ streamHandler }));
    chat.mount({ target: document.body }, QuickChat);
    await waitForCondition(() => input());
    expect(api.quickChatCapture).not.toHaveBeenCalled();
    sendComposerMessage('Question');
    await waitForCondition(() => document.querySelector('[role=alert]'));
    expect(api.quickChatApprove).toHaveBeenCalledBefore(api.quickChatCapture);
    expect(api.quickChatImage).not.toHaveBeenCalled();
    expect(JSON.stringify(sessionStorage)).not.toContain(
      btoa('private screenshot'),
    );
    expect(JSON.stringify(localStorage)).not.toContain('proof-first');
    expect(api.quickChatSent).not.toHaveBeenCalled();
    await chat.unmount();

    chat.mount({ target: document.body }, QuickChat);
    await waitForCondition(() => input());
    expect(input().value).toBe('Question');
    expect(streamHandler).toHaveBeenCalledTimes(2);
    sendComposerMessage('Question');
    await waitForText('Hello');
    expect(uploadAttachmentMock).toHaveBeenCalledTimes(2);
    expect(api.quickChatCapture.mock.calls).toEqual([['first'], ['second']]);
    expect(api.quickChatApprove).toHaveBeenCalledOnce();
    const requests = rpcCalls('chat.stream');
    expect(requests[0].input_id).toBeTruthy();
    expect(requests[0].content).toMatchObject([
      { type: 'text', text: 'Question' },
      { type: 'media', attachment_id: 'saved-1', quick_chat: source('first') },
      { type: 'media', attachment_id: 'saved-2', quick_chat: source('second') },
    ]);
    expect(requests[2]).toEqual(requests[0]);
    expect(api.quickChatSent).toHaveBeenCalledWith(['first', 'second']);
    expect(JSON.stringify(sessionStorage)).not.toContain('proof-first');

    // The preview may outlive its acknowledgement. Don't send it twice.
    await chat.unmount();
    chat.mount({ target: document.body }, QuickChat);
    await waitForText('Hello');
    expect(document.body.textContent).toContain(t('quickChat.previewStale'));
    sendComposerMessage('Follow up');
    await waitForCondition(() => streamHandler.mock.calls.length === 4);
    expect(rpcCalls('chat.stream')[3].content).toBe('Follow up');
  });

  it.each([
    ['server', 'Question', true],
    ['Desktop', 'Question about sk-private-token', false],
  ])(
    'retains a fixed Session retry when %s reports a rename first',
    async (origin, content, persisted) => {
      const target = { mode: 'fixed', session: 'session-1', captures: [] };
      bridge(target);
      const agents = [{ id: 'alpha' }];
      const rpc = createChatRpcMock({
        agents,
        streamHandler: vi
          .fn()
          .mockRejectedValueOnce({ code: 'network_error' })
          .mockRejectedValueOnce({ code: 'network_error' })
          .mockResolvedValue({
            accepted: true,
            agent_id: 'beta',
            session_id: 'session-1',
            session_moved: true,
            session_available: true,
            generation_id: 'original',
          }),
      });
      rpcMock.mockImplementation(async (method, params) => {
        const result = await rpc(method, params);
        if (method === 'chat.timeline') result.history_generation = 'original';
        return result;
      });
      chat.mount({ target: document.body }, QuickChat);
      await waitForText('Hello');
      sendComposerMessage(content);
      await waitForCondition(() => document.querySelector('[role=alert]'));
      const [first] = rpcCalls('chat.stream');
      expect(first).toMatchObject({
        agent_id: 'alpha',
        expected_generation_id: 'original',
      });
      expect(Boolean(sessionStorage.getItem('vbot.pending-chat-inputs'))).toBe(
        persisted,
      );

      agents.splice(0, 1, { id: 'beta' });
      if (origin === 'Desktop') {
        push({ ...target, agent: 'beta', version: 2 });
      } else {
        subscribeServerEventsMock.mock.calls.at(-1)[0].onEvent({
          type: 'resource_changed',
          payload: {
            kind: 'agents',
            scope: { old_agent_id: 'alpha', new_agent_id: 'beta' },
          },
        });
      }
      await waitForCondition(
        () =>
          rpcCalls('chat.timeline').at(-1)?.agent_id === 'beta' &&
          input() &&
          !input().disabled,
      );
      await waitForText('Hello');
      expect(rpcCalls('chat.stream')).toHaveLength(2);
      sendComposerMessage(content);
      await waitForCondition(() => input()?.value === '');
      expect(rpcCalls('chat.stream')).toEqual([first, first, first]);
      expect(sessionStorage.getItem('vbot.pending-chat-inputs')).toBeNull();
    },
  );

  it('keeps a window title with a possible API key out of retry storage', async () => {
    window.history.replaceState(
      null,
      '',
      '/?quick_chat=1&desktop_session=private',
    );
    const api = bridge();
    const details = source('sk-private-token');
    api.quickChatCapture = vi.fn(async () => ({
      base64: 'AQID',
      quick_chat: details,
    }));
    uploadAttachmentMock.mockResolvedValue({
      attachment_id: 'saved',
      filename: 'screenshot.png',
      media_type: 'image/png',
    });
    rpcMock.mockImplementation(
      createChatRpcMock({
        streamHandler: vi.fn().mockRejectedValue({ code: 'network_error' }),
      }),
    );
    chat.mount({ target: document.body }, QuickChat);
    await waitForCondition(() => input());
    sendComposerMessage('Question');
    await waitForCondition(() => document.querySelector('[role=alert]'));
    expect(rpcCalls('chat.stream')[0].content[1].quick_chat).toEqual(details);
    expect(JSON.stringify(sessionStorage)).not.toContain(details.title);
    expect(JSON.stringify(localStorage)).not.toContain(details.title);
  });

  it('waits for the native bridge and opens a fixed Session on a failed capture', async () => {
    vi.useFakeTimers();
    rpcMock.mockImplementation(createChatRpcMock());
    chat.mount({ target: document.body }, QuickChat);
    flushSync();
    expect(subscribeServerEventsMock).not.toHaveBeenCalled();
    const api = bridge({
      mode: 'fixed',
      session: 'session-1',
      error: true,
      captures: [],
    });
    api.quickChatReady
      .mockRejectedValueOnce(new Error('temporary'))
      .mockResolvedValueOnce({ ...initial, captures: [null] });
    window.dispatchEvent(new Event('pywebviewready'));
    await vi.advanceTimersByTimeAsync(2000);
    expect(api.quickChatReady).toHaveBeenCalledTimes(3);
    vi.useRealTimers();
    await waitForText('Hello');
    expect(document.querySelector('[role=alert]')).toBeTruthy();
    expect(rpcCalls('chat.stream')).toEqual([]);
    expect(rpcCalls('chat.timeline')[0]).toMatchObject({
      agent_id: 'alpha',
      session_id: 'session-1',
    });
    pin().click();
    await waitForCondition(() => pin().getAttribute('aria-pressed') === 'true');
    expect(api.quickChatPin).toHaveBeenCalledWith(true);
    open().click();
    expect(api.quickChatOpen).toHaveBeenCalledWith('alpha', 'session-1');
    await chat.unmount();
    expect(
      subscribeServerEventsMock.mock.results.at(-1).value.close,
    ).toHaveBeenCalledOnce();
  });
});
