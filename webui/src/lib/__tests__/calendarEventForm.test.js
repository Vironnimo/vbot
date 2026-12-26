import { describe, expect, it } from 'vitest';

import {
  buildRrule,
  emptyEventForm,
  eventFormPayload,
  eventFormProblem,
  eventFormValues,
  monthlyChoices,
  moveEventStart,
  occurrenceFormValues,
  parseRrule,
} from '../calendarEventForm.js';

function event(fields) {
  return {
    id: 'evt-1',
    title: 'Review',
    description: null,
    location: null,
    all_day: false,
    tz_name: 'UTC',
    rrule: null,
    ...fields,
  };
}

describe('calendar event form', () => {
  it('shows a timed event in its own zone and an all-day end as its last day', () => {
    // 09:00 in Berlin summer time is 07:00 UTC, the server zone here.
    expect(
      eventFormValues(
        event({
          start: '2026-09-07T09:00:00',
          end: '2026-09-07T10:30:00',
          tz_name: 'Europe/Berlin',
        }),
        'UTC',
      ),
    ).toMatchObject({
      all_day: false,
      start_date: '2026-09-07',
      start_time: '09:00',
      end_date: '2026-09-07',
      end_time: '10:30',
      freq: 'none',
    });
    // The stored end of an all-day event is exclusive.
    expect(
      eventFormValues(
        event({
          all_day: true,
          tz_name: null,
          start: '2026-09-05',
          end: '2026-09-08',
        }),
        'Europe/Berlin',
      ),
    ).toMatchObject({
      all_day: true,
      start_date: '2026-09-05',
      end_date: '2026-09-07',
    });
    // One occurrence shows its own instants in the server zone.
    expect(
      occurrenceFormValues(
        {
          title: 'Moved',
          description: 'Bring notes',
          location: 'Room 2',
          all_day: false,
          start_utc: '2026-09-07T07:00:00+00:00',
          end_utc: '2026-09-07T08:00:00+00:00',
        },
        'Europe/Berlin',
      ),
    ).toMatchObject({
      title: 'Moved',
      location: 'Room 2',
      start_time: '09:00',
      end_time: '10:00',
      freq: 'none',
    });
  });

  it('sends naive times, an exclusive all-day end and the rule of a series only', () => {
    const timed = {
      ...emptyEventForm('2026-09-07'),
      title: ' Review ',
      location: 'Room 2',
      freq: 'daily',
    };
    expect(eventFormPayload(timed)).toEqual({
      title: 'Review',
      description: null,
      location: 'Room 2',
      start: '2026-09-07T09:00:00',
      end: '2026-09-07T10:00:00',
      rrule: 'FREQ=DAILY',
    });
    // One occurrence takes no rule.
    expect(eventFormPayload(timed, { repeats: false })).not.toHaveProperty(
      'rrule',
    );

    const allDay = {
      ...emptyEventForm('2026-09-05'),
      title: 'Trip',
      all_day: true,
      end_date: '2026-09-07',
    };
    // A series without repetition clears a stored rule.
    expect(eventFormPayload(allDay)).toMatchObject({
      start: '2026-09-05',
      end: '2026-09-08',
      rrule: null,
    });
    expect(
      eventFormPayload({ ...timed, location: '' }, { baseline: timed }),
    ).toEqual({
      location: null,
    });
    expect(
      eventFormPayload({ ...timed, freq: 'none' }, { baseline: timed }),
    ).toEqual({
      rrule: null,
    });
    expect(eventFormPayload(timed, { baseline: timed })).toEqual({});
  });

  it.each([
    [
      'America/New_York',
      '2026-03-08',
      '02:30',
      '03:30',
      '03:30',
      '04:30',
      '2026-03-08T07:30:17.000Z',
      '2026-03-08T09:00:00.000Z',
    ],
    [
      'Europe/Berlin',
      '2026-03-29',
      '02:30',
      '03:30',
      '03:30',
      '04:30',
      '2026-03-29T01:30:17.000Z',
      '2026-03-29T03:00:00.000Z',
    ],
    [
      'Australia/Lord_Howe',
      '2026-10-04',
      '02:15',
      '03:15',
      '02:45',
      '03:45',
      '2026-10-03T15:45:17.000Z',
      '2026-10-03T18:00:00.000Z',
    ],
    [
      'Europe/Berlin',
      '2026-10-25',
      '02:30',
      '03:30',
      '02:30',
      '03:30',
      '2026-10-25T00:30:17.000Z',
      '2026-10-25T04:00:00.000Z',
    ],
  ])(
    'edits a resolved DST span in %s without rewriting an untouched series',
    (zone, day, startTime, endTime, shownStart, shownEnd, utcStart, utcEnd) => {
      const stored = event({
        start: `${day}T${startTime}:17`,
        end: `${day}T${endTime}:17`,
        tz_name: zone,
        rrule: 'FREQ=DAILY;INTERVAL=1',
      });
      const baseline = eventFormValues(stored, zone);
      expect(baseline).toMatchObject({
        start_date: day,
        start_time: `${shownStart}:17`,
        end_date: day,
        end_time: `${shownEnd}:17`,
      });
      expect(eventFormValues(stored, 'UTC').start_time).toBe(
        `${shownStart}:17`,
      );
      expect(eventFormProblem(baseline)).toBe('');
      // Keeping times and rule out of a title-only patch preserves the
      // nominal recurring time, seconds and original RRULE in storage.
      expect(
        eventFormPayload({ ...baseline, title: 'Updated' }, { baseline }),
      ).toEqual({
        title: 'Updated',
      });
      // Once a time changes, both endpoints describe the new resolved span.
      expect(
        eventFormPayload({ ...baseline, end_time: '05:00' }, { baseline }),
      ).toEqual({
        start: utcStart,
        end: utcEnd,
      });
    },
  );

  it.each([
    [
      'weekly on chosen days with a count',
      'FREQ=WEEKLY;INTERVAL=2;BYDAY=MO,WE;COUNT=5',
      '2026-09-07',
    ],
    ['daily until a date', 'FREQ=DAILY;UNTIL=20261231', '2026-09-07'],
    ['monthly on the nth weekday', 'FREQ=MONTHLY;BYDAY=3TU', '2026-09-15'],
    ['monthly on the last weekday', 'FREQ=MONTHLY;BYDAY=-1TU', '2026-09-29'],
    ['yearly', 'FREQ=YEARLY', '2026-09-07'],
  ])(
    'edits a rule repeating %s and writes it back unchanged',
    (_label, rule, start) => {
      const fields = parseRrule(rule, start);

      expect(fields.freq).not.toBe('custom');
      expect(buildRrule({ ...fields, start_date: start })).toBe(rule);
    },
  );

  it.each([
    ['FREQ=WEEKLY', 'FREQ=WEEKLY;BYDAY=MO'],
    ['FREQ=MONTHLY;BYMONTHDAY=7', 'FREQ=MONTHLY;BYMONTHDAY=9'],
  ])('keeps the displayed repetition when moving %s', (rrule, movedRule) => {
    const baseline = eventFormValues(
      event({
        all_day: true,
        start: '2026-09-07',
        end: '2026-09-08',
        rrule,
      }),
    );
    // The weekly picker still shows Monday, the monthly option now says day 9.
    const values = { ...baseline };
    moveEventStart(values, { start_date: '2026-09-09' });
    expect(eventFormPayload(values, { baseline })).toEqual({
      start: '2026-09-09',
      end: '2026-09-10',
      rrule: movedRule,
    });
  });

  it('keeps a rule the form cannot show as custom text', () => {
    for (const rule of [
      'FREQ=WEEKLY;BYHOUR=9,17',
      'FREQ=MONTHLY;BYDAY=MO,TU',
      // The 15th is not the start's day of the month.
      'FREQ=MONTHLY;BYMONTHDAY=15',
    ]) {
      const fields = parseRrule(rule, '2026-09-07');
      expect(fields).toMatchObject({ freq: 'custom', custom_rrule: rule });
      expect(buildRrule(fields)).toBe(rule);
    }
  });

  it('offers the monthly weekday choices of the start day', () => {
    // 2026-09-15 is the third Tuesday, 2026-09-29 the last, and 2026-09-24
    // both the fourth and the last Thursday.
    expect(monthlyChoices('2026-09-15')).toEqual(['day', 'nth']);
    expect(monthlyChoices('2026-09-29')).toEqual(['day', 'last']);
    expect(monthlyChoices('2026-09-24')).toEqual(['day', 'nth', 'last']);
  });

  it('keeps the length of an event when its start moves', () => {
    const values = {
      ...emptyEventForm('2026-09-07'),
      start_time: '23:00',
      end_time: '23:30',
    };
    moveEventStart(values, { start_time: '23:45' });
    expect(values).toMatchObject({ end_date: '2026-09-08', end_time: '00:15' });

    const days = {
      ...emptyEventForm('2026-09-05'),
      all_day: true,
      end_date: '2026-09-07',
    };
    moveEventStart(days, { start_date: '2026-09-10' });
    expect(days.end_date).toBe('2026-09-12');
  });

  it('keeps the stored duration when moving an end into or out of a DST gap', () => {
    const stored = event({
      tz_name: 'Europe/Berlin',
      start: '2026-03-29T01:30:00',
      end: '2026-03-29T02:30:00',
      start_utc: '2026-03-29T00:30:00+00:00',
      end_utc: '2026-03-29T01:30:00+00:00',
      rrule: 'FREQ=DAILY',
    });
    const occurrence = {
      ...stored,
      end: '2026-03-29T03:30:00',
      timezone: stored.tz_name,
      original_start: stored.start,
    };
    const overridden = {
      ...stored,
      end: '2026-03-29T01:45:00',
      overrides: { [stored.start]: { start: stored.start, end: stored.end } },
    };
    for (const baseline of [
      eventFormValues(stored),
      occurrenceFormValues(occurrence, 'UTC', stored),
      occurrenceFormValues(occurrence, 'UTC', overridden),
    ]) {
      expect(baseline.end_time).toBe('03:30');
      const moved = { ...baseline };
      moveEventStart(moved, { start_date: '2026-03-30' });
      expect(moved.end_time).toBe('02:30');
      expect(eventFormPayload(moved, { baseline })).toEqual({
        start: '2026-03-29T23:30:00.000Z',
        end: '2026-03-30T00:30:00.000Z',
      });
      moveEventStart(moved, { start_date: baseline.start_date });
      expect(eventFormPayload(moved, { baseline })).toEqual({});
      const longer = { ...baseline, end_time: '04:30' };
      moveEventStart(longer, { start_date: '2026-03-30' });
      expect(longer.end_time).toBe('04:30');
    }

    const baseline = eventFormValues(
      event({
        tz_name: stored.tz_name,
        start: '2026-03-28T01:30:00',
        end: '2026-03-28T02:30:00',
        rrule: stored.rrule,
      }),
    );
    const moved = { ...baseline };
    moveEventStart(moved, { start_date: '2026-03-29' });
    // Calendar infers the nominal 02:30 end. Its UTC instant alone would
    // change all following occurrences to end at 03:30.
    expect(eventFormPayload(moved, { baseline })).toEqual({
      start: '2026-03-29T00:30:00.000Z',
    });
  });

  it.each([
    ['10:00:10', '10:01:50', '11:01:40'],
    ['10:00:20', '10:00:50', '11:00:30'],
  ])(
    'moves a span from %s to %s without losing seconds',
    (start, end, movedEnd) => {
      const baseline = eventFormValues(
        event({
          start: `2026-09-07T${start}`,
          end: `2026-09-07T${end}`,
          start_utc: `2026-09-07T${start}Z`,
          end_utc: `2026-09-07T${end}Z`,
        }),
      );
      const values = { ...baseline };
      moveEventStart(values, { start_date: '2026-09-08' });
      expect(eventFormProblem(values, { baseline })).toBe('');
      expect(eventFormPayload(values, { baseline })).toEqual({
        start: `2026-09-08T${start}.000Z`,
        end: `2026-09-08T${end}.000Z`,
      });
      moveEventStart(values, { start_time: '11:00' });
      expect(eventFormPayload(values, { baseline })).toEqual({
        start: '2026-09-08T11:00:00.000Z',
        end: `2026-09-08T${movedEnd}.000Z`,
      });
    },
  );

  it.each([true, false])(
    'shifts the entire edited span out of a gap (series %s)',
    (repeats) => {
      const baseline = {
        ...emptyEventForm('2026-03-29'),
        title: 'Review',
        timezone: 'Europe/Berlin',
      };
      const values = { ...baseline, start_time: '02:30', end_time: '03:30' };
      expect(eventFormPayload(values, { baseline, repeats })).toEqual({
        start: '2026-03-29T01:30:00.000Z',
        end: '2026-03-29T02:30:00.000Z',
      });
    },
  );

  it.each([
    ['a missing title', { title: ' ' }, {}, 'title'],
    [
      'a date before the Calendar range',
      { start_date: '0099-06-15', end_date: '0099-06-15' },
      {},
      'year',
    ],
    [
      'the first local day even when the UTC date is earlier',
      {
        start_date: '1000-01-01',
        end_date: '1000-01-01',
        start_time: '00:00',
        timezone: 'Europe/Berlin',
      },
      {},
      '',
    ],
    [
      'a timed end beyond the Calendar range',
      { start_date: '9000-12-31', end_date: '9001-01-01' },
      {},
      'year',
    ],
    [
      'an exclusive all-day end beyond the Calendar range',
      { all_day: true, start_date: '9000-12-31', end_date: '9000-12-31' },
      {},
      'allDayEnd',
    ],
    [
      'a last-day reminder without an end',
      { kind: 'reminder', all_day: true, start_date: '9000-12-31' },
      {},
      '',
    ],
    [
      'a title-only edit of a distant occurrence',
      { start_date: '9001-01-01', end_date: '9001-01-01' },
      { repeats: false, baseline: emptyEventForm('9001-01-01') },
      '',
    ],
    ['an end before the start', { end_time: '08:00' }, {}, 'end'],
    [
      'the recurrence limits',
      {
        freq: 'daily',
        interval: '1000',
        end_mode: 'count',
        end_count: '10000',
      },
      {},
      '',
    ],
    [
      'an excessive interval',
      { freq: 'daily', interval: '1001' },
      {},
      'recurrence',
    ],
    [
      'an excessive count',
      { freq: 'daily', end_mode: 'count', end_count: '10001' },
      {},
      'recurrence',
    ],
    [
      'an incomplete repetition',
      { freq: 'daily', interval: '0' },
      {},
      'recurrence',
    ],
    [
      'an end date before the start',
      { freq: 'daily', end_mode: 'until', end_until: '2026-09-01' },
      {},
      'recurrence',
    ],
    // One occurrence does not edit the repetition.
    [
      'one occurrence',
      { freq: 'daily', interval: '0' },
      { repeats: false },
      '',
    ],
  ])('names %s as the form problem', (_label, patch, options, problem) => {
    const values = {
      ...emptyEventForm('2026-09-07'),
      title: 'Review',
      ...patch,
    };

    expect(eventFormProblem(values, options)).toBe(problem);
  });
});

it('preserves a positive overlap interval when editing and moving it', () => {
  const stored = event({
    start: '2026-10-25T02:45:00',
    end: '2026-10-25T03:15:00',
    start_utc: '2026-10-25T00:45:00+00:00',
    end_utc: '2026-10-25T01:15:00+00:00',
    tz_name: 'Europe/Berlin',
  });
  const values = eventFormValues(stored, 'Europe/Berlin');
  expect(values).toMatchObject({ start_time: '02:45', end_time: '02:15' });
  expect(eventFormProblem(values)).toBe('');
  expect(
    eventFormPayload({ ...values, title: 'Updated' }, { baseline: values }),
  ).toEqual({ title: 'Updated' });
  expect(eventFormProblem({ ...values, end_time: '01:00' })).toBe('end');
  const edited = { ...values, end_time: '02:20' };
  expect(eventFormProblem(edited, { baseline: values })).toBe('');
  expect(eventFormPayload(edited, { baseline: values })).toEqual({
    start: '2026-10-25T00:45:00+00:00',
    end: '2026-10-25T01:20:00.000Z',
  });
  moveEventStart(edited, { start_date: '2026-10-26' });
  expect(edited).toMatchObject({ end_date: '2026-10-26', end_time: '03:20' });
  moveEventStart(values, { start_date: '2026-10-26' });
  expect(values).toMatchObject({ end_date: '2026-10-26', end_time: '03:15' });
  expect(eventFormProblem(values)).toBe('');
});

it('keeps an unchanged exact endpoint when only the other time is edited', () => {
  const stored = event({
    start: '2026-10-25T02:30:00',
    end: '2026-10-25T03:30:00',
    start_utc: '2026-10-25T01:30:00+00:00',
    end_utc: '2026-10-25T02:30:00+00:00',
    tz_name: 'Europe/Berlin',
  });
  const baseline = eventFormValues(stored, 'Asia/Tokyo');
  expect(baseline.start_time).toBe('02:30');
  expect(eventFormProblem({ ...baseline, end_time: '02:15' })).toBe('end');
  expect(
    eventFormPayload({ ...baseline, end_time: '02:45' }, { baseline }),
  ).toEqual({
    start: '2026-10-25T01:30:00+00:00',
    end: '2026-10-25T01:45:00.000Z',
  });
});
