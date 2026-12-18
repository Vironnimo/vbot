// @vitest-environment jsdom
import { describe, expect, it, vi } from 'vitest';

import {
  flushSync,
  mockScrollGeometry,
  setupChatTimelineSuite,
  timelineSession,
  waitForCondition,
} from './ChatTimeline.support.js';
import { reactiveProps } from './reactiveProps.support.svelte.js';
import { createChatState } from '../../lib/chatState.js';
import { createSessionSearch } from '../../lib/chatState/sessionSearch.svelte.js';
import {
  assistantRun,
  messageItem,
  outputItem,
  reasoningItem,
  toolItem,
} from './timelineItems.support.js';

// One Run whose Reasoning and two Tool calls form a compact Working group;
// the running bash call offers a cancel action.
function sessionWithWork(sessionId, runId, chatState) {
  const sessionState = timelineSession(sessionId, chatState);
  sessionState.timelineItems = [
    assistantRun(runId, [
      reasoningItem('Look first'),
      toolItem({
        id: 'call-read',
        name: 'read',
        arguments: { path: 'notes.md' },
        result: { ok: true, data: { content: 'notes' } },
      }),
      toolItem({
        id: 'call-bash',
        name: 'bash',
        arguments: { command: 'sleep 60' },
      }),
    ]),
  ];
  return sessionState;
}

function expand(selector) {
  const disclosure = document.querySelector(selector);
  disclosure.open = true;
  disclosure.dispatchEvent(new Event('toggle'));
  flushSync();
}

function rowState() {
  return {
    working: document.querySelector('.working-block').open,
    reasoning: document.querySelector('.reasoning-block')?.open ?? false,
    tool: document.querySelector('.run-tool-event')?.open ?? false,
    cancelling:
      document
        .querySelector('[data-cancel="tool"]')
        ?.getAttribute('aria-busy') === 'true',
  };
}

describe('ChatTimeline row state', () => {
  const timeline = setupChatTimelineSuite();

  it('keeps expanded rows and pending row actions of each Session across remounts', async () => {
    const chatState = createChatState();
    const first = sessionWithWork('session-first', 'run-first', chatState);
    const second = sessionWithWork('session-second', 'run-first', chatState);
    let finishCancel;
    const onCancelToolCall = vi.fn(
      () =>
        new Promise((resolve) => {
          finishCancel = resolve;
        }),
    );
    const props = reactiveProps({
      sessionState: first,
      agentName: 'Alpha',
      chatWorkingMode: 'compact',
      onCancelToolCall,
    });
    timeline.mount(props);

    expand('.working-block');
    expand('.reasoning-block');
    expand('.run-tool-event');
    const previousTool = document.querySelector('.run-tool-event');
    document.querySelector('[data-cancel="tool"]').click();
    flushSync();
    const expanded = {
      working: true,
      reasoning: true,
      tool: true,
      cancelling: true,
    };
    expect(rowState()).toEqual(expanded);

    // The other Session's rows start collapsed; returning mounts the first
    // Session's rows again with their state.
    props.sessionState = second;
    flushSync();
    expect(rowState()).toEqual({
      working: false,
      reasoning: false,
      tool: false,
      cancelling: false,
    });
    // Native toggle events can be queued until after the old row unmounts.
    // A Tool id shared by both Sessions must not open the new Session's row.
    previousTool.dispatchEvent(new Event('toggle'));
    expand('.working-block');
    expect(rowState().tool).toBe(false);
    props.sessionState = first;
    flushSync();
    expect(rowState()).toEqual(expanded);

    finishCancel();
    await waitForCondition(() => rowState().cancelling === false);
    expect(onCancelToolCall).toHaveBeenCalledTimes(1);
  });

  it('reveals the exact occurrence of a repeated Message id in the same Run', async () => {
    const session = timelineSession();
    session.historyGeneration = 'first';
    const answer = (id, history_sequence, content) =>
      outputItem(content, {
        id,
        messageId: 'repeated',
        messages: [{ id: 'repeated', role: 'assistant', history_sequence }],
      });
    session.timelineItems = [
      assistantRun(
        'one',
        [
          answer('first', 1, 'First answer'),
          answer('second', 2, 'Second answer'),
        ],
        { status: 'completed' },
      ),
    ];
    const search = createSessionSearch({});
    search.open(session);
    const host = timeline.render(session);
    const geometry = mockScrollGeometry(document.querySelector('.messages'));
    await waitForCondition(() => geometry.currentScrollTop() === 2000);
    const [first, second] = document.querySelectorAll('[data-search-message]');
    first.getBoundingClientRect = () => ({ top: 50 });
    second.getBoundingClientRect = () => ({ top: 425 });
    const hit = {
      message_id: 'repeated',
      role: 'assistant',
      run_id: 'one',
      sequence: 2,
    };
    expect(await search.select(hit, host.revealSearchHit)).toBe(true);
    expect(geometry.currentScrollTop()).toBe(2300);
    const stale = search.select(hit, host.revealSearchHit);
    session.historyGeneration = 'replacement';
    expect(search.isOpenFor(session)).toBe(false);
    expect(await stale).toBe(false);
    search.close();
  });

  it('keeps the editor through generation discovery but isolates a Fork and a replacement', () => {
    const shared = messageItem({
      id: 'm1',
      role: 'user',
      editable: true,
      content: 'original',
    });
    const source = timelineSession('source');
    source.timelineItems = [shared];
    const fork = timelineSession('fork');
    fork.timelineItems = [{ ...shared, inherited: true }];
    fork.historyGeneration = 'one';
    const props = reactiveProps({
      sessionState: source,
      onEditMessage: vi.fn(),
    });
    timeline.mount(props);
    function edit() {
      document.querySelector('.message-edit').click();
      flushSync();
      const field = document.querySelector('.message-edit-form textarea');
      expect(field.value).toBe('original');
      field.value = 'unsaved';
      field.dispatchEvent(new Event('input', { bubbles: true }));
      flushSync();
      return field;
    }
    const field = edit();
    props.sessionState.historyGeneration = 'original';
    flushSync();
    expect(document.querySelector('.message-edit-form textarea')).toBe(field);
    props.sessionState.historyGeneration = '';
    flushSync();
    expect(document.querySelector('.message-edit-form')).toBeNull();
    edit();
    props.sessionState = fork;
    flushSync();
    expect(document.querySelector('.message-edit-form')).toBeNull();
    edit();
    props.sessionState.historyGeneration = 'two';
    flushSync();
    expect(document.querySelector('.message-edit-form')).toBeNull();
    expect(props.onEditMessage).not.toHaveBeenCalled();
  });
});
