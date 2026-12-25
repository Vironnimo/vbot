// The one client-side parse/format seam for the `agent@project` address form.
//
// This mirrors `core/projects/address.py` (the single server-side seam): the
// outside spelling of a project agent is `agent@project`; a bare `agent` (no
// `@`) is an identity agent. Chat, Cron, Statistics, and target pickers
// consume this shared grammar.

// The separator between the agent id and the project id in the outside address
// form. Mirrors `core/projects/address.py` `_ADDRESS_SEPARATOR`.
export const AGENT_ADDRESS_SEPARATOR = '@';

// Build the outside `agent@project` address from a bare agent id and an optional
// project id. A null/empty project id yields the bare agent id (identity
// spelling — unchanged from today); a set project id yields `agent@project`.
// Inverse of `parseAgentAddress`.
export function formatAgentAddress(agentId, projectId) {
  const bareId = typeof agentId === 'string' ? agentId : '';
  const project = typeof projectId === 'string' ? projectId.trim() : '';
  if (!project) {
    return bareId;
  }
  return `${bareId}${AGENT_ADDRESS_SEPARATOR}${project}`;
}

// Return the outside address for an agent reference that may already be
// qualified. A value that already carries `@project` stays unchanged, so it is
// never qualified twice; a bare id is qualified with `projectId` when one is
// set. Current Sub-Agent Tool results carry `agent@project` beside
// `project_id`, while historical results carry the bare id beside it; both
// resolve to the same address. Agent ids never contain `@`.
export function qualifyAgentAddress(agentId, projectId) {
  const value = typeof agentId === 'string' ? agentId.trim() : '';
  if (!value || parseAgentAddress(value).projectId) {
    return value;
  }
  return formatAgentAddress(value, projectId);
}

// Parse an outside `agent@project` address into `{ agentId, projectId }`.
//
// - No `@` → `{ agentId: address, projectId: null }` (identity address,
//   unchanged behavior — a bare `builder` keeps `projectId` null).
// - One `@` with non-empty parts → `{ agentId, projectId }`.
// - Anything else (empty, more than one `@`, or an empty part around the `@`)
//   is treated defensively as an identity address: the raw string is the agent
//   id and the project id is null. This is display/format glue, not the server
//   validator — the server's `parse_agent_address` is the authority that rejects
//   malformed input; the client only needs a safe, lossless split for rendering.
export function parseAgentAddress(address) {
  const raw = typeof address === 'string' ? address : '';
  if (!raw || !raw.includes(AGENT_ADDRESS_SEPARATOR)) {
    return { agentId: raw, projectId: null };
  }

  const parts = raw.split(AGENT_ADDRESS_SEPARATOR);
  if (parts.length !== 2 || parts[0].length === 0 || parts[1].length === 0) {
    return { agentId: raw, projectId: null };
  }

  return { agentId: parts[0], projectId: parts[1] };
}

// A busy Agent cannot be renamed. A Run under the old id in a later
// hello therefore belongs to another Agent that reused the id. Only replay
// supplies that evidence. Earlier Sessions and unsent drafts still move.
export function identityAgentRename(
  fromAgent,
  toAgent,
  replayActiveRuns,
  roster,
) {
  const retained = new Set();
  for (const run of replayActiveRuns ?? []) {
    if (
      run?.agent_id === fromAgent &&
      !run.project_id &&
      run.run_id &&
      run.session_id
    )
      retained.add(run.session_id);
  }
  const moves = (agentId, sessionId) =>
    agentId === fromAgent && !retained.has(sessionId);
  // A roster read can beat the replay. Both rows already name their owners.
  const hasBoth = (agents) =>
    Boolean(replayActiveRuns) &&
    agents.some((agent) => agent.id === fromAgent) &&
    agents.some((agent) => agent.id === toAgent);
  // The server can also identify an idle current Session. Never infer
  // ownership from the local pointer an area preserves during a refresh.
  if (roster && hasBoth(roster)) {
    const current = roster.find(
      (row) => row.id === fromAgent,
    ).current_session_id;
    if (current) retained.add(current);
  }
  function movesSelection(agentId, shown, agents) {
    if (agentId !== fromAgent) return false;
    if (shown?.agentId === agentId) return moves(agentId, shown.sessionId);
    if (roster && hasBoth(roster)) return false;
    const selected = agents.find((agent) => agent.id === agentId);
    return moves(agentId, selected?.current_session_id);
  }
  const prefix = `${fromAgent}::`;
  function key(value) {
    if (typeof value !== 'string' || !value.startsWith(prefix)) return value;
    // Session and draft keys may carry a generation after the Session id.
    const suffix = value.slice(prefix.length);
    return retained.has(suffix.split('::', 1)[0])
      ? value
      : `${toAgent}::${suffix}`;
  }
  const keys = (entries) =>
    Object.fromEntries(
      Object.entries(entries).map(([id, entry]) => [key(id), entry]),
    );
  return {
    fromAgent,
    toAgent,
    moves,
    movesSelection,
    hasBoth,
    key,
    keys,
    get retainedSessions() {
      return [...retained];
    },
  };
}
