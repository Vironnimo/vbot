// @vitest-environment jsdom
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { flushSync, mount, unmount } from 'svelte';
import { createAutosaveCoordinator } from '../../lib/autosave.js';
import { init, t } from '../../lib/i18n.js';
import {
  compactTimestamp,
  outcomeLabel,
  statusLabel,
} from '../cron/presentation.js';
import { rpcBackedApiMock } from './apiMock.support.js';
import { reactiveProps } from './reactiveProps.support.svelte.js';

const rpcMock = vi.fn();
vi.mock(
  'svelte',
  async () => import('../../../node_modules/svelte/src/index-client.js'),
);
vi.mock('$lib/api.js', () =>
  rpcBackedApiMock(rpcMock, {
    listSessions: (agentId, query = {}) =>
      rpcMock('session.list', { agent_id: agentId, ...query }),
    createCronJob: (params) => rpcMock('automation.create', params),
    updateCronJob: (params) => rpcMock('automation.update', params),
    deleteCronJob: (id) => rpcMock('automation.delete', { id }),
  }),
);
const { default: CalendarEventJobs } =
  await import('../CalendarEventJobs.svelte');
const { default: AutosaveContextHost } =
  await import('./AutosaveContextHost.support.svelte');
let component;

// One occurrence of the event `event1`, 12:00 to 13:00 UTC.
const OCCURRENCE = {
  id: 'event1',
  event_id: 'event1',
  title: 'Review',
  all_day: false,
  recurring: false,
  start: '2027-01-01T12:00:00',
  end: '2027-01-01T13:00:00',
  start_utc: '2027-01-01T12:00:00+00:00',
  end_utc: '2027-01-01T13:00:00+00:00',
};

function job(overrides = {}) {
  return {
    id: 'cron-1',
    target: 'main',
    agent_id: 'main',
    name: 'Prepare the agenda',
    prompt: 'Prepare the agenda',
    schedule_type: 'event',
    event_id: 'event1',
    event_title: 'Review',
    event_edge: 'start',
    event_offset_minutes: -30,
    session_id: null,
    status: 'active',
    last_outcome: null,
    last_error: null,
    last_fired_at: null,
    last_completed_at: null,
    next_fire_at: '2027-01-01T11:30:00+00:00',
    ...overrides,
  };
}

function mountJobs(props = {}) {
  component = mount(CalendarEventJobs, {
    target: document.body,
    props: {
      eventId: 'event1',
      occurrence: OCCURRENCE,
      timeZone: 'UTC',
      ...props,
    },
  });
}

async function settle() {
  for (let i = 0; i < 30; i++) {
    await Promise.resolve();
    flushSync();
  }
}
function button(label, root = document) {
  return [...root.querySelectorAll('button')].find(
    (item) => item.textContent.trim() === label,
  );
}
// The row's menu ("⋯") lists the job's actions.
function menuItem(row, label) {
  row.querySelector('button[aria-haspopup="menu"]').click();
  flushSync();
  return [...document.querySelectorAll('[role="menuitem"]')].find(
    (item) => item.textContent.trim() === label,
  );
}
function editJob(id = 'cron-1') {
  document
    .querySelector(`[data-testid="calendar-job-${id}"] .calendar-job-main`)
    .click();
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
function change(id, value) {
  const input = document.getElementById(id);
  input.value = value;
  input.dispatchEvent(new Event('input', { bubbles: true }));
  flushSync();
}
// Choice fields use the shared Dropdown: a trigger button carrying the field id
// and a listbox portaled to <body> while open.
function triggerLabel(id) {
  return document
    .getElementById(id)
    .querySelector(
      '.dropdown-primitive__trigger-label, .searchable-dropdown__trigger-label',
    )
    .textContent.trim();
}
function openChoices(id) {
  document.getElementById(id).click();
  flushSync();
  return [...document.querySelectorAll(`#${id}-listbox [role="option"]`)];
}
function optionLabels(id) {
  const labels = openChoices(id).map((option) =>
    option
      .querySelector('.dropdown-primitive__option-label')
      .textContent.trim(),
  );
  document.getElementById(id).click();
  flushSync();
  return labels;
}
function choose(id, label) {
  const option = openChoices(id).find(
    (item) =>
      item
        .querySelector(
          '.dropdown-primitive__option-label, .searchable-dropdown__option-label',
        )
        .textContent.trim() === label,
  );
  expect(option).toBeTruthy();
  option.click();
  flushSync();
}
function catalogRpc({
  agents = [{ id: 'main', name: 'Main', created_at: 'main-stamp' }],
  projects = [],
} = {}) {
  return async (method, params) => {
    if (method === 'agent.list') return { agents };
    if (method === 'project.list') return { projects };
    if (method === 'session.list' || method === 'session.get') {
      const session =
        params.agent_id === 'helper'
          ? {
              id: 'helper-s1',
              title: 'Helper thread',
              ssh_directory: {
                host: 'build',
                path: '/D:/logs',
                platform: 'windows',
              },
            }
          : { id: 'existing', title: 'Existing discussion' };
      return method === 'session.get'
        ? { session }
        : { sessions: [session], next_cursor: null };
    }
    if (method === 'automation.create')
      return job({ id: 'cron-new', ...params });
    if (method === 'automation.update')
      return job({ ...params, target: params.agent_id });
    return {};
  };
}

beforeEach(() => {
  init('en');
  rpcMock.mockReset();
  rpcMock.mockImplementation(catalogRpc());
});
afterEach(() => {
  if (component) unmount(component);
  component = null;
});

it('shows when each job of the event runs, for which Agent, and how it went', async () => {
  const open = vi.fn();
  const onChanged = vi.fn();
  const failed = job({
    session_id: 'existing',
    last_outcome: 'failed',
    last_error: 'Provider timed out',
    last_fired_at: '2026-12-25T11:30:00+00:00',
    last_completed_at: '2026-12-25T11:31:00+00:00',
  });
  const props = reactiveProps({
    eventId: 'event1',
    occurrence: OCCURRENCE,
    jobs: [
      failed,
      // A job of another event is not this event's.
      job({ id: 'cron-other', event_id: 'event2', prompt: 'Other event' }),
    ],
    onOpenSession: open,
    onChanged,
  });
  component = mount(CalendarEventJobs, { target: document.body, props });
  await settle();

  expect(document.querySelectorAll('.calendar-job-row')).toHaveLength(1);
  const row = document.querySelector('[data-testid="calendar-job-cron-1"]');
  const text = row.textContent;
  expect(text).toContain('30 minutes before start');
  // The due time of the shown occurrence, on its own day.
  expect(row.querySelector('.calendar-job-due').textContent).toContain('11:30');
  expect(text).toContain('Main');
  expect(text).toContain(statusLabel('active'));
  expect(text).toContain('Prepare the agenda');
  expect(text).toContain(
    t('calendar.jobs.error', { reason: 'Provider timed out' }),
  );
  // Its details card adds the next Run and the last result.
  focusWithKeyboard(row.querySelector('.calendar-job-main'));
  expect(tooltipRows()).toContainEqual([
    t('calendar.jobs.runs'),
    [
      t('calendar.jobs.next', {
        time: compactTimestamp(failed.next_fire_at, 'UTC'),
      }),
      t('calendar.jobs.lastAt', {
        outcome: outcomeLabel('failed'),
        time: compactTimestamp(failed.last_completed_at, 'UTC'),
      }),
    ].join(' · '),
  ]);

  // An open menu acts on the current row, even across a rename.
  const openSession = menuItem(row, t('calendar.jobs.openSession'));
  props.jobs = [{ ...failed, target: 'desk', agent_id: 'desk' }];
  flushSync();
  openSession.click();
  await settle();
  expect(open).toHaveBeenCalledWith('desk', 'existing');

  const edit = menuItem(row, t('common.edit'));
  props.jobs = [{ ...failed, target: 'other', agent_id: 'other' }];
  flushSync();
  edit.click();
  await settle();
  expect(triggerLabel('calendar-job-target')).toBe(
    t('calendar.jobs.unavailableAgent', { agent: 'other' }),
  );
  button(t('calendar.jobs.done')).click();
  await settle();

  // Delete asks first.
  menuItem(row, t('calendar.jobs.delete')).click();
  await settle();
  expect(rpcMock).not.toHaveBeenCalledWith(
    'automation.delete',
    expect.anything(),
  );
  const confirm = document.querySelector('[role="dialog"][aria-modal="true"]');
  expect(confirm.textContent).toContain(
    t('calendar.jobs.deleteTitle', { name: '30 minutes before start' }),
  );
  button(t('common.delete'), confirm).click();
  await settle();
  expect(rpcMock).toHaveBeenCalledWith('automation.delete', { id: 'cron-1' });
  expect(onChanged).toHaveBeenCalledExactlyOnceWith('cron-1', null);
  expect(document.querySelector('[aria-modal="true"]')).toBeNull();
  const removed = menuItem(row, t('common.edit'));
  props.jobs = [];
  flushSync();
  removed.click();
  await settle();
  expect(document.getElementById('calendar-job-prompt')).toBeNull();
});

it('adds a job 30 minutes before the start in a new Session, keeping the edit after a failed save', async () => {
  rpcMock.mockImplementation(
    catalogRpc({
      agents: [
        {
          id: 'main',
          name: 'Main',
          created_at: 'main-stamp',
          root_project_id: 'work',
        },
      ],
      projects: [
        { project_id: 'work', display_name: 'Work', scan: { team: [] } },
      ],
    }),
  );
  const onChanged = vi.fn();
  mountJobs({ jobs: [], onChanged });
  await settle();
  expect(document.body.textContent).toContain(t('calendar.jobs.empty'));

  button(t('calendar.jobs.add')).click();
  await settle();
  expect(triggerLabel('calendar-job-target')).toBe('Main');
  expect(triggerLabel('calendar-job-session-mode')).toBe(
    t('cron.execution.newSession'),
  );
  expect(triggerLabel('calendar-job-direction')).toBe(
    t('cron.eventTime.before'),
  );
  expect(document.getElementById('calendar-job-amount').value).toBe('30');
  change('calendar-job-prompt', 'Prepare meeting');

  button(t('calendar.jobs.create')).click();
  await settle();
  expect(document.body.textContent).toContain(
    t('cron.execution.chooseProject'),
  );
  expect(rpcMock).not.toHaveBeenCalledWith(
    'automation.create',
    expect.anything(),
  );
  choose('calendar-job-working-project', t('cron.execution.workspace'));
  rpcMock.mockRejectedValueOnce(new Error('test-owned failure'));
  button(t('calendar.jobs.create')).click();
  await settle();
  expect(document.body.textContent).toContain('test-owned failure');
  expect(document.querySelector('.calendar-job-editor')).not.toBeNull();
  expect(onChanged).not.toHaveBeenCalled();

  button(t('calendar.jobs.create')).click();
  await settle();
  expect(rpcMock).toHaveBeenLastCalledWith('automation.create', {
    agent_id: 'main',
    expected_incarnation: 'main-stamp',
    working_project_id: null,
    prompt: 'Prepare meeting',
    event_time: 'start - 30m',
    schedule_type: 'event',
    event_id: 'event1',
    delivery: { kind: 'app' },
  });
  expect(onChanged).toHaveBeenCalledExactlyOnceWith(
    'cron-new',
    expect.objectContaining({ id: 'cron-new', prompt: 'Prepare meeting' }),
  );
  expect(document.querySelector('.calendar-job-editor')).toBeNull();
});

it('edits the Agent, Session and timing of a job from the choice fields', async () => {
  rpcMock.mockImplementation(
    catalogRpc({
      agents: [
        { id: 'main', name: 'Main' },
        { id: 'helper', name: 'Helper', created_at: 'helper-stamp' },
      ],
      projects: [
        { project_id: 'work', display_name: 'Work', scan: { team: [] } },
      ],
    }),
  );
  mountJobs({ jobs: [job({ session_id: 'existing' })] });
  await settle();
  editJob();
  await settle();
  expect(triggerLabel('calendar-job-session')).toBe('Existing discussion');
  expect(
    document.getElementById('calendar-job-fixed-project').textContent,
  ).toContain(t('cron.execution.workspace'));

  // Switching the Agent drops the Session chosen for the previous Agent and
  // lists the new Agent's Sessions.
  choose('calendar-job-target', 'Helper');
  await settle();
  expect(triggerLabel('calendar-job-session-mode')).toBe(
    t('cron.execution.newSession'),
  );
  choose('calendar-job-session-mode', t('sessionPicker.choice'));
  await settle();
  button(t('common.save')).click();
  await settle();
  expect(rpcMock).not.toHaveBeenCalledWith(
    'automation.update',
    expect.anything(),
  );
  choose('calendar-job-session', 'Helper thread');
  await settle();
  expect(
    document.getElementById('calendar-job-fixed-project').textContent,
  ).toContain('build:D:/logs');

  // At the start or end takes no amount.
  choose('calendar-job-direction', t('cron.eventTime.at'));
  expect(document.getElementById('calendar-job-amount')).toBeNull();
  expect(document.getElementById('calendar-job-unit')).toBeNull();
  choose('calendar-job-direction', t('cron.eventTime.after'));
  change('calendar-job-amount', '2');
  choose('calendar-job-unit', t('cron.form.intervalUnit.hours'));
  choose('calendar-job-edge', t('cron.eventTime.end'));
  button(t('common.save')).click();
  await settle();

  expect(rpcMock).toHaveBeenCalledWith('automation.update', {
    id: 'cron-1',
    agent_id: 'helper',
    expected_incarnation: 'helper-stamp',
    event_time: 'end + 2h',
    session_id: 'helper-s1',
    session_rule: 'pinned',
  });

  choose('calendar-job-session-mode', t('automation.sameSession'));
  button(t('common.save')).click();
  await settle();
  expect(document.body.textContent).toContain(
    t('cron.execution.chooseProject'),
  );
  choose('calendar-job-working-project', 'Work');
  button(t('common.save')).click();
  await settle();
  expect(rpcMock).toHaveBeenLastCalledWith('automation.update', {
    id: 'cron-1',
    agent_id: 'helper',
    expected_incarnation: 'helper-stamp',
    session_rule: 'same',
    session_id: null,
    working_project_id: 'work',
  });
});

it('updates Team choices without replacing the target or prompt of an open job', async () => {
  const project = (agent_id) => ({
    project_id: 'work',
    scan: { team: [{ agent_id }] },
  });
  const projects = [project('writer')];
  rpcMock.mockImplementation(catalogRpc({ projects }));
  const props = reactiveProps({
    eventId: 'event1',
    occurrence: OCCURRENCE,
    projectsRefreshToken: 0,
  });
  component = mount(CalendarEventJobs, { target: document.body, props });
  await settle();
  button(t('calendar.jobs.add')).click();
  await settle();
  const target = 'calendar-job-target';
  expect(optionLabels(target)).toEqual(['Main', 'writer@work']);
  change('calendar-job-prompt', 'Keep this draft');
  projects[0] = project('editor');
  props.projectsRefreshToken++;
  await settle();
  expect(optionLabels(target)).toEqual(['Main', 'editor@work']);
  choose(target, 'editor@work');
  projects[0] = project('writer');
  props.projectsRefreshToken++;
  await settle();
  expect(triggerLabel(target)).toBe(
    t('calendar.jobs.unavailableAgent', { agent: 'editor@work' }),
  );
  expect(
    openChoices(target).find(
      (option) => option.getAttribute('aria-selected') === 'true',
    ).disabled,
  ).toBe(true);
  expect(document.getElementById('calendar-job-prompt').value).toBe(
    'Keep this draft',
  );
});

it('keeps the original Identity on a rejected Workspace edit until the replacement is selected', async () => {
  let agent = { id: 'main', name: 'Main', created_at: 'original' };
  const backend = catalogRpc();
  rpcMock.mockImplementation(async (method, params) => {
    if (method === 'agent.list') return { agents: [agent] };
    if (
      method === 'automation.update' &&
      params.expected_incarnation !== agent.created_at
    )
      throw new Error('Agent no longer exists');
    return backend(method, params);
  });
  const props = reactiveProps({
    eventId: 'event1',
    occurrence: OCCURRENCE,
    agentsRefreshToken: 0,
    jobs: [job({ working_project_id: null })],
  });
  component = mount(CalendarEventJobs, { target: document.body, props });
  await settle();
  editJob();
  await settle();
  props.jobs = [
    job({ target: 'desk', agent_id: 'desk', working_project_id: null }),
  ];
  agent = { id: 'main', name: 'Replacement', created_at: 'new' };
  props.agentsRefreshToken++;
  await settle();
  choose('calendar-job-session-mode', t('automation.sameSession'));
  button(t('common.save')).click();
  await settle();
  expect(rpcMock).toHaveBeenLastCalledWith('automation.update', {
    id: 'cron-1',
    agent_id: 'main',
    expected_incarnation: 'original',
    working_project_id: null,
    session_rule: 'same',
    session_id: null,
  });
  expect(document.body.textContent).toContain('Agent no longer exists');
  expect(triggerLabel('calendar-job-target')).toBe(
    t('calendar.jobs.chooseAgent'),
  );
  choose('calendar-job-target', 'Replacement');
  choose('calendar-job-working-project', t('cron.execution.workspace'));
  button(t('common.save')).click();
  await settle();
  expect(rpcMock).toHaveBeenLastCalledWith('automation.update', {
    id: 'cron-1',
    agent_id: 'main',
    expected_incarnation: 'new',
    working_project_id: null,
    session_rule: 'new',
    session_id: null,
  });
});

it('keeps an existing job editable through slow autosave, failure, and a protected close', async () => {
  vi.useFakeTimers();
  try {
    const coordinator = createAutosaveCoordinator();
    const backend = catalogRpc({
      projects: [
        { project_id: 'work', display_name: 'Work', scan: { team: [] } },
      ],
    });
    let release;
    const first = new Promise((resolve) => {
      release = resolve;
    });
    let updates = 0;
    rpcMock.mockImplementation(async (method, params) => {
      if (method === 'automation.update') {
        updates += 1;
        if (updates === 1) {
          await first;
          return job({
            ...params,
            session_rule: 'same',
            working_project_id: 'work',
          });
        }
        if (updates === 2) throw new Error('test-update-refused');
        return job({ ...params, session_rule: 'same' });
      }
      return backend(method, params);
    });
    component = mount(AutosaveContextHost, {
      target: document.body,
      props: {
        component: CalendarEventJobs,
        coordinator,
        componentProps: {
          eventId: 'event1',
          occurrence: OCCURRENCE,
          jobs: [job({ session_rule: 'same' })],
        },
      },
    });
    await settle();
    editJob();
    await settle();
    expect(triggerLabel('calendar-job-session-mode')).toBe(
      t('automation.sameSession'),
    );
    const prompt = document.getElementById('calendar-job-prompt');
    change('calendar-job-prompt', 'First edit');
    await vi.advanceTimersByTimeAsync(800);
    expect(updates).toBe(1);
    expect(rpcMock).toHaveBeenLastCalledWith('automation.update', {
      id: 'cron-1',
      prompt: 'First edit',
    });
    expect(prompt.disabled).toBe(false);
    change('calendar-job-prompt', 'Latest edit');
    choose('calendar-job-working-project', t('cron.execution.workspace'));
    const leaving = coordinator.flushPending();
    release();
    expect(await leaving).toBe(false);
    await settle();
    expect(document.getElementById('calendar-job-prompt')).toBe(prompt);
    expect(prompt.value).toBe('Latest edit');
    expect(triggerLabel('calendar-job-working-project')).toBe(
      t('cron.execution.workspace'),
    );
    expect(coordinator.hasPending()).toBe(true);
    await vi.advanceTimersByTimeAsync(1600);
    expect(updates).toBe(2);
    button(t('calendar.jobs.done')).click();
    await settle();
    expect(updates).toBe(3);
    expect(rpcMock).toHaveBeenLastCalledWith('automation.update', {
      id: 'cron-1',
      prompt: 'Latest edit',
      agent_id: 'main',
      expected_incarnation: 'main-stamp',
      session_rule: 'same',
      session_id: null,
      working_project_id: null,
    });
    expect(document.querySelector('.calendar-job-editor')).toBeNull();
    expect(coordinator.hasPending()).toBe(false);
  } finally {
    vi.useRealTimers();
  }
});

it.each([
  [
    'another Team fails',
    {
      projects: [
        { project_id: 'broken', scan: null },
        { project_id: 'healthy', scan: { team: [{ agent_id: 'coder' }] } },
      ],
    },
    ['Main', 'coder@healthy'],
    () => t('calendar.jobs.targetsPartial'),
  ],
  [
    'the Project list fails',
    new Error('test-projects-unavailable'),
    ['Main'],
    () => 'test-projects-unavailable',
  ],
  [
    'the Agent list is incomplete',
    { projects: [] },
    ['Main'],
    () => t('calendar.jobs.targetsPartial'),
    false,
  ],
])(
  'keeps Identity and healthy Project targets when %s',
  async (_label, projectList, targets, message, complete = true) => {
    rpcMock.mockImplementation(async (method) => {
      if (method === 'agent.list')
        return { agents: [{ id: 'main', name: 'Main' }], complete };
      if (method === 'project.list') {
        if (projectList instanceof Error) throw projectList;
        return projectList;
      }
      return { sessions: [] };
    });
    mountJobs({ jobs: [] });
    await settle();
    expect(document.body.textContent).toContain(message());
    button(t('calendar.jobs.add')).click();
    await settle();
    expect(optionLabels('calendar-job-target')).toEqual(targets);
    if (targets.includes('coder@healthy')) {
      choose('calendar-job-target', 'coder@healthy');
      expect(
        document.getElementById('calendar-job-working-project'),
      ).toBeNull();
      expect(
        document.getElementById('calendar-job-fixed-project').textContent,
      ).toBe('healthy');
    }
  },
);

it.each([
  [
    'an intermediate name',
    [
      ['main', 'alias'],
      ['alias', 'desk'],
    ],
    'alias',
  ],
  [
    'a reused name',
    [
      ['desk', 'other'],
      ['main', 'desk'],
    ],
    'desk',
  ],
])(
  'keeps the open edit when a save returns %s',
  async (_label, renames, returned) => {
    let name = 'Main';
    let deskStamp = 'other-stamp';
    let rename;
    const pending = Promise.withResolvers();
    rpcMock.mockImplementation(async (method, params) => {
      if (method === 'agent.list')
        return {
          agents: [
            { id: 'main', name, created_at: 'main-stamp' },
            { id: 'desk', name: 'Desk', created_at: deskStamp },
          ],
        };
      if (method === 'project.list') return { projects: [] };
      if (method === 'automation.update')
        return params.session_rule
          ? job({ ...params, target: params.agent_id })
          : pending.promise;
      return { sessions: [], next_cursor: null };
    });
    const props = reactiveProps({
      eventId: 'event1',
      occurrence: OCCURRENCE,
      timeZone: 'UTC',
      agentsRefreshToken: 0,
      subscribeAgentRenames: (listener) => {
        rename = listener;
      },
      jobs: [job({ working_project_id: null })],
    });
    component = mount(CalendarEventJobs, { target: document.body, props });
    await settle();
    editJob();
    await settle();
    change('calendar-job-prompt', 'Review the agenda');

    name = 'Main Desk';
    props.agentsRefreshToken += 1;
    await settle();

    expect(document.querySelector('.calendar-job-agent').textContent).toContain(
      'Main Desk',
    );
    expect(triggerLabel('calendar-job-target')).toBe('Main Desk');
    expect(document.getElementById('calendar-job-prompt').value).toBe(
      'Review the agenda',
    );

    button(t('common.save')).click();
    await settle();
    expect(rpcMock).toHaveBeenLastCalledWith('automation.update', {
      id: 'cron-1',
      prompt: 'Review the agenda',
    });
    for (const [from, to] of renames) rename(from, to);
    deskStamp = 'main-stamp';
    props.agentsRefreshToken++;
    pending.resolve(
      job({
        agent_id: returned,
        target: returned,
        working_project_id: null,
        prompt: 'Review the agenda',
      }),
    );
    await settle();
    expect(triggerLabel('calendar-job-target')).toBe('Desk');
    expect(button(t('common.save'))).toBeUndefined();
    choose('calendar-job-session-mode', t('automation.sameSession'));
    button(t('calendar.jobs.done')).click();
    await settle();
    expect(rpcMock).toHaveBeenLastCalledWith('automation.update', {
      id: 'cron-1',
      agent_id: 'desk',
      expected_incarnation: 'main-stamp',
      session_rule: 'same',
      session_id: null,
      working_project_id: null,
    });
  },
);
