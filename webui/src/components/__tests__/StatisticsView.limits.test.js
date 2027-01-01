// @vitest-environment jsdom
import { describe, expect, it, vi } from 'vitest';
import { t } from '../../lib/i18n.js';
import {
  flushSync,
  mount,
  unmount,
  rpcMock,
  StatisticsView,
  makeReport,
  makeUsageReport,
  routedRpc,
  openLimitsTab,
  waitForCondition,
  waitForOverview,
  buttonNamed,
  setupStatisticsViewSuite,
} from './StatisticsView.support.js';

describe('StatisticsView', () => {
  const suite = setupStatisticsViewSuite();

  it('shows live usage as a strip on the Overview and in full on Limits', async () => {
    const usage = makeUsageReport();
    const [openai] = usage.providers;
    openai.credits = { enabled: true, balance: 0.25, unit: null };
    const weekly = openai.windows[1];
    openai.windows[1] = { ...weekly, label: '168h' };
    usage.providers.push(
      {
        connection: 'claude-agent:subscription',
        account: 'default',
        display_name: 'Claude Agent',
        windows: [
          { ...weekly, label: 'Week (Opus)', used_percent: 95 },
          { ...weekly, used_percent: 0 },
        ],
      },
      {
        connection: 'openrouter:api-key',
        account: 'default',
        display_name: 'OpenRouter',
        credits: { enabled: true, balance: 3.52, unit: 'USD' },
        windows: [],
      },
      {
        connection: 'github-copilot:oauth',
        account: 'work',
        display_name: 'Copilot Work',
        warning: 'Partial reading',
        windows: [{ label: 'Chat', unlimited: true, used_percent: null }],
      },
    );
    rpcMock.mockImplementation(routedRpc(usage));

    suite.mountedComponent = mount(StatisticsView, { target: document.body });
    await waitForOverview();

    // The Overview strip shows each window's use and reset; a Provider
    // without usage is left to the Limits sub-view.
    await waitForCondition(() => document.querySelector('.stats-limits-strip'));
    const strip = document.querySelector('.stats-limits-strip');
    expect(strip.textContent).toContain('OpenAI');
    expect(strip.textContent).toContain('Plus');
    expect(strip.textContent).toContain('0.25 credits');
    const table = strip.querySelector('table');
    expect(
      [...table.tHead.rows[0].cells].map((cell) => cell.textContent.trim()),
    ).toEqual([
      t('statistics.dimension.provider'),
      t('statistics.overview.limitsFiveHours'),
      t('statistics.granularity.week'),
      'Chat',
      'Week (Opus)',
    ]);
    const [openaiRow, claudeRow, copilotRow] = table.tBodies[0].rows;
    const percentIn = (row, index) =>
      row.cells[index]
        .querySelector('[role="meter"]')
        ?.getAttribute('aria-valuenow');
    expect([1, 2, 3].map((i) => percentIn(openaiRow, i))).toEqual([
      '43',
      '88',
      undefined,
    ]);
    expect([1, 2, 4].map((i) => percentIn(claudeRow, i))).toEqual([
      undefined,
      '0',
      '95',
    ]);
    expect(copilotRow.cells[3].textContent).toContain(
      t('statistics.limits.unlimited'),
    );
    expect(percentIn(copilotRow, 3)).toBeUndefined();
    expect(copilotRow.textContent).toContain('Partial reading');
    expect(openaiRow.cells[2].querySelector('.fill--warn')).not.toBeNull();
    expect(openaiRow.cells[2].textContent).toMatch(/Resets in /);
    const balance = strip.querySelector('.balances li');
    expect(balance.textContent).toContain('OpenRouter');
    expect(balance.textContent).toContain('$3.52');
    expect(balance.querySelector('[role="meter"]')).toBeNull();
    expect(strip.textContent).not.toContain('GitHub Copilot');

    buttonNamed('statistics.overview.limitsAll').click();
    await waitForCondition(() => document.querySelector('.stats-limit-card'));
    expect(document.querySelector('.stats-limits-strip')).toBeNull();

    expect(document.body.textContent).toContain('Plus');
    expect(document.body.textContent).toContain('0.25 credits');
    expect(document.body.textContent).toContain('5h');
    expect(document.querySelector('.stats-limit-window__reset')).toBeTruthy();
    const unlimited = [
      ...document.querySelectorAll('.stats-limit-window'),
    ].find((row) => row.textContent.includes(t('statistics.limits.unlimited')));
    expect(unlimited.querySelector('.stats-limit-window__track')).toBeNull();
    expect(unlimited.querySelector('.stats-limit-window__used')).toBeNull();
    expect(unlimited.closest('.stats-limit-card').textContent).toContain(
      'Partial reading',
    );
    // The error snapshot renders its message cleanly rather than crashing.
    expect(document.body.textContent).toContain('GitHub Copilot');
    expect(document.body.textContent).toContain('HTTP 401');
    expect(
      document.querySelectorAll('.stats-limit-card__unavailable'),
    ).toHaveLength(1);
    expect(
      [...document.querySelectorAll('.stats-view button')].some(
        (button) => button.textContent.trim() === t('common.refresh'),
      ),
    ).toBe(false);
    expect(document.querySelector('.stats-view__generated')).toBeNull();
    // The hourly history (owned by LimitHistory) loads beside the live cards.
    await waitForCondition(() =>
      document.querySelector('.limit-history > .empty-state'),
    );
    expect(rpcMock).toHaveBeenCalledWith(
      'provider.usage_history',
      expect.anything(),
    );
  });

  it('shows reset times and money amounts with their currency', async () => {
    const usage = makeUsageReport({
      providers: [
        {
          connection: 'ollama-cloud:api-key',
          account: 'default',
          display_name: 'Ollama Cloud',
          plan: null,
          credits: { enabled: true, balance: 4.5, unit: 'USD' },
          windows: [
            {
              label: 'Month',
              used_percent: 25,
              reset_at: '2099-11-01T00:00:00+00:00',
              window_seconds: null,
              used_units: 5,
              remaining_units: 15.25,
              total_units: 20,
              unit: 'USD',
              unlimited: null,
            },
          ],
          error: null,
        },
      ],
    });
    rpcMock.mockImplementation(routedRpc(usage));

    suite.mountedComponent = mount(StatisticsView, { target: document.body });
    await waitForOverview();
    openLimitsTab();
    await waitForCondition(() =>
      document.body.textContent.includes('Ollama Cloud'),
    );

    const fill = document.querySelector('.stats-limit-window__fill');
    expect(fill.getAttribute('style')).toContain('25%');
    expect(document.querySelector('.stats-limit-window__reset')).not.toBeNull();
    const units = document.querySelector('.stats-limit-window__units');
    expect(units.textContent).toContain('$15.25');
    expect(units.textContent).toContain('$20.00');
    expect(
      document.querySelector('.stats-limit-card__credits').textContent,
    ).toContain('$4.50');
  });

  it('refreshes provider usage every ten seconds only while Overview or Limits shows it', async () => {
    vi.useFakeTimers();
    rpcMock.mockImplementation(routedRpc(makeUsageReport()));
    const usageCalls = () =>
      rpcMock.mock.calls.filter(([method]) => method === 'provider.usage')
        .length;

    suite.mountedComponent = mount(StatisticsView, { target: document.body });
    await waitForOverview();
    await waitForCondition(() => usageCalls() === 1);

    await vi.advanceTimersByTimeAsync(10_000);
    expect(usageCalls()).toBe(2);

    // Opening Limits revalidates at once, then keeps the same interval.
    openLimitsTab();
    await waitForCondition(() => usageCalls() === 3);
    await vi.advanceTimersByTimeAsync(10_000);
    expect(usageCalls()).toBe(4);

    buttonNamed('statistics.subview.usage').click();
    flushSync();
    await vi.advanceTimersByTimeAsync(20_000);
    expect(usageCalls()).toBe(4);

    buttonNamed('statistics.subview.overview').click();
    await waitForOverview();
    await waitForCondition(() => usageCalls() === 5);

    buttonNamed('common.refresh').click();
    await waitForCondition(() => usageCalls() === 6);
  });

  it('ignores a live report that belongs to a previous login', async () => {
    const { clearProviderUsage } =
      await import('../../lib/providerUsage.svelte.js');
    const pending = Promise.withResolvers();
    const fresh = makeUsageReport();
    fresh.providers[0].account = 'work';
    const route = routedRpc(fresh);
    let first = true;
    rpcMock.mockImplementation((method, params) => {
      if (first && method === 'provider.usage') {
        first = false;
        return pending.promise;
      }
      return route(method, params);
    });
    suite.mountedComponent = mount(StatisticsView, { target: document.body });
    await waitForOverview();
    await waitForCondition(() => !first);
    clearProviderUsage();
    const account = () =>
      document.querySelector('.stats-limits-strip .provider-meta')?.textContent;
    await waitForCondition(() => account()?.includes('work'));
    pending.resolve(makeUsageReport());
    await pending.promise;
    flushSync();
    expect(account()).toContain('work');
  });

  it('pauses provider usage while the page is hidden and refreshes on return', async () => {
    vi.useFakeTimers();
    let visibility = 'visible';
    const visibilitySpy = vi
      .spyOn(document, 'visibilityState', 'get')
      .mockImplementation(() => visibility);
    rpcMock.mockImplementation(routedRpc(makeUsageReport()));

    suite.mountedComponent = mount(StatisticsView, { target: document.body });
    await waitForOverview();
    await waitForCondition(
      () =>
        rpcMock.mock.calls.filter(([method]) => method === 'provider.usage')
          .length === 1,
    );

    visibility = 'hidden';
    document.dispatchEvent(new Event('visibilitychange'));
    flushSync();
    await vi.advanceTimersByTimeAsync(20_000);
    expect(
      rpcMock.mock.calls.filter(([method]) => method === 'provider.usage'),
    ).toHaveLength(1);

    visibility = 'visible';
    document.dispatchEvent(new Event('visibilitychange'));
    await waitForCondition(
      () =>
        rpcMock.mock.calls.filter(([method]) => method === 'provider.usage')
          .length === 2,
    );
    visibilitySpy.mockRestore();
  });

  it('keeps a contextual Retry after a Limits RPC failure', async () => {
    let failure = new Error('limits unavailable');
    rpcMock.mockImplementation((method) => {
      if (method !== 'provider.usage') {
        return Promise.resolve(makeReport());
      }
      return failure
        ? Promise.reject(failure)
        : Promise.resolve(makeUsageReport());
    });

    suite.mountedComponent = mount(StatisticsView, { target: document.body });
    await waitForOverview();
    // The Overview strip stays out of the way; Limits explains the failure.
    await waitForCondition(() =>
      rpcMock.mock.calls.some(([method]) => method === 'provider.usage'),
    );
    expect(document.querySelector('.stats-limits-strip')).toBeNull();
    expect(document.body.textContent).not.toContain('limits unavailable');
    openLimitsTab();
    await waitForCondition(() =>
      document.body.textContent.includes('limits unavailable'),
    );
    failure = new Error(' ');
    buttonNamed('common.retry').click();
    const fallback = t('statistics.limits.loadError');
    await waitForCondition(() => document.body.textContent.includes(fallback));
    failure = null;
    buttonNamed('common.retry').click();
    await waitForCondition(() => document.body.textContent.includes('OpenAI'));

    expect(document.body.textContent).not.toContain('limits unavailable');
    expect(document.body.textContent).not.toContain(fallback);
  });

  it('shows the limits empty state when no providers are connected', async () => {
    rpcMock.mockImplementation(
      routedRpc({ generated_at: '2026-06-16T12:00:00+00:00', providers: [] }),
    );

    suite.mountedComponent = mount(StatisticsView, { target: document.body });
    await waitForOverview();

    openLimitsTab();
    await waitForCondition(() =>
      document.querySelector('.stats-panel .empty-state'),
    );

    expect(document.querySelector('.stats-panel .empty-state')).toBeTruthy();
  });

  it.each(['failed', 'pending'])(
    'opens independent Limits when the local report is %s',
    async (state) => {
      let finishReport;
      const route = routedRpc(makeUsageReport());
      rpcMock.mockImplementation((method, params) => {
        if (method === 'statistics.report') {
          return state === 'failed'
            ? Promise.reject(new Error('local report unavailable'))
            : new Promise((resolve) => {
                finishReport = resolve;
              });
        }
        return route(method, params);
      });
      suite.mountedComponent = mount(StatisticsView, { target: document.body });
      await waitForCondition(() => document.querySelector('[role="tab"]'));
      openLimitsTab();
      await waitForCondition(() => document.querySelector('.stats-limit-card'));
      expect(document.body.textContent).toContain('OpenAI');
      expect(document.body.textContent).not.toContain(
        'local report unavailable',
      );
      if (finishReport) {
        finishReport(makeReport());
        await waitForCondition(() =>
          document.querySelector('.stats-limit-card'),
        );
        expect(
          document.querySelector('[role="tab"][aria-selected="true"]')
            .textContent,
        ).toContain(t('statistics.subview.limits'));
      }
    },
  );

  it('never overlaps provider usage requests, across tab changes and after teardown', async () => {
    vi.useFakeTimers();
    const pending = [];
    const route = routedRpc(makeUsageReport());
    rpcMock.mockImplementation((method, params) =>
      method === 'provider.usage'
        ? new Promise((resolve) => pending.push(resolve))
        : route(method, params),
    );
    const usageCalls = () =>
      rpcMock.mock.calls.filter(([method]) => method === 'provider.usage')
        .length;
    suite.mountedComponent = mount(StatisticsView, { target: document.body });
    await waitForOverview();
    await waitForCondition(() => pending.length === 1);
    openLimitsTab();

    // Polling and reopening Limits wait for the pending request.
    buttonNamed('statistics.subview.overview').click();
    flushSync();
    openLimitsTab();
    await vi.advanceTimersByTimeAsync(20_000);
    expect(usageCalls()).toBe(1);

    // Once it resolves, polling resumes on its regular interval.
    pending[0](makeUsageReport());
    await waitForCondition(() => document.querySelector('.stats-limit-card'));
    await vi.advanceTimersByTimeAsync(10_000);
    expect(usageCalls()).toBe(2);

    // A request that finishes after teardown neither renders nor polls.
    await unmount(suite.mountedComponent);
    suite.mountedComponent = null;
    pending[1](makeUsageReport());
    await vi.advanceTimersByTimeAsync(30_000);
    expect(usageCalls()).toBe(2);
    expect(document.querySelector('.stats-limit-card')).toBeNull();
  });
});
