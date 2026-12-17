// The live Portals (`portal` Tool) of the Sessions whose Portal cards show.
// A card watches its Session while mounted; the first watcher reads
// `portal.list`, and every card of that Session shares the one read and its
// answer. A `resource_changed(kind:"portals")` for a Session (a Portal opened
// or closed, its app started or stopped answering) reads it again while a
// card watches it and drops the answer otherwise, so the next card reads
// afresh; a replay gap or a server restart does the same for every Session.
//
// The answer holds each Portal's access credential for this browser
// (`token`). It stays in this module's memory, never in storage.
import { untrack } from 'svelte';
import { formatAgentAddress } from './agentAddress.js';
import { closePortal as closePortalRpc, listPortals } from './api.js';
import { isPlainObject } from './values.js';

// Unwatched answers kept so a card scrolled back into view needs no read.
const MAX_UNWATCHED_SESSIONS = 20;

// Session key -> `{ loaded, error, reverseProxy, portals: { [id]: portal } }`.
const sessions = $state({});
// Tracks a Session from the first watch, including a released Session
// whose first read has yet to produce a projection.
// eslint-disable-next-line svelte/prefer-svelte-reactivity -- bookkeeping, never rendered
const tracked = new Map();
// Unwatched Sessions, least recently released first.
// eslint-disable-next-line svelte/prefer-svelte-reactivity -- bookkeeping, never rendered
const released = new Set();

// The Session a Chat timeline's Session key (`<agent address>::<session id>`)
// names, or null for a draft or a store outside a Chat timeline.
export { portalSessionAddress } from './chatTimelinePresentation/portals.js';

const keyOf = (agentId, sessionId) => `${agentId}::${sessionId}`;

function listedPortal(portal) {
  if (!isPlainObject(portal) || typeof portal.id !== 'string' || !portal.id) {
    return null;
  }
  return {
    id: portal.id,
    title: typeof portal.title === 'string' ? portal.title : '',
    path: typeof portal.path === 'string' ? portal.path : '/',
    target_port: portal.target_port,
    listen_port: portal.listen_port,
    listening: portal.listening === true,
    token: typeof portal.token === 'string' ? portal.token : '',
  };
}

function applyAnswer(key, result) {
  const portals = {};
  for (const entry of Array.isArray(result?.portals) ? result.portals : []) {
    const portal = listedPortal(entry);
    if (portal) portals[portal.id] = portal;
  }
  sessions[key] = {
    loaded: true,
    error: '',
    reverseProxy: result?.reverse_proxy === true,
    portals,
  };
}

function applyError(key, error) {
  const held = sessions[key];
  sessions[key] = {
    loaded: held?.loaded === true,
    error: error?.message || String(error),
    reverseProxy: held?.reverseProxy === true,
    portals: held?.portals ?? {},
  };
}

async function read(session) {
  const { agentId, sessionId, key } = session;
  session.pending?.abort();
  const request = new AbortController();
  session.pending = request;
  try {
    const result = await listPortals(agentId, sessionId, {
      signal: request.signal,
    });
    if (session.pending === request) applyAnswer(key, result);
  } catch (error) {
    if (session.pending === request) applyError(key, error);
  } finally {
    if (session.pending === request) session.pending = null;
  }
}

function forget(session) {
  session.pending?.abort();
  session.pending = null;
  tracked.delete(session.key);
  released.delete(session);
  delete sessions[session.key];
}

// Watches one Session's Portals for a mounted card; returns the release.
export function watchPortals(agentId, sessionId) {
  if (!agentId || !sessionId) return () => {};
  const key = keyOf(agentId, sessionId);
  let session = tracked.get(key);
  if (!session) {
    session = { key, agentId, sessionId, watchers: 0, pending: null };
    tracked.set(key, session);
  }
  session.watchers++;
  released.delete(session);
  // A card watches its address in an effect. Updating the projection on
  // failure must not restart that effect and issue the same read again.
  const fresh = untrack(() => {
    const cached = sessions[key];
    return cached?.loaded && !cached.error;
  });
  if (!session.pending && !fresh) void read(session);
  let active = true;
  return () => {
    if (!active) return;
    active = false;
    session.watchers--;
    if (session.watchers) return;
    released.add(session);
    while (released.size > MAX_UNWATCHED_SESSIONS) {
      forget(released.values().next().value);
    }
  };
}

// The Session's Portals as last read (reactive), or null before any answer.
export function sessionPortals(agentId, sessionId) {
  if (!agentId || !sessionId) return null;
  return sessions[keyOf(agentId, sessionId)] ?? null;
}

// Closes a Portal from its card and reads its Session again. Rejects with
// the transport error when the server refused.
export async function closePortal(agentId, sessionId, portalId) {
  await closePortalRpc(portalId);
  const key = keyOf(agentId, sessionId);
  const held = sessions[key];
  if (held?.portals?.[portalId]) {
    const portals = { ...held.portals };
    delete portals[portalId];
    sessions[key] = { ...held, portals };
  }
  invalidate(tracked.get(key));
}

function invalidate(session) {
  if (!session) return;
  if (session.watchers) void read(session);
  else forget(session);
}

// Applies a `resource_changed(kind:"portals")` scope (`{ project_id,
// agent_id, session_id }`); null re-reads every Session, after a replay gap
// or a server restart.
export function invalidatePortals(scope) {
  if (scope == null) {
    for (const session of tracked.values()) invalidate(session);
    return;
  }
  const agentId = typeof scope.agent_id === 'string' ? scope.agent_id : '';
  const sessionId =
    typeof scope.session_id === 'string' ? scope.session_id : '';
  if (!agentId || !sessionId) {
    invalidatePortals(null);
    return;
  }
  const key = keyOf(formatAgentAddress(agentId, scope.project_id), sessionId);
  invalidate(tracked.get(key));
}
