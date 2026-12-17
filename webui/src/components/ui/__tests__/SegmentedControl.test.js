// @vitest-environment jsdom

import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { flushSync, mount, unmount } from 'svelte';

vi.mock('svelte', async () => {
  return import('../../../../node_modules/svelte/src/index-client.js');
});

const { default: SegmentedControl } =
  await import('../SegmentedControl.svelte');

const OPTIONS = [
  { value: '', label: 'Default' },
  { value: 'low', label: 'Low' },
  { value: 'medium', label: 'Medium', disabled: true },
  { value: 'high', label: 'High' },
];

describe('SegmentedControl', () => {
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

  function render(props) {
    mountedComponent = mount(SegmentedControl, {
      target: document.body,
      props: { options: OPTIONS, ariaLabel: 'Effort', ...props },
    });
    flushSync();
    return [...document.body.querySelectorAll('[role="radio"]')];
  }

  function press(key, altKey = false) {
    const event = new KeyboardEvent('keydown', {
      key,
      altKey,
      bubbles: true,
      cancelable: true,
    });
    document.activeElement.dispatchEvent(event);
    flushSync();
    return event;
  }

  it('is a radio group with one Tab stop on the chosen option', () => {
    const radios = render({ value: 'low' });
    const group = document.body.querySelector('[role="radiogroup"]');
    expect(group.getAttribute('aria-label')).toBe('Effort');
    expect(radios.map((radio) => radio.getAttribute('aria-checked'))).toEqual([
      'false',
      'true',
      'false',
      'false',
    ]);
    expect(radios.map((radio) => radio.tabIndex)).toEqual([-1, 0, -1, -1]);
    expect(radios[2].disabled).toBe(true);
  });

  it('chooses by click and by arrow, Home and End keys, skipping disabled options', () => {
    const onChange = vi.fn();
    const radios = render({ value: 'low', onChange });
    radios[3].click();
    expect(onChange).toHaveBeenLastCalledWith('high');
    // Choosing the chosen option again reports nothing.
    radios[1].click();
    expect(onChange).toHaveBeenCalledTimes(1);

    radios[1].focus();
    expect(press('ArrowLeft', true).defaultPrevented).toBe(false);
    expect(onChange).toHaveBeenCalledTimes(1);
    expect(document.activeElement).toBe(radios[1]);
    press('ArrowRight');
    expect(onChange).toHaveBeenLastCalledWith('high');
    expect(document.activeElement).toBe(radios[3]);
    press('Home');
    expect(onChange).toHaveBeenLastCalledWith('');
    press('End');
    expect(onChange).toHaveBeenLastCalledWith('high');
  });
});
