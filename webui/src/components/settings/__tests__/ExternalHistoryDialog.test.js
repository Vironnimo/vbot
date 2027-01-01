// @vitest-environment jsdom
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { flushSync, mount, tick, unmount } from 'svelte';
import { init, t } from '../../../lib/i18n.js';

vi.mock(
  'svelte',
  async () => import('../../../../node_modules/svelte/src/index-client.js'),
);
const api = vi.hoisted(() => ({
  listExternalSources: vi.fn(),
  listExternalSessions: vi.fn(),
  readExternalSession: vi.fn(),
  readExternalMemories: vi.fn(),
  importExternalSession: vi.fn(),
  importExternalMemory: vi.fn(),
}));
vi.mock('$lib/api.js', async (original) => ({ ...(await original()), ...api }));
const { default: Dialog } = await import('../ExternalHistoryDialog.svelte');
const { default: Panel } =
  await import('../SettingsExternalHistoryPanel.svelte');
const { default: Entry } = await import('../../chat/ChatTimelineEntry.svelte');
let component;
const onImported = vi.fn();
const onClose = vi.fn();
const button = (label) =>
  [...document.querySelectorAll('button')].find(
    (el) => (el.getAttribute('aria-label') || el.textContent.trim()) === label,
  );
async function settle() {
  flushSync();
  await tick();
  await tick();
  flushSync();
}
async function click(label) {
  const el = button(label);
  expect(el).toBeTruthy();
  el.click();
  await settle();
}
beforeEach(() => {
  init('en');
  vi.clearAllMocks();
  api.listExternalSources.mockResolvedValue({
    items: [{ id: 'codex', name: 'Codex', path: '/codex' }],
  });
  api.listExternalSessions.mockResolvedValue({
    items: [{ id: 'source', path: '/source.jsonl', title: 'Previous work' }],
    total: 1,
    next_offset: null,
  });
  api.readExternalSession.mockResolvedValue({
    entry_count: 1,
    items: [{ ordinal: 0, role: 'tool', content: '<script>old</script>' }],
    next_offset: null,
  });
});
afterEach(async () => {
  if (component) await unmount(component);
  component = null;
  document.body.innerHTML = '';
});

it.each(['coder', 'dev@repo'])(
  'opens the Session imported from Settings into %s',
  async (address) => {
    api.importExternalSession.mockResolvedValue({
      session_id: 'imported',
      agent_id: address,
    });
    const onOpenSession = vi.fn();
    component = mount(Panel, {
      target: document.body,
      props: {
        agents: [{ id: 'coder', name: 'Coder', root_project_id: 'repo' }],
        projects: [
          {
            project_id: 'repo',
            display_name: 'Repo',
            scan: { team: [{ agent_id: 'dev' }] },
          },
        ],
        onOpenSession,
      },
    });
    await settle();
    expect(api.listExternalSources).not.toHaveBeenCalled();
    await click(t('external.open'));
    await click(t('external.browse'));
    await click('Previous work');
    expect(api.importExternalSession).not.toHaveBeenCalled();
    expect(document.querySelector('pre').textContent).toBe(
      '<script>old</script>',
    );
    expect(document.querySelector('script')).toBeNull();
    expect(button(t('external.continue')).disabled).toBe(true);
    await click(t('dropdown.placeholder'));
    await click(address === 'coder' ? 'Coder' : address);
    if (address === 'coder') {
      await click(t('common.defaultOption', { label: 'Repo' }));
      await click(t('external.workspace'));
    }
    await click(t('external.continue'));
    expect(api.importExternalSession).toHaveBeenCalledWith({
      source: 'codex',
      path: '/source.jsonl',
      source_session_id: 'source',
      agent_id: address,
      ...(address === 'coder' ? { working_project_id: null } : {}),
    });
    expect(onOpenSession).toHaveBeenCalledWith(address, 'imported');
    expect(document.querySelector('[role="dialog"]')).toBeNull();
  },
);

async function openDialog(mode = 'sessions', projects = []) {
  component = mount(Dialog, {
    target: document.body,
    props: { agents: [{ id: 'coder' }], projects, onClose, onImported },
  });
  await settle();
  if (mode === 'memories') {
    await click(t('external.sessions'));
    await click(t('external.memories'));
  }
  await click(t('external.browse'));
}

it('clears a foreign Session preview and retries only the current selection', async () => {
  api.listExternalSessions.mockResolvedValueOnce({
    items: [
      { id: 'first', path: '/a', title: 'A' },
      { id: 'second', path: '/b', title: 'B' },
    ],
    total: 2,
  });
  await openDialog();
  await click('A');
  for (const title of ['B', 'A']) {
    api.readExternalSession.mockRejectedValueOnce(new Error('preview error'));
    await click(title);
    expect(document.querySelector('.external-history pre')).toBeNull();
    expect(button(t('external.continue')).disabled).toBe(true);
    api.readExternalSession.mockResolvedValueOnce({
      entry_count: 1,
      items: [{ ordinal: 0, role: 'user', content: `text ${title}` }],
    });
    await click(t('common.retry'));
    expect(api.readExternalSession).toHaveBeenLastCalledWith(
      expect.objectContaining({
        source: 'codex',
        path: title === 'A' ? '/a' : '/b',
        source_session_id: title === 'A' ? 'first' : 'second',
      }),
      expect.anything(),
    );
    expect(document.querySelector('.external-history pre').textContent).toBe(
      `text ${title}`,
    );
    expect(button(t('external.continue')).disabled).toBe(false);
  }
  expect(api.importExternalSession).not.toHaveBeenCalled();
});

it.each([
  { offset: 12, char_offset: 0 },
  { offset: 0, char_offset: 5996 },
])(
  'restarts a changed Session preview at the first page after $offset/$char_offset',
  async (cursor) => {
    const page = (revision, content) => ({
      revision,
      items: [{ ordinal: 0, role: 'user', content }],
    });
    const next = {
      next_offset: cursor.offset,
      next_char_offset: cursor.char_offset,
    };
    api.readExternalSession
      .mockResolvedValueOnce({ ...page('a', 'North'), ...next })
      .mockResolvedValueOnce(page('b', 'West end'))
      .mockResolvedValueOnce({ ...page('b', 'West'), ...next })
      .mockResolvedValueOnce(page('b', 'West end'));
    await openDialog();
    await click('Previous work');
    await click(t('external.next'));
    expect(api.readExternalSession).toHaveBeenLastCalledWith(
      expect.objectContaining(cursor),
      expect.anything(),
    );
    expect(document.querySelector('[role="alert"]')).toBeTruthy();
    expect(document.querySelector('.external-history pre')).toBeNull();
    expect(button(t('external.continue')).disabled).toBe(true);
    await click(t('common.retry'));
    expect(api.readExternalSession).toHaveBeenLastCalledWith(
      expect.objectContaining({ offset: 0, char_offset: 0 }),
      expect.anything(),
    );
    expect(document.querySelector('.external-history pre').textContent).toBe(
      'West',
    );
    await click(t('external.next'));
    expect(document.querySelector('.external-history pre').textContent).toBe(
      'West end',
    );
    expect(button(t('external.continue')).disabled).toBe(false);
  },
);

it('discards the selection if the matching Session list changes between pages', async () => {
  const page = (revision, title, next_offset) => ({
    revision,
    items: [{ id: title, path: '/source', title }],
    total: 2,
    next_offset,
  });
  api.listExternalSessions
    .mockResolvedValueOnce(page('first', 'A', 1))
    .mockResolvedValueOnce(page('second', 'D', null))
    .mockResolvedValueOnce(page('second', 'C', 1))
    .mockResolvedValueOnce(page('second', 'D', null));
  await openDialog();
  await click('A');
  await click(t('external.next'));
  expect(document.querySelector('[role="alert"]')).toBeTruthy();
  expect(button('A')).toBeUndefined();
  expect(button('D')).toBeUndefined();
  expect(button(t('external.continue')).disabled).toBe(true);
  await click(t('external.browse'));
  expect(button('C')).toBeTruthy();
  await click(t('external.next'));
  expect(button('D')).toBeTruthy();
});

function editFacts(value) {
  const field = document.querySelector('textarea');
  field.value = value;
  field.dispatchEvent(new Event('input', { bubbles: true }));
  flushSync();
}

it('keeps one reviewed Memory draft across fragments, not across documents', async () => {
  const file = {
    path: '/a.md',
    name: 'A',
    digest: 'a'.repeat(64),
    characters: 20,
  };
  api.readExternalMemories
    .mockResolvedValueOnce({
      items: [{ ...file, char_offset: 0, content: 'North line' }],
      total: 2,
      next_offset: 0,
      next_char_offset: 10,
    })
    .mockResolvedValueOnce({
      items: [
        { ...file, char_offset: 10, content: 'South line' },
        {
          ...file,
          name: 'B',
          path: '/b.md',
          char_offset: 0,
          content: 'North line',
        },
      ],
      total: 2,
    });
  api.importExternalMemory.mockResolvedValueOnce({ entries: [] });
  await openDialog('memories');
  await click('A');
  editFacts('North');
  await click(t('external.next'));
  await click('A');
  expect(document.querySelector('textarea').value).toBe('North');
  editFacts('North\n\nSouth');
  await click(t('external.importMemory'));
  expect(api.importExternalMemory).toHaveBeenCalledExactlyOnceWith(
    expect.objectContaining({
      path: file.path,
      expected_digest: file.digest,
      entries_text: 'North\n\nSouth',
    }),
  );
  await click('B');
  expect(document.querySelector('textarea').value).toBe('');
});

it('binds reviewed Unicode Memory facts to the selected preview and requires a refresh on change', async () => {
  api.readExternalMemories.mockResolvedValue({
    items: [
      {
        path: '/source.md',
        name: 'source.md',
        content: 'Review 🧪 notes.',
        char_offset: 0,
        characters: 15,
        digest: 'a'.repeat(64),
      },
      {
        path: '/other.md',
        name: 'other.md',
        content: 'Review 🧪 notes.',
        char_offset: 0,
        characters: 15,
        digest: 'a'.repeat(64),
      },
    ],
    total: 2,
  });
  api.importExternalMemory.mockRejectedValueOnce(
    Object.assign(new Error('The source changed'), {
      code: 'external_memory_changed',
    }),
  );
  await openDialog('memories', [
    { project_id: 'repo' },
    { project_id: 'second' },
  ]);
  await click('source.md');
  expect(document.querySelector('textarea').value).toBe('Review 🧪 notes.');
  editFacts('Review 🧪');
  await click('source.md');
  expect(document.querySelector('textarea').value).toBe('Review 🧪');
  await click(t('external.importMemory'));
  expect(api.importExternalMemory).toHaveBeenCalledWith({
    source: 'codex',
    path: '/source.md',
    scope: 'agent',
    expected_digest: 'a'.repeat(64),
    agent_id: 'coder',
    entries_text: 'Review 🧪',
  });
  const importButton = [...document.querySelectorAll('button')].find(
    (button) => button.textContent.trim() === t('external.importMemory'),
  );
  expect(importButton.disabled).toBe(true);
  expect(document.querySelector('textarea').value).toBe('Review 🧪');
  await click('other.md');
  expect(importButton.disabled).toBe(false);
  expect(document.body.textContent).not.toContain('The source changed');
  await click('source.md');
  expect(importButton.disabled).toBe(true);
  expect(document.body.textContent).toContain('The source changed');
  api.readExternalMemories.mockResolvedValue({
    items: [
      {
        path: '/source.md',
        name: 'source.md',
        content: 'New facts.',
        char_offset: 0,
        characters: 10,
        digest: 'b'.repeat(64),
      },
    ],
    total: 1,
  });
  api.importExternalMemory.mockResolvedValue({ entries: [] });
  await click(t('external.browse'));
  await click('source.md');
  await click(t('external.importMemory'));
  expect(api.importExternalMemory).toHaveBeenLastCalledWith(
    expect.objectContaining({
      expected_digest: 'b'.repeat(64),
      entries_text: 'New facts.',
    }),
  );
  for (const [picker, option, scope, project] of [
    ['scope', t('external.scope.user'), 'user'],
    ['scope', t('external.scope.agent'), 'agent'],
    ['scope', t('external.scope.project'), 'project', 'repo'],
    ['project', 'second', 'project', 'second'],
  ]) {
    expect(importButton.disabled).toBe(true);
    const calls = api.importExternalMemory.mock.calls.length;
    await click(
      picker === 'scope' ? t('external.scope') : t('external.project'),
    );
    await click(option);
    if (option === t('external.scope.project')) {
      expect(importButton.disabled).toBe(true);
      await click(t('external.project'));
      await click('repo');
    }
    expect(api.importExternalMemory).toHaveBeenCalledTimes(calls);
    expect(importButton.disabled).toBe(false);
    await click(t('external.importMemory'));
    expect(api.importExternalMemory).toHaveBeenLastCalledWith(
      expect.objectContaining({
        scope,
        ...(project ? { project_id: project } : { agent_id: 'coder' }),
        entries_text: 'New facts.',
      }),
    );
  }
});

it('renders imported text with a source marker and inert historical tool details', async () => {
  component = mount(Entry, {
    target: document.body,
    props: {
      item: {
        id: 'foreign',
        type: 'external_history',
        message: {
          role: 'assistant',
          content: 'old_shell: historical result',
          external_history: {
            source: 'codex',
            role: 'tool',
            kind: 'tool_activity',
          },
        },
      },
    },
  });
  await settle();
  expect(document.body.textContent).toContain(
    t('external.imported', { source: 'codex' }),
  );
  expect(document.querySelector('details').open).toBe(false);
  expect(document.querySelector('pre').textContent).toContain('old_shell');
});
