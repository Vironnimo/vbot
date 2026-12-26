// @vitest-environment jsdom

import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { createRawSnippet, flushSync, mount, unmount } from 'svelte';

import { init } from '../../../lib/i18n.js';

vi.mock('svelte', async () => {
  return import('../../../../node_modules/svelte/src/index-client.js');
});

const { default: Modal } = await import('../Modal.svelte');
const { default: MediaLightbox } = await import('../../MediaLightbox.svelte');
const { default: Dropdown } = await import('../../Dropdown.svelte');
const { default: SearchableDropdown } =
  await import('../../SearchableDropdown.svelte');

function snippet(html) {
  return createRawSnippet(() => ({ render: () => html }));
}

describe('Modal', () => {
  let mountedComponent;
  let mountedDropdown;

  beforeEach(() => {
    document.body.innerHTML = '';
    init('en');
    mountedComponent = null;
    mountedDropdown = null;
  });

  afterEach(async () => {
    if (mountedDropdown) {
      await unmount(mountedDropdown);
      mountedDropdown = null;
    }
    if (mountedComponent) {
      await unmount(mountedComponent);
      mountedComponent = null;
    }

    document.body.innerHTML = '';
  });

  function render(props) {
    mountedComponent = mount(Modal, {
      target: document.body,
      props: {
        title: 'Create agent',
        labelledById: 'modal-title',
        body: snippet('<div class="modal-body">body content</div>'),
        ...props,
      },
    });
    flushSync();
  }

  it('renders the dialog semantics, title, and body content without a footer', () => {
    render({});

    const dialog = document.body.querySelector('.modal');
    expect(dialog.getAttribute('role')).toBe('dialog');
    expect(dialog.getAttribute('aria-modal')).toBe('true');
    expect(dialog.getAttribute('aria-labelledby')).toBe('modal-title');

    const title = document.body.querySelector('.modal-title');
    expect(title.id).toBe('modal-title');
    expect(title.textContent).toContain('Create agent');

    expect(document.body.querySelector('.modal-body').textContent).toContain(
      'body content',
    );
    expect(document.body.querySelector('.modal-footer')).toBeNull();
  });

  it('always gives the dialog an accessible name from its visible title', () => {
    render({ labelledById: '' });

    const dialog = document.body.querySelector('.modal');
    const title = document.body.querySelector('.modal-title');
    expect(title.id).not.toBe('');
    expect(dialog.getAttribute('aria-labelledby')).toBe(title.id);
  });

  it('renders an optional footer snippet inside .modal-footer', () => {
    render({ footer: snippet('<span class="my-footer">actions</span>') });

    const footer = document.body.querySelector('.modal-footer');
    expect(footer).toBeTruthy();
    expect(footer.querySelector('.my-footer').textContent).toBe('actions');
  });

  it('closes on the × button, Escape, and a backdrop click, but not on a click inside the dialog box', () => {
    const onClose = vi.fn();
    render({ onClose });

    document.body.querySelector('.modal').click();
    expect(onClose).not.toHaveBeenCalled();

    document.body.querySelector('.modal-close').click();
    expect(onClose).toHaveBeenCalledTimes(1);

    document.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape' }));
    expect(onClose).toHaveBeenCalledTimes(2);

    document.body.querySelector('.modal-overlay').click();
    expect(onClose).toHaveBeenCalledTimes(3);
  });

  it('keeps changed input on a backdrop click and on a selection dragged out of the box', () => {
    const onClose = vi.fn();
    render({
      onClose,
      body: snippet('<div class="modal-body"><input class="field" /></div>'),
    });
    const overlay = document.body.querySelector('.modal-overlay');
    const box = document.body.querySelector('.modal');

    box.dispatchEvent(new Event('pointerdown', { bubbles: true }));
    overlay.dispatchEvent(
      new MouseEvent('click', { bubbles: true, detail: 1 }),
    );
    expect(onClose).not.toHaveBeenCalled();

    document.body
      .querySelector('.field')
      .dispatchEvent(new Event('input', { bubbles: true }));
    overlay.click();
    expect(onClose).not.toHaveBeenCalled();

    document.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape' }));
    expect(onClose).toHaveBeenCalledTimes(1);
  });

  it('describes the dialog by its optional description', () => {
    render({ description: 'Runs on the server.' });

    const dialog = document.body.querySelector('.modal');
    const description = document.getElementById(
      dialog.getAttribute('aria-describedby'),
    );
    expect(description.textContent).toBe('Runs on the server.');
  });

  it('leaves Escape consumed by a nested control to that control', () => {
    const onClose = vi.fn();
    render({ onClose });
    const body = document.body.querySelector('.modal-body');
    body.addEventListener('keydown', (event) => event.preventDefault(), {
      once: true,
    });
    const escape = () =>
      new KeyboardEvent('keydown', {
        key: 'Escape',
        bubbles: true,
        cancelable: true,
      });
    body.dispatchEvent(escape());
    expect(onClose).not.toHaveBeenCalled();
    const unhandledEscape = escape();
    body.dispatchEvent(unhandledEscape);
    expect(onClose).toHaveBeenCalledTimes(1);
    expect(unhandledEscape.defaultPrevented).toBe(true);
  });

  it.each([
    ['isComposing', { isComposing: true }],
    ['legacy keyCode 229', { keyCode: 229 }],
  ])(
    'lets only the newest of stacked dialogs answer shortcuts outside IME (%s)',
    async (_name, composition) => {
      const outerClose = vi.fn();
      const onInnerClose = vi.fn();
      render({ onClose: outerClose });
      const inner = mount(Modal, {
        target: document.body,
        props: {
          title: 'Choose folder',
          body: snippet(
            '<div class="modal-body"><input class="inner-draft" /><button class="inner-action">Pick</button></div>',
          ),
          onClose: onInnerClose,
        },
      });
      flushSync();
      const innerClose = document.body
        .querySelectorAll('.modal')[1]
        .querySelector('.modal-close');
      innerClose.focus();

      // Tab between the inner dialog's own controls stays the browser's move.
      const tab = new KeyboardEvent('keydown', {
        key: 'Tab',
        bubbles: true,
        cancelable: true,
      });
      innerClose.dispatchEvent(tab);
      expect(tab.defaultPrevented).toBe(false);
      expect(document.activeElement).toBe(innerClose);

      const draft = document.body.querySelector('.inner-draft');
      draft.value = 'unfinished input';
      draft.focus();
      const composingEscape = new KeyboardEvent('keydown', {
        key: 'Escape',
        bubbles: true,
        cancelable: true,
        ...composition,
      });
      const backgroundKeydown = vi.fn();
      window.addEventListener('keydown', backgroundKeydown);
      try {
        draft.dispatchEvent(composingEscape);
      } finally {
        window.removeEventListener('keydown', backgroundKeydown);
      }
      expect(backgroundKeydown).not.toHaveBeenCalled();
      expect(composingEscape.defaultPrevented).toBe(false);
      expect(onInnerClose).not.toHaveBeenCalled();
      expect(outerClose).not.toHaveBeenCalled();
      expect(document.body.querySelectorAll('[role="dialog"]')).toHaveLength(2);
      expect(document.activeElement).toBe(draft);
      expect(draft.value).toBe('unfinished input');

      draft.dispatchEvent(
        new KeyboardEvent('keydown', { key: 'Escape', bubbles: true }),
      );
      expect(onInnerClose).toHaveBeenCalledTimes(1);
      expect(outerClose).not.toHaveBeenCalled();

      await unmount(inner);
      document.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape' }));
      expect(outerClose).toHaveBeenCalledTimes(1);
    },
  );

  it('keeps a lightbox above a modal in the same keyboard and isolation stack', async () => {
    const outerClose = vi.fn();
    const innerClose = vi.fn();
    render({ onClose: outerClose });
    const outer = document.querySelector('.modal');
    const previous = document.activeElement;
    const inner = mount(MediaLightbox, {
      target: document.body,
      props: {
        items: [
          { kind: 'image', src: '/image.png' },
          { kind: 'image', src: '/next.png' },
        ],
        onClose: innerClose,
      },
    });
    flushSync();
    try {
      expect(outer.closest('.modal-overlay').inert).toBe(true);
      const close = document.querySelector('.image-lightbox__close');
      expect(document.activeElement).toBe(close);
      const back = new KeyboardEvent('keydown', {
        key: 'ArrowLeft',
        altKey: true,
        cancelable: true,
        bubbles: true,
      });
      close.dispatchEvent(back);
      flushSync();
      expect(back.defaultPrevented).toBe(false);
      expect(
        document.querySelector('.image-lightbox img').getAttribute('src'),
      ).toBe('/image.png');
      close.dispatchEvent(
        new KeyboardEvent('keydown', { key: 'Escape', bubbles: true }),
      );
      expect(innerClose).toHaveBeenCalledOnce();
      expect(outerClose).not.toHaveBeenCalled();
    } finally {
      await unmount(inner);
    }
    expect(outer.closest('.modal-overlay').inert).toBe(false);
    expect(document.activeElement).toBe(previous);
    document.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape' }));
    expect(outerClose).toHaveBeenCalledOnce();
  });

  it('keeps the background isolated when the underlying modal is removed', async () => {
    const opener = document.createElement('button');
    document.body.append(opener);
    opener.focus();
    render({});
    const inner = mount(MediaLightbox, {
      target: document.body,
      props: { items: [{ kind: 'image', src: '/image.png' }] },
    });
    flushSync();
    try {
      const close = document.querySelector('.image-lightbox__close');
      expect(opener.inert).toBe(true);
      expect(document.activeElement).toBe(close);

      await unmount(mountedComponent);
      mountedComponent = null;
      expect(opener.inert).toBe(true);
      expect(document.activeElement).toBe(close);
    } finally {
      await unmount(inner);
    }
    expect(opener.inert).toBe(false);
    expect(document.activeElement).toBe(opener);
  });

  it('lets Tab reach a searchable dropdown action and Escape close only the picker', async () => {
    const onClose = vi.fn();
    const onFooterAction = vi.fn();
    render({ onClose });
    const dialog = document.querySelector('.modal');
    mountedDropdown = mount(SearchableDropdown, {
      target: dialog.querySelector('.modal-body'),
      props: {
        options: ['alpha', 'beta'],
        footerActionLabel: 'Show more',
        onFooterAction,
      },
    });
    flushSync();
    await mountedDropdown.open();
    const input = document.activeElement;
    const footer = document.querySelector('.searchable-dropdown__footer');
    const trigger = dialog.querySelector('[aria-haspopup="listbox"]');
    const press = (key, shiftKey = false) => {
      const event = new KeyboardEvent('keydown', {
        key,
        shiftKey,
        bubbles: true,
        cancelable: true,
      });
      document.activeElement.dispatchEvent(event);
      flushSync();
      expect(event.defaultPrevented).toBe(true);
    };
    press('Tab');
    expect(document.activeElement).toBe(footer);
    press('Tab', true);
    expect(document.activeElement).toBe(input);
    press('Tab');
    footer.click();
    expect(onFooterAction).toHaveBeenCalledOnce();
    expect(document.activeElement).toBe(input);
    press('Tab');
    press('Escape');
    expect(document.activeElement).toBe(trigger);
    expect(trigger.getAttribute('aria-expanded')).toBe('false');
    expect(onClose).not.toHaveBeenCalled();

    await mountedDropdown.open();
    press('Tab');
    press('Tab');
    expect(document.activeElement).toBe(dialog.querySelector('.modal-close'));
  });

  it('blocks every close path while closeDisabled', () => {
    const onClose = vi.fn();
    render({ onClose, closeDisabled: true });

    expect(document.body.querySelector('.modal-close').disabled).toBe(true);

    document.body.querySelector('.modal-close').click();
    document.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape' }));
    document.body.querySelector('.modal-overlay').click();

    expect(onClose).not.toHaveBeenCalled();
  });

  it.each([
    ['simple', Dropdown],
    ['searchable', SearchableDropdown],
  ])(
    'traps Tab navigation with a %s dropdown, isolates the background, and restores focus',
    async (_name, Picker) => {
      const opener = document.createElement('button');
      opener.textContent = 'Open';
      document.body.append(opener);
      opener.focus();

      render({
        body: snippet(
          `<div class="modal-body">
            <button class="body-action">Action</button>
            <div class="picker"></div><input class="after-picker" />
            <button tabindex="-1">Inactive tab</button>
            <div hidden><button>Hidden action</button></div>
            <fieldset disabled><input /></fieldset>
          </div>`,
        ),
      });

      const dialog = document.body.querySelector('.modal');
      const closeButton = dialog.querySelector('.modal-close');
      const afterPicker = dialog.querySelector('.after-picker');
      expect(document.activeElement).toBe(dialog);
      expect(opener.inert).toBe(true);

      document.dispatchEvent(
        new KeyboardEvent('keydown', { key: 'Tab', bubbles: true }),
      );
      expect(document.activeElement).toBe(closeButton);

      afterPicker.focus();
      document.dispatchEvent(
        new KeyboardEvent('keydown', { key: 'Tab', bubbles: true }),
      );
      expect(document.activeElement).toBe(closeButton);

      closeButton.focus();
      document.dispatchEvent(
        new KeyboardEvent('keydown', {
          key: 'Tab',
          shiftKey: true,
          bubbles: true,
        }),
      );
      expect(document.activeElement).toBe(afterPicker);

      const pickerHost = dialog.querySelector('.picker');
      mountedDropdown = mount(Picker, {
        target: pickerHost,
        props: { options: ['alpha', 'beta'], value: 'alpha' },
      });
      flushSync();
      const trigger = pickerHost.querySelector('button');
      for (const shiftKey of [false, true]) {
        await mountedDropdown.open();
        flushSync();
        const panelFocus = document.activeElement;
        expect(dialog.contains(panelFocus)).toBe(false);
        const tab = new KeyboardEvent('keydown', {
          key: 'Tab',
          shiftKey,
          bubbles: true,
          cancelable: true,
        });
        panelFocus.dispatchEvent(tab);
        flushSync();
        expect(trigger.getAttribute('aria-expanded')).toBe('false');
        // jsdom does not perform native Tab navigation. Restoring the trigger
        // and leaving Tab unconsumed lets the browser reach the next/previous
        // field instead of wrapping to a dialog boundary.
        expect(document.activeElement).toBe(trigger);
        expect(tab.defaultPrevented).toBe(false);
      }

      // A dropdown at the end still wraps inside the dialog.
      afterPicker.after(pickerHost);
      await mountedDropdown.open();
      flushSync();
      const boundaryTab = new KeyboardEvent('keydown', {
        key: 'Tab',
        bubbles: true,
        cancelable: true,
      });
      document.activeElement.dispatchEvent(boundaryTab);
      flushSync();
      expect(boundaryTab.defaultPrevented).toBe(true);
      expect(document.activeElement).toBe(closeButton);

      await unmount(mountedDropdown);
      mountedDropdown = null;

      await unmount(mountedComponent);
      mountedComponent = null;
      expect(opener.inert).toBe(false);
      expect(document.activeElement).toBe(opener);
    },
  );
});
