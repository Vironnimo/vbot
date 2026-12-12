// @vitest-environment jsdom
import { describe, expect, it, vi } from 'vitest';
import { createRunEventFeed } from '../../lib/runEventFeed.svelte.js';
import { reactiveProps } from './reactiveProps.support.svelte.js';
import {
  createChatRpcMock,
  flushSync,
  message,
  listQueueMock,
  removeFromQueueMock,
  rpcCalls,
  rpcMock,
  runningRun,
  runServerEvent,
  subscribeRunEventsMock,
  sendComposerMessage,
  setInputValue,
  setupChatViewTestSuite,
  testChatStateRefs,
  waitForCondition,
  waitForText,
} from './ChatView.support.js';
import { t } from '../../lib/i18n.js';
import { setPendingAttachments } from '../../lib/composerMemory.js';

const { mount, unmount } = await import('svelte');
const { default: SessionView } = await import('../SessionView.svelte');
const { createExtensionSessionEmbeds } =
  await import('../../lib/extensionSessionEmbeds.svelte.js');

describe('SessionView', () => {
  const chat = setupChatViewTestSuite();

  it('inspects the addressed Project Session without selecting an Agent and opens that exact address in Chat', async () => {
    const runEvents = createRunEventFeed();
    const open = vi.fn();
    const context = new Map([
      ['sessionViewEvents', () => ({ runEvents, onNavigateToSession: open })],
    ]);
    const address = {
      agent_id: 'participant',
      project_id: 'docs',
      session_id: 'session-1',
    };
    const props = reactiveProps({
      address,
      readOnly: true,
      presentation: 'full',
    });
    const agentRpc = createChatRpcMock({
      activeRuns: { 'session-1': runningRun('live-participant') },
    });
    rpcMock.mockImplementation(async (method, params) => {
      const result = await agentRpc(method, params);
      return method === 'chat.timeline' &&
        params.agent_id === 'participant@docs'
        ? { ...result, agent_name: 'Release reviewer' }
        : result;
    });
    chat.mount({ target: document.body, context, props }, SessionView);
    await waitForText('Hello');
    expect(
      document.querySelector('.chat-view').getAttribute('aria-label'),
    ).toBe('Release reviewer');
    expect(rpcCalls('agent.list')).toHaveLength(0);
    expect(rpcCalls('chat.timeline')).toEqual([
      expect.objectContaining({
        agent_id: 'participant@docs',
        session_id: 'session-1',
      }),
    ]);
    expect(subscribeRunEventsMock.mock.calls[0][0]).toContain(
      '/live-participant/timeline',
    );
    const stream = subscribeRunEventsMock.mock.results[0].value;
    expect(document.querySelector('.msg-input')).toBeNull();
    expect(rpcCalls('channel.telegram.pending')).toHaveLength(0);
    expect(open).not.toHaveBeenCalled();
    const button = [...document.querySelectorAll('button')].find((b) =>
      b.textContent.includes(t('appChat.openFull')),
    );
    button.click();
    expect(open).toHaveBeenCalledWith(address);
    runEvents.append(
      runServerEvent('run_started', {
        sequence: 1,
        agent_id: 'other',
        session_id: 'other',
        run_id: 'unrelated',
      }),
    );
    flushSync();
    expect(Object.keys(testChatStateRefs[0].sessions)).toEqual([
      'participant@docs::session-1',
    ]);
    props.address = { agent_id: 'child', session_id: 'sub-session-1' };
    await waitForText('Sub-agent response');
    expect(
      document.querySelector('.chat-view').getAttribute('aria-label'),
    ).toBe('child');
    expect(stream.close).toHaveBeenCalled();
    expect(document.body.textContent).not.toContain('Hello');
  });

  it('resumes Telegram setup only in the active requesting Session and drops its dialog on navigation', async () => {
    const address = { agent_id: 'app-assistant', session_id: 'session-1' };
    const props = reactiveProps({ address, active: false });
    const rpc = createChatRpcMock();
    const setup = {
      setup_id: 'draft',
      mode: 'connect',
      phase: 'token',
      agents: [],
      managers: [],
    };
    rpcMock.mockImplementation((method, params) => {
      if (method === 'channel.telegram.pending')
        return {
          setup_id: params.agent_id === 'app-assistant' ? 'draft' : null,
        };
      if (method === 'channel.telegram.status') return setup;
      return rpc(method, params);
    });
    chat.mount({ target: document.body, props }, SessionView);
    flushSync();
    expect(rpcCalls('channel.telegram.pending')).toHaveLength(0);
    props.active = true;
    const tray = () => document.querySelector('[data-telegram-setup]');
    await waitForCondition(() => Boolean(tray()));
    expect(rpcCalls('channel.telegram.pending')).toEqual([address]);
    expect(rpcCalls('channel.telegram.status')).toHaveLength(0);
    tray().querySelector('.btn-primary').click();
    const tokenField = () =>
      document.querySelector('[role="dialog"] input[type="password"]');
    await waitForCondition(() => Boolean(tokenField()));
    expect(rpcCalls('channel.telegram.status')).toEqual([
      { setup_id: 'draft' },
    ]);
    expect(rpcCalls('channel.telegram.setup')).toHaveLength(0);
    setInputValue(tokenField(), 'private-sentinel');
    flushSync();
    expect(document.querySelector('.msg-input').value).toBe('');
    props.address = {
      agent_id: 'assistant',
      project_id: 'docs',
      session_id: 'session-1',
    };
    await waitForCondition(
      () => rpcCalls('channel.telegram.pending').length === 2,
    );
    expect(rpcCalls('channel.telegram.pending').at(-1)).toEqual(props.address);
    expect(document.querySelector('[role="dialog"]')).toBeNull();
    expect(tray()).toBeNull();
    expect(rpcCalls('channel.telegram.step')).toHaveLength(0);
    expect(rpcCalls('chat.stream')).toHaveLength(0);
  });

  it('resolves an inline draft only on Send and keeps both receipts through missing acknowledgements', async () => {
    const onResolved = vi.fn();
    const context = {
      descriptor: { owner: 'example', page: 'main', epoch: 'one' },
    };
    const manager = createExtensionSessionEmbeds(vi.fn(), onResolved);
    const binding = {
      group_id: 'group',
      participant_id: 'one',
      generation_id: 'gen',
      topic_id: 'topic',
    };
    const address = {
      ...binding,
      agent_id: 'hidden',
      session_id: 'session-1',
      writable: true,
    };
    const draft = {
      slot: 'one',
      target: 'start',
      draft_key: 'topic',
      interaction: true,
      presentation: 'compact',
    };
    const lost = () => {
      throw Object.assign(new Error('missing reply'), {
        code: 'network_error',
      });
    };
    rpcMock.mockImplementation((method) => {
      if (method === 'extensions.page_session_draft')
        return rpcCalls(method).length === 1 ? lost() : address;
      if (method === 'chat.stream') {
        const attempt = rpcCalls(method).length;
        if (attempt < 3) return lost();
        if (attempt === 3)
          return { accepted: true, input_state: 'unavailable' };
        return { accepted: true };
      }
      throw new Error(method);
    });
    await manager.mount(context, draft);
    const slot = manager.slots.get('one');
    const attachment = {
      attachment_id: 'receipt-1',
      filename: 'notes.pdf',
      media_type: 'application/pdf',
    };
    setPendingAttachments(slot.draft.key, [attachment]);
    chat.mount(
      { target: document.body, props: { draft: slot.draft } },
      SessionView,
    );
    flushSync();
    manager.refresh();
    expect(rpcMock).not.toHaveBeenCalled();
    sendComposerMessage('only in the host');
    await waitForText('missing reply');
    expect(document.querySelector('.msg-input').value).toBe('only in the host');
    expect(onResolved).not.toHaveBeenCalled();
    const prepared = rpcCalls('extensions.page_session_draft');
    expect(prepared).toHaveLength(2);
    expect(prepared[0]).toEqual(prepared[1]);
    expect(prepared[0]).toEqual({
      name: 'example',
      page: { id: 'main', epoch: 'one' },
      target: 'start',
      draft_key: 'topic',
      request_id: expect.any(String),
    });
    sendComposerMessage('only in the host');
    await waitForText(t('chat.inputUndeliverable'));
    expect(document.querySelector('.msg-input').value).toBe('only in the host');
    expect(onResolved).not.toHaveBeenCalled();
    const inputs = rpcCalls('chat.stream');
    expect(inputs).toEqual([inputs[0], inputs[0], inputs[0]]);
    expect(inputs[0]).toMatchObject({
      agent_id: 'hidden',
      session_id: 'session-1',
      expected_generation_id: 'gen',
      content: [
        { type: 'text', text: 'only in the host' },
        { type: 'file', ...attachment },
      ],
      input_id: expect.any(String),
    });
    sendComposerMessage('only in the host');
    await waitForCondition(() => onResolved.mock.calls.length === 1);
    const resend = rpcCalls('chat.stream').at(-1);
    expect(resend.input_id).not.toBe(inputs[0].input_id);
    expect(resend).toEqual({ ...inputs[0], input_id: resend.input_id });
    expect(onResolved).toHaveBeenCalledWith(context, 'one', binding);
    expect(manager.slots.get('one').address).toEqual(address);

    // Reconnect is a read of this exact generation. A previous refresh
    // cannot restore its permission after a newer refusal.
    let finish;
    rpcMock
      .mockImplementationOnce(
        () =>
          new Promise((resolve) => {
            finish = resolve;
          }),
      )
      .mockResolvedValueOnce({ ...address, writable: false });
    manager.refresh();
    manager.refresh();
    await waitForCondition(() => manager.slots.get('one').writable === false);
    finish(address);
    await Promise.resolve();
    expect(manager.slots.get('one').writable).toBe(false);
    expect(rpcCalls('extensions.page_session').at(-1)).toMatchObject({
      group_id: 'group',
      participant_id: 'one',
      generation_id: 'gen',
      interaction: true,
    });
    expect(rpcCalls('chat.stream')).toHaveLength(4);
  });

  it.each(['conversation', 'compact', 'full'])(
    'pins %s input and Open in Chat to the resolved generation',
    async (presentation) => {
      const address = {
        agent_id: 'alpha',
        session_id: 'session-1',
        generation_id: 'live',
      };
      const props = reactiveProps({ address, presentation });
      const open = vi.fn();
      const context = new Map([
        ['sessionViewEvents', () => ({ onNavigateToSession: open })],
      ]);
      const delegate = createChatRpcMock({
        streamResponse: { accepted: true, session_available: true },
      });
      rpcMock.mockImplementation(async (method, params) => {
        const result = await delegate(method, params);
        return method === 'chat.timeline'
          ? {
              ...result,
              history_generation: 'live',
              owned_input: { generation_id: 'live', writable: true },
            }
          : result;
      });
      chat.mount({ target: document.body, props, context }, SessionView);
      await waitForText('Hello');
      sendComposerMessage('continue');
      await waitForCondition(() => rpcCalls('chat.stream').length > 0);
      expect(rpcCalls('chat.stream')[0]).toMatchObject({
        expected_generation_id: 'live',
        input_id: expect.any(String),
      });
      document.querySelector('.chat-view__embed-header button').click();
      expect(open).toHaveBeenCalledWith(address);
      props.address = { ...address, generation_id: 'different' };
      await waitForCondition(() =>
        Boolean(document.querySelector('[role=alert]')),
      );
      expect(document.querySelector('.msg-input')).toBeNull();
      expect(document.querySelector('.chat-view__embed-header')).toBeNull();
      expect(document.body.textContent).not.toContain('Hello');
    },
  );

  it('allows removal of parked messages while the Session owner is unavailable', async () => {
    const address = {
      agent_id: 'alpha',
      session_id: 'session-1',
      generation_id: 'live',
    };
    const delegate = createChatRpcMock();
    rpcMock.mockImplementation(async (method, params) => {
      const result = await delegate(method, params);
      return method === 'chat.timeline'
        ? {
            ...result,
            history_generation: 'live',
            owned_input: { generation_id: 'live', writable: false },
          }
        : result;
    });
    listQueueMock.mockResolvedValue({
      items: [
        {
          id: 'waiting',
          content: 'Pending message',
          unavailable: true,
          editable: false,
          steerable: false,
        },
      ],
    });
    chat.mount({ target: document.body, props: { address } }, SessionView);
    await waitForText(t('queue.waitingForOwner'));
    expect(document.querySelector('.msg-input')).toBeNull();
    expect(rpcCalls('channel.telegram.pending')).toHaveLength(0);
    expect(
      document.querySelectorAll('.queued-messages__actions button'),
    ).toHaveLength(1);
    listQueueMock.mockResolvedValue({ items: [] });
    document.querySelector('.queued-messages__actions button').click();
    await waitForCondition(
      () => !document.querySelector('.queued-messages__preview'),
    );
    expect(removeFromQueueMock).toHaveBeenCalledWith(
      'alpha',
      'session-1',
      'waiting',
    );
  });

  it('keeps an already-mounted full Chat in sync with the draft typed in a popup', async () => {
    rpcMock.mockImplementation(createChatRpcMock());
    await chat.mountChat();
    const full = document.querySelector('.msg-input');
    const host = document.createElement('div');
    document.body.append(host);
    const pane = mount(SessionView, {
      target: host,
      props: { address: { agent_id: 'alpha', session_id: 'session-1' } },
    });
    try {
      await waitForText('Hello', host);
      const popup = host.querySelector('.msg-input');
      full.focus();
      setInputValue(full, 'Draft from full chat');
      flushSync();
      expect(popup.value).toBe('Draft from full chat');
      setInputValue(popup, 'Continue in full chat');
      flushSync();
      expect(full.value).toBe('Continue in full chat');
      setInputValue(popup, '/secret example -- a-local-only-value');
      flushSync();
      expect(full.value).toBe('');
      expect(popup.value).toContain('a-local-only-value');
    } finally {
      await unmount(pane);
    }
  });

  it.each(['agent', 'handoff'])(
    'shows the /%s reply while staying on the embedded Session',
    async (command) => {
      const address = { agent_id: 'alpha', session_id: 'session-1' };
      rpcMock.mockImplementation(
        createChatRpcMock({
          streamResponse: {
            command_handled: true,
            output: 'action',
            reply: 'Destination acknowledged',
            data: {
              command,
              agent_id: 'beta',
              session_id: command === 'agent' ? 'session-1' : 'new-session',
            },
          },
        }),
      );
      chat.mount({ target: document.body, props: { address } }, SessionView);
      await waitForText('Hello');
      sendComposerMessage('/' + command + ' beta');
      await waitForText('Destination acknowledged');
      expect(
        rpcCalls('chat.timeline').every(
          (params) => params.agent_id === 'alpha',
        ),
      ).toBe(true);
    },
  );

  it('captures the addressed Session and current UI context once per submission', async () => {
    const address = {
      agent_id: 'settings-specialist',
      session_id: 'session-1',
    };
    const location = { view: 'settings', field: 'first' };
    const getUIContext = vi.fn(() => location);
    rpcMock.mockImplementation(
      createChatRpcMock({
        sessionMessages: { 'session-1': [message('prompt', 'Welcome')] },
        streamResponse: { accepted: true, session_available: false },
      }),
    );
    chat.mount(
      {
        target: document.body,
        props: { address, getUIContext, presentation: 'full' },
      },
      SessionView,
    );
    await waitForText('Welcome');
    expect(getUIContext).not.toHaveBeenCalled();
    getUIContext.mockImplementationOnce(() => {
      throw new Error('Page closed');
    });
    sendComposerMessage('What does this do?');
    await waitForText('Page closed');
    expect(document.querySelector('.msg-input').value).toBe(
      'What does this do?',
    );
    expect(rpcCalls('chat.stream')).toHaveLength(0);
    location.field = 'timezone';
    sendComposerMessage('What does this do?');
    location.field = 'another-field';
    await waitForCondition(() => rpcCalls('chat.stream').length > 0);
    expect(getUIContext).toHaveBeenCalledTimes(2);
    expect(rpcCalls('chat.stream')[0]).toMatchObject({
      ...address,
      ui_context: { view: 'settings', field: 'timezone' },
    });
  });
});
