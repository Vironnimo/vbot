// @vitest-environment jsdom
import { afterEach, expect, it, vi } from 'vitest';
import { flushSync, mount, tick, unmount } from 'svelte';
import { SvelteMap } from 'svelte/reactivity';
import { rpcBackedApiMock } from '../../__tests__/apiMock.support.js';
import { t } from '../../../lib/i18n.js';
import { formatSkillTime } from '../skillRecords.js';

const rpc = vi.fn();
vi.mock(
  'svelte',
  async () => import('../../../../node_modules/svelte/src/index-client.js'),
);
vi.mock('$lib/api.js', () => rpcBackedApiMock(rpc));
const { default: SkillActivity } = await import('../SkillActivity.svelte');
const { default: SkillDialogs } = await import('../SkillDialogs.svelte');
const { createSkillActions } = await import('../actions.svelte.js');

const at = '2026-12-11T08:03:00.123456Z';
const main = { id: 'main', name: 'Main' };
const owner = { id: 'shared', name: 'Shared' };
const change = {
  id: 8,
  at,
  actor: 'reflection',
  kind: 'change',
  package: 'folder',
  skill: 'deploy',
  current: true,
  action: 'revert',
  scope: 'agent:shared',
  expected_incarnation: 'owner-stamp',
  session_id: 'fork',
};
const review = {
  key: 'reflection:r',
  kind: 'reflection',
  at,
  agent_id: main.id,
  run_id: 'r',
  expected: 'shown-changes',
  can_undo: true,
  changes: [change],
};
const calls = (method) =>
  rpc.mock.calls
    .filter(([name]) => name === method)
    .map(([, params]) => params);
const click = (button) => flushSync(() => button.click());
const button = (label) =>
  [...document.querySelectorAll('button')].find(
    (item) =>
      (item.getAttribute('aria-label') || item.textContent.trim()) === label,
  );
const components = [];
const token = new SvelteMap();
const reviewUndo = () =>
  button(
    t('skills.activity.undoGroup', {
      group: `${t('skills.activity.reflection')} · ${main.name}`,
      time: formatSkillTime(at),
    }),
  );

async function render(props = {}) {
  const agents = [main, owner];
  const actions = createSkillActions({
    agents,
    onToast: vi.fn(),
    loadInventory: vi.fn(),
  });
  components.push(
    mount(SkillActivity, {
      target: document.body,
      props: {
        agents,
        actions,
        get refreshToken() {
          return token.get('version');
        },
        ...props,
      },
    }),
  );
  components.push(
    mount(SkillDialogs, { target: document.body, props: { actions } }),
  );
  flushSync();
  await tick();
}

afterEach(async () => {
  for (const component of components.splice(0)) await unmount(component);
  token.clear();
  rpc.mockReset();
  vi.useRealTimers();
});

it('confirms the exact displayed Reflection even across refreshes and leaves Memory alone', async () => {
  let group = review;
  rpc.mockImplementation(async (method) =>
    method === 'skill.activity' ? { groups: [group] } : {},
  );
  await render();
  click(reviewUndo());
  expect(calls('learning.undo_skills')).toEqual([]);
  group = { ...review, expected: 'newer-changes' };
  flushSync(() => token.set('version', 1));
  await tick();
  click(button(t('skills.revert.togetherAction')));
  expect(calls('learning.undo_skills')).toEqual([
    { agent_id: 'main', run_id: 'r', expected: 'shown-changes' },
  ]);
  expect(calls('learning.undo')).toEqual([]);
});

it('opens a shared Skill at its owner and binds individual Undo to that same home', async () => {
  const entry = {
    editable_scope: change.scope,
    package: { name: change.package },
    name: 'renamed',
  };
  const onOpenSkill = vi.fn();
  const onOpenSession = vi.fn();
  rpc.mockResolvedValue({ groups: [review] });
  await render({
    inventory: [{ ...entry, editable_scope: 'agent:main' }, entry],
    onOpenSkill,
    onOpenSession,
  });
  click(document.querySelector('button[aria-expanded="false"]'));
  click(button(t('skills.librarian.openHistory', { name: change.skill })));
  expect(onOpenSkill).toHaveBeenCalledExactlyOnceWith(entry, 'history');
  click(button(t('skills.librarian.openSession')));
  expect(onOpenSession).toHaveBeenCalledExactlyOnceWith('main', 'fork');
  click(
    button(
      t('skills.activity.undoRevision', {
        revision: change.id,
        name: change.skill,
      }),
    ),
  );
  click(button(t('skills.revert.action')));
  expect(calls('skill.revert')).toEqual([
    {
      scope: change.scope,
      revisions: [change.id],
      expected_incarnation: 'owner-stamp',
    },
  ]);
  expect(calls('learning.undo_skills')).toEqual([]);
});

it('restores a deletion by archive id even when the name has been reused', async () => {
  const deleted = {
    ...change,
    kind: 'archive',
    current: false,
    archive_id: 'archive',
    action: 'restore',
  };
  rpc.mockResolvedValue({
    groups: [{ key: 'deleted', kind: 'single', changes: [deleted] }],
  });
  const onOpenArchive = vi.fn();
  await render({
    inventory: [
      {
        editable_scope: change.scope,
        package: { name: change.package },
        name: change.skill,
      },
    ],
    archived: [
      { scope: change.scope, archive_id: 'archive', name: change.skill },
    ],
    onOpenArchive,
  });
  click(button(t('skills.librarian.openArchived', { name: change.skill })));
  expect(onOpenArchive).toHaveBeenCalledExactlyOnceWith(change.skill);
  click(button(t('skills.activity.restore', { name: change.skill })));
  expect(calls('skill.restore')).toEqual([
    { scope: change.scope, archive_id: 'archive' },
  ]);
});

it('distinguishes partial history from empty history and retries without hiding readable changes', async () => {
  rpc
    .mockResolvedValueOnce({ groups: [], history_incomplete: true })
    .mockResolvedValueOnce({
      groups: [{ ...review, can_undo: false }],
      history_incomplete: true,
    })
    .mockResolvedValueOnce({ groups: [], history_incomplete: false });
  await render();
  expect(document.querySelector('[role="alert"]')).not.toBeNull();
  expect(document.body.textContent).not.toContain(t('skills.activity.empty'));
  click(button(t('common.retry')));
  await vi.waitFor(() =>
    expect(document.body.textContent).toContain(change.skill),
  );
  expect(document.querySelector('[role="alert"]')).not.toBeNull();
  expect(reviewUndo()).toBeUndefined();
  click(button(t('common.retry')));
  await vi.waitFor(() =>
    expect(document.body.textContent).toContain(t('skills.activity.empty')),
  );
  expect(document.querySelector('[role="alert"]')).toBeNull();
});

it('rejects a stale read and refreshes only until an active group finishes', async () => {
  vi.useFakeTimers();
  const stale = Promise.withResolvers();
  const onActivity = vi.fn();
  rpc
    .mockReturnValueOnce(stale.promise)
    .mockResolvedValueOnce({
      groups: [{ ...review, active: true, can_undo: false }],
    })
    .mockResolvedValue({ groups: [review] });
  await render({ onActivity });
  flushSync(() => token.set('version', 1));
  await tick();
  stale.resolve({ groups: [] });
  await tick();
  expect(onActivity).toHaveBeenCalledTimes(1);
  expect(reviewUndo()).toBeUndefined();
  await vi.runAllTimersAsync();
  expect(onActivity).toHaveBeenLastCalledWith({ groups: [review] });
  expect(calls('skill.activity')).toHaveLength(3);
  expect(reviewUndo()?.disabled).toBe(false);
});
