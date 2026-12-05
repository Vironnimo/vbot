// The plan pinned above the composer: the Session's stored plan (the
// `session.get` row's `plan`, `{run_id, tool_call_id, steps}`), which
// `update_plan` sets and Chat closes once the Agent stops working on it
// (`tools/update_plan.md`). It shows while the Session works or waits for
// background work; an idle Session shows none. `current` is the step in
// progress, else the first pending one, else null.
export function currentPlan(plan, { working = false, waiting = false } = {}) {
  if (!working && !waiting) return null;
  const steps = (Array.isArray(plan?.steps) ? plan.steps : []).filter(
    (step) => typeof step?.step === 'string' && step.step && step.status,
  );
  if (steps.length === 0) return null;
  const open = steps.filter((step) => step.status !== 'completed');
  return {
    steps,
    done: steps.length - open.length,
    current:
      open.find((step) => step.status === 'in_progress') ?? open[0] ?? null,
    running: working,
  };
}
