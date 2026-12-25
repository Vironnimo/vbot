// @vitest-environment jsdom
import { setImmediate } from 'node:timers/promises';
import { afterEach, expect, vi } from 'vitest';
const { flushSync, mount, tick, unmount } = await import('svelte');

vi.mock(
  'svelte',
  async () => import('../../../node_modules/svelte/src/index-client.js'),
);

const { registerCatalog } = await import('../../lib/i18n.js');
const { default: swarmCatalog } =
  await import('../../../../resources/extensions/swarm/ui/i18n.js');
registerCatalog(swarmCatalog);
const { default: SwarmPage } =
  await import('../../../../resources/extensions/swarm/ui/SwarmPage.svelte');

let mounted;

const delivery = {
  main: { mode: 'all', wake_idle: true },
  discussion: { mode: 'all', wake_idle: true },
  ping: { mode: 'all', wake_idle: true },
  coalesce_ms: 250,
  batch_messages: 20,
  batch_chars: 24000,
};

const profile = {
  id: 'prf-a',
  revision: 1,
  schema_version: 1,
  name: 'Research',
  slug: 'research',
  participants: [{ model: 'demo/model', count: 2 }],
  working_directory: { kind: 'directory', path: 'C:/work' },
  tool_access: { mode: 'selected', allowed: [] },
  tools: {},
  allowed_skills: ['*'],
  instructions: '',
  prompt_blocks: ['core:tools', 'core:skills'],
  reminders: { delivery: true, resume: true },
  delivery,
};

const swarm = {
  id: 'swr-a',
  state: 'running',
  prompt: 'Investigate',
  profile_snapshot: { name: 'Research' },
  goal_post_id: 'pst-goal',
  effective_configuration: { cwd: 'C:/work' },
  main_discussion_id: 'dsc-main',
  settings_revision: 3,
  delivery,
  discussions: [
    { id: 'dsc-main', title: 'Main discussion' },
    { id: 'dsc-findings', title: 'Findings' },
  ],
  participants: [
    {
      id: 'prt-a',
      display_name: 'Alpha',
      discussion_ids: ['dsc-main'],
      model: 'demo/model',
      state: 'running',
    },
    {
      id: 'prt-b',
      display_name: 'Beta',
      discussion_ids: ['dsc-main', 'dsc-findings'],
      model: 'demo/fallback',
      state: 'idle',
    },
  ],
};

// The server's folders the page's path fields list, by listed path.
const serverFolders = { 'C:/': ['project', 'work'], 'D:/': ['run-only'] };

function button(text) {
  return [...document.querySelectorAll('button')].find((item) =>
    (item.getAttribute('aria-label') || item.textContent).includes(text),
  );
}

// A button of the shown Run's header by its text or accessible name.
function headButton(text) {
  return [...document.querySelectorAll('.swarm-head button')].find((item) =>
    (item.getAttribute('aria-label') || item.textContent).includes(text),
  );
}

// The text of the page's first notice with `role`, '' without one: 'alert'
// shows a failed user action, 'status' a failed refresh with its Retry (or
// the loading notice).
function notice(role) {
  return (
    document.querySelector(`.swarm-notices [role="${role}"]`)?.textContent ?? ''
  );
}

// The saved-profile editor's Save action, shown only while its draft is
// unsaved (null otherwise).
function saveButton() {
  return document.querySelector('.swarm-profile-editor .save-status button');
}

// The saved-profile editor's save state text: '', Saving… or Saved.
function saveStateText() {
  return document
    .querySelector('.swarm-profile-editor .save-status [role="status"]')
    .textContent.trim();
}

// `detail` replaces the Swarm fixture for every Swarm read of this bridge.
function createBridge(initialProfile = profile, detail = swarm) {
  let storedProfile = structuredClone(initialProfile);
  let autosaveParticipant;
  const invalidationListeners = new Set();
  const models = [
    {
      id: 'demo/model',
      name: 'Demo',
      context_window: 128000,
      capabilities: {
        tools: true,
        reasoning: {
          supported: true,
          control: 'levels',
          levels: ['low', 'high'],
        },
      },
    },
    {
      id: 'demo/plain',
      name: 'Plain',
      context_window: 128000,
      capabilities: { tools: true, reasoning: { supported: false } },
    },
  ];
  const operation = vi.fn((name, args) => {
    if (name === 'profiles.save') {
      storedProfile = {
        ...structuredClone(args.profile),
        id: args.profile.id ?? 'prf-new',
        revision: (args.expected_revision ?? 0) + 1,
        slug: args.profile.slug ?? 'generated-shortcut',
      };
      return Promise.resolve({ profile: structuredClone(storedProfile) });
    }
    if (name === 'catalog')
      return Promise.resolve({
        catalog: {
          prompt_defaults: {
            instructions: 'test-owned editable default',
            prompt_blocks: ['core:tools', 'core:skills'],
            reminders: {
              delivery: true,
              wake: true,
              resume: true,
            },
          },
          prompt_blocks: [
            { id: 'core:runtime', text: 'test-owned runtime block' },
            { id: 'core:tools', text: 'test-owned tool style' },
            { id: 'core:skills', text: 'test-owned skills' },
            { id: 'core:working_project' },
            { id: 'extension:new', text: 'test-owned new extension' },
          ],
          reminder_texts: {
            delivery: 'test-owned delivery guidance',
            wake: 'test-owned wake guidance',
            resume: 'test-owned resume guidance',
          },
          tools: [{ name: 'read' }, { name: 'write' }, { name: 'browser' }],
          agent_defaults: {
            tool_access: { mode: 'selected', allowed: ['read'] },
            allowed_skills: ['*'],
            thinking_effort: 'medium',
          },
          projects: [{ id: 'project-a', name: 'Project A', cwd: 'C:/project' }],
        },
      });
    if (name === 'profiles.list')
      return Promise.resolve({
        entries: [structuredClone(storedProfile)],
        has_more: false,
      });
    if (name === 'swarms.list')
      return Promise.resolve({
        entries: [{ ...detail, participant_count: detail.participants.length }],
        has_more: false,
      });
    if (name === 'swarms.get') {
      const snapshot = structuredClone(detail);
      if (args.include_snapshot === false) {
        delete snapshot.prompt;
        delete snapshot.profile_snapshot;
        delete snapshot.effective_configuration;
      }
      return Promise.resolve({ swarm: snapshot });
    }
    if (name === 'board.list')
      return Promise.resolve({ entries: structuredClone(detail.discussions) });
    if (name === 'board.read')
      return Promise.resolve({ entries: [], has_more: false });
    if (name === 'swarms.events')
      return Promise.resolve({ entries: [], has_more: false });
    if (name === 'swarms.usage') {
      const report = (participantId) => ({
        participant_id: participantId ?? null,
        participant_count: 2,
        activity: {
          totals: {
            input_tokens: 40,
            estimated_input_tokens: 10,
            output_tokens: 25,
            estimated_output_tokens: 5,
          },
          models: [
            {
              model: participantId === 'prt-b' ? 'demo/fallback' : 'demo/model',
              runs: 1,
              input_tokens: 40,
              estimated_input_tokens: 10,
              output_tokens: 25,
              estimated_output_tokens: 5,
            },
          ],
          tool_calls: participantId === 'prt-b' ? 0 : 4,
        },
      });
      return Promise.resolve({
        usage: {
          ...report(args.participant_id),
          participants: detail.participants.map((participant) =>
            report(participant.id),
          ),
        },
      });
    }
    return Promise.resolve({ profile: structuredClone(profile) });
  });
  const contexts = new Set();
  // The context the host shows. Like the host, the bridge sends a changed
  // route back to the page, here at once.
  let shown = { route: '' };
  const showContext = (next) => {
    shown = { ...shown, ...next };
    for (const listener of contexts) listener(shown);
  };
  const moveTo = (route) => {
    if (route !== shown.route) showContext({ route });
    return Promise.resolve({});
  };
  const layers = [];
  return {
    operation,
    models,
    bridge: {
      operation,
      services: {
        query: vi.fn(async (name) => {
          if (name === 'model.list') return { models: structuredClone(models) };
          throw new Error(name);
        }),
      },
      readModelFavorites: vi.fn().mockResolvedValue({ models: [] }),
      setModelFavorite: vi.fn().mockResolvedValue({ models: [] }),
      registerAutosave: vi.fn((participant) => {
        autosaveParticipant = participant;
        return () => (autosaveParticipant = null);
      }),
      notifyAutosave: vi.fn(),
      toast: vi.fn(),
      get autosave() {
        return autosaveParticipant;
      },
      // `change` is the Extension's `{resource, ids, revision}`, if any.
      invalidate(change = null, reason = null) {
        for (const listener of invalidationListeners)
          listener({ reason, change });
      },
      openLink: (url) => operation('link.open', { url }),
      openMedia: (url) => operation('media.open', { url }),
      pushRoute: vi.fn(moveTo),
      replaceRoute: vi.fn(moveTo),
      // The route the host shows, which Back/Forward change with `goTo`.
      get route() {
        return shown.route;
      },
      goTo: (route) => showContext({ route }),
      registerLayer(layer) {
        layers.push(layer);
        return () => {
          if (layers.includes(layer)) layers.splice(layers.indexOf(layer), 1);
        };
      },
      // Back or Forward in the app, which close the page's topmost dialog.
      back: () => layers.at(-1)?.close(),
      mountSession: vi.fn(() =>
        Object.assign(vi.fn(), { setReferences: vi.fn() }),
      ),
      listDirectory: vi.fn(({ path }) =>
        Promise.resolve({
          path,
          parent: null,
          entries: (serverFolders[path] ?? []).map((name) => ({
            name,
            kind: 'directory',
            link: false,
            hidden: false,
          })),
          truncated: false,
          separator: '/',
        }),
      ),
      onContext(callback) {
        contexts.add(callback);
        return () => contexts.delete(callback);
      },
      onInvalidation(callback) {
        invalidationListeners.add(callback);
        return () => invalidationListeners.delete(callback);
      },
      dispose: vi.fn(),
      updateContext: showContext,
      // Initializes a freshly mounted page at its start.
      show() {
        showContext({ route: '' });
      },
    },
  };
}

// Replaces the named bridge operations; `fallback()` returns the fixture reply.
function overrideOperations(operation, handlers) {
  const original = operation.getMockImplementation();
  operation.mockImplementation((name, args) => {
    if (!Object.hasOwn(handlers, name)) return original(name, args);
    try {
      return Promise.resolve(handlers[name](args, () => original(name, args)));
    } catch (error) {
      return Promise.reject(error);
    }
  });
}

function callsTo(operation, name) {
  return operation.mock.calls.filter(([called]) => called === name);
}

async function settle() {
  // The bridge returns resolved promises, including for follow-up reads.
  await setImmediate();
  await tick();
}

async function openTab(trigger) {
  trigger.click();
  // Let the host accept the route before waiting for the tab's lazy module.
  await settle();
  await vi.dynamicImportSettled();
  await settle();
}

function fill(id, value) {
  const input = document.getElementById(id);
  input.value = value;
  input.dispatchEvent(new Event('input', { bubbles: true }));
}

// Types `text` into the focused path field `id` and accepts the folder
// `name` it suggests from the bridge's listing.
async function pickFolder(id, text, name) {
  document.getElementById(id).focus();
  fill(id, text);
  let option;
  await vi.waitFor(() => {
    option = [...document.querySelectorAll('[role="option"]')].find(
      (el) => el.textContent.trim() === `${name}/`,
    );
    expect(option).toBeDefined();
  });
  option.click();
  await tick();
}

async function choose(id, text) {
  document.getElementById(id).click();
  await tick();
  const option = [...document.querySelectorAll('[role="option"]')].find((el) =>
    el.textContent.trim().startsWith(text),
  );
  expect(option).toBeDefined();
  option.click();
  await tick();
}

async function render(bridge) {
  mounted = mount(SwarmPage, {
    target: document.body,
    props: { bridgeClient: bridge },
  });
  flushSync();
  bridge.show();
  await settle();
}

// Opens the fixture Swarm, whose goal "Investigate" names it in the Run list.
async function openSwarm(bridge) {
  await render(bridge);
  button('Investigate').click();
  await settle();
  expect(document.querySelector('.swarm-head')).not.toBeNull();
}

afterEach(async () => {
  if (mounted) mounted = await unmount(mounted);
  document.body.innerHTML = '';
  vi.unstubAllGlobals();
  vi.useRealTimers();
});

const fixtureState = {
  get mounted() {
    return mounted;
  },
  set mounted(value) {
    mounted = value;
  },
};

export {
  SwarmPage,
  profile,
  swarm,
  button,
  headButton,
  notice,
  saveButton,
  saveStateText,
  createBridge,
  overrideOperations,
  callsTo,
  settle,
  openTab,
  fill,
  pickFolder,
  choose,
  render,
  openSwarm,
  fixtureState,
};

export { flushSync, tick, unmount, mount };
