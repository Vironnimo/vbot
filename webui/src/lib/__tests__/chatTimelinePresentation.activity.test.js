import { describe, expect, it } from 'vitest';
import {
  activitySections,
  backgroundCommandRowState,
  backgroundCommandStatusDetails,
  backgroundCommandToolStatusLabel,
  backgroundTasks,
  backgroundTaskTimeLabel,
  changeStatsLabel,
  changeStatsParts,
  createRunSpanLookup,
  changedFilesCard,
  formatTime,
  isReflectionRunKind,
  isRowCancellable,
  isRunChildWorking,
  latestLiveClockStart,
  reasoningDurationLabel,
  reflectionElapsedLabel,
  reflectionTaskRows,
  reflectionUndoErrorText,
  runChangeStats,
  runsChangeStats,
  runFooterDetails,
  runSpanGroups,
  runFooterNotice,
  runFooterParts,
  sessionChangeStats,
  visibleRunChildren,
} from '../chatTimelinePresentation.js';
import { t } from '../i18n.js';
import { formatAbsoluteTime, formatMoment } from '../timeText.js';
import { backgroundCommandTool } from './chatTimelinePresentation.support.js';

const status = (name) => t(`chat.runStatus.${name}`);
const seconds = (value) => t('chat.durationSeconds', { seconds: value });
const minutesSeconds = (minutes, secs) =>
  t('chat.durationMinutesSeconds', { minutes, seconds: secs });

function editTool({ path, added, removed, name = 'edit' }) {
  return {
    type: 'tool_call',
    id: `tool-${path}-${added}`,
    name,
    status: 'success',
    arguments: { path },
    started: true,
    finished: true,
    display: {
      version: 1,
      summary: path,
      hidden_argument_keys: [],
      primary: [],
      facts: [
        { kind: 'line_change', change: 'added', value: added },
        { kind: 'line_change', change: 'removed', value: removed },
      ],
    },
  };
}

describe('runFooterParts', () => {
  const end = '2026-08-05T18:20:00Z';

  it.each([
    [
      'only status and duration when activity counts are available',
      {
        status: 'completed',
        durationMs: 8000,
        iterationCount: 3,
        toolCallCount: 5,
        items: [editTool({ path: 'a.txt', added: 3, removed: 2 })],
      },
      () => [status('completed'), seconds('8.0')],
    ],
    [
      'the cancelled label before the runtime',
      { status: 'cancelled', durationMs: 12000 },
      () => [status('cancelled'), seconds(12)],
    ],
    [
      'only the cancelled label without timing',
      { status: 'cancelled', durationMs: null },
      () => [status('cancelled')],
    ],
    [
      'minutes and seconds for a minute-scale Run',
      { status: 'completed', durationMs: 325000 },
      () => [status('completed'), minutesSeconds(5, 25)],
    ],
    [
      'hours and minutes for an hour-scale Run, rounded to the minute',
      { status: 'completed', durationMs: 5071000 },
      () => [
        status('completed'),
        t('chat.durationHoursMinutes', { hours: 1, minutes: 25 }),
      ],
    ],
    [
      'the end time once the Run is terminal',
      { status: 'completed', durationMs: 8000, endTimestamp: end },
      () => [status('completed'), seconds('8.0'), formatTime(end)],
    ],
    [
      'no end time while the Run is running',
      { status: 'running', durationMs: null, endTimestamp: end },
      () => [status('working')],
    ],
  ])('shows %s', (_label, run, expected) => {
    expect(runFooterParts(run)).toEqual(expected());
  });

  it('shows the Runs of one work span as one piece of work', () => {
    const spanStart = '2026-08-05T18:00:00.010Z';
    const at = (time) => `2026-08-05T${time}Z`;
    const ms = (time) => Date.parse(at(time));
    const run = (id, start, finish, iterationCount) => ({
      id,
      type: 'assistant_run',
      status: finish ? 'completed' : 'running',
      startTimestamp: at(start),
      endTimestamp: finish ? at(finish) : null,
      durationMs: finish ? ms(finish) - ms(start) : null,
      iterationCount,
      timing: finish
        ? { started_at: at(start), completed_at: at(finish) }
        : null,
    });
    const withSpan = (item, workStartedAt) => ({
      ...item,
      timing: { ...item.timing, work_started_at: workStartedAt },
    });
    // An earlier piece of work, then a Run whose Sub-Agents woke it twice.
    const before = withSpan(
      run('before', '17:00:00', '17:01:00', 2),
      at('16:59:59.990'),
    );
    const first = withSpan(run('first', '18:00:00', '18:05:00', 38), spanStart);
    const second = withSpan(
      run('second', '18:09:00', '18:10:00', 5),
      spanStart,
    );
    const latest = run('latest', '18:12:00', null, 7);
    const message = { id: 'message', type: 'message' };

    const groups = runSpanGroups([before, first, message, second, latest], {
      workStartedAt: spanStart,
    });
    // One footer on the span's last Run; a header for each stretch of its
    // Runs that follow each other directly.
    expect(Object.fromEntries(groups)).toEqual({
      before: { footerRuns: [before], headerRuns: [before] },
      first: { footerRuns: [], headerRuns: [first] },
      second: { footerRuns: [], headerRuns: [second, latest] },
      latest: { footerRuns: [first, second, latest], headerRuns: [] },
    });

    // A clock rollback makes these spans overlap. Only a missing marker
    // should allow the older end time to decide which footer to use.
    const overlap = run('overlap', '17:59:59', '18:00:01', 1);
    const separate = withSpan(overlap, at('17:59:59'));
    expect(runSpanGroups([separate, first]).get('first')).toEqual({
      footerRuns: [first],
      headerRuns: [first],
    });
    expect(runSpanGroups([overlap, first]).get('first').footerRuns).toEqual([
      overlap,
      first,
    ]);
    const rolledBack = withSpan(before, spanStart);
    expect(runSpanGroups([rolledBack, first]).get('first').footerRuns).toEqual([
      rolledBack,
      first,
    ]);

    // An exact clock rollback repeats the wall time, even across an idle
    // boundary. Live and persisted ids distinguish those spans.
    const stored = [rolledBack, first, second].map((item, index) => ({
      ...item,
      timing: { ...item.timing, work_span_id: index ? 'new' : 'old' },
    }));
    const recorded = runSpanGroups(stored);
    expect(recorded.get('before').footerRuns).toEqual([stored[0]]);
    expect(recorded.get('second').footerRuns).toEqual(stored.slice(1));
    const lookup = createRunSpanLookup();
    const live = [stored[0], latest];
    expect(lookup(live, spanStart, 'old')('latest').footerRuns).toEqual(live);
    expect(lookup(live, spanStart, 'new')('latest').footerRuns).toEqual([
      latest,
    ]);

    const options = {
      workStartedAt: spanStart,
      runs: groups.get('latest').footerRuns,
    };
    expect(runFooterParts(latest, ms('18:12:30'), options)).toEqual([
      status('working'),
      minutesSeconds(12, 30),
    ]);
    // Completed while background work it started still runs: Waiting,
    // still counting from the start of the work.
    const done = withSpan(run('latest', '18:12:00', '18:13:00', 7), spanStart);
    const runs = [first, second, done];
    expect(
      runFooterParts(done, ms('18:14:00'), {
        waiting: true,
        workStartedAt: spanStart,
        runs,
      }),
    ).toEqual([status('waiting'), minutesSeconds(14, 0)]);
    // Finished: the whole span from its first Run's start to its last end.
    expect(runFooterParts(done, ms('19:00:00'), { runs })).toEqual([
      status('completed'),
      minutesSeconds(13, 0),
      formatTime(at('18:13:00')),
    ]);
    const details = runFooterDetails(done, ms('19:00:00'), { runs });
    expect(details.rows).toContainEqual({
      label: t('chat.details.runs'),
      value: '3',
    });
    expect(details.rows).toContainEqual({
      label: t('chat.details.modelResponses'),
      value: '50',
    });
    const partial = runFooterDetails(done, ms('19:00:00'), {
      runs: [second, done],
      firstRunWithOlderHistory: second,
    });
    expect(partial.text).toBe(t('chat.details.loadedRunsOnly'));
    expect(partial.rows).toContainEqual({
      label: t('chat.details.modelResponses'),
      value: '12',
    });
    expect(
      partial.rows.some((row) => row.label === t('chat.details.toolCalls')),
    ).toBe(false);
    // A Run that ended otherwise keeps its own outcome.
    expect(
      runFooterParts({ status: 'cancelled', durationMs: 8000 }, 0, {
        waiting: true,
      }),
    ).toEqual([status('cancelled'), seconds('8.0')]);
  });

  it('details the Run state and recorded Models and effort without inferring older settings', () => {
    const start = '2026-08-05T18:19:52Z';
    const nowMs = Date.parse(end) + 60_000;
    const moment = (value) => formatMoment(value, { nowMs, seconds: true });

    expect(
      runFooterDetails(
        {
          status: 'completed',
          durationMs: 8000,
          iterationCount: 3,
          toolCallCount: 0,
          startTimestamp: start,
          endTimestamp: end,
          items: [
            {
              type: 'assistant_output',
              messages: [
                { model: 'provider/old' },
                { model: 'provider/worker', thinking_effort: 'high' },
                { model: 'provider/worker', thinking_effort: 'high' },
                { model: 'provider/fallback', thinking_effort: '' },
                { model: 'provider/worker', thinking_effort: 'none' },
              ],
            },
          ],
        },
        nowMs,
      ),
    ).toEqual({
      title: status('completed'),
      rows: [
        { label: t('chat.details.started'), value: moment(start) },
        { label: t('chat.details.finished'), value: moment(end) },
        { label: t('chat.details.duration'), value: seconds('8.0') },
        { label: t('chat.details.modelResponses'), value: '3' },
        { label: t('chat.details.toolCalls'), value: '0' },
        { label: t('chat.details.model'), value: 'provider/old' },
        {
          label: t('chat.details.modelAndThinking'),
          value: 'provider/worker · high',
        },
        {
          label: t('chat.details.modelAndThinking'),
          value: `provider/fallback · ${t('chat.details.providerDefault')}`,
        },
        {
          label: t('chat.details.modelAndThinking'),
          value: 'provider/worker · none',
        },
      ],
    });
  });

  it('ticks a running duration from the start timestamp', () => {
    expect(
      runFooterParts(
        {
          status: 'running',
          durationMs: null,
          startTimestamp: '2026-08-05T18:00:00.000Z',
          items: [],
        },
        Date.parse('2026-08-05T18:00:05.250Z'),
      ),
    ).toEqual([status('working'), seconds('5.3')]);
  });
});

describe('runFooterNotice', () => {
  const working = (secs) => t('chat.providerWorking', { seconds: secs });

  it.each([
    ['a Provider idle for over a minute', 75.4, 'running', working(75)],
    ['a Provider idle for exactly the threshold', 60, 'running', working(60)],
    ['an ordinary short pause', 0.3, 'running', ''],
    ['a longer ordinary pause', 13, 'running', ''],
    ['a pause just below the threshold', 59.9, 'running', ''],
    ['a heartbeat of a finished Run', 75.4, 'completed', ''],
  ])('reports %s', (_label, idleSeconds, runStatus, notice) => {
    const run = {
      status: runStatus,
      durationMs: null,
      outputs: [{ content: 'Writing the plan now.' }],
      tools: [],
      providerHeartbeat: { idleSeconds },
    };

    expect(runFooterNotice(run)).toBe(notice);
    // The liveness notice never enters the stable footer line.
    expect(runFooterParts(run)).not.toContain(working(75));
  });

  it('names the approval a restart left unanswered', () => {
    const run = {
      status: 'interrupted',
      runSummaryMessage: {
        unanswered_approval: {
          tool_name: 'bash',
          requirements: [{ shown: 'git push' }, { shown: '' }],
        },
      },
    };

    expect(runFooterNotice(run)).toBe(
      t('approvals.unansweredAtRestart', { request: 'bash (git push)' }),
    );
  });

  it.each([
    ['all of them', 0, 'bash (git push); write_file (C:/notes.md)'],
    [
      'the first ones and how many more',
      3,
      t('approvals.refusedMore', {
        accesses: 'bash (git push); write_file (C:/notes.md)',
        count: 3,
      }),
    ],
  ])(
    'lists the accesses a Run refused without asking: %s',
    (_l, omitted, accesses) => {
      const run = {
        status: 'completed',
        runSummaryMessage: {
          refused_approvals: {
            accesses: [
              { tool_name: 'bash', requirements: [{ shown: 'git push' }] },
              {
                tool_name: 'write_file',
                requirements: [{ shown: 'C:/notes.md' }],
              },
            ],
            omitted,
          },
        },
      };

      expect(runFooterNotice(run)).toBe(
        t('approvals.refusedWithoutAsking', { accesses }),
      );
    },
  );

  it('reports nothing for a running Run without heartbeat or request status', () => {
    expect(runFooterNotice({ status: 'running' })).toBe('');
  });

  it('waits a minute before reporting an ordinary request without heartbeats', () => {
    const startedAt = Date.parse('2026-09-16T12:00:00Z');
    const run = {
      status: 'running',
      providerRequestStatus: {
        state: 'waiting',
        timestamp: new Date(startedAt).toISOString(),
      },
    };

    expect(runFooterNotice(run, startedAt + 59_999)).toBe('');
    expect(runFooterNotice(run, startedAt + 60_000)).toBe(
      t('chat.requestWaiting'),
    );
    expect(
      runFooterNotice({ ...run, status: 'completed' }, startedAt + 60_000),
    ).toBe('');
  });

  it.each([
    ['retrying', 'chat.requestRetrying'],
    ['waiting', 'chat.requestWaiting'],
  ])('reports a failed request immediately while %s', (state, key) => {
    const nowMs = Date.parse('2026-09-16T12:00:00Z');

    expect(
      runFooterNotice(
        {
          status: 'running',
          providerRequestStatus: {
            state,
            error_kind: 'rate_limit',
            attempt: 2,
            max_attempts: 3,
            timestamp: new Date(nowMs).toISOString(),
          },
        },
        nowMs,
      ),
    ).toBe(
      [
        t('chat.requestRateLimit'),
        t(key),
        t('chat.requestAttempt', {
          attempt: 2,
          total: 3,
        }),
      ].join(' '),
    );
  });

  it('counts down the announced native wait and keeps the retry status afterwards', () => {
    const start = Date.parse('2026-09-16T12:00:00Z');
    const run = {
      status: 'running',
      providerRequestStatus: {
        state: 'retrying',
        source: 'provider',
        error_kind: 'provider_overloaded',
        attempt: 1,
        max_attempts: 4,
        timestamp: new Date(start).toISOString(),
        delay_seconds: 15,
      },
    };

    const notice = (status) =>
      [
        t('chat.requestOverloaded'),
        status,
        t('chat.providerRequestRetryNumber', { attempt: 1, total: 4 }),
      ].join(' ');
    expect(runFooterNotice(run, start)).toBe(
      notice(t('chat.providerRequestRetriesIn', { seconds: 15 })),
    );
    expect(runFooterNotice(run, start + 6300)).toBe(
      notice(t('chat.providerRequestRetriesIn', { seconds: 9 })),
    );
    expect(runFooterNotice(run, start + 15_000)).toBe(
      notice(t('chat.providerRequestRetrying')),
    );
  });
});

describe('change statistics', () => {
  const lines = (path, added, removed) => ({ path, added, removed });

  it.each([
    [
      'presents valid server-computed statistics',
      {
        files: 1,
        added: 1,
        removed: 1,
        paths: ['a.txt'],
        file_stats: [{ path: 'a.txt', added: 1, removed: 1 }],
      },
      { files: 1, added: 1, removed: 1, fileStats: [lines('a.txt', 1, 1)] },
    ],
    [
      'leaves per-file counts unknown unless they match the server paths',
      {
        files: 2,
        added: 4,
        removed: 1,
        paths: ['a.txt', 'b.txt'],
        file_stats: [{ path: 'b.txt', added: 4, removed: 1 }],
      },
      {
        files: 2,
        added: 4,
        removed: 1,
        fileStats: [lines('a.txt', null, null), lines('b.txt', null, null)],
      },
    ],
    [
      'ignores malformed statistics',
      { files: 'x', added: 1, removed: 1, paths: [] },
      null,
    ],
    [
      'treats a server-reported zero as no changes',
      { files: 0, added: 0, removed: 0, paths: [], file_stats: [] },
      null,
    ],
    // Tool calls never count on their own: the server owns the statistics.
    ['shows nothing without server statistics', undefined, null],
  ])('%s', (_label, changeStats, expected) => {
    expect(
      runChangeStats({
        type: 'assistant_run',
        changeStats,
        items: [editTool({ path: 'a.txt', added: 3, removed: 2 })],
      }),
    ).toEqual(expected);
  });

  it('presents Session statistics from the server', () => {
    expect(
      sessionChangeStats({
        files: 3,
        added: 8,
        removed: 2,
        file_stats: [
          lines('a.txt', 3, 1),
          lines('b.txt', 3, 0),
          lines('c.txt', null, null),
          { path: '', added: 1, removed: 0 },
          { path: 'd.txt', added: -1, removed: 0 },
        ],
      }),
    ).toEqual({
      files: 3,
      added: 8,
      removed: 2,
      fileStats: [
        lines('a.txt', 3, 1),
        lines('b.txt', 3, 0),
        lines('c.txt', null, null),
      ],
    });
    expect(
      sessionChangeStats({ files: 0, added: 0, removed: 0, file_stats: [] }),
    ).toBeNull();
    expect(sessionChangeStats({ files: 1, added: 'x', removed: 0 })).toBeNull();
    expect(sessionChangeStats(null)).toBeNull();
  });

  it.each([
    [
      { files: 5, added: 151, removed: 15 },
      () => t('chat.changeStats.filesMany', { count: 5 }),
    ],
    [{ files: 1, added: 2, removed: 0 }, () => t('chat.changeStats.filesOne')],
  ])('labels %o as one line and as colored parts', (stats, fileLabel) => {
    expect(changeStatsLabel(stats)).toBe(
      `${fileLabel()}, +${stats.added} -${stats.removed}`,
    );
    expect(changeStatsParts(stats)).toEqual([
      { kind: 'files', text: `${fileLabel()},` },
      { kind: 'added', text: `+${stats.added}` },
      { kind: 'removed', text: `-${stats.removed}` },
    ]);
  });

  it('renders nothing for missing statistics', () => {
    expect(changeStatsLabel(null)).toBe('');
    expect(changeStatsParts(null)).toEqual([]);
    expect(changedFilesCard(null)).toBeNull();
    expect(
      changedFilesCard({ files: 2, added: 2, removed: 0, fileStats: [] }),
    ).toBeNull();
  });

  it.each([
    [
      'literal POSIX backslashes distinct from subdirectories',
      [lines('/home/a\\b.txt', 1, 0), lines('/home/a/b.txt', 1, 0)],
      ['/', 'home'],
      [
        ['', 1, 0, [['a\\b.txt', 1, 0]]],
        ['a', 1, 0, [['b.txt', 1, 0]]],
      ],
    ],
    [
      'a Windows network share',
      [lines('\\\\host\\share\\b.txt', 1, 0)],
      ['\\\\host\\', 'share'],
      [['', 1, 0, [['b.txt', 1, 0]]]],
    ],
    [
      'Windows paths grouped by folder below their shared directory',
      [
        lines('C:\\game\\src\\actors\\player.gd', 4, 1),
        lines('C:\\game\\src\\world\\map.gd', 5, 2),
        lines('C:\\game\\tools\\cast.gd', null, null),
        lines('C:\\game\\src\\actors\\enemy.gd', 1, 0),
      ],
      ['C:\\', 'game'],
      [
        [
          'src\\actors',
          5,
          1,
          [
            ['enemy.gd', 1, 0],
            ['player.gd', 4, 1],
          ],
        ],
        ['src\\world', 5, 2, [['map.gd', 5, 2]]],
        ['tools', null, null, [['cast.gd', null, null]]],
      ],
    ],
    [
      'a single file below its own directory',
      [lines('/home/me/app.js', 2, 0)],
      ['/', 'home/', 'me'],
      [['', 2, 0, [['app.js', 2, 0]]]],
    ],
    [
      'relative paths without a shared directory',
      [lines('README.md', 1, 0), lines('src/app.js', 1, 0)],
      [],
      [
        ['', 1, 0, [['README.md', 1, 0]]],
        ['src', 1, 0, [['app.js', 1, 0]]],
      ],
    ],
  ])(
    'lists %s in the changed-files card',
    (_label, fileStats, root, groups) => {
      const card = changedFilesCard({
        files: fileStats.length,
        added: 9,
        removed: 3,
        fileStats,
      });

      expect(card.rootSegments).toEqual(root);
      expect(
        card.groups.map((group) => [
          group.directory,
          group.added,
          group.removed,
          group.rows.map((row) => [row.name, row.added, row.removed]),
        ]),
      ).toEqual(groups);
      expect(
        card.groups
          .flatMap((group) => group.rows.map((row) => row.path))
          .sort(),
      ).toEqual(fileStats.map((entry) => entry.path).sort());
    },
  );

  it('keeps the network host and its share independently expandable beside a drive', () => {
    const card = changedFilesCard(
      {
        files: 2,
        added: 2,
        removed: 0,
        fileStats: [
          lines('\\\\nas\\share\\plan.md', 1, 0),
          lines('C:\\work\\todo.md', 1, 0),
        ],
      },
      { tree: true },
    );
    const host = card.groups.find((group) => group.directory === '\\\\nas');
    expect(host.path).toBe('\\\\nas');
    expect(host.children[0].path).toBe('\\\\nas\\share');
    expect(host.children[0].rows[0].path).toBe('\\\\nas\\share\\plan.md');
  });

  it('shows only the count columns some file has', () => {
    const card = (fileStats) =>
      changedFilesCard({
        files: fileStats.length,
        added: 1,
        removed: 1,
        fileStats,
      });

    expect(
      card([lines('a.txt', 6, 2), lines('b.txt', null, null)]).countKinds,
    ).toEqual(['added', 'removed']);
    expect(card([lines('b.txt', 2, 0)]).countKinds).toEqual(['added']);
    expect(card([lines('c.txt', null, null)]).countKinds).toEqual([]);
  });

  it('heads the changed-files card with the totals and counts unnamed files', () => {
    expect(
      changedFilesCard({
        files: 205,
        added: 9,
        removed: 3,
        fileStats: [lines('a.txt', 9, 3)],
      }),
    ).toMatchObject({
      title: t('chat.changeStats.filesMany', { count: 205 }),
      added: 9,
      removed: 3,
      unlisted: 204,
    });
  });

  it('bounds distinct files when unnamed changes may overlap across Runs', () => {
    const paths = Array.from({ length: 200 }, (_, index) => String(index));
    const run = { changeStats: { files: 201, paths, added: 201, removed: 0 } };
    const span = runsChangeStats([run, run]);
    expect(changeStatsParts(span)[0].text).toContain('201–202');
    expect(changeStatsLabel(span)).toContain('201–202');
    expect(changedFilesCard(span)).toMatchObject({
      title: t('chat.changeStats.filesMany', { count: '201–202' }),
      added: 402,
      unlistedMinimum: 1,
      unlisted: 2,
    });
  });
});

describe('Run children', () => {
  it.each([
    ['the persisted duration', { durationMs: 4200 }, undefined, '4.2'],
    [
      'the measured span over the frozen estimate',
      { durationMs: 4200, durationEstimateMs: 3000 },
      undefined,
      '4.2',
    ],
    [
      'the frozen estimate once deltas stopped growing',
      {
        durationMs: null,
        durationEstimateMs: 3000,
        streaming: true,
        timestamp: '2026-08-24T10:00:00+00:00',
      },
      undefined,
      '3.0',
    ],
    [
      'a live tick from the first streamed delta',
      {
        durationMs: null,
        streaming: true,
        timestamp: '2026-08-24T10:00:00+00:00',
      },
      Date.parse('2026-08-24T10:00:00+00:00') + 8300,
      '8.3',
    ],
    [
      'nothing for a non-streamed block without duration',
      { durationMs: null, streaming: false },
      Date.now(),
      null,
    ],
    [
      'nothing for a streaming block without start time',
      { durationMs: null, streaming: true, timestamp: null },
      Date.now(),
      null,
    ],
  ])('labels a reasoning block with %s', (_label, child, nowMs, value) => {
    expect(reasoningDurationLabel(child, nowMs)).toBe(
      value === null ? '' : seconds(value),
    );
  });

  it('shows a streaming Tool preview before its started event', () => {
    expect(
      visibleRunChildren({
        items: [
          {
            type: 'tool_call',
            streaming: true,
            name: 'session_search',
            partialArgumentsText: '{"query": "ca',
            output: '',
          },
        ],
      }),
    ).toHaveLength(1);
  });

  it('marks only the latest visible streaming child of a running Run as working', () => {
    const reasoning = {
      id: 'reasoning-one',
      type: 'reasoning',
      content: 'Inspect the request.',
      streaming: true,
    };
    const answer = {
      id: 'answer-one',
      type: 'assistant_output',
      content: 'I will inspect it.',
      streaming: true,
    };
    const tool = {
      id: 'tool-one',
      type: 'tool_call',
      name: 'read',
      streaming: true,
      status: 'preparing',
    };
    const separator = {
      ...reasoning,
      id: 'empty-reasoning',
      content: '  <!-- -->\n',
    };
    const items = [reasoning, answer, tool, separator];

    expect(visibleRunChildren({ items })).toEqual([reasoning, answer, tool]);
    expect(
      items.map((child) =>
        isRunChildWorking({ status: 'running', items }, child),
      ),
    ).toEqual([false, false, true, false]);
    expect(isRunChildWorking({ status: 'completed', items }, tool)).toBe(false);
  });

  it.each([
    [{ kind: 'tool_call', toolName: 'bash', toolStatus: 'running' }, true],
    ...['success', 'failed', 'cancelled'].map((toolStatus) => [
      { kind: 'tool_call', toolName: 'bash', toolStatus },
      false,
    ]),
    [
      {
        kind: 'tool_call',
        toolName: 'bash',
        toolStatus: 'running',
        streaming: true,
      },
      false,
    ],
    ...['read', 'edit', 'grep'].map((toolName) => [
      { kind: 'tool_call', toolName, toolStatus: 'running' },
      false,
    ]),
    [{ kind: 'sub_agent', dotStatus: 'running' }, true],
    ...['success', 'failed', 'cancelled'].map((dotStatus) => [
      { kind: 'sub_agent', dotStatus },
      false,
    ]),
    [{ kind: 'reasoning' }, false],
    [{}, false],
    [null, false],
    [undefined, false],
  ])('offers a cancel control for %o: %s', (row, cancellable) => {
    expect(isRowCancellable(row)).toBe(cancellable);
  });
});

describe('background command rows', () => {
  const nowMs = Date.parse('2026-09-04T12:30:00Z');
  const timing = {
    started_at: '2026-09-04T12:00:00Z',
    completed_at: '2026-09-04T12:00:01Z',
  };
  const commandIdRow = (value) => ({
    label: t('chat.details.commandId'),
    value,
    mono: true,
  });
  const state = (status, stillRunning = false) => ({ status, stillRunning });
  const foregroundBash = () =>
    backgroundCommandTool({
      id: 'bash-foreground',
      arguments: { command: 'npm test' },
      result: {
        ok: true,
        data: { exit_code: 0, output: 'passed' },
        artifacts: [],
      },
    });
  // A call whose shell exited while a process it started still ran.
  const lingeringBash = (fields = {}) =>
    backgroundCommandTool({
      id: 'bash-lingering',
      timing,
      result: {
        ok: true,
        data: {
          status: 'exited',
          exit_code: 0,
          command_id: 'cmd_one',
          still_running: ['node (PID 4242)'],
          output: 'serving',
        },
        artifacts: [],
      },
      ...fields,
    });

  it.each([
    ['running', false, 'running'],
    ['completed', false, 'success'],
    ['failed', false, 'failed'],
    ['stopped', false, 'cancelled'],
    ['completed', true, 'running'],
  ])(
    'shows a %s command (processes still running: %s) with the %s dot',
    (status, stillRunning, dotStatus) => {
      expect(
        backgroundCommandRowState(
          backgroundCommandTool(),
          {},
          { cmd_one: state(status, stillRunning) },
        ),
      ).toEqual({
        commandId: 'cmd_one',
        command: 'npm run dev',
        fullCommand: 'npm run dev',
        needsRaw: false,
        description: '',
        dotStatus,
        outcomeDotStatus: stillRunning ? 'success' : dotStatus,
        processes: [],
        stillRunning,
        callEnded: false,
      });
    },
  );

  it('resolves the further of the live and durable states, else has ended', () => {
    const tool = backgroundCommandTool();
    const dot = (durable, live) =>
      backgroundCommandRowState(tool, durable, live).dotStatus;

    expect(
      dot({ cmd_one: state('running') }, { cmd_one: state('stopped') }),
    ).toBe('cancelled');
    // A live `running` that missed the end never undoes it.
    expect(
      dot({ cmd_one: state('completed') }, { cmd_one: state('running') }),
    ).toBe('success');
    expect(dot({ cmd_one: state('failed') }, {})).toBe('failed');
    // Processes left running never start again.
    expect(
      dot(
        { cmd_one: state('completed', true) },
        { cmd_one: state('completed') },
      ),
    ).toBe('success');
    // A command the server no longer reports has ended; how is unknown.
    expect(dot({}, {})).toBe('ended');
    expect(dot({}, { cmd_one: state('ended') })).toBe('ended');
    // A view that follows no commands keeps a plain Tool row.
    expect(backgroundCommandRowState(tool, null, null)).toBeNull();
    // A delayed snapshot cannot resurrect one of the leftover processes.
    const shrinking = backgroundCommandRowState(
      tool,
      {
        cmd_one: {
          ...state('completed', true),
          processes: ['node (pid 7)', 'vite (pid 9)'],
          processesObservedAt: 1,
        },
      },
      {
        cmd_one: {
          ...state('completed', true),
          processes: ['node (pid 7)'],
          processesObservedAt: 2,
        },
      },
    );
    expect(shrinking.processes).toEqual(['node (pid 7)']);
    // A remaining process can start new children; the newer observation wins
    // regardless of whether History or a live event carries it.
    const growing = backgroundCommandRowState(
      tool,
      {
        cmd_one: {
          ...state('completed', true),
          processes: ['node (pid 7)', 'helper (pid 10)'],
          processesObservedAt: 3,
        },
      },
      {
        cmd_one: {
          ...state('completed', true),
          processes: ['node (pid 7)'],
          processesObservedAt: 2,
        },
      },
    );
    expect(growing.processes).toEqual(['node (pid 7)', 'helper (pid 10)']);

    expect(backgroundCommandStatusDetails(tool, shrinking).rows).toContainEqual(
      {
        label: t('chat.toolState.stillRunning'),
        value: 'node (pid 7)',
        mono: true,
      },
    );
    expect(
      backgroundCommandRowState(
        foregroundBash(),
        {},
        { cmd_one: state('running') },
      ),
    ).toBeNull();
  });

  it.each([
    ['its processes run', { cmd_one: state('completed', true) }, 'running'],
    ['its processes ended', { cmd_one: state('completed') }, 'success'],
    ['nothing reports it, by its own exit', {}, 'success'],
  ])(
    'follows a call whose shell exited while a process ran once %s',
    (_label, live, dotStatus) => {
      expect(backgroundCommandRowState(lingeringBash(), {}, live)).toEqual(
        expect.objectContaining({
          commandId: 'cmd_one',
          dotStatus,
          callEnded: true,
        }),
      );
    },
  );

  it.each([
    [
      'ticks from the Tool call start while the command runs',
      backgroundCommandTool({ timing }),
      state('running'),
      () => minutesSeconds(30, 0),
    ],
    [
      'marks a stopped command as cancelled',
      backgroundCommandTool({ timing }),
      state('stopped'),
      () => t('chat.toolCancelled'),
    ],
    [
      'shows no time once the command ended',
      backgroundCommandTool({ timing }),
      state('completed'),
      () => '',
    ],
    [
      'says so while processes it started still run',
      lingeringBash(),
      state('completed', true),
      () =>
        t('chat.commandWithProcesses', {
          outcome: t('chat.commandOutcomeWithCode', {
            status: t('chat.toolState.success'),
            code: 0,
          }),
          processes: t('chat.toolStillRunning'),
        }),
    ],
    [
      "shows a call's own duration once its processes ended",
      lingeringBash(),
      state('completed'),
      () => '1.0s',
    ],
  ])('%s', (_label, tool, live, expected) => {
    const rowState = backgroundCommandRowState(tool, {}, { cmd_one: live });

    expect(backgroundCommandToolStatusLabel(tool, rowState, nowMs)).toBe(
      expected(),
    );
  });

  it.each([
    [
      'a running command with its hand-off meaning',
      backgroundCommandTool({ timing }),
      state('running'),
      (moment) => ({
        title: t('chat.toolState.background'),
        text: t('chat.toolState.backgroundHint'),
        rows: [
          {
            label: t('chat.details.started'),
            value: moment(timing.started_at),
          },
          { label: t('chat.details.runningFor'), value: minutesSeconds(30, 0) },
          commandIdRow('cmd_one'),
        ],
      }),
    ],
    [
      'processes a command left running',
      lingeringBash(),
      state('completed', true),
      (moment) => ({
        title: t('chat.toolState.success'),
        text: t('chat.toolState.stillRunningHint'),
        rows: [
          {
            label: t('chat.details.started'),
            value: moment(timing.started_at),
          },
          {
            label: t('chat.details.finished'),
            value: moment(timing.completed_at),
          },
          { label: t('chat.details.duration'), value: '1.0s' },
          commandIdRow('cmd_one'),
        ],
      }),
    ],
    [
      'a failed command',
      backgroundCommandTool({ timing }),
      state('failed'),
      () => ({
        title: t('chat.toolState.failed'),
        text: '',
        rows: [commandIdRow('cmd_one')],
      }),
    ],
    [
      'a command the server no longer reports',
      backgroundCommandTool({ timing }),
      undefined,
      () => ({
        title: t('chat.toolState.ended'),
        text: t('chat.toolState.endedHint'),
        rows: [commandIdRow('cmd_one')],
      }),
    ],
  ])('details %s', (_label, tool, live, expected) => {
    const rowState = backgroundCommandRowState(
      tool,
      {},
      live ? { cmd_one: live } : {},
    );
    const moment = (value) => formatMoment(value, { nowMs, seconds: true });

    expect(backgroundCommandStatusDetails(tool, rowState, nowMs)).toEqual(
      expected(moment),
    );
  });

  it('keeps the live clock running until the handed-off command ends', () => {
    const items = (tool) => [
      { id: 'run-1', type: 'assistant_run', items: [tool] },
    ];
    const handedOff = items(backgroundCommandTool({ timing }));

    expect(
      latestLiveClockStart(handedOff, {}, { cmd_one: state('running') }),
    ).toBe(new Date(timing.started_at).getTime());
    expect(
      latestLiveClockStart(
        [{ ...handedOff[0], inherited: true }],
        {},
        { cmd_one: state('running') },
      ),
    ).toBeNull();
    expect(
      latestLiveClockStart(
        handedOff,
        {},
        { cmd_one: state('running') },
        { cmd_one: state('completed') },
      ),
    ).toBeNull();
    // Processes left running show no ticking time.
    expect(
      latestLiveClockStart(
        items(lingeringBash()),
        {},
        {
          cmd_one: state('completed', true),
        },
      ),
    ).toBeNull();
  });

  it('splits Activity panel work into running and finished, newest start first', () => {
    const task = (id, dotStatus, startedAt) => ({
      id,
      kind: id.startsWith('command') ? 'command' : 'subagent',
      dotStatus,
      tool: startedAt ? { timing: { started_at: startedAt } } : {},
    });
    const reflection = (runId, status, startedAt) => ({
      runId,
      status,
      startedAt,
    });

    const sections = activitySections(
      [
        task('subagent:late', 'running', '2026-10-06T10:03:00Z'),
        task('command:early', 'running', '2026-10-06T10:01:00Z'),
        task('subagent:untimed', 'success', ''),
        task('subagent:done', 'failed', '2026-10-06T10:00:00Z'),
      ],
      [
        reflection('mid', 'running', '2026-10-06T10:02:00Z'),
        reflection('old', 'completed', '2026-10-06T09:00:00Z'),
      ],
    );

    const keys = (entries) => entries.map((entry) => entry.key);
    expect(keys(sections.running)).toEqual([
      'subagent:late',
      'reflection:mid',
      'command:early',
    ]);
    expect(keys(sections.finished)).toEqual([
      'subagent:done',
      'reflection:old',
      'subagent:untimed',
    ]);
    expect(sections.running.map((entry) => entry.kind)).toEqual([
      'subagent',
      'reflection',
      'command',
    ]);
  });

  it('lists handed-off commands as Activity panel tasks', () => {
    const tasks = backgroundTasks(
      [
        {
          id: 'run-1',
          type: 'assistant_run',
          items: [backgroundCommandTool(), foregroundBash()],
        },
      ],
      {},
      { cmd_one: state('running') },
      { cmd_one: state('stopped') },
    );

    expect(tasks).toEqual([
      expect.objectContaining({
        id: 'command:cmd_one',
        kind: 'command',
        commandId: 'cmd_one',
        dotStatus: 'cancelled',
      }),
    ]);
    expect(backgroundTaskTimeLabel(tasks[0], {}, nowMs)).toBe(
      t('chat.toolCancelled'),
    );
  });
});

describe('Reflection rows', () => {
  it.each([
    ['memory_reflection', true],
    ['skill_reflection', true],
    ['reflection', true],
    ['user', false],
    [undefined, false],
  ])('classifies Run kind %s as a Reflection: %s', (runKind, reflection) => {
    expect(isReflectionRunKind(runKind)).toBe(reflection);
  });

  it('projects tracking entries into rows, running first and then newest first', () => {
    const rows = reflectionTaskRows({
      reflectionTasks: {
        'run-old-finished': {
          sessionId: 'fork-a',
          runKind: 'skill_reflection',
          status: 'completed',
          startedAt: '2026-08-24T08:00:00.000Z',
        },
        'run-running': {
          sessionId: 'fork-b',
          runKind: 'memory_reflection',
          status: 'running',
          startedAt: '2026-08-24T07:00:00.000Z',
        },
        'run-newer-finished': {
          sessionId: 'fork-c',
          runKind: 'reflection',
          status: 'failed',
          startedAt: '2026-08-24T10:00:00.000Z',
        },
        'run-broken': { sessionId: '' },
        'run-unknown-kind': {
          sessionId: 'fork-d',
          runKind: 'cron',
          status: 'completed',
        },
      },
    });

    expect(rows.map(({ runId, scope }) => [runId, scope])).toEqual([
      ['run-running', 'memory'],
      ['run-newer-finished', 'combined'],
      ['run-old-finished', 'skill'],
      ['run-unknown-kind', ''],
    ]);
    expect(rows[0]).toMatchObject({ sessionId: 'fork-b', status: 'running' });
    expect(reflectionTaskRows(undefined)).toEqual([]);
    expect(reflectionTaskRows({})).toEqual([]);
  });

  it.each([
    [
      'a later Memory change by a background Reflection',
      {
        store: 'memory',
        scope: 'agent',
        text: 'Uses pytest.',
        later: { actor: 'tool', run_kind: 'memory_reflection' },
      },
      'Nothing was undone: the Agent Memory entry “Uses pytest.” was changed again later by a background Reflection',
    ],
    [
      'a later shared Project Memory change',
      {
        store: 'memory',
        scope: 'project',
        project_id: 'demo',
        text: 'Discuss rollout.',
        later: { actor: 'tool' },
      },
      'Nothing was undone: the Project Memory (demo) entry “Discuss rollout.” was changed again later by an Agent',
    ],
    [
      'a Skill edited outside vBot',
      { store: 'skill', skill: 'deploy', later: { actor: 'external' } },
      'Nothing was undone: Skill “deploy” was changed again later by an edit outside vBot',
    ],
    [
      'a later Memory change by an Extension',
      {
        store: 'memory',
        scope: 'agent',
        text: 'Uses pytest.',
        later: { actor: 'extension' },
      },
      'Nothing was undone: the Agent Memory entry “Uses pytest.” was changed again later by an Extension',
    ],
    [
      'a later change of unknown revision',
      { store: 'skill', skill: 'deploy', later: null },
      'Nothing was undone: Skill “deploy” was changed again later. Change it directly instead.',
    ],
    [
      'a shared Skill changed in another Agent home',
      {
        store: 'skill',
        skill: 'deploy',
        skill_owner_id: 'release',
        later: { actor: 'external' },
      },
      'Nothing was undone: Skill “deploy (release)” was changed again later by an edit outside vBot',
    ],
  ])('names %s that blocks an undo', (_label, conflict, expected) => {
    const at = '2026-09-05T10:30:00Z';
    const later = conflict.later
      ? { ...conflict.later, revision: 2, at }
      : null;

    const text = reflectionUndoErrorText({
      conflict: { revision: 1, ...conflict, later },
      message: 'server text',
    });

    expect(text).toContain(expected);
    if (later) {
      expect(text).toContain(`(${formatAbsoluteTime(at)})`);
    }
  });

  it('keeps the server message of any other undo failure', () => {
    expect(
      reflectionUndoErrorText({ conflict: null, message: 'Disk full.' }),
    ).toBe('Disk full.');
    expect(reflectionUndoErrorText(null)).toBe('');
  });

  it('formats coarse elapsed labels and stays empty without a parseable start', () => {
    const start = '2026-08-24T10:00:00.000Z';

    expect(reflectionElapsedLabel(start, Date.parse(start) + 45_123)).toBe(
      t('chat.activity.reflectionElapsedSeconds', { count: 45 }),
    );
    expect(reflectionElapsedLabel(start, Date.parse(start) + 125_000)).toBe(
      t('chat.activity.reflectionElapsedMinutes', { count: 2 }),
    );
    expect(reflectionElapsedLabel('', Date.now())).toBe('');
    expect(reflectionElapsedLabel(start, Number.NaN)).toBe('');
  });
});
