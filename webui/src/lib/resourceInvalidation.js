// Generic "resource X changed → reload it" client plumbing.
//
// The server's `resource_changed` event names only a *kind* of shared app state
// that changed, never the new data. This module owns two pure halves so they
// stay unit-testable and framework-free:
//   (a) routing a kind to the refresh-token group(s) it invalidates, and
//   (b) the "apply the visible swap now, or defer it" decision for a form.
// App.svelte holds the reactive refresh-token state; each view holds its own
// reactive editing signals. Neither half touches Svelte.

// Refresh-token groups a surface can watch. A surface reloads when its token
// bumps. The `queue` kind is deliberately NOT a token group: it carries a
// session scope the watcher must match, so App routes it directly rather than
// through a bare counter.
export const RESOURCE_TOKEN_MODELS = 'models';
export const RESOURCE_TOKEN_SETUP = 'setup';
export const RESOURCE_TOKEN_STATISTICS = 'statistics';
export const RESOURCE_TOKEN_AGENTS = 'agents';
export const RESOURCE_TOKEN_MEMORIES = 'memories';
export const RESOURCE_TOKEN_SESSIONS = 'sessions';
export const RESOURCE_TOKEN_CLIENTS = 'clients';
export const RESOURCE_TOKEN_DEVICES = 'devices';
export const RESOURCE_TOKEN_CHANNELS = 'channels';
export const RESOURCE_TOKEN_DEBUG_TRACES = 'debug_traces';
export const RESOURCE_TOKEN_PROJECTS = 'projects';
export const RESOURCE_TOKEN_CRON = 'cron';
export const RESOURCE_TOKEN_CALENDAR = 'calendar';
export const RESOURCE_TOKEN_COMMANDS = 'commands';
export const RESOURCE_TOKEN_TERMINALS = 'terminals';
export const RESOURCE_TOKEN_SKILLS = 'skills';
export const RESOURCE_TOKEN_ARCHIVE = 'archive';
export const RESOURCE_TOKEN_CREDENTIALS = 'credentials';
export const RESOURCE_TOKEN_AGENT_SECRETS = 'agent_secrets';
export const RESOURCE_KIND_DATA_STORE = 'data_store';
export const RESOURCE_KIND_APPLICATION = 'application';
export const RESOURCE_KIND_MODEL_FAVORITES = 'model_favorites';
export const RESOURCE_KIND_NEW_TOOLS = 'new_tools';

// Which token group(s) each resource kind invalidates. Both a model-catalog
// refresh ("models") and a provider/credential change ("providers") alter which
// models are selectable, so both bump the "models" group — a consuming surface
// reloads its model list AND its connection list together. Agent CRUD bumps the
// "agents" group (re-fetch agent.list) and session create/switch bumps the
// "sessions" group (re-fetch a session list). An archive entry that appears,
// changes state or goes bumps the "archive" group (re-fetch archive.list). A
// paired Device that appears, changes or goes, and a pairing that is decided,
// bump the "devices" group (re-fetch devices.list). A saved, replaced or
// removed credential publishes "data_store" (the credential RPCs, service keys,
// Channel tokens, Extension secrets) or only "providers" (Provider keys), so
// both bump the "credentials" group (re-fetch secrets.list). An Agent Secret,
// Secret request or password-manager Source that changes publishes
// "agent_secrets" (re-fetch agent_secrets.list). A Skill that appears, changes
// or goes also bumps the "commands" group, because Chat's `/` and `$`
// suggestions (chat.commands) list Skills beside the commands.
// New kinds add their mapping here.
const KIND_TOKEN_GROUPS = {
  setup: [RESOURCE_TOKEN_SETUP],
  models: [RESOURCE_TOKEN_MODELS],
  statistics: [RESOURCE_TOKEN_STATISTICS],
  providers: [RESOURCE_TOKEN_MODELS, RESOURCE_TOKEN_CREDENTIALS],
  agents: [RESOURCE_TOKEN_AGENTS],
  memories: [RESOURCE_TOKEN_MEMORIES],
  sessions: [RESOURCE_TOKEN_SESSIONS],
  clients: [RESOURCE_TOKEN_CLIENTS],
  devices: [RESOURCE_TOKEN_DEVICES],
  channels: [RESOURCE_TOKEN_CHANNELS],
  debug_traces: [RESOURCE_TOKEN_DEBUG_TRACES],
  projects: [RESOURCE_TOKEN_PROJECTS],
  cron: [RESOURCE_TOKEN_CRON],
  inputs: [RESOURCE_TOKEN_CRON],
  calendar: [RESOURCE_TOKEN_CALENDAR],
  commands: [RESOURCE_TOKEN_COMMANDS],
  terminals: [RESOURCE_TOKEN_TERMINALS],
  skills: [RESOURCE_TOKEN_SKILLS, RESOURCE_TOKEN_COMMANDS],
  archive: [RESOURCE_TOKEN_ARCHIVE],
  data_store: [RESOURCE_TOKEN_CREDENTIALS],
  agent_secrets: [RESOURCE_TOKEN_AGENT_SECRETS],
};

// Return the refresh-token group(s) a resource kind invalidates (empty for an
// unknown or out-of-scope kind, so the caller bumps nothing).
export function tokenKeysForKind(kind) {
  return KIND_TOKEN_GROUPS[kind] ?? [];
}

// Decide whether a freshly-arrived reload may swap a form's or picker's visible
// data now. The surface is "busy" — actively being edited — while a dropdown is
// open, a field holds focus, or a debounced save is still pending. While busy,
// a reload must hold its visible swap so it cannot yank an open selection or
// half-typed input out from under the user. This gates only the *visible* swap
// — callers still fetch fresh data right away and apply the deferred swap once
// the surface goes idle.
export function shouldApplyReloadNow(signals = {}) {
  const {
    dropdownOpen = false,
    focused = false,
    savePending = false,
  } = signals;
  return !(dropdownOpen || focused || savePending);
}
