// @vitest-environment jsdom
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { flushSync, mount, unmount } from 'svelte';
import { SvelteMap } from 'svelte/reactivity';
import { init, t } from '../../../lib/i18n.js';

vi.mock(
  'svelte',
  async () => import('../../../../node_modules/svelte/src/index-client.js'),
);
const { installSkill, installSkillArchive } = vi.hoisted(() => ({
  installSkill: vi.fn(),
  installSkillArchive: vi.fn(),
}));
vi.mock('$lib/api.js', () => ({ installSkill, installSkillArchive }));
const { default: SkillInstallDialog } =
  await import('../SkillInstallDialog.svelte');

let component;
const onInstalled = vi.fn();
const onClose = vi.fn();
const result = (extra = {}) => ({
  operation: 'installed',
  name: 'demo',
  scope: 'agent:main',
  package_path: '.',
  sha256: 'a'.repeat(64),
  warnings: [],
  ...extra,
});
const button = (name) =>
  [...document.querySelectorAll('button')].find(
    (el) => (el.getAttribute('aria-label') || el.textContent.trim()) === name,
  );
function click(element) {
  expect(element).toBeTruthy();
  element.click();
  flushSync();
}
function input(id, value) {
  const element = document.getElementById(id);
  element.value = value;
  element.dispatchEvent(new Event('input', { bubbles: true }));
  flushSync();
}
async function settle() {
  for (let i = 0; i < 4; i++) {
    await new Promise((resolve) => setTimeout(resolve, 0));
    flushSync();
  }
}
function render(listDirectory) {
  const owners = new SvelteMap([['main', 'main-stamp']]);
  component = mount(SkillInstallDialog, {
    target: document.body,
    context: new Map([['pathServices', { listDirectory }]]),
    props: {
      initialScope: 'agent:main',
      get scopeOptions() {
        return [
          { value: 'global', label: 'Global' },
          {
            value: 'agent:main',
            incarnation: owners.get('main'),
            label: 'Main (private)',
          },
        ];
      },
      onInstalled,
      onClose,
    },
  });
  flushSync();
  return owners;
}
beforeEach(() => {
  init('en');
  vi.resetAllMocks();
  localStorage.clear();
  installSkill.mockResolvedValue(result());
  installSkillArchive.mockResolvedValue(result());
});
afterEach(async () => {
  if (component) await unmount(component);
  component = null;
  document.body.innerHTML = '';
});

describe('Skill installation dialog', () => {
  it('installs a link directly in the selected scope', async () => {
    render();
    const action = button(t('skills.install.action'));
    expect(action.disabled).toBe(true);
    input('skill-install-source', 'https://example.test/demo.skill');
    click(action);
    await settle();
    expect(installSkill).toHaveBeenCalledExactlyOnceWith(
      {
        source: 'https://example.test/demo.skill',
        scope: 'agent:main',
        expected_incarnation: 'main-stamp',
        return_choices: true,
      },
      { signal: expect.any(AbortSignal) },
    );
    expect(onInstalled).toHaveBeenCalledExactlyOnceWith([result()]);
  });

  async function pickBatch() {
    const source = 'C:/skills';
    const dirs = ['a', 'b', 'c', 'd'].map((name) => ({
      name,
      kind: 'directory',
    }));
    render(async ({ path }) => ({
      path,
      separator: '/',
      entries: path === null ? [{ name: source, kind: 'directory' }] : dirs,
    }));
    click(button(t('pathPicker.browse')));
    await settle();
    click(document.querySelector('.path-browser__row'));
    await settle();
    const rows = [...document.querySelectorAll('.path-browser__row')];
    click(rows[0]);
    rows[2].dispatchEvent(
      new MouseEvent('click', { bubbles: true, shiftKey: true }),
    );
    rows[1].dispatchEvent(
      new MouseEvent('click', { bubbles: true, ctrlKey: true }),
    );
    rows[3].dispatchEvent(
      new MouseEvent('click', { bubbles: true, metaKey: true }),
    );
    flushSync();
    expect(rows.map((row) => row.getAttribute('aria-selected'))).toEqual([
      'true',
      'false',
      'true',
      'true',
    ]);
    click(button(t('pathPicker.selectCount', { count: 3 })));
    click(button(t('skills.install.batchAction', { count: 3 })));
    await settle();
    expect(installSkill.mock.calls.map(([p]) => p.source)).toEqual([
      'C:/skills/a',
      'C:/skills/c',
      'C:/skills/d',
    ]);
  }

  it.each(['close', 'escape'])(
    'delivers completed packages and warnings on %s without acting on pending decisions',
    async (action) => {
      const success = result({ name: 'a', warnings: ['cleanup pending'] });
      installSkill
        .mockResolvedValueOnce(success)
        .mockRejectedValueOnce(new Error('failed-c'))
        .mockResolvedValueOnce(
          result({ name: 'd', operation: 'confirm_replace' }),
        );
      await pickBatch();
      if (action === 'close')
        click(
          document.querySelector(`button[aria-label="${t('common.close')}"]`),
        );
      else
        document.dispatchEvent(
          new KeyboardEvent('keydown', {
            key: 'Escape',
            bubbles: true,
            cancelable: true,
          }),
        );
      await settle();
      expect(onInstalled).toHaveBeenCalledExactlyOnceWith([success]);
      expect(onClose).not.toHaveBeenCalled();
      expect(installSkill).toHaveBeenCalledTimes(3);
    },
  );

  it.each([
    ['confirm_replace', true],
    ['confirm_replace', false],
    ['candidates', false],
  ])(
    'previews again after a refused %s decision (destination exists: %s)',
    async (operation, exists) => {
      const sha256 = 'b'.repeat(64);
      const path = operation === 'candidates' ? 'skills/d' : '.';
      const changed = Object.assign(new Error('changed'), {
        details: { data: { reason: 'skill_source_changed' } },
      });
      installSkill
        .mockResolvedValueOnce(result({ name: 'a' }))
        .mockResolvedValueOnce(result({ name: 'c' }))
        .mockResolvedValueOnce(
          result({
            operation,
            name: 'd',
            candidates: [
              { name: 'other', path: 'skills/other', sha256: 'c'.repeat(64) },
              { name: 'd', path, sha256: result().sha256 },
            ],
          }),
        )
        .mockRejectedValueOnce(
          operation === 'candidates' ? changed : new Error('offline'),
        )
        .mockResolvedValueOnce(
          result({
            operation: 'preview',
            name: 'fresh',
            package_path: path,
            sha256,
            candidates: [{ exists, unchanged: false }],
          }),
        )
        .mockResolvedValueOnce(result({ name: 'fresh', sha256 }));
      await pickBatch();
      if (operation === 'candidates') {
        click(button(t('skills.install.choose')));
        await settle();
        click([...document.querySelectorAll('[role="option"]')][1]);
      } else click(button(t('skills.install.replaceAction')));
      await settle();
      expect(installSkill.mock.calls.at(-1)[0]).toMatchObject({
        path,
        expected_sha256: result().sha256,
      });
      click(button(t('common.retry')));
      await settle();
      const preview = installSkill.mock.calls.at(-1)[0];
      expect(preview).toMatchObject({
        source: 'C:/skills/d',
        path,
        dry_run: true,
      });
      expect(preview).not.toHaveProperty('replace');
      expect(preview).not.toHaveProperty('expected_sha256');
      expect(onInstalled).not.toHaveBeenCalled();
      click(
        button(
          exists
            ? t('skills.install.replaceAction')
            : t('skills.install.action'),
        ),
      );
      await settle();
      const approved = installSkill.mock.calls.at(-1)[0];
      expect(approved).toMatchObject({
        source: 'C:/skills/d',
        path,
        expected_sha256: sha256,
        expected_incarnation: 'main-stamp',
      });
      expect(approved.replace).toBe(exists || undefined);
      expect(approved.dry_run).toBeUndefined();
      expect(installSkill).toHaveBeenCalledTimes(6);
      expect(onInstalled.mock.calls[0][0].map((item) => item.name)).toEqual([
        'a',
        'c',
        'fresh',
      ]);
    },
  );

  it('installs the picked folders together, confirming only a replacement and retrying only a failed source', async () => {
    installSkill.mockImplementation(async ({ source: path, replace }) => {
      if (path.endsWith('/d') && !replace)
        return result({ operation: 'confirm_replace', name: 'd' });
      if (path.endsWith('/a') && installSkill.mock.calls.length === 1)
        throw new Error('failed-a');
      return result({
        name: path.at(-1),
        operation: replace ? 'replaced' : 'installed',
      });
    });
    await pickBatch();
    expect(document.querySelector('[role="alert"]').textContent).toBe(
      'failed-a',
    );
    expect(onInstalled).not.toHaveBeenCalled();
    click(button(t('skills.install.replaceAction')));
    await settle();
    expect(installSkill).toHaveBeenLastCalledWith(
      expect.objectContaining({
        source: 'C:/skills/d',
        expected_incarnation: 'main-stamp',
        path: '.',
        replace: true,
        expected_sha256: result().sha256,
      }),
      expect.any(Object),
    );
    click(button(t('common.retry')));
    await settle();
    expect(onInstalled.mock.calls[0][0].map((r) => r.name)).toEqual([
      'a',
      'c',
      'd',
    ]);
    expect(installSkill).toHaveBeenCalledTimes(5);
  });

  it('keeps the selected owner and package digest across installation attempts', async () => {
    const digest = 'b'.repeat(64);
    installSkill.mockResolvedValueOnce({
      operation: 'candidates',
      candidates: [
        { name: 'one', path: 'skills/one', sha256: 'a'.repeat(64) },
        { name: 'two', path: 'skills/two', sha256: digest },
      ],
    });
    installSkill.mockRejectedValueOnce(new Error('source unavailable'));
    const owners = render();
    input('skill-install-source', 'https://example.test/repo');
    click(button(t('skills.install.action')));
    await settle();
    flushSync(() => owners.set('main', 'replacement'));
    click(button(t('skills.install.choose')));
    await settle();
    click([...document.querySelectorAll('[role="option"]')][1]);
    await settle();
    expect(onInstalled).not.toHaveBeenCalled();
    click(button(t('common.retry')));
    await settle();
    expect(installSkill).toHaveBeenCalledTimes(3);
    for (const [params] of installSkill.mock.calls.slice(1)) {
      expect(params).toMatchObject({
        path: 'skills/two',
        expected_incarnation: 'main-stamp',
        return_choices: true,
        expected_sha256: digest,
      });
      expect(params.replace).toBeUndefined();
    }
    expect(onInstalled).toHaveBeenCalledOnce();
  });

  it('uploads a selected archive once and aborts outstanding work on unmount', async () => {
    installSkillArchive.mockImplementation(() => new Promise(() => {}));
    render();
    click(button(t('skills.install.fileTab')));
    const file = new File(['archive-sentinel'], 'demo.skill');
    const picker = document.querySelector('input[type="file"]');
    Object.defineProperty(picker, 'files', { value: [file] });
    picker.dispatchEvent(new Event('change', { bubbles: true }));
    flushSync();
    click(button(t('skills.install.action')));
    expect(installSkillArchive).toHaveBeenCalledExactlyOnceWith(
      file,
      {
        scope: 'agent:main',
        expected_incarnation: 'main-stamp',
        return_choices: true,
      },
      expect.any(Object),
    );
    expect(installSkill).not.toHaveBeenCalled();
    const signal = installSkillArchive.mock.calls[0][2].signal;
    await unmount(component);
    component = null;
    expect(signal.aborted).toBe(true);
  });
});
