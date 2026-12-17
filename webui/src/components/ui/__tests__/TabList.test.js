// @vitest-environment jsdom

import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { createRawSnippet, flushSync, mount, unmount } from 'svelte';

vi.mock('svelte', async () => {
  return import('../../../../node_modules/svelte/src/index-client.js');
});

const { default: TabList } = await import('../TabList.svelte');

const ITEMS = [
  { id: 'overview', label: 'Overview' },
  { id: 'usage', label: 'Usage', disabled: true },
  { id: 'runs', label: 'Runs' },
];

describe('TabList', () => {
  let mountedComponent;

  beforeEach(() => {
    document.body.innerHTML = '';
    mountedComponent = null;
  });

  afterEach(async () => {
    if (mountedComponent) {
      await unmount(mountedComponent);
      mountedComponent = null;
    }
    document.body.innerHTML = '';
  });

  function render(props = {}) {
    mountedComponent = mount(TabList, {
      target: document.body,
      props: {
        items: ITEMS,
        value: 'overview',
        ariaLabel: 'Statistics',
        idPrefix: 'statistics',
        ...props,
      },
    });
    flushSync();
    return document.querySelector('.tab-list');
  }

  it('links the active tab to its panel with the canonical ARIA contract', () => {
    const tabList = render();
    const tabs = [...tabList.querySelectorAll('[role="tab"]')];

    expect(tabList.getAttribute('role')).toBe('tablist');
    expect(tabList.getAttribute('aria-label')).toBe('Statistics');
    expect(tabs[0].id).toBe('statistics-tab-overview');
    expect(tabs[0].getAttribute('aria-controls')).toBe(
      'statistics-panel-overview',
    );
    expect(tabs[0].getAttribute('aria-selected')).toBe('true');
    expect(tabs[0].tabIndex).toBe(0);
    expect(tabs[1].disabled).toBe(true);
    expect(tabs[2].tabIndex).toBe(-1);
  });

  it('retains a tab stop when the selected tab is disabled without selecting a replacement', () => {
    const onChange = vi.fn();
    const tabList = render({ value: 'usage', onChange });
    const tabs = [...tabList.querySelectorAll('[role="tab"]')];
    expect(tabs.map((tab) => tab.tabIndex)).toEqual([0, -1, -1]);
    expect(tabs[1].getAttribute('aria-selected')).toBe('true');
    expect(onChange).not.toHaveBeenCalled();
  });

  it('reports pointer selection and moves with arrows, Home, and End while skipping disabled tabs', () => {
    const onChange = vi.fn();
    const tabList = render({ onChange });
    const tabs = [...tabList.querySelectorAll('[role="tab"]')];

    // Selection is reported without duplicating caller-owned state.
    tabs[2].click();
    expect(onChange).toHaveBeenCalledWith('runs', ITEMS[2]);
    expect(tabs[0].getAttribute('aria-selected')).toBe('true');

    onChange.mockClear();
    tabs[0].focus();
    const forward = new KeyboardEvent('keydown', {
      key: 'ArrowRight',
      altKey: true,
      cancelable: true,
      bubbles: true,
    });
    tabs[0].dispatchEvent(forward);
    expect(forward.defaultPrevented).toBe(false);
    expect(document.activeElement).toBe(tabs[0]);
    expect(onChange).not.toHaveBeenCalled();
    tabs[0].dispatchEvent(
      new KeyboardEvent('keydown', { key: 'ArrowRight', bubbles: true }),
    );
    expect(document.activeElement).toBe(tabs[2]);
    expect(onChange).toHaveBeenLastCalledWith('runs', ITEMS[2]);

    tabs[2].dispatchEvent(
      new KeyboardEvent('keydown', { key: 'Home', bubbles: true }),
    );
    expect(document.activeElement).toBe(tabs[0]);

    tabs[0].dispatchEvent(
      new KeyboardEvent('keydown', { key: 'End', bubbles: true }),
    );
    expect(document.activeElement).toBe(tabs[2]);
  });

  it('supports segmented compact styling', () => {
    const tabList = render({
      appearance: 'segmented',
      density: 'compact',
      class: 'extra',
    });

    expect(tabList.classList.contains('tab-list--segmented')).toBe(true);
    expect(tabList.classList.contains('tab-list--compact')).toBe(true);
    expect(tabList.classList.contains('extra')).toBe(true);
  });

  it('shows only the icon of an icon item and names it by its label', () => {
    const icon = createRawSnippet(() => ({
      render: () => '<svg class="test-icon" aria-hidden="true"></svg>',
    }));
    const tabList = render({
      items: [
        { id: 'list', label: 'List', icon },
        { id: 'grid', label: 'Grid' },
      ],
      value: 'list',
    });
    const [iconTab, textTab] = tabList.querySelectorAll('[role="tab"]');

    expect(iconTab.querySelector('.test-icon')).toBeTruthy();
    expect(iconTab.textContent.trim()).toBe('');
    expect(iconTab.getAttribute('aria-label')).toBe('List');
    expect(textTab.textContent.trim()).toBe('Grid');
    expect(textTab.hasAttribute('aria-label')).toBe(false);
  });
});
