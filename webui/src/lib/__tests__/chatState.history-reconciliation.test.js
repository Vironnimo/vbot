import { describe, expect, it } from 'vitest';
import {
  appendRunEvent,
  createChatState,
  ensureSessionState,
  loadHistory,
  startRun,
} from '../chatState.js';
import { prependHistory } from '../chatState/history.js';
import { applyTimelineEvent } from '../chatTimeline.js';
import {
  assistantRun,
  messageItem,
  outputItem,
} from '../../components/__tests__/timelineItems.support.js';

const state = () => ensureSessionState(createChatState(), 'agent', 'session');
const projection = (session, runId, sequence, items) =>
  applyTimelineEvent(session, 'timeline_snapshot', {
    run_id: runId,
    sequence,
    items,
  });

describe('History and server Timeline synchronization', () => {
  it.each(['full', 'reset', 'incremental'])(
    'keeps newer stream content in the server-ordered slot on a %s read',
    (mode) => {
      const session = state();
      const earlier = assistantRun('earlier', [outputItem('Earlier')]);
      loadHistory(session, [], { items: [earlier] });
      startRun(session, { run_id: 'active' });
      const input = messageItem({ id: 'user' }, { run_id: 'active' });
      projection(session, 'active', 20, [
        input,
        assistantRun('active', [outputItem('Latest')]),
      ]);
      const live = session.timelineItems.at(-1);
      const missed = assistantRun('missed', [outputItem('Missed')], {
        source: 'history',
        status: 'completed',
      });
      const trailing = { type: 'goal_event', id: 'goal' };
      loadHistory(session, [], {
        items: [
          missed,
          assistantRun('active', [outputItem('Stale')]),
          trailing,
        ],
        replaceRunIds: ['missed', 'active'],
        activeRunId: 'active',
        timelineSequence: 10,
        incremental: mode === 'incremental',
        reset: mode === 'reset',
      });
      expect(session.timelineItems).toEqual([
        ...(mode === 'incremental' ? [earlier] : []),
        missed,
        input,
        live,
        trailing,
      ]);
      expect(session.timelineItems.at(-2)).toBe(live);
      expect(session.timelineSequences.active).toBe(20);
      expect(
        applyTimelineEvent(session, 'timeline_update', {
          run_id: 'active',
          sequence: 21,
          base_sequence: 20,
          run: { id: live.id },
          child_updates: [{ id: 'output-one', append: { content: '!' } }],
        }),
      ).toBe(true);
      expect(session.timelineItems.at(-2).outputs[0].content).toBe('Latest!');
      expect(session.timelineItems.at(-1)).toEqual(trailing);
    },
  );

  it('replaces a completed Run atomically on an incremental History read and retires its events', () => {
    const session = state();
    const old = assistantRun('older', [outputItem('Earlier')], {
      source: 'history',
      status: 'completed',
    });
    loadHistory(session, [], { items: [old], generation: 'generation' });
    const loadedOld = session.timelineItems[0];
    startRun(session, { run_id: 'completed' });
    appendRunEvent(session, {
      run_id: 'completed',
      sequence: 1,
      type: 'run_completed',
    });
    projection(session, 'completed', 1, [
      assistantRun('completed', [outputItem('Provisional')]),
      messageItem({ id: 'provisional-error' }, { runId: 'completed' }),
    ]);
    const canonical = assistantRun('completed', [outputItem('Canonical')], {
      source: 'history',
      status: 'completed',
    });
    loadHistory(session, [], {
      generation: 'generation',
      incremental: true,
      runs: [{ run_id: 'completed', status: 'completed', complete: true }],
      items: [canonical],
      replaceRunIds: ['completed'],
    });
    expect(session.timelineItems).toEqual([old, canonical]);
    expect(session.timelineItems[0]).toBe(loadedOld);
    expect(session.runEvents).toEqual([]);
    expect(session.timelineSequences).toEqual({});
  });

  it('replaces the lineage when History generation changes despite newer local sequences', () => {
    const session = state();
    loadHistory(
      session,
      [{ id: 'old', role: 'user', content: 'Edited away' }],
      { items: [messageItem({ id: 'old' })], generation: 'before' },
    );
    startRun(session, { run_id: 'old-run' });
    projection(session, 'old-run', 100, [
      assistantRun('old-run', [outputItem('Old answer')]),
    ]);
    appendRunEvent(session, {
      run_id: 'old-run',
      sequence: 100,
      type: 'run_completed',
    });
    loadHistory(
      session,
      [{ id: 'replacement', role: 'user', content: 'New question' }],
      {
        generation: 'after',
        incremental: true,
        reset: true,
        items: [
          messageItem({
            id: 'replacement',
            role: 'user',
            content: 'New question',
          }),
        ],
      },
    );
    expect(session.messages.map((message) => message.id)).toEqual([
      'replacement',
    ]);
    expect(session.timelineItems.map((item) => item.id)).toEqual([
      'replacement',
    ]);
    expect(session.timelineSequences).toEqual({});
    expect(session.runEvents).toEqual([]);
    expect(session.currentRun).toBeNull();
    expect(session.status).toBe('idle');
  });

  it('prepends an older page without changing the active Run or its streamed children', () => {
    const session = state();
    loadHistory(session, [], { runs: [{ run_id: 'active', complete: false }] });
    startRun(session, { run_id: 'active' });
    projection(session, 'active', 10, [
      assistantRun('active', [outputItem('Current')]),
    ]);
    const live = session.timelineItems[0];
    const current = session.currentRun;
    prependHistory(
      session,
      [{ id: 'older', role: 'user', content: 'Earlier' }],
      {
        items: [
          messageItem({ id: 'older', role: 'user', content: 'Earlier' }),
          assistantRun('active', [outputItem('Stale')]),
        ],
        replaceRunIds: ['active'],
        runs: [{ run_id: 'active', complete: true }],
        hasMore: true,
        nextBefore: 'cursor',
      },
    );
    expect(session.timelineItems.map((item) => item.id)).toEqual([
      'older',
      live.id,
    ]);
    expect(session.timelineItems[1]).toBe(live);
    expect(session.historyRuns.active.complete).toBe(false);
    expect(session.timelineSequences.active).toBe(10);
    expect(session.currentRun).toBe(current);
    expect(session.historyBefore).toBe('cursor');
  });

  it('does not mistake a matching message id for completed durable Run coverage', () => {
    const session = state();
    startRun(session, { run_id: 'one' });
    appendRunEvent(session, {
      run_id: 'one',
      sequence: 1,
      type: 'run_completed',
    });
    projection(session, 'one', 1, [
      assistantRun('one', [outputItem('Done')], { status: 'completed' }),
    ]);
    const events = session.runEvents;
    loadHistory(
      session,
      [{ id: 'output-one', role: 'assistant', content: 'Done' }],
      {
        items: [assistantRun('one', [outputItem('Incomplete')])],
        replaceRunIds: ['one'],
        runs: [{ run_id: 'one', complete: false }],
      },
    );
    expect(session.runEvents).toEqual(events);
    expect(session.timelineItems[0].outputs[0].content).toBe('Done');
    loadHistory(session, [], {
      items: [],
      incremental: true,
      replaceRunIds: ['one'],
      runs: [{ run_id: 'one', complete: false }],
    });
    expect(session.timelineItems[0].outputs[0].content).toBe('Done');
    loadHistory(session, [], { items: [], reset: true });
    expect(session.timelineItems).toEqual([]);
  });
});
