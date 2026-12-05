import { describe, expect, it } from 'vitest';
import { currentPlan } from '../chatTimelinePresentation.js';

const READ = { step: 'Read the code', status: 'completed' };
const FIX = { step: 'Fix the bug', status: 'in_progress' };
const TEST = { step: 'Run the tests', status: 'pending' };
const stored = (steps) => ({ run_id: 'run', tool_call_id: 'call', steps });

describe('currentPlan', () => {
  it.each([
    {
      name: 'a working Session shows its stored plan',
      plan: stored([READ, FIX, TEST]),
      options: { working: true },
      expected: { done: 1, current: FIX, running: true },
    },
    {
      name: 'without a step in progress the first pending step is current',
      plan: stored([READ, TEST]),
      options: { working: true },
      expected: { done: 1, current: TEST, running: true },
    },
    {
      name: 'a finished plan shows while the Session works',
      plan: stored([READ]),
      options: { working: true },
      expected: { done: 1, current: null, running: true },
    },
    {
      name: 'a waiting Session shows its open steps',
      plan: stored([READ, FIX]),
      options: { waiting: true },
      expected: { done: 1, current: FIX, running: false },
    },
    {
      name: 'an idle Session shows none',
      plan: stored([READ, FIX]),
      options: {},
      expected: null,
    },
    {
      name: 'a Session without a stored plan shows none',
      plan: null,
      options: { working: true },
      expected: null,
    },
  ])('$name', ({ plan, options, expected }) => {
    const shown = currentPlan(plan, options);
    if (expected === null) {
      expect(shown).toBeNull();
      return;
    }
    expect(shown).toMatchObject(expected);
    expect(shown.steps.length).toBeGreaterThan(0);
  });
});
