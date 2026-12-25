// @vitest-environment jsdom
import { describe, expect, it, vi } from 'vitest';

import { t } from '../../lib/i18n.js';
import {
  chooseSuggestion,
  composerInput,
  deferred,
  getDraft,
  modelCatalogFixture,
  pressKey,
  setDraft,
  settle,
  setupChatComposerSuite,
  skillFixtures,
  submitComposer,
  suggestionNames,
  suggestionOptions,
  typeInComposer,
} from './ChatComposer.support.js';
import { reactiveProps } from './reactiveProps.support.svelte.js';

const statusCommand = {
  name: 'status',
  description: 'Show current session and runtime status.',
  type: 'command',
  argument: 'none',
};

const selectedIndex = () =>
  suggestionOptions().findIndex(
    (option) => option.getAttribute('aria-selected') === 'true',
  );

describe('ChatComposer suggestions', () => {
  const composer = setupChatComposerSuite();

  describe('commands and skills', () => {
    it.each([
      ['a slash skill', skillFixtures(), '/deb', '/debugging', null],
      [
        'a command named with its slash',
        [{ name: '/compact', description: 'Compact.', type: 'command' }],
        '/com',
        '/compact',
        null,
      ],
      [
        'an argument-bearing command',
        [
          {
            name: 'compact',
            description: 'Compact.',
            type: 'command',
            argument: 'optional',
          },
        ],
        '/com',
        '/compact',
        null,
      ],
      [
        'a loadable skill with validation warnings',
        [
          ...skillFixtures(),
          {
            name: 'warning-skill',
            description: 'Loadable with validation warnings.',
            valid: false,
            warnings: ['Skill name differs from directory name.'],
          },
        ],
        '$warning',
        '$warning-skill',
        null,
      ],
      ['a no-argument command', [statusCommand], '/stat', '', '/status'],
    ])(
      'inserts or runs %s',
      async (_case, availableSkills, typed, inserted, sent) => {
        const onSendMessage = vi.fn().mockResolvedValue(true);
        composer.mount({ availableSkills, onSendMessage });

        typeInComposer(typed);
        expect(suggestionOptions()).toHaveLength(1);
        await chooseSuggestion();
        await settle();

        expect(composerInput().value).toBe(inserted);
        if (sent) {
          expect(onSendMessage).toHaveBeenCalledWith(sent);
        } else {
          expect(onSendMessage).not.toHaveBeenCalled();
        }
      },
    );

    it('offers only skills for an inline dollar trigger and inserts it in place', async () => {
      const onSendMessage = vi.fn().mockResolvedValue(true);
      composer.mount({
        availableSkills: [
          {
            name: 'stop',
            description: 'Cancel the active run.',
            type: 'command',
          },
          ...skillFixtures(),
          // `/stop` runs the command, so this Skill is offered only as `$stop`.
          {
            name: 'stop',
            description: 'How to stop a deployment.',
            type: 'skill',
            slash: false,
          },
        ],
        onSendMessage,
      });

      typeInComposer('/');
      expect(suggestionNames()).toEqual([
        'stop',
        'debugging',
        'frontend-design',
      ]);
      expect(suggestionOptions()[0].textContent).toContain(
        'Cancel the active run.',
      );

      typeInComposer('Please use $', 12);
      expect(suggestionNames()).toEqual([
        'debugging',
        'frontend-design',
        'stop',
      ]);
      expect(
        document.body.querySelector('.skill-autocomplete__eyebrow').textContent,
      ).toContain(t('skillAutocomplete.eyebrow.skills'));

      typeInComposer('Please use $deb here.  ', 15);
      pressKey('Enter', { keyup: false });
      await settle();
      expect(composerInput().value).toBe('Please use $debugging here.  ');

      pressKey('Enter', { keyup: false });
      expect(onSendMessage).toHaveBeenCalledWith(
        'Please use $debugging here.  ',
      );
    });

    it("shows a command's argument hint after its typed name", () => {
      composer.mount({
        availableSkills: [
          {
            name: 'goal',
            description: 'Set a goal.',
            type: 'command',
            argument: 'optional',
            argument_hint: 'your goal, or pause, resume, clear',
          },
          statusCommand,
        ],
      });
      const ghost = () =>
        document.body.querySelector('.msg-input-ghost__hint')?.textContent ??
        null;

      typeInComposer('/go');
      expect(ghost()).toBeNull();

      typeInComposer('/goal');
      expect(ghost()).toBe(' your goal, or pause, resume, clear');
      typeInComposer('/GOAL ');
      expect(ghost()).toBe('your goal, or pause, resume, clear');

      // Once the argument starts, and for a command without one, nothing shows.
      typeInComposer('/goal Ship');
      expect(ghost()).toBeNull();
      typeInComposer('/status');
      expect(ghost()).toBeNull();
    });

    it('keeps keyboard navigation through every match across key releases', () => {
      composer.mount({
        availableSkills: Array.from({ length: 9 }, (_item, index) => ({
          name: `skill-${index + 1}`,
          description: `Skill number ${index + 1}.`,
          valid: true,
        })),
      });

      typeInComposer('/');
      // All nine render in the scrollable popup and stay reachable.
      expect(suggestionOptions()).toHaveLength(9);
      expect(selectedIndex()).toBe(0);
      for (let step = 0; step < 8; step += 1) pressKey('ArrowDown');
      expect(selectedIndex()).toBe(8);
      pressKey('ArrowUp');
      expect(selectedIndex()).toBe(7);
    });

    it.each([
      ['Escape closes it', 'Escape', '/deb', 4, '/deb'],
      ['Enter chooses a slash match', 'Enter', '/deb', 4, '/debugging'],
      [
        'Enter chooses an inline match',
        'Enter',
        'use $deb here',
        8,
        'use $debugging here',
      ],
    ])(
      'keeps the popup closed after the key release when %s',
      async (_case, key, typed, caret, value) => {
        composer.mount({ availableSkills: skillFixtures() });
        typeInComposer(typed, caret);
        expect(suggestionOptions()).toHaveLength(1);

        pressKey(key, { keyup: false });
        await settle();
        pressKey(key);

        expect(composerInput().value.trim()).toBe(value);
        expect(suggestionOptions()).toHaveLength(0);
      },
    );
  });

  describe('models', () => {
    it('offers tool-capable models after "/model ", filters them, and sends the chosen one', async () => {
      const onSendMessage = vi.fn().mockResolvedValue(true);
      const onLoadModelCatalog = vi
        .fn()
        .mockResolvedValue(modelCatalogFixture());
      composer.mount({ onSendMessage, onLoadModelCatalog });

      typeInComposer('/model ');
      await settle();
      expect(onLoadModelCatalog).toHaveBeenCalledTimes(1);
      expect(
        suggestionOptions('model').map((option) => option.textContent),
      ).toEqual([
        expect.stringContaining('openai/gpt-5.2'),
        expect.stringContaining('anthropic/claude-sonnet-4'),
      ]);

      // A failed refresh on reopening must leave the live choices usable.
      typeInComposer('');
      await settle();
      onLoadModelCatalog.mockRejectedValueOnce(new Error('offline'));
      typeInComposer('/model ant');
      await settle();
      expect(onLoadModelCatalog).toHaveBeenCalledTimes(2);
      expect(suggestionOptions('model')).toHaveLength(1);

      await chooseSuggestion('model');
      expect(onSendMessage).toHaveBeenCalledWith(
        '/model anthropic/claude-sonnet-4::api-key',
      );
      expect(composerInput().value).toBe('');

      typeInComposer('/model openai/gpt-5.2');
      await settle();
      expect(suggestionOptions('model')[0].textContent).toContain(
        'Automatic connection',
      );
      expect(suggestionOptions('model')[1].textContent).toContain(
        'openai/gpt-5.2::api-key',
      );
      pressKey('Enter');
      await settle();
      expect(onSendMessage).toHaveBeenLastCalledWith('/model openai/gpt-5.2');

      const catalog = modelCatalogFixture();
      catalog.models[0].effective_context_window = 16384;
      catalog.models[0].wire_profiles = {
        subscription: {},
        'api-key': { effective_context_window: 128000 },
      };
      catalog.connections.unshift({
        id: 'openai:subscription',
        provider_id: 'openai',
        label: 'Subscription',
        usable: true,
      });
      onLoadModelCatalog.mockResolvedValueOnce(catalog);
      typeInComposer('/model openai/gpt-5.2');
      await settle();
      const rows = suggestionOptions('model').map(
        (option) => option.textContent,
      );
      expect(rows).toHaveLength(2);
      expect(rows[0]).toContain('Automatic connection');
      expect(rows[0]).toContain('below 32k context');
      expect(rows[1]).toContain('API Key');
      expect(rows[1]).not.toContain('below 32k context');
    });

    it('does not open the model popup for other slash text', async () => {
      const onLoadModelCatalog = vi
        .fn()
        .mockResolvedValue(modelCatalogFixture());
      composer.mount({ availableSkills: skillFixtures(), onLoadModelCatalog });

      typeInComposer('/modeling something');
      await settle();

      expect(onLoadModelCatalog).not.toHaveBeenCalled();
      expect(document.body.querySelector('.model-autocomplete')).toBeNull();
    });
  });

  it.each([
    ['a no-argument command', 'skill', '/stat'],
    ['a model', 'model', '/model '],
  ])(
    'does not run %s while another send is in flight',
    async (_case, kind, typed) => {
      const send = deferred();
      const onSendMessage = vi.fn(() => send.promise);
      composer.mount({
        availableSkills: [statusCommand],
        onSendMessage,
        onLoadModelCatalog: vi.fn().mockResolvedValue(modelCatalogFixture()),
      });

      typeInComposer('first message');
      submitComposer();
      expect(onSendMessage).toHaveBeenCalledTimes(1);

      typeInComposer(typed);
      await settle();
      await chooseSuggestion(kind);

      expect(onSendMessage).toHaveBeenCalledTimes(1);
      expect(composerInput().value).toBe(typed);
      send.resolve(true);
      await settle();
    },
  );

  describe('file mentions', () => {
    it('merges duplicate selections but requires a choice between different roots', async () => {
      const key = 'alpha::draft';
      const file = { path: 'note.md', root: '/current' };
      setDraft(key, 'See @note.md', [file]);
      const onSendMessage = vi.fn().mockResolvedValue(true);
      const onListFiles = vi.fn().mockResolvedValue({
        root: file.root,
        files: [file.path],
      });
      const view = composer.mount({
        draftKey: key,
        onSendMessage,
        onListFiles,
      });
      for (const root of [file.root, '/other']) {
        setDraft('beta::draft', 'See @note.md', [{ ...file, root }]);
        view.moveDraft('beta::draft', key);
        await settle();
      }
      expect(document.querySelectorAll('[data-file-mention]')).toHaveLength(2);
      submitComposer();
      await settle(5);
      expect(onSendMessage).not.toHaveBeenCalled();
      typeInComposer(composerInput().value + ' @note');
      await settle();
      await chooseSuggestion('file');
      expect(document.querySelectorAll('[data-file-mention]')).toHaveLength(1);
      submitComposer();
      await settle(5);
      expect(onSendMessage).toHaveBeenCalledWith(expect.any(String), {
        fileMentions: [file.path],
        expectedFileRoot: file.root,
      });
    });

    it('never looks up literal examples, including a selection moved into code', async () => {
      const onSendMessage = vi.fn().mockResolvedValue(true);
      const onListFiles = vi
        .fn()
        .mockResolvedValue({ root: '/work', files: ['secret.txt'] });
      composer.mount({ draftKey: 'alpha::one', onSendMessage, onListFiles });
      typeInComposer('@sec');
      await settle();
      await chooseSuggestion('file');
      expect(document.querySelector('[data-file-mention]')).toBeTruthy();
      onListFiles.mockClear();
      const literal =
        '`@secret.txt`\n“@secret.txt”\n> @secret.txt\n~~~\n@secret.txt';
      for (const match of literal.matchAll(/@secret/g)) {
        typeInComposer(literal, match.index + 4);
        await settle();
        expect(suggestionOptions('file')).toHaveLength(0);
      }
      expect(document.querySelector('[data-file-mention]')).toBeNull();
      submitComposer();
      await settle();
      expect(onListFiles).not.toHaveBeenCalled();
      expect(onSendMessage.mock.calls).toEqual([[literal]]);
    });

    it.each([
      ['/elsewhere', ['note.md'], false],
      ['/original', [], true],
    ])(
      'retains the selection when the draft cannot confirm its file under %s',
      async (root, files, reload) => {
        const key = 'alpha::draft';
        const onSendMessage = vi.fn().mockResolvedValue(true);
        const onListFiles = vi
          .fn()
          .mockImplementation(async (request) =>
            request
              ? { root, entries: [] }
              : { root: '/original', files: ['note.md'] },
          );
        composer.mount({ draftKey: key, onSendMessage, onListFiles });
        typeInComposer('Read @not');
        await settle();
        await chooseSuggestion('file');
        typeInComposer('Read @note.md. Example: `@note.md`');
        if (reload) await composer.unmount();
        onListFiles.mockResolvedValue({ root, files });
        if (reload)
          composer.mount({ draftKey: key, onSendMessage, onListFiles });
        const selection = document.querySelector(
          '[data-file-mention="note.md"]',
        );
        expect(selection.textContent).toContain('/original');
        submitComposer();
        await settle(5);
        expect(onSendMessage).not.toHaveBeenCalled();
        expect(getDraft(key)).toBe('Read @note.md. Example: `@note.md`');
        expect(document.querySelector('[role="alert"]').textContent).toContain(
          'note.md',
        );
        selection.querySelector('button').click();
        await settle();
        expect(document.querySelector('[data-file-mention]')).toBeNull();
        expect(composerInput().value).toBe('Read note.md. Example: `@note.md`');
        submitComposer();
        await settle();
        expect(onSendMessage.mock.calls).toEqual([
          ['Read note.md. Example: `@note.md`'],
        ]);
      },
    );

    it.each([
      ['look at @search', 'look at @src/session_search.py '],
      ['look at @searchOld.py now', 'look at @src/session_search.py now'],
      ['look at @"search old.py" now', 'look at @src/session_search.py now'],
      ['see **@searchOld.py**.', 'see **@src/session_search.py**.'],
      ['see @searchOld.py.', 'see @src/session_search.py.'],
      ['@"search\nkeep "this"', '@src/session_search.py\nkeep "this"'],
      ['@"search and "more"', '@src/session_search.py and "more"'],
    ])('completes the full file token in %s', async (text, expected) => {
      const onListFiles = vi.fn().mockResolvedValue({
        files: ['docs/guide.md', 'src/session_search.py'],
        truncated: false,
      });
      composer.mount({ onListFiles });

      typeInComposer(text, text.indexOf('search') + 'search'.length);
      await settle();
      // One open asks for the index and for the entries of the typed folder.
      expect(onListFiles.mock.calls).toEqual([[{ directory: '' }], []]);
      expect(
        suggestionOptions('file').map((option) => option.textContent),
      ).toEqual([expect.stringContaining('session_search.py')]);

      await chooseSuggestion('file');
      expect(composerInput().value).toBe(expected);
    });

    it('keeps the following mention intact when browsing a quoted folder', async () => {
      const onListFiles = vi.fn(async ({ directory } = {}) => ({
        files: [],
        entries:
          directory === ''
            ? [{ name: 'my docs', kind: 'directory' }]
            : [{ name: 'new.md', kind: 'file' }],
      }));
      composer.mount({ onListFiles });
      typeInComposer('@my and @"old file.txt"', 3);
      await settle();
      await chooseSuggestion('file');
      expect(composerInput().value).toBe('@"my docs/" and @"old file.txt"');
      expect(composerInput().selectionStart).toBe('@"my docs/'.length);
      await chooseSuggestion('file');
      expect(composerInput().value).toBe(
        '@"my docs/new.md" and @"old file.txt"',
      );
    });

    it('browses into folders and sends files reached there, ignored ones too', async () => {
      const onSendMessage = vi.fn().mockResolvedValue(true);
      const folders = {
        '': [
          { name: 'build', kind: 'directory', ignored: true },
          { name: 'src', kind: 'directory', ignored: false },
        ],
        build: [{ name: 'out.log', kind: 'file', ignored: true }],
      };
      const onListFiles = vi.fn(async ({ directory } = {}) =>
        directory === undefined
          ? { files: ['src/app.py'], directories: ['src'], truncated: false }
          : { files: [], directories: [], entries: folders[directory] ?? [] },
      );
      composer.mount({ onSendMessage, onListFiles });
      const rows = () =>
        suggestionOptions('file').map((option) => ({
          text: option.textContent.replace(/\s+/g, ' ').trim(),
          ignored: option.classList.contains('ignored'),
        }));

      // A list opening on ignored entries highlights the first one the index
      // holds; the arrow keys still reach the others.
      const active = () =>
        rows()[
          suggestionOptions('file').findIndex(
            (option) => option.getAttribute('aria-selected') === 'true',
          )
        ]?.text;
      typeInComposer('see @');
      await settle();
      expect(active()).toBe('src/');
      pressKey('ArrowUp');
      expect(active()).toBe('build/ ignored');

      typeInComposer('see @bu');
      await settle();
      expect(rows()).toEqual([{ text: 'build/ ignored', ignored: true }]);

      // A chosen folder continues the mention with the picker still open.
      await chooseSuggestion('file');
      await settle();
      expect(composerInput().value).toBe('see @build/');
      expect(onListFiles).toHaveBeenLastCalledWith({ directory: 'build' });
      expect(rows()).toEqual([
        { text: 'build/out.log ignored', ignored: true },
      ]);

      await chooseSuggestion('file');
      expect(composerInput().value).toBe('see @build/out.log ');
      submitComposer();
      await vi.waitFor(() =>
        expect(onSendMessage).toHaveBeenCalledWith('see @build/out.log ', {
          fileMentions: ['build/out.log'],
        }),
      );
      // Reconfirm the selected ignored file in the current directory.
      expect(onListFiles.mock.calls.slice(3)).toEqual([
        [],
        [{ directory: 'build' }],
      ]);
    });

    it('keeps a restored draft when its file lookup times out, then retries', async () => {
      const key = 'agent::one';
      const text = 'Read @build/out.log now';
      const onSendMessage = vi.fn().mockResolvedValue(true);
      const onListFiles = vi
        .fn()
        .mockResolvedValueOnce({ files: [] })
        .mockRejectedValueOnce(
          Object.assign(new Error('test timeout'), {
            details: { data: { reason: 'timeout' } },
          }),
        )
        .mockResolvedValueOnce({ files: [] })
        .mockResolvedValueOnce({
          entries: [{ name: 'out.log', kind: 'file', ignored: true }],
        });
      setDraft(key, text);
      composer.mount({ draftKey: key, onSendMessage, onListFiles });
      submitComposer();
      await settle(5);
      expect(onSendMessage).not.toHaveBeenCalled();
      expect(getDraft(key)).toBe(text);
      expect(document.querySelector('[role="alert"]').textContent).toContain(
        'test timeout',
      );
      submitComposer();
      await settle(5);
      expect(onSendMessage).toHaveBeenCalledWith(text, {
        fileMentions: ['build/out.log'],
      });
    });

    it('lists a typed folder once typing pauses, quoted paths included', async () => {
      const onListFiles = vi.fn(async ({ directory } = {}) => ({
        files: directory === undefined ? ['readme.md'] : [],
        entries:
          directory === 'my notes'
            ? [{ name: 'plan.md', kind: 'file', ignored: false }]
            : [],
        truncated: false,
      }));
      composer.mount({ onListFiles });

      typeInComposer('@"my');
      await settle();
      typeInComposer('@"my notes/pl');
      await vi.waitFor(() => expect(suggestionOptions('file')).toHaveLength(1));
      expect(onListFiles).toHaveBeenCalledWith({ directory: 'my notes' });

      await chooseSuggestion('file');
      expect(composerInput().value).toBe('@"my notes/plan.md" ');

      // A path leaving the listing's root lists no folder, only the index.
      onListFiles.mockClear();
      for (const typed of ['@../rea', 'a @/etc/rea', 'ab @"C:\\x\\rea']) {
        typeInComposer(typed);
        await settle(2);
      }
      expect(onListFiles.mock.calls).toEqual([[], [], []]);
    });

    it('sends picked paths with spaces or symbols as file mentions', async () => {
      const onSendMessage = vi.fn().mockResolvedValue(true);
      const onListFiles = vi.fn().mockResolvedValue({
        files: ['notes/meeting notes.md', 'docs/Übersicht.md'],
        truncated: false,
      });
      composer.mount({ onSendMessage, onListFiles });

      for (const query of ['meeting', 'Übers']) {
        typeInComposer(`${composerInput().value}@${query}`);
        await settle();
        await chooseSuggestion('file');
      }
      expect(composerInput().value).toBe(
        '@"notes/meeting notes.md" @docs/Übersicht.md ',
      );

      submitComposer();
      await settle(2);
      expect(onSendMessage).toHaveBeenCalledWith(
        '@"notes/meeting notes.md" @docs/Übersicht.md ',
        { fileMentions: ['notes/meeting notes.md', 'docs/Übersicht.md'] },
      );
    });

    it.each(['picker', 'submission', 'newer picker'])(
      'checks mentions against a changed file listing during %s',
      async (lookupSource) => {
        const onSendMessage = vi.fn().mockResolvedValue(true);
        const listing = (files) =>
          vi.fn().mockResolvedValue({ files, truncated: false });
        const pendingFiles = deferred();
        const pendingSubmission = lookupSource !== 'picker';
        if (pendingSubmission) {
          setDraft('agent::one', 'check @vbot.md now');
        }
        const props = reactiveProps({
          draftKey: 'agent::one',
          onSendMessage,
          onListFiles: pendingSubmission
            ? listing(['docs.md']).mockReturnValueOnce(pendingFiles.promise)
            : listing(['vbot.md']),
        });
        composer.mount(props);
        if (pendingSubmission) {
          submitComposer();
        } else {
          typeInComposer('@vb');
        }
        await settle();

        if (lookupSource === 'newer picker') {
          // A picker refresh sees newer files while the submit lookup runs.
          typeInComposer('@docs');
        } else {
          // Another draft Project lists other files.
          props.onListFiles = listing(['docs.md']);
        }
        await settle();
        if (pendingSubmission) {
          pendingFiles.resolve({ files: ['vbot.md'], truncated: false });
          await vi.waitFor(() =>
            expect(onSendMessage).toHaveBeenCalledWith('check @vbot.md now', {
              fileMentions: ['vbot.md'],
            }),
          );
        }
        typeInComposer('see @vbot.md and @docs.md now');
        submitComposer();
        await vi.waitFor(() =>
          expect(onSendMessage).toHaveBeenLastCalledWith(
            'see @vbot.md and @docs.md now',
            {
              fileMentions: ['docs.md'],
            },
          ),
        );
        expect(props.onListFiles).toHaveBeenCalledWith();
      },
    );

    it('does not open the file picker inside an email address', async () => {
      const onListFiles = vi.fn().mockResolvedValue({ files: ['a.txt'] });
      composer.mount({ onListFiles });

      typeInComposer('mail user@example');
      await settle();

      expect(onListFiles).not.toHaveBeenCalled();
      expect(document.body.querySelector('.file-autocomplete')).toBeNull();
    });

    it.each([
      [
        'names the typed @-tokens that are real files',
        ['notes.md'],
        'check @notes.md and @nofile.txt',
        [{ fileMentions: ['notes.md'] }],
      ],
      ['sends no options without a real file', [], 'ping @nobody', []],
    ])('%s when sending', async (_case, files, typed, options) => {
      const onSendMessage = vi.fn().mockResolvedValue(true);
      const onListFiles = vi
        .fn()
        .mockResolvedValue({ files, truncated: false });
      composer.mount({ onSendMessage, onListFiles });

      typeInComposer(typed);
      submitComposer();

      await vi.waitFor(() =>
        expect(onSendMessage).toHaveBeenCalledWith(typed, ...options),
      );
      await vi.waitFor(() => expect(composerInput().value).toBe(''));
    });

    it('uses the index at send when the draft cannot browse files yet', async () => {
      const onSendMessage = vi.fn().mockResolvedValue(true);
      const onListFilesForSubmit = vi.fn(async (request) =>
        request ? { entries: [], truncated: true } : { files: ['src/last.py'] },
      );
      composer.mount({ onSendMessage, onListFilesForSubmit });
      typeInComposer('read @src/last.py');
      await settle();
      expect(onListFilesForSubmit).not.toHaveBeenCalled();
      submitComposer();
      await settle();
      expect(onSendMessage).toHaveBeenCalledWith('read @src/last.py', {
        fileMentions: ['src/last.py'],
      });
    });

    it('serializes mention submits and sends the original snapshot', async () => {
      const files = deferred();
      const send = deferred();
      const onListFiles = vi.fn(() => files.promise);
      const onSendMessage = vi.fn(() => send.promise);
      setDraft('agent::one', 'first @notes.md');
      composer.mount({
        draftKey: 'agent::one',
        historyKey: 'agent',
        onSendMessage,
        onListFiles,
      });

      submitComposer();
      submitComposer();
      expect(onListFiles).toHaveBeenCalledTimes(1);
      typeInComposer('second draft');
      files.resolve({ files: ['notes.md'], truncated: false });
      await vi.waitFor(() => expect(onSendMessage).toHaveBeenCalledTimes(1));
      expect(onSendMessage).toHaveBeenCalledWith('first @notes.md', {
        fileMentions: ['notes.md'],
      });

      submitComposer();
      expect(onSendMessage).toHaveBeenCalledTimes(1);
      send.resolve(true);
      await settle();

      expect(composerInput().value).toBe('second draft');
      expect(getDraft('agent::one')).toBe('second draft');
    });
  });

  describe('Enter while a picker loads', () => {
    it('waits for the @ picker and then chooses its match', async () => {
      const onSendMessage = vi.fn().mockResolvedValue(true);
      const files = deferred();
      composer.mount({
        onSendMessage,
        onListFiles: vi.fn(() => files.promise),
      });

      typeInComposer('look at @src/ap');
      const waiting = pressKey('Enter', { keyup: false });
      await settle();
      expect(waiting.defaultPrevented).toBe(true);
      expect(onSendMessage).not.toHaveBeenCalled();
      expect(composerInput().value).toBe('look at @src/ap');

      files.resolve({ files: ['src/app.js'], truncated: false });
      await settle();
      pressKey('Enter', { keyup: false });
      await settle();
      expect(onSendMessage).not.toHaveBeenCalled();
      expect(composerInput().value).toBe('look at @src/app.js ');
    });

    it('waits for the /model catalog and then sends its active option', async () => {
      const onSendMessage = vi.fn().mockResolvedValue(true);
      const catalog = deferred();
      composer.mount({
        onSendMessage,
        onLoadModelCatalog: vi.fn(() => catalog.promise),
      });

      typeInComposer('/model ');
      pressKey('Enter', { keyup: false });
      await settle();
      expect(onSendMessage).not.toHaveBeenCalled();
      expect(composerInput().value).toBe('/model ');

      catalog.resolve(modelCatalogFixture());
      await settle();
      pressKey('Enter', { keyup: false });
      await settle();
      expect(onSendMessage).toHaveBeenCalledWith(
        '/model openai/gpt-5.2::api-key',
      );
    });
  });
});
