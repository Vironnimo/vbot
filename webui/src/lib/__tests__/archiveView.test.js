import { beforeEach, describe, expect, it } from 'vitest';

import {
  archiveDeletionText,
  archiveErrorText,
  archiveRow,
  canRestoreAs,
  permanentDeleteNotice,
  purgeResultToast,
  restoreProblemText,
  RETENTION_UNKNOWN,
} from '../archiveView.js';
import { init, t } from '../i18n.js';

const NAMES = { agentNames: new Map(), projectNames: new Map() };

function entry(fields) {
  return {
    entry_id: 'e1',
    kind: 'agent',
    state: 'archived',
    subject_id: 'coder',
    label: 'Coder',
    archived_at: '2026-09-20T10:00:00+00:00',
    purge_at: null,
    session_count: 1,
    restorable: true,
    accepts_target_id: true,
    ...fields,
  };
}

describe('archive view rules', () => {
  beforeEach(() => init('en'));

  it.each([
    [
      'an entry being archived',
      { state: 'archiving' },
      30,
      'archive.state.archiving',
      false,
    ],
    [
      'an entry being restored',
      { state: 'restoring' },
      30,
      'archive.state.restoring',
      false,
    ],
    [
      'an entry being deleted',
      { state: 'purging' },
      30,
      'archive.row.purging',
      true,
    ],
    ['an entry kept from deletion', {}, 30, 'archive.row.neverDeleted', true],
    ['any entry while deletion is off', {}, null, '', true],
    // Not "never deleted": the period is unknown, so nothing is deleted for now.
    ['any entry while the period is unknown', {}, RETENTION_UNKNOWN, '', true],
  ])(
    'states what happens next to %s',
    (_name, fields, days, key, purgeable) => {
      const row = archiveRow(entry(fields), { retentionDays: days, ...NAMES });
      expect(row.status).toBe(key ? t(key) : '');
      expect(row.purgeable).toBe(purgeable);
    },
  );

  it.each([
    ['an entry without review forks', { session_count: 2 }, 2, 0],
    [
      'a Session entry with the review forks that followed it',
      { kind: 'session', session_count: 3, review_fork_count: 2 },
      1,
      2,
    ],
  ])(
    'counts the Sessions and Reflections of %s',
    (_name, fields, sessions, reflections) => {
      const row = archiveRow(entry(fields), { retentionDays: 30, ...NAMES });
      expect(row.sessions).toBe(
        sessions === 1
          ? t('archive.row.oneSession')
          : t('archive.row.sessions', { count: sessions }),
      );
      expect(row.reflections).toBe(
        reflections ? t('archive.row.reflections', { count: reflections }) : '',
      );
    },
  );

  it.each([
    [
      'older files',
      { kind: 'files', may_hold_user_folders: true },
      'archive.row.neverDeletedFiles',
      'archive.detail.neverDeletedFiles',
    ],
    [
      'an entry that may hold folders of the user',
      { may_hold_user_folders: true },
      'archive.row.neverDeletedFolders',
      'archive.row.neverDeletedFolders',
    ],
    [
      'an entry found without its record',
      { origin: 'recovered' },
      'archive.row.neverDeletedRecovered',
      'archive.detail.neverDeletedRecovered',
    ],
  ])(
    'says why retention never deletes %s',
    (_name, fields, rowKey, detailKey) => {
      const kept = entry(fields);
      const row = archiveRow(kept, { retentionDays: 30, ...NAMES });
      expect(row.statusHint).toBe(t(rowKey));
      expect(archiveDeletionText(kept, 30)).toBe(t(detailKey));
    },
  );

  it.each([
    [null, 'archive.retention.off'],
    [RETENTION_UNKNOWN, 'archive.detail.retentionUnknown'],
  ])('says what retention does while the period is %s', (days, detailKey) => {
    expect(archiveDeletionText(entry({}), days)).toBe(t(detailKey));
  });

  it.each([
    ['an Agent', { kind: 'agent' }, null, true],
    // The server counts a Session's review forks with it but lets it take a new id.
    ['a Session', { kind: 'session', session_count: 3 }, null, true],
    [
      'a Session batch',
      { kind: 'session', session_count: 3, accepts_target_id: false },
      null,
      false,
    ],
    [
      'Extension Sessions',
      { kind: 'owner_group', accepts_target_id: false },
      null,
      false,
    ],
    [
      'an Agent whose ID is taken',
      { kind: 'agent' },
      { blockers: [{ code: 'agent_id_taken', agent_id: 'coder' }] },
      true,
    ],
    [
      'an owner whose Private Agent id is taken',
      { kind: 'agent' },
      { blockers: [{ code: 'private_agent_id_taken', agent_id: 'child' }] },
      false,
    ],
    [
      'an Agent missing its files',
      { kind: 'agent' },
      { blockers: [{ code: 'payload_missing' }] },
      false,
    ],
  ])(
    'offers Restore as for %s only when a new ID helps',
    (_name, fields, check, expected) => {
      expect(canRestoreAs(entry(fields), check)).toBe(expected);
    },
  );

  it('words known restore problems with their facts and shows the server message for others', () => {
    expect(restoreProblemText({ code: 'payload_unavailable' })).toBe(
      t('archive.problem.payloadUnavailable'),
    );
    expect(
      restoreProblemText({ code: 'scope_missing', project_id: 'vbot' }),
    ).toBe(t('archive.problem.projectMissing', { project: 'vbot' }));
    expect(
      restoreProblemText({
        code: 'session_address_taken',
        addresses: [
          { agent_id: 'east', session_id: 'dock' },
          { agent_id: 'east', project_id: 'shop', session_id: 'dock' },
          { agent_id: 'west', project_id: 'shop', session_id: 'dock' },
          { agent_id: 'west', project_id: 'shop', session_id: 'dock' },
          { session_id: 'review' },
        ],
      }),
    ).toBe(
      t('archive.problem.sessionTaken', {
        addresses: 'east/dock, east@shop/dock, west@shop/dock, review',
      }),
    );
    expect(
      restoreProblemText({
        code: 'scope_unavailable',
        project_id: 'vbot',
        agent_id: 'builder',
      }),
    ).toBe(
      t('archive.problem.scopeUnavailable', {
        project: 'vbot',
        agent: 'builder',
      }),
    );
    expect(
      restoreProblemText(
        { code: 'workspace_path_taken', path: '/w/coder' },
        { warning: true },
      ),
    ).toBe(t('archive.problem.workspaceTakenWarning', { path: '/w/coder' }));
    expect(
      restoreProblemText({ code: 'future_problem', message: 'Server says no' }),
    ).toBe('Server says no');
  });

  it.each([
    [
      'an interrupted restore that cannot finish',
      { state: 'restoring', path: '/data/agents/coder', message: 'Move it.' },
      () => 'Move it.',
    ],
    [
      'an entry being deleted',
      { state: 'purging', message: 'it is being deleted' },
      () => t('archive.problem.entryPurging'),
    ],
    [
      'an entry another operation uses',
      { state: 'archiving' },
      () => t('archive.problem.entryBusy'),
    ],
  ])('says why %s is busy', (_name, busy, expected) => {
    expect(restoreProblemText({ code: 'entry_busy', ...busy })).toBe(
      expected(),
    );
    const error = {
      code: 'archive_entry_busy',
      message: 'archive entry e1 is busy',
      details: { data: { entry_id: 'e1', ...busy } },
    };
    expect(archiveErrorText(error)).toBe(expected());
  });

  it.each([
    [
      'what was deleted and what vBot finishes later',
      { purged: [{}, {}], pending: [{ reason: 'stopped' }] },
      () => ({
        title: t('archive.purge.successMany', { count: 2 }),
        message: t('archive.purge.pendingOne'),
        variant: 'warn',
      }),
    ],
    [
      'both permanent deletions and entries already removed by another action',
      { purged: [{}], gone: ['e1'] },
      () => ({
        title: t('archive.purge.successOne'),
        message: t('archive.purge.goneOne'),
        variant: 'success',
      }),
    ],
    [
      'entries another action already removed as done',
      { purged: [], gone: ['e1', 'e2'] },
      () => ({
        title: t('archive.purge.goneMany', { count: 2 }),
        variant: 'info',
      }),
    ],
    [
      'entries kept because another action holds them or the delete failed',
      {
        skipped: [
          { entry_id: 'e1', reason: 'busy', state: 'restoring' },
          { entry_id: 'e2', reason: 'OSError', state: 'archived' },
        ],
      },
      () => ({
        title: t('archive.purge.busyOne'),
        message: t('archive.purge.failedOne'),
        variant: 'warn',
      }),
    ],
    [
      'entries kept because they may hold folders of the user, without a warning',
      { purged: [], kept: [{ entry_id: 'e1', reason: 'files' }] },
      () => ({ title: t('archive.purge.keptOne'), variant: 'info' }),
    ],
    [
      'that nothing was deleted',
      {},
      () => ({ title: t('archive.purge.nothing'), variant: 'info' }),
    ],
  ])('words a purge result: %s', (_name, result, expected) => {
    expect(purgeResultToast(result)).toEqual(expected());
  });

  it.each([
    [{ purged: true }, 'Gone for good', 'success'],
    [{ purge_pending: true, purge_reason: 'stopped' }, 'archive.deletePending'],
    [{ purge_reason: 'gone' }, 'archive.deleteGone'],
    [{ purge_reason: 'busy' }, 'archive.deleteBusy'],
    [{ purge_reason: 'usage_import_failed' }, 'archive.deleteKept'],
  ])(
    'says what a permanent delete did for %o',
    (result, text, variant = 'warn') => {
      expect(permanentDeleteNotice(result, 'Gone for good')).toEqual({
        text: text === 'Gone for good' ? text : t(text),
        variant,
      });
    },
  );
});
