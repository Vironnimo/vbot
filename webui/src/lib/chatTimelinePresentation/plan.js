import { toolPlanSteps } from '$lib/chatToolDetails.js';
import { toolStatus } from './toolFacts.js';

const PLAN_TOOL = 'update_plan';

// The plan pinned above the composer: the steps of the latest Run's last
// successful `update_plan` call, while that Run runs, and afterwards only
// while steps stay open. A plan belongs to its Run, so a later Run without
// a plan shows none, and a call that cleared the plan hides it. `current` is
// the step in progress, else the first pending one, else null.
export function currentRunPlan(timelineItems) {
  const run = (timelineItems ?? []).findLast(
    (item) => item?.type === 'assistant_run',
  );
  if (!run) return null;
  const call = (run.items ?? []).findLast(
    (child) =>
      child?.type === 'tool_call' &&
      child.name === PLAN_TOOL &&
      toolStatus(child) === 'success',
  );
  const steps = call ? toolPlanSteps(call) : [];
  const running = run.status === 'running';
  const open = steps.filter((step) => step.status !== 'completed');
  if (steps.length === 0 || (!running && open.length === 0)) return null;
  return {
    steps,
    done: steps.length - open.length,
    current:
      open.find((step) => step.status === 'in_progress') ?? open[0] ?? null,
    running,
  };
}
