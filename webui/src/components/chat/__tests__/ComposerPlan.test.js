// @vitest-environment jsdom
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { mount, unmount, flushSync } from 'svelte';
import { reactiveProps } from '../../__tests__/reactiveProps.support.svelte.js';
import ComposerPlan from '../ComposerPlan.svelte';
import { init, t } from '../../../lib/i18n.js';

vi.mock(
  'svelte',
  async () => import('../../../../node_modules/svelte/src/index-client.js'),
);

let component;

beforeEach(() => {
  init();
});

afterEach(() => {
  if (component) unmount(component);
  component = null;
  document.body.innerHTML = '';
});

function render(plan) {
  component = mount(ComposerPlan, { target: document.body, props: { plan } });
  flushSync();
  return document.querySelector('.composer-plan');
}

describe('ComposerPlan', () => {
  it('shows progress and the current step, and every step on request', () => {
    const steps = [
      { step: 'Read the code', status: 'completed' },
      { step: 'Fix the bug', status: 'in_progress' },
      { step: 'Run the tests', status: 'pending' },
    ];
    const bar = render({ steps, done: 1, current: steps[1], running: true });

    expect(
      bar.querySelector('.composer-plan__progress').textContent.trim(),
    ).toBe(t('chat.plan.progress', { done: 1, total: 3 }));
    expect(bar.querySelector('.composer-plan__current').textContent).toBe(
      'Fix the bug',
    );
    expect(bar.querySelector('.plan-steps')).toBeNull();

    const toggle = bar.querySelector('button');
    expect(toggle.getAttribute('aria-expanded')).toBe('false');
    toggle.click();
    flushSync();

    expect(toggle.getAttribute('aria-expanded')).toBe('true');
    expect(
      Array.from(bar.querySelectorAll('.plan-steps__step'), (row) => [
        row.querySelector('.plan-steps__marker').getAttribute('aria-label'),
        row.querySelector('.plan-steps__text').textContent,
      ]),
    ).toEqual([
      [t('chat.plan.status.completed'), 'Read the code'],
      [t('chat.plan.status.in_progress'), 'Fix the bug'],
      [t('chat.plan.status.pending'), 'Run the tests'],
    ]);
  });

  it('names a finished plan and shows nothing without one', () => {
    const steps = [{ step: 'Read the code', status: 'completed' }];
    const bar = render({ steps, done: 1, current: null, running: true });
    expect(bar.querySelector('.composer-plan__current').textContent).toBe(
      t('chat.plan.allDone'),
    );
    unmount(component);
    component = null;

    expect(render(null)).toBeNull();
  });

  it('keeps disclosure open across plan updates and resets on session switch or close', () => {
    const steps = [
      { step: 'Read the code', status: 'in_progress' },
      { step: 'Run the tests', status: 'pending' },
    ];
    const props = reactiveProps({
      plan: { steps, done: 0, current: steps[0], running: true },
      scopeKey: 'coder::session-one',
    });
    component = mount(ComposerPlan, { target: document.body, props });
    flushSync();

    const toggle = () => document.querySelector('.composer-plan button');
    toggle().click();
    flushSync();
    expect(toggle().getAttribute('aria-expanded')).toBe('true');

    // Updating the plan in the same Session keeps the checklist expanded.
    const nextSteps = [
      { step: 'Read the code', status: 'completed' },
      { step: 'Run the tests', status: 'in_progress' },
    ];
    props.plan = {
      steps: nextSteps,
      done: 1,
      current: nextSteps[1],
      running: true,
    };
    flushSync();
    expect(toggle().getAttribute('aria-expanded')).toBe('true');

    // Switching Sessions collapses the disclosure.
    props.scopeKey = 'coder::session-two';
    flushSync();
    expect(toggle().getAttribute('aria-expanded')).toBe('false');

    // Expanding again and closing the plan collapses it for the next plan.
    toggle().click();
    flushSync();
    expect(toggle().getAttribute('aria-expanded')).toBe('true');
    props.plan = null;
    flushSync();
    props.plan = {
      steps: nextSteps,
      done: 1,
      current: nextSteps[1],
      running: true,
    };
    flushSync();
    expect(toggle().getAttribute('aria-expanded')).toBe('false');
  });
});
