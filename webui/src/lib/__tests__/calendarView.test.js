import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import {
  addDaysToKey,
  createCalendarController,
  createCalendarViewState,
  dayKeyForOccurrence,
  formatTimeInZone,
  groupByDay,
  groupOccurrencesByDay,
  isDayKey,
  monthGridDays,
  sortDayEntries,
  stepAnchor,
  todayKey,
  weekColumnLabel,
  weekRangeLabel,
  weekStartKey,
  windowForView,
} from '../calendarView.js';

import { getCalendarWindow, listCronJobs } from '../api.js';

vi.mock('../api.js', () => ({
  getCalendarWindow: vi.fn(() =>
    Promise.resolve({
      events: [],
      occurrences: [],
      cron: [],
      system_timezone: 'UTC',
    }),
  ),
  createCalendarEvent: vi.fn(() => Promise.resolve({})),
  updateCalendarEvent: vi.fn(() => Promise.resolve({})),
  deleteCalendarEvent: vi.fn(() => Promise.resolve({})),
  listCronJobs: vi.fn(() =>
    Promise.resolve({ jobs: [], system_timezone: 'UTC' }),
  ),
}));

beforeEach(() => {
  vi.clearAllMocks();
});

afterEach(() => {
  vi.useRealTimers();
});

function serverWindow(systemTimezone) {
  return {
    events: [],
    occurrences: [],
    cron: [],
    system_timezone: systemTimezone,
  };
}

describe('day keys and the month grid', () => {
  it('computes zero-padded Monday-first day keys across month boundaries', () => {
    vi.useFakeTimers();
    vi.setSystemTime(new Date('2026-09-01T00:30:00Z'));

    expect(todayKey()).toBe('2026-09-01');
    // The server zone decides the current day, not UTC.
    expect(todayKey('America/Los_Angeles')).toBe('2026-08-31');
    expect(addDaysToKey('2026-08-31', 1)).toBe('2026-09-01');
    expect(addDaysToKey('2026-09-01', -1)).toBe('2026-08-31');
    // 2026-08-31 is a Monday; 2026-09-06 is the Sunday of the same week.
    expect(weekStartKey('2026-08-31')).toBe('2026-08-31');
    expect(weekStartKey('2026-09-06')).toBe('2026-08-31');
  });

  it('builds a six-week month grid marking the month and today', () => {
    const days = monthGridDays('2026-09-15', '2026-09-23');

    expect(days).toHaveLength(42);
    expect(days[0].key).toBe('2026-08-31');
    expect(days.filter((day) => day.inMonth)).toHaveLength(30);
    expect(days.filter((day) => day.isToday).map((day) => day.key)).toEqual([
      '2026-09-23',
    ]);
    const final = monthGridDays('9999-12-01');
    expect(final.at(-1)).toMatchObject({ key: '9999-12-31', dayOfMonth: 31 });
    expect(final.every((day) => isDayKey(day.key))).toBe(true);
  });

  it('labels the week range once with its years and columns compactly', () => {
    // Intl separates ranges with (thin) spaces around an en dash; normalize
    // whitespace so the assertions describe the content, not ICU spacing.
    const plain = (text) => text.replace(/\s+/g, ' ');

    expect(plain(weekRangeLabel('2026-09-23', 'en'))).toBe('Sep 21 – 27, 2026');
    expect(plain(weekRangeLabel('2026-10-01', 'en'))).toBe(
      'Sep 28 – Oct 4, 2026',
    );
    expect(plain(weekRangeLabel('2026-12-31', 'en'))).toBe(
      'Dec 28, 2026 – Jan 3, 2027',
    );
    expect(weekColumnLabel('2026-09-21', 'en')).toEqual({
      weekday: 'Mon',
      dayOfMonth: 21,
    });
  });

  it('requests exactly the rendered days of each view', () => {
    // The month grid shows surrounding days from the adjacent months too, so
    // the request window spans the full 42-day grid, not just the month.
    expect(windowForView('month', '2026-09-15')).toEqual({
      from: '2026-08-31',
      to: '2026-10-11',
    });
    expect(windowForView('week', '2026-09-02')).toEqual({
      from: '2026-08-31',
      to: '2026-09-06',
    });
    expect(windowForView('day', '2026-09-02')).toEqual({
      from: '2026-09-02',
      to: '2026-09-02',
    });
    expect(windowForView('agenda', '2020-01-01')).toEqual({
      from: '2020-01-01',
      to: '2020-01-14',
    });
    for (const view of ['month', 'week', 'agenda']) {
      expect(windowForView(view, '9999-12-29').to).toBe('9999-12-31');
    }
  });

  it('steps the anchor by the period of each view', () => {
    expect(stepAnchor('month', '2026-09-15', 1)).toBe('2026-10-01');
    expect(stepAnchor('month', '2026-01-15', -1)).toBe('2025-12-01');
    expect(stepAnchor('week', '2026-09-02', 1)).toBe('2026-09-09');
    expect(stepAnchor('day', '2026-09-30', 1)).toBe('2026-10-01');
    expect(stepAnchor('agenda', '2026-09-01', -1)).toBe('2026-08-18');
    expect(stepAnchor('week', '9999-12-26', 1)).toBe('9999-12-31');
    for (const view of ['month', 'week', 'day', 'agenda']) {
      expect(stepAnchor(view, '9999-12-31', 1)).toBe('9999-12-31');
      expect(stepAnchor(view, '0001-01-01', -1)).toBe('0001-01-01');
    }
  });

  it('accepts only real calendar dates as day keys', () => {
    expect(isDayKey('2026-02-28')).toBe(true);
    expect(isDayKey('0000-06-15')).toBe(false);
    expect(isDayKey('0099-06-15')).toBe(true);
    expect(addDaysToKey('0099-12-31', 1)).toBe('0100-01-01');
    expect(
      monthGridDays('0099-06-15').filter((day) => day.inMonth),
    ).toHaveLength(30);
    expect(stepAnchor('month', '0100-01-01', -1)).toBe('0099-12-01');
    expect(isDayKey('2026-02-30')).toBe(false);
    expect(isDayKey('2026-9-1')).toBe(false);
    expect(isDayKey('')).toBe(false);
  });
});

describe('server timezone rendering', () => {
  it.each([
    [
      {
        kind: 'reminder',
        all_day: true,
        start: '2026-10-21',
        end: '2026-10-21',
      },
      ['2026-10-21'],
    ],
    [
      {
        kind: 'reminder',
        all_day: false,
        start_utc: '2026-10-20T22:00:00Z',
        end_utc: '2026-10-20T22:00:00Z',
      },
      ['2026-10-21'],
    ],
    [
      { all_day: true, start: '2026-10-20', end: '2026-10-23' },
      ['2026-10-21', '2026-10-22'],
    ],
    [
      {
        all_day: false,
        start_utc: '2026-10-20T21:00:00Z',
        end_utc: '2026-10-21T23:00:00Z',
      },
      ['2026-10-21', '2026-10-22'],
    ],
    [
      {
        all_day: false,
        start_utc: '2026-10-20T21:00:00Z',
        end_utc: '2026-10-21T22:00:00Z',
      },
      ['2026-10-21'],
    ],
    [
      {
        all_day: false,
        start_utc: '2026-10-24T22:00:00Z',
        end_utc: '2026-10-26T00:00:00Z',
      },
      ['2026-10-25', '2026-10-26'],
    ],
  ])(
    'groups the overlapping days of %j, bounded by the visible window',
    (item, days) => {
      expect(
        groupOccurrencesByDay([item], 'Europe/Berlin', {
          from: '2026-10-21',
          to: '2026-10-26',
        }),
      ).toEqual(Object.fromEntries(days.map((day) => [day, [item]])));
    },
  );

  it.each([
    [
      'Antarctica/Casey',
      '2010-03-04T14:55',
      '2010-03-04T15:05',
      ['2010-03-04', '2010-03-05'],
    ],
    [
      'Antarctica/Casey',
      '2010-03-04T12:55',
      '2010-03-04T15:05',
      ['2010-03-04', '2010-03-05'],
    ],
    [
      'Antarctica/Casey',
      '2010-03-04T14:55',
      '2010-03-04T16:05',
      ['2010-03-04', '2010-03-05'],
    ],
    [
      'America/St_Johns',
      '2009-11-01T02:30:55',
      '2009-11-01T02:31:05',
      ['2009-10-31', '2009-11-01'],
    ],
    [
      'Pacific/Apia',
      '2011-12-30T09:55',
      '2011-12-30T10:05',
      ['2011-12-29', '2011-12-31'],
    ],
    ['Pacific/Apia', '2011-12-30T09:55', '2011-12-30T10:00', ['2011-12-29']],
  ])(
    'places spans crossing a date jump in %s at %s to %s once per real day',
    (zone, start, end, days) => {
      const item = { start_utc: `${start}Z`, end_utc: `${end}Z` };
      const visible = windowForView('week', days[0]);
      expect(groupOccurrencesByDay([item], zone, visible)).toEqual(
        Object.fromEntries(days.map((day) => [day, [item]])),
      );
    },
  );

  it('groups occurrences by their day in the server timezone', () => {
    const late = {
      title: 'late',
      all_day: false,
      // 22:00 UTC is already the next day in Europe/Berlin.
      start_utc: '2026-09-02T22:00:00+00:00',
      start_date: '',
    };
    const evening = {
      title: 'evening',
      all_day: false,
      start_utc: '2026-09-02T21:59:00+00:00',
      start_date: '',
    };
    const allDay = {
      title: 'all day',
      all_day: true,
      // An all-day occurrence starts at the server zone's midnight.
      start_utc: '2026-09-04T22:00:00+00:00',
      start: '2026-09-05',
    };

    expect(
      groupByDay([late, evening, allDay], (occurrence) =>
        dayKeyForOccurrence(occurrence, 'Europe/Berlin'),
      ),
    ).toEqual({
      '2026-09-02': [evening],
      '2026-09-03': [late],
      '2026-09-05': [allDay],
    });
    // 07:00 UTC is 09:00 in Europe/Berlin summer time.
    expect(
      formatTimeInZone('2026-09-03T07:00:00+00:00', 'Europe/Berlin', 'en-GB'),
    ).toBe('09:00');
  });

  it('lists all-day entries first, then all timed entries in chronological order', () => {
    const sorted = sortDayEntries([
      {
        all_day: false,
        start_utc: '2026-09-02T10:00:00+00:00',
        fire_at: '',
        title: 'late',
      },
      { all_day: true, start_utc: null, fire_at: '', title: 'allday' },
      {
        all_day: false,
        start_utc: '',
        fire_at: '2026-09-02T09:00:00+00:00',
        title: 'cron',
      },
      {
        all_day: false,
        start_utc: '2026-09-02T08:00:00+00:00',
        fire_at: '',
        title: 'early',
      },
    ]);
    expect(sorted.map((entry) => entry.title)).toEqual([
      'allday',
      'early',
      'cron',
      'late',
    ]);
  });
});

describe('controller', () => {
  it('moves a today anchor to the server day but never an explicit day', async () => {
    vi.useFakeTimers();
    vi.setSystemTime(new Date('2026-09-01T00:30:00Z'));
    getCalendarWindow.mockResolvedValue(serverWindow('America/Los_Angeles'));
    const state = createCalendarViewState();
    const controller = createCalendarController({ state });

    await controller.show('month', todayKey(), { today: true });

    expect(state.anchorKey).toBe('2026-08-31');
    expect(getCalendarWindow).toHaveBeenLastCalledWith({
      from: '2026-07-27',
      to: '2026-09-06',
    });
    expect(todayKey(state.systemTimeZone)).toBe('2026-08-31');

    const explicit = createCalendarViewState();
    await createCalendarController({ state: explicit }).show(
      'month',
      '2026-09-01',
    );
    expect(explicit.anchorKey).toBe('2026-09-01');
  });

  it('loads the window of a shown period only when the period changes', async () => {
    const state = createCalendarViewState();
    const controller = createCalendarController({ state });

    await controller.show('week', '2026-09-09');
    await controller.show('week', '2026-09-09');
    expect(getCalendarWindow).toHaveBeenCalledOnce();
    expect(getCalendarWindow).toHaveBeenLastCalledWith({
      from: '2026-09-07',
      to: '2026-09-13',
    });

    await controller.show('day', '2026-09-09');
    expect(getCalendarWindow).toHaveBeenLastCalledWith(
      windowForView('day', '2026-09-09'),
    );
  });

  it('shows Agent jobs on their events instead of the Schedules layer', async () => {
    const eventJob = {
      id: 'cron-1',
      schedule_type: 'event',
      event_id: 'evt-1',
    };
    getCalendarWindow.mockResolvedValueOnce({
      ...serverWindow('UTC'),
      cron: [
        { job_id: 'cron-1', event_id: 'evt-1', occurrence_id: 'evt-1' },
        { job_id: 'cron-2', fire_at: '2026-09-09T08:00:00+00:00' },
      ],
    });
    listCronJobs.mockResolvedValueOnce({
      jobs: [eventJob, { id: 'cron-2', schedule_type: 'cron' }],
    });
    const state = createCalendarViewState();

    await createCalendarController({ state }).show('week', '2026-09-09');

    expect(state.cron.map((item) => item.job_id)).toEqual(['cron-2']);
    expect(state.jobs).toEqual([eventJob]);
    expect(state.jobsError).toBe('');
  });

  it('shows the events when their Agent jobs cannot be read', async () => {
    getCalendarWindow.mockResolvedValueOnce({
      ...serverWindow('UTC'),
      events: [{ id: 'evt-1' }],
    });
    listCronJobs.mockRejectedValueOnce(new Error('cron store unreadable'));
    const state = createCalendarViewState();

    await createCalendarController({ state }).show('week', '2026-09-09');

    expect(state.loadError).toBe('');
    expect(state.events).toEqual([{ id: 'evt-1' }]);
    expect(state.jobsError).toBe('cron store unreadable');
  });

  it('shows events while Agent jobs are loading and ignores an older jobs response', async () => {
    const older = Promise.withResolvers();
    getCalendarWindow.mockResolvedValue({
      ...serverWindow('UTC'),
      events: [{ id: 'evt-1' }],
    });
    const eventJob = { id: 'new', schedule_type: 'event', event_id: 'evt-1' };
    listCronJobs
      .mockReturnValueOnce(older.promise)
      .mockResolvedValueOnce({ jobs: [eventJob] });
    const state = createCalendarViewState();
    const controller = createCalendarController({ state });

    void controller.show('week', '2026-09-09');
    await vi.waitFor(() => expect(state.loading).toBe(false));
    expect(state.events).toEqual([{ id: 'evt-1' }]);
    expect(state.jobs).toEqual([]);

    await controller.show('week', '2026-09-16');
    expect(state.jobs).toEqual([eventJob]);
    older.resolve({ jobs: [{ ...eventJob, id: 'old' }] });
    await older.promise;
    expect(state.jobs).toEqual([eventJob]);

    // A save crossing a rename must use a read made after the last rename.
    const current = { ...eventJob, target: 'desk', prompt: 'Current' };
    const pending = Promise.withResolvers();
    listCronJobs
      .mockReturnValueOnce(pending.promise)
      .mockResolvedValueOnce({ jobs: [current] });
    const saved = controller.jobChanged(
      eventJob.id,
      { ...eventJob, target: 'main' },
      { waitForJobs: true },
    );
    controller.renameAgent('desk', 'other');
    controller.renameAgent('main', 'desk');
    pending.resolve({ jobs: [{ ...eventJob, target: 'desk' }] });
    expect(await saved).toEqual(current);
    expect(state.jobs).toEqual([current]);
  });

  it.each(['success', 'failure'])(
    'keeps completeness with its projection across reloads and stale %s',
    async (staleOutcome) => {
      const projection = (id, incomplete) => ({
        ...serverWindow('UTC'),
        cron: [{ job_id: id, fire_at: '2026-09-09T08:00:00+00:00' }],
        cron_incomplete: incomplete,
      });
      getCalendarWindow.mockResolvedValueOnce(projection('initial', true));
      const state = createCalendarViewState();
      const controller = createCalendarController({ state });
      await controller.show('day', '2026-09-09');
      expect(state.cronIncomplete).toBe(true);

      getCalendarWindow.mockRejectedValueOnce(new Error('reload failed'));
      await controller.load({ silent: true });
      expect(state.cronIncomplete).toBe(true);
      expect(state.cron[0].job_id).toBe('initial');
      expect(state.loadError).toBe('reload failed');

      const stale = Promise.withResolvers();
      const latest = Promise.withResolvers();
      getCalendarWindow
        .mockReturnValueOnce(stale.promise)
        .mockReturnValueOnce(latest.promise);
      const oldLoad = controller.load({ silent: true });
      const newLoad = controller.load({ silent: true });
      expect(state.cronIncomplete).toBe(true);
      expect(state.cron[0].job_id).toBe('initial');
      latest.resolve(projection('latest', false));
      await newLoad;
      if (staleOutcome === 'success') stale.resolve(projection('stale', true));
      else stale.reject(new Error('stale failure'));
      await oldLoad;
      expect(state.cronIncomplete).toBe(false);
      expect(state.cron[0].job_id).toBe('latest');
      expect(state.loadError).toBe('');

      const next = Promise.withResolvers();
      getCalendarWindow.mockReturnValueOnce(next.promise);
      const navigation = controller.show('day', '2026-09-10');
      expect(state.loading).toBe(true);
      expect(state.cronIncomplete).toBe(false);
      expect(state.cron[0].job_id).toBe('latest');
      next.resolve(projection('next', true));
      await navigation;
      expect(state.loading).toBe(false);
      expect(state.cronIncomplete).toBe(true);
      expect(state.cron[0].job_id).toBe('next');

      // The additive field may be absent on an otherwise complete response.
      getCalendarWindow.mockResolvedValueOnce(
        projection('complete', undefined),
      );
      await controller.load({ silent: true });
      expect(state.cronIncomplete).toBe(false);
      expect(state.cron[0].job_id).toBe('complete');
    },
  );

  it('shows Agent jobs only while their layer is switched on', () => {
    const state = createCalendarViewState();
    const controller = createCalendarController({ state });
    expect(state.showCronLayer).toBe(false);
    controller.toggleJobs();
    expect(state.showCronLayer).toBe(true);
    controller.toggleJobs();
    expect(state.showCronLayer).toBe(false);
  });
});
