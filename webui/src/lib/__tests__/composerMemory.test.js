// @vitest-environment jsdom

import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import {
  clearDraft,
  flushComposerMemory,
  getDraft,
  getHistory,
  getPendingAttachments,
  pushHistory,
  resetComposerMemory,
  setPendingAttachments,
  setDraft,
} from '../composerMemory.js';

beforeEach(() => {
  localStorage.clear();
  resetComposerMemory();
});

afterEach(() => {
  resetComposerMemory();
  localStorage.clear();
});

describe('composerMemory drafts', () => {
  it('returns an empty draft for an unknown or blank key', () => {
    expect(getDraft('agent::session')).toBe('');
    expect(getDraft('')).toBe('');
  });

  it('stores and reads back a per-session draft', () => {
    setDraft('agent::one', 'half a thought');
    setDraft('agent::two', 'a different thought');

    expect(getDraft('agent::one')).toBe('half a thought');
    expect(getDraft('agent::two')).toBe('a different thought');
  });

  it.each([
    ['set to empty text', () => setDraft('agent::one', '')],
    ['cleared explicitly', () => clearDraft('agent::one')],
  ])('clears a draft %s', (_label, clear) => {
    setDraft('agent::one', 'something');
    clear();

    expect(getDraft('agent::one')).toBe('');
  });

  it('evicts the oldest sessions past the cap', () => {
    for (let index = 0; index < 90; index += 1) {
      setDraft(`agent::s${index}`, `draft ${index}`);
    }

    // The 80-session cap drops the oldest while keeping the most recent.
    expect(getDraft('agent::s0')).toBe('');
    expect(getDraft('agent::s9')).toBe('');
    expect(getDraft('agent::s10')).toBe('draft 10');
    expect(getDraft('agent::s89')).toBe('draft 89');
  });

  it('persists drafts to localStorage on flush', () => {
    setDraft('agent::one', 'keep me');
    flushComposerMemory();

    const stored = JSON.parse(localStorage.getItem('vbot.composer.drafts.v1'));
    expect(stored['agent::one']).toBe('keep me');
  });

  it('keeps unsent Quick Chat text and attachment references in the popup across reload', async () => {
    const key = '~quick:window';
    const attachment = {
      attachment_id: 'photo',
      filename: 'private.png',
      media_type: 'image/png',
    };
    setDraft(key, 'private question');
    setPendingAttachments(key, [attachment]);
    const files = [{ path: 'report.md', root: '/work' }];
    setDraft('agent::one', 'ordinary draft @report.md', files);
    flushComposerMemory();
    expect(JSON.stringify(localStorage)).not.toContain('private');

    vi.resetModules();
    const reloaded = await import('../composerMemory.js');
    expect(reloaded.getDraft(key)).toBe('private question');
    expect(reloaded.getPendingAttachments(key)).toEqual([attachment]);
    expect(reloaded.getDraft('~quick:another')).toBe('');
    reloaded.clearDraft(key);
    reloaded.setPendingAttachments(key, []);
    reloaded.flushComposerMemory();
    expect(JSON.stringify(sessionStorage)).not.toContain('private');
    expect(reloaded.getDraft('agent::one')).toBe('ordinary draft @report.md');
    expect(reloaded.getDraftFiles('agent::one')).toEqual(files);
  });
});

describe('composerMemory history', () => {
  it('returns an empty history for an unknown or blank key', () => {
    expect(getHistory('agent')).toEqual([]);
    expect(getHistory('')).toEqual([]);
  });

  it.each([
    [
      'records sent messages newest-first',
      ['first', 'second'],
      ['second', 'first'],
    ],
    ['ignores a consecutive duplicate send', ['same', 'same'], ['same']],
    [
      'floats a reused message back to the top without duplicating it',
      ['a', 'b', 'a'],
      ['a', 'b'],
    ],
    ['trims entries and skips blank sends', ['  spaced  ', '   '], ['spaced']],
  ])('%s', (_label, sends, history) => {
    for (const text of sends) {
      pushHistory('agent', text);
    }

    expect(getHistory('agent')).toEqual(history);
  });

  it('keeps history scoped per agent', () => {
    pushHistory('agent-a', 'for a');
    pushHistory('agent-b', 'for b');

    expect(getHistory('agent-a')).toEqual(['for a']);
    expect(getHistory('agent-b')).toEqual(['for b']);
  });

  it('caps history length per agent', () => {
    for (let index = 0; index < 120; index += 1) {
      pushHistory('agent', `message ${index}`);
    }

    const history = getHistory('agent');
    expect(history).toHaveLength(100);
    expect(history[0]).toBe('message 119');
    expect(history[99]).toBe('message 20');
  });
});

describe('composerMemory /secret text', () => {
  it.each(['/secret GITHUB_TOKEN ghp_value', '  /SECRET API --once s3cr3t'])(
    'never keeps %j as a draft or in the send history',
    (text) => {
      setDraft('agent::one', '/secret');
      setDraft('agent::one', text);
      pushHistory('agent', text);
      flushComposerMemory();

      expect(getDraft('agent::one')).toBe('');
      expect(getHistory('agent')).toEqual([]);
      for (const key of [
        'vbot.composer.drafts.v1',
        'vbot.composer.history.v1',
      ]) {
        expect(localStorage.getItem(key) ?? '').not.toContain('secret');
      }
    },
  );

  it('keeps other commands and a bare /secret', () => {
    setDraft('agent::one', '/secret');
    pushHistory('agent', '/secrets list');

    expect(getDraft('agent::one')).toBe('/secret');
    expect(getHistory('agent')).toEqual(['/secrets list']);
  });
});

describe('API keys in composer memory', () => {
  it('purges previously stored keys and Secret arguments during hydration', async () => {
    const key = `ghp_${'a'.repeat(36)}`;
    localStorage.setItem(
      'vbot.composer.drafts.v1',
      JSON.stringify({
        'agent::one': `use ${key}`,
        'agent::two': 'safe',
      }),
    );
    localStorage.setItem(
      'vbot.composer.history.v1',
      JSON.stringify({
        agent: [`use ${key}`, '/secret name -- private', null, 'safe'],
      }),
    );
    vi.resetModules();
    const restored = await import('../composerMemory.js');
    expect(restored.getDraft('agent::one')).toBe('');
    expect(restored.getDraft('agent::two')).toBe('safe');
    expect(restored.getHistory('agent')).toEqual(['safe']);
    expect(localStorage.getItem('vbot.composer.drafts.v1')).not.toContain(key);
    expect(localStorage.getItem('vbot.composer.history.v1')).not.toContain(key);
    expect(localStorage.getItem('vbot.composer.history.v1')).not.toContain(
      'private',
    );
  });

  it('does not retain a typed key or its candidate prefix in drafts and history', () => {
    const key = `ghp_${'a'.repeat(36)}`;
    setDraft('agent::one', 'ordinary draft');
    flushComposerMemory();
    setDraft('agent::one', 'use ghp_');
    setDraft('agent::one', `use ${key}`);
    pushHistory('agent', `use ${key}`);
    flushComposerMemory();
    expect(getDraft('agent::one')).toBe('');
    expect(getHistory('agent')).toEqual([]);
    expect(localStorage.getItem('vbot.composer.drafts.v1')).not.toContain(key);
    expect(
      localStorage.getItem('vbot.composer.history.v1') ?? '',
    ).not.toContain(key);
  });
});

describe('composerMemory attachments', () => {
  it('keeps uploaded attachments isolated to their session', () => {
    setPendingAttachments('agent-one::session-one', [
      {
        attachment_id: 'attachment-one',
        filename: 'image1.png',
        media_type: 'image/png',
      },
    ]);

    expect(getPendingAttachments('agent-one::session-one')).toEqual([
      {
        attachment_id: 'attachment-one',
        filename: 'image1.png',
        media_type: 'image/png',
      },
    ]);
    expect(getPendingAttachments('agent-two::session-two')).toEqual([]);
  });

  it('persists only completed attachment metadata', () => {
    setPendingAttachments('agent::session', [
      {
        attachment_id: '',
        filename: 'uploading.png',
        media_type: 'image/png',
        uploading: true,
      },
      {
        attachment_id: 'attachment-one',
        filename: 'image1.png',
        media_type: 'image/png',
        preview_url: 'blob:temporary-preview',
      },
    ]);
    flushComposerMemory();

    expect(
      JSON.parse(localStorage.getItem('vbot.composer.attachments.v1')),
    ).toEqual({
      'agent::session': [
        {
          attachment_id: 'attachment-one',
          filename: 'image1.png',
          media_type: 'image/png',
        },
      ],
    });
  });
});

describe('composerMemory across browser tabs', () => {
  const DRAFTS = 'vbot.composer.drafts.v1';
  const HISTORY = 'vbot.composer.history.v1';
  const ATTACHMENTS = 'vbot.composer.attachments.v1';

  // Each module instance stands for one tab sharing the origin's storage.
  async function openTab() {
    vi.resetModules();
    return import('../composerMemory.js');
  }

  function storedDrafts() {
    return JSON.parse(localStorage.getItem(DRAFTS));
  }

  function announceStorageWrite(key, newValue = localStorage.getItem(key)) {
    window.dispatchEvent(
      new StorageEvent('storage', {
        key,
        newValue,
        storageArea: localStorage,
      }),
    );
  }

  it('retains local changes after a failed persist until storage accepts them', () => {
    const attachment = {
      attachment_id: 'first',
      filename: 'first.pdf',
      media_type: 'application/pdf',
    };
    const write = vi
      .spyOn(Storage.prototype, 'setItem')
      .mockImplementation(() => {
        throw new DOMException('Storage is full', 'QuotaExceededError');
      });
    try {
      setDraft('alpha::s1', 'first draft');
      pushHistory('alpha', 'first send');
      setPendingAttachments('alpha::s1', [attachment]);
      flushComposerMemory();
      expect(getDraft('alpha::s1')).toBe('first draft');
      expect(getHistory('alpha')).toEqual(['first send']);
      expect(getPendingAttachments('alpha::s1')).toEqual([attachment]);
    } finally {
      write.mockRestore();
    }

    setDraft('alpha::s2', 'second draft');
    pushHistory('alpha', 'second send');
    setPendingAttachments('alpha::s2', [
      { ...attachment, attachment_id: 'second' },
    ]);
    flushComposerMemory();

    expect(getDraft('alpha::s1')).toBe('first draft');
    expect(getHistory('alpha')).toEqual(['second send', 'first send']);
    expect(getPendingAttachments('alpha::s1')).toEqual([attachment]);
    expect(storedDrafts()).toEqual({
      'alpha::s1': 'first draft',
      'alpha::s2': 'second draft',
    });
    expect(JSON.parse(localStorage.getItem(HISTORY)).alpha).toEqual([
      'second send',
      'first send',
    ]);
    expect(JSON.parse(localStorage.getItem(ATTACHMENTS))['alpha::s1']).toEqual([
      attachment,
    ]);
  });

  it.each([
    'before removal',
    'before storage event',
    'after storage event',
    'before delayed storage event',
  ])(
    'merges a completed upload %s without restoring a remotely sent attachment',
    async (completion) => {
      const tab = await openTab();
      const key = 'alpha::s1';
      const first = {
        attachment_id: 'first',
        filename: 'first.pdf',
        media_type: 'application/pdf',
      };
      const second = {
        attachment_id: 'second',
        filename: 'second.pdf',
        media_type: 'application/pdf',
      };
      tab.setPendingAttachments(key, [first]);
      tab.flushComposerMemory();
      const finishUpload = () =>
        tab.setPendingAttachments(key, [
          ...tab.getPendingAttachments(key),
          second,
        ]);
      if (completion === 'before removal') finishUpload();
      localStorage.setItem(ATTACHMENTS, '{}');
      if (
        completion === 'before storage event' ||
        completion === 'before delayed storage event'
      )
        finishUpload();
      if (completion === 'before delayed storage event')
        tab.flushComposerMemory();
      announceStorageWrite(ATTACHMENTS, '{}');
      if (completion === 'after storage event') finishUpload();
      expect(tab.getPendingAttachments(key)).toEqual([second]);
      tab.flushComposerMemory();
      expect(JSON.parse(localStorage.getItem(ATTACHMENTS))).toEqual({
        [key]: [second],
      });
    },
  );

  it("keeps the other tab's drafts and history when persisting", async () => {
    const tabA = await openTab();
    const tabB = await openTab();

    tabA.setDraft('alpha::s1', 'long draft typed in tab A');
    tabA.pushHistory('alpha', 'message sent from tab A');
    tabA.flushComposerMemory();
    tabB.setDraft('alpha::s2', 'x');
    tabB.pushHistory('alpha', 'message sent from tab B');
    tabB.flushComposerMemory();

    expect(storedDrafts()).toEqual({
      'alpha::s1': 'long draft typed in tab A',
      'alpha::s2': 'x',
    });
    expect(JSON.parse(localStorage.getItem(HISTORY))).toEqual({
      alpha: ['message sent from tab B', 'message sent from tab A'],
    });
  });

  it.each(['ordinary write', 'rename before clear', 'rename after clear'])(
    'does not resurrect a draft another tab sent during an %s',
    async (operation) => {
      localStorage.setItem(
        DRAFTS,
        JSON.stringify({ 'alpha::s1': 'sent text' }),
      );
      const tabA = await openTab();
      const tabB = await openTab();

      if (operation === 'rename before clear') {
        tabB.renameComposerAgent('alpha', 'gamma');
      }
      tabA.clearDraft('alpha::s1');
      tabA.flushComposerMemory();
      if (operation === 'rename after clear') {
        tabB.renameComposerAgent('alpha', 'gamma');
      }
      tabB.setDraft('beta::s2', 'unrelated');
      tabB.flushComposerMemory();

      expect(storedDrafts()).toEqual({ 'beta::s2': 'unrelated' });
    },
  );

  it('carries an unsaved draft removal through a rename another tab already saved', async () => {
    localStorage.setItem(DRAFTS, JSON.stringify({ 'alpha::s1': 'sent text' }));
    const tabA = await openTab();
    const tabB = await openTab();
    tabA.renameComposerAgent('alpha', 'gamma');
    tabA.flushComposerMemory();
    tabB.clearDraft('alpha::s1');
    tabB.renameComposerAgent('alpha', 'gamma');
    tabB.flushComposerMemory();

    expect(storedDrafts()).toEqual({});
  });

  it.each(['before', 'after'])(
    "keeps another tab's next draft saved %s local send confirmation",
    async (when) => {
      const key = 'alpha::s1';
      localStorage.setItem(DRAFTS, JSON.stringify({ [key]: 'sent text' }));
      const tabA = await openTab();
      const tabB = await openTab();

      // The storage event has not yet reached the tab confirming the send.
      if (when === 'after') tabA.clearDraft(key);
      tabB.setDraft(key, 'next draft');
      tabB.flushComposerMemory();
      if (when === 'before') tabA.clearDraft(key);
      tabA.flushComposerMemory();

      expect(storedDrafts()).toEqual({ [key]: 'next draft' });
      expect(tabA.getDraft(key)).toBe('next draft');
    },
  );

  it.each(['unsaved', 'saved before the event'])(
    "adopts another tab's writes while keeping %s local edits",
    async (localState) => {
      const tabB = await openTab();
      tabB.setDraft('alpha::local', 'still typing here');
      tabB.pushHistory('alpha', 'local send');

      localStorage.setItem(
        DRAFTS,
        JSON.stringify({ 'alpha::s1': 'from tab A', 'alpha::local': 'older' }),
      );
      localStorage.setItem(HISTORY, JSON.stringify({ alpha: ['remote send'] }));
      const draftEvent = localStorage.getItem(DRAFTS);
      const historyEvent = localStorage.getItem(HISTORY);
      if (localState === 'saved before the event') tabB.flushComposerMemory();
      announceStorageWrite(DRAFTS, draftEvent);
      announceStorageWrite(HISTORY, historyEvent);

      expect(tabB.getDraft('alpha::s1')).toBe('from tab A');
      expect(tabB.getDraft('alpha::local')).toBe('still typing here');
      expect(tabB.getHistory('alpha')).toEqual(['local send', 'remote send']);

      localStorage.setItem(DRAFTS, JSON.stringify({}));
      announceStorageWrite(DRAFTS);

      expect(tabB.getDraft('alpha::s1')).toBe('');
      expect(tabB.getDraft('alpha::local')).toBe(
        localState === 'unsaved' ? 'still typing here' : '',
      );
    },
  );

  it.each(['persisted', 'pending'])(
    "moves a renamed Agent's composer memory with %s sends in every tab",
    async (sends) => {
      localStorage.setItem(
        HISTORY,
        JSON.stringify({ gamma: ['former gamma'] }),
      );
      const tabA = await openTab();
      const tabB = await openTab();
      const remoteAttachment = {
        attachment_id: 'remote',
        filename: 'remote.pdf',
        media_type: 'application/pdf',
      };
      const localAttachment = {
        ...remoteAttachment,
        attachment_id: 'local',
        filename: 'local.pdf',
      };
      // The rename also reaches stored attachments whose event has not arrived.
      localStorage.setItem(
        ATTACHMENTS,
        JSON.stringify({ 'alpha::s1': [remoteAttachment] }),
      );
      tabA.setDraft('alpha::s1', 'draft in tab A');
      tabA.pushHistory('alpha', 'sent as alpha');
      tabA.pushHistory('gamma', 'sent as gamma');
      if (sends === 'persisted') tabA.flushComposerMemory();
      tabB.setDraft('alpha::~draft-0', 'unsaved draft in tab B');
      tabB.setDraft('beta::s1', 'other Agent');
      tabB.setDraft('alpha::active::generation', 'reused Agent');
      tabB.setPendingAttachments('alpha::~draft-0', [localAttachment]);
      tabB.setPendingAttachments('alpha::active::generation', [
        localAttachment,
      ]);

      // Every open tab hears of the rename and applies it.
      for (const tab of [tabA, tabB]) {
        tab.renameComposerAgent('alpha', 'gamma', [
          { agent_id: 'alpha', session_id: 'active', run_id: 'r' },
          {
            agent_id: 'alpha',
            project_id: 'project',
            session_id: 's1',
            run_id: 'p',
          },
        ]);
        tab.flushComposerMemory();
        expect(tab.getPendingAttachments('gamma::s1')).toEqual([
          remoteAttachment,
        ]);
        expect(tab.getPendingAttachments('alpha::s1')).toEqual([]);
      }

      expect(storedDrafts()).toEqual({
        'gamma::s1': 'draft in tab A',
        'gamma::~draft-0': 'unsaved draft in tab B',
        'beta::s1': 'other Agent',
        'alpha::active::generation': 'reused Agent',
      });
      expect(JSON.parse(localStorage.getItem(HISTORY))).toEqual({
        gamma: ['sent as alpha', 'sent as gamma', 'former gamma'],
      });
      expect(tabB.getDraft('gamma::~draft-0')).toBe('unsaved draft in tab B');
      expect(tabA.getHistory('gamma')).toEqual([
        'sent as alpha',
        'sent as gamma',
        'former gamma',
      ]);
      expect(tabA.getHistory('alpha')).toEqual([]);
      expect(JSON.parse(localStorage.getItem(ATTACHMENTS))).toEqual({
        'gamma::s1': [remoteAttachment],
        'gamma::~draft-0': [localAttachment],
        'alpha::active::generation': [localAttachment],
      });

      // An empty rename must finish too, before the old id is reused later.
      tabA.renameComposerAgent('empty', 'renamed');
      tabA.flushComposerMemory();
      tabB.setPendingAttachments('empty::reused', [remoteAttachment]);
      tabB.flushComposerMemory();
      tabA.setPendingAttachments('beta::unrelated', [localAttachment]);
      tabA.flushComposerMemory();
      expect(tabA.getPendingAttachments('empty::reused')).toEqual([
        remoteAttachment,
      ]);
      expect(tabA.getPendingAttachments('renamed::reused')).toEqual([]);
      expect(
        JSON.parse(localStorage.getItem(ATTACHMENTS))['empty::reused'],
      ).toEqual([remoteAttachment]);
    },
  );

  it('keeps the merged store bounded to the newest sessions', async () => {
    const seeded = Object.fromEntries(
      Array.from({ length: 80 }, (_, index) => [`alpha::s${index}`, 'draft']),
    );
    localStorage.setItem(DRAFTS, JSON.stringify(seeded));
    const tab = await openTab();

    tab.setDraft('alpha::newest', 'fresh');
    tab.flushComposerMemory();

    const stored = storedDrafts();
    expect(Object.keys(stored)).toHaveLength(80);
    expect(stored['alpha::s0']).toBeUndefined();
    expect(stored['alpha::newest']).toBe('fresh');
  });
});
