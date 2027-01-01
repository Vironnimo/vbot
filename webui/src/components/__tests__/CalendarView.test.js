// @vitest-environment jsdom

import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { flushSync, mount, unmount } from 'svelte';

import { init, t } from '../../lib/i18n.js';
import { createStandaloneNavigation } from '../../lib/navigation.svelte.js';
import { rpcBackedApiMock } from './apiMock.support.js';
import { reactiveProps } from './reactiveProps.support.svelte.js';

const rpcMock = vi.fn();

vi.mock('svelte', async () => {
  return import('../../../node_modules/svelte/src/index-client.js');
});

vi.mock('$lib/api.js', () =>
  rpcBackedApiMock(rpcMock, {
    updateCronJob: (params) => rpcMock('automation.update', params),
  }),
);

const { default: CalendarView } = await import('../CalendarView.svelte');
const { monthlyLabel } = await import('../calendar/presentation.js');

function calendarWindow({
  events = [],
  occurrences = [],
  cron = [],
  incomplete = false,
  calendarIncomplete = false,
  timezone = 'UTC',
} = {}) {
  return {
    events,
    occurrences,
    cron,
    cron_incomplete: incomplete,
    calendar_incomplete: calendarIncomplete,
    system_timezone: timezone,
  };
}

// A stored event; timed times are naive local times of `tz_name`.
function calendarEvent(overrides = {}) {
  return {
    id: 'evt-1',
    title: 'Standup',
    description: null,
    location: null,
    all_day: false,
    recurring: false,
    start: '2026-09-23T09:00:00',
    end: '2026-09-23T09:30:00',
    tz_name: 'UTC',
    rrule: null,
    exdates: [],
    overrides: {},
    ...overrides,
  };
}

function occurrence(title, startUtc, endUtc, overrides = {}) {
  return {
    id: `evt-${title}`,
    event_id: `evt-${title}`,
    title,
    description: null,
    location: null,
    all_day: false,
    recurring: false,
    start: startUtc.slice(0, 19),
    end: endUtc.slice(0, 19),
    start_utc: startUtc,
    end_utc: endUtc,
    original_start: startUtc.slice(0, 19),
    overridden: false,
    ...overrides,
  };
}

// The weekly Standup on Wednesdays and its occurrence on 2026-09-23.
function weeklyStandup() {
  return calendarWindow({
    events: [calendarEvent({ recurring: true, rrule: 'FREQ=WEEKLY;BYDAY=WE' })],
    occurrences: [
      occurrence(
        'Standup',
        '2026-09-23T09:00:00+00:00',
        '2026-09-23T09:30:00+00:00',
        { id: 'evt-1_20260923T0900', event_id: 'evt-1', recurring: true },
      ),
    ],
  });
}

// An Agent job of `evt-1` as `automation.list` returns it.
function eventJob(overrides = {}) {
  return {
    id: 'cron-1',
    target: 'main',
    agent_id: 'main',
    name: 'Prepare the agenda',
    prompt: 'Prepare the agenda',
    schedule_type: 'event',
    event_id: 'evt-1',
    event_title: 'Standup',
    event_edge: 'start',
    event_offset_minutes: -30,
    session_id: null,
    status: 'active',
    last_outcome: null,
    next_fire_at: '2026-09-23T08:30:00+00:00',
    ...overrides,
  };
}

// The open quick tooltip's rows as [label, value] pairs.
function tooltipRows() {
  return [...document.querySelectorAll('#app-tooltip dd')].map((value) => [
    value.previousElementSibling?.tagName === 'DT'
      ? value.previousElementSibling.textContent
      : '',
    value.textContent,
  ]);
}

function focusWithKeyboard(element) {
  document.body.dispatchEvent(
    new KeyboardEvent('keydown', { key: 'Tab', bubbles: true }),
  );
  element.focus();
  flushSync();
}

function serveWindow(window, jobs = [], created = { event: calendarEvent() }) {
  rpcMock.mockImplementation((method) => {
    if (method === 'calendar.create') {
      return Promise.resolve(created);
    }
    if (method === 'calendar.window') {
      return Promise.resolve(window);
    }
    if (method === 'automation.list') {
      return Promise.resolve({ jobs, system_timezone: window.system_timezone });
    }
    if (method === 'agent.list') {
      return Promise.resolve({
        agents: [{ id: 'main', name: 'Main', created_at: 'main-stamp' }],
      });
    }
    if (method === 'project.list') {
      return Promise.resolve({ projects: [] });
    }
    if (method === 'session.list') {
      return Promise.resolve({ sessions: [], next_cursor: null });
    }
    if (method.startsWith('calendar.')) {
      return Promise.resolve({});
    }
    return Promise.reject(new Error(`Unexpected RPC: ${method}`));
  });
}

async function waitForCondition(predicate, attempts = 50) {
  for (let attempt = 0; attempt < attempts; attempt += 1) {
    flushSync();
    if (predicate()) {
      return;
    }
    await Promise.resolve();
  }
  flushSync();
  if (!predicate()) {
    throw new Error('condition not met');
  }
}

function showView(view) {
  const label = t(`calendar.view.${view}`);
  [...document.querySelectorAll('[role="tab"]')]
    .find((tab) => tab.textContent.trim() === label)
    .click();
  flushSync();
}

// Intl separates date ranges with (thin) spaces; compare plain text.
function plainText(element) {
  return element.textContent.replace(/\s+/g, ' ').trim();
}

function button(label, root = document) {
  const match = [...root.querySelectorAll('button')].find(
    (item) => item.textContent.trim() === label,
  );
  expect(match, `button not found: ${label}`).toBeTruthy();
  return match;
}

function chooseOption(id, label) {
  document.getElementById(id).click();
  flushSync();
  const option = [
    ...document.querySelectorAll(`#${id}-listbox [role="option"]`),
  ].find((item) => item.textContent.trim() === label);
  expect(option).toBeTruthy();
  option.click();
  flushSync();
}

function typeInto(id, value) {
  const input = document.getElementById(id);
  input.value = value;
  input.dispatchEvent(new Event('input', { bubbles: true }));
  flushSync();
}

function rpcCalls(method) {
  return rpcMock.mock.calls
    .filter(([name]) => name === method)
    .map(([, params]) => params);
}

async function mountCalendarView(props = {}) {
  const component = mount(CalendarView, { target: document.body, props });
  flushSync();
  await waitForCondition(
    () => document.querySelector('.calendar-grid') !== null,
  );
  return component;
}

describe('CalendarView', () => {
  let mountedComponent = null;

  beforeEach(() => {
    init('en');
    rpcMock.mockReset();
    serveWindow(calendarWindow());
  });

  afterEach(() => {
    if (mountedComponent) {
      unmount(mountedComponent);
      mountedComponent = null;
    }
    vi.useRealTimers();
  });

  it('renders the month grid with today when nothing is scheduled', async () => {
    mountedComponent = await mountCalendarView();

    // Regression: an empty window used to replace the whole calendar with an
    // empty state; the grid itself shows that nothing is scheduled.
    expect(document.querySelectorAll('.calendar-weekday')).toHaveLength(7);
    expect(document.querySelectorAll('.calendar-cell')).toHaveLength(42);
    expect(document.querySelector('.calendar-cell.is-today')).not.toBeNull();
    expect(document.querySelector('.empty-state__title')).toBeNull();
  });

  it.each([
    ['UTC', '23:59'],
    ['Europe/Berlin', '21:59'],
    ['Asia/Kolkata', '18:29'],
  ])(
    'updates Today across midnight and sleep in %s without navigating',
    async (timezone, time) => {
      vi.useFakeTimers();
      vi.setSystemTime(new Date(`2026-09-22T${time}:45Z`));
      serveWindow(calendarWindow({ timezone }));
      const navigation = createStandaloneNavigation();
      mountedComponent = await mountCalendarView({ navigation });
      const todayNumber = () =>
        document.querySelector('.is-today .calendar-day-number')?.textContent;
      expect(todayNumber()).toBe('22');
      await vi.advanceTimersByTimeAsync(15_000);
      flushSync();
      expect(todayNumber()).toBe('23');
      expect(navigation.place).toEqual(['month', '2026-09-22']);
      showView('week');
      await waitForCondition(() => todayNumber() === '23');
      vi.setSystemTime(Date.now() + 86_400_000);
      window.dispatchEvent(new Event('focus'));
      flushSync();
      expect(todayNumber()).toBe('24');
      showView('agenda');
      button(t('calendar.today')).click();
      await waitForCondition(() =>
        document.querySelector('.calendar-agenda-today'),
      );
      expect(document.querySelector('.calendar-agenda-free')).not.toBeNull();
      expect(rpcCalls('calendar.window').at(-1).from).toBe('2026-09-24');
    },
  );

  describe('on a fixed day', () => {
    beforeEach(() => {
      vi.useFakeTimers({ toFake: ['Date'] });
      vi.setSystemTime(new Date('2026-09-23T12:00:00Z'));
    });

    it('shows incomplete preview feedback alongside entries until a complete reload', async () => {
      const partial = calendarWindow({
        incomplete: true,
        calendarIncomplete: true,
        occurrences: [
          occurrence(
            'Local event',
            '2026-09-23T09:00:00Z',
            '2026-09-23T10:00:00Z',
          ),
        ],
        cron: [
          {
            job_id: 'job',
            name: 'Projected job',
            fire_at: '2026-09-23T11:00:00Z',
          },
        ],
      });
      serveWindow(partial);
      const props = reactiveProps({ calendarRefreshToken: 0 });
      mountedComponent = mount(CalendarView, { target: document.body, props });
      const notices = () =>
        document.querySelectorAll(
          '.calendar-view .calendar-preview-notice[role="status"]',
        );
      await waitForCondition(() => notices().length === 1);
      document.querySelector('.calendar-chip--cron').click();
      await waitForCondition(() => notices().length === 2);
      const titles = () =>
        [
          ...document.querySelectorAll(
            '.calendar-entry-title, .calendar-run-link span:last-child',
          ),
        ].map((entry) => entry.textContent);
      expect(titles()).toEqual(
        expect.arrayContaining(['Local event', 'Projected job']),
      );

      const reload = Promise.withResolvers();
      rpcMock.mockImplementation((method) =>
        method === 'calendar.window'
          ? reload.promise
          : Promise.resolve({ jobs: [] }),
      );
      props.calendarRefreshToken += 1;
      flushSync();
      expect(notices()).toHaveLength(2);
      expect(titles()).toEqual(
        expect.arrayContaining(['Local event', 'Projected job']),
      );
      reload.reject(new Error('Window unavailable'));
      await waitForCondition(() => document.querySelector('.banner--error'));
      expect(notices()).toHaveLength(0);

      // The same entries in a complete response remove the warning.
      serveWindow({
        ...partial,
        cron_incomplete: false,
        calendar_incomplete: false,
      });
      props.calendarRefreshToken += 1;
      await waitForCondition(
        () =>
          document.querySelector('.calendar-grid') && notices().length === 0,
      );
      expect(notices()).toHaveLength(0);
      expect(titles()).toEqual(
        expect.arrayContaining(['Local event', 'Projected job']),
      );
    });

    it('does not claim an empty incomplete agenda is free, or carry its warning into another period', async () => {
      serveWindow(calendarWindow({ incomplete: true }));
      const navigation = createStandaloneNavigation(['agenda', '2026-09-23']);
      const props = reactiveProps({ navigation, calendarRefreshToken: 0 });
      mountedComponent = mount(CalendarView, {
        target: document.body,
        props,
      });
      await waitForCondition(() => document.querySelector('.calendar-agenda'));
      document.querySelector('.calendar-chip--cron').click();
      flushSync();
      expect(
        document.querySelector('.calendar-preview-notice[role="status"]'),
      ).not.toBeNull();
      expect(document.querySelectorAll('.calendar-entry')).toHaveLength(0);
      expect(
        document.querySelector('.calendar-agenda-free').textContent.trim(),
      ).not.toBe(t('calendar.freeDay'));

      const next = Promise.withResolvers();
      rpcMock.mockImplementation((method) =>
        method === 'calendar.window'
          ? next.promise
          : Promise.resolve({ jobs: [] }),
      );
      navigation.navigate(['day', '2026-09-24']);
      flushSync();
      expect(document.querySelector('.calendar-preview-notice')).toBeNull();
      expect(document.querySelector('.calendar-loading')).not.toBeNull();
      expect(document.querySelector('.calendar-agenda')).toBeNull();
      expect(document.querySelector('.calendar-chip-count')).toBeNull();
      next.reject(new Error('Window unavailable'));
      await waitForCondition(() => document.querySelector('.banner--error'));

      // An invalidation retries the failed navigation silently. Only the new
      // period's response can replace the error with entries and counts.
      serveWindow(calendarWindow());
      props.calendarRefreshToken += 1;
      flushSync();
      expect(document.querySelector('.calendar-loading')).not.toBeNull();
      expect(document.querySelector('.calendar-preview-notice')).toBeNull();
      expect(document.querySelector('.calendar-columns')).toBeNull();
      await waitForCondition(() => document.querySelector('.calendar-columns'));
      expect(document.querySelector('.calendar-chip-count').textContent).toBe(
        '0',
      );
      expect(document.querySelector('.calendar-preview-notice')).toBeNull();
    });

    it('heads week columns with compact labels under a week range', async () => {
      mountedComponent = await mountCalendarView();
      showView('week');
      await waitForCondition(() => document.querySelector('.calendar-columns'));

      // The toolbar names the week once; columns show only weekday and day
      // instead of repeating the full date and year seven times.
      expect(plainText(document.querySelector('.calendar-heading'))).toBe(
        'Sep 21 – 27, 2026',
      );
      const headings = [
        ...document.querySelectorAll('.calendar-column-heading'),
      ];
      expect(headings.map(plainText)).toEqual([
        'Mon 21',
        'Tue 22',
        'Wed 23',
        'Thu 24',
        'Fri 25',
        'Sat 26',
        'Sun 27',
      ]);
      expect(headings[0].getAttribute('aria-label')).toBe(
        'Monday, September 21, 2026',
      );
      const today = document.querySelector('.calendar-column.is-today');
      expect(plainText(today.querySelector('.calendar-column-heading'))).toBe(
        'Wed 23',
      );
    });

    it('shows the period named by the place and makes each period change a step', async () => {
      const navigation = createStandaloneNavigation(['week', '2026-09-02']);
      mountedComponent = mount(CalendarView, {
        target: document.body,
        props: { navigation },
      });
      await waitForCondition(
        () => document.querySelector('.calendar-columns') !== null,
      );
      expect(plainText(document.querySelector('.calendar-heading'))).toBe(
        'Aug 31 – Sep 6, 2026',
      );
      expect(rpcCalls('calendar.window')[0]).toEqual({
        from: '2026-08-31',
        to: '2026-09-06',
      });

      document
        .querySelector(`button[aria-label="${t('calendar.prevWeek')}"]`)
        .click();
      flushSync();
      expect(navigation.place).toEqual(['week', '2026-08-26']);
      expect(plainText(document.querySelector('.calendar-heading'))).toBe(
        'Aug 24 – 30, 2026',
      );
      showView('month');
      expect(navigation.place).toEqual(['month', '2026-08-26']);
      button(t('calendar.today')).click();
      flushSync();
      expect(navigation.place).toEqual(['month', '2026-09-23']);

      // The empty place (the view's start page) names the month around today.
      navigation.navigate([]);
      flushSync();
      expect(navigation.place).toEqual(['month', '2026-09-23']);
    });

    it('clips the rendered period and request at the calendar boundaries', async () => {
      const navigation = createStandaloneNavigation(['month', '0001-01-01']);
      mountedComponent = await mountCalendarView({ navigation });
      expect(button('‹').disabled).toBe(true);
      expect(rpcCalls('calendar.window').at(-1).from).toBe(
        '0001-01-01T00:00:00Z',
      );

      serveWindow(
        calendarWindow({
          occurrences: [
            occurrence(
              'Last day',
              '9999-12-31T12:00:00Z',
              '9999-12-31T13:00:00Z',
            ),
          ],
        }),
      );
      navigation.navigate(['week', '9999-12-31']);
      await waitForCondition(() => document.querySelector('.calendar-columns'));
      expect(document.querySelectorAll('.calendar-column')).toHaveLength(5);
      expect(button('›').disabled).toBe(true);
      expect(rpcCalls('calendar.window').at(-1).to).toBe(
        '9999-12-31T23:59:59.999999Z',
      );
      showView('agenda');
      await waitForCondition(() =>
        document.querySelector('.calendar-agenda-day'),
      );
      expect(document.querySelector('.calendar-agenda').textContent).toContain(
        'Last day',
      );
    });

    it('names the shown day once in the day view', async () => {
      mountedComponent = await mountCalendarView();
      showView('day');
      await waitForCondition(() => document.querySelector('.calendar-columns'));

      expect(plainText(document.querySelector('.calendar-heading'))).toBe(
        'Wednesday, September 23, 2026',
      );
      expect(document.querySelector('.calendar-column-heading')).toBeNull();
      expect(
        document.querySelector('.calendar-column').getAttribute('aria-label'),
      ).toBe('Wednesday, September 23, 2026');
    });

    it('marks days of neighbouring months in the month grid', async () => {
      mountedComponent = await mountCalendarView();

      const outside = [
        ...document.querySelectorAll('.calendar-cell.is-outside'),
      ].map((cell) => plainText(cell.querySelector('.calendar-day-number')));
      // The six-week grid of September 2026 runs from Monday, August 31 to
      // Sunday, October 11.
      expect(outside).toEqual([
        '31',
        ...Array.from({ length: 11 }, (_, index) => String(index + 1)),
      ]);
    });

    it('opens the create form from the toolbar or an empty day in a padded modal with labelled controls', async () => {
      mountedComponent = await mountCalendarView();

      button(t('calendar.newEvent')).click();
      flushSync();

      // The Modal shell renders body snippets directly; the form wraps the
      // padded `.modal-body` and its footer. Without that body the form sits
      // flush against the modal edges.
      expect(
        document.querySelector('.modal > .calendar-form > .modal-body'),
      ).not.toBeNull();
      for (const id of [
        'calendar-form-title-input',
        'calendar-form-location',
        'calendar-form-start-date',
        'calendar-form-start-time',
        'calendar-form-end-date',
        'calendar-form-end-time',
      ]) {
        expect(
          document.querySelector(`.calendar-form label[for="${id}"]`),
        ).not.toBeNull();
        expect(document.querySelector(`.calendar-form input#${id}`)).not.toBe(
          null,
        );
      }
      expect(document.getElementById('calendar-form-start-date').value).toBe(
        'Wed, Sep 23, 2026',
      );

      button(t('common.cancel')).click();
      flushSync();
      expect(document.querySelector('.calendar-form')).toBeNull();

      // The first surface of the September grid is Monday, August 31.
      document.querySelector('.calendar-cell-surface').click();
      flushSync();
      expect(document.getElementById('calendar-form-start-date').value).toBe(
        'Mon, Aug 31, 2026',
      );
    });

    it('creates a weekly recurring event through the shared choice fields', async () => {
      mountedComponent = await mountCalendarView();
      button(t('calendar.newEvent')).click();
      flushSync();

      // The labels still name the Dropdown triggers.
      const freqTrigger = document.getElementById('calendar-form-freq');
      expect(freqTrigger.tagName).toBe('BUTTON');
      expect(
        document.querySelector(
          '.calendar-form label[for="calendar-form-freq"]',
        ),
      ).not.toBeNull();
      expect(document.querySelector('.calendar-form select')).toBeNull();
      expect(document.querySelector('.calendar-weekday-picker')).toBeNull();

      typeInto('calendar-form-title-input', 'Standup');
      const weekly = t('calendar.form.freqWeekly');
      chooseOption('calendar-form-freq', weekly);
      expect(freqTrigger.textContent.trim()).toBe(weekly);
      expect(document.querySelector('.calendar-weekday-picker')).not.toBeNull();
      const wednesday = document.querySelector(
        '.calendar-weekday-option[aria-pressed="true"]',
      );
      wednesday.click();
      flushSync();
      button(t('calendar.form.create')).click();
      flushSync();
      expect(rpcCalls('calendar.create')).toEqual([]);
      wednesday.click();
      flushSync();
      chooseOption('calendar-form-end-mode', t('calendar.form.endsUntil'));
      expect(
        document.querySelector('.calendar-form-ends .date-field'),
      ).not.toBeNull();
      chooseOption('calendar-form-end-mode', t('calendar.form.endsCount'));
      expect(
        document.querySelector('.calendar-form-ends input[type="number"]'),
      ).not.toBeNull();

      button(t('calendar.form.create')).click();
      await waitForCondition(
        () => document.querySelector('.calendar-form') === null,
      );

      // A new weekly event repeats on its start's weekday, a Wednesday.
      expect(rpcCalls('calendar.create')).toEqual([
        {
          title: 'Standup',
          description: null,
          location: null,
          start: '2026-09-23T09:00:00',
          end: '2026-09-23T10:00:00',
          rrule: 'FREQ=WEEKLY;BYDAY=WE;COUNT=10',
        },
      ]);
    });

    it('keeps a monthly weekday choice while the start date is typed', async () => {
      mountedComponent = await mountCalendarView();
      button(t('calendar.newEvent')).click();
      flushSync();
      typeInto('calendar-form-title-input', 'Review');
      typeInto('calendar-form-start-date', '9/30/2026');
      chooseOption('calendar-form-freq', t('calendar.form.freqMonthly'));
      const lastWednesday = monthlyLabel('last', '2026-09-30');
      chooseOption('calendar-form-monthly', lastWednesday);

      // On the way, "9/3" is a date without a last weekday: the form shows
      // its day of the month but keeps the choice for the final date.
      typeInto('calendar-form-start-date', '9/3');
      expect(
        document.getElementById('calendar-form-monthly').textContent.trim(),
      ).toBe(monthlyLabel('day', '2026-09-03'));
      typeInto('calendar-form-start-date', '9/30/2026');
      expect(
        document.getElementById('calendar-form-monthly').textContent.trim(),
      ).toBe(lastWednesday);

      button(t('calendar.form.create')).click();
      await waitForCondition(() => rpcCalls('calendar.create').length === 1);
      expect(rpcCalls('calendar.create')[0]).toMatchObject({
        start: '2026-09-30T09:00:00',
        rrule: 'FREQ=MONTHLY;BYDAY=-1WE',
      });
    });

    it.each([
      ['create', 'success', 'replaced'],
      ['create', 'failure', 'replaced'],
      ['update', 'success', 'replaced'],
      ['update', 'failure', 'replaced'],
      ['create', 'success', 'edited'],
      ['create', 'failure', 'edited'],
      ['update', 'success', 'edited'],
      ['update', 'failure', 'edited'],
    ])(
      'keeps a newer draft when an earlier %s finishes with %s and its form was %s',
      async (operation, outcome, transition) => {
        vi.useFakeTimers();
        serveWindow(weeklyStandup());
        const backend = rpcMock.getMockImplementation();
        const pending = Promise.withResolvers();
        let firstWrite = true;
        rpcMock.mockImplementation((method, params) => {
          if (method === `calendar.${operation}` && firstWrite) {
            firstWrite = false;
            return pending.promise;
          }
          return backend(method, params);
        });
        mountedComponent = await mountCalendarView();
        if (operation === 'update') {
          document.querySelector('.calendar-cell .calendar-entry').click();
          flushSync();
          button(
            t('common.edit'),
            document.querySelector('.calendar-event-card'),
          ).click();
        } else {
          button(t('calendar.newEvent')).click();
        }
        flushSync();
        typeInto('calendar-form-title-input', 'First draft');
        const checkDelivery = operation === 'create' && transition === 'edited';
        const createFields = () => [
          document.querySelector('input[name="calendar-entry-kind"]'),
          document.getElementById('calendar-form-notify'),
          document.getElementById('calendar-reminder-target'),
          document.getElementById('calendar-reminder-minutes'),
        ];
        if (checkDelivery) {
          document.getElementById('calendar-form-notify').click();
          await waitForCondition(() =>
            document
              .getElementById('calendar-reminder-target')
              ?.textContent.includes('Main'),
          );
        }
        button(
          t(operation === 'update' ? 'common.save' : 'calendar.form.create'),
        ).click();
        await waitForCondition(
          () => rpcCalls(`calendar.${operation}`).length === 1,
        );
        if (checkDelivery) {
          for (const field of createFields()) expect(field.disabled).toBe(true);
        }
        if (transition === 'replaced') {
          button(t('common.cancel')).click();
          flushSync();
          button(t('calendar.newEvent')).click();
          flushSync();
          expect(button(t('calendar.form.create')).disabled).toBe(false);
        }
        typeInto('calendar-form-title-input', 'New draft');

        if (outcome === 'success') pending.resolve({ event: { id: 'evt-1' } });
        else pending.reject(new Error('previous-draft-failed'));
        // Settle this save without advancing the recurring Today clock.
        await vi.advanceTimersByTimeAsync(0);
        flushSync();

        expect(
          document.getElementById('calendar-form-title-input')?.value,
        ).toBe('New draft');
        expect(document.querySelector('.calendar-detail')).toBeNull();
        if (transition === 'replaced') {
          expect(document.body.textContent).not.toContain(
            'previous-draft-failed',
          );
          expect(button(t('calendar.form.create')).disabled).toBe(false);
        } else {
          expect(
            document.body.textContent.includes('previous-draft-failed'),
          ).toBe(outcome === 'failure');
          const retryCreates = operation === 'create' && outcome === 'failure';
          if (retryCreates) {
            for (const field of createFields())
              expect(field.disabled).toBe(false);
            typeInto('calendar-reminder-minutes', '30');
          }
          const save = button(
            t(retryCreates ? 'calendar.form.create' : 'common.save'),
          );
          expect(save.disabled).toBe(false);
          save.click();
          await waitForCondition(
            () => document.querySelector('.calendar-form') === null,
          );
          const writes = rpcCalls(
            retryCreates ? 'calendar.create' : 'calendar.update',
          );
          expect(writes.at(-1)).toMatchObject({ title: 'New draft' });
          if (retryCreates)
            expect(writes.at(-1).reminder_minutes).toEqual([30]);
          if (outcome === 'success') {
            expect(writes.at(-1)).toEqual({ id: 'evt-1', title: 'New draft' });
            if (operation === 'create')
              expect(rpcCalls('calendar.create')).toHaveLength(1);
          }
        }
      },
    );

    it('enters an all-day event by its last day and stores the day after', async () => {
      mountedComponent = await mountCalendarView();
      button(t('calendar.newEvent')).click();
      flushSync();
      typeInto('calendar-form-title-input', 'Trip');
      document.querySelector('.calendar-form-toggle [role="switch"]').click();
      flushSync();

      expect(document.getElementById('calendar-form-start-time')).toBeNull();
      expect(
        document.querySelector(
          '.calendar-form label[for="calendar-form-end-date"]',
        ).textContent,
      ).toContain(t('calendar.form.lastDay'));
      typeInto('calendar-form-end-date', '2026-09-25');
      button(t('calendar.form.create')).click();
      await waitForCondition(() => rpcCalls('calendar.create').length === 1);

      expect(rpcCalls('calendar.create')[0]).toMatchObject({
        start: '2026-09-23',
        end: '2026-09-26',
        rrule: null,
      });
    });

    it('keeps an Agent job dialog open while its pending edit cannot be saved', async () => {
      serveWindow(weeklyStandup(), [eventJob()]);
      const backend = rpcMock.getMockImplementation();
      const refresh = Promise.withResolvers();
      let refuse = true;
      let firstRefresh = true;
      rpcMock.mockImplementation((method, params) => {
        if (method === 'automation.update') {
          return refuse
            ? Promise.reject(new Error('test-job-write-refused'))
            : Promise.resolve(eventJob(params));
        }
        if (method === 'automation.list' && !refuse) {
          if (firstRefresh) {
            firstRefresh = false;
            return refresh.promise;
          }
          return Promise.resolve({
            jobs: [
              eventJob({
                agent_id: 'desk',
                target: 'desk',
                prompt: 'Current',
                working_project_id: null,
              }),
            ],
          });
        }
        return backend(method, params);
      });
      const listeners = new Set();
      mountedComponent = await mountCalendarView({
        subscribeAgentRenames(listener) {
          listeners.add(listener);
          return () => listeners.delete(listener);
        },
      });
      document.querySelector('.calendar-cell .calendar-entry').click();
      flushSync();
      await waitForCondition(() =>
        Boolean(document.querySelector('.calendar-job-row')),
      );
      document.querySelector('.calendar-job-main').click();
      await waitForCondition(() =>
        Boolean(document.getElementById('calendar-job-prompt')),
      );
      typeInto('calendar-job-prompt', 'Pending event job');
      chooseOption(
        'calendar-job-working-project',
        t('cron.execution.workspace'),
      );
      const close = () => {
        document.dispatchEvent(
          new KeyboardEvent('keydown', { key: 'Escape', bubbles: true }),
        );
        flushSync();
      };
      close();
      await waitForCondition(() => rpcCalls('automation.update').length === 1);
      await waitForCondition(() =>
        document.body.textContent.includes('test-job-write-refused'),
      );
      expect(document.getElementById('calendar-job-prompt').value).toBe(
        'Pending event job',
      );
      refuse = false;
      close();
      await waitForCondition(
        () => document.getElementById('calendar-job-prompt') === null,
      );
      expect(rpcCalls('automation.update')).toHaveLength(2);
      // The event's card stays open below the closed job dialog.
      expect(document.querySelector('.calendar-event-card')).not.toBeNull();
      for (const listener of listeners) listener('desk', 'other');
      for (const listener of listeners) listener('main', 'desk');
      flushSync();
      document.querySelector('.calendar-job-main').click();
      await waitForCondition(() =>
        Boolean(document.getElementById('calendar-job-prompt')),
      );
      expect(document.getElementById('calendar-job-prompt').value).toBe(
        'Pending event job',
      );
      expect(
        document.getElementById('calendar-job-working-project').textContent,
      ).toContain(t('cron.execution.workspace'));
      expect(
        document.getElementById('calendar-job-target').textContent,
      ).toContain('desk');
      refresh.resolve({
        jobs: [
          eventJob({
            agent_id: 'desk',
            target: 'desk',
            prompt: 'Pending event job',
            working_project_id: null,
          }),
        ],
      });
      await waitForCondition(() =>
        document
          .querySelector('.calendar-job-agent')
          .textContent.includes('Current'),
      );
      expect(
        document.querySelector('.calendar-job-agent').textContent,
      ).toContain('desk');
    });

    it('shows an entry in a card beside it that Escape or a press outside closes', async () => {
      serveWindow(weeklyStandup());
      mountedComponent = await mountCalendarView();
      const entry = document.querySelector('.calendar-cell .calendar-entry');
      entry.focus();
      entry.click();
      await waitForCondition(
        () =>
          document.activeElement ===
          document.querySelector('.calendar-event-card'),
      );

      // A non-modal dialog named by the event, with its date and time and
      // how it repeats.
      const card = document.querySelector('.calendar-event-card');
      expect(card.getAttribute('role')).toBe('dialog');
      expect(card.hasAttribute('aria-modal')).toBe(false);
      expect(
        document.getElementById(card.getAttribute('aria-labelledby'))
          .textContent,
      ).toBe('Standup');
      expect(plainText(card.querySelector('.calendar-detail-time'))).toBe(
        'Wednesday, September 23 · 9:00 – 9:30 AM',
      );
      expect(card.textContent).toContain(
        t('calendar.repeat.weekly', { days: 'Wednesday' }),
      );

      // Escape closes it and returns to the entry.
      card.dispatchEvent(
        new KeyboardEvent('keydown', { key: 'Escape', bubbles: true }),
      );
      flushSync();
      expect(document.querySelector('.calendar-event-card')).toBeNull();
      expect(document.activeElement).toBe(entry);

      // A press elsewhere in the Calendar closes it too.
      entry.click();
      flushSync();
      expect(document.querySelector('.calendar-event-card')).not.toBeNull();
      document
        .querySelector('.calendar-grid')
        .dispatchEvent(new MouseEvent('pointerdown', { bubbles: true }));
      flushSync();
      expect(document.querySelector('.calendar-event-card')).toBeNull();
    });

    it.each([
      ['00:30', '00:45', 'GMT+2', 'GMT+2'],
      ['00:30', '01:45', 'GMT+2', 'GMT+1'],
      ['00:30', '01:30', 'GMT+2', 'GMT+1'],
      ['01:30', '01:45', 'GMT+1', 'GMT+1'],
    ])(
      'distinguishes repeated wall times for %s to %s UTC in the grid and card',
      async (from, to, startOffset, endOffset) => {
        vi.setSystemTime(new Date('2026-10-25T12:00:00Z'));
        serveWindow(
          calendarWindow({
            timezone: 'Europe/Berlin',
            events: [calendarEvent()],
            occurrences: [
              occurrence(
                'Standup',
                `2026-10-25T${from}:00Z`,
                `2026-10-25T${to}:00Z`,
                { event_id: 'evt-1' },
              ),
            ],
          }),
        );
        mountedComponent = await mountCalendarView();
        const entry = document.querySelector('.calendar-cell .calendar-entry');
        expect(
          entry.querySelector('.calendar-entry-time').textContent,
        ).toContain(startOffset);
        focusWithKeyboard(entry);
        expect(tooltipRows()[0][1].match(/GMT\+\d/g)).toEqual([
          startOffset,
          endOffset,
        ]);
        entry.click();
        flushSync();
        expect(
          plainText(document.querySelector('.calendar-detail-time')).match(
            /GMT\+\d/g,
          ),
        ).toEqual([startOffset, endOffset]);
      },
    );

    it('opens an entry in its card and saves an edit in the server wall clock', async () => {
      serveWindow(
        calendarWindow({
          timezone: 'Europe/Berlin',
          events: [
            calendarEvent({
              title: 'Dentist',
              location: 'Main Street 4',
              start: '2026-09-23T09:00:00',
              end: '2026-09-23T10:00:00',
              tz_name: 'Europe/Berlin',
            }),
          ],
          occurrences: [
            occurrence(
              'Dentist',
              '2026-09-23T07:00:00+00:00',
              '2026-09-23T08:00:00+00:00',
              { id: 'evt-1', event_id: 'evt-1', location: 'Main Street 4' },
            ),
          ],
        }),
      );
      mountedComponent = await mountCalendarView();

      // The entry's card gives the complete title, the zone of its time and
      // its location.
      focusWithKeyboard(
        document.querySelector('.calendar-cell .calendar-entry'),
      );
      expect(
        document.querySelector('#app-tooltip .app-tooltip__title').textContent,
      ).toBe('Dentist');
      expect(tooltipRows()[1]).toEqual([
        t('calendar.details.timeZone'),
        'Europe/Berlin',
      ]);
      expect(tooltipRows()).toContainEqual([
        t('calendar.form.location'),
        'Main Street 4',
      ]);

      document.querySelector('.calendar-cell .calendar-entry').click();
      flushSync();

      // Regression: clicking an entry used to bubble to the create surface, so
      // the form opened instead of the event's card.
      expect(document.querySelector('.calendar-detail')).not.toBeNull();
      expect(document.querySelector('.calendar-form')).toBeNull();
      expect(document.querySelector('.calendar-detail').textContent).toContain(
        'Main Street 4',
      );

      button(t('common.edit')).click();
      flushSync();
      // 07:00 UTC is 09:00 in Berlin; the form presents that wall clock.
      expect(document.getElementById('calendar-form-start-date').value).toBe(
        'Wed, Sep 23, 2026',
      );
      expect(document.getElementById('calendar-form-start-time').value).toBe(
        '9:00 AM',
      );
      expect(document.getElementById('calendar-form-end-time').value).toBe(
        '10:00 AM',
      );
      // A single event has no occurrence to edit on its own.
      expect(document.querySelector('.calendar-edit-scope')).toBeNull();

      typeInto('calendar-form-title-input', 'Dentist updated');
      button(t('common.save')).click();
      await waitForCondition(() => rpcCalls('calendar.update').length === 1);

      // Regression: resaving without edits must not shift the event by the
      // zone offset.
      expect(rpcCalls('calendar.update')).toEqual([
        {
          id: 'evt-1',
          title: 'Dentist updated',
        },
      ]);
    });

    it('changes only the chosen occurrence of a repeating event', async () => {
      serveWindow(weeklyStandup());
      mountedComponent = await mountCalendarView();
      document.querySelector('.calendar-cell .calendar-entry').click();
      flushSync();
      button(t('common.edit')).click();
      flushSync();

      // The series is edited by default, with its repetition.
      expect(document.getElementById('calendar-form-freq')).not.toBeNull();
      const [series, only] = document.querySelectorAll(
        '.calendar-edit-scope input[type="radio"]',
      );
      expect(series.checked).toBe(true);
      only.click();
      flushSync();
      // One occurrence keeps the series' repetition.
      expect(document.getElementById('calendar-form-freq')).toBeNull();

      typeInto('calendar-form-title-input', 'Standup with guests');
      typeInto('calendar-form-start-time', '10:00');
      button(t('common.save')).click();
      await waitForCondition(() => rpcCalls('calendar.update').length === 1);

      // A new start keeps the occurrence's length.
      expect(rpcCalls('calendar.update')).toEqual([
        {
          id: 'evt-1_20260923T0900',
          title: 'Standup with guests',
          start: '2026-09-23T10:00:00.000Z',
          end: '2026-09-23T10:30:00.000Z',
        },
      ]);
    });

    it('shows the Agent jobs of an event on its entry instead of as Schedule Runs', async () => {
      const window = weeklyStandup();
      window.cron = [
        {
          job_id: 'cron-1',
          name: 'Prepare the agenda',
          fire_at: '2026-09-23T08:30:00+00:00',
          schedule_type: 'event',
          event_id: 'evt-1',
          occurrence_id: 'evt-1_20260923T0900',
        },
      ];
      serveWindow(window, [eventJob()]);
      mountedComponent = await mountCalendarView();

      // The job runs from its event, not as a separate Schedule entry.
      expect(document.querySelector('.calendar-entry--cron')).toBeNull();
      const entry = document.querySelector('.calendar-cell .calendar-entry');
      expect(entry.querySelector('.calendar-entry-jobs').textContent).toBe('1');
      focusWithKeyboard(entry);
      expect(tooltipRows()).toContainEqual([t('calendar.jobs.heading'), '1']);
      const [label, value] = tooltipRows().find(([, text]) =>
        text.startsWith('30 minutes before start'),
      );
      expect(label).toContain('08:30');
      expect(value).toBe('30 minutes before start · main: Prepare the agenda');

      entry.click();
      await waitForCondition(
        () =>
          document.querySelector('[data-testid="calendar-job-cron-1"]') !==
          null,
      );
      expect(document.querySelector('.calendar-jobs h3').textContent).toBe(
        t('calendar.jobs.heading'),
      );
    });

    it('waits for a complete Automation list before reporting an event has no Agent jobs', async () => {
      const jobs = Promise.withResolvers();
      serveWindow(weeklyStandup(), [eventJob()]);
      rpcMock.mockReturnValueOnce(jobs.promise);
      mountedComponent = await mountCalendarView();
      document.querySelector('.calendar-cell .calendar-entry').click();
      flushSync();
      expect(document.querySelector('.calendar-jobs-empty')).toBeNull();

      jobs.resolve({ jobs: [], catalog_incomplete: true });
      await waitForCondition(() =>
        document.querySelector('.calendar-jobs .banner--warn'),
      );
      expect(document.querySelector('.calendar-jobs-empty')).toBeNull();
      button(
        t('common.retry'),
        document.querySelector('.calendar-jobs'),
      ).click();
      await waitForCondition(() =>
        document.querySelector('[data-testid="calendar-job-cron-1"]'),
      );
      expect(document.querySelector('.calendar-jobs .banner')).toBeNull();
    });

    it.each(['appointment', 'reminder'])(
      'creates a %s with reminder delivery in one request',
      async (kind) => {
        serveWindow(calendarWindow(), [], {
          event: calendarEvent(),
          durability_warning: 'Unconfirmed flush',
        });
        const listeners = new Set();
        const onToast = vi.fn();
        const props = reactiveProps({
          onToast,
          agentsRefreshToken: 0,
          subscribeAgentRenames(listener) {
            listeners.add(listener);
            return () => listeners.delete(listener);
          },
        });
        mountedComponent = await mountCalendarView(props);
        button(t('calendar.newEvent')).click();
        flushSync();
        if (kind === 'reminder') {
          document
            .querySelector(
              'input[name="calendar-entry-kind"][value="reminder"]',
            )
            .click();
          flushSync();
          expect(document.getElementById('calendar-form-end-time')).toBeNull();
        } else {
          document.getElementById('calendar-form-notify').click();
        }
        await waitForCondition(() =>
          document
            .getElementById('calendar-reminder-target')
            ?.textContent.includes('Main'),
        );
        typeInto('calendar-form-title-input', 'Call dentist');
        const notify = document.getElementById('calendar-form-notify');
        if (kind === 'appointment') {
          typeInto('calendar-reminder-minutes', '60');
          notify.click();
          flushSync();
        }
        // A renamed Agent can have its old id reassigned while the target
        // picker is open or while the user temporarily disables delivery.
        const backend = rpcMock.getMockImplementation();
        if (kind === 'reminder') {
          rpcMock.mockImplementation((method, params) =>
            method === 'agent.list'
              ? Promise.resolve({ agents: [{ id: 'other' }], complete: false })
              : backend(method, params),
          );
          props.agentsRefreshToken += 1;
          await waitForCondition(() =>
            document.body.textContent.includes(
              t('calendar.jobs.targetsPartial'),
            ),
          );
          expect(
            document.getElementById('calendar-reminder-target').textContent,
          ).toContain('main');
        }
        rpcMock.mockImplementation((method, params) =>
          method === 'agent.list'
            ? Promise.resolve({
                agents: [
                  { id: 'main', name: 'Replacement' },
                  { id: 'desk', name: 'Renamed' },
                ],
              })
            : backend(method, params),
        );
        for (const listener of listeners) listener('main', 'desk');
        props.agentsRefreshToken += 1;
        if (kind === 'appointment') notify.click();
        await waitForCondition(() =>
          document
            .getElementById('calendar-reminder-target')
            ?.textContent.includes('Renamed'),
        );
        expect(document.body.textContent).not.toContain(
          t('calendar.jobs.targetsPartial'),
        );
        button(
          kind === 'reminder'
            ? t('calendar.form.createReminder')
            : t('calendar.form.create'),
        ).click();
        await waitForCondition(() => rpcCalls('calendar.create').length === 1);
        await waitForCondition(() => onToast.mock.calls.length > 0);
        expect(onToast).toHaveBeenCalledExactlyOnceWith(
          expect.objectContaining({
            variant: 'warn',
            autoDismiss: false,
            message: expect.stringContaining('evt-1'),
          }),
        );
        expect(rpcCalls('calendar.create')).toHaveLength(1);
        const [payload] = rpcCalls('calendar.create');
        expect(payload.target).toBe('desk');
        if (kind === 'reminder') {
          expect(payload.kind).toBe('reminder');
          expect(payload).not.toHaveProperty('end');
        } else {
          expect(payload.reminder_minutes).toEqual([60]);
          expect(payload.end).toBeDefined();
        }
      },
    );

    it('groups jobs in Month and Week, and lists them in Day and Agenda only when enabled', async () => {
      const hour = (value) => `2026-09-23T${value}:00:00+00:00`;
      serveWindow(
        calendarWindow({
          occurrences: ['07', '08', '09', '10', '11'].map((value, index) =>
            occurrence(`Entry ${index + 1}`, hour(value), hour(value), {
              kind: 'reminder',
            }),
          ),
          cron: ['06', '12'].map((value, index) => ({
            job_id: `job-${index}`,
            name: `Check ${index}`,
            fire_at: hour(value),
          })),
        }),
      );
      const onOpenCronJob = vi.fn();
      mountedComponent = await mountCalendarView({ onOpenCronJob });
      const chip = document.querySelector('.calendar-chip--cron');
      expect(chip.getAttribute('aria-pressed')).toBe('false');
      expect(document.querySelector('details.calendar-day-runs')).toBeNull();
      expect(document.querySelectorAll('.calendar-reminder-icon')).toHaveLength(
        4,
      );
      const more = document.querySelector('.calendar-entry-more');
      expect(more.textContent).toBe('+1');
      focusWithKeyboard(more);
      expect(tooltipRows().map(([, value]) => value)).toEqual(['Entry 5']);
      chip.click();
      flushSync();
      for (const mode of ['month', 'week']) {
        if (mode === 'week') showView('week');
        await waitForCondition(() =>
          document.querySelector('details.calendar-day-runs'),
        );
        const details = document.querySelectorAll('details.calendar-day-runs');
        expect(details).toHaveLength(1);
        expect(details[0].open).toBe(false);
        details[0].querySelector('summary').click();
        expect(details[0].open).toBe(true);
        const jobs = [...details[0].querySelectorAll('button')];
        expect(jobs.map((item) => item.lastElementChild.textContent)).toEqual([
          'Check 0',
          'Check 1',
        ]);
        jobs[1].click();
        expect(onOpenCronJob).toHaveBeenLastCalledWith('job-1');
      }
      for (const mode of ['day', 'agenda']) {
        showView(mode);
        await waitForCondition(
          () => document.querySelectorAll('.calendar-entry--cron').length === 2,
        );
        expect(document.querySelector('details.calendar-day-runs')).toBeNull();
        focusWithKeyboard(document.querySelector('.calendar-entry--cron'));
        expect(
          document.querySelector('#app-tooltip .app-tooltip__text').textContent,
        ).toBe(t('calendar.details.cronLead'));
      }
      chip.click();
      flushSync();
      expect(document.querySelector('.calendar-entry--cron')).toBeNull();
      expect(document.querySelectorAll('.calendar-reminder-icon')).toHaveLength(
        5,
      );
    });

    function openDeleteDialog() {
      document.querySelector('.calendar-cell .calendar-entry').click();
      flushSync();

      // The card's delete icon asks about the event; each Agent job has its
      // own Delete in its row menu.
      document
        .querySelector(
          `.calendar-event-card button[aria-label="${t('calendar.deleteEvent')}"]`,
        )
        .click();
      flushSync();
      expect(
        document.querySelector('[aria-modal="true"] .modal-title').textContent,
      ).toBe(t('calendar.deleteTitle', { title: 'Standup' }));
      // Deleting the whole event takes its Agent jobs along.
      expect(document.querySelector('.calendar-delete-jobs').textContent).toBe(
        t('calendar.deleteJob'),
      );
    }

    it('refreshes a deleted event even if its jobs could not be removed', async () => {
      serveWindow(weeklyStandup(), [eventJob()]);
      const onToast = vi.fn();
      mountedComponent = await mountCalendarView({ onToast });
      openDeleteDialog();
      serveWindow(calendarWindow());
      const failure = Object.assign(
        new Error('Event deleted. Check storage.'),
        {
          details: { data: { id: 'evt-1', deleted: true } },
        },
      );
      rpcMock.mockRejectedValueOnce(failure);
      button(
        t('calendar.deleteSeriesAction'),
        document.querySelector('.modal-footer'),
      ).click();

      await waitForCondition(
        () => !document.querySelector('.calendar-cell .calendar-entry'),
      );
      expect(rpcCalls('calendar.delete')).toEqual([{ id: 'evt-1' }]);
      expect(onToast).toHaveBeenCalledExactlyOnceWith({
        title: t('calendar.errors.jobsNotRemoved'),
        message: failure.message,
        variant: 'error',
      });
    });

    it('deletes only the chosen occurrence of a repeating event by its id', async () => {
      serveWindow(weeklyStandup(), [eventJob()]);
      mountedComponent = await mountCalendarView();
      // The entry's card names how the series repeats.
      focusWithKeyboard(
        document.querySelector('.calendar-cell .calendar-entry'),
      );
      expect(tooltipRows()).toContainEqual([
        t('calendar.form.recurrence'),
        t('calendar.repeat.weekly', { days: 'Wednesday' }),
      ]);
      openDeleteDialog();
      document
        .querySelectorAll('.calendar-delete-choice input[type="radio"]')[1]
        .click();
      flushSync();
      expect(document.querySelector('.calendar-delete-jobs')).toBeNull();
      button(
        t('calendar.deleteOccurrenceAction'),
        document.querySelector('.modal-footer'),
      ).click();
      await waitForCondition(() => rpcCalls('calendar.delete').length > 0);

      expect(rpcCalls('calendar.delete')).toEqual([
        { id: 'evt-1_20260923T0900' },
      ]);
      expect(rpcCalls('calendar.update')).toEqual([]);
    });
  });
});
