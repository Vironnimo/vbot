// @vitest-environment jsdom
import { describe, expect, it, vi } from 'vitest';
import { t } from '../../lib/i18n.js';
import {
  flushSync,
  mount,
  rpcMock,
  SystemPromptView,
  baseBlocks,
  createRpcMock,
  deferred,
  blockIds,
  blockElement,
  blockToggle,
  clickToolbarButton,
  confirmDialog,
  lastCall,
  pressKey,
  waitForCondition,
  clickTab,
  setupSystemPromptViewSuite,
} from './SystemPromptView.support.js';
import { createStandaloneNavigation } from '../../lib/navigation.svelte.js';

function hasCall(method) {
  return rpcMock.mock.calls.some((call) => call[0] === method);
}

function editBlock(blockId, value) {
  const textarea = blockElement(blockId).querySelector('textarea');
  textarea.value = value;
  textarea.dispatchEvent(new Event('input', { bubbles: true }));
  flushSync();
}

async function advanceAutosave() {
  await vi.advanceTimersByTimeAsync(800);
  await Promise.resolve();
  await Promise.resolve();
  flushSync();
}

describe('SystemPromptView blocks', () => {
  const suite = setupSystemPromptViewSuite();

  async function mountView(options = {}, props = {}) {
    rpcMock.mockImplementation(createRpcMock(options));
    suite.mountedComponent = mount(SystemPromptView, {
      target: document.body,
      props: {
        navigation: createStandaloneNavigation(['prompt', 'default']),
        ...props,
      },
    });
    flushSync();
    const expectedIds = (options.blocks ?? baseBlocks()).map(
      (block) => block.id,
    );
    await waitForCondition(() => blockIds().length === expectedIds.length, 100);
  }

  it('renders blocks in layout order with editable text blocks and a collapsed data preview', async () => {
    await mountView();

    expect(blockIds()).toEqual([
      'core:intro',
      'memory:guidance',
      'tool:bash',
      'core:soul',
    ]);
    expect(document.querySelectorAll('.sp-block-owner')).toHaveLength(4);
    expect(document.querySelector('.sp-scroll.view-frame')).toBeTruthy();
    expect(document.querySelector('.sp-top .sp-navigation')).toBeTruthy();
    expect(document.querySelector('.sp-header.view-header')).toBeTruthy();
    expect(
      document.querySelector('.sp-blocklist-toolbar.view-toolbar--split'),
    ).toBeTruthy();
    const guide = document.querySelector('.sp-blocklist-guide');
    expect(guide.getAttribute('aria-labelledby')).toBe(
      'sp-blocklist-guide-title',
    );
    expect(guide.querySelector('h3')).toBeTruthy();
    expect(
      guide.querySelectorAll('.sp-blocklist-guide__details p'),
    ).toHaveLength(2);

    // Three editable text blocks get a textarea; the data block has none.
    const textareas = document.body.querySelectorAll(
      'textarea.text-area--inset',
    );
    expect(textareas).toHaveLength(3);
    expect(textareas[0].value).toBe('# Intro');

    // The data block renders a read-only presentation whose preview opens on
    // demand.
    const dataBlock = blockElement('core:soul');
    expect(dataBlock.querySelector('textarea')).toBeNull();
    expect(dataBlock.querySelector('.sp-data-block')).toBeTruthy();
    expect(dataBlock.querySelector('.sp-data-preview')).toBeNull();
    dataBlock.querySelector('.sp-data-toggle').click();
    flushSync();
    expect(dataBlock.querySelector('.sp-data-preview').textContent).toContain(
      '<file>SOUL</file>',
    );
  });

  it('opens a block without changing inclusion or losing edits across tabs', async () => {
    await mountView();
    clickTab(t('systemPrompt.tabs.edit'));
    const block = blockElement('core:intro');
    const disclosure = block.querySelector('button[aria-expanded]');
    expect(disclosure.getAttribute('aria-expanded')).toBe('false');
    disclosure.click();
    flushSync();
    expect(disclosure.getAttribute('aria-expanded')).toBe('true');
    expect(lastCall('prompt.set_layout')).toBeUndefined();
    editBlock('core:intro', 'PRESERVED-DRAFT');
    clickTab(t('systemPrompt.tabs.tools'));
    clickTab(t('systemPrompt.tabs.edit'));
    expect(block.querySelector('textarea').value).toBe('PRESERVED-DRAFT');
    expect(disclosure.getAttribute('aria-expanded')).toBe('true');
  });

  it('toggling a block persists the full ordered layout immediately', async () => {
    await mountView();

    const toggle = blockElement('tool:bash').querySelector(
      'button[role="switch"]',
    );
    expect(toggle.getAttribute('aria-checked')).toBe('true');
    toggle.click();
    flushSync();

    await waitForCondition(() => hasCall('prompt.set_layout'), 100);
    const { layout } = lastCall('prompt.set_layout')[1];
    expect(layout.find((entry) => entry.id === 'tool:bash').enabled).toBe(
      false,
    );
    expect(layout.map((entry) => entry.id)).toEqual(blockIds());
  });

  it('reconciles the accepted layout with live blocks and retains an unsaved draft', async () => {
    await mountView();
    const [intro, memory, , soul] = baseBlocks();
    const custom = {
      ...intro,
      id: 'user:extra',
      source: 'user',
      text: 'Extra',
    };
    const blocks = [intro, { ...memory, enabled: false }, soul, custom];
    const rpc = createRpcMock({ blocks });
    rpcMock.mockImplementation(async (method, params) =>
      method === 'prompt.set_layout'
        ? {
            catalog_changed: true,
            layout: blocks.map(({ id, enabled, source }) => ({
              id,
              enabled,
              source,
            })),
          }
        : rpc(method, params),
    );
    editBlock(intro.id, 'Local draft');
    blockToggle(memory.id).click();
    await waitForCondition(() => blockIds().includes(custom.id));
    expect(blockIds()).toEqual(blocks.map(({ id }) => id));
    expect(blockToggle(memory.id).getAttribute('aria-checked')).toBe('false');
    expect(blockElement(intro.id).querySelector('textarea').value).toBe(
      'Local draft',
    );
    expect(blockElement(custom.id).querySelector('textarea').value).toBe(
      custom.text,
    );
  });

  it('autosaves an edited block after the debounce and then refreshes the preview', async () => {
    await mountView();

    vi.useFakeTimers();
    const previewCallsBefore = rpcMock.mock.calls.filter(
      (call) => call[0] === 'prompt.preview',
    ).length;

    editBlock('core:intro', 'updated intro');
    expect(document.body.textContent).toContain(
      t('systemPrompt.fragmentEditor.dirtyIndicator'),
    );
    expect(hasCall('prompt.update')).toBe(false);
    // Keyboard users can reach the badge's explanation of "unsaved".
    const dirtyHint = blockElement('core:intro')
      .querySelector('.badge--warn')
      .closest('.tooltip-anchor');
    dirtyHint.focus();
    expect(document.activeElement).toBe(dirtyHint);
    await vi.advanceTimersByTimeAsync(300);
    expect(document.getElementById('app-tooltip').textContent).toBe(
      t('systemPrompt.fragmentEditor.dirtyHint'),
    );

    await advanceAutosave();
    expect(lastCall('prompt.update')[1]).toMatchObject({
      id: 'core:intro',
      content: 'updated intro',
    });

    await vi.advanceTimersByTimeAsync(100);
    await Promise.resolve();
    flushSync();
    expect(
      rpcMock.mock.calls.filter((call) => call[0] === 'prompt.preview').length,
    ).toBeGreaterThan(previewCallsBefore);
  });

  it('reorders with Alt+Arrow keys, keeps focus, persists the layout and autosaves the moved block by id', async () => {
    await mountView();

    const moveWithKey = async (blockId, key) => {
      const layoutCalls = rpcMock.mock.calls.filter(
        (call) => call[0] === 'prompt.set_layout',
      ).length;
      const toggle = blockToggle(blockId);
      toggle.focus();
      pressKey(toggle, key, { altKey: true });
      flushSync();
      await waitForCondition(
        () =>
          rpcMock.mock.calls.filter((call) => call[0] === 'prompt.set_layout')
            .length > layoutCalls,
        100,
      );
    };
    await moveWithKey('core:intro', 'ArrowDown');
    await moveWithKey('tool:bash', 'ArrowUp');

    const movedOrder = [
      'memory:guidance',
      'tool:bash',
      'core:intro',
      'core:soul',
    ];
    expect(blockIds()).toEqual(movedOrder);
    expect(
      lastCall('prompt.set_layout')[1].layout.map((entry) => entry.id),
    ).toEqual(movedOrder);
    expect(document.activeElement).toBe(blockToggle('tool:bash'));

    // The autosave targets core:intro by id even though its index changed.
    vi.useFakeTimers();
    editBlock('core:intro', 'edited after move');
    await advanceAutosave();
    expect(lastCall('prompt.update')[1]).toMatchObject({
      id: 'core:intro',
      content: 'edited after move',
    });
  });

  it('autosaves when the text returns to the prior value during an active save', async () => {
    await mountView();
    const initialContent =
      blockElement('core:intro').querySelector('textarea').value;
    const firstSave = deferred();
    const base = createRpcMock();
    rpcMock.mockImplementation((method, params) =>
      method === 'prompt.update' && params.content === 'first edit'
        ? firstSave.promise
        : base(method, params),
    );

    vi.useFakeTimers();
    editBlock('core:intro', 'first edit');
    await advanceAutosave();
    expect(lastCall('prompt.update')[1].content).toBe('first edit');
    editBlock('core:intro', initialContent);
    firstSave.resolve({ text: 'first edit', is_modified: true });
    await advanceAutosave();

    expect(lastCall('prompt.update')[1].content).toBe(initialContent);
  });

  it('resets a block through prompt.reset after confirmation', async () => {
    await mountView({
      promptReset: {
        id: 'core:intro',
        text: '# Bundled intro',
        is_modified: false,
      },
    });

    Array.from(
      blockElement('core:intro').querySelectorAll('button.btn-secondary'),
    )
      .find(
        (button) =>
          button.textContent.trim() === t('systemPrompt.fragmentEditor.reset'),
      )
      .click();
    flushSync();
    expect(hasCall('prompt.reset')).toBe(false);

    confirmDialog(t('common.reset'));
    flushSync();
    await waitForCondition(() => hasCall('prompt.reset'), 100);
    expect(lastCall('prompt.reset')[1]).toMatchObject({ id: 'core:intro' });
    await waitForCondition(
      () =>
        blockElement('core:intro').querySelector('textarea').value ===
        '# Bundled intro',
      50,
    );
  });

  it('autosaves typing made during a reset that later fails', async () => {
    await mountView();
    const reset = deferred();
    const base = createRpcMock();
    rpcMock.mockImplementation(async (method, params) => {
      if (method === 'prompt.reset') {
        await reset.promise;
        throw new Error('reset failed');
      }
      return base(method, params);
    });
    vi.useFakeTimers();
    Array.from(blockElement('core:intro').querySelectorAll('button'))
      .find(
        (button) =>
          button.textContent.trim() === t('systemPrompt.fragmentEditor.reset'),
      )
      .click();
    flushSync();
    confirmDialog(t('common.reset'));
    expect(hasCall('prompt.reset')).toBe(true);
    editBlock('core:intro', 'typed during reset');
    await advanceAutosave();
    expect(hasCall('prompt.update')).toBe(false);

    reset.resolve();
    await advanceAutosave();
    expect(lastCall('prompt.update')?.[1].content).toBe('typed during reset');
  });

  it.each([
    ['a valid slug', 'my-note', null, null],
    [
      'an invalid slug',
      '1 bad slug!',
      null,
      'systemPrompt.blockList.invalidSlug',
    ],
    [
      'a slug the backend rejects',
      'taken',
      new Error('invalid_request'),
      'systemPrompt.blockList.createFailed',
    ],
  ])(
    'creates a custom block from %s',
    async (_case, slug, createBlockError, errorKey) => {
      await mountView({ createBlockError });

      if (!errorKey) {
        vi.useFakeTimers();
        editBlock('core:intro', 'draft before creating another block');
      }
      clickToolbarButton(t('systemPrompt.blockList.newBlock'));
      flushSync();
      const input = document.getElementById('sp-new-block-name');
      input.value = slug;
      input.dispatchEvent(new Event('input', { bubbles: true }));
      flushSync();
      confirmDialog(t('systemPrompt.blockList.createBlock'));

      if (errorKey) {
        // A refused name stays in the open dialog with the reason beside it.
        await waitForCondition(
          () =>
            document.querySelector('.form-field__error')?.textContent ===
            t(errorKey),
          100,
        );
        expect(hasCall('prompt.create_block')).toBe(createBlockError !== null);
        expect(document.getElementById('sp-new-block-name').value).toBe(slug);
      } else {
        await vi.advanceTimersByTimeAsync(0);
        expect(document.getElementById('sp-new-block-name')).toBeNull();
        expect(lastCall('prompt.create_block')[1]).toMatchObject({ slug });
        expect(
          rpcMock.mock.calls.filter(([method]) => method === 'prompt.list'),
        ).toHaveLength(2);
        expect(hasCall('prompt.update')).toBe(false);
        await advanceAutosave();
        expect(lastCall('prompt.update')[1]).toMatchObject({
          id: 'core:intro',
          content: 'draft before creating another block',
        });
      }
    },
  );

  it('removes a custom block through prompt.remove_block after confirmation', async () => {
    await mountView({
      blocks: [
        ...baseBlocks(),
        {
          id: 'user:my-note',
          owner: 'always',
          kind: 'text',
          source: 'user',
          editable: true,
          enabled: true,
          text: 'custom text',
          is_modified: true,
        },
      ],
    });

    const removeLabel = t('common.remove');
    expect(blockElement('user:my-note').textContent).not.toContain(
      t('systemPrompt.fragmentEditor.reset'),
    );
    Array.from(
      blockElement('user:my-note').querySelectorAll('button.btn-danger'),
    )
      .find((button) => button.textContent.trim() === removeLabel)
      .click();
    flushSync();
    expect(hasCall('prompt.remove_block')).toBe(false);

    confirmDialog(removeLabel);
    flushSync();
    await waitForCondition(() => hasCall('prompt.remove_block'), 100);
    expect(lastCall('prompt.remove_block')[1]).toMatchObject({
      id: 'user:my-note',
    });
  });

  it('resets the layout through prompt.reset_layout after confirmation', async () => {
    await mountView();
    const reload = deferred();
    const base = createRpcMock();
    rpcMock.mockImplementation((method, params) =>
      method === 'prompt.list' ? reload.promise : base(method, params),
    );

    vi.useFakeTimers();
    editBlock('core:intro', 'a save made while refreshing');
    clickToolbarButton(t('systemPrompt.blockList.resetLayout'));
    flushSync();
    expect(hasCall('prompt.reset_layout')).toBe(false);

    confirmDialog(t('common.reset'));
    flushSync();
    await vi.advanceTimersByTimeAsync(0);
    expect(hasCall('prompt.reset_layout')).toBe(true);
    expect(
      rpcMock.mock.calls.filter(([method]) => method === 'prompt.list'),
    ).toHaveLength(2);
    await advanceAutosave();
    expect(lastCall('prompt.update')[1].content).toBe(
      'a save made while refreshing',
    );

    reload.resolve(await base('prompt.list'));
    await vi.advanceTimersByTimeAsync(0);
    expect(blockElement('core:intro').querySelector('textarea').value).toBe(
      'a save made while refreshing',
    );
  });
});
