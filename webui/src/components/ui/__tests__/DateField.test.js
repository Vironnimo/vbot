// @vitest-environment jsdom

import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { flushSync, mount, unmount } from 'svelte';

import { init } from '../../../lib/i18n.js';
import { reactiveProps } from '../../__tests__/reactiveProps.support.svelte.js';

vi.mock('svelte', async () => {
  return import('../../../../node_modules/svelte/src/index-client.js');
});

const { default: DateField } = await import('../DateField.svelte');

const spaced = (text) => text.replace(/\s/g, ' ');

describe('DateField', () => {
  let mounted;
  let props;
  let changes;

  beforeEach(() => {
    document.body.innerHTML = '';
    init('en');
    changes = [];
  });

  afterEach(async () => {
    if (mounted) await unmount(mounted);
    mounted = null;
    document.body.innerHTML = '';
  });

  function render(initial = {}) {
    props = reactiveProps({
      value: '2026-09-23',
      today: '2026-09-10',
      ariaLabel: 'Start date',
      onChange: (next) => {
        changes.push(next);
        props.value = next;
      },
      ...initial,
    });
    mounted = mount(DateField, { target: document.body, props });
    flushSync();
    return document.body.querySelector('input');
  }

  function type(input, text) {
    input.value = text;
    input.dispatchEvent(new Event('input', { bubbles: true }));
    flushSync();
  }

  function press(target, key, options = {}) {
    const event = new KeyboardEvent('keydown', {
      key,
      bubbles: true,
      cancelable: true,
      ...options,
    });
    target.dispatchEvent(event);
    flushSync();
    return event;
  }

  async function settle() {
    for (let round = 0; round < 4; round += 1) await Promise.resolve();
    flushSync();
  }

  const panel = () => document.body.querySelector('.date-field__panel');
  const day = (label) =>
    [...document.body.querySelectorAll('.date-field__day')].find(
      (cell) => cell.getAttribute('aria-label') === label,
    );

  it.each([
    ['2026-09-23', 'Wed, Sep 23, 2026'],
    ['0099-06-15', 'Mon, Jun 15, 0099'],
  ])('shows %s in the app language', (value, display) => {
    const input = render({ value });

    expect(spaced(input.value)).toBe(display);
    expect(input.getAttribute('aria-label')).toBe('Start date');
  });

  it('ends the last picker month on the final representable day', async () => {
    const input = render({ value: '9999-12-31' });
    press(input, 'ArrowDown');
    await settle();
    const cells = panel().querySelectorAll('[role="gridcell"]');
    expect(cells[cells.length - 1]).toBe(document.activeElement);
    expect(document.activeElement.textContent.trim()).toBe('31');
    expect(panel().querySelectorAll('.date-field__step')[1].disabled).toBe(
      true,
    );
  });

  it.each([
    ['0099-06-15', '0099-06-15'],
    ['Mon, Jun 15, 0099', '0099-06-15'],
    ['10/4', '2026-10-04'],
    ['10/4/27', '2027-10-04'],
    ['Oct 4', '2026-10-04'],
    ['4 October 2027', '2027-10-04'],
    ['Sun, Oct 4, 2026', '2026-10-04'],
    ['2026-10-04', '2026-10-04'],
    // An empty field takes the year of today in the application zone.
    ['Oct 4', '2027-10-04', { value: '', today: '2027-01-01' }],
  ])('reads the typed date %j as %s', (text, expected, initial = {}) => {
    const input = render(initial);

    type(input, text);

    expect(changes).toEqual([expected]);
  });

  it('keeps its date through text that is no date and shows it again on leaving', () => {
    const input = render({ min: '2026-09-01' });
    input.focus();

    for (const text of ['2/30', 'soon', 'Aug 31']) type(input, text);
    expect(changes).toEqual([]);

    input.blur();
    flushSync();
    expect(spaced(input.value)).toBe('Wed, Sep 23, 2026');
  });

  it('clears only when the date is optional', () => {
    const input = render({ required: true });
    type(input, '');
    expect(changes).toEqual([]);

    unmount(mounted);
    mounted = null;
    document.body.innerHTML = '';
    const optional = render();
    type(optional, '  ');
    expect(changes).toEqual(['']);
  });

  it('picks a day with the keyboard and returns to the field', async () => {
    const onkeydown = vi.fn();
    const input = render({ min: '2026-09-22', onkeydown });
    input.focus();

    press(input, 'ArrowDown', { keyCode: 229 });
    expect(panel()).toBeNull();
    input.click();
    type(input, 'pending');
    for (const composing of [{ isComposing: true }, { keyCode: 229 }]) {
      expect(press(input, 'Enter', composing).defaultPrevented).toBe(false);
      expect(press(input, 'Escape', composing).defaultPrevented).toBe(false);
      expect(input.value).toBe('pending');
      expect(panel()).toBeTruthy();
    }
    expect(onkeydown).not.toHaveBeenCalled();

    expect(press(input, 'Enter').defaultPrevented).toBe(true);
    expect(panel()).toBeNull();
    expect(onkeydown).not.toHaveBeenCalled();
    expect(press(input, 'Enter').defaultPrevented).toBe(false);
    expect(onkeydown).toHaveBeenCalledOnce();
    input.click();
    expect(press(input, 'Escape').defaultPrevented).toBe(true);
    expect(panel()).toBeNull();
    press(input, 'ArrowDown');
    await settle();
    expect(input.getAttribute('aria-expanded')).toBe('true');
    expect(document.activeElement).toBe(day('Wednesday, September 23, 2026'));
    expect(
      day('Wednesday, September 23, 2026').getAttribute('aria-selected'),
    ).toBe('true');
    expect(
      day('Thursday, September 10, 2026').getAttribute('aria-current'),
    ).toBe('date');
    expect(day('Monday, September 21, 2026').disabled).toBe(true);

    press(document.activeElement, 'ArrowRight');
    await settle();
    press(document.activeElement, 'ArrowDown');
    await settle();
    expect(panel().querySelector('.date-field__title').textContent).toBe(
      'October 2026',
    );
    press(document.activeElement, 'PageDown');
    await settle();
    expect(document.activeElement).toBe(day('Sunday, November 1, 2026'));

    press(document.activeElement, 'Enter', { isComposing: true });
    expect(changes).toEqual([]);
    press(document.activeElement, 'Enter');
    await settle();
    expect(changes).toEqual(['2026-11-01']);
    expect(panel()).toBeNull();
    expect(document.activeElement).toBe(input);
    expect(spaced(input.value)).toBe('Sun, Nov 1, 2026');
  });

  it('keeps focus on a selectable day across partial months and range limits', async () => {
    const input = render({ min: '2026-09-25', max: '2026-10-03' });
    input.focus();
    press(input, 'ArrowDown');
    await settle();
    const first = day('Friday, September 25, 2026');
    expect(document.activeElement).toBe(first);
    expect(
      panel().querySelector('[aria-label="Previous month"]').disabled,
    ).toBe(true);
    press(first, 'ArrowLeft');
    await settle();
    expect(document.activeElement).toBe(first);
    press(first, 'PageDown');
    await settle();
    const last = day('Saturday, October 3, 2026');
    expect(document.activeElement).toBe(last);
    expect(panel().querySelector('[aria-label="Next month"]').disabled).toBe(
      true,
    );
    press(last, 'ArrowDown');
    await settle();
    press(document.activeElement, 'Enter');
    expect(changes).toEqual(['2026-10-03']);
  });

  it('closes on Escape without a change and claims the key', async () => {
    const input = render();
    input.focus();
    press(input, 'ArrowDown');
    await settle();

    const escape = press(document.activeElement, 'Escape');

    expect(escape.defaultPrevented).toBe(true);
    expect(panel()).toBeNull();
    expect(document.activeElement).toBe(input);
    expect(changes).toEqual([]);
  });

  it('picks a clicked day, also in another month', async () => {
    const input = render();
    input.click();
    await settle();
    expect(document.activeElement).not.toBe(
      day('Wednesday, September 23, 2026'),
    );

    panel()
      .querySelector('[aria-label="Next month"]')
      .dispatchEvent(new MouseEvent('click', { bubbles: true }));
    flushSync();
    day('Monday, October 12, 2026').click();
    flushSync();

    expect(changes).toEqual(['2026-10-12']);
    expect(panel()).toBeNull();
  });
});
