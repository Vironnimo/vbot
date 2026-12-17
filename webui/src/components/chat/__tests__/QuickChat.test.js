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
    const agents = [{ id: 'alpha' }];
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
    agents[0] = { id: 'beta' };
    subscribeServerEventsMock.mock.calls.at(-1)[0].onEvent({
      type: 'resource_changed',
      payload: {
        kind: 'agents',
        scope: { old_agent_id: 'alpha', new_agent_id: 'beta' },
      },
    });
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
    const api = bridge();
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
    sendComposerMessage('Question');
    await waitForCondition(() => document.querySelector('[role=alert]'));
    expect(api.quickChatSent).not.toHaveBeenCalled();
    await chat.unmount();

    chat.mount({ target: document.body }, QuickChat);
    await waitForCondition(() => input());
    expect(input().value).toBe('Question');
    expect(streamHandler).toHaveBeenCalledTimes(2);
    sendComposerMessage('Question');
    await waitForText('Hello');
    expect(uploadAttachmentMock).toHaveBeenCalledOnce();
    expect(api.quickChatApprove).toHaveBeenCalledOnce();
    const requests = rpcCalls('chat.stream');
    expect(requests[0].input_id).toBeTruthy();
    expect(requests[2]).toEqual(requests[0]);
    expect(api.quickChatSent).toHaveBeenCalledWith(['first']);

    // The preview may outlive its acknowledgement. Don't send it twice.
    await chat.unmount();
    chat.mount({ target: document.body }, QuickChat);
    await waitForText('Hello');
    expect(document.body.textContent).toContain(t('quickChat.previewStale'));
    sendComposerMessage('Follow up');
    await waitForCondition(() => streamHandler.mock.calls.length === 4);
    expect(rpcCalls('chat.stream')[3].content).toBe('Follow up');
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
    api.quickChatReady.mockRejectedValueOnce(new Error('temporary'));
    window.dispatchEvent(new Event('pywebviewready'));
    await vi.advanceTimersByTimeAsync(1000);
    expect(api.quickChatReady).toHaveBeenCalledTimes(2);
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
