// @vitest-environment jsdom

import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { flushSync, mount, unmount } from 'svelte';

import { init } from '../../lib/i18n.js';
import { reactiveProps } from './reactiveProps.support.svelte.js';

vi.mock('svelte', async () => {
  return import('../../../node_modules/svelte/src/index-client.js');
});

const { default: SearchableDropdown } =
  await import('../SearchableDropdown.svelte');

describe('SearchableDropdown', () => {
  let mountedComponent;

  beforeEach(() => {
    document.body.innerHTML = '';
    init('en');
    mountedComponent = null;
  });

  afterEach(async () => {
    if (mountedComponent) {
      await unmount(mountedComponent);
      mountedComponent = null;
    }

    document.body.innerHTML = '';
  });

  it.each([false, true])(
    'keeps the keyboard target mounted in a large grouped picker (tree %s)',
    async (tree) => {
      const options = Array.from({ length: 450 }, (_, index) => ({
        value: String(index),
        label: 'Model ' + index,
        group: 'example',
        favorite: { active: false, toggle: () => {} },
      }));
      const onValueChange = vi.fn();
      const onGroupToggle = vi.fn();
      const props = reactiveProps({
        options,
        onValueChange,
        onGroupToggle,
        value: '187',
        collapsibleGroups: tree,
        groups: [{ id: 'example', label: 'Provider' }],
        expandedGroups: ['example'],
      });
      mountedComponent = mount(SearchableDropdown, {
        target: document.body,
        props,
      });
      flushSync();
      await mountedComponent.open();
      const input = document.querySelector('[role="combobox"]');
      const list = document.getElementById(input.getAttribute('aria-controls'));
      const active = () =>
        document.getElementById(input.getAttribute('aria-activedescendant'));
      expect(active().textContent.trim()).toBe('Model 187');
      expect(
        list.querySelectorAll('[role=option], [role=treeitem]').length,
      ).toBeLessThan(100);
      if (!tree) {
        const groups = list.querySelectorAll('[role=group]');
        expect(groups).toHaveLength(1);
        expect(groups[0].getAttribute('aria-label')).toBe('example');
        expect(groups[0].contains(active())).toBe(true);
        expect(active().getAttribute('aria-posinset')).toBe('188');
        expect(active().getAttribute('aria-setsize')).toBe('450');
      }
      const previous = active();
      props.options = options.map((option) => ({
        ...option,
        favorite: { ...option.favorite, active: option.value === '187' },
      }));
      flushSync();
      expect(active()).toBe(previous);
      expect(previous.nextElementSibling.getAttribute('aria-pressed')).toBe(
        'true',
      );
      if (tree) {
        input.dispatchEvent(
          new KeyboardEvent('keydown', { key: 'Home', bubbles: true }),
        );
        flushSync();
        input.dispatchEvent(
          new KeyboardEvent('keydown', {
            key: 'ArrowLeft',
            altKey: true,
            bubbles: true,
          }),
        );
        expect(onGroupToggle).not.toHaveBeenCalled();
        const collapse = new KeyboardEvent('keydown', {
          key: 'ArrowLeft',
          bubbles: true,
          cancelable: true,
        });
        input.dispatchEvent(collapse);
        expect(collapse.defaultPrevented).toBe(true);
        expect(onGroupToggle).toHaveBeenCalledWith('example', false);
      }
      input.dispatchEvent(
        new KeyboardEvent('keydown', { key: 'End', bubbles: true }),
      );
      await vi.waitFor(() =>
        expect(active()?.textContent.trim()).toBe('Model 449'),
      );
      if (!tree) {
        const group = active().closest('[role=group]');
        expect(group.getAttribute('aria-label')).toBe('example');
        expect(active().getAttribute('aria-posinset')).toBe('450');
      }
      input.value = 'MODEL 372';
      input.dispatchEvent(new Event('input', { bubbles: true }));
      await vi.waitFor(() =>
        expect(active()?.textContent.trim()).toBe('Model 372'),
      );
      input.dispatchEvent(
        new KeyboardEvent('keydown', { key: 'Enter', bubbles: true }),
      );
      expect(onValueChange.mock.calls[0][0]).toBe('372');
    },
  );

  it('numbers ungrouped options across sections of a large listbox', async () => {
    const options = [
      { value: 'start', label: 'Start' },
      ...Array.from({ length: 100 }, (_, index) => ({
        value: String(index),
        label: 'Model ' + index,
        group: 'Provider',
      })),
      { value: 'end', label: 'End' },
    ];
    mountedComponent = mount(SearchableDropdown, {
      target: document.body,
      props: { options, value: 'end' },
    });
    flushSync();
    await mountedComponent.open();
    const input = document.querySelector('[role=combobox]');
    const active = document.getElementById(
      input.getAttribute('aria-activedescendant'),
    );
    expect(active.textContent.trim()).toBe('End');
    expect(active.closest('[role=group]')).toBeNull();
    expect(active.getAttribute('aria-posinset')).toBe('2');
    expect(active.getAttribute('aria-setsize')).toBe('2');
  });

  it('balances open-state callbacks when reopened or removed while open', async () => {
    const onOpenChange = vi.fn();
    mountedComponent = mount(SearchableDropdown, {
      target: document.body,
      props: { options: ['alpha'], onOpenChange },
    });
    flushSync();
    await mountedComponent.open();
    await mountedComponent.open();
    expect(onOpenChange.mock.calls).toEqual([[true]]);
    await unmount(mountedComponent);
    mountedComponent = null;
    expect(onOpenChange.mock.calls).toEqual([[true], [false]]);
  });

  it('portals a fixed panel sized to its trigger and closes on outside mousedown or page scroll', async () => {
    const host = document.createElement('div');
    document.body.append(host);
    mountedComponent = mount(SearchableDropdown, {
      target: host,
      props: {
        id: 'floating-searchable-dropdown',
        value: 'alpha',
        options: ['alpha', 'beta'],
      },
    });
    flushSync();

    const trigger = document.querySelector('#floating-searchable-dropdown');
    // The chevron keeps the design-specified 10 by 10 size.
    const chevron = trigger.querySelector('.dropdown-chevron');
    expect(chevron.getAttribute('width')).toBe('10');
    expect(chevron.getAttribute('height')).toBe('10');
    expect(chevron.getAttribute('viewBox')).toBe('0 0 12 12');
    trigger.getBoundingClientRect = () => ({
      x: 120,
      y: 180,
      left: 120,
      top: 180,
      right: 464,
      bottom: 212,
      width: 344,
      height: 32,
    });
    const root = trigger.closest('.searchable-dropdown');
    const panel = () => document.querySelector('.searchable-dropdown__panel');
    const open = async () => {
      trigger.click();
      await vi.waitFor(() => {
        expect(panel()?.getAttribute('style')).toContain('width: 344px');
      });
    };

    // A mousedown while closed leaves the dropdown alone.
    document.body.dispatchEvent(new MouseEvent('mousedown', { bubbles: true }));
    flushSync();
    expect(root.dataset.state).toBe('closed');

    await open();
    expect(root.dataset.state).toBe('open');
    expect(trigger.getAttribute('aria-expanded')).toBe('true');
    // Portaled to <body> so no card or modal ancestor can clip or cover it.
    expect(panel().parentElement).toBe(document.body);
    expect(host.contains(panel())).toBe(false);
    expect(panel().dataset.positioning).toBe('fixed');
    expect(panel().dataset.placement).toBe('bottom');

    document.body.dispatchEvent(new MouseEvent('mousedown', { bubbles: true }));
    flushSync();
    expect(root.dataset.state).toBe('closed');
    expect(panel()).toBeNull();

    await open();
    panel()
      .querySelector('.searchable-dropdown__options')
      .dispatchEvent(new Event('scroll'));
    flushSync();
    expect(root.dataset.state).toBe('open');

    window.dispatchEvent(new Event('scroll'));
    flushSync();
    expect(root.dataset.state).toBe('closed');
  });

  it('leaves room for the search header and the footer action near the viewport bottom', async () => {
    const originalHeight = window.innerHeight;
    window.innerHeight = 800;
    try {
      mountedComponent = mount(SearchableDropdown, {
        target: document.body,
        props: {
          id: 'footer-searchable-dropdown',
          options: ['alpha', 'beta'],
          footerActionLabel: 'Show all models',
        },
      });
      flushSync();
      const trigger = document.querySelector('#footer-searchable-dropdown');
      trigger.getBoundingClientRect = () => ({
        x: 120,
        y: 538,
        left: 120,
        top: 538,
        right: 464,
        bottom: 568,
        width: 344,
        height: 30,
      });

      trigger.click();
      // 800 - 568 - 12 = 220px below; header and footer keep 44 + 36 of it.
      await vi.waitFor(() => {
        expect(
          document
            .querySelector('.searchable-dropdown__panel')
            ?.getAttribute('style'),
        ).toContain('--searchable-dropdown-options-max-height: 140px');
      });
    } finally {
      window.innerHeight = originalHeight;
    }
  });

  it.each([
    ['isComposing', { isComposing: true }],
    ['legacy keyCode 229', { keyCode: 229 }],
  ])(
    'uses combobox/listbox keyboard navigation outside IME (%s)',
    async (_name, composition) => {
      const onValueChange = vi.fn();
      mountedComponent = mount(SearchableDropdown, {
        target: document.body,
        props: {
          id: 'keyboard-searchable-dropdown',
          value: 'alpha',
          options: ['alpha', 'beta', 'gamma'],
          searchPlaceholder: 'Filter models',
          onValueChange,
        },
      });
      flushSync();

      const trigger = document.querySelector('#keyboard-searchable-dropdown');
      trigger.dispatchEvent(
        new KeyboardEvent('keydown', { key: 'ArrowDown', bubbles: true }),
      );
      await vi.waitFor(() => {
        expect(document.activeElement?.getAttribute('role')).toBe('combobox');
      });

      const input = document.activeElement;
      const listbox = document.querySelector('[role="listbox"]');
      expect(input.getAttribute('aria-controls')).toBe(listbox.id);
      expect(input.getAttribute('aria-label')).toBe('Filter models');
      expect(input.getAttribute('aria-activedescendant')).toContain(
        '-option-0',
      );

      input.value = 'a';
      input.dispatchEvent(new Event('input', { bubbles: true }));
      flushSync();
      for (const key of ['Enter', 'Escape']) {
        const event = new KeyboardEvent('keydown', {
          key,
          bubbles: true,
          cancelable: true,
          ...composition,
        });
        input.dispatchEvent(event);
        flushSync();
        expect(event.defaultPrevented).toBe(false);
        expect(onValueChange).not.toHaveBeenCalled();
        expect(document.querySelector('[role="combobox"]')).toBe(input);
        expect(document.activeElement).toBe(input);
        expect(input.value).toBe('a');
        expect(input.getAttribute('aria-activedescendant')).toContain(
          '-option-0',
        );
      }

      input.dispatchEvent(
        new KeyboardEvent('keydown', { key: 'ArrowDown', bubbles: true }),
      );
      await vi.waitFor(() => {
        expect(input.getAttribute('aria-activedescendant')).toContain(
          '-option-1',
        );
      });
      input.dispatchEvent(
        new KeyboardEvent('keydown', { key: 'Enter', bubbles: true }),
      );

      expect(onValueChange).toHaveBeenCalledWith(
        'beta',
        expect.objectContaining({ value: 'beta' }),
      );
      expect(document.activeElement).toBe(trigger);

      await mountedComponent.open();
      flushSync();
      const escape = new KeyboardEvent('keydown', {
        key: 'Escape',
        bubbles: true,
        cancelable: true,
      });
      document.activeElement.dispatchEvent(escape);
      flushSync();
      expect(escape.defaultPrevented).toBe(true);
      expect(document.querySelector('[role="combobox"]')).toBeNull();
      expect(document.activeElement).toBe(trigger);
    },
  );

  it('toggles a favorite by its star or Shift+Enter without choosing the option', async () => {
    const onValueChange = vi.fn();
    const toggle = vi.fn();
    mountedComponent = mount(SearchableDropdown, {
      target: document.body,
      props: {
        onValueChange,
        options: [
          {
            value: 'beta',
            label: 'Beta',
            favorite: { active: true, listed: true, toggle },
          },
          { value: 'gamma', label: 'Gamma' },
        ],
      },
    });
    flushSync();
    await mountedComponent.open();
    flushSync();

    const star = document.querySelector('.searchable-dropdown__favorite');
    expect(
      document.querySelectorAll('.searchable-dropdown__favorite'),
    ).toHaveLength(1);
    expect(star.getAttribute('aria-pressed')).toBe('true');
    expect(star.getAttribute('aria-label')).toBe('Remove from favorites');
    expect(star.closest('[role="option"]')).toBeNull();

    star.click();
    expect(toggle).toHaveBeenCalledTimes(1);

    document.activeElement.dispatchEvent(
      new KeyboardEvent('keydown', {
        key: 'Enter',
        shiftKey: true,
        bubbles: true,
        cancelable: true,
      }),
    );
    flushSync();
    expect(toggle).toHaveBeenCalledTimes(2);
    expect(onValueChange).not.toHaveBeenCalled();
    expect(
      document.querySelector('.searchable-dropdown__favorite'),
    ).not.toBeNull();
  });

  it('renders option decorations and an invalid choice and opens programmatically', async () => {
    mountedComponent = mount(SearchableDropdown, {
      target: document.body,
      props: {
        id: 'decorated-searchable-dropdown',
        invalid: true,
        value: 'gamma',
        options: [
          {
            value: 'beta',
            label: 'Beta',
            statusDot: 'running',
            marker: { label: 'Verified' },
          },
          {
            value: 'gamma',
            label: 'Gamma',
            statusDot: 'unread',
            badge: 3,
            ariaLabel: 'Gamma: 3 unread results',
          },
          {
            value: 'openai/gpt-5.2',
            label: 'openai/gpt-5.2',
            labelLead: 'openai/',
          },
        ],
      },
    });
    flushSync();

    const trigger = document.querySelector('#decorated-searchable-dropdown');
    expect(trigger.querySelector('.tab-indicator--unread')).toBeTruthy();
    expect(trigger.classList).toContain('dropdown-trigger--invalid');

    await mountedComponent.open();
    flushSync();

    expect(document.activeElement?.getAttribute('role')).toBe('combobox');
    const gamma = document.querySelector(
      '[role="option"][aria-label="Gamma: 3 unread results"]',
    );
    expect(gamma?.getAttribute('aria-selected')).toBe('true');
    expect(gamma?.querySelector('.count-badge')?.textContent).toBe('3');
    expect(gamma?.querySelector('.option-marker')).toBeNull();
    // A marker is an icon named for assistive technology, inside the option
    // and only in the list, never on the trigger.
    const beta = document.querySelector('[role="option"]');
    expect(beta?.textContent).toContain('Beta');
    expect(
      beta?.querySelector('[role="img"][aria-label="Verified"]'),
    ).toBeTruthy();
    expect(trigger.querySelector('.option-marker')).toBeNull();
    // A label lead (a Model id's provider path) is part of the label, muted.
    const model = document.querySelector('[role="option"]:last-of-type');
    expect(model?.textContent.trim()).toBe('openai/gpt-5.2');
    expect(
      model?.querySelector('.searchable-dropdown__label-lead')?.textContent,
    ).toBe('openai/');
  });
});
