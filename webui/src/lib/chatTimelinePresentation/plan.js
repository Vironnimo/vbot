import { toolPlanSteps } from '$lib/chatToolDetails.js';
import { toolStatus } from './toolFacts.js';

const PLAN_TOOL = 'update_plan';

// The plan pinned above the composer while the Agent works on it: the steps
// of the Session's last successful `update_plan` call, across Runs, as Chat
// reads it too. A running Run shows the plan it set, or the open plan it
// continues when vBot started it (`system`: background results, goal turns);
// a Run started otherwise shows a plan only once it updates it. After the
// Runs end, open steps show only while the Session waits for background work
// (`waiting`); an idle Session shows none, and a cleared plan shows none.
// `currentRun` is the Session's live Run (`runId`, `runKind`). `current` is
// the step in progress, else the first pending one, else null.
export function currentPlan(
  timelineItems,
  { currentRun = null, waiting = false } = {},
) {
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
  const open = steps.filter((step) => step.status !== 'completed');
  const running = latest.status === 'running';
  if (steps.length === 0) return null;
  if (running) {
    const latestId = latest.runId ?? latest.run_id;
    const continues =
      currentRun?.runId === latestId && currentRun?.runKind === 'system';
    if (owner !== latest && !(continues && open.length > 0)) return null;
  } else if (!(waiting && open.length > 0)) {
    return null;
  }
  return {
    steps,
    done: steps.length - open.length,
    current:
      open.find((step) => step.status === 'in_progress') ?? open[0] ?? null,
    running,
  };
}
