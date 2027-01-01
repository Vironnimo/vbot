// @vitest-environment jsdom

import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { flushSync, mount, unmount } from 'svelte';

import { init, t } from '../../lib/i18n.js';
import { createAutosaveCoordinator } from '../../lib/autosave.js';
import {
  createNavigator,
  createStandaloneNavigation,
} from '../../lib/navigation.svelte.js';
import { rpcBackedApiMock } from './apiMock.support.js';
import { reactiveProps } from './reactiveProps.support.svelte.js';
import { chooseSegment, segmentLabels } from './AgentsView.support.js';

const rpcMock = vi.fn();
const listCronJobsMock = vi.fn();
const createCronJobMock = vi.fn();
const updateCronJobMock = vi.fn();
const convertCronToReminderMock = vi.fn();
const deleteCronJobMock = vi.fn();
const enableCronJobMock = vi.fn();
const disableCronJobMock = vi.fn();
const retryCronDeliveryMock = vi.fn();

vi.mock('svelte', async () => {
  return import('../../../node_modules/svelte/src/index-client.js');
});

vi.mock('$lib/api.js', () =>
  rpcBackedApiMock(rpcMock, {
    listCronJobs: (...args) => listCronJobsMock(...args),
    createCronJob: (...args) => createCronJobMock(...args),
    updateCronJob: (...args) => updateCronJobMock(...args),
    convertCronToReminder: (...args) => convertCronToReminderMock(...args),
    deleteCronJob: (...args) => deleteCronJobMock(...args),
    enableCronJob: (...args) => enableCronJobMock(...args),
    disableCronJob: (...args) => disableCronJobMock(...args),
    retryCronDelivery: (...args) => retryCronDeliveryMock(...args),
  }),
);

const { default: CronView } = await import('../CronView.svelte');
const { default: AutosaveContextHost } =
  await import('./AutosaveContextHost.support.svelte');

describe('CronView', () => {
  let mountedComponent;
  let toastMock;

  beforeEach(() => {
    document.body.innerHTML = '';
    init('en');
    localStorage.clear();
    mountedComponent = null;
    toastMock = vi.fn();

    rpcMock.mockReset();
    listCronJobsMock.mockReset();
    createCronJobMock.mockReset();
    updateCronJobMock.mockReset();
    convertCronToReminderMock.mockReset();
    deleteCronJobMock.mockReset();
    enableCronJobMock.mockReset();
    disableCronJobMock.mockReset();
    retryCronDeliveryMock.mockReset();

    rpcMock.mockImplementation(createAgentListRpcMock());
    listCronJobsMock.mockResolvedValue({ jobs: [] });
    createCronJobMock.mockResolvedValue({ id: 'job-created' });
    updateCronJobMock.mockResolvedValue({ ok: true });
    deleteCronJobMock.mockResolvedValue({ ok: true });
    enableCronJobMock.mockResolvedValue({ ok: true });
    disableCronJobMock.mockResolvedValue({ ok: true });
    retryCronDeliveryMock.mockResolvedValue({ ok: true });
  });

  afterEach(async () => {
    if (mountedComponent) {
      await unmount(mountedComponent);
      mountedComponent = null;
    }

    document.body.innerHTML = '';
    vi.useRealTimers();
    vi.restoreAllMocks();
  });

  function mountView(props = {}) {
    mountedComponent = mount(CronView, {
      target: document.body,
      props: { onToast: toastMock, ...props },
    });
    flushSync();
    return mountedComponent;
  }

  it('creates a program automation with its own conversation and displays the connection', async () => {
    let jobs = [];
    listCronJobsMock.mockImplementation(async () => ({ jobs }));
    createCronJobMock.mockImplementation(async (params) => {
      jobs = [
        cronJob({
          ...params,
          id: 'input-one',
          webhook: { path: '/api/inputs/input-one', reach: 'computer' },
        }),
      ];
      return jobs[0];
    });
    mountView({ navigation: createStandaloneNavigation(['new']) });
    await waitForCondition(() => document.getElementById('cron-job-frequency'));
    chooseOption('cron-job-frequency', t('automation.program'));
    chooseOption('cron-working-project', t('cron.execution.workspace'));
    chooseOption('cron-session-mode', t('automation.sameSession'));
    expect(document.getElementById('cron-job-prompt')).toBeNull();
    inputById('cron-job-name').value = 'Program tasks';
    inputById('cron-job-name').dispatchEvent(
      new Event('input', { bubbles: true }),
    );
    flushSync();
    buttonByText(t('common.save')).click();
    await waitForCondition(() => createCronJobMock.mock.calls.length === 1);
    const payload = createCronJobMock.mock.calls[0][0];
    expect(payload).toMatchObject({
      name: 'Program tasks',
      schedule_type: 'task',
      session_rule: 'same',
      working_project_id: null,
      delivery: { kind: 'none' },
    });
    expect(payload).not.toHaveProperty('prompt');
    await waitForCondition(() =>
      document.body.textContent.includes('/api/inputs/input-one'),
    );
    expect(document.body.textContent).toContain('status_url');
  });

  it('requires an explicit Project for new Sessions and pins a chosen Session with its own Model settings', async () => {
    const pinned = {
      id: 'ses-pinned',
      auto_title: 'Release investigation',
      working_project_id: 'release',
      agent_overrides: { model: 'fake/efficient', thinking_effort: 'low' },
    };
    const remote = {
      id: 'ses-remote',
      auto_title: 'Build logs',
      working_project_id: null,
      ssh_directory: { host: 'build', path: '/D:/logs', platform: 'windows' },
    };
    rpcMock.mockImplementation(async (method) => {
      if (method === 'agent.list')
        return {
          agents: [
            {
              id: 'agent-alpha',
              name: 'Alpha',
              created_at: 'alpha-stamp',
              model: 'fake/general',
              root_project_id: 'other',
            },
          ],
        };
      if (method === 'project.list')
        return {
          projects: [
            {
              project_id: 'release',
              display_name: 'Release project',
              scan: { team: [] },
            },
            {
              project_id: 'other',
              display_name: 'Other project',
              scan: { team: [] },
            },
          ],
        };
      if (method === 'session.list')
        return { sessions: [pinned, remote], next_cursor: null };
      if (method === 'session.get') throw new Error('point read unavailable');
      if (method === 'channel.list') return { channels: [] };
      if (method === 'model.list')
        return {
          models: [
            {
              id: 'fake/efficient',
              provider_id: 'fake',
              effective_context_window: 128000,
              capabilities: {
                tools: true,
                reasoning: {
                  supported: true,
                  mandatory: true,
                  levels: ['low', 'high'],
                },
              },
            },
          ],
        };
      if (method === 'connection.list')
        return {
          connections: [
            { id: 'fake/default', provider_id: 'fake', usable: true },
          ],
        };
      throw new Error(`Unexpected RPC ${method}`);
    });
    mountView({ navigation: createStandaloneNavigation(['webhooks', 'new']) });
    await waitForCondition(() =>
      document.getElementById('cron-working-project'),
    );
    chooseOption('cron-job-frequency', t('automation.webhook'));
    inputById('cron-job-prompt').value = 'Handle this event';
    inputById('cron-job-prompt').dispatchEvent(
      new Event('input', { bubbles: true }),
    );
    flushSync();
    buttonByText(t('common.save')).click();
    flushSync();
    expect(createCronJobMock).not.toHaveBeenCalled();
    expect(
      document.getElementById('cron-working-project').textContent,
    ).toContain(t('cron.execution.selectProject'));

    chooseOption('cron-working-project', t('cron.execution.workspace'));
    chooseOption('cron-session-mode', t('sessionPicker.choice'));
    await waitForCondition(() =>
      rpcMock.mock.calls.some(([method]) => method === 'session.list'),
    );
    await waitForCondition(
      () =>
        !document
          .getElementById('cron-job-session')
          .textContent.includes(t('common.loading')),
    );
    document.getElementById('cron-job-session').click();
    flushSync();
    const search = document.querySelector(
      `input[aria-label="${t('sessionPicker.search')}"]`,
    );
    search.value = 'build:D:/logs';
    search.dispatchEvent(new Event('input', { bubbles: true }));
    flushSync();
    const matches = document.querySelectorAll('[role="option"]');
    expect(matches).toHaveLength(1);
    expect(matches[0].textContent).toContain(remote.auto_title);
    matches[0].click();
    flushSync();
    await waitForCondition(() =>
      document
        .querySelector('[data-testid="cron-fixed-project"]')
        .textContent.includes('build:D:/logs'),
    );
    chooseOption('cron-job-session', pinned.auto_title);
    await waitForCondition(() =>
      document
        .querySelector('[data-testid="cron-fixed-project"]')
        .textContent.includes('Release project'),
    );
    expect(document.getElementById('cron-working-project')).toBeNull();
    document.querySelector('.cron-advanced .s-disclosure-btn').click();
    flushSync();
    await waitForCondition(() =>
      rpcMock.mock.calls.some(([method]) => method === 'model.list'),
    );
    expect(document.getElementById('cron-run-model').textContent).toContain(
      'fake/efficient',
    );
    chooseSegment('cron-run-effort', t('agents.form.effortLevel.high'));
    buttonByText(t('common.save')).click();
    await waitForCondition(() => createCronJobMock.mock.calls.length === 1);
    const payload = createCronJobMock.mock.calls[0][0];
    expect(payload).toMatchObject({
      schedule_type: 'webhook',
      session_id: 'ses-pinned',
      run_overrides: { thinking_effort: 'high' },
    });
    expect(payload).not.toHaveProperty('working_project_id');
    expect(
      rpcMock.mock.calls.some(([method]) =>
        ['session.set_agent_overrides', 'agent.update'].includes(method),
      ),
    ).toBe(false);
  });

  it('uses the Project Agent effective Model to offer only its supported Reasoning levels', async () => {
    const fallback = createAgentListRpcMock();
    rpcMock.mockImplementation(async (method, params) => {
      if (method === 'agent.list') return { agents: [] };
      if (method === 'project.list')
        return {
          projects: [
            {
              project_id: 'work',
              display_name: 'Work',
              scan: {
                team: [
                  {
                    agent_id: 'builder',
                    display_name: 'Builder',
                    effective: {
                      model: { value: 'fake/reasoner' },
                      thinking_effort: { value: 'none' },
                    },
                  },
                ],
              },
            },
          ],
        };
      if (method === 'model.list')
        return {
          models: [
            {
              id: 'fake/reasoner',
              provider_id: 'fake',
              capabilities: {
                reasoning: {
                  supported: true,
                  mandatory: true,
                  levels: ['low'],
                },
              },
            },
          ],
        };
      if (method === 'connection.list') return { connections: [] };
      return fallback(method, params);
    });
    mountView({ navigation: createStandaloneNavigation(['schedules', 'new']) });
    await waitForCondition(() => document.getElementById('cron-form-agent'));
    await waitForCondition(() =>
      rpcMock.mock.calls.some(([method]) => method === 'project.list'),
    );
    chooseOption('cron-form-agent', 'builder@work');
    document.querySelector('.cron-advanced .s-disclosure-btn').click();
    flushSync();
    await waitForCondition(() =>
      rpcMock.mock.calls.some(([method]) => method === 'model.list'),
    );
    await waitForCondition(() =>
      document
        .getElementById('cron-run-model')
        .textContent.includes('fake/reasoner'),
    );
    // The Model's levels arrive with the catalog.
    await waitForCondition(() => segmentLabels('cron-run-effort').length === 1);
    const choices = segmentLabels('cron-run-effort');
    // The mandatory Model uses the lowest level for the Agent's "none" effort.
    expect(choices).toEqual([
      t('common.defaultOption', { label: t('agents.form.effortLevel.low') }),
    ]);
    expect(document.getElementById('cron-working-project')).toBeNull();
  });

  it('keeps the legacy Default Project through notification and prompt edits until explicitly changed', async () => {
    const legacy = cronJob();
    delete legacy.working_project_id;
    updateCronJobMock.mockImplementation(async (changes) => {
      Object.assign(legacy, changes);
      return { ok: true };
    });
    listCronJobsMock.mockResolvedValue({ jobs: [legacy] });
    mountView({
      navigation: createStandaloneNavigation(['job-default', 'settings']),
    });
    await waitForCondition(() => document.getElementById('cron-job-prompt'));
    buttonByAriaLabel(t('notifications.label')).click();
    flushSync();
    const muted = [...document.querySelectorAll('[role="option"]')].find(
      (option) => option.textContent.trim() === t('notifications.muted'),
    );
    muted.click();
    flushSync();
    buttonByText(t('common.save')).click();
    await waitForCondition(() => updateCronJobMock.mock.calls.length === 1);
    expect(updateCronJobMock).toHaveBeenLastCalledWith({
      id: legacy.id,
      notification_policy: 'muted',
    });
    inputById('cron-job-prompt').value = 'Changed execution';
    inputById('cron-job-prompt').dispatchEvent(
      new Event('input', { bubbles: true }),
    );
    flushSync();
    await waitForCondition(() => findButtonByText(t('common.save')));
    buttonByText(t('common.save')).click();
    await waitForCondition(() => updateCronJobMock.mock.calls.length === 2);
    expect(legacy.prompt).toBe('Changed execution');
    expect(legacy).not.toHaveProperty('working_project_id');
    expect(document.body.textContent).toContain(
      t('cron.execution.legacyProject'),
    );
    chooseOption('cron-working-project', t('cron.execution.workspace'));
    await waitForCondition(() => findButtonByText(t('common.save')));
    buttonByText(t('common.save')).click();
    await waitForCondition(() => updateCronJobMock.mock.calls.length === 3);
    expect(legacy.working_project_id).toBeNull();
  });

  it('opens five recent Runs, pages more, and reads only on an explicit action', async () => {
    const job = cronJob({ id: 'job-history', name: 'Daily review' });
    listCronJobsMock.mockResolvedValue({ jobs: [job] });
    const activity = { unread_count: 7, read_through: 7 };
    let failMark = true;
    const runs = Array.from({ length: 7 }, (_, i) => ({
      // Run ids are unique per Session. History can span many Sessions.
      run_key: 7 - i,
      run_id: 'run-1',
      session_id: `session-${7 - i}`,
      agent_id: 'coder',
      project_id: 'work',
      title: `Result ${7 - i}`,
      status: 'completed',
      started_at: '2026-10-24T10:00:00Z',
      unread: true,
    }));
    const fallback = createAgentListRpcMock();
    rpcMock.mockImplementation((method, params) => {
      if (method === 'automation.runs')
        return Promise.resolve({
          runs: runs.slice(0, params.limit),
          next_before: params.limit < runs.length ? 3 : null,
        });
      if (method === 'automation.mark_read') {
        if (failMark) {
          failMark = false;
          return Promise.reject(new Error('mark failed'));
        }
        runs.forEach((run) => {
          run.unread = false;
        });
        return Promise.resolve({ ok: true });
      }
      return fallback(method, params);
    });
    const onOpenSession = vi.fn();
    const onRefreshActivity = vi.fn();
    mountView({
      onOpenSession,
      onRefreshActivity,
      scheduleActivity: { 'job-history': activity },
    });
    await waitForCondition(() =>
      document.querySelector('[data-testid="cron-item-job-history"]'),
    );
    expect(
      rpcMock.mock.calls.some(([method]) => method === 'automation.runs'),
    ).toBe(false);
    buttonByTestId('cron-item-job-history').click();
    flushSync();
    await waitForCondition(
      () => document.querySelectorAll('.cron-run').length === 5,
    );
    expect(
      rpcMock.mock.calls.some(([method]) => method === 'automation.mark_read'),
    ).toBe(false);
    const more = [...document.querySelectorAll('.cron-runs button')].find(
      (button) => button.textContent.includes(t('cron.runs.more')),
    );
    more.click();
    await waitForCondition(
      () => document.querySelectorAll('.cron-run').length === 7,
    );
    document.querySelectorAll('.cron-run')[6].click();
    expect(onOpenSession).toHaveBeenCalledWith('coder@work', 'session-1');
    const read = [...document.querySelectorAll('.cron-runs button')].find(
      (button) => button.textContent.includes(t('cron.runs.read')),
    );
    read.click();
    await waitForCondition(() =>
      document.body.textContent.includes('mark failed'),
    );
    activity.read_through = 9;
    const retry = [...document.querySelectorAll('.cron-runs button')].find(
      (button) => button.textContent.includes(t('common.retry')),
    );
    retry.click();
    await waitForCondition(() => onRefreshActivity.mock.calls.length === 1);
    expect(
      rpcMock.mock.calls.filter(
        ([method]) => method === 'automation.mark_read',
      ),
    ).toEqual([
      ['automation.mark_read', { id: 'job-history', through: 7 }],
      ['automation.mark_read', { id: 'job-history', through: 7 }],
    ]);
    expect(document.querySelectorAll('.cron-runs .unread-dot')).toHaveLength(0);
  });

  it('keeps actionable jobs above a remembered, collapsible group of terminal jobs', async () => {
    // Row times are relative to the local date in the schedule timezone.
    vi.useFakeTimers({ toFake: ['Date'] });
    vi.setSystemTime(new Date('2026-05-14T08:00:00Z'));
    listCronJobsMock.mockResolvedValue({
      jobs: [
        cronJob({
          id: 'job-active',
          name: 'Nightly summary job',
          prompt: 'Prompt content must stay out',
          status: 'active',
        }),
        cronJob({
          id: 'job-paused',
          prompt: 'Pause me',
          status: 'paused',
          cron_expression: '0 9 * * 1-5',
        }),
        cronJob({
          id: 'job-failed',
          prompt: 'Never ran',
          status: 'failed',
          last_outcome: 'failed',
          last_error: 'Provider timed out',
          consecutive_failures: 3,
        }),
        cronJob({
          id: 'job-completed',
          prompt: 'Completed history',
          status: 'completed',
        }),
        cronJob({
          id: 'job-missed',
          prompt: 'Missed history',
          status: 'missed',
          last_outcome: 'missed',
        }),
      ],
    });

    mountView();

    await waitForCondition(() =>
      document.querySelector('[data-testid="cron-item-job-active"]'),
    );

    const finishedToggle = () =>
      document.getElementById('cron-finished-toggle');
    const rowIds = (selector) =>
      [...document.querySelectorAll(selector)].map((row) => row.dataset.testid);
    expect(rowIds('.cron-list-scroll > .cron-list button')).toEqual([
      'cron-item-job-failed',
      'cron-item-job-paused',
      'cron-item-job-active',
    ]);
    expect(rowIds('#cron-finished-list button')).toEqual([
      'cron-item-job-completed',
      'cron-item-job-missed',
    ]);
    expect(buttonByTestId('cron-item-job-completed').textContent.trim()).toBe(
      'Default scheduled run',
    );
    expect(finishedToggle().textContent.trim()).toBe(
      t('cron.list.finished', { count: 2 }),
    );
    expect(finishedToggle().getAttribute('aria-expanded')).toBe('true');
    buttonByTestId('cron-item-job-completed').click();
    flushSync();
    finishedToggle().click();
    flushSync();
    expect(document.querySelector('#cron-detail-panel-runs')).toBeTruthy();
    expect(rowIds('#cron-finished-list button')).toEqual([]);
    await unmount(mountedComponent);
    mountView();
    await waitForCondition(finishedToggle);
    expect(finishedToggle().getAttribute('aria-expanded')).toBe('false');
    finishedToggle().click();
    flushSync();
    expect(
      document.querySelector('.cron-list-scroll.secondary-list'),
    ).toBeTruthy();
    expect(
      document
        .querySelector('[data-testid="cron-item-job-active"]')
        .classList.contains('secondary-list__item'),
    ).toBe(true);
    expect(document.querySelector('.cron-bar')).toBeNull();
    expect(document.body.textContent).toContain('Nightly summary job');
    expect(buttonByTestId('cron-item-job-active').textContent.trim()).toBe(
      'Nightly summary job',
    );
    expect(buttonByTestId('cron-item-job-paused').textContent).toContain(
      'Paused',
    );
    expect(buttonByTestId('cron-item-job-missed').textContent).toContain(
      'Missed',
    );
    expect(
      document.querySelector('.cron-dashboard .attention').textContent,
    ).toContain('Provider timed out');
    expect(document.getElementById('cron-job-prompt')).toBeNull();

    // The row's details card explains the dot and carries what the row omits,
    // one icon line per fact in a fixed order.
    document.querySelector('[data-testid="cron-item-job-failed"]').focus();
    flushSync();
    const card = document.getElementById('app-tooltip');
    expect(card.querySelector('.app-tooltip__title-text').textContent).toBe(
      'Default scheduled run',
    );
    const badge = card.querySelector('.app-tooltip__badge');
    expect(badge.textContent).toBe(t('cron.status.failed'));
    expect(badge.classList).toContain('app-tooltip__badge--danger');
    const cardRows = Object.fromEntries(
      [...card.querySelectorAll('dt')].map((term) => [
        term.textContent,
        term.nextElementSibling,
      ]),
    );
    expect(Object.keys(cardRows)).toEqual([
      t('cron.card.trigger'),
      t('cron.detail.nextFire'),
      t('cron.detail.lastResult'),
      t('cron.detail.target'),
    ]);
    expect(
      cardRows[t('cron.card.trigger')].querySelector('.app-tooltip__aside')
        .textContent,
    ).toBe('*/30 * * * *');
    expect(cardRows[t('cron.detail.nextFire')].textContent).toMatch(
      new RegExp(`^${t('cron.time.today', { time: '10:30' })} · `),
    );
    const lastResult = cardRows[t('cron.detail.lastResult')];
    expect(lastResult.textContent).toContain(
      t('cron.card.failedStreak', { count: 3 }),
    );
    expect(lastResult.classList).toContain('app-tooltip__value--danger');
    expect(lastResult.querySelector('.app-tooltip__note').textContent).toBe(
      'Provider timed out',
    );
    expect(cardRows[t('cron.detail.target')].textContent).toBe(
      `Agent Alpha · ${t('cron.card.newSession')} · ${t('cron.card.noDelivery')}`,
    );
    expect(card.dataset.floatingSide).toBe('right');
    document.querySelector('.cron-dashboard .attention button').click();
    flushSync();
    expect(
      document
        .querySelector('#cron-detail-tab-settings')
        .getAttribute('aria-selected'),
    ).toBe('true');
    expect(
      document.querySelector('#cron-detail-panel-settings').textContent,
    ).toContain('Provider timed out');
  });

  it('keeps measured cost separate from missing Overview counts until Retry', async () => {
    const fallback = createAgentListRpcMock();
    let failed = false;
    rpcMock.mockImplementation(async (method, params) => {
      if (method === 'automation.overview' && !failed) {
        failed = true;
        throw new Error('summary unavailable');
      }
      if (method === 'statistics.report')
        return {
          runs: { by_origin: [{ origin: 'automation', cost_usd: 42 }] },
        };
      return fallback(method, params);
    });
    mountView();
    await waitForCondition(() => document.querySelector('.tile--cost'));
    expect(
      document.querySelector('.tile--cost .tile__value').textContent,
    ).toContain('42');
    for (const tile of document.querySelectorAll('.tile:not(.tile--cost)')) {
      expect(tile.querySelector('.tile__value').textContent).toBe('—');
      expect(tile.querySelector('.tile__detail').textContent).toBe('');
    }
    buttonByText(t('common.retry')).click();
    await waitForCondition(
      () =>
        document.querySelector('.tile--running .tile__value').textContent ===
        '0',
    );
    expect(
      document.querySelector('.tile--running .tile__detail').textContent,
    ).toBe(t('cron.dashboard.tile.idle'));
  });

  it('suspends Overview reads while hidden and catches up on return', async () => {
    vi.useFakeTimers();
    const hidden = vi.spyOn(document, 'hidden', 'get').mockReturnValue(true);
    const oldCost = Promise.withResolvers();
    const costs = vi
      .fn()
      .mockReturnValueOnce(oldCost.promise)
      .mockResolvedValue({
        runs: { by_origin: [{ origin: 'automation', cost_usd: 42 }] },
      });
    const fallback = createAgentListRpcMock();
    rpcMock.mockImplementation((method, params) =>
      method === 'statistics.report' ? costs() : fallback(method, params),
    );
    mountView();
    await vi.advanceTimersByTimeAsync(301000);
    expect(
      rpcMock.mock.calls.some(([name]) => name === 'automation.overview'),
    ).toBe(false);
    hidden.mockReturnValue(false);
    document.dispatchEvent(new Event('visibilitychange'));
    flushSync();
    await vi.advanceTimersByTimeAsync(200);
    expect(
      rpcMock.mock.calls.filter(([name]) => name === 'automation.overview'),
    ).toHaveLength(1);
    hidden.mockReturnValue(true);
    document.dispatchEvent(new Event('visibilitychange'));
    flushSync();
    await vi.advanceTimersByTimeAsync(301000);
    expect(
      rpcMock.mock.calls.filter(([name]) => name === 'automation.overview'),
    ).toHaveLength(1);
    expect(costs).toHaveBeenCalledOnce();
    hidden.mockReturnValue(false);
    document.dispatchEvent(new Event('visibilitychange'));
    flushSync();
    await vi.advanceTimersByTimeAsync(200);
    oldCost.resolve({ runs: { by_origin: [] } });
    await vi.advanceTimersByTimeAsync(0);
    expect(
      document.querySelector('.tile--cost .tile__value').textContent,
    ).toContain('42');
  });

  it('keeps the expanded Runs after switching filters during an Overview refresh', async () => {
    vi.useFakeTimers();
    const job = cronJob();
    listCronJobsMock.mockResolvedValue({ jobs: [job] });
    const runs = Array.from({ length: 21 }, (_, index) => ({
      schedule_id: job.id,
      run_key: 21 - index,
      started_at: job.last_fired_at,
      status: 'completed',
    }));
    const fallback = createAgentListRpcMock();
    const slow = Promise.withResolvers();
    let holdRefresh = false;
    rpcMock.mockImplementation(async (method, params) => {
      if (method !== 'automation.recent_runs') return fallback(method, params);
      if (holdRefresh) return slow.promise;
      if (params.failed_only) return { runs: [], next_before: null };
      return {
        runs: runs.slice(0, params.limit),
        next_before: params.limit < runs.length ? 2 : null,
      };
    });
    mountView();
    await vi.advanceTimersByTimeAsync(200);
    const recent = document.querySelector('.cron-dashboard .recent');
    expect(recent.querySelectorAll('.entry')).toHaveLength(20);

    holdRefresh = true;
    await vi.advanceTimersByTimeAsync(5 * 60000);
    expect(recent.getAttribute('aria-busy')).toBe('true');
    holdRefresh = false;
    document.getElementById('cron-recent-tab-failed').click();
    await vi.advanceTimersByTimeAsync(0);
    document.getElementById('cron-recent-tab-all').click();
    await vi.advanceTimersByTimeAsync(0);
    buttonByText(t('cron.runs.more')).click();
    await vi.advanceTimersByTimeAsync(0);
    expect(recent.querySelectorAll('.entry')).toHaveLength(21);

    slow.resolve({ runs: runs.slice(0, 20), next_before: 2 });
    await vi.advanceTimersByTimeAsync(0);
    expect(recent.querySelectorAll('.entry')).toHaveLength(21);
    expect(recent.textContent).not.toContain(t('cron.runs.more'));
  });

  it('opens Overview with its numbers, timeline, week ahead and paged Runs', async () => {
    vi.useFakeTimers({ toFake: ['Date'] });
    // Even with yesterday on the client the Overview uses server time.
    vi.setSystemTime(new Date('2026-10-23T12:00:00Z'));
    const jobId = 'constructor';
    listCronJobsMock.mockResolvedValue({
      jobs: [
        cronJob({ id: jobId, name: 'Morning digest', status: 'active' }),
        cronJob({ id: 'job-quiet', name: 'Quiet one', status: 'paused' }),
      ],
      system_timezone: 'UTC',
    });
    const run = (run_key, status, started_at, extra = {}) => ({
      schedule_id: jobId,
      run_key,
      run_id: `run-${run_key}`,
      agent_id: 'coder',
      project_id: 'work',
      session_id: `session-${run_key}`,
      status,
      started_at,
      completed_at: started_at,
      duration_ms: 65000,
      ...extra,
    });
    const counts = (runs, completed, failed, interrupted) => ({
      runs,
      completed,
      failed,
      interrupted,
      cancelled: 0,
      avg_duration_ms: 65000,
    });
    // The last page revisits today's date after yesterday's successes.
    const finished = [
      run(8, 'interrupted', '2026-10-24T06:00:00Z'),
      ...Array.from({ length: 19 }, (_, index) =>
        run(
          7 - index,
          'completed',
          new Date(Date.UTC(2026, 9, 23, 22) - index * 3600000).toISOString(),
        ),
      ),
      run(-12, 'completed', '2026-10-24T05:00:00Z'),
    ];
    const recentCalls = [];
    const onOpenSession = vi.fn();
    const fallback = createAgentListRpcMock();
    rpcMock.mockImplementation(async (method, params) => {
      if (method === 'automation.overview')
        return {
          now: '2026-10-24T12:00:00.000000Z',
          summary: {
            day: counts(3, 1, 0, 1),
            week: counts(10, 8, 1, 1),
            running: 2,
          },
          timeline: {
            runs_truncated: true,
            since: '2026-10-23T12:00:00.000000Z',
            until: '2026-10-25T12:00:00.000000Z',
            runs: [
              run(10, 'running', '2026-10-23T11:00:00Z', {
                completed_at: null,
                duration_ms: null,
              }),
              run(9, 'running', '2026-10-23T08:00:00Z', {
                completed_at: null,
                duration_ms: null,
              }),
              run(8, 'interrupted', '2026-10-24T06:00:00Z'),
            ],
            fires: [{ job_id: jobId, fire_at: '2026-10-24T18:00:00Z' }],
          },
          upcoming: {
            until: '2026-10-31T12:00:00.000000Z',
            days: [
              {
                date: '2026-10-25',
                job_id: jobId,
                first_fire_at: '2026-10-25T06:00:00Z',
                count: 500,
                capped: true,
              },
              {
                date: '2026-10-24',
                job_id: jobId,
                first_fire_at: '2026-10-24T18:00:00Z',
                count: 1,
              },
            ],
            incomplete: false,
          },
        };
      if (method === 'statistics.report')
        return {
          runs: { by_origin: [{ origin: 'automation', cost_usd: 1.5 }] },
        };
      if (method === 'automation.recent_runs') {
        recentCalls.push(params);
        const matching = finished.filter(
          (item) =>
            (!params.before || item.run_key < params.before) &&
            (!params.failed_only || item.status !== 'completed'),
        );
        const page = matching.slice(0, params.limit);
        return {
          runs: page,
          next_before:
            matching.length > params.limit ? page.at(-1).run_key : null,
        };
      }
      return fallback(method, params);
    });
    mountView({ onOpenSession });
    await waitForCondition(() =>
      document.querySelector('.cron-dashboard .outcome'),
    );
    expect(document.querySelector('.cron-dashboard .attention')).toBeNull();
    expect(document.getElementById('cron-finished-toggle')).toBeNull();

    // Headline numbers: the day's and week's counts and the week's cost.
    await waitForCondition(
      () =>
        !document
          .querySelector('.tile--cost .tile__value')
          .textContent.includes('…'),
    );
    const tile = (id) => document.querySelector(`.tile--${id}`).textContent;
    expect(tile('runs')).toContain(
      t('cron.dashboard.tile.runsWeek', { count: '10' }),
    );
    expect(document.querySelector('.tile--runs .tile__value').textContent).toBe(
      '3',
    );
    expect(
      document.querySelector('.tile--failed .tile__value').textContent,
    ).toBe('2');
    expect(tile('success')).toContain('80');
    expect(
      document.querySelector('.tile--running .tile__value').textContent,
    ).toBe('2');
    expect(tile('cost')).toContain('1.5');
    expect(rpcMock).toHaveBeenCalledWith('statistics.report', {
      since: '2026-10-17T12:00:00.000Z',
      sections: ['runs'],
    });

    // One lane per Automation with Runs or fires; a dot opens its Session.
    const lanes = document.querySelectorAll('.cron-timeline .lane');
    expect(
      document.querySelector('.cron-dashboard .timeline').textContent,
    ).toContain(t('cron.dashboard.runsTruncated'));
    expect(
      [...lanes].map((lane) => lane.querySelector('.lane-name').textContent),
    ).toEqual(['Morning digest']);
    expect(lanes[0].querySelectorAll('.run')).toHaveLength(3);
    const running = [...lanes[0].querySelectorAll('.run--info')];
    expect(running.map((dot) => [dot.style.left, dot.tabIndex])).toEqual([
      ['0%', 0],
      ['0%', 0],
    ]);
    running.forEach((dot) => dot.click());
    expect(onOpenSession.mock.calls).toEqual([
      ['coder@work', 'session-10'],
      ['coder@work', 'session-9'],
    ]);
    expect(lanes[0].querySelectorAll('.fire')).toHaveLength(1);
    lanes[0].querySelector('.run--warn').click();
    expect(onOpenSession).toHaveBeenLastCalledWith('coder@work', 'session-8');

    // The week ahead by day, with each day's count, a capped one as a minimum.
    const upcoming = document.querySelector('.cron-dashboard .upcoming');
    expect(
      [...upcoming.querySelectorAll('.day')].map((day) =>
        day.textContent.trim(),
      ),
    ).toEqual([t('cron.day.today'), t('cron.day.tomorrow')]);
    const dates = upcoming.querySelectorAll('.entry');
    expect(dates[0].textContent).toContain('18:00');
    expect(dates[1].textContent).toContain(
      t('cron.dashboard.fireCountCapped', { count: 500 }),
    );

    // Finished Runs page by start and filter to failures.
    const recent = document.querySelector('.cron-dashboard .recent');
    expect(recent.querySelectorAll('.entry')).toHaveLength(20);
    [...recent.querySelectorAll('button')]
      .find((button) => button.textContent.trim() === t('cron.runs.more'))
      .click();
    await waitForCondition(
      () => recent.querySelectorAll('.entry').length === 21,
    );
    expect(
      [...recent.querySelectorAll('.day')].map((day) => day.textContent.trim()),
    ).toEqual([t('cron.day.today'), t('cron.day.yesterday')]);
    expect(recent.textContent).not.toContain(t('cron.runs.more'));
    document.getElementById('cron-recent-tab-failed').click();
    await waitForCondition(() => recentCalls.at(-1)?.failed_only === true);
    await waitForCondition(
      () => recent.querySelectorAll('.entry').length === 1,
    );
    recent.querySelector('.outcome').closest('button').click();
    expect(onOpenSession).toHaveBeenLastCalledWith('coder@work', 'session-8');

    // A date opens its Automation.
    dates[0].click();
    flushSync();
    const panels = ['runs', 'settings'].map((id) =>
      document.getElementById(
        document
          .getElementById('cron-detail-tab-' + id)
          .getAttribute('aria-controls'),
      ),
    );
    expect(panels.map((panel) => panel.hidden)).toEqual([false, true]);
    expect(
      document
        .querySelector('#cron-detail-tab-runs')
        .getAttribute('aria-selected'),
    ).toBe('true');
    document.querySelector('#cron-detail-tab-settings').click();
    flushSync();
    expect(panels.map((panel) => panel.hidden)).toEqual([true, false]);
    expect(
      document.querySelector(`[data-testid="cron-toggle-${jobId}"]`),
    ).toBeTruthy();
    expect(
      document.querySelector(`[data-testid="cron-delete-${jobId}"]`),
    ).toBeTruthy();
    expect(document.getElementById('cron-job-prompt').value).toBe(
      'Default cron prompt',
    );
    expect(document.getElementById('cron-job-name').value).toBe(
      'Morning digest',
    );
    expect(document.querySelectorAll('.cron-summary-item')).toHaveLength(4);
    expect(document.getElementById('cron-execution-title')).toBeTruthy();
    // The saved job's ID and deletion close the advanced disclosure.
    expect(document.querySelector('.cron-technical-id')).toBeTruthy();
    // The Enabled switch states active or paused; no duplicate chip.
    expect(document.querySelector('.detail-btns .chip')).toBeNull();
    // An expression the planner cannot express stays editable as Custom.
    expect(inputById('cron-job-expression').value).toBe('*/30 * * * *');
  });

  it('shows the job named by the place and records job and new-job steps in it', async () => {
    listCronJobsMock.mockResolvedValue({
      jobs: [
        cronJob({ id: 'job-one' }),
        cronJob({ id: 'job-two', prompt: 'Second prompt' }),
        cronJob({ id: 'job-hook', schedule_type: 'webhook' }),
      ],
    });
    const navigation = createStandaloneNavigation(['job-two', 'settings']);
    mountView({ navigation });
    await waitForCondition(
      () =>
        document.getElementById('cron-job-prompt')?.value === 'Second prompt',
    );

    buttonByTestId('cron-item-job-one').click();
    flushSync();
    expect(navigation.place).toEqual(['job-one']);
    expect(document.querySelector('#cron-detail-panel-runs')).toBeTruthy();

    buttonByAriaLabel('Create automation').click();
    flushSync();
    expect(navigation.place).toEqual(['new']);
    expect(inputById('cron-job-prompt').value).toBe('');

    // Cancel goes up to the job the new job's form was opened from.
    buttonByText(t('common.cancel')).click();
    flushSync();
    expect(navigation.place).toEqual(['job-one']);

    // The empty place always shows Overview.
    navigation.navigate([]);
    flushSync();
    expect(navigation.place).toEqual([]);
    expect(document.querySelector('.cron-dashboard')).toBeTruthy();

    navigation.navigate(['schedules', 'job-two']);
    flushSync();
    expect(navigation.place).toEqual(['job-two']);
    expect(document.querySelector('#cron-detail-panel-runs')).toBeTruthy();
  });

  it('keeps a changed new job when its form is left and discards it only on Cancel', async () => {
    listCronJobsMock.mockResolvedValue({ jobs: [cronJob({ id: 'job-one' })] });
    let keptDraft = null;
    let navigation = createStandaloneNavigation(['new']);
    const props = {
      onToast: toastMock,
      get navigation() {
        return navigation;
      },
      get newJobDraft() {
        return keptDraft;
      },
      set newJobDraft(value) {
        keptDraft = value;
      },
    };
    const prompt = () => document.getElementById('cron-job-prompt');
    // Mounted with the accessors themselves, as `bind:newJobDraft` passes them.
    const mountWithDraft = () => {
      mountedComponent = mount(CronView, { target: document.body, props });
      flushSync();
    };
    mountWithDraft();
    await waitForCondition(() => prompt()?.value === '');
    prompt().value = 'Unfinished prompt';
    prompt().dispatchEvent(new Event('input', { bubbles: true }));
    flushSync();

    // Choosing a job leaves the form without asking.
    buttonByTestId('cron-item-job-one').click();
    flushSync();
    expect(navigation.place).toEqual(['job-one']);
    expect(document.querySelector('[role="dialog"]')).toBeNull();

    // The view closes (another main view) and reopens on the new job's form.
    await unmount(mountedComponent);
    expect(keptDraft?.prompt).toBe('Unfinished prompt');
    navigation = createStandaloneNavigation(['new']);
    mountWithDraft();
    await waitForCondition(() => prompt()?.value === 'Unfinished prompt');

    buttonByText(t('common.cancel')).click();
    flushSync();
    confirmDialog(t('common.discard'));
    flushSync();
    expect(keptDraft).toBeNull();
    buttonByAriaLabel('Create automation').click();
    flushSync();
    await waitForCondition(() => prompt()?.value === '');
  });

  it('disables the selected job and enables a paused job after selecting it', async () => {
    listCronJobsMock.mockResolvedValue({
      jobs: [
        cronJob({ id: 'job-active', status: 'active' }),
        cronJob({ id: 'job-paused', status: 'paused' }),
      ],
    });

    mountView({
      navigation: createStandaloneNavigation(['job-active', 'settings']),
    });

    // The selected active job has its toggle in the header.
    await waitForCondition(() =>
      document.querySelector('[data-testid="cron-toggle-job-active"]'),
    );
    disableCronJobMock.mockResolvedValue({
      ...cronJob({ id: 'job-active', status: 'paused' }),
      durability_warning: 'Unconfirmed flush',
    });
    listCronJobsMock.mockRejectedValueOnce(new Error('reload failed'));
    buttonByTestId('cron-toggle-job-active').click();
    await waitForCondition(() => document.querySelector('.cron-load-error'));
    expect(disableCronJobMock).toHaveBeenCalledWith('job-active');
    expect(
      buttonByTestId('cron-toggle-job-active').getAttribute('aria-checked'),
    ).toBe('false');
    expect(toastMock).toHaveBeenCalledExactlyOnceWith(
      expect.objectContaining({
        variant: 'warn',
        autoDismiss: false,
      }),
    );
    buttonByText(t('common.retry')).click();
    await waitForCondition(() =>
      document.querySelector('[data-testid="cron-item-job-paused"]'),
    );

    buttonByTestId('cron-item-job-paused').click();
    flushSync();
    await waitForCondition(() =>
      document.querySelector('[data-testid="cron-toggle-job-paused"]'),
    );
    buttonByTestId('cron-toggle-job-paused').click();
    await waitForCondition(() => enableCronJobMock.mock.calls.length === 1);
    expect(enableCronJobMock).toHaveBeenCalledWith('job-paused');
  });

  it('refreshes a stale reminder offer and waits for a new choice', async () => {
    const job = cronJob({
      cron_expression: '0 9 * * *',
      can_convert_to_reminder: true,
      reminder_revision: 'first',
      reminder_fixed_timezone: 'Europe/Berlin',
    });
    listCronJobsMock.mockResolvedValueOnce({ jobs: [job] }).mockResolvedValue({
      jobs: [
        {
          ...job,
          reminder_revision: 'second',
          reminder_fixed_timezone: 'Europe/Paris',
        },
      ],
    });
    convertCronToReminderMock.mockRejectedValue({ code: 'settings_conflict' });
    mountView({ navigation: createStandaloneNavigation([job.id, 'settings']) });
    await waitForCondition(() =>
      document.body.textContent.includes('Europe/Berlin'),
    );
    buttonByText(t('calendar.convert')).click();
    await waitForCondition(() =>
      document.body.textContent.includes('Europe/Paris'),
    );
    expect(convertCronToReminderMock).toHaveBeenCalledExactlyOnceWith(
      job.id,
      'first',
    );
    expect(toastMock).toHaveBeenCalledWith(
      expect.objectContaining({ variant: 'error' }),
    );
    buttonByText(t('calendar.convert')).click();
    await waitForCondition(
      () => convertCronToReminderMock.mock.calls.length === 2,
    );
    expect(convertCronToReminderMock).toHaveBeenLastCalledWith(
      job.id,
      'second',
    );
  });

  it('enables and deletes jobs from their row context menu without selecting them', async () => {
    listCronJobsMock.mockResolvedValue({
      jobs: [
        cronJob({
          id: 'job-active',
          status: 'active',
          can_convert_to_reminder: true,
          reminder_revision: 'offered-schedule',
          reminder_fixed_timezone: 'Europe/Berlin',
        }),
        cronJob({ id: 'job-paused', status: 'paused' }),
        cronJob({
          id: 'job-completed',
          name: 'Launch reminder',
          status: 'completed',
        }),
      ],
    });
    mountView({
      navigation: createStandaloneNavigation(['job-active', 'settings']),
    });
    await waitForCondition(() =>
      document.querySelector('[data-testid="cron-toggle-job-active"]'),
    );

    const openRowMenu = (jobId) => {
      const event = new MouseEvent('contextmenu', {
        bubbles: true,
        cancelable: true,
        clientX: 40,
        clientY: 80,
      });
      buttonByTestId(`cron-item-${jobId}`).dispatchEvent(event);
      flushSync();
      expect(event.defaultPrevented).toBe(true);
      return [...document.body.querySelectorAll('[role="menuitem"]')];
    };
    const labels = (items) => items.map((item) => item.textContent.trim());

    const pending = Promise.withResolvers();
    disableCronJobMock.mockReturnValueOnce(pending.promise);
    const activeToggle = buttonByTestId('cron-toggle-job-active');
    activeToggle.click();
    flushSync();
    expect(activeToggle.disabled).toBe(true);

    let items = openRowMenu('job-paused');
    expect(labels(items)).toEqual(['Enable', 'Delete…']);
    items[0].click();
    flushSync();
    expect(activeToggle.disabled).toBe(true);
    await waitForCondition(() => enableCronJobMock.mock.calls.length === 1);
    expect(enableCronJobMock).toHaveBeenCalledWith('job-paused');

    await waitForCondition(() => listCronJobsMock.mock.calls.length === 2);
    expect(openRowMenu('job-active')[0].disabled).toBe(true);
    activeToggle.click();
    expect(disableCronJobMock).toHaveBeenCalledTimes(1);
    pending.resolve({ ok: true });
    await waitForCondition(() => !buttonByText(t('calendar.convert')).disabled);
    const zone = 'Europe/Berlin';
    expect(document.querySelector('.cron-detail-pane').textContent).toContain(
      t('calendar.conversionZoneNotice', { zone }),
    );
    const converted = cronJob({
      id: 'job-active',
      schedule_type: 'event',
      event_id: 'evt-reminder',
      event_edge: 'start',
    });
    convertCronToReminderMock.mockImplementation(async () => {
      listCronJobsMock.mockResolvedValue({
        jobs: [
          converted,
          cronJob({
            id: 'job-completed',
            name: 'Launch reminder',
            status: 'completed',
          }),
        ],
      });
      return { job: converted };
    });
    items = openRowMenu('job-active');
    items
      .find(
        (item) =>
          item.textContent.trim() === t('calendar.convertFixedZone', { zone }),
      )
      .click();
    await waitForCondition(
      () => convertCronToReminderMock.mock.calls.length === 1,
    );
    expect(convertCronToReminderMock).toHaveBeenCalledWith(
      'job-active',
      'offered-schedule',
    );

    await waitForCondition(
      () =>
        ![...document.querySelectorAll('.detail-btns button')].some(
          (el) => el.textContent.trim() === t('calendar.convert'),
        ),
    );
    const nameInput = inputById('cron-job-name');
    nameInput.value = 'Call doctor';
    nameInput.dispatchEvent(new Event('input', { bubbles: true }));
    flushSync();
    buttonByText(t('common.save')).click();
    await waitForCondition(() => updateCronJobMock.mock.calls.length === 1);
    expect(document.getElementById('cron-job-event')).toBeTruthy();
    expect(updateCronJobMock.mock.calls[0][0]).toEqual({
      id: 'job-active',
      name: 'Call doctor',
    });

    // A completed job can no longer be switched on or off.
    items = openRowMenu('job-completed');
    expect(labels(items)).toEqual(['Delete…']);
    items[0].click();
    flushSync();
    expect(
      document.body.querySelector('[role="dialog"]').textContent,
    ).toContain('Launch reminder');
    confirmDialog(t('common.delete'));
    await waitForCondition(() => deleteCronJobMock.mock.calls.length === 1);
    expect(deleteCronJobMock).toHaveBeenCalledWith('job-completed');
    // The shown job stays selected.
    expect(
      document.querySelector('[data-testid="cron-toggle-job-active"]'),
    ).toBeTruthy();
  });

  it('creates a job from the blank form and updates it without selecting its list row again', async () => {
    const createdJob = cronJob({
      id: 'job-created',
      name: 'Morning digest',
      prompt: 'Prepare morning digest',
      cron_expression: '0 6 * * *',
    });
    listCronJobsMock
      .mockResolvedValueOnce({ jobs: [] })
      .mockResolvedValueOnce({ jobs: [createdJob] })
      .mockResolvedValue({ jobs: [createdJob] });
    window.history.replaceState(null, '', '#chat');
    const navigator = createNavigator({ defaultView: 'chat' });
    navigator.start();
    navigator.navigate('cron');
    const navigation = navigator.view('cron');
    const previousIndex = window.history.state.index - 1;

    mountView({ navigation });

    await waitForCondition(() => {
      const button = findButtonByAriaLabel('Create automation');
      return Boolean(button && !button.disabled);
    });
    buttonByAriaLabel('Create automation').click();
    flushSync();

    await waitForCondition(() => document.getElementById('cron-job-prompt'));
    // Cancel returns to the Overview entry that opened Create.
    buttonByText(t('common.cancel')).click();
    await waitForCondition(() => !document.getElementById('cron-job-prompt'));
    expect(window.history.state.index).toBe(previousIndex + 1);
    buttonByAriaLabel('Create automation').click();
    await waitForCondition(() => document.getElementById('cron-job-prompt'));
    inputById('cron-job-name').value = 'Morning digest';
    inputById('cron-job-name').dispatchEvent(
      new Event('input', { bubbles: true }),
    );
    inputById('cron-job-prompt').value = 'Prepare morning digest';
    inputById('cron-job-prompt').dispatchEvent(
      new Event('input', { bubbles: true }),
    );
    // A new schedule starts as a daily planner schedule.
    inputById('cron-job-time').value = '06:00';
    inputById('cron-job-time').dispatchEvent(
      new Event('input', { bubbles: true }),
    );
    flushSync();

    chooseOption('cron-working-project', t('cron.execution.workspace'));

    buttonByText(t('common.save')).click();

    await waitForCondition(() => createCronJobMock.mock.calls.length === 1);
    expect(createCronJobMock).toHaveBeenCalledWith({
      agent_id: 'agent-alpha',
      expected_incarnation: 'alpha-stamp',
      name: 'Morning digest',
      prompt: 'Prepare morning digest',
      schedule_type: 'cron',
      cron_expression: '0 6 * * *',
      working_project_id: null,
      notification_policy: 'all',
      delivery: { kind: 'app' },
    });
    await waitForCondition(() => listCronJobsMock.mock.calls.length === 2);
    await waitForCondition(() =>
      document.querySelector('[data-testid="cron-delete-job-created"]'),
    );
    // The saved job replaces Create. Back returns to Overview.
    expect(navigation.place).toEqual(['job-created', 'settings']);
    expect(window.history.state.index).toBe(previousIndex + 2);
    window.history.back();
    await waitForCondition(() => navigation.place.length === 0);
    window.history.forward();
    await waitForCondition(() => navigation.place[0] === 'job-created');
    expect(navigation.place).toEqual(['job-created', 'settings']);
    navigator.destroy();

    inputById('cron-job-prompt').value = 'Prepare updated digest';
    inputById('cron-job-prompt').dispatchEvent(
      new Event('input', { bubbles: true }),
    );
    flushSync();
    buttonByText(t('common.save')).click();

    await waitForCondition(() => updateCronJobMock.mock.calls.length === 1);
    expect(updateCronJobMock).toHaveBeenCalledWith({
      id: 'job-created',
      prompt: 'Prepare updated digest',
    });
  });

  it('creates a weekly job from the planner and keeps it saved when a later reload lists it', async () => {
    const createdJob = cronJob({
      id: 'job-created',
      name: '',
      prompt: 'Check the inbox',
      cron_expression: '30 8 * * 1,3',
    });
    listCronJobsMock
      .mockResolvedValueOnce({ jobs: [] })
      .mockResolvedValueOnce({ jobs: [] })
      .mockResolvedValue({ jobs: [createdJob] });
    createCronJobMock.mockResolvedValue({
      ...createdJob,
      durability_warning: 'Unconfirmed flush',
    });
    const props = reactiveProps({ onToast: toastMock, cronRefreshToken: 0 });
    mountedComponent = mount(CronView, { target: document.body, props });
    flushSync();

    await waitForCondition(() => {
      const button = findButtonByAriaLabel('Create automation');
      return Boolean(button && !button.disabled);
    });
    buttonByAriaLabel('Create automation').click();
    flushSync();

    await waitForCondition(() => document.getElementById('cron-job-frequency'));

    // Pick Weekly, keep Monday and Wednesday of the default weekdays, and set
    // the time; the readable preview shows the generated expression.
    document.getElementById('cron-job-recurrence').click();
    flushSync();
    const weeklyOption = Array.from(
      document.querySelectorAll('.dropdown-option'),
    ).find(
      (option) => option.textContent.trim() === t('cron.frequency.weekly'),
    );
    expect(weeklyOption, 'frequency option not found').toBeTruthy();
    weeklyOption.click();
    flushSync();

    for (const day of [2, 4, 5]) {
      buttonByTestId(`cron-weekday-${day}`).click();
    }
    flushSync();
    expect(buttonByTestId('cron-weekday-1').getAttribute('aria-pressed')).toBe(
      'true',
    );
    expect(buttonByTestId('cron-weekday-2').getAttribute('aria-pressed')).toBe(
      'false',
    );
    inputById('cron-job-time').value = '08:30';
    inputById('cron-job-time').dispatchEvent(
      new Event('input', { bubbles: true }),
    );
    flushSync();
    expect(document.getElementById('cron-job-expression')).toBeNull();
    // Reselecting the trigger must not reset Weekly to Daily.
    chooseOption('cron-job-frequency', t('automation.recurringSchedule'));
    expect(
      document.querySelector('.cron-schedule-preview').textContent,
    ).toContain('30 8 * * 1,3');

    inputById('cron-job-prompt').value = 'Check the inbox';
    inputById('cron-job-prompt').dispatchEvent(
      new Event('input', { bubbles: true }),
    );
    flushSync();
    chooseOption('cron-working-project', t('cron.execution.workspace'));
    buttonByText(t('common.save')).click();
    await waitForCondition(() => listCronJobsMock.mock.calls.length === 2);
    expect(createCronJobMock).toHaveBeenCalledWith(
      expect.objectContaining({
        prompt: 'Check the inbox',
        schedule_type: 'cron',
        cron_expression: '30 8 * * 1,3',
      }),
    );

    // The first reload does not list the created job yet. When a later
    // reload does, its submitted values count as saved: nothing is left to
    // save and nothing is written again.
    props.cronRefreshToken += 1;
    await waitForCondition(() =>
      document.querySelector('[data-testid="cron-item-job-created"]'),
    );
    await waitForCondition(() => document.querySelector('.save-status'));
    expect(document.querySelector('.save-status button')).toBeNull();
    expect(createCronJobMock).toHaveBeenCalledOnce();
    expect(updateCronJobMock).not.toHaveBeenCalled();
    expect(toastMock).toHaveBeenCalledExactlyOnceWith(
      expect.objectContaining({
        variant: 'warn',
        autoDismiss: false,
        message: expect.stringContaining(createdJob.id),
      }),
    );
  });

  it('follows consumed Runs through saves and refreshes without overwriting newer edits', async () => {
    let job = cronJob({ remaining_runs: 3 });
    listCronJobsMock.mockImplementation(async () => ({ jobs: [job] }));
    const props = reactiveProps({
      navigation: createStandaloneNavigation([job.id, 'settings']),
      cronRefreshToken: 0,
    });
    mountedComponent = mount(CronView, { target: document.body, props });
    const repeat = () => inputById('cron-job-repeat');
    await waitForCondition(() => document.getElementById('cron-job-repeat'));
    const edit = (field, value) => {
      const input = inputById('cron-job-' + field);
      input.value = value;
      input.dispatchEvent(new Event('input', { bubbles: true }));
      flushSync();
    };

    edit('name', 'Updated');
    job = { ...job, name: 'Updated', prompt: 'Changed in Calendar' };
    updateCronJobMock.mockResolvedValueOnce(job);
    const olderList = Promise.withResolvers();
    listCronJobsMock.mockReturnValueOnce(olderList.promise);
    buttonByText(t('common.save')).click();
    await waitForCondition(() => listCronJobsMock.mock.calls.length === 2);
    const beforeRun = job;
    job = { ...job, remaining_runs: 2 };
    props.cronRefreshToken++;
    await waitForCondition(() => listCronJobsMock.mock.calls.length === 3);
    olderList.resolve({ jobs: [beforeRun] });
    await waitForCondition(() => repeat().value === '2');
    expect(updateCronJobMock.mock.calls[0][0]).toEqual({
      id: job.id,
      name: 'Updated',
    });
    expect(inputById('cron-job-prompt').value).toBe(job.prompt);
    expect(document.querySelector('.save-status button')).toBeNull();

    job = { ...job, prompt: 'Changed again' };
    props.cronRefreshToken++;
    await waitForCondition(
      () => inputById('cron-job-prompt').value === job.prompt,
    );
    expect(document.querySelector('.save-status button')).toBeNull();

    edit('name', 'Renamed');
    job = { ...job, remaining_runs: 1 };
    props.cronRefreshToken++;
    await waitForCondition(() => repeat().value === '1');
    expect(inputById('cron-job-name').value).toBe('Renamed');
    const pending = Promise.withResolvers();
    updateCronJobMock.mockReturnValueOnce(pending.promise);
    buttonByText(t('common.save')).click();
    await waitForCondition(() => updateCronJobMock.mock.calls.length === 2);
    expect(updateCronJobMock.mock.calls[1][0]).not.toHaveProperty('repeat');
    edit('repeat', '4');
    job = { ...job, name: 'Renamed' };
    pending.resolve(job);
    await waitForCondition(() => findButtonByText(t('common.save')));
    expect(repeat().value).toBe('4');
    buttonByText(t('common.save')).click();
    await waitForCondition(() => updateCronJobMock.mock.calls.length === 3);
    expect(updateCronJobMock.mock.calls[2][0].repeat).toBe(4);
  });

  it('keeps a newly selected Agent reusing the old id while the previous save completes', async () => {
    let rename;
    let job = cronJob();
    listCronJobsMock.mockImplementation(async () => ({ jobs: [job] }));
    const pending = Promise.withResolvers();
    updateCronJobMock.mockReturnValueOnce(pending.promise);
    const props = reactiveProps({
      navigation: createStandaloneNavigation([job.id, 'settings']),
      agentsRefreshToken: 0,
      subscribeAgentRenames(listener) {
        rename = listener;
      },
    });
    mountedComponent = mount(CronView, { target: document.body, props });
    await waitForCondition(() => document.getElementById('cron-job-name'));
    const name = inputById('cron-job-name');
    name.value = 'Updated';
    name.dispatchEvent(new Event('input', { bubbles: true }));
    flushSync();
    buttonByText(t('common.save')).click();
    await waitForCondition(() => updateCronJobMock.mock.calls.length === 1);
    rename('agent-beta', 'other');
    rename('agent-alpha', 'agent-beta');
    const roster = [
      { id: 'agent-alpha', name: 'Replacement', created_at: 'new-alpha' },
      { id: 'agent-beta', name: 'Agent Beta', created_at: 'alpha-stamp' },
    ];
    rpcMock.mockImplementation(createAgentListRpcMock(roster));
    props.agentsRefreshToken++;
    await waitForCondition(() =>
      document
        .getElementById('cron-form-agent')
        .textContent.includes('Agent Beta'),
    );
    chooseOption('cron-form-agent', 'Replacement');
    chooseOption('cron-working-project', t('cron.execution.workspace'));
    job = cronJob({ name: 'Updated', agent_id: 'agent-beta' });
    pending.resolve(job);
    await waitForCondition(() => findButtonByText(t('common.save')));
    expect(document.getElementById('cron-form-agent').textContent).toContain(
      'Replacement',
    );
    const refreshed = Promise.withResolvers();
    job = cronJob({ name: 'Updated' });
    updateCronJobMock.mockResolvedValueOnce(job);
    listCronJobsMock.mockReturnValueOnce(refreshed.promise);
    buttonByText(t('common.save')).click();
    await waitForCondition(() => listCronJobsMock.mock.calls.length === 3);
    expect(updateCronJobMock.mock.calls[1][0]).toMatchObject({
      agent_id: 'agent-alpha',
      expected_incarnation: 'new-alpha',
      working_project_id: null,
    });
    rename('agent-beta', 'other');
    rename('agent-alpha', 'agent-beta');
    roster[1].created_at = 'new-alpha';
    props.agentsRefreshToken++;
    job = { ...job, agent_id: 'agent-beta' };
    refreshed.resolve({ jobs: [job] });
    await waitForCondition(() =>
      document.querySelector('.save-status__text--saved'),
    );
    expect(document.getElementById('cron-form-agent').textContent).toContain(
      'Agent Beta',
    );
    expect(listCronJobsMock).toHaveBeenCalledTimes(4);
    name.value = 'Changed again';
    name.dispatchEvent(new Event('input', { bubbles: true }));
    flushSync();
    buttonByText(t('common.save')).click();
    await waitForCondition(() => updateCronJobMock.mock.calls.length === 3);
    expect(updateCronJobMock.mock.calls[2][0]).not.toHaveProperty('agent_id');
  });

  it('keeps once run_at and session_id when saving another field', async () => {
    const storedRunAt = '2026-05-14T10:00:00+00:00';

    listCronJobsMock.mockResolvedValue({
      jobs: [
        cronJob({
          id: 'job-once',
          schedule_type: 'once',
          cron_expression: null,
          run_at: storedRunAt,
          remaining_runs: 1,
          session_id: 'session-preserve',
        }),
      ],
    });

    mountView({
      navigation: createStandaloneNavigation(['job-once', 'settings']),
    });

    // The single job auto-selects, so its edit form is already rendered.
    await waitForCondition(() => document.getElementById('cron-job-run-at'));
    const runAtInput = inputById('cron-job-run-at');
    expect(runAtInput.value.length).toBeGreaterThan(0);
    // Only a repeating schedule can check before each Run.
    expect(document.getElementById('cron-job-watch')).toBeNull();

    inputById('cron-job-prompt').value = 'Updated once prompt';
    inputById('cron-job-prompt').dispatchEvent(
      new Event('input', { bubbles: true }),
    );
    flushSync();
    buttonByText(t('common.save')).click();

    await waitForCondition(() => updateCronJobMock.mock.calls.length === 1);
    expect(updateCronJobMock).toHaveBeenCalledWith({
      id: 'job-once',
      prompt: 'Updated once prompt',
    });
  });

  it('adopts a Once time shifted out of a DST gap without losing a newer edit', async () => {
    let job = cronJob({
      schedule_type: 'once',
      cron_expression: null,
      run_at: '2027-03-28T00:30:00+00:00',
      remaining_runs: 1,
    });
    listCronJobsMock.mockImplementation(async () => ({
      jobs: [job],
      system_timezone: 'Europe/Berlin',
    }));
    mountView({
      navigation: createStandaloneNavigation([job.id, 'settings']),
    });
    const id = 'cron-job-run-at-time';
    await waitForCondition(() => document.getElementById(id));
    const editTime = (value) => {
      const input = inputById(id);
      input.value = value;
      input.dispatchEvent(new Event('input', { bubbles: true }));
      input.dispatchEvent(new Event('blur'));
      flushSync();
    };
    editTime('02:30');
    job = { ...job, run_at: '2027-03-28T01:30:00+00:00' };
    updateCronJobMock.mockResolvedValueOnce(job);
    buttonByText(t('common.save')).click();
    await waitForCondition(() => listCronJobsMock.mock.calls.length === 2);
    expect(updateCronJobMock.mock.calls[0][0].run_at).toBe('2027-03-28T02:30');
    expect(inputById(id).value).toContain('3:30');
    expect(document.querySelector('.save-status button')).toBeNull();

    const pending = Promise.withResolvers();
    updateCronJobMock.mockReturnValueOnce(pending.promise);
    editTime('02:45');
    buttonByText(t('common.save')).click();
    await waitForCondition(() => updateCronJobMock.mock.calls.length === 2);
    editTime('04:00');
    job = { ...job, run_at: '2027-03-28T01:45:00+00:00' };
    pending.resolve(job);
    await waitForCondition(() => findButtonByText(t('common.save')));
    expect(inputById(id).value).toContain('4:00');
  });

  it('uses the Automation timezone for a Once time entered before its date', async () => {
    vi.useFakeTimers({ toFake: ['Date'] });
    vi.setSystemTime(new Date('2027-01-01T23:30:00Z'));
    const job = cronJob();
    listCronJobsMock.mockResolvedValue({
      jobs: [job],
      system_timezone: 'Europe/Berlin',
    });
    mountView({ navigation: createStandaloneNavigation([job.id, 'settings']) });
    await waitForCondition(() => document.getElementById('cron-job-frequency'));
    chooseOption('cron-job-frequency', t('cron.frequency.once'));
    const time = inputById('cron-job-run-at-time');
    time.value = '10:30';
    time.dispatchEvent(new Event('input', { bubbles: true }));
    flushSync();
    buttonByText(t('common.save')).click();
    await waitForCondition(() => updateCronJobMock.mock.calls.length === 1);
    expect(updateCronJobMock).toHaveBeenCalledWith({
      id: job.id,
      schedule_type: 'once',
      run_at: '2027-01-02T10:30',
      repeat: 1,
    });
  });

  it('retries a partial event catalog without losing the binding or treating a preview cap as missing events', async () => {
    const stored = cronJob({
      id: 'job-event',
      schedule_type: 'event',
      event_id: 'evt-1',
      event_title: 'Team review',
      event_edge: 'start',
      event_offset_minutes: -30,
    });
    listCronJobsMock.mockResolvedValue({ jobs: [stored] });
    const fallback = createAgentListRpcMock();
    const available = { id: 'evt-2', title: 'Workshop' };
    const read = vi
      .fn()
      .mockResolvedValueOnce({
        events: [available],
        calendar_incomplete_reason: 'storage',
      })
      .mockResolvedValue({
        events: [available, { id: 'evt-1', title: 'Updated review' }],
        calendar_incomplete_reason: 'limit',
      });
    rpcMock.mockImplementation((method) =>
      method === 'calendar.window' ? read() : fallback(method),
    );
    mountView({
      navigation: createStandaloneNavigation(['job-event', 'settings']),
    });
    const warning = () =>
      document.querySelector('.banner--warn[role="status"]');
    await waitForCondition(warning);
    const event = document.getElementById('cron-job-event');
    expect(event.textContent).toContain(stored.event_title);
    event.click();
    flushSync();
    expect(
      document.getElementById('cron-job-event-listbox').textContent,
    ).toContain(available.title);
    event.click();
    flushSync();
    warning().querySelector('button').click();
    await waitForCondition(() => event.textContent.includes('Updated review'));
    expect(warning()).toBeNull();
    expect(updateCronJobMock).not.toHaveBeenCalled();
  });

  it('names the event of an event job and saves only its timing', async () => {
    let stored = cronJob({
      id: 'job-event',
      schedule_type: 'event',
      cron_expression: null,
      event_id: 'evt-1',
      event_title: 'Team review',
      event_edge: 'start',
      event_offset_minutes: -30,
    });
    listCronJobsMock.mockImplementation(async () => ({ jobs: [stored] }));
    updateCronJobMock.mockImplementation(async () => {
      // The Calendar changed the location while we were editing the time.
      stored = {
        ...stored,
        event_offset_minutes: -60,
        working_project_id: 'elsewhere',
      };
      return stored;
    });

    mountView({
      navigation: createStandaloneNavigation(['job-event', 'settings']),
    });

    await waitForCondition(() => document.getElementById('cron-job-event'));
    expect(document.querySelector('.cron-summary').textContent).toContain(
      'Event: Team review — 30 minutes before start',
    );
    expect(document.getElementById('cron-job-event').textContent).toContain(
      'Team review',
    );
    // The event's occurrences repeat the job: no frequency and no repeat limit.
    expect(document.getElementById('cron-job-frequency')).toBeTruthy();
    expect(document.getElementById('cron-job-repeat')).toBeNull();

    inputById('cron-job-event-amount').value = '60';
    inputById('cron-job-event-amount').dispatchEvent(
      new Event('input', { bubbles: true }),
    );
    flushSync();
    buttonByText(t('common.save')).click();

    await waitForCondition(() => updateCronJobMock.mock.calls.length === 1);
    expect(updateCronJobMock).toHaveBeenCalledWith({
      id: 'job-event',
      event_time: 'start - 60m',
    });
    await waitForCondition(() =>
      document
        .getElementById('cron-working-project')
        .textContent.includes('elsewhere'),
    );
    expect(document.querySelector('.save-status button')).toBeNull();
  });

  it('keeps uncertain delivery visible on a completed job and retries without rerunning it', async () => {
    listCronJobsMock.mockResolvedValue({
      jobs: [
        cronJob({
          id: 'job-done',
          status: 'completed',
          delivery_progress: {
            waiting: 1,
            uncertain: 1,
            error: 'Unknown delivery',
          },
          unread_alert: {
            message: 'Delivery could not be confirmed.',
            at: '2026-05-14T10:06:00.000000Z',
            kind: 'delivery',
          },
        }),
      ],
    });
    mountView({
      navigation: createStandaloneNavigation(['job-done', 'settings']),
    });
    await waitForCondition(() =>
      document.querySelector('[data-testid="cron-delivery-progress"]'),
    );
    // The unread alert shows on the job's row and in its view until marked read.
    expect(
      document
        .querySelector('[data-testid="cron-item-alert-job-done"]')
        .getAttribute('aria-label'),
    ).toBe(t('cron.alert.unread'));
    expect(
      document.querySelector('[data-testid="cron-unread-alert"]').textContent,
    ).toContain('Delivery could not be confirmed.');
    const banner = document.querySelector(
      '[data-testid="cron-delivery-progress"]',
    );
    expect(banner.textContent).toContain(t('cron.delivery.uncertain'));
    banner.querySelector('button').click();
    await waitForCondition(() => retryCronDeliveryMock.mock.calls.length === 1);
    expect(retryCronDeliveryMock).toHaveBeenCalledWith('job-done');
    expect(enableCronJobMock).not.toHaveBeenCalled();
    expect(updateCronJobMock).not.toHaveBeenCalled();

    const alert = () =>
      document.querySelector('[data-testid="cron-unread-alert"] button');
    await waitForCondition(() => !alert().disabled);
    alert().click();
    await waitForCondition(() =>
      rpcMock.mock.calls.some(([method]) => method === 'automation.mark_read'),
    );
    expect(rpcMock).toHaveBeenCalledWith('automation.mark_read', {
      id: 'job-done',
      alert_at: '2026-05-14T10:06:00.000000Z',
    });
  });

  it('explicitly repairs a completed Once job’s platform-blocked delivery without changing its job or uncertain messages', async () => {
    const agentChannels = [
      {
        id: 'new-chat',
        platform: 'telegram',
        agent_id: 'agent-alpha',
        allowed_chat_ids: ['42'],
      },
      { id: 'other-agent', platform: 'discord', agent_id: 'agent-beta' },
    ];
    rpcMock.mockImplementation(
      createAgentListRpcMock(defaultAgents(), agentChannels),
    );
    listCronJobsMock.mockResolvedValue({
      jobs: [
        cronJob({
          id: 'done-once',
          status: 'completed',
          schedule_type: 'once',
          run_at: '2026-05-14T10:00:00+00:00',
          remaining_runs: 0,
          delivery: {
            kind: 'chat',
            channel_id: 'old-chat',
            platform_target: 'old-recipient',
          },
          delivery_progress: { waiting: 3, uncertain: 1, platform_blocked: 2 },
        }),
      ],
    });
    retryCronDeliveryMock
      .mockRejectedValueOnce(new Error('Channel changed again'))
      .mockResolvedValue({ rebound_notifications: 2 });
    mountView({
      navigation: createStandaloneNavigation(['done-once', 'settings']),
    });
    await waitForCondition(() =>
      findButtonByText(t('cron.delivery.chooseTarget')),
    );
    buttonByText(t('cron.delivery.chooseTarget')).click();
    flushSync();
    await waitForCondition(() =>
      document.getElementById('cron-delivery-retry-channel'),
    );
    // Re-read the current Channels when choosing a destination, rather than
    // reusing the catalog captured when the Automations view mounted.
    expect(
      rpcMock.mock.calls.filter(([method]) => method === 'channel.list'),
    ).toHaveLength(2);
    expect(inputById('cron-delivery-retry-chat').value).toBe('');
    expect(buttonByText(t('cron.delivery.rebind')).disabled).toBe(true);
    document.getElementById('cron-delivery-retry-channel').click();
    flushSync();
    expect(
      [...document.querySelectorAll('.dropdown-option')].map((option) =>
        option.textContent.trim(),
      ),
    ).toEqual(['new-chat · Telegram']);
    document.querySelector('.dropdown-option').click();
    flushSync();
    for (const [id, value] of [
      ['cron-delivery-retry-chat', '42'],
      ['cron-delivery-retry-thread', '7'],
    ]) {
      inputById(id).value = value;
      inputById(id).dispatchEvent(new Event('input', { bubbles: true }));
    }
    flushSync();
    buttonByText(t('cron.delivery.rebind')).click();
    await waitForCondition(() =>
      document.querySelector('#cron-delivery-retry-form [role="alert"]'),
    );
    expect(inputById('cron-delivery-retry-chat').value).toBe('42');
    buttonByText(t('cron.delivery.rebind')).click();
    await waitForCondition(
      () => !document.getElementById('cron-delivery-retry-form'),
    );
    expect(retryCronDeliveryMock).toHaveBeenLastCalledWith('done-once', {
      delivery: {
        kind: 'chat',
        channel_id: 'new-chat',
        platform: 'telegram',
        platform_target: '42',
        thread_id: '7',
      },
    });
    expect(toastMock).toHaveBeenCalledWith(
      expect.objectContaining({
        title: t('cron.delivery.rebound', { count: 2 }),
      }),
    );
    expect(updateCronJobMock).not.toHaveBeenCalled();
    expect(enableCronJobMock).not.toHaveBeenCalled();
  });

  it('shows a silent Run and the last answer and delivers to a chat of the Agent', async () => {
    rpcMock.mockImplementation(
      createAgentListRpcMock(defaultAgents(), [
        {
          id: 'tg-alpha',
          platform: 'telegram',
          agent_id: 'agent-alpha',
          allowed_chat_ids: ['42'],
        },
        { id: 'tg-beta', platform: 'telegram', agent_id: 'agent-beta' },
      ]),
    );
    listCronJobsMock.mockResolvedValue({
      jobs: [
        cronJob({
          id: 'job-app',
          notification_policy: 'all',
          delivery: { kind: 'app' },
          last_run_silent: true,
          last_result: {
            text: 'Two new mails.',
            at: '2026-05-14T09:35:00+00:00',
            run_id: 'run-earlier',
          },
        }),
      ],
    });
    mountView({
      navigation: createStandaloneNavigation(['job-app', 'settings']),
    });
    await waitForCondition(() => document.getElementById('cron-job-delivery'));

    // The latest Run had nothing to report; the answer before it stays.
    expect(document.querySelector('.cron-summary').textContent).toContain(
      t('cron.outcome.silent'),
    );
    expect(
      document.querySelector('.cron-last-answer__text').textContent.trim(),
    ).toBe('Two new mails.');
    expect(document.getElementById('cron-job-delivery').textContent).toContain(
      t('cron.deliveryKind.app'),
    );

    // A chat offers only the Agent's own Channel and preselects it.
    chooseOption('cron-job-delivery', t('cron.deliveryKind.chat'));
    document.getElementById('cron-job-delivery-channel').click();
    flushSync();
    const channelOptions = [
      ...document.querySelectorAll('.dropdown-option'),
    ].map((option) => option.textContent.trim());
    expect(channelOptions).toEqual(['tg-alpha · Telegram']);
    document.getElementById('cron-job-delivery-channel').click();
    flushSync();

    buttonByText(t('common.save')).click();
    await waitForCondition(() =>
      document.body.textContent.includes(t('cron.errors.chatDelivery')),
    );
    expect(updateCronJobMock).not.toHaveBeenCalled();

    expect(
      [...document.querySelectorAll('#cron-job-delivery-chats option')].map(
        (option) => option.value,
      ),
    ).toEqual(['42']);
    inputById('cron-job-delivery-chat').value = '42';
    inputById('cron-job-delivery-chat').dispatchEvent(
      new Event('input', { bubbles: true }),
    );
    flushSync();
    buttonByText(t('common.save')).click();
    await waitForCondition(() => updateCronJobMock.mock.calls.length === 1);
    expect(updateCronJobMock).toHaveBeenCalledWith(
      expect.objectContaining({
        id: 'job-app',
        delivery: {
          kind: 'chat',
          channel_id: 'tg-alpha',
          platform: 'telegram',
          platform_target: '42',
        },
      }),
    );
  });

  it.each([undefined, 'telegram'])(
    'keeps a %s delivery binding on unrelated edits and requires an explicit new chat for a changed platform',
    async (platform) => {
      const job = cronJob({
        id: 'job-bound',
        delivery: {
          kind: 'chat',
          channel_id: 'chat',
          platform_target: '42',
          ...(platform ? { platform } : {}),
        },
      });
      rpcMock.mockImplementation(
        createAgentListRpcMock(defaultAgents(), [
          { id: 'chat', platform: 'discord', agent_id: 'agent-alpha' },
        ]),
      );
      listCronJobsMock.mockImplementation(async () => ({ jobs: [job] }));
      updateCronJobMock.mockImplementation(async (patch) => {
        Object.assign(job, patch);
        return job;
      });
      mountView({
        navigation: createStandaloneNavigation(['job-bound', 'settings']),
      });
      await waitForCondition(() =>
        document.getElementById('cron-job-delivery-channel'),
      );
      inputById('cron-job-prompt').value = 'Changed prompt';
      inputById('cron-job-prompt').dispatchEvent(
        new Event('input', { bubbles: true }),
      );
      flushSync();
      buttonByText(t('common.save')).click();
      await waitForCondition(
        () =>
          listCronJobsMock.mock.calls.length === 2 &&
          document
            .querySelector('.cron-detail-footer')
            .textContent.includes(t('common.saved')),
      );
      expect(updateCronJobMock.mock.calls[0][0]).not.toHaveProperty('delivery');
      chooseOption('cron-job-delivery-channel', 'chat');
      expect(inputById('cron-job-delivery-chat').value).toBe('');
      buttonByText(t('common.save')).click();
      await waitForCondition(() =>
        document.body.textContent.includes(t('cron.errors.chatDelivery')),
      );
      expect(updateCronJobMock).toHaveBeenCalledTimes(1);
      inputById('cron-job-delivery-chat').value = '84';
      inputById('cron-job-delivery-chat').dispatchEvent(
        new Event('input', { bubbles: true }),
      );
      flushSync();
      buttonByText(t('common.save')).click();
      await waitForCondition(() => updateCronJobMock.mock.calls.length === 2);
      expect(updateCronJobMock.mock.calls[1][0].delivery).toEqual({
        kind: 'chat',
        channel_id: 'chat',
        platform: 'discord',
        platform_target: '84',
      });
    },
  );

  it('runs a job on each new email to an email Channel of its Agent', async () => {
    rpcMock.mockImplementation(
      createAgentListRpcMock(defaultAgents(), [
        { id: 'mail-alpha', platform: 'email', agent_id: 'agent-alpha' },
        { id: 'tg-alpha', platform: 'telegram', agent_id: 'agent-alpha' },
        { id: 'mail-beta', platform: 'email', agent_id: 'agent-beta' },
      ]),
    );
    listCronJobsMock.mockResolvedValue({ jobs: [cronJob({ id: 'job-app' })] });
    mountView({
      navigation: createStandaloneNavigation(['job-app', 'settings']),
    });
    await waitForCondition(() => document.getElementById('cron-job-frequency'));

    // Only the Agent's own email Channel is offered, and it is preselected.
    chooseOption('cron-job-frequency', t('cron.frequency.email'));
    document.getElementById('cron-job-email-channel').click();
    flushSync();
    const channelOptions = [
      ...document.querySelectorAll('.dropdown-option'),
    ].map((option) => option.textContent.trim());
    expect(channelOptions).toEqual(['mail-alpha']);
    document.getElementById('cron-job-email-channel').click();
    flushSync();

    inputById('cron-job-email-senders').value =
      'Ann@example.com, ann@example.com, @partner.org';
    inputById('cron-job-email-senders').dispatchEvent(
      new Event('input', { bubbles: true }),
    );
    flushSync();
    const saved = cronJob({
      id: 'job-app',
      schedule_type: 'email',
      cron_expression: null,
      email: {
        channel_id: 'mail-alpha',
        senders: ['ann@example.com', '@partner.org'],
      },
    });
    listCronJobsMock.mockResolvedValue({ jobs: [saved] });
    updateCronJobMock.mockResolvedValueOnce(saved);
    buttonByText(t('common.save')).click();
    await waitForCondition(() => updateCronJobMock.mock.calls.length === 1);
    expect(updateCronJobMock).toHaveBeenCalledWith(
      expect.objectContaining({
        id: 'job-app',
        schedule_type: 'email',
        trigger_base: { email: null },
        email: {
          channel_id: 'mail-alpha',
          senders: ['Ann@example.com', 'ann@example.com', '@partner.org'],
        },
      }),
    );
    expect(updateCronJobMock.mock.calls[0][0]).not.toHaveProperty(
      'cron_expression',
    );
    await waitForCondition(() =>
      document.querySelector('.save-status__text--saved'),
    );
    expect(inputById('cron-job-email-senders').value).toBe(
      'ann@example.com, @partner.org',
    );
  });

  it('offers no chat delivery to a job of a Project Agent', async () => {
    listCronJobsMock.mockResolvedValue({
      jobs: [
        cronJob({
          id: 'job-project',
          agent_id: 'builder',
          project_id: 'vbot',
          target: 'builder@vbot',
          notification_policy: 'all',
          delivery: { kind: 'app' },
        }),
      ],
    });
    mountView({
      navigation: createStandaloneNavigation(['job-project', 'settings']),
    });
    await waitForCondition(() => document.getElementById('cron-job-delivery'));
    document.getElementById('cron-job-delivery').click();
    flushSync();
    const kinds = [...document.querySelectorAll('.dropdown-option')].map(
      (option) => option.textContent.trim(),
    );
    expect(kinds).toEqual([
      t('cron.deliveryKind.app'),
      t('cron.deliveryKind.none'),
    ]);
  });

  it('checks a web page before each Run and shows its last check and change', async () => {
    listCronJobsMock.mockResolvedValue({
      jobs: [
        cronJob({
          id: 'job-watch',
          last_outcome: null,
          last_completed_at: null,
          last_run_id: null,
          last_checked_at: '2026-05-14T10:00:00+00:00',
          last_changed_at: '2026-05-14T09:00:00+00:00',
          last_check_error: 'The watched URL answered HTTP 503',
        }),
      ],
    });
    mountView({
      navigation: createStandaloneNavigation(['job-watch', 'settings']),
    });
    await waitForCondition(() => document.getElementById('cron-job-watch'));

    // Without a watch, failed checks say nothing about the job.
    expect(
      document.querySelector('[data-testid="cron-check-error"]'),
    ).toBeNull();
    expect(document.getElementById('cron-job-watch-target')).toBeNull();

    chooseOption('cron-job-watch', t('cron.watchKind.url'));
    inputById('cron-job-watch-target').value = 'example.com/status';
    inputById('cron-job-watch-target').dispatchEvent(
      new Event('input', { bubbles: true }),
    );
    flushSync();
    buttonByText(t('common.save')).click();
    await waitForCondition(() =>
      document.body.textContent.includes(t('cron.errors.watch')),
    );
    expect(updateCronJobMock).not.toHaveBeenCalled();

    inputById('cron-job-watch-target').value = 'https://example.com/status';
    inputById('cron-job-watch-target').dispatchEvent(
      new Event('input', { bubbles: true }),
    );
    flushSync();
    listCronJobsMock.mockResolvedValue({
      jobs: [
        cronJob({
          id: 'job-watch',
          last_outcome: null,
          last_completed_at: null,
          last_run_id: null,
          watch: { url: 'https://example.com/status' },
          last_checked_at: '2026-05-14T10:00:00+00:00',
          last_changed_at: '2026-05-14T09:00:00+00:00',
          last_check_error: 'The watched URL answered HTTP 503',
        }),
      ],
    });
    buttonByText(t('common.save')).click();
    await waitForCondition(() => updateCronJobMock.mock.calls.length === 1);
    expect(updateCronJobMock).toHaveBeenCalledWith(
      expect.objectContaining({
        id: 'job-watch',
        watch: { url: 'https://example.com/status' },
      }),
    );

    await waitForCondition(() => listCronJobsMock.mock.calls.length === 2);
    await waitForCondition(() =>
      document.querySelector('[data-testid="cron-check-error"]'),
    );
    expect(
      document.querySelector('[data-testid="cron-check-error"]').textContent,
    ).toContain('The watched URL answered HTTP 503');
    const details = document.querySelector('.cron-execution-grid').textContent;
    expect(details).toContain(t('cron.detail.lastCheck'));
    expect(details).toContain(t('cron.detail.lastChange'));
    expect(document.querySelector('.cron-summary').textContent).toContain(
      t('cron.detail.waitingForChange'),
    );

    // The row's details card names the check and how the last one went.
    document.querySelector('[data-testid="cron-item-job-watch"]').focus();
    flushSync();
    const cardRows = Object.fromEntries(
      [...document.getElementById('app-tooltip').querySelectorAll('dt')].map(
        (term) => [term.textContent, term.nextElementSibling],
      ),
    );
    expect(cardRows[t('cron.card.watch')].textContent).toBe(
      `https://example.com/status${t('cron.watchRuns.onChange')}`,
    );
    expect(
      cardRows[t('cron.detail.lastCheck')].querySelector('.app-tooltip__note')
        .textContent,
    ).toBe(
      t('cron.card.checkFailed', {
        error: 'The watched URL answered HTTP 503',
      }),
    );
    expect(cardRows[t('cron.detail.lastCheck')].classList).toContain(
      'app-tooltip__value--danger',
    );
  });

  it("shows a webhook job's URL and reveals and replaces its secret", async () => {
    vi.useFakeTimers({ toFake: ['Date'] });
    vi.setSystemTime(new Date('2026-05-14T12:00:00Z'));
    const hookJob = cronJob({
      id: 'job-hook',
      name: 'Triage issues',
      schedule_type: 'webhook',
      cron_expression: null,
      next_fire_at: null,
      last_outcome: null,
      last_completed_at: null,
      last_run_id: null,
      webhook: {
        url: 'http://127.0.0.1:8765/api/hooks/job-hook',
        path: '/api/hooks/job-hook',
        reach: 'computer',
        last_received_at: '2026-05-14T10:00:00+00:00',
        waiting: 2,
        dropped: 0,
      },
    });
    listCronJobsMock.mockResolvedValue({
      jobs: [hookJob],
      system_timezone: 'UTC',
    });
    const secrets = ['vbw_first', 'vbw_second'];
    rpcMock.mockImplementation(async (method, params) => {
      if (method === 'automation.secret') {
        expect(params).toEqual({ id: 'job-hook' });
        return { secret: secrets[0], webhook: hookJob.webhook };
      }
      if (method === 'automation.rotate_secret') {
        secrets.shift();
        return { secret: secrets[0], webhook: hookJob.webhook };
      }
      return createAgentListRpcMock()(method);
    });
    const navigation = createStandaloneNavigation(['job-hook', 'settings']);
    mountView({ navigation });
    await waitForCondition(() =>
      document.querySelector('[data-testid="cron-webhook-url"]'),
    );

    // A webhook job keeps no time and checks nothing; its request starts it.
    expect(navigation.place).toEqual(['job-hook', 'settings']);
    expect(document.getElementById('cron-job-frequency')).toBeTruthy();
    expect(document.getElementById('cron-job-watch')).toBeNull();
    expect(document.querySelector('.cron-summary').textContent).toContain(
      t('cron.detail.nextRequest'),
    );
    expect(
      document.querySelector('[data-testid="cron-webhook-url"]').textContent,
    ).toBe('http://127.0.0.1:8765/api/hooks/job-hook');
    expect(
      document.querySelector('[data-testid="cron-webhook-reach"]').textContent,
    ).toContain(t('cron.webhook.reach.computer'));
    expect(
      document.querySelector('[data-testid="cron-webhook-requests"]')
        .textContent,
    ).toContain(t('cron.webhook.waitingMany', { count: 2 }));

    // The secret stays hidden until the user asks for it.
    const secretText = () =>
      document.querySelector('[data-testid="cron-webhook-secret"]').textContent;
    expect(secretText()).not.toContain('vbw_');
    buttonByText(t('cron.webhook.showSecret')).click();
    await waitForCondition(() => secretText() === 'vbw_first');

    buttonByText(t('cron.webhook.rotate')).click();
    flushSync();
    confirmDialog(t('cron.webhook.rotateConfirmLabel'));
    await waitForCondition(() => secretText() === 'vbw_second');
    expect(rpcMock).toHaveBeenCalledWith('automation.rotate_secret', {
      id: 'job-hook',
    });
    expect(toastMock).toHaveBeenCalledWith(
      expect.objectContaining({ title: t('cron.webhook.rotated') }),
    );
    expect(updateCronJobMock).not.toHaveBeenCalled();
  });

  it('keeps unsaved edits on reselecting the row and saves them before switching jobs', async () => {
    const jobs = [cronJob({ id: 'job-one' }), cronJob({ id: 'job-two' })];
    listCronJobsMock.mockResolvedValue({
      jobs,
    });
    updateCronJobMock.mockImplementation(async ({ id, prompt }) => {
      jobs.find((job) => job.id === id).prompt = prompt;
      return { ok: true };
    });
    // Like the App's navigator, the handle saves pending edits before a step.
    const coordinator = createAutosaveCoordinator();
    const navigation = gatedNavigation(coordinator, ['job-one', 'settings']);
    mountedComponent = mount(AutosaveContextHost, {
      target: document.body,
      props: {
        component: CronView,
        coordinator,
        componentProps: { onToast: toastMock, navigation },
      },
    });
    flushSync();
    await waitForCondition(() => document.getElementById('cron-job-prompt'));

    inputById('cron-job-prompt').value = 'Unsaved draft';
    inputById('cron-job-prompt').dispatchEvent(
      new Event('input', { bubbles: true }),
    );
    flushSync();
    buttonByTestId('cron-item-job-one').click();
    flushSync();
    expect(inputById('cron-job-prompt').value).toBe('Unsaved draft');
    expect(document.body.querySelector('.modal-footer')).toBeNull();
    expect(updateCronJobMock).not.toHaveBeenCalled();

    buttonByTestId('cron-item-job-two').click();
    flushSync();

    await waitForCondition(() => updateCronJobMock.mock.calls.length === 1);
    await waitForCondition(() =>
      document.querySelector('#cron-detail-panel-runs'),
    );
    expect(updateCronJobMock).toHaveBeenCalledWith(
      expect.objectContaining({ id: 'job-one', prompt: 'Unsaved draft' }),
    );
    expect(navigation.place).toEqual(['job-two']);
    expect(document.querySelector('[role="dialog"]')).toBeNull();

    // Leaving while a save finishes in the background must not let the
    // response select its old job or overwrite the new job's form.
    await navigation.navigate(['job-two', 'settings']);
    flushSync();
    const pending = Promise.withResolvers();
    updateCronJobMock.mockReturnValueOnce(pending.promise);
    const name = inputById('cron-job-name');
    name.value = 'Saving in background';
    name.dispatchEvent(new Event('input', { bubbles: true }));
    flushSync();
    buttonByText(t('common.save')).click();
    await waitForCondition(() => updateCronJobMock.mock.calls.length === 2);
    coordinator.releaseRunningSaves();
    await navigation.navigate(['job-one', 'settings']);
    flushSync();
    jobs[1].name = 'Saving in background';
    pending.resolve(jobs[1]);
    await waitForCondition(() => !coordinator.hasPending());
    expect(
      buttonByTestId('cron-item-job-one').getAttribute('aria-current'),
    ).toBe('page');
    expect(inputById('cron-job-prompt').value).toBe('Unsaved draft');
  });

  it('keeps a linked Automation through failed and incomplete reads until Retry recovers it', async () => {
    const navigation = createStandaloneNavigation(['job-missing', 'settings']);
    listCronJobsMock
      .mockRejectedValueOnce(new Error('server unavailable'))
      .mockResolvedValueOnce({ jobs: [], catalog_incomplete: true })
      .mockResolvedValueOnce({ jobs: [cronJob()], catalog_incomplete: true })
      .mockResolvedValueOnce({
        jobs: [cronJob(), cronJob({ id: 'job-missing' })],
      });
    mountView({ navigation });

    await waitForCondition(() => document.querySelector('.cron-load-error'));

    expect(document.body.textContent).toContain('server unavailable');
    expect(document.querySelector('.cron-list-scroll .empty-state')).toBeNull();

    buttonByText(t('common.retry')).click();
    const warning = () =>
      document.querySelector('.cron-list-scroll .banner--warn');
    await waitForCondition(warning);
    expect(document.querySelector('.cron-list-scroll .empty-state')).toBeNull();
    expect(document.querySelector('.cron-dashboard')).toBeNull();

    buttonByText(t('common.retry')).click();
    await waitForCondition(() =>
      document.querySelector('[data-testid="cron-item-job-default"]'),
    );
    expect(warning()).toBeTruthy();
    expect(navigation.place).toEqual(['job-missing', 'settings']);
    buttonByText(t('common.retry')).click();
    await waitForCondition(() =>
      document.querySelector('[data-testid="cron-toggle-job-missing"]'),
    );
    expect(warning()).toBeNull();
  });

  it('defers transport failures to the global outage notice while offline', async () => {
    rpcMock.mockRejectedValue(new Error('agent transport unavailable'));
    listCronJobsMock.mockRejectedValue(new Error('cron transport unavailable'));

    mountView({ serverUnavailable: true });

    await waitForCondition(() =>
      document.querySelector('.cron-list-scroll .empty-state'),
    );

    expect(
      document.querySelector('.cron-list-scroll .empty-state'),
    ).toBeTruthy();
    expect(document.querySelector('.cron-load-error')).toBeNull();
    expect(document.querySelector('.cron-list-state--warn')).toBeNull();
  });

  it('shows execution health and disables toggling terminal history', async () => {
    listCronJobsMock.mockResolvedValue({
      jobs: [
        cronJob({
          id: 'job-completed',
          status: 'completed',
          last_outcome: 'success',
          last_error: 'Outcome recovered after restart',
        }),
      ],
    });
    mountView({
      navigation: createStandaloneNavigation(['job-completed', 'settings']),
    });

    await waitForCondition(() =>
      document.querySelector('[data-testid="cron-delete-job-completed"]'),
    );

    expect(document.querySelector('.detail-btns .chip.neutral')).toBeTruthy();
    expect(document.body.textContent).toContain('run-default');
    expect(document.body.textContent).toContain(
      'Outcome recovered after restart',
    );
    expect(
      document.querySelector('[data-testid="cron-toggle-job-completed"]'),
    ).toBeNull();
    expect(inputById('cron-job-prompt').disabled).toBe(true);
    expect(inputById('cron-job-name').disabled).toBe(true);
    expect(inputById('cron-job-frequency').disabled).toBe(true);
    expect(inputById('cron-job-delivery').disabled).toBe(true);
    chooseOption('cron-notification-policy', t('notifications.muted'));
    buttonByText(t('common.save')).click();
    await waitForCondition(() => updateCronJobMock.mock.calls.length === 1);
    expect(updateCronJobMock).toHaveBeenCalledWith({
      id: 'job-completed',
      notification_policy: 'muted',
    });
  });

  it('deletes a job only after confirming the dialog', async () => {
    listCronJobsMock.mockResolvedValue({
      jobs: [cronJob({ id: 'job-delete', status: 'active' })],
    });

    mountView({
      navigation: createStandaloneNavigation(['job-delete', 'settings']),
    });

    await waitForCondition(() =>
      document.querySelector('[data-testid="cron-delete-job-delete"]'),
    );

    // The detail action opens the shared ConfirmDialog; nothing is deleted
    // until the user confirms.
    buttonByTestId('cron-delete-job-delete').click();
    flushSync();
    confirmDialog(t('common.cancel'));
    flushSync();
    expect(deleteCronJobMock).not.toHaveBeenCalled();
    expect(document.body.querySelector('.modal-footer')).toBeNull();

    buttonByTestId('cron-delete-job-delete').click();
    flushSync();
    confirmDialog(t('common.delete'));

    await waitForCondition(() => deleteCronJobMock.mock.calls.length === 1);
    expect(deleteCronJobMock).toHaveBeenCalledWith('job-delete');
  });
});

// A standalone navigation handle whose steps pass an autosave gate first, as
// the App's navigator does.
function gatedNavigation(coordinator, initialPlace = []) {
  const inner = createStandaloneNavigation(initialPlace);
  const gated =
    (move) =>
    async (...args) =>
      (await coordinator.flushPending()) ? move(...args) : false;
  return {
    active: true,
    get place() {
      return inner.place;
    },
    get extra() {
      return inner.extra;
    },
    get origin() {
      return inner.origin;
    },
    get revision() {
      return inner.revision;
    },
    navigate: gated(inner.navigate),
    replace: inner.replace,
    up: gated(inner.up),
  };
}

// Clicks a button in the open ConfirmDialog by its label.
function confirmDialog(label) {
  const footer = document.body.querySelector('.modal-footer');
  expect(footer, 'confirm dialog not open').toBeTruthy();
  const button = Array.from(footer.querySelectorAll('button')).find((item) =>
    item.textContent.trim().startsWith(label),
  );
  expect(button, `confirm button not found: ${label}`).toBeTruthy();
  button.click();
}

function createAgentListRpcMock(agents = defaultAgents(), channels = []) {
  return async (method) => {
    if (method === 'automation.mark_read') return { marked_read: 0 };
    if (method === 'automation.runs' || method === 'automation.recent_runs')
      return { runs: [], next_before: null };
    if (method === 'automation.overview') return emptyOverview();
    if (method === 'statistics.report') return { runs: { by_origin: [] } };
    if (method === 'agent.list') {
      return { agents };
    }
    if (method === 'channel.list') {
      return { channels };
    }

    throw new Error(`Unexpected RPC method: ${method}`);
  };
}

function emptyOverview() {
  const now = new Date().toISOString();
  const counts = {
    runs: 0,
    completed: 0,
    failed: 0,
    interrupted: 0,
    cancelled: 0,
    avg_duration_ms: null,
  };
  return {
    now,
    summary: { day: counts, week: counts, running: 0 },
    timeline: { since: now, until: now, runs: [], fires: [] },
    upcoming: { until: now, days: [], incomplete: false },
  };
}

// Opens the dropdown with this id and picks the option with this label.
function chooseOption(id, label) {
  document.getElementById(id).click();
  flushSync();
  const option = [...document.querySelectorAll('[role="option"]')].find(
    (item) => item.textContent.trim().startsWith(label),
  );
  expect(option, `option not found: ${label}`).toBeTruthy();
  option.click();
  flushSync();
}

function defaultAgents() {
  return [
    {
      id: 'agent-alpha',
      name: 'Agent Alpha',
      created_at: 'alpha-stamp',
    },
    {
      id: 'agent-beta',
      name: 'Agent Beta',
      created_at: 'beta-stamp',
    },
  ];
}

function cronJob(overrides = {}) {
  return {
    id: 'job-default',
    agent_id: 'agent-alpha',
    name: 'Default scheduled run',
    prompt: 'Default cron prompt',
    schedule_type: 'cron',
    cron_expression: '*/30 * * * *',
    run_at: null,
    remaining_runs: null,
    session_id: null,
    working_project_id: null,
    status: 'active',
    last_fired_at: '2026-05-14T10:00:00+00:00',
    last_attempt_at: '2026-05-14T10:00:00+00:00',
    last_completed_at: '2026-05-14T10:05:00+00:00',
    last_run_id: 'run-default',
    last_outcome: 'success',
    last_error: null,
    consecutive_failures: 0,
    next_fire_at: '2026-05-14T10:30:00+00:00',
    created_at: '2026-05-14T09:00:00+00:00',
    ...overrides,
  };
}

function buttonByText(label) {
  const button = findButtonByText(label);
  expect(button).toBeTruthy();
  return button;
}

function buttonByAriaLabel(label) {
  const button = findButtonByAriaLabel(label);
  expect(button).toBeTruthy();
  return button;
}

function findButtonByAriaLabel(label) {
  return document.body.querySelector(`button[aria-label="${label}"]`);
}

function findButtonByText(label) {
  return Array.from(document.body.querySelectorAll('button')).find((item) =>
    item.textContent?.includes(label),
  );
}

function buttonByTestId(testId) {
  const button = document.querySelector(`[data-testid="${testId}"]`);
  expect(button).toBeTruthy();
  return button;
}

function inputById(id) {
  const input = document.getElementById(id);
  expect(input).toBeTruthy();
  return input;
}

async function waitForCondition(condition, maxAttempts = 20) {
  for (let attempt = 0; attempt < maxAttempts; attempt += 1) {
    if (condition()) {
      return;
    }

    await Promise.resolve();
    await new Promise((resolve) => setTimeout(resolve, 0));
    flushSync();
  }

  throw new Error('Timed out waiting for condition');
}
