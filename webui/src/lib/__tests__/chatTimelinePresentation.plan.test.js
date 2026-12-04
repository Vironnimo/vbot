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
      name: 'an ended Run hides open steps once the Session is idle',
      runs: [
        assistantRun('one', [planCall('call', [READ, FIX])], {
          status: 'completed',
        }),
      ],
      expected: null,
    },
    {
      name: 'an ended Run keeps open steps while the Session waits for work',
      runs: [
        assistantRun('one', [planCall('call', [READ, FIX])], {
          status: 'completed',
        }),
      ],
      options: { waiting: true },
      expected: { done: 1, current: FIX, running: false },
    },
    {
      name: 'a waiting Session hides a finished plan',
      runs: [
        assistantRun('one', [planCall('call', [READ, done(TEST)])], {
          status: 'completed',
        }),
      ],
      options: { waiting: true },
      expected: null,
    },
    {
      name: 'a Run vBot started continues the open plan',
      runs: [
        assistantRun('one', [planCall('call', [READ, FIX])], {
          status: 'completed',
        }),
        assistantRun('two', []),
      ],
      options: { currentRun: { runId: 'two', runKind: 'system' } },
      expected: { done: 1, current: FIX, running: true },
    },
    {
      name: 'a Run vBot started keeps open steps while the Session waits again',
      runs: [
        assistantRun('one', [planCall('call', [READ, FIX])], {
          status: 'completed',
        }),
        assistantRun('two', [], { status: 'completed' }),
      ],
      options: {
        currentRun: { runId: 'two', runKind: 'system' },
        waiting: true,
      },
      expected: { done: 1, current: FIX, running: false },
    },
    {
      name: 'a waiting Session hides the plan of a Run that ended early',
      runs: [
        assistantRun('one', [planCall('call', [READ, FIX])], {
          status: 'cancelled',
        }),
      ],
      options: { waiting: true },
      expected: null,
    },
    {
      name: 'a Run vBot started after a Run that ended early shows no plan',
      runs: [
        assistantRun('one', [planCall('call', [READ, FIX])], {
          status: 'cancelled',
        }),
        assistantRun('two', []),
      ],
      options: { currentRun: { runId: 'two', runKind: 'system' } },
      expected: null,
    },
    {
      name: 'a Run vBot started after another Run shows no earlier plan',
      runs: [
        assistantRun('one', [planCall('call', [READ, FIX])], {
          status: 'completed',
        }),
        assistantRun('two', [], { status: 'completed' }),
        assistantRun('three', []),
      ],
      options: { currentRun: { runId: 'three', runKind: 'system' } },
      expected: null,
    },
    {
      name: 'a Run started otherwise shows no earlier plan',
      runs: [
        assistantRun('one', [planCall('call', [READ, FIX])], {
          status: 'completed',
        }),
        assistantRun('two', []),
      ],
      options: { currentRun: { runId: 'two', runKind: 'user' } },
      expected: null,
    },
    {
      name: 'a Run started otherwise shows the plan once it updates it',
      runs: [
        assistantRun('one', [planCall('call', [READ, FIX])], {
          status: 'completed',
        }),
        assistantRun('two', [planCall('again', [READ, done(FIX), TEST])]),
      ],
      options: { currentRun: { runId: 'two', runKind: 'user' } },
      expected: { done: 2, current: TEST, running: true },
    },
    {
      name: 'a Run vBot started hides a plan an earlier Run finished',
      runs: [
        assistantRun('one', [planCall('call', [READ, done(FIX)])], {
          status: 'completed',
        }),
        assistantRun('two', []),
      ],
      options: { currentRun: { runId: 'two', runKind: 'system' } },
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
  ])('$name', ({ runs, options, expected }) => {
    const plan = currentPlan(runs, options);
    if (expected === null) {
      expect(plan).toBeNull();
      return;
    }
    expect(plan).toMatchObject(expected);
    expect(plan.steps.length).toBeGreaterThan(0);
  });
});
