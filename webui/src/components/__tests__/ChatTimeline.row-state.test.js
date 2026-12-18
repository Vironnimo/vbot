// @vitest-environment jsdom
import { describe, expect, it, vi } from 'vitest';

import {
  flushSync,
  setupChatTimelineSuite,
  timelineSession,
  waitForCondition,
} from './ChatTimeline.support.js';
import { reactiveProps } from './reactiveProps.support.svelte.js';
import { createChatState } from '../../lib/chatState.js';
import {
  assistantRun,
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
    const second = sessionWithWork('session-second', 'run-second', chatState);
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
});
