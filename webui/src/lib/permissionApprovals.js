import { qualifyAgentAddress } from './agentAddress.js';

// Pending requests carry their server-owned Parent chain, nearest first.
// Match full Session addresses: Agent ids and Session ids alone are not unique.
export const approvalSessionKey = (session) =>
  `${qualifyAgentAddress(session.agent_id, session.project_id)}::${session.session_id}`;

export const approvalSessions = (request) => [
  request,
  ...(request.ancestors ?? []),
];

export function sessionApprovalRequests(requests, agentId, sessionId) {
  if (!agentId || !sessionId) return [];
  const key = `${agentId}::${sessionId}`;
  return requests.filter((request) =>
    approvalSessions(request).some(
      (session) => approvalSessionKey(session) === key,
    ),
  );
}

export function approvalRootTarget(request) {
  const root = request.ancestors?.at(-1) ?? request;
  return {
    agentId: qualifyAgentAddress(root.agent_id, root.project_id),
    sessionId: root.session_id,
  };
}

// Bring a request's card in the composer tray into view and focus its first
// answer; Tool rows only point at it.
export function revealApprovalCard(requestId) {
  const card = [...document.querySelectorAll('[data-approval-id]')].find(
    (element) => element.dataset.approvalId === requestId,
  );
  if (!card) return;
  const tray = card.closest('details');
  if (tray) tray.open = true;
  card.scrollIntoView({ block: 'nearest' });
  card.querySelector('button:not(:disabled)')?.focus();
}
