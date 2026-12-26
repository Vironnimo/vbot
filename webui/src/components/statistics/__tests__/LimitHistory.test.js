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
  });

  it('lists ten overlapping Runs until all are asked for', async () => {
    vi.useFakeTimers();
    rpcMock.mockImplementation(
      routeHistory(
        Array.from({ length: 12 }, (_, index) => ({
          agent_id: 'main',
          session_id: `s${index}`,
          session_title: `Run ${index}`,
          run_id: 'same-run-id-across-sessions',
          status: 'completed',
          started_at: '2026-07-25T10:15:00+00:00',
          duration_ms: 1000,
          models: [],
          tool_calls: 0,
        })),
      ),
    );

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
    ).toHaveLength(1);
    expect(runs()).toHaveLength(12);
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

  it('shows a baseline empty state before the first snapshot exists', async () => {
    rpcMock.mockResolvedValue({
      generated_at: '2026-07-25T12:00:00+00:00',
      samples: [],
    });

    mountedComponent = mount(LimitHistory, { target: document.body });
    await waitForCondition(() =>
      document.querySelector('.limit-history > .empty-state'),
    );

    expect(document.querySelectorAll('.limit-trace')).toHaveLength(0);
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
