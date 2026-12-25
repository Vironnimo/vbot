import { describe, expect, it } from 'vitest';
import {
  applyTimelineEvent,
  loadTimelineItems,
  mergeTimelineItems,
  visibleTimelineItemsForRender,
  timelineToolRuns,
  timelineRowsForViewport,
  mergeRunChildPage,
} from '../chatTimeline.js';
import {
  assistantRun,
  messageItem,
  outputItem,
  reasoningItem,
  toolItem,
} from '../../components/__tests__/timelineItems.support.js';

const snapshot = (items, sequence = 10, runId = 'one') => ({
  run_id: runId,
  sequence,
  history_generation: 'g',
  items,
});
const update = (fields, sequence = 11, baseSequence = 10) => ({
  run_id: 'one',
  sequence,
  base_sequence: baseSequence,
  ...fields,
});
const state = (items = []) => ({ timelineItems: items, timelineSequences: {} });

describe('server Timeline projection', () => {
  it.each(['incremental read', 'full read', 'stream snapshot'])(
    'keeps a loadable gap when a %s skips beyond the held Run window',
    (source) => {
      const child = (position) =>
        outputItem(`step ${position}`, { id: `step-${position}`, position });
      const gap = (before) => ({
        id: 'gap',
        type: 'history_gap',
        before: `step-${before}`,
        position: -1,
      });
      const window = (start) =>
        assistantRun(
          'one',
          [
            gap(start),
            ...Array.from({ length: 100 }, (_, i) => child(start + i)),
          ],
          { window_start: start },
        );
      const session = { ...state([window(100)]), historyGeneration: 'g' };
      const incoming = window(250);
      if (source === 'stream snapshot') {
        applyTimelineEvent(session, 'timeline_snapshot', snapshot([incoming]));
      } else {
        loadTimelineItems(session, [incoming], {
          incremental: source === 'incremental read',
        });
      }
      expect(session.timelineItems[0].items).toEqual(incoming.items);
      expect(
        mergeRunChildPage(session, {
          run_id: 'one',
          history_generation: 'g',
          before: 'step-250',
          items: [
            gap(150),
            ...Array.from({ length: 100 }, (_, i) => child(150 + i)),
          ],
        }),
      ).toBe(true);
      expect(
        session.timelineItems[0].items.map((item) => item.position),
      ).toEqual([-1, ...Array.from({ length: 200 }, (_, i) => 150 + i)]);
    },
  );

  it('keeps loaded Run prefixes through windowed reconnects and sparse updates', () => {
    const child = (position) =>
      outputItem(`step ${position}`, { id: `step-${position}`, position });
    const gap = (before) => ({
      id: 'gap',
      type: 'history_gap',
      before: `step-${before}`,
      position: -1,
    });
    const session = { ...state(), historyGeneration: '' };
    applyTimelineEvent(
      session,
      'timeline_snapshot',
      snapshot(
        [
          assistantRun(
            'one',
            [gap('draft'), { ...child(8), id: 'step-draft' }, child(9)],
            { window_start: 8 },
          ),
        ],
        9,
      ),
    );
    applyTimelineEvent(
      session,
      'timeline_snapshot',
      snapshot([
        assistantRun('one', [gap(8), child(8), child(9)], { window_start: 8 }),
      ]),
    );
    expect(
      mergeRunChildPage(session, {
        run_id: 'one',
        history_generation: 'g',
        before: 'step-8',
        items: [gap(6), child(6), child(7)],
      }),
    ).toBe(true);
    applyTimelineEvent(
      session,
      'timeline_snapshot',
      snapshot(
        [
          assistantRun('one', [gap(9), child(9), child(10)], {
            window_start: 9,
          }),
        ],
        11,
      ),
    );
    expect(session.timelineItems[0].items.map((item) => item.position)).toEqual(
      [-1, 6, 7, 8, 9, 10],
    );
    applyTimelineEvent(
      session,
      'timeline_update',
      update(
        {
          run: { id: session.timelineItems[0].id },
          windowed: true,
          children: [child(11)],
          positions: { 'step-6': 7, 'step-7': 6 },
        },
        12,
        11,
      ),
    );
    expect(session.timelineItems[0].items.at(-1).position).toBe(11);
    expect(
      session.timelineItems[0].items.slice(1, 3).map((item) => item.id),
    ).toEqual(['step-7', 'step-6']);
    expect(session.timelineItems[0].items[0].before).toBe('step-7');
    expect(
      mergeRunChildPage(session, {
        run_id: 'one',
        history_generation: 'g',
        before: 'step-6',
        items: [child(0)],
      }),
    ).toBe(false);
    expect(
      mergeRunChildPage(session, {
        run_id: 'one',
        history_generation: 'other',
        before: 'step-7',
        items: [child(0)],
      }),
    ).toBe(false);
    loadTimelineItems(
      session,
      [assistantRun('one', [gap(10), child(10)], { window_start: 10 })],
      { reset: true },
    );
    expect(session.timelineItems[0].items.map((item) => item.position)).toEqual(
      [-1, 10],
    );
  });

  it('keeps the work rows through text deltas and replaces them on Tool updates', () => {
    const tool = toolItem();
    const run = (call, text) => assistantRun('one', [call, outputItem(text)]);
    const initial = timelineToolRuns([run(tool, 'First')], []);
    expect(timelineToolRuns([run(tool, 'More text')], initial)).toBe(initial);
    const finished = { ...tool, finished: true };
    expect(
      timelineToolRuns([run(finished, 'More text')], initial)[0].items,
    ).toEqual([finished]);
  });

  it('keeps inherited Tools in History but out of Activity and Sub-Agent reconciliation', () => {
    const gap = { id: 'gap', type: 'history_gap', before: 'cmd', position: -1 };
    const inherited = assistantRun(
      'source',
      [gap, toolItem({ id: 'cmd', name: 'bash', position: 1 })],
      {
        inherited: true,
        status: 'completed',
        window_start: 1,
      },
    );
    const own = assistantRun('own', [toolItem({ name: 'subagent' })]);
    const session = { ...state([inherited, own]), historyGeneration: 'g' };
    const work = timelineToolRuns(session.timelineItems, []);
    expect(work.map((run) => run.runId)).toEqual(['own']);
    expect(
      mergeRunChildPage(session, {
        run_id: 'source',
        history_generation: 'g',
        before: 'cmd',
        items: [toolItem({ id: 'sub', name: 'subagent', position: 0 })],
      }),
    ).toBe(true);
    expect(session.timelineItems[0].tools.map((tool) => tool.id)).toEqual([
      'sub',
      'cmd',
    ]);
    expect(timelineToolRuns(session.timelineItems, work)).toBe(work);
  });

  it('gives the viewport bounded parts of a single long Run with stable identities', () => {
    const children = Array.from({ length: 1000 }, (_, position) =>
      outputItem(`step ${position}`, { id: `step-${position}`, position }),
    );
    const run = assistantRun('one', children);
    const first = timelineRowsForViewport([run]);
    for (const count of [30, 31, 60, 61]) {
      const growing = timelineRowsForViewport([
        assistantRun('one', children.slice(0, count)),
      ]);
      // A reader, selection or inline editor stays on the same row even
      // when the next child turns a short Run into a multi-part Run.
      expect(growing[0].id).toBe(run.id);
      expect(growing.map((row) => row.id)).toEqual(
        first.slice(0, Math.ceil(count / 30)).map((row) => row.id),
      );
    }
    const paged = timelineRowsForViewport([
      assistantRun('one', [
        { id: 'gap', type: 'history_gap', position: -1 },
        children[60],
      ]),
    ]);
    expect(paged.at(-1).id).toBe(first[2].id);
    expect(paged.at(-1).segment_tail).toBe(true);
    expect(paged[0].segment_first).toBe(true);
    expect(
      Math.max(...first.map((part) => part.items.length)),
    ).toBeLessThanOrEqual(30);
    // An unchanged Run keeps its part objects, so its rows do not render again.
    const again = timelineRowsForViewport([run]);
    expect(again.every((part, index) => part === first[index])).toBe(true);
    expect(first.flatMap((part) => part.items)).toEqual(children);
    expect(first.at(-1).segment_tail).toBe(true);
    expect(
      first.slice(0, -1).every((part) => part.segment_tail === false),
    ).toBe(true);
    const next = timelineRowsForViewport([
      assistantRun('one', [
        ...children,
        outputItem('next', { id: 'next', position: 1000 }),
      ]),
    ]);
    expect(next.slice(0, -1).map((part) => part.id)).toEqual(
      first.slice(0, -1).map((part) => part.id),
    );
  });
  it('keeps a compact Working span in the viewport part of its first row', () => {
    // Output rows 0-24, then a Working span of 50 Tool calls and Thinking
    // blocks across the 30-row buckets, then output again.
    const children = Array.from({ length: 100 }, (_, position) => {
      const id = `step-${position}`;
      if (position < 25 || position >= 75)
        return outputItem(`step ${position}`, { id, position });
      return position % 2
        ? reasoningItem('Think.', { id, position })
        : toolItem({ id, position, result: { ok: true } });
    });
    const run = assistantRun('one', children);
    const partOf = (rows, id) =>
      rows.find((part) => part.items.some((child) => child.id === id)).id;

    const compact = timelineRowsForViewport([run], 'compact');
    expect(
      new Set(children.slice(25, 75).map((c) => partOf(compact, c.id))),
    ).toEqual(new Set([partOf(compact, 'step-25')]));
    expect(partOf(compact, 'step-75')).not.toBe(partOf(compact, 'step-74'));
    expect(compact.flatMap((part) => part.items)).toEqual(children);
    expect(compact.every((part) => part.runItems === children)).toBe(true);
    // Independent rows use plain position buckets in normal mode.
    const normal = timelineRowsForViewport([run]);
    expect(partOf(normal, 'step-30')).not.toBe(partOf(normal, 'step-29'));

    // A program near the boundary owns one disclosure for all its calls.
    const withProgram = [...children];
    withProgram[29] = toolItem({
      id: 'program',
      name: 'code_mode',
      position: 29,
    });
    withProgram[30] = toolItem({
      id: 'nested',
      parentToolCallId: 'program',
      programmatic: true,
      position: 30,
    });
    for (const mode of ['normal', 'compact']) {
      const parts = timelineRowsForViewport(
        [assistantRun('one', withProgram)],
        mode,
      );
      expect(partOf(parts, 'program')).toBe(partOf(parts, 'nested'));
      expect(parts.flatMap((part) => part.items)).toEqual(withProgram);
    }
  });

  it('replaces only the selected Run in place and keeps unrelated rows unchanged', () => {
    const before = messageItem({
      id: 'old-user',
      role: 'user',
      content: 'Before',
    });
    const next = assistantRun('two', [outputItem('Later')]);
    const session = state([
      before,
      assistantRun('one', [outputItem('Draft')]),
      next,
    ]);
    const user = messageItem(
      { id: 'user', role: 'user', content: 'Hello' },
      { runId: 'one' },
    );
    const run = assistantRun('one', [outputItem('Answer')], {
      status: 'completed',
    });
    expect(
      applyTimelineEvent(session, 'timeline_snapshot', snapshot([user, run])),
    ).toBe(true);
    expect(session.timelineItems).toEqual([before, user, run, next]);
    expect(session.timelineItems[0]).toBe(before);
    expect(session.timelineItems[3]).toBe(next);
    expect(session.timelineSequences.one).toBe(10);
  });

  it('reuses unchanged rows and children across repeated authoritative snapshots', () => {
    const session = state();
    const frame = snapshot([
      assistantRun('one', [toolItem(), outputItem('Answer')]),
    ]);
    applyTimelineEvent(session, 'timeline_snapshot', frame);
    const run = session.timelineItems[0];
    applyTimelineEvent(session, 'timeline_snapshot', structuredClone(frame));
    expect(session.timelineItems[0]).toBe(run);
    expect(session.timelineItems[0].items[0]).toBe(run.items[0]);
  });

  it('appends only changed fields, preserves stable children and ignores duplicate or stale updates', () => {
    const session = state();
    applyTimelineEvent(
      session,
      'timeline_snapshot',
      snapshot([
        assistantRun('one', [
          toolItem(),
          outputItem('Hello', { streaming: true }),
        ]),
      ]),
    );
    const prior = session.timelineItems[0];
    const frame = update({
      run: { id: prior.id, iterationCount: 2 },
      child_updates: [
        {
          id: 'output-one',
          append: { content: ' world' },
        },
      ],
    });
    expect(applyTimelineEvent(session, 'timeline_update', frame)).toBe(true);
    const run = session.timelineItems[0];
    expect(run.outputs[0]).toMatchObject({
      content: 'Hello world',
      streaming: true,
    });
    expect(run.tools[0]).toBe(prior.tools[0]);
    expect(prior.outputs[0].content).toBe('Hello');
    expect(applyTimelineEvent(session, 'timeline_update', frame)).toBe(false);
    expect(
      applyTimelineEvent(session, 'timeline_snapshot', snapshot([], 9)),
    ).toBe(false);
    expect(
      applyTimelineEvent(session, 'timeline_snapshot', {
        ...snapshot([], 12),
        history_generation: 'other',
      }),
    ).toBe(false);
    expect(session.historyGeneration).toBe('g');
    expect(session.timelineSequences.one).toBe(11);
    expect(session.timelineItems[0]).toBe(run);
  });

  it('applies changed children, removals and explicit order atomically', () => {
    const session = state();
    applyTimelineEvent(
      session,
      'timeline_snapshot',
      snapshot([
        assistantRun('one', [
          reasoningItem('Draft'),
          toolItem(),
          outputItem('First'),
        ]),
      ]),
    );
    const prior = session.timelineItems[0];
    applyTimelineEvent(
      session,
      'timeline_update',
      update({
        run: { id: prior.id, status: 'completed' },
        remove_children: ['reasoning-one'],
        children: [outputItem('Final', { id: 'final' })],
        child_updates: [{ id: 'output-one', append: { content: ' part' } }],
        order: ['call-one', 'output-one', 'final'],
      }),
    );
    const run = session.timelineItems[0];
    expect(run.items.map((item) => item.id)).toEqual([
      'call-one',
      'output-one',
      'final',
    ]);
    expect(run.reasoning).toEqual([]);
    expect(run.outputs.map((item) => item.content)).toEqual([
      'First part',
      'Final',
    ]);
    expect(prior.outputs[0].content).toBe('First');
    expect(run.tools[0]).toBe(prior.tools[0]);
  });

  it('applies top-level upserts, removals and order without disturbing another Run', () => {
    const other = assistantRun('other', []);
    const session = state([other]);
    const first = messageItem(
      { id: 'first', content: 'One' },
      { runId: 'one' },
    );
    applyTimelineEvent(
      session,
      'timeline_snapshot',
      snapshot([first, assistantRun('one', [])]),
    );
    const correction = messageItem(
      { id: 'correction', content: 'Correction' },
      { runId: 'one' },
    );
    applyTimelineEvent(
      session,
      'timeline_update',
      update({
        remove: ['first'],
        upsert: [correction],
        item_order: ['correction', 'assistant-run-one'],
      }),
    );
    expect(session.timelineItems.map((item) => item.id)).toEqual([
      other.id,
      correction.id,
      'assistant-run-one',
    ]);
    expect(session.timelineItems[0]).toBe(other);
  });

  it.each([
    { run: { id: 'missing' } },
    {
      run: { id: 'assistant-run-one' },
      child_updates: [{ id: 'missing', append: { content: 'x' } }],
    },
    { item_order: ['missing'] },
    { run: { id: 'assistant-run-one' }, order: ['missing'] },
    { history_generation: 'another' },
    { base_sequence: 9, run: { id: 'assistant-run-one' } },
  ])(
    'rejects a patch without its matching base without partial application: %j',
    (invalid) => {
      const session = state();
      applyTimelineEvent(
        session,
        'timeline_snapshot',
        snapshot([assistantRun('one', [outputItem('Before')])]),
      );
      const prior = session.timelineItems;
      expect(
        applyTimelineEvent(
          session,
          'timeline_update',
          update({
            upsert: [messageItem({ id: 'must-not-appear' })],
            ...invalid,
          }),
        ),
      ).toBe(false);
      expect(session.timelineItems).toBe(prior);
      expect(session.timelineSequences.one).toBe(10);
    },
  );

  it('merges paged item identities without duplicating overlap or moving loaded rows', () => {
    const first = messageItem({ id: 'first' });
    const second = assistantRun('one', [outputItem('Current')]);
    const merged = mergeTimelineItems(
      [second],
      [first, structuredClone(second)],
      { prepend: true },
    );
    expect(merged).toEqual([first, second]);
    expect(merged[1]).toBe(second);
    expect(mergeTimelineItems(merged, [structuredClone(second)])[0]).toBe(
      first,
    );
    expect(mergeTimelineItems([second, first], [first, second])).toEqual([
      first,
      second,
    ]);
    expect(mergeTimelineItems(merged, [], { replaceRunIds: ['one'] })).toEqual([
      first,
    ]);
  });

  it.each([
    ['unfinished Tool', toolItem({ id: 'first', position: 0 })],
    [
      'failed Compaction',
      {
        id: 'failed',
        type: 'compaction_separator',
        position: 0,
        status: 'failed',
      },
    ],
    [
      'streaming text',
      outputItem('Partial', { id: 'first', position: 0, streaming: true }),
    ],
    ['sparse prefix', outputItem('Last only', { id: 'first', position: 1 })],
  ])('leaves an omitted %s loadable on reconnect', (_case, oldChild) => {
    const second = outputItem('Next', { id: 'second', position: 1 });
    const third = outputItem('Final', { id: 'third', position: 2 });
    const gap = {
      id: 'gap',
      type: 'history_gap',
      before: third.id,
      remaining: 2,
      position: -1,
    };
    const session = state([
      assistantRun(
        'one',
        oldChild.position === 1 ? [oldChild] : [oldChild, second],
      ),
    ]);
    applyTimelineEvent(
      session,
      'timeline_snapshot',
      snapshot([
        assistantRun('one', [gap, third], {
          source: 'history',
          status: 'completed',
          window_start: 2,
        }),
      ]),
    );
    expect(session.timelineItems[0].items).toEqual([gap, third]);
    const first =
      oldChild.type === 'tool_call'
        ? toolItem({ id: 'first', position: 0, result: { ok: true } })
        : outputItem('Complete', { id: 'first', position: 0 });
    expect(
      mergeRunChildPage(session, {
        history_generation: 'g',
        run_id: 'one',
        before: third.id,
        items: [first, second],
      }),
    ).toBe(true);
    expect(session.timelineItems[0].items).toEqual([first, second, third]);
  });

  it.each(['shifted', 'absent'])(
    'reloads a gapped prefix when the overlap with durable History is %s',
    (overlap) => {
      const gap = (remaining, before) => ({
        id: 'gap',
        type: 'history_gap',
        position: -1,
        remaining,
        before: 'tool-' + before,
      });
      const tool = (number, position) =>
        toolItem({ id: 'tool-' + number, position, result: { ok: true } });
      // A failed Compaction in the hidden part of the live Run is absent
      // from History. Reusing Tool 4 at position 5 would hide Tool 5 forever.
      const live = [gap(5, 4), tool(4, 5)];
      if (overlap === 'shifted') live.push(tool(5, 6), tool(6, 7));
      const session = state([assistantRun('one', live, { window_start: 5 })]);
      const history = [gap(6, 6), tool(6, 6), tool(7, 7)];
      loadTimelineItems(session, [
        assistantRun('one', history, {
          source: 'history',
          status: 'completed',
          window_start: 6,
        }),
      ]);
      expect(session.timelineItems[0].items).toEqual(history);
      expect(
        mergeRunChildPage(session, {
          run_id: 'one',
          before: 'tool-6',
          items: [gap(4, 4), tool(4, 4), tool(5, 5)],
        }),
      ).toBe(true);
      expect(session.timelineItems[0].tools.map((child) => child.id)).toEqual([
        'tool-4',
        'tool-5',
        'tool-6',
        'tool-7',
      ]);
    },
  );

  it('displays standalone Compaction separators without hiding failed Run outcomes', () => {
    const separator = {
      id: 'compact',
      type: 'compaction_separator',
      status: 'completed',
    };
    const successful = assistantRun('one', [separator], {
      status: 'completed',
      inherited: true,
    });
    const failed = assistantRun('two', [separator], { status: 'failed' });
    expect(visibleTimelineItemsForRender(state([successful, failed]))).toEqual([
      { ...separator, inherited: true },
      failed,
    ]);
  });
});
