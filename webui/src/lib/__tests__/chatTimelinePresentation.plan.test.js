import { describe, expect, it } from 'vitest';
import { currentPlan } from '../chatTimelinePresentation.js';
import {
  assistantRun,
  toolItem,
} from '../../components/__tests__/timelineItems.support.js';

const READ = { step: 'Read the code', status: 'completed' };
const FIX = { step: 'Fix the bug', status: 'in_progress' };
const TEST = { step: 'Run the tests', status: 'pending' };
const done = (step) => ({ ...step, status: 'completed' });

function planCall(id, steps, options = {}) {
  return toolItem({
    id,
    name: 'update_plan',
    arguments: { plan: steps },
    result: { ok: true },
    display: {
      version: 1,
      hidden_argument_keys: [],
      primary: [],
      facts: [],
      details: steps.length > 0 ? [{ type: 'plan', steps }] : [],
    },
    ...options,
  });
}

describe('currentPlan', () => {
  it.each([
    {
      name: 'the running Run shows its last successful plan',
      runs: [
        assistantRun('one', [
          planCall('first', [TEST]),
          planCall('second', [READ, FIX, TEST]),
          planCall('failed', [], { status: 'failed' }),
        ]),
      ],
      expected: { done: 1, current: FIX, running: true },
    },
    {
      name: 'without a step in progress the first pending step is current',
      runs: [assistantRun('one', [planCall('call', [READ, TEST, TEST])])],
      expected: { done: 1, current: TEST, running: true },
    },
    {
      name: 'a running Run keeps a finished plan',
      runs: [assistantRun('one', [planCall('call', [READ, done(FIX)])])],
      expected: { done: 2, current: null, running: true },
    },
    {
      name: 'an ended Run keeps open steps',
      runs: [
        assistantRun('one', [planCall('call', [READ, FIX])], {
          status: 'completed',
        }),
      ],
      expected: { done: 1, current: FIX, running: false },
    },
    {
      name: 'an ended Run hides a finished plan',
      runs: [
        assistantRun('one', [planCall('call', [READ, done(TEST)])], {
          status: 'completed',
        }),
      ],
      expected: null,
    },
    {
      name: 'a later Run keeps the open plan of an earlier one',
      runs: [
        assistantRun('one', [planCall('call', [READ, FIX])], {
          status: 'completed',
        }),
        assistantRun('two', []),
      ],
      expected: { done: 1, current: FIX, running: true },
    },
    {
      name: 'a later Run hides a plan an earlier Run finished',
      runs: [
        assistantRun('one', [planCall('call', [READ, done(FIX)])], {
          status: 'completed',
        }),
        assistantRun('two', []),
      ],
      expected: null,
    },
    {
      name: 'a cleared plan shows none',
      runs: [
        assistantRun('one', [
          planCall('call', [READ, FIX]),
          planCall('clear', []),
        ]),
      ],
      expected: null,
    },
  ])('$name', ({ runs, expected }) => {
    const plan = currentPlan(runs);
    if (expected === null) {
      expect(plan).toBeNull();
      return;
    }
    expect(plan).toMatchObject(expected);
    expect(plan.steps.length).toBeGreaterThan(0);
  });
});
