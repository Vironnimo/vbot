// @vitest-environment jsdom

import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { flushSync, mount, unmount } from 'svelte';

import { init, t } from '../../../lib/i18n.js';
import { rpcBackedApiMock } from '../../__tests__/apiMock.support.js';

const rpcMock = vi.fn();

vi.mock('svelte', async () => {
  return import('../../../../node_modules/svelte/src/index-client.js');
});

vi.mock('$lib/api.js', () => rpcBackedApiMock(rpcMock));

const { default: LimitHistory } = await import('../LimitHistory.svelte');

function historyReport() {
  const snapshot = (usedPercent) => ({
    connection: 'openai:subscription',
    account: 'default',
    display_name: 'OpenAI',
    plan: 'Plus',
    credits: null,
    windows: [
      {
        label: '5h',
        used_percent: usedPercent,
        reset_at: '2026-07-25T15:00:00+00:00',
        window_seconds: 18000,
      },
    ],
    error: null,
  });
  return {
    generated_at: '2026-07-25T12:00:00+00:00',
    samples: [
      {
        sampled_at: '2026-07-25T10:00:00+00:00',
        providers: [snapshot(10)],
      },
      {
        sampled_at: '2026-07-25T11:00:00+00:00',
        providers: [snapshot(30)],
      },
    ],
  };
}

function runActivityReport(runs = []) {
  return {
    generated_at: '2026-07-25T12:00:00+00:00',
    window: {
      since: '2026-07-25T10:00:00+00:00',
      until: '2026-07-25T11:00:00+00:00',
    },
    total_runs: runs.length,
    truncated: false,
    runs,
  };
}

function routeHistory(runs) {
  return (method) => {
    if (method === 'provider.usage_history.clear') {
      return Promise.resolve({ deleted_samples: 2 });
    }
    return Promise.resolve(
      method === 'provider.usage_history'
        ? historyReport()
        : runActivityReport(runs),
    );
  };
}

function clearCalls() {
  return rpcMock.mock.calls.filter(
    ([method]) => method === 'provider.usage_history.clear',
  ).length;
}

function buttonsLabelled(label) {
  return [...document.querySelectorAll('button')].filter(
    (button) => button.textContent.trim() === label,
  );
}

async function waitForCondition(predicate, attempts = 50) {
  for (let attempt = 0; attempt < attempts; attempt += 1) {
    flushSync();
    if (predicate()) {
      return;
    }
    await Promise.resolve();
  }
  throw new Error('condition not met');
}

describe('LimitHistory', () => {
  let mountedComponent;

  beforeEach(() => {
    document.body.innerHTML = '';
    init('en');
    mountedComponent = null;
    rpcMock.mockReset();
  });

  afterEach(async () => {
    if (mountedComponent) {
      await unmount(mountedComponent);
    }
    document.body.innerHTML = '';
    vi.useRealTimers();
  });

  it('renders the hourly trace and the vBot Runs overlapping its interval', async () => {
    vi.useFakeTimers();
    rpcMock.mockImplementation(
      routeHistory([
        {
          agent_id: 'main',
          session_id: 's1',
          session_title: 'Investigate limits',
          run_id: 'r1',
          status: 'completed',
          started_at: '2026-07-25T10:15:00+00:00',
          completed_at: '2026-07-25T10:16:00+00:00',
          duration_ms: 60000,
          models: ['openai/gpt-5'],
          tool_calls: 2,
          measured_input_tokens: 100,
          measured_output_tokens: 20,
          estimated_input_tokens: 5,
          estimated_output_tokens: 2,
        },
        ...['running', 'cancelled', 'future-status'].map((status) => ({
          agent_id: 'main',
          session_id: `s-${status}`,
          run_id: `run-${status}`,
          status,
          started_at: '2026-07-25T10:20:00+00:00',
          duration_ms: status === 'running' ? null : 1000,
          models: [],
          tool_calls: 0,
        })),
      ]),
    );

    mountedComponent = mount(LimitHistory, { target: document.body });
    await waitForCondition(() => document.querySelector('.limit-run__tokens'));

    expect(document.body.textContent).toContain('+20 pp');
    expect(document.querySelectorAll('.limit-trace__line')).toHaveLength(1);
    expect(rpcMock).toHaveBeenCalledWith('statistics.run_activity', {
      since: '2026-07-25T10:00:00+00:00',
      until: '2026-07-25T11:00:00+00:00',
    });
    expect(document.querySelector('.limit-run__tokens').textContent).toContain(
      '127',
    );
    const badges = document.querySelectorAll('.limit-run__head .badge');
    expect([...badges].map((badge) => badge.textContent.trim())).toEqual([
      t('statistics.status.completed'),
      t('statistics.status.running'),
      t('statistics.status.cancelled'),
      'future-status',
    ]);
    expect(badges[0].classList).toContain('badge--success');
    expect(badges[1].classList).toContain('badge--info');
    expect(badges[2].classList).toContain('badge--warn');
    expect(badges[3].classList).toContain('badge--neutral');

    // Every snapshot is a focusable slot; the trace keeps one Tab stop, on
    // the latest snapshot, and arrow keys move it between snapshots.
    const slots = () => [...document.querySelectorAll('.limit-trace__slot')];
    expect(slots()).toHaveLength(2);
    expect(slots().map((slot) => slot.tabIndex)).toEqual([-1, 0]);
    expect(slots()[1].getAttribute('aria-label')).toMatch(/: 30% used$/);
    slots()[1].focus();
    slots()[1].dispatchEvent(
      new KeyboardEvent('keydown', { key: 'Home', bubbles: true }),
    );
    flushSync();
    expect(document.activeElement).toBe(slots()[0]);
    expect(slots().map((slot) => slot.tabIndex)).toEqual([0, -1]);

    const history = historyReport();
    history.samples.push({
      ...history.samples[1],
      sampled_at: '2026-07-25T12:00:00Z',
    });
    rpcMock.mockImplementation(async (method) =>
      method === 'provider.usage_history'
        ? { ...history }
        : runActivityReport(),
    );
    await vi.advanceTimersByTimeAsync(60_000);
    slots()[0].dispatchEvent(
      new KeyboardEvent('keydown', { key: 'ArrowRight', bubbles: true }),
    );
    flushSync();
    const focused = document.activeElement;
    const label = focused.getAttribute('aria-label');
    history.samples = history.samples.slice(1);
    await vi.advanceTimersByTimeAsync(60_000);
    expect(document.activeElement).toBe(focused);
    expect(focused.getAttribute('aria-label')).toBe(label);
    expect(slots().map((slot) => slot.tabIndex)).toEqual([0, -1]);
    history.samples = history.samples.slice(1);
    await vi.advanceTimersByTimeAsync(60_000);
    expect(document.activeElement).toBe(slots()[0]);
    expect(slots()[0].tabIndex).toBe(0);
  });

  it('exposes unavailable measurements even if no window was recorded', async () => {
    const history = historyReport();
    history.samples.forEach(({ providers }, index) => {
      providers[0].windows = [];
      providers[0].account = `account-${index}`;
      providers[0].error = `failure-${index}`;
    });
    rpcMock.mockResolvedValue(history);
    mountedComponent = mount(LimitHistory, { target: document.body });
    await waitForCondition(() =>
      document.querySelector('.limit-history__summary button'),
    );
    document.querySelector('.limit-history__summary button').click();
    flushSync();
    const rows = document.querySelectorAll('.limit-history__failures li');
    expect(rows).toHaveLength(2);
    expect(rows[0].querySelector('time').dateTime).toBe(
      history.samples[1].sampled_at,
    );
    expect(rows[0].textContent).toContain('openai:subscription');
    expect(rows[0].textContent).toContain('account-1');
    expect(rows[0].textContent).toContain('failure-1');
    expect(rpcMock).toHaveBeenCalledTimes(1);
  });

  it('lists ten overlapping Runs until all are asked for', async () => {
    vi.useFakeTimers();
    const initial = Array.from({ length: 12 }, (_, index) => ({
      agent_id: 'main',
      session_id: `s${index}`,
      session_title: `Run ${index}`,
      run_id: 'same-run-id-across-sessions',
      status: index === 0 ? 'running' : 'completed',
      started_at: '2026-07-25T10:15:00+00:00',
      duration_ms: index === 0 ? null : 1000,
      models: [],
      tool_calls: 0,
    }));
    rpcMock.mockImplementation(routeHistory(initial));

    mountedComponent = mount(LimitHistory, { target: document.body });
    await waitForCondition(() => document.querySelector('.limit-runs'));
    const runs = () => document.querySelectorAll('.limit-runs > li');
    expect(runs()).toHaveLength(10);

    const toggle = document.querySelector('.limit-runs__toggle');
    expect(toggle.textContent.trim()).toBe(
      t('statistics.limits.showAllRuns', { count: '12' }),
    );
    toggle.click();
    flushSync();
    expect(runs()).toHaveLength(12);
    expect(toggle.getAttribute('aria-expanded')).toBe('true');
    expect(runs()[0].querySelector('.badge').textContent.trim()).toBe(
      t('statistics.status.running'),
    );
    rpcMock.mockImplementation(
      routeHistory([
        {
          ...initial[0],
          status: 'completed',
          duration_ms: 1000,
          tool_calls: 4,
          measured_input_tokens: 50,
        },
        ...initial.slice(1),
      ]),
    );
    await vi.advanceTimersByTimeAsync(60_000);
    flushSync();
    expect(
      rpcMock.mock.calls.filter(
        ([method]) => method === 'provider.usage_history',
      ),
    ).toHaveLength(2);
    expect(
      rpcMock.mock.calls.filter(
        ([method]) => method === 'statistics.run_activity',
      ),
    ).toHaveLength(2);
    expect(runs()).toHaveLength(12);
    expect(runs()[0].querySelector('.badge').textContent.trim()).toBe(
      t('statistics.status.completed'),
    );
    expect(runs()[0].querySelector('.limit-run__meta').textContent).toContain(
      t('statistics.limits.toolCalls', { count: '4' }),
    );
    expect(runs()[0].querySelector('.limit-run__tokens').textContent).toContain(
      '50',
    );

    rpcMock.mockResolvedValueOnce(historyReport()).mockResolvedValueOnce({
      ...runActivityReport(initial),
      truncated: true,
      total_runs: 237,
    });
    await vi.advanceTimersByTimeAsync(60_000);
    toggle.click();
    flushSync();
    expect(
      document.querySelector('.limit-activity__summary dd').textContent.trim(),
    ).toBe('237');
    expect(toggle.textContent.trim()).toBe(
      t('statistics.limits.showLoadedRuns', { count: '12' }),
    );
    expect(document.querySelector('.limit-activity').textContent).toContain(
      t('statistics.limits.activityTruncated', { count: '12', total: '237' }),
    );
  });

  it('keeps a selected interval identifiable when refreshed changes outrank it', async () => {
    vi.useFakeTimers();
    rpcMock.mockImplementation(routeHistory([]));
    mountedComponent = mount(LimitHistory, { target: document.body });
    const selected = () =>
      document.querySelector('.limit-intervals__list [aria-pressed="true"]');
    await waitForCondition(selected);
    selected().click();
    flushSync();
    const history = historyReport();
    history.samples.forEach(({ providers }, index) => {
      for (let n = 0; n < 12; n++) {
        providers.push({
          ...providers[0],
          account: `other-${n}`,
          windows: [{ ...providers[0].windows[0], used_percent: index * 50 }],
        });
      }
    });
    rpcMock.mockImplementation((method) =>
      Promise.resolve(
        method === 'provider.usage_history' ? history : runActivityReport(),
      ),
    );
    await vi.advanceTimersByTimeAsync(60_000);
    flushSync();
    const buttons = document.querySelectorAll('.limit-intervals__list button');
    expect(buttons).toHaveLength(13);
    expect(selected()).toBe(buttons[12]);
    expect(selected().textContent).toContain('default');
    expect(document.querySelector('.limit-activity').textContent).toContain(
      'default',
    );
    buttons[0].click();
    flushSync();
    expect(
      document.querySelectorAll('.limit-intervals__list button'),
    ).toHaveLength(12);
    expect(selected()).toBe(buttons[0]);
  });

  it('retries activity alone and ignores late replies after selecting another interval', async () => {
    vi.useFakeTimers();
    const report = historyReport();
    report.samples.push({
      ...report.samples[1],
      sampled_at: report.generated_at,
    });
    const late = Promise.withResolvers();
    rpcMock
      .mockImplementation(routeHistory([]))
      .mockResolvedValueOnce(report)
      .mockRejectedValueOnce(new Error('activity-failure-sentinel'));
    mountedComponent = mount(LimitHistory, { target: document.body });
    await waitForCondition(() =>
      document.body.textContent.includes('activity-failure-sentinel'),
    );
    buttonsLabelled(t('common.retry'))[0].click();
    await waitForCondition(() =>
      document.querySelector('.limit-activity .empty-state'),
    );
    expect(rpcMock.mock.calls.map(([method]) => method)).toEqual([
      'provider.usage_history',
      'statistics.run_activity',
      'statistics.run_activity',
    ]);
    const choices = document.querySelectorAll('.limit-intervals__list button');
    rpcMock.mockReturnValueOnce(late.promise);
    choices[0].click();
    flushSync();
    choices[1].click();
    await waitForCondition(() =>
      document.querySelector('.limit-activity .empty-state'),
    );
    expect(
      rpcMock.mock.calls.slice(-2).map(([, params]) => params.until),
    ).toEqual([report.samples[1].sampled_at, report.generated_at]);
    late.reject(new Error('late-error-sentinel'));
    await vi.advanceTimersByTimeAsync(0);
    expect(document.querySelector('.limit-activity .empty-state')).toBeTruthy();
    expect(document.body.textContent).not.toContain('late-error-sentinel');
  });

  it('lets slow history and activity reads settle across refreshes of the same window', async () => {
    vi.useFakeTimers();
    const history = Promise.withResolvers();
    const activity = Promise.withResolvers();
    const nextActivity = Promise.withResolvers();
    const readActivity = vi
      .fn()
      .mockReturnValueOnce(activity.promise)
      .mockReturnValueOnce(nextActivity.promise);
    rpcMock
      .mockReturnValueOnce(history.promise)
      .mockImplementation((method) =>
        method === 'provider.usage_history'
          ? Promise.resolve(historyReport())
          : readActivity(),
      );
    mountedComponent = mount(LimitHistory, { target: document.body });
    flushSync();
    await vi.advanceTimersByTimeAsync(121_000);
    expect(rpcMock).toHaveBeenCalledTimes(1);
    history.resolve(historyReport());
    await waitForCondition(() => document.querySelector('.limit-trace'));
    await vi.advanceTimersByTimeAsync(120_000);
    expect(readActivity).toHaveBeenCalledTimes(1);
    activity.resolve(runActivityReport());
    await waitForCondition(() =>
      document.querySelector('.limit-activity .empty-state'),
    );
    expect(readActivity).toHaveBeenCalledTimes(2);
    await vi.advanceTimersByTimeAsync(60_000);
    nextActivity.reject(new Error('slow-activity-sentinel'));
    await waitForCondition(() =>
      document.body.textContent.includes('slow-activity-sentinel'),
    );
    expect(readActivity).toHaveBeenCalledTimes(2);
    expect(buttonsLabelled(t('common.retry'))).toHaveLength(1);
  });

  it('does not start activity reads for history arriving while hidden', async () => {
    vi.useFakeTimers();
    const pending = Promise.withResolvers();
    const visibility = vi.spyOn(document, 'visibilityState', 'get');
    try {
      rpcMock
        .mockImplementation(routeHistory([]))
        .mockReturnValueOnce(pending.promise);
      mountedComponent = mount(LimitHistory, { target: document.body });
      flushSync();
      visibility.mockReturnValue('hidden');
      document.dispatchEvent(new Event('visibilitychange'));
      flushSync();
      pending.resolve(historyReport());
      await vi.advanceTimersByTimeAsync(60_000);
      expect(rpcMock).toHaveBeenCalledTimes(1);
      visibility.mockReturnValue('visible');
      document.dispatchEvent(new Event('visibilitychange'));
      await waitForCondition(() =>
        document.querySelector('.limit-activity .empty-state'),
      );
      expect(rpcMock).toHaveBeenCalledTimes(3);
    } finally {
      visibility.mockRestore();
    }
  });

  it('keeps deletion failures across refreshes and retries only on confirmation', async () => {
    vi.useFakeTimers();
    rpcMock.mockImplementation(routeHistory([]));

    mountedComponent = mount(LimitHistory, { target: document.body });
    await waitForCondition(() =>
      document.querySelector('.limit-activity .empty-state'),
    );

    buttonsLabelled(t('statistics.limits.deleteHistory'))[0].click();
    flushSync();
    expect(document.querySelector('[role="dialog"]')).toBeTruthy();
    expect(clearCalls()).toBe(0);

    const confirm = buttonsLabelled(
      t('statistics.limits.deleteHistoryConfirm'),
    ).at(-1);
    const deletion = Promise.withResolvers();
    const refresh = Promise.withResolvers();
    rpcMock
      .mockReturnValueOnce(deletion.promise)
      .mockReturnValueOnce(refresh.promise);
    confirm.click();
    flushSync();
    expect(confirm.disabled).toBe(true);
    expect(buttonsLabelled(t('common.cancel'))[0].disabled).toBe(true);
    await vi.advanceTimersByTimeAsync(60_000);
    deletion.reject(new Error('delete-failure-sentinel'));
    const error = () =>
      document.querySelector('[role="dialog"] [role="alert"]');
    await waitForCondition(error);
    expect(error().textContent).toContain('delete-failure-sentinel');
    expect(buttonsLabelled(t('common.retry'))).toHaveLength(0);

    refresh.reject(new Error('read-failure-sentinel'));
    await waitForCondition(() =>
      document.body.textContent.includes('read-failure-sentinel'),
    );
    await vi.advanceTimersByTimeAsync(60_000);
    flushSync();
    expect(document.body.textContent).not.toContain('read-failure-sentinel');
    expect(error().textContent).toContain('delete-failure-sentinel');
    expect(clearCalls()).toBe(1);

    confirm.click();
    await waitForCondition(() =>
      document.querySelector('.limit-history > .empty-state'),
    );
    expect(clearCalls()).toBe(2);
    expect(document.querySelector('[role="dialog"]')).toBeNull();
    expect(document.querySelectorAll('.limit-trace')).toHaveLength(0);
    expect(document.querySelector('.limit-history__delete').disabled).toBe(
      true,
    );
  });

  it('dismisses a failed deletion on cancel and keeps the history', async () => {
    rpcMock.mockImplementation(routeHistory([]));
    mountedComponent = mount(LimitHistory, { target: document.body });
    await waitForCondition(() =>
      document.querySelector('.limit-activity .empty-state'),
    );
    const open = buttonsLabelled(t('statistics.limits.deleteHistory'))[0];
    open.click();
    flushSync();
    rpcMock.mockRejectedValueOnce(new Error('delete-failure-sentinel'));
    buttonsLabelled(t('statistics.limits.deleteHistoryConfirm')).at(-1).click();
    await waitForCondition(() =>
      document.querySelector('[role="dialog"] [role="alert"]'),
    );
    buttonsLabelled(t('common.cancel'))[0].click();
    flushSync();
    expect(document.querySelector('[role="dialog"]')).toBeNull();
    expect(document.querySelector('.limit-trace')).toBeTruthy();
    open.click();
    flushSync();
    expect(document.querySelector('[role="dialog"] [role="alert"]')).toBeNull();
    expect(clearCalls()).toBe(1);
  });

  it('allows global deletion with an empty filter but not a known empty history', async () => {
    rpcMock.mockResolvedValue({
      generated_at: '2026-07-25T12:00:00+00:00',
      samples: [],
    });

    mountedComponent = mount(LimitHistory, { target: document.body });
    await waitForCondition(() =>
      document.querySelector('.limit-history > .empty-state'),
    );

    expect(document.querySelectorAll('.limit-trace')).toHaveLength(0);
    const remove = document.querySelector('.limit-history__delete');
    expect(remove.disabled).toBe(false);
    remove.click();
    flushSync();
    expect(document.querySelector('[role="dialog"]')).toBeTruthy();
    expect(clearCalls()).toBe(0);
    buttonsLabelled(t('common.cancel'))[0].click();
    flushSync();
    buttonsLabelled(t('statistics.limits.rangeAll'))[0].click();
    await waitForCondition(() =>
      document.querySelector('.limit-history > .empty-state'),
    );
    expect(document.querySelector('.limit-history__delete').disabled).toBe(
      true,
    );
  });

  it('drops other ranges while loading and after failure, even if an older request settles last', async () => {
    const older = Promise.withResolvers();
    const latest = Promise.withResolvers();
    rpcMock.mockImplementation(routeHistory([]));
    mountedComponent = mount(LimitHistory, { target: document.body });
    await waitForCondition(() =>
      document.querySelector('.limit-activity__summary'),
    );
    rpcMock
      .mockImplementationOnce(() => older.promise)
      .mockImplementationOnce(() => latest.promise);
    buttonsLabelled(t('statistics.limits.rangeAll'))[0].click();
    flushSync();
    buttonsLabelled(t('statistics.limits.range24h'))[0].click();
    flushSync();
    expect(document.querySelector('.limit-history__summary')).toBeNull();
    expect(document.querySelector('.limit-activity')).toBeNull();
    latest.reject(new Error('history-failure-sentinel'));
    await waitForCondition(() =>
      document.body.textContent.includes('history-failure-sentinel'),
    );
    older.resolve(historyReport());
    await older.promise;
    flushSync();
    expect(document.querySelector('.limit-trace')).toBeNull();
    expect(document.querySelector('.limit-history > .empty-state')).toBeNull();
    buttonsLabelled(t('common.retry'))[0].click();
    await waitForCondition(() => document.querySelector('.limit-trace'));
  });
});
