import { runIdOf } from '../chatTimeline.js';

// Presentation only. These rows never become inputs to History, stream
// patches, edit commands, or the Queue's admission and retry decisions.
export function pendingUserRow(
  id,
  content,
  timestamp = new Date().toISOString(),
) {
  return {
    id,
    type: 'message',
    pending: true,
    message: { role: 'user', content, timestamp },
  };
}

export function steering(session, item) {
  return item.steering || session.steeringRequests.includes(item.id);
}

function hasInput(items, runId) {
  return (
    runId &&
    items.some(
      (row) =>
        row.type === 'message' &&
        row.message.role === 'user' &&
        runIdOf(row) === runId,
    )
  );
}

function delivered(run, id) {
  return run?.items?.some(
    (child) => child.type === 'user_message' && child.queueItemId === id,
  );
}

// Release previews as soon as their authoritative rows arrive. A later
// windowed snapshot may no longer contain the corresponding User message.
export function reconcilePreviews(session) {
  const current = session.currentRun;
  if (!current?.pendingMessage && !current?.deliveries?.length) return;
  const items = session.timelineItems;
  const confirmed = hasInput(items, current.runId);
  if (confirmed) delete current.pendingMessage;
  if (current.deliveries?.length) {
    const run = items.findLast(
      (row) => row.type === 'assistant_run' && runIdOf(row) === current.runId,
    );
    current.deliveries = current.deliveries.filter(
      (item) =>
        !(confirmed && run?.queueItemId === item.id) &&
        !delivered(run, item.id),
    );
  }
}

// A Queue read or a socket delivery notice can beat the semantic stream.
// Keep that short gap covered, bound to the Run that took the input.
export function retainDelivery(session, item, event) {
  const run = session.currentRun;
  if (!run || run.status !== 'running' || !steering(session, item)) return;
  if (event && run.runId !== event.run_id) return;
  const deliveries = run.deliveries ?? [];
  if (deliveries.some((entry) => entry.id === item.id)) return;
  run.deliveries = [...deliveries, item];
  reconcilePreviews(session);
}

export function withPendingMessages(items, session, sending) {
  const current = session?.currentRun;
  const running = current?.status === 'running';
  const pending = (running && current.pendingMessage) || sending?.item;
  const steers = [
    ...(running ? (current.deliveries ?? []) : []),
    ...(session?.queue ?? []).filter((item) => steering(session, item)),
  ];
  if (!pending && !steers.length) return items;

  // The live Run can precede the send response. Never insert before the
  // previous turn or use text equality to recognize a repeated message.
  const runId = current?.runId;
  const index =
    runId && runId !== sending?.previousRunId
      ? items.findLastIndex(
          (item) => item.type === 'assistant_run' && runIdOf(item) === runId,
        )
      : -1;
  const run = items[index];
  const confirmed = runId !== sending?.previousRunId && hasInput(items, runId);
  const result = [...items];
  const beforeRun = index < 0 ? result.length : index;
  if (pending && !confirmed) result.splice(beforeRun, 0, pending);
  if (steers.length) {
    const seen = new Set();
    for (const item of steers) {
      if (seen.has(item.id) || delivered(run, item.id)) continue;
      seen.add(item.id);
      const row = pendingUserRow(
        'pending-steer-' + item.id,
        item.content,
        item.created_at,
      );
      if (run?.queueItemId === item.id) {
        // A Steer can instead start the next Run.
        if (!confirmed) result.splice(beforeRun, 0, row);
      } else {
        result.push({ ...row, steering: true });
      }
    }
  }
  return result;
}
