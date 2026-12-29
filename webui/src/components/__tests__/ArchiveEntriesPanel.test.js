// @vitest-environment jsdom

import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { flushSync, mount, tick, unmount } from 'svelte';

import { init, t } from '../../lib/i18n.js';
import {
  applyArchiveSettings,
  archiveDeletionNotice,
  archiveRetention,
} from '../../lib/archiveRetention.svelte.js';
import { createStandaloneNavigation } from '../../lib/navigation.svelte.js';
import { reactiveProps } from './reactiveProps.support.svelte.js';

const listMock = vi.fn();
const showMock = vi.fn();
const restoreMock = vi.fn();
const previewPurgeMock = vi.fn();
const purgeMock = vi.fn();

vi.mock('svelte', async () => {
  return import('../../../node_modules/svelte/src/index-client.js');
});

vi.mock('$lib/api.js', () => ({
  listArchiveEntries: (...args) => listMock(...args),
  showArchiveEntry: (...args) => showMock(...args),
  restoreArchiveEntry: (...args) => restoreMock(...args),
  previewArchivePurge: (...args) => previewPurgeMock(...args),
  purgeArchiveEntries: (...args) => purgeMock(...args),
}));

const { default: ArchiveEntriesPanel } =
  await import('../archive/ArchiveEntriesPanel.svelte');

const NO_FILTERS = { kind: '', agentId: '', projectId: '' };

function entry(fields) {
  return {
    state: 'archived',
    project_id: null,
    agent_id: null,
    owner_name: null,
    archived_at: '2026-09-20T10:00:00+00:00',
    purge_at: '2026-10-20T10:00:00+00:00',
    session_count: 1,
    restorable: true,
    not_restorable_reason: null,
    may_hold_user_folders: false,
    accepts_target_id: true,
    ...fields,
  };
}

const CODER = entry({
  entry_id: 'e-coder',
  kind: 'agent',
  subject_id: 'coder',
  agent_id: 'coder',
  label: 'Coder',
  session_count: 2,
});
const NOTES = entry({
  entry_id: 'e-notes',
  kind: 'session',
  subject_id: 'notes',
  agent_id: 'main',
  label: 'Notes',
});
const LEGACY = entry({
  entry_id: 'e-legacy',
  kind: 'files',
  subject_id: 'legacy',
  label: 'legacy',
  purge_at: null,
  session_count: 0,
  restorable: false,
  not_restorable_reason: 'kind_not_restorable',
  may_hold_user_folders: true,
  accepts_target_id: false,
});

// The App navigator goes up with Back when the list is the previous entry,
// and Back only closes an open dialog: going up while one is open stays.
function dialogAwareNavigation() {
  const base = createStandaloneNavigation();
  return {
    active: true,
    get place() {
      return base.place;
    },
    navigate: base.navigate,
    replace: base.replace,
    up: (...args) =>
      document.querySelector('[role="dialog"]') ? false : base.up(...args),
  };
}

function page(
  entries,
  { next_cursor = null, retention_days = 30, retention_unknown = false } = {},
) {
  return { entries, next_cursor, retention_days, retention_unknown };
}

function detailOf(item, restore = {}) {
  return {
    entry: item,
    sessions: [
      {
        session_id: 'chat',
        project_id: null,
        agent_id: item.subject_id,
        title: 'Release chat',
        created_at: '2026-09-01T10:00:00+00:00',
        last_activity_at: '2026-09-19T10:00:00+00:00',
      },
    ],
    session_count: item.session_count,
    files: {
      state: 'present',
      trees: [
        {
          role: 'agent',
          path: `archive/entries/${item.entry_id}/agent`,
          source_path: `agents/${item.subject_id}`,
          user_folder: false,
        },
      ],
    },
    details: {},
    restore: {
      possible: true,
      target_id: item.subject_id,
      blockers: [],
      warnings: [],
      ...restore,
    },
  };
}

async function waitForCondition(check, attempts = 50) {
  for (let index = 0; index < attempts; index += 1) {
    if (check()) return;
    await Promise.resolve();
    flushSync();
  }
  throw new Error('Condition was not met in time');
}

function rowIds() {
  return [...document.querySelectorAll('.archive-row')].map(
    (row) => row.dataset.entryId,
  );
}

function row(entryId) {
  return document.querySelector(`.archive-row[data-entry-id="${entryId}"]`);
}

function button(label, root = document) {
  const match = [...root.querySelectorAll('button')].find(
    (item) => item.textContent.trim() === label,
  );
  expect(match, `button not found: ${label}`).toBeTruthy();
  return match;
}

function dialogButton(label) {
  const footer = document.querySelector('.modal-footer');
  expect(footer, 'dialog not open').toBeTruthy();
  return button(label, footer);
}

function chooseFilter(ariaLabel, optionLabel) {
  document.querySelector(`button[aria-label="${ariaLabel}"]`).click();
  flushSync();
  const option = [...document.querySelectorAll('[role="option"]')].find(
    (item) =>
      item
        .querySelector('.dropdown-primitive__option-label')
        ?.textContent.trim() === optionLabel,
  );
  expect(option, `option not found: ${optionLabel}`).toBeTruthy();
  option.click();
  flushSync();
}

function select(name) {
  document
    .querySelector(
      `[role="checkbox"][aria-label="${t('archive.row.select', { name })}"]`,
    )
    .click();
  flushSync();
}

describe('ArchiveEntriesPanel', () => {
  let mounted;

  // `props` may be a reactive bag a test changes after mounting.
  function mountView(props = {}) {
    props.agents ??= [{ id: 'main', name: 'Main' }];
    props.projects ??= [];
    mounted = mount(ArchiveEntriesPanel, { target: document.body, props });
    flushSync();
  }

  beforeEach(() => {
    document.body.innerHTML = '';
    init('en');
    archiveRetention.days = undefined;
    archiveRetention.unknown = false;
    mounted = null;
    for (const mock of [
      listMock,
      showMock,
      restoreMock,
      previewPurgeMock,
      purgeMock,
    ]) {
      mock.mockReset();
    }
  });

  afterEach(async () => {
    if (mounted) await unmount(mounted);
    mounted = null;
    document.body.innerHTML = '';
  });

  it('lists entries with when they are deleted, filters them by kind and scope, and pages', async () => {
    const cursor = { archived_at: CODER.archived_at, entry_id: 'e-legacy' };
    listMock
      .mockResolvedValueOnce(
        page([CODER, NOTES, LEGACY], { next_cursor: cursor }),
      )
      .mockRejectedValueOnce(new Error('could not load this page'))
      .mockResolvedValueOnce(page([entry({ ...NOTES, entry_id: 'e-old' })]))
      .mockResolvedValue(page([]));
    mountView();

    await waitForCondition(() => rowIds().length === 3);
    expect(listMock).toHaveBeenCalledWith({ ...NO_FILTERS, limit: 50 });
    // The period the list carries is the app-wide one the delete dialogs use.
    expect(archiveRetention.days).toBe(30);
    expect(row('e-coder').textContent).toContain(
      t('archive.row.sessions', { count: 2 }),
    );
    expect(row('e-coder').textContent).toContain('Deleted automatically on');
    expect(row('e-notes').textContent).toContain('Main');
    // Older files are never deleted automatically but can be deleted by hand.
    expect(row('e-legacy').textContent).toContain(
      t('archive.row.neverDeleted'),
    );
    expect(row('e-legacy').textContent).toContain(t('archive.row.deleteOnly'));
    expect(row('e-legacy').querySelector('[role="checkbox"]').disabled).toBe(
      false,
    );

    button(t('archive.loadMore')).click();
    await waitForCondition(() =>
      document.body.textContent.includes('could not load this page'),
    );
    button(t('archive.loadMore')).click();
    await waitForCondition(() => rowIds().length === 4);
    expect(document.body.textContent).not.toContain('could not load this page');
    expect(listMock).toHaveBeenLastCalledWith({
      ...NO_FILTERS,
      cursor,
      limit: 50,
    });
    expect(
      [...document.querySelectorAll('button')].some(
        (item) => item.textContent.trim() === t('archive.loadMore'),
      ),
    ).toBe(false);

    chooseFilter(t('archive.filter.kind'), t('archive.filter.sessions'));
    chooseFilter(t('archive.filter.scope'), 'Main');
    await waitForCondition(() =>
      document.body.textContent.includes(t('archive.emptyFiltered')),
    );
    expect(listMock).toHaveBeenLastCalledWith({
      kind: 'session',
      agentId: 'main',
      projectId: '',
      limit: 50,
    });
  });

  it.each([
    [
      'kind',
      () => t('archive.filter.kind'),
      () => t('archive.filter.sessions'),
      () => t('archive.filter.allKinds'),
    ],
    [
      'scope',
      () => t('archive.filter.scope'),
      () => 'Main',
      () => t('archive.filter.allScopes'),
    ],
  ])(
    'waits for a successful read before declaring %s results empty',
    async (_label, filter, option, all) => {
      listMock.mockResolvedValue(page([NOTES]));
      mountView();
      await waitForCondition(() => rowIds().length === 1);
      for (const label of [option(), all()]) {
        listMock.mockRejectedValueOnce(new Error('failed-filter-read'));
        chooseFilter(filter(), label);
        await waitForCondition(() =>
          document.body.textContent.includes('failed-filter-read'),
        );
        expect(document.querySelector('.empty-state')).toBeNull();
        button(t('common.retry')).click();
        await waitForCondition(() => rowIds().length === 1);
      }
    },
  );

  it.each(['filter change', 'archive refresh'])(
    'pages the current Archive list while an older page still waits after a %s',
    async (change) => {
      const oldPage = Promise.withResolvers();
      const newPage = Promise.withResolvers();
      const cursor = (entryId) => ({
        archived_at: CODER.archived_at,
        entry_id: entryId,
      });
      listMock
        .mockResolvedValueOnce(
          page([CODER], { next_cursor: cursor('e-coder') }),
        )
        .mockReturnValueOnce(oldPage.promise)
        .mockResolvedValueOnce(
          page([NOTES], { next_cursor: cursor('e-notes') }),
        )
        .mockReturnValueOnce(newPage.promise);
      const props = reactiveProps({ archiveRefreshToken: 0 });
      mountView(props);
      await waitForCondition(() => rowIds()[0] === CODER.entry_id);
      button(t('archive.loadMore')).click();
      if (change === 'filter change') {
        chooseFilter(t('archive.filter.kind'), t('archive.filter.sessions'));
      } else {
        props.archiveRefreshToken += 1;
        flushSync();
      }
      await waitForCondition(() => rowIds()[0] === NOTES.entry_id);
      button(t('archive.loadMore')).click();
      expect(listMock).toHaveBeenCalledTimes(4);
      oldPage.resolve(page([CODER]));
      await oldPage.promise;
      flushSync();
      expect(rowIds()).toEqual([NOTES.entry_id]);
      expect(button(t('archive.loadMore')).disabled).toBe(true);
      const appended = entry({ ...NOTES, entry_id: 'e-older-notes' });
      newPage.resolve(page([appended]));
      await waitForCondition(() => rowIds().length === 2);
      expect(rowIds()).toEqual([NOTES.entry_id, appended.entry_id]);
    },
  );

  it('updates earlier deletion dates when another client changes retention between pages', async () => {
    const cursor = { archived_at: NOTES.archived_at, entry_id: NOTES.entry_id };
    listMock
      .mockResolvedValueOnce(
        page([{ ...NOTES, purge_at: null }], {
          next_cursor: cursor,
          retention_days: null,
        }),
      )
      .mockResolvedValueOnce(page([CODER]))
      .mockResolvedValue(page([NOTES, CODER]));
    mountView();
    await waitForCondition(() => row(NOTES.entry_id));
    button(t('archive.loadMore')).click();
    await waitForCondition(() => row(CODER.entry_id));
    const status = (id) =>
      row(id).querySelector('.archive-row__status').textContent;
    expect(status(NOTES.entry_id)).toBe(status(CODER.entry_id));
    expect(archiveRetention.days).toBe(30);
  });

  it('adopts that automatic deletion is paused while vBot cannot read the period', async () => {
    // Settings still report the default period.
    archiveRetention.days = 30;
    const kept = entry({ ...CODER, purge_at: null });
    listMock
      .mockResolvedValueOnce(
        page([kept], { retention_days: null, retention_unknown: true }),
      )
      .mockResolvedValue(page([CODER]));
    const props = reactiveProps({ archiveRefreshToken: 0 });
    mountView(props);

    await waitForCondition(() => rowIds().length === 1);
    expect(archiveRetention.unknown).toBe(true);
    // Neither "never deleted" nor a deletion date.
    expect(row('e-coder').textContent).not.toContain(
      t('archive.row.neverDeleted'),
    );
    expect(row('e-coder').textContent).not.toContain('Deleted automatically');
    expect(archiveDeletionNotice()).toBe(t('archive.deleteNotice.unknown'));

    // A later answer with a readable period ends the pause.
    props.archiveRefreshToken += 1;
    flushSync();
    await waitForCondition(() => !archiveRetention.unknown);
    expect(archiveDeletionNotice()).toBe(
      t('archive.deleteNotice.days', { days: 30 }),
    );
    showMock.mockResolvedValue({
      ...detailOf(kept),
      retention_unknown: true,
      retention_days: null,
    });
    row('e-coder').querySelector('.archive-row__main').click();
    await waitForCondition(() =>
      document.body.textContent.includes(t('archive.detail.retentionUnknown')),
    );
  });

  it('loads when first shown and reloads after archive changes and a new retention period, once shown again when hidden', async () => {
    const first = Promise.withResolvers();
    const second = Promise.withResolvers();
    listMock
      .mockReturnValueOnce(first.promise)
      .mockReturnValueOnce(second.promise)
      .mockResolvedValue(page([CODER], { retention_days: 7 }));
    const props = reactiveProps({ active: false, archiveRefreshToken: 0 });
    mountView(props);
    await Promise.resolve();
    flushSync();
    expect(listMock).not.toHaveBeenCalled();

    props.active = true;
    flushSync();
    expect(listMock).toHaveBeenCalledTimes(1);

    // Saving a period supersedes even a first page still in flight.
    applyArchiveSettings({ retention_days: 14 });
    flushSync();
    await waitForCondition(() => listMock.mock.calls.length === 2);
    first.resolve(page([NOTES]));
    second.resolve(page([CODER], { retention_days: 14 }));
    await waitForCondition(() => row(CODER.entry_id));
    expect(archiveRetention.days).toBe(14);
    expect(listMock).toHaveBeenCalledTimes(2);

    // A refresh already under way when the panel hides must not undo the
    // new period in delete dialogs elsewhere.
    const refresh = Promise.withResolvers();
    listMock.mockReturnValueOnce(refresh.promise);
    props.archiveRefreshToken += 1;
    flushSync();
    expect(listMock).toHaveBeenCalledTimes(3);
    props.active = false;
    flushSync();
    applyArchiveSettings({ retention_days: 7 });
    flushSync();
    refresh.resolve(page([NOTES], { retention_days: 14 }));
    await refresh.promise;
    await Promise.resolve();
    flushSync();
    expect(archiveRetention.days).toBe(7);
    expect(listMock).toHaveBeenCalledTimes(3);
    props.active = true;
    flushSync();
    await waitForCondition(() => listMock.mock.calls.length === 4);
    props.active = false;
    flushSync();
    props.active = true;
    flushSync();
    expect(listMock).toHaveBeenCalledTimes(4);
  });

  it.each([0, 2])(
    'shows Private group members on the archive row and entry page with %s Sessions',
    async (sessionCount) => {
      const group = {
        ...CODER,
        session_count: sessionCount,
        private_agents: [{ agent_id: 'child', name: 'Child' }],
      };
      listMock.mockResolvedValue(page([group]));
      const detail = detailOf(group, {
        possible: false,
        blockers: [
          {
            code: 'private_agent_id_taken',
            agent_id: 'child',
            message: 'Child id is taken',
          },
        ],
      });
      if (!sessionCount) detail.sessions = [];
      showMock.mockResolvedValue(detail);
      mountView();
      await waitForCondition(() => rowIds().length === 1);
      expect(row('e-coder').textContent).toContain(
        t('archive.privateAgentsCount', { count: 1 }),
      );
      row('e-coder').querySelector('.archive-row__main').click();
      await waitForCondition(() =>
        document.getElementById('archive-private-agents'),
      );
      expect(
        document.getElementById('archive-private-agents').parentElement
          .parentElement.textContent,
      ).toContain('Child');
      expect(document.body.textContent).toContain('Child id is taken');
      expect(
        [...document.querySelectorAll('button')].some(
          (element) => element.textContent.trim() === t('archive.restoreAs'),
        ),
      ).toBe(false);
    },
  );

  it('opens Restore as when a restore meets a taken ID and restores under the new ID', async () => {
    const navigation = dialogAwareNavigation();
    const refused = Promise.withResolvers();
    listMock.mockResolvedValue(page([CODER]));
    showMock.mockResolvedValue(detailOf(CODER));
    restoreMock.mockReturnValueOnce(refused.promise).mockResolvedValueOnce({
      entry_id: 'e-coder',
      kind: 'agent',
      subject_id: 'coder',
      restored: { agent_id: 'coder-2' },
      session_count: 2,
      grant_agent_ids: [],
      warnings: [
        {
          code: 'grant_target_missing',
          message: 'Agent manager no longer exists',
          agent_id: 'manager',
        },
      ],
    });
    const onToast = vi.fn();
    const props = reactiveProps({ navigation, onToast, agentsRefreshToken: 0 });
    mountView(props);
    await waitForCondition(() => rowIds().length === 1);

    row('e-coder').querySelector('.archive-row__main').click();
    await waitForCondition(() =>
      document.body.textContent.includes('Release chat'),
    );
    expect(navigation.place).toEqual(['e-coder']);
    expect(showMock).toHaveBeenCalledWith('e-coder');

    button(t('archive.action.restore')).click();
    props.agentsRefreshToken += 1;
    flushSync();
    expect(showMock).toHaveBeenCalledTimes(2);
    refused.reject(
      Object.assign(new Error('an Agent with id coder exists'), {
        code: 'archive_restore_conflict',
        details: {
          data: {
            entry_id: 'e-coder',
            kind: 'agent',
            conflicts: [
              {
                code: 'agent_id_taken',
                id: 'coder',
                message: 'an Agent with id coder exists',
                agent_id: 'coder',
              },
            ],
            fix: 'target_id',
          },
        },
      }),
    );
    await waitForCondition(() =>
      document.getElementById('archive-restore-as-id'),
    );
    const dialog = document.querySelector('[role="dialog"]');
    expect(dialog.textContent).toContain(
      t('archive.restoreAs.title', { name: 'Coder' }),
    );
    expect(dialog.textContent).toContain(
      t('archive.restore.conflict', { id: 'coder' }),
    );

    const input = document.getElementById('archive-restore-as-id');
    input.value = 'coder-2';
    input.dispatchEvent(new Event('input', { bubbles: true }));
    flushSync();
    dialogButton(t('archive.action.restore')).click();

    await waitForCondition(() => onToast.mock.calls.length === 1);
    expect(restoreMock).toHaveBeenLastCalledWith('e-coder', {
      targetId: 'coder-2',
    });
    expect(onToast).toHaveBeenCalledWith({
      title: t('archive.restore.success', { name: 'Coder' }),
      message: t('archive.problem.grantTargetMissing', { agent: 'manager' }),
      variant: 'warn',
    });
    await waitForCondition(() => navigation.place.length === 0);
    expect(document.querySelector('[role="dialog"]')).toBeNull();
  });

  it.each(['domain_error', 'archive_restore_conflict'])(
    'ignores a late %s restore refusal after opening another entry',
    async (code) => {
      const navigation = createStandaloneNavigation();
      const pending = Promise.withResolvers();
      listMock.mockResolvedValue(page([CODER, NOTES]));
      showMock.mockImplementation((id) =>
        Promise.resolve(detailOf(id === CODER.entry_id ? CODER : NOTES)),
      );
      restoreMock
        .mockReturnValueOnce(pending.promise)
        .mockResolvedValue({ warnings: [] });
      mountView({ navigation });
      await waitForCondition(() => rowIds().length === 2);
      navigation.navigate([CODER.entry_id]);
      await waitForCondition(() =>
        document.body.textContent.includes('Release chat'),
      );
      button(t('archive.action.restore')).click();
      navigation.up([]);
      flushSync();
      navigation.navigate([NOTES.entry_id]);
      await waitForCondition(
        () =>
          showMock.mock.calls.length === 2 &&
          document.body.textContent.includes('Release chat'),
      );
      pending.reject(Object.assign(new Error('refused'), { code }));
      await waitForCondition(
        () => !button(t('archive.action.restore')).disabled,
      );
      expect(navigation.place).toEqual([NOTES.entry_id]);
      expect(showMock).toHaveBeenCalledTimes(2);
      expect(document.querySelector('[role="dialog"]')).toBeNull();
      button(t('archive.action.restore')).click();
      await waitForCondition(() => restoreMock.mock.calls.length === 2);
      expect(restoreMock).toHaveBeenLastCalledWith(NOTES.entry_id);
    },
  );

  it.each(['restore', 'purge'])(
    'leaves navigation alone when %s finishes after leaving Settings',
    async (action) => {
      const navigation = createStandaloneNavigation([CODER.entry_id]);
      const pending = Promise.withResolvers();
      listMock.mockResolvedValue(page([CODER]));
      showMock.mockResolvedValue(detailOf(CODER));
      mountView({ navigation });
      await waitForCondition(() =>
        document.getElementById('archive-detail-title'),
      );
      if (action === 'restore') {
        restoreMock.mockReturnValueOnce(pending.promise);
        button(t('archive.action.restore')).click();
      } else {
        purgeMock.mockReturnValueOnce(pending.promise);
        button(t('archive.deletePermanently')).click();
        flushSync();
        dialogButton(t('archive.deletePermanently')).click();
      }
      expect(
        action === 'restore' ? restoreMock : purgeMock,
      ).toHaveBeenCalledTimes(1);
      await unmount(mounted);
      mounted = null;
      pending.resolve({ warnings: [], purged: [{ entry_id: CODER.entry_id }] });
      await pending.promise;
      await tick();
      expect(navigation.place).toEqual([CODER.entry_id]);
      expect(listMock).toHaveBeenCalledTimes(1);
    },
  );

  it('follows the selected row across refresh pages and checks again before confirmation', async () => {
    const cursor = { archived_at: NOTES.archived_at, entry_id: NOTES.entry_id };
    listMock
      .mockResolvedValueOnce(page([CODER]))
      .mockResolvedValueOnce(page([NOTES], { next_cursor: cursor }))
      .mockResolvedValueOnce(page([CODER]))
      .mockResolvedValueOnce(page([NOTES]));
    const props = reactiveProps({ archiveRefreshToken: 0 });
    mountView(props);
    await waitForCondition(() => row(CODER.entry_id));
    select('Coder');
    props.archiveRefreshToken += 1;
    flushSync();
    await waitForCondition(() => rowIds().length === 2);
    expect(listMock).toHaveBeenLastCalledWith({
      ...NO_FILTERS,
      cursor,
      limit: 200,
    });
    expect(
      row(CODER.entry_id)
        .querySelector('[role="checkbox"]')
        .getAttribute('aria-checked'),
    ).toBe('true');
    select('Notes');
    button(t('archive.deletePermanently')).click();
    await waitForCondition(() => document.querySelector('[role="dialog"]'));
    expect(document.querySelector('[role="dialog"]').textContent).toContain(
      t('archive.purgeMany.confirmTitleOne'),
    );
    expect(rowIds()).toEqual([NOTES.entry_id]);
  });

  it('reports the confirmed and uncertain parts separately when a later batch fails', async () => {
    const items = Array.from({ length: 101 }, (_, i) => ({
      ...NOTES,
      entry_id: 'note-' + i,
    }));
    listMock.mockResolvedValue(page(items));
    purgeMock
      .mockResolvedValueOnce({ purged: items.slice(0, 100) })
      .mockRejectedValueOnce(new Error('offline'));
    const onToast = vi.fn();
    mountView({ onToast });
    await waitForCondition(() => rowIds().length === items.length);
    document.querySelector('.archive-list-head [role="checkbox"]').click();
    flushSync();
    button(t('archive.deletePermanently')).click();
    await waitForCondition(() => document.querySelector('[role="dialog"]'));
    dialogButton(t('archive.deletePermanently')).click();
    await waitForCondition(() => onToast.mock.calls.length === 1);
    expect(onToast).toHaveBeenCalledWith({
      title: t('archive.purge.incomplete'),
      message: expect.stringContaining(
        t('archive.purge.batchReport', {
          purged: 100,
          pending: 0,
          skipped: 0,
          gone: 0,
          unknown: 1,
          unsent: 0,
        }),
      ),
      variant: 'error',
    });
    expect(document.body.textContent).toContain(
      t('archive.selection.count', { count: 1 }),
    );
  });

  it('deletes a selection or every matching entry only after a confirmation', async () => {
    listMock.mockResolvedValue(page([CODER, NOTES, LEGACY]));
    previewPurgeMock.mockResolvedValue({
      confirmation_token: 'preview-token',
      count: 2,
      kept: 1,
    });
    purgeMock
      .mockResolvedValueOnce({
        purged: [{ entry_id: 'e-coder' }, { entry_id: 'e-notes' }],
        pending: [],
      })
      .mockResolvedValueOnce({
        purged: [{ entry_id: 'e-coder' }, { entry_id: 'e-notes' }],
        pending: [],
        kept: [{ entry_id: 'e-legacy', reason: 'files' }],
      });
    const onToast = vi.fn();
    const props = reactiveProps({ onToast, archiveRefreshToken: 0 });
    mountView(props);
    await waitForCondition(() => rowIds().length === 3);

    select('Coder');
    select('Notes');
    expect(document.body.textContent).toContain(
      t('archive.selection.count', { count: 2 }),
    );
    button(t('archive.deletePermanently')).click();
    await waitForCondition(() => document.querySelector('[role="dialog"]'));
    const selectedDialog = document.querySelector('[role="dialog"]');
    expect(selectedDialog.textContent).toContain(
      t('archive.purgeMany.confirmTitle', { count: 2 }),
    );
    expect(selectedDialog.textContent).toContain(
      t('archive.purgeMany.confirm'),
    );
    dialogButton(t('common.cancel')).click();
    flushSync();
    expect(purgeMock).not.toHaveBeenCalled();

    button(t('archive.deletePermanently')).click();
    await waitForCondition(() => document.querySelector('[role="dialog"]'));
    dialogButton(t('archive.deletePermanently')).click();
    await waitForCondition(() => onToast.mock.calls.length === 1);
    expect(purgeMock).toHaveBeenCalledWith({
      entryIds: ['e-coder', 'e-notes'],
    });
    expect(onToast).toHaveBeenCalledWith({
      title: t('archive.purge.successMany', { count: 2 }),
      variant: 'success',
    });

    // Every matching entry: the files entry may hold the user's own folders,
    // so deleting everything keeps it.
    await waitForCondition(() =>
      document.body.textContent.includes(t('archive.purgeAll.everything')),
    );
    button(t('archive.purgeAll.everything')).click();
    await waitForCondition(() => document.querySelector('[role="dialog"]'));
    expect(previewPurgeMock).toHaveBeenCalledWith(NO_FILTERS);
    expect(purgeMock).toHaveBeenCalledTimes(1);
    const dialog = document.querySelector('[role="dialog"]');
    expect(dialog.textContent).toContain(t('archive.purgeAll.everythingTitle'));
    expect(dialog.textContent).toContain(
      `${t('archive.purgeAll.everythingBody', { count: 2 })} ${t('archive.purgeAll.keptOne')}`,
    );
    const added = entry({
      ...NOTES,
      entry_id: 'e-added',
      label: 'Added after preview',
    });
    listMock.mockResolvedValue(page([added, CODER, NOTES, LEGACY]));
    props.archiveRefreshToken += 1;
    flushSync();
    await waitForCondition(() => rowIds().length === 4);
    expect(dialog.textContent).toContain(
      t('archive.purgeAll.everythingBody', { count: 2 }),
    );
    expect(previewPurgeMock).toHaveBeenCalledTimes(1);
    dialogButton(t('archive.purgeAll.everythingAction')).click();
    flushSync();
    // The new row is outside the confirmed set, even while deletion runs.
    select(added.label);
    await waitForCondition(() => onToast.mock.calls.length === 2);
    expect(
      row(added.entry_id)
        .querySelector('[role="checkbox"]')
        .getAttribute('aria-checked'),
    ).toBe('true');
    expect(purgeMock).toHaveBeenLastCalledWith({
      confirmationToken: 'preview-token',
    });
    expect(onToast).toHaveBeenLastCalledWith({
      title: t('archive.purge.successMany', { count: 2 }),
      message: t('archive.purge.keptOne'),
      variant: 'success',
    });
  });

  it.each(['one entry', 'a selection'])(
    'closes an open deletion confirmation for %s when another entry opens',
    async (target) => {
      const navigation = createStandaloneNavigation();
      listMock.mockResolvedValue(page([CODER, NOTES]));
      showMock.mockImplementation((id) =>
        Promise.resolve(detailOf(id === CODER.entry_id ? CODER : NOTES)),
      );
      mountView({ navigation });
      await waitForCondition(() => row(CODER.entry_id));
      if (target === 'one entry') {
        navigation.navigate([CODER.entry_id]);
        await waitForCondition(() =>
          document.getElementById('archive-detail-title'),
        );
      } else select(CODER.label);
      button(t('archive.deletePermanently')).click();
      await waitForCondition(() => document.querySelector('[role="dialog"]'));
      navigation.navigate([NOTES.entry_id]);
      await waitForCondition(
        () =>
          document
            .getElementById('archive-detail-title')
            ?.textContent.trim() === NOTES.label,
      );
      expect(document.querySelector('[role="dialog"]')).toBeNull();
      expect(purgeMock).not.toHaveBeenCalled();
    },
  );

  it.each(['open an entry', 'hide and return', 'select and deselect a row'])(
    'retires a bulk-delete preview when users %s',
    async (leave) => {
      const pending = Promise.withResolvers();
      listMock.mockResolvedValue(page([CODER], { next_cursor: 'more' }));
      previewPurgeMock.mockReturnValueOnce(pending.promise);
      showMock.mockResolvedValue(detailOf(CODER));
      const navigation = createStandaloneNavigation();
      const props = reactiveProps({ navigation, active: true });
      mountView(props);
      await waitForCondition(() => row(CODER.entry_id));

      button(t('archive.purgeAll.everything')).click();
      expect(previewPurgeMock).toHaveBeenCalledWith(NO_FILTERS);
      expect(listMock).toHaveBeenCalledTimes(1);
      if (leave === 'open an entry') {
        row(CODER.entry_id).querySelector('.archive-row__main').click();
        await waitForCondition(() => showMock.mock.calls.length === 1);
      } else if (leave === 'select and deselect a row') {
        select('Coder');
        select('Coder');
      } else {
        props.active = false;
        flushSync();
        props.active = true;
        flushSync();
      }
      pending.resolve({
        confirmation_token: 'stale-preview',
        count: 2,
        kept: 0,
      });
      for (let pass = 0; pass < 5; pass++) await Promise.resolve();
      flushSync();

      expect(document.querySelector('[role="dialog"]')).toBeNull();
      expect(purgeMock).not.toHaveBeenCalled();
    },
  );

  it('asks for a new confirmation when a bulk-delete token has expired', async () => {
    const busyEntry = entry({ ...CODER, state: 'restoring' });
    listMock.mockResolvedValue(page([busyEntry], { next_cursor: 'more' }));
    previewPurgeMock
      .mockResolvedValueOnce({
        confirmation_token: 'expired',
        count: 2,
        kept: 0,
      })
      .mockResolvedValueOnce({
        confirmation_token: 'fresh',
        count: 1,
        kept: 0,
      });
    purgeMock
      .mockRejectedValueOnce(
        Object.assign(new Error('expired'), {
          code: 'archive_purge_confirmation_expired',
        }),
      )
      .mockResolvedValueOnce({ purged: [{ entry_id: NOTES.entry_id }] });
    const onToast = vi.fn();
    mountView({ onToast });
    await waitForCondition(() => row(CODER.entry_id));

    button(t('archive.purgeAll.everything')).click();
    await waitForCondition(() => document.querySelector('[role="dialog"]'));
    dialogButton(t('archive.purgeAll.everythingAction')).click();
    await waitForCondition(() => onToast.mock.calls.length === 1);
    expect(onToast).toHaveBeenLastCalledWith({
      title: t('archive.purge.error'),
      message: t('archive.purgeAll.confirmationExpired'),
      variant: 'error',
    });
    expect(purgeMock).toHaveBeenCalledTimes(1);

    button(t('archive.purgeAll.everything')).click();
    await waitForCondition(() => document.querySelector('[role="dialog"]'));
    expect(purgeMock).toHaveBeenCalledTimes(1);
    dialogButton(t('archive.purgeAll.everythingAction')).click();
    await waitForCondition(() => onToast.mock.calls.length === 2);
    expect(purgeMock).toHaveBeenLastCalledWith({ confirmationToken: 'fresh' });
  });

  it('shows a Project Agent by its Team id even when an Identity Agent shares that id', async () => {
    const session = { ...NOTES, agent_id: 'reviewer', project_id: 'demo' };
    listMock.mockResolvedValue(page([session]));
    showMock.mockResolvedValue(detailOf(session));
    mountView({
      agents: [{ id: 'reviewer', name: 'Unrelated personal Agent' }],
      projects: [{ project_id: 'demo', display_name: 'Sample project' }],
    });
    await waitForCondition(() => row(session.entry_id));
    expect(row(session.entry_id).textContent).toContain(
      t('archive.row.agentInProject', {
        agent: 'reviewer',
        project: 'Sample project',
      }),
    );
    row(session.entry_id).querySelector('.archive-row__main').click();
    await waitForCondition(() => document.querySelector('.archive-facts'));
    expect(document.querySelector('.archive-facts').textContent).toContain(
      'reviewer',
    );
  });

  it('shows distinct Project Sessions and counts Reflections beyond the first page', async () => {
    const project = entry({
      entry_id: 'e-project',
      kind: 'project',
      subject_id: 'demo',
      session_count: 102,
      review_fork_count: 2,
    });
    const sessions = Array.from({ length: 100 }, (_, i) => ({
      project_id: 'demo',
      agent_id: 'coder',
      session_id: 'session-' + i,
    }));
    // These addresses have the same concatenated ids.
    sessions[0].session_id = 'notes';
    sessions[1].agent_id = 'scoder';
    sessions[1].session_id = 'note';
    listMock.mockResolvedValue(page([project]));
    showMock.mockResolvedValue({ ...detailOf(project), sessions });
    mountView({ navigation: createStandaloneNavigation([project.entry_id]) });
    await waitForCondition(() =>
      document.getElementById('archive-detail-sessions'),
    );
    const titles = document.querySelectorAll(
      '[aria-labelledby="archive-detail-sessions"] .archive-item__title',
    );
    expect(titles).toHaveLength(100);
    expect(titles[0].textContent.trim()).toBe('notes');
    expect(titles[1].textContent.trim()).toBe('note');
    expect(
      document.querySelector(
        '[aria-labelledby="archive-detail-reflections"] .archive-item--more',
      )?.textContent,
    ).toContain(t('archive.detail.moreReflections', { count: 2 }));
  });

  it('shows the review forks of a Session entry as its Reflections', async () => {
    const notes = entry({ ...NOTES, session_count: 3, review_fork_count: 2 });
    const member = (sessionId, title, reviewFork) => ({
      session_id: sessionId,
      project_id: null,
      agent_id: 'main',
      title,
      created_at: '2026-09-01T10:00:00+00:00',
      last_activity_at: '2026-09-19T10:00:00+00:00',
      review_fork: reviewFork,
    });
    listMock.mockResolvedValue(page([notes]));
    showMock.mockResolvedValue({
      ...detailOf(notes),
      sessions: [
        member('notes', 'Notes', false),
        member('review-1', 'Main: Notes', true),
        member('review-2', 'Main: Notes', true),
      ],
    });
    mountView({ navigation: createStandaloneNavigation() });

    await waitForCondition(() => rowIds().length === 1);
    expect(row('e-notes').textContent).toContain(t('archive.row.oneSession'));
    expect(row('e-notes').textContent).toContain(
      t('archive.row.reflections', { count: 2 }),
    );

    row('e-notes').querySelector('.archive-row__main').click();
    await waitForCondition(() =>
      document.getElementById('archive-detail-reflections'),
    );
    const section = (id) => document.getElementById(id).closest('section');
    const titles = (id) =>
      [...section(id).querySelectorAll('.archive-item__title')].map((item) =>
        item.textContent.trim(),
      );
    expect(titles('archive-detail-sessions')).toEqual(['Notes']);
    expect(titles('archive-detail-reflections')).toEqual([
      t('archive.detail.reflection'),
      t('archive.detail.reflection'),
    ]);
    expect(
      section('archive-detail-reflections').querySelector(
        '.archive-detail__count',
      ).textContent,
    ).toBe('2');
  });

  it('reloads on archive changes and says when the shown entry is gone', async () => {
    const navigation = createStandaloneNavigation(['e-gone']);
    const props = reactiveProps({ navigation, archiveRefreshToken: 0 });
    listMock.mockResolvedValue(page([CODER]));
    showMock.mockRejectedValue(
      Object.assign(new Error('unknown archive entry'), {
        code: 'archive_entry_not_found',
      }),
    );
    mountView(props);

    await waitForCondition(() =>
      document.body.textContent.includes(t('archive.detail.notFound')),
    );
    button(t('archive.detail.backToList')).click();
    await waitForCondition(() => rowIds().length === 1);
    const loads = listMock.mock.calls.length;

    props.archiveRefreshToken += 1;
    flushSync();
    await waitForCondition(() => listMock.mock.calls.length === loads + 1);
    expect(listMock).toHaveBeenLastCalledWith({ ...NO_FILTERS, limit: 50 });
  });
});
