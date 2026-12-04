import { toolPlanSteps } from '$lib/chatToolDetails.js';
import { toolStatus } from './toolFacts.js';

const PLAN_TOOL = 'update_plan';

// The plan pinned above the composer: the steps of the Session's last
// successful `update_plan` call, across Runs, as Chat reads it too. It shows
// while steps are open, and a finished plan only while the Run that finished
// it still runs; a call that cleared the plan hides it. `running` says whether
// the latest Run runs; `current` is the step in progress, else the first
// pending one, else null.
export function currentPlan(timelineItems) {
  const runs = (timelineItems ?? []).filter(
    (item) => item?.type === 'assistant_run',
  );
  const latest = runs.at(-1);
  if (!latest) return null;
  let call = null;
  let owner = null;
  for (let index = runs.length - 1; index >= 0 && !call; index -= 1) {
    call = (runs[index].items ?? []).findLast(
      (child) =>
        child?.type === 'tool_call' &&
        child.name === PLAN_TOOL &&
        toolStatus(child) === 'success',
    );
    owner = runs[index];
  }
  const steps = call ? toolPlanSteps(call) : [];
  const running = latest.status === 'running';
  const open = steps.filter((step) => step.status !== 'completed');
  if (steps.length === 0) return null;
  if (open.length === 0 && !(running && owner === latest)) return null;
  return {
    steps,
    done: steps.length - open.length,
    current:
      open.find((step) => step.status === 'in_progress') ?? open[0] ?? null,
    running,
  };
}
