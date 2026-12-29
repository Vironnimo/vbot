// @vitest-environment jsdom
import { describe, expect, it, vi } from 'vitest';
import { activeLocaleTag, t } from '../../lib/i18n.js';
import { signalAccessLoss } from '../../lib/api/accessLoss.js';
import { setApplicationTimeZone } from '../../lib/dateTimePrefs.svelte.js';
import { createStandaloneNavigation } from '../../lib/navigation.svelte.js';
import { reactiveProps } from './reactiveProps.support.svelte.js';
import {
  flushSync,
  mount,
  unmount,
  rpcMock,
  StatisticsView,
  makeReport,
  routedRpc,
  reportCalls,
  waitForCondition,
  waitForOverview,
  buttonNamed,
  tileText,
  setupStatisticsViewSuite,
} from './StatisticsView.support.js';

const NOW = Date.parse('2026-06-13T10:00:00Z');

function deferred() {
  let resolve;
  let reject;
  const promise = new Promise((done, fail) => {
    resolve = done;
    reject = fail;
  });
  return { promise, resolve, reject };
}

function panel() {
  return document.querySelector('.stats-view__panel');
}

function overviewCalls() {
  return reportCalls().filter((params) => params.sections.includes('overview'));
}

function mockPeriodRead(reportFor) {
  const period = { start: '2026-06-13T10:37:12.123456Z', unavailable: false };
  const routed = routedRpc(undefined, reportFor, () => period.start);
  rpcMock.mockImplementation((method, params) => {
    if (method !== 'statistics.period') return routed(method, params);
    return period.unavailable
      ? Promise.reject(new Error('period read sentinel'))
      : Promise.resolve({ started_at: period.start });
  });
  return period;
}

function openRecentCalls() {
  const disclosure = [...panel().querySelectorAll('summary')].find(
    (item) => item.textContent.trim() === t('statistics.cost.recent'),
  ).parentElement;
  disclosure.open = true;
  disclosure.dispatchEvent(new Event('toggle'));
}

describe('StatisticsView', () => {
  const suite = setupStatisticsViewSuite();

  it('shows the header, tabs and range at once and loads the Overview section in the Settings time zone', async () => {
    vi.spyOn(Date, 'now').mockReturnValue(NOW);
    setApplicationTimeZone('Europe/Berlin');
    const overview = deferred();
    rpcMock.mockImplementation(
      routedRpc(undefined, (params) => {
        if (params.sections.includes('overview')) return overview.promise;
        const report = makeReport(params.sections);
        if (report.activity) {
          report.generated_at = '2026-06-13T22:15:00.000000Z';
          report.activity.days[0].cost_usd = null;
        }
        return report;
      }),
    );

    suite.mountedComponent = mount(StatisticsView, { target: document.body });
    flushSync();

    expect(document.querySelector('.stats-view .view-header')).toBeTruthy();
    expect(document.querySelector('.stats-view [role="tablist"]')).toBeTruthy();
    expect(
      buttonNamed('statistics.range.30d').getAttribute('aria-pressed'),
    ).toBe('true');
    expect(panel().querySelector('.stats-skeleton')).toBeTruthy();
    expect(panel().getAttribute('aria-busy')).toBe('true');
    await waitForCondition(() => overviewCalls().length === 1);
    // Local midnight in Berlin, 30 calendar days including today.
    // The activity hero covers all time, whatever the range.
    expect(reportCalls()).toEqual([
      {
        since: '2026-05-14T22:00:00.000Z',
        timezone: 'Europe/Berlin',
        sections: ['overview'],
      },
      { timezone: 'Europe/Berlin', sections: ['activity'] },
    ]);

    // The hero sits above the range toolbar: a year of days, the user's
    // active days shaded, and the current streak.
    await waitForCondition(() => document.querySelector('.stats-activity'));
    const hero = document.querySelector('.stats-activity');
    expect(
      hero.compareDocumentPosition(document.querySelector('.stats-toolbar')) &
        Node.DOCUMENT_POSITION_FOLLOWING,
    ).toBeTruthy();
    const cells = hero.querySelectorAll('button.stats-heatmap__cell');
    expect(cells.length).toBeGreaterThan(52 * 7);
    expect(cells[cells.length - 1].dataset.date).toBe('2026-06-14');
    const dayFormat = new Intl.DateTimeFormat(activeLocaleTag(), {
      dateStyle: 'full',
      timeZone: 'UTC',
    });
    for (const cell of [cells[0], cells[cells.length - 1]]) {
      expect(cell.getAttribute('aria-label')).toContain(
        dayFormat.format(new Date(cell.dataset.date)),
      );
    }
    expect(
      hero.querySelectorAll(
        'button.stats-heatmap__cell:not(.stats-heatmap__cell--0)',
      ),
    ).toHaveLength(2);
    expect(hero.querySelectorAll('button[tabindex="0"]')).toHaveLength(1);
    cells[cells.length - 1].focus();
    cells[cells.length - 1].dispatchEvent(
      new KeyboardEvent('keydown', { key: 'Home', bubbles: true }),
    );
    await waitForCondition(() => document.activeElement === cells[0]);
    expect(cells[0].tabIndex).toBe(0);
    buttonNamed('statistics.activity.metric.cost').click();
    flushSync();
    const costLabel = (date) =>
      hero.querySelector(`[data-date="${date}"]`).getAttribute('aria-label');
    expect(costLabel('2026-06-11')).toMatch(/: —$/);
    expect(costLabel('2026-06-13')).toMatch(/: \$0\.00$/);
    expect(hero.textContent).toContain(
      t('statistics.activity.days.many', { count: '2' }),
    );

    const report = makeReport(['overview']);
    report.overview.series.splice(1, 0, {
      date: '2026-06-12',
      cost_usd: null,
      calls: 1,
      runs: 0,
    });
    report.overview.series[0].date = '2026-06-11';
    overview.resolve(report);
    await waitForOverview();

    expect(panel().querySelector('.stats-skeleton')).toBeNull();
    const cost = tileText('statistics.overview.cost');
    expect(cost.value).toBe('$12.50');
    expect(cost.detail).toBe('$4.50 reported · $8.00 estimated');
    const spark = cost.tile.querySelector('.stats-tile__spark-line');
    expect(spark.getAttribute('d').match(/M/g)).toHaveLength(2);
    // A cost change is reported, never judged.
    const costChange = cost.tile.querySelector('.stats-change');
    expect(costChange.textContent).toContain('25.0%');
    expect(costChange.classList).toContain('stats-change--up');
    expect(costChange.classList).toContain('stats-change--neutral');
    // A falling failure rate is good news.
    const runs = tileText('statistics.overview.runs');
    expect(runs.detail).toBe('80.0% completed · 1 failed');
    const failureChange = runs.tile.querySelector(
      '.stats-tile__detail-row .stats-change',
    );
    expect(failureChange.textContent).toContain('15.0 pts');
    expect(failureChange.classList).toContain('stats-change--down');
    expect(failureChange.classList).toContain('stats-change--good');
    expect(document.body.textContent).not.toContain(
      t('statistics.change.noComparison'),
    );
    // Where the cost comes from, the largest share first.
    expect(
      [...panel().querySelectorAll('.stats-bars__label')].map((label) =>
        label.textContent.trim(),
      ),
    ).toEqual([t('statistics.origin.user'), t('statistics.origin.automation')]);
  });

  it('requests only the sections of the tab it shows', async () => {
    const now = vi.spyOn(Date, 'now').mockReturnValue(NOW);
    rpcMock.mockImplementation(
      routedRpc(undefined, (params) => {
        const report = makeReport(params.sections);
        if (params.since) report.window.since = params.since;
        return report;
      }),
    );
    const navigation = createStandaloneNavigation(['overview']);
    suite.mountedComponent = mount(StatisticsView, {
      target: document.body,
      props: { navigation },
    });
    await waitForOverview();

    const expectations = [
      ['usage', ['usage'], 'Plan the release'],
      ['runs', ['runs'], 'model-error-sentinel'],
      ['tools', ['tools', 'skills'], 'unused-skill-sentinel'],
      [
        'diagnostics',
        ['diagnostics'],
        'Runaway sentinel',
        t('statistics.failureClass.server'),
      ],
    ];
    for (const [tab, sections, sentinel, failure] of expectations) {
      buttonNamed(`statistics.subview.${tab}`).click();
      await waitForCondition(() => panel().textContent.includes(sentinel));
      expect(navigation.place).toEqual([tab]);
      expect(reportCalls().at(-1).sections).toEqual(sections);
      if (tab === 'usage') {
        expect(reportCalls().at(-1)).toMatchObject({
          usage_detail: 'summary',
          sparse_usage_series: true,
        });
        expect(
          reportCalls().some((params) => params.usage_detail === 'calls'),
        ).toBe(false);
        const failure = `${t('statistics.failureClass.rate_limit')} · 429`;
        const summarySince = reportCalls().at(-1).since;
        now.mockReturnValue(NOW + 86_400_000);
        openRecentCalls();
        await waitForCondition(() => panel().textContent.includes(failure));
        expect(reportCalls().at(-1).usage_detail).toEqual('calls');
        expect(reportCalls().at(-1).since).toBe(summarySince);
        expect(reportCalls().at(-1)).not.toHaveProperty('sparse_usage_series');
        buttonNamed('common.refresh').click();
        const details = () =>
          reportCalls().filter((params) => params.usage_detail === 'calls');
        await waitForCondition(() => details().length === 2);
        expect(details().at(-1).since).not.toBe(summarySince);
      }
      if (failure) expect(panel().textContent).toContain(failure);
    }
    // Diagnostics opens with every block collapsed.
    expect(panel().querySelectorAll('details').length).toBeGreaterThan(0);
    expect(panel().querySelectorAll('details[open]')).toHaveLength(0);

    const before = reportCalls().length;
    buttonNamed('statistics.subview.limits').click();
    await waitForCondition(() => document.querySelector('.stats-limits'));
    expect(reportCalls()).toHaveLength(before);
    expect(document.querySelector('.stats-toolbar')).toBeNull();
  });

  it('compares the Runs tab with the previous period and names error kinds', async () => {
    // Only a report with a start has a previous period.
    rpcMock.mockImplementation(
      routedRpc(undefined, (params) =>
        params.since
          ? makeReport(params.sections)
          : makeReport(params.sections, {
              runs: { ...makeReport(['runs']).runs, previous: null },
            }),
      ),
    );
    const navigation = createStandaloneNavigation(['runs']);
    suite.mountedComponent = mount(StatisticsView, {
      target: document.body,
      props: { navigation },
    });
    await waitForCondition(() => tileText('statistics.runs.failed'));

    const marker = (key, row = '.stats-tile__value-row') =>
      tileText(key).tile.querySelector(`${row} .stats-change`);
    expect(marker('statistics.overview.runs').textContent).toContain('25.0%');
    expect(marker('statistics.runs.completed').textContent).toContain(
      '5.0 pts',
    );
    expect(marker('statistics.runs.cancelled').textContent).toContain('new');
    // Counts are not judged; a falling failure rate is good news.
    const failed = marker('statistics.runs.failed');
    expect(failed.classList).toContain('stats-change--down');
    expect(failed.classList).toContain('stats-change--neutral');
    const failureRate = marker(
      'statistics.runs.failed',
      '.stats-tile__detail-row',
    );
    expect(failureRate.textContent).toContain('15.0 pts');
    expect(failureRate.classList).toContain('stats-change--good');
    expect(marker('statistics.runs.yourRuns').textContent).toContain('5.0%');
    expect(panel().textContent).not.toContain(
      t('statistics.change.noComparison'),
    );
    // Run cost covers only requests inside Runs; error kinds read as names.
    expect(panel().textContent).toContain(t('statistics.col.runCost'));
    expect(panel().textContent).toContain(t('statistics.errorKind.rate_limit'));

    buttonNamed('statistics.range.all').click();
    await waitForCondition(() =>
      panel().textContent.includes(t('statistics.change.noComparison')),
    );
    expect(panel().querySelector('.stats-tiles .stats-change')).toBeNull();
  });

  it('counts a range of up to two days by the hour in the Settings time zone', async () => {
    setApplicationTimeZone('Europe/Berlin');
    const hourly = makeReport(['overview'], {
      window: {
        since: '2026-06-12T22:00:00.000000Z',
        until: null,
        timezone: 'Europe/Berlin',
        bucket: 'hour',
      },
    });
    hourly.overview.series = hourly.overview.series.map(
      ({ date: _date, ...point }, index) => ({
        hour_start: `2026-06-13T0${8 + index}:00:00.000000Z`,
        ...point,
      }),
    );
    rpcMock.mockImplementation(
      routedRpc(undefined, (params) =>
        params.sections.includes('overview')
          ? hourly
          : makeReport(params.sections),
      ),
    );
    suite.mountedComponent = mount(StatisticsView, { target: document.body });
    await waitForOverview();

    // Hours have no Day/Week/Month periods; each reads as its local time.
    expect(
      document.querySelector('.stats-toolbar .stats-toolbar__range')
        .textContent,
    ).toContain(t('statistics.range.since', { time: 'Jun 13, 12:00 AM' }));
    expect(buttonNamed('statistics.granularity.week')).toBeUndefined();
    expect(
      [...panel().querySelectorAll('.stats-chart__column')].map((column) =>
        column.getAttribute('aria-label').split(':').slice(0, 2).join(':'),
      ),
    ).toEqual(['Jun 13, 10:00 AM', 'Jun 13, 11:00 AM']);
  });

  it('shows a revisited tab from its cache while one request revalidates it', async () => {
    const answers = [];
    rpcMock.mockImplementation(
      routedRpc(undefined, (params) => {
        if (!params.sections.includes('overview')) {
          return makeReport(params.sections);
        }
        const answer = deferred();
        answers.push(answer);
        return answer.promise;
      }),
    );
    suite.mountedComponent = mount(StatisticsView, { target: document.body });
    flushSync();
    await waitForCondition(() => answers.length === 1);
    answers[0].resolve(makeReport(['overview']));
    await waitForOverview();

    buttonNamed('statistics.subview.usage').click();
    await waitForCondition(() =>
      panel().textContent.includes('Plan the release'),
    );
    buttonNamed('statistics.subview.overview').click();
    flushSync();

    // The cached numbers show at once; the toolbar says they are updating.
    expect(tileText('statistics.overview.cost').value).toBe('$12.50');
    expect(
      document.querySelector('.stats-toolbar__meta').textContent,
    ).toContain(t('statistics.updating'));
    expect(overviewCalls()).toHaveLength(2);

    // Leaving and returning while that request is pending starts no other.
    buttonNamed('statistics.subview.usage').click();
    flushSync();
    buttonNamed('statistics.subview.overview').click();
    flushSync();
    expect(overviewCalls()).toHaveLength(2);

    const updated = makeReport(['overview']);
    updated.overview.totals.cost_usd = 20;
    answers[1].resolve(updated);
    await waitForCondition(
      () => tileText('statistics.overview.cost').value === '$20.00',
    );
    expect(
      document.querySelector('.stats-toolbar__meta').textContent,
    ).not.toContain(t('statistics.updating'));

    // A new login on the same page must neither see the previous cache nor
    // share a pending request with the previous login.
    buttonNamed('common.refresh').click();
    await waitForCondition(() => answers.length === 3);
    await unmount(suite.mountedComponent);
    signalAccessLoss('auth_required');
    suite.mountedComponent = mount(StatisticsView, { target: document.body });
    await waitForCondition(() => answers.length === 4);
    answers[2].resolve(updated);
    await answers[2].promise;
    flushSync();
    expect(tileText('statistics.overview.cost')).toBeNull();
    answers[3].resolve(makeReport(['overview']));
    await waitForOverview();
    expect(tileText('statistics.overview.cost').value).toBe('$12.50');
  });

  it('remembers the chosen range across visits', async () => {
    vi.spyOn(Date, 'now').mockReturnValue(NOW);
    rpcMock.mockImplementation(routedRpc());
    suite.mountedComponent = mount(StatisticsView, { target: document.body });
    await waitForOverview();

    buttonNamed('statistics.range.7d').click();
    flushSync();
    expect(overviewCalls().at(-1)).toEqual({
      since: '2026-06-07T00:00:00.000Z',
      timezone: 'UTC',
      sections: ['overview'],
    });
    expect(localStorage.getItem('vbot.statistics.range')).toBe('7d');

    await unmount(suite.mountedComponent);
    suite.mountedComponent = null;
    document.body.innerHTML = '';
    rpcMock.mockClear();

    suite.mountedComponent = mount(StatisticsView, { target: document.body });
    flushSync();
    expect(
      buttonNamed('statistics.range.7d').getAttribute('aria-pressed'),
    ).toBe('true');
    await waitForCondition(() => overviewCalls().length === 1);
    expect(overviewCalls()[0].since).toBe('2026-06-07T00:00:00.000Z');

    buttonNamed('statistics.range.all').click();
    flushSync();
    expect(overviewCalls().at(-1)).toEqual({
      timezone: 'UTC',
      sections: ['overview'],
    });
  });

  it('starts a shared period, switches all sections, reloads other devices and retains all time', async () => {
    let startedAt = null;
    let fail = false;
    const first = '2026-06-13T10:37:12.123456Z';
    const next = '2026-06-13T11:14:00.000000Z';
    const routed = routedRpc(undefined, null, () => startedAt);
    rpcMock.mockImplementation((method, params) => {
      if (method === 'statistics.period')
        return Promise.resolve({ started_at: startedAt });
      if (method === 'statistics.period.start') {
        if (fail) return Promise.reject(new Error('period write sentinel'));
        startedAt = first;
        return Promise.resolve({ started_at: startedAt });
      }
      if (method === 'statistics.period.clear') {
        startedAt = null;
        return Promise.resolve({ started_at: null });
      }
      return routed(method, params);
    });
    const props = reactiveProps({ refreshToken: 0 });
    suite.mountedComponent = mount(StatisticsView, {
      target: document.body,
      props,
    });
    await waitForOverview();
    expect(buttonNamed('statistics.range.period')).toBeUndefined();
    buttonNamed('statistics.period.start').click();
    await waitForCondition(() => overviewCalls().at(-1)?.period === true);
    expect(
      buttonNamed('statistics.range.period').getAttribute('aria-pressed'),
    ).toBe('true');
    expect(localStorage.getItem('vbot.statistics.period')).toBe(first);
    expect(document.body.textContent).not.toContain(
      'statistics.change.noComparison',
    );
    expect(document.body.textContent).not.toContain(
      'statistics.activity.tokensAllTime',
    );
    expect(
      reportCalls()
        .filter((p) => p.sections.includes('activity'))
        .at(-1).period,
    ).toBe(true);
    buttonNamed('statistics.subview.usage').click();
    await waitForCondition(() =>
      reportCalls().at(-1)?.sections.includes('usage'),
    );
    expect(reportCalls().at(-1).period).toBe(true);
    buttonNamed('statistics.range.all').click();
    await waitForCondition(() => !reportCalls().at(-1)?.period);
    expect(reportCalls().at(-1)).not.toHaveProperty('since');

    // A new start from another device overrides the old local range. Its
    // timestamp is part of the cache key, so older period totals cannot flash.
    const before = reportCalls().length;
    startedAt = next;
    // Another tab may have written shared localStorage before this view's event.
    localStorage.setItem('vbot.statistics.period', next);
    props.refreshToken += 1;
    await waitForCondition(
      () =>
        reportCalls().length > before &&
        buttonNamed('statistics.range.period')?.getAttribute('aria-pressed') ===
          'true' &&
        reportCalls().at(-1).period === true,
    );
    expect(
      buttonNamed('statistics.range.period').getAttribute('aria-pressed'),
    ).toBe('true');
    expect(reportCalls().at(-1).period).toBe(true);

    fail = true;
    buttonNamed('statistics.period.start').click();
    await waitForCondition(() =>
      document.body.textContent.includes('period write sentinel'),
    );
    expect(localStorage.getItem('vbot.statistics.period')).toBe(next);
    fail = false;
    buttonNamed('common.retry').click();
    await waitForCondition(
      () => localStorage.getItem('vbot.statistics.period') === first,
    );
    expect(document.body.textContent).not.toContain('period write sentinel');
    buttonNamed('statistics.period.clear').click();
    await waitForCondition(() => !buttonNamed('statistics.range.period'));
    expect(
      buttonNamed('statistics.range.all').getAttribute('aria-pressed'),
    ).toBe('true');
    expect(reportCalls().at(-1)).not.toHaveProperty('period');
    expect(buttonNamed('statistics.period.clear')).toBeUndefined();
  });

  it('rejects an all-time report if another device cleared the selected measurement start', async () => {
    const period = mockPeriodRead((params) => {
      const report = makeReport(params.sections);
      if (report.usage && params.period) report.usage.totals.cost_usd = 7777;
      return report;
    });
    suite.mountedComponent = mount(StatisticsView, { target: document.body });
    await waitForOverview();
    period.start = null;
    buttonNamed('statistics.subview.usage').click();
    await waitForCondition(() =>
      panel().querySelector('#statistics-usage-breakdown'),
    );
    expect(buttonNamed('statistics.range.period')).toBeUndefined();
    expect(
      buttonNamed('statistics.range.all').getAttribute('aria-pressed'),
    ).toBe('true');
    expect(tileText('statistics.overview.cost').value).toBe('$12.50');
  });

  it.each(['7d', 'period'])(
    'refreshes each visible report once when invalidating %s without changing its window',
    async (saved) => {
      const count = (section) =>
        reportCalls().filter((p) => p.sections.includes(section)).length;
      const period = mockPeriodRead();
      period.unavailable = saved === 'period';
      localStorage.setItem('vbot.statistics.range', saved);
      localStorage.setItem('vbot.statistics.period', period.start);
      const props = reactiveProps({ refreshToken: 0 });
      suite.mountedComponent = mount(StatisticsView, {
        target: document.body,
        props,
      });
      await waitForOverview();
      await waitForCondition(() => count('extensions') === 1);
      expect(count('overview')).toBe(1);

      props.refreshToken += 1;
      await waitForCondition(
        () => panel().getAttribute('aria-busy') === 'false',
      );
      expect(count('overview')).toBe(2);
      expect(count('activity')).toBe(2);

      // Neither losing a start outside the selected range nor confirming that
      // the unavailable period was removed changes the visible report keys.
      period.unavailable = !period.unavailable;
      period.start = null;
      props.refreshToken += 1;
      await waitForCondition(
        () =>
          document.body.textContent.includes('period read sentinel') ===
            period.unavailable && panel().getAttribute('aria-busy') === 'false',
      );
      expect(localStorage.getItem('vbot.statistics.range')).toBe(
        saved === 'period' ? 'all' : saved,
      );
      for (const section of ['overview', 'activity', 'extensions']) {
        expect(count(section)).toBe(3);
      }
    },
  );

  it.each([
    ['7d', false],
    ['period', false],
    ['all', true],
  ])(
    'reconciles the saved %s range on retry (new period in another tab: %s)',
    async (saved, newPeriod) => {
      const period = mockPeriodRead();
      period.unavailable = true;
      localStorage.setItem('vbot.statistics.range', saved);
      localStorage.setItem('vbot.statistics.period', period.start);
      const props = reactiveProps({ refreshToken: 0 });
      suite.mountedComponent = mount(StatisticsView, {
        target: document.body,
        props,
      });

      await waitForOverview();
      await waitForCondition(() =>
        reportCalls().some((params) => params.sections.includes('extensions')),
      );
      expect(document.body.textContent).toContain('period read sentinel');
      expect(buttonNamed('statistics.range.period')).toBeUndefined();
      const visible = saved === 'period' ? 'all' : saved;
      expect(
        buttonNamed(`statistics.range.${visible}`).getAttribute('aria-pressed'),
      ).toBe('true');
      expect(localStorage.getItem('vbot.statistics.range')).toBe(saved);
      expect(localStorage.getItem('vbot.statistics.period')).toBe(period.start);
      expect(
        reportCalls()
          .map((p) => p.sections[0])
          .sort(),
      ).toEqual(['activity', 'extensions', 'overview']);
      for (const params of reportCalls()) {
        expect(params).not.toHaveProperty('period');
        expect(Boolean(params.since)).toBe(
          saved === '7d' && !params.sections.includes('activity'),
        );
      }

      if (newPeriod) {
        period.start = '2026-06-13T11:00:00.000000Z';
        localStorage.setItem('vbot.statistics.range', 'period');
        localStorage.setItem('vbot.statistics.period', period.start);
      }
      period.unavailable = false;
      buttonNamed('common.retry').click();
      await waitForCondition(
        () => !document.body.textContent.includes('period read sentinel'),
      );
      const restored = newPeriod ? 'period' : saved;
      expect(
        buttonNamed(`statistics.range.${restored}`).getAttribute(
          'aria-pressed',
        ),
      ).toBe('true');
      expect(Boolean(overviewCalls().at(-1).period)).toBe(
        restored === 'period',
      );

      // A later failure must hide the old start too. A manual selection wins
      // when the same start becomes readable again.
      period.unavailable = true;
      props.refreshToken += 1;
      await waitForCondition(() =>
        document.body.textContent.includes('period read sentinel'),
      );
      expect(buttonNamed('statistics.range.period')).toBeUndefined();
      expect(overviewCalls().at(-1)).not.toHaveProperty('period');
      buttonNamed('statistics.range.24h').click();
      period.unavailable = false;
      buttonNamed('common.retry').click();
      await waitForCondition(() => buttonNamed('statistics.range.period'));
      expect(
        buttonNamed('statistics.range.24h').getAttribute('aria-pressed'),
      ).toBe('true');
      expect(overviewCalls().at(-1)).toHaveProperty('since');
    },
  );

  it.each(['empty', 'error', 'loading'])(
    'rechecks Extensions once on retry with a cached period report (%s)',
    async (cached) => {
      const periodChecks = () =>
        reportCalls().filter(
          (p) => p.period && p.sections.includes('extensions'),
        );
      const updated = deferred();
      let retried = false;
      const period = mockPeriodRead((params) => {
        if (!params.period || !params.sections.includes('extensions'))
          return makeReport(params.sections);
        if (retried || (period.unavailable && cached === 'loading'))
          return updated.promise;
        if (cached === 'error')
          return Promise.reject(new Error('Extensions unavailable'));
        return makeReport(['extensions'], { extensions: { extensions: [] } });
      });
      suite.mountedComponent = mount(StatisticsView, { target: document.body });
      await waitForCondition(() => periodChecks().length === 1);
      expect(buttonNamed('statistics.subview.extensions')).toBeUndefined();

      period.unavailable = true;
      buttonNamed('common.refresh').click();
      await waitForCondition(() =>
        buttonNamed('statistics.subview.extensions'),
      );
      expect(periodChecks()).toHaveLength(2);
      expect(
        buttonNamed('statistics.range.all').getAttribute('aria-pressed'),
      ).toBe('true');

      period.unavailable = false;
      retried = true;
      buttonNamed('common.retry').click();
      await waitForCondition(
        () =>
          buttonNamed('statistics.range.period') &&
          panel().getAttribute('aria-busy') === 'false',
      );
      if (cached === 'empty')
        expect(buttonNamed('statistics.subview.extensions')).toBeUndefined();
      updated.resolve(makeReport(['extensions']));
      await waitForCondition(() =>
        buttonNamed('statistics.subview.extensions'),
      );
      expect(periodChecks()).toHaveLength(cached === 'loading' ? 2 : 3);
    },
  );

  it('keeps the shown numbers under an error banner and retries on request', async () => {
    let fail = true;
    rpcMock.mockImplementation(
      routedRpc(undefined, (params) =>
        fail && ['overview', 'activity'].includes(params.sections[0])
          ? Promise.reject(
              new Error(`${params.sections[0]}-report-error-sentinel`),
            )
          : makeReport(params.sections),
      ),
    );
    suite.mountedComponent = mount(StatisticsView, { target: document.body });

    // A first answer that fails: the error, no placeholder.
    await waitForCondition(() => panel().querySelector('.banner--error'));
    expect(panel().textContent).toContain('report-error-sentinel');
    expect(panel().querySelector('.stats-skeleton')).toBeNull();

    fail = false;
    buttonNamed('common.retry').click();
    await waitForOverview();
    expect(panel().querySelector('.banner--error')).toBeNull();

    // A failed refresh keeps the last numbers below the banner.
    fail = true;
    buttonNamed('common.refresh').click();
    await waitForCondition(() => panel().querySelector('.banner--error'));
    expect(document.body.textContent).toContain(
      'activity-report-error-sentinel',
    );
    expect(document.querySelector('.stats-activity')).toBeTruthy();
    expect(tileText('statistics.overview.cost').value).toBe('$12.50');

    fail = false;
    buttonNamed('common.retry').click();
    await waitForCondition(() => !panel().querySelector('.banner--error'));
    expect(overviewCalls()).toHaveLength(4);
  });

  it('switches the Costs & tokens breakdown and opens it from the Overview', async () => {
    rpcMock.mockImplementation(routedRpc());
    const navigation = createStandaloneNavigation(['overview']);
    suite.mountedComponent = mount(StatisticsView, {
      target: document.body,
      props: { navigation },
    });
    await waitForOverview();

    buttonNamed('statistics.overview.allModels').click();
    await waitForCondition(() =>
      document.querySelector('#statistics-usage-breakdown'),
    );
    const breakdown = () =>
      document.querySelector('#statistics-usage-breakdown');
    expect(navigation.place).toEqual(['usage']);
    expect(
      document
        .querySelector('#statistics-usage-dimension-tab-model')
        .getAttribute('aria-selected'),
    ).toBe('true');
    expect(breakdown().textContent).toContain('model-breakdown-sentinel');
    // Sorting uses effective throughput even when both Models report decode rates.
    const header = () => breakdown().querySelector('thead').textContent;
    expect(header()).toContain(t('statistics.col.speed'));
    expect(header()).toContain(t('statistics.col.firstToken'));
    expect(breakdown().textContent).toContain('≈40 tok/s');
    expect(breakdown().textContent).toContain('80 tok/s');
    expect(breakdown().textContent).toContain(
      t('statistics.usage.speedStreaming'),
    );
    expect(breakdown().textContent).toContain(
      t('statistics.usage.speedProvider'),
    );
    expect(breakdown().textContent).toContain('500 ms');
    expect(breakdown().textContent).toContain('p95 1.8 s');
    const sortSpeed = [...breakdown().querySelectorAll('thead button')].find(
      (button) => button.textContent.trim() === t('statistics.col.speed'),
    );
    sortSpeed.click();
    flushSync();
    expect(breakdown().querySelector('tbody tr').textContent).toContain(
      'model-breakdown-sentinel',
    );
    sortSpeed.click();
    flushSync();
    expect(breakdown().querySelector('tbody tr').textContent).toContain(
      '≈40 tok/s',
    );

    // Calls made outside any Session are their own Agent row; an Agent mixes
    // Models, so it has no speed.
    document.querySelector('#statistics-usage-dimension-tab-agent').click();
    flushSync();
    expect(breakdown().textContent).toContain(
      t('statistics.cost.withoutSession'),
    );
    expect(header()).not.toContain(t('statistics.col.speed'));

    document.querySelector('#statistics-usage-dimension-tab-project').click();
    flushSync();
    expect(breakdown().textContent).not.toContain('model-breakdown-sentinel');
    expect(breakdown().textContent).toContain(
      t('statistics.usage.identityUsage'),
    );
    expect(breakdown().textContent).toContain('docs');
    // One request served every dimension.
    expect(
      reportCalls().filter((params) => params.sections.includes('usage')),
    ).toHaveLength(1);
  });

  it('shows empty periods and unknown costs beside Runs in the sparse Usage trend', async () => {
    rpcMock.mockImplementation(
      routedRpc(undefined, (params) => {
        const report = makeReport(params.sections);
        if (report.usage) {
          report.usage.series = report.usage.series.map((row, index) => ({
            ...row,
            date: index === 0 ? '2026-06-12' : '2026-06-14',
            cost_usd: null,
            reported_cost_usd: null,
            estimated_cost_usd: null,
          }));
          report.usage.series_range = {
            first: '2026-06-11',
            count: 5,
            empty: {
              calls: 0,
              cost_usd: 0,
              reported_cost_usd: null,
              estimated_cost_usd: null,
              runs: 0,
            },
          };
        }
        return report;
      }),
    );
    const navigation = createStandaloneNavigation(['usage']);
    suite.mountedComponent = mount(StatisticsView, {
      target: document.body,
      props: { navigation },
    });
    await waitForCondition(() => panel()?.querySelector('.stats-trend table'));

    const table = panel().querySelector('.stats-trend table');
    const headers = [...table.querySelectorAll('th')].map((cell) =>
      cell.textContent.trim(),
    );
    expect(headers.at(-1)).toBe(t('statistics.chart.metric.runs'));
    expect(table.closest('details').open).toBe(true);
    const values = () =>
      [...table.querySelectorAll('tbody tr')].map((row) =>
        [...row.cells].slice(-2).map((cell) => cell.textContent.trim()),
      );
    const unknown = t('statistics.cost.unknown');
    expect(values()).toEqual([
      ['$0.00', '0'],
      [unknown, '4'],
      ['$0.00', '0'],
      [unknown, '6'],
      ['$0.00', '0'],
    ]);
    buttonNamed('statistics.granularity.week').click();
    flushSync();
    expect(values()).toEqual([
      ['$0.00', '0'],
      [unknown, '10'],
    ]);
  });

  it('keeps distinct report rows that share a Session address or timestamp', async () => {
    rpcMock.mockImplementation(
      routedRpc(undefined, (params) => {
        const report = makeReport(params.sections);
        if (report.usage) {
          const { top_sessions, top_runs, recent_calls } = report.usage;
          top_sessions.push({
            ...top_sessions[0],
            session_title: 'Replacement Session',
          });
          recent_calls.push({ ...recent_calls[0], input_tokens: 57 });
          top_runs[0].agent_id = 'extension:swarm';
          top_runs.push({
            ...top_runs[0],
            session_title: 'Second participant run',
            models: [...top_runs[0].models, 'lab/secondary'],
          });
        }
        if (report.extensions) {
          const { participants } = report.extensions.extensions[0].groups[0];
          participants.push({
            ...participants[0],
            participant_id: 'p2',
            name: 'Second participant',
          });
        }
        if (report.diagnostics) {
          const checkpoints = report.diagnostics.compactions.recent;
          checkpoints.push({ ...checkpoints[0], duration_ms: 21_000 });
        }
        return report;
      }),
    );
    suite.mountedComponent = mount(StatisticsView, {
      target: document.body,
      props: { navigation: createStandaloneNavigation(['usage']) },
    });
    await waitForCondition(() =>
      panel()?.textContent.includes('Replacement Session'),
    );
    const table = (key) =>
      panel().querySelector(`table[aria-label="${t(key)}"]`);
    expect(table('statistics.usage.topSessions').textContent).toContain(
      'Plan the release',
    );
    openRecentCalls();
    await waitForCondition(() => table('statistics.cost.recent'));
    expect(table('statistics.cost.recent').textContent).toContain('57');
    expect(table('statistics.usage.topRuns').textContent).toContain(
      'Second participant run',
    );
    const filter = panel().querySelector(
      `input[aria-label="${t('statistics.runs.filter')}"]`,
    );
    filter.value = 'LAB/SECONDARY';
    filter.dispatchEvent(new Event('input', { bubbles: true }));
    flushSync();
    const matches = table('statistics.usage.topRuns').querySelectorAll(
      'tbody tr',
    );
    expect(matches).toHaveLength(1);
    expect(matches[0].textContent).toContain('Second participant run');
    buttonNamed('statistics.subview.diagnostics').click();
    await waitForCondition(() => table('statistics.compactions.recent'));
    expect(
      table('statistics.compactions.recent').querySelectorAll('tbody tr'),
    ).toHaveLength(2);
    buttonNamed('statistics.subview.extensions').click();
    await waitForCondition(() => table('statistics.extensions.participants'));
    expect(table('statistics.extensions.participants').textContent).toContain(
      'Second participant',
    );
  });

  it('lists the insights it knows, links each to its tab and flags an uncertain cost', async () => {
    rpcMock.mockImplementation(routedRpc());
    const navigation = createStandaloneNavigation(['overview']);
    suite.mountedComponent = mount(StatisticsView, {
      target: document.body,
      props: { navigation },
    });
    await waitForOverview();

    const items = [...document.querySelectorAll('.stats-insights__item')];
    expect(items).toHaveLength(2);
    expect(items[1].textContent).toContain(
      'web_fetch was rejected in 40.0% of 10 calls.',
    );
    expect(items[0].classList).toContain('stats-insights__item--warn');
    const warning = tileText('statistics.overview.cost').tile.querySelector(
      '.stats-tile__warning',
    );
    expect(warning.getAttribute('aria-label')).toContain('25.0%');

    items[1].querySelector('button').click();
    await waitForCondition(() => panel().textContent.includes('web_fetch'));
    expect(navigation.place).toEqual(['tools']);
  });

  it('offers the Extensions tab only while the range has Extension activity', async () => {
    let recentExtensionActivity = false;
    rpcMock.mockImplementation(
      routedRpc(undefined, (params) =>
        params.sections.includes('extensions') &&
        params.since &&
        !recentExtensionActivity
          ? makeReport(['extensions'], { extensions: { extensions: [] } })
          : makeReport(params.sections),
      ),
    );
    suite.mountedComponent = mount(StatisticsView, { target: document.body });
    await waitForOverview();
    await waitForCondition(() =>
      reportCalls().some((params) => params.sections.includes('extensions')),
    );
    flushSync();
    expect(buttonNamed('statistics.subview.extensions')).toBeUndefined();

    recentExtensionActivity = true;
    buttonNamed('common.refresh').click();
    await waitForCondition(() =>
      Boolean(buttonNamed('statistics.subview.extensions')),
    );
    recentExtensionActivity = false;
    buttonNamed('common.refresh').click();
    await waitForCondition(() => !buttonNamed('statistics.subview.extensions'));

    buttonNamed('statistics.range.all').click();
    await waitForCondition(() =>
      Boolean(buttonNamed('statistics.subview.extensions')),
    );
    buttonNamed('statistics.subview.extensions').click();
    await waitForCondition(() =>
      panel().textContent.includes('Walross research'),
    );
    expect(tileText('statistics.extensions.groups').value).toBe('1');
    expect(tileText('statistics.extensions.runs').detail).toBe(
      t('statistics.extensions.unfinishedRuns', { count: '1' }),
    );
    expect(tileText('statistics.extensions.runs').value).toBe('3');
  });

  it('opens the tab a place names and corrects retired and empty places', async () => {
    rpcMock.mockImplementation(routedRpc());
    const usageCalls = () =>
      rpcMock.mock.calls.filter(([method]) => method === 'provider.usage');
    const navigation = createStandaloneNavigation(['compactions']);
    suite.mountedComponent = mount(StatisticsView, {
      target: document.body,
      props: { navigation },
    });
    await waitForCondition(() =>
      panel().textContent.includes(t('statistics.diagnostics.intro')),
    );
    expect(navigation.place).toEqual(['diagnostics']);
    expect(reportCalls()[0].sections).toEqual(['diagnostics']);
    expect(usageCalls()).toHaveLength(0);

    navigation.navigate([]);
    await waitForOverview();
    expect(navigation.place).toEqual(['overview']);
    expect(usageCalls()).toHaveLength(1);
  });

  it('shows the Logs tab without the range report and leaves it for another tab', async () => {
    rpcMock.mockImplementation(routedRpc());
    const navigation = createStandaloneNavigation(['logs', '2026-05-11.log']);
    suite.mountedComponent = mount(StatisticsView, {
      target: document.body,
      props: { navigation },
    });
    // The Logs view loads lazily, beyond a few microtasks.
    await vi.waitFor(() => {
      flushSync();
      expect(panel().querySelector('.logs-view')).toBeTruthy();
    });
    expect(document.querySelector('.stats-toolbar')).toBeNull();
    expect(overviewCalls()).toEqual([]);
    // The Logs view owns the place below its tab.
    expect(navigation.place.slice(0, 1)).toEqual(['logs']);

    navigation.navigate(['overview']);
    await waitForOverview();
    expect(panel().querySelector('.logs-view')).toBeNull();
    expect(navigation.place).toEqual(['overview']);
  });
});
