import { watchPortals } from '../portals.svelte.js';

// ChatPortal watches the Session address from a Svelte effect.
export function watchAsCard(agentId, sessionId) {
  return $effect.root(() => {
    $effect(() => watchPortals(agentId, sessionId));
  });
}
