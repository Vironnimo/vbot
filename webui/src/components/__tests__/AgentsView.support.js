import { expect, vi } from 'vitest';
import { flushSync } from 'svelte';
import { waitForCondition } from './render.support.js';

export const rpcMock = vi.fn();

export function modelListCallCount() {
  return rpcMock.mock.calls.filter((call) => call[0] === 'model.list').length;
}

export function connectionListCallCount() {
  return rpcMock.mock.calls.filter((call) => call[0] === 'connection.list')
    .length;
}

export function modelTriggerLabel() {
  return triggerTextContent(getSearchableTrigger('agent-model'));
}

export function fallbackTriggerLabel() {
  return triggerTextContent(getSearchableTrigger('agent-fallback-model-0'));
}

// The chosen option's label of a SegmentedControl (`role="radiogroup"`).
export function thinkingTriggerLabel() {
  return segmentValueLabel('agent-thinking-effort');
}

export function segmentOptions(id) {
  return [...document.querySelectorAll(`#${id} [role="radio"]`)];
}

export function segmentLabels(id) {
  return segmentOptions(id).map((option) => option.textContent.trim());
}

export function segmentValueLabel(id) {
  return (
    segmentOptions(id)
      .find((option) => option.getAttribute('aria-checked') === 'true')
      ?.textContent.trim() ?? null
  );
}

export function chooseSegment(id, label) {
  const option = segmentOptions(id).find(
    (candidate) => candidate.textContent.trim() === label,
  );
  if (!option) throw new Error(`No segment "${label}" in #${id}`);
  option.click();
  flushSync();
}

export function triggerTextContent(trigger) {
  return (
    trigger
      ?.querySelector(
        '.searchable-dropdown__trigger-label, .dropdown-primitive__trigger-label',
      )
      ?.textContent?.trim() ?? ''
  );
}

export async function openSearchableDropdown(id, rect = defaultTriggerRect()) {
  const trigger = getSearchableTrigger(id);
  stubTriggerRect(trigger, rect);
  trigger.dispatchEvent(new MouseEvent('click', { bubbles: true }));
  flushSync();

  await waitForCondition(
    () => getSearchableRoot(id).dataset.state === 'open',
    100,
  );
  return getSearchableRoot(id);
}

export function openSearchableDropdownSync(id, rect = defaultTriggerRect()) {
  const trigger = getSearchableTrigger(id);
  stubTriggerRect(trigger, rect);
  trigger.dispatchEvent(new MouseEvent('click', { bubbles: true }));
  flushSync();

  expect(getSearchableRoot(id).dataset.state).toBe('open');
  return getSearchableRoot(id);
}

export function setSearchableFilter(id, value) {
  const input = getSearchablePanel(id).querySelector('input');
  expect(input).toBeTruthy();
  input.value = value;
  input.dispatchEvent(new Event('input', { bubbles: true }));
  flushSync();
}

export function selectSearchableOption(id, label) {
  const option = Array.from(
    getSearchablePanel(id).querySelectorAll('.searchable-dropdown__option'),
  ).find((item) => item.textContent.trim() === label);
  expect(option).toBeTruthy();
  option.dispatchEvent(new MouseEvent('click', { bubbles: true }));
  flushSync();
}

export function searchableOptionLabels(id) {
  return Array.from(
    getSearchablePanel(id)?.querySelectorAll('.searchable-dropdown__option') ??
      [],
  ).map((option) => option.textContent.trim());
}

export function getSearchableRoot(id) {
  return getSearchableTrigger(id)?.closest('.searchable-dropdown');
}

export function getSearchableTrigger(id) {
  const trigger = document.body.querySelector(`button#${id}`);
  expect(trigger).toBeTruthy();
  return trigger;
}

export function getSearchablePanel() {
  // The panel is portaled to <body>; only the open dropdown renders one.
  return document.body.querySelector('.searchable-dropdown__panel');
}

export function openSimpleDropdown(id) {
  const trigger = getSimpleTrigger(id);
  trigger.dispatchEvent(new MouseEvent('click', { bubbles: true }));
  flushSync();
  return getSimpleRoot(id);
}

export function selectSimpleOption(id, label) {
  const option = Array.from(
    getSimpleList(id)?.querySelectorAll('.dropdown-option') ?? [],
  ).find((item) => item.textContent.trim() === label);
  expect(option).toBeTruthy();
  option.dispatchEvent(new MouseEvent('click', { bubbles: true }));
  flushSync();
}

export function simpleOptionLabels(id) {
  return Array.from(
    getSimpleList(id)?.querySelectorAll('.dropdown-option') ?? [],
  ).map((option) => option.textContent.trim());
}

export function getSimpleRoot(id) {
  return getSimpleTrigger(id)?.closest('.dropdown-primitive');
}

export function getSimpleTrigger(id) {
  const trigger = document.body.querySelector(`button#${id}`);
  expect(trigger).toBeTruthy();
  return trigger;
}

export function getSimpleList() {
  // The list is portaled to <body>; only the open dropdown renders one.
  return document.body.querySelector('.dropdown-primitive__list');
}

function stubTriggerRect(trigger, rect) {
  trigger.getBoundingClientRect = () => ({
    x: rect.left,
    y: rect.top,
    left: rect.left,
    top: rect.top,
    right: rect.right,
    bottom: rect.bottom,
    width: rect.width,
    height: rect.height,
    toJSON: () => rect,
  });
}

function defaultTriggerRect() {
  return {
    left: 96,
    top: 144,
    right: 416,
    bottom: 176,
    width: 320,
    height: 32,
  };
}

export function setTextInputValue(controlId, value) {
  const input = document.getElementById(controlId);
  expect(input).toBeTruthy();
  input.value = value;
  input.dispatchEvent(new Event('input', { bubbles: true }));
  flushSync();
}

export function getButton(label) {
  const button = Array.from(document.body.querySelectorAll('button')).find(
    (item) => item.textContent.trim() === label,
  );
  expect(button).toBeTruthy();
  return button;
}

export function getDialog(title) {
  const dialog = Array.from(
    document.body.querySelectorAll('[role="dialog"]'),
  ).find((item) => item.textContent.includes(title));
  expect(dialog).toBeTruthy();
  return dialog;
}

export function setTextInputValueWithin(container, index, value) {
  const input = Array.from(
    container.querySelectorAll('input.s-input[type="text"]'),
  )[index];
  expect(input).toBeTruthy();
  input.value = value;
  input.dispatchEvent(new Event('input', { bubbles: true }));
  flushSync();
}

export function getButtonByAriaLabel(label) {
  const button = document.body.querySelector(`button[aria-label="${label}"]`);
  expect(button).toBeTruthy();
  return button;
}

export function temperatureInput() {
  return document.body.querySelector('#agent-temperature');
}

export function getAgentButton(label) {
  const button = Array.from(
    document.body.querySelectorAll('button.agent-item'),
  ).find((item) => item.textContent.includes(label));
  expect(button).toBeTruthy();
  return button;
}

export function submitAgentForm() {
  document.body
    .querySelector('form')
    .dispatchEvent(new Event('submit', { bubbles: true, cancelable: true }));
  flushSync();
}

export function findSetToDefaultButton() {
  return Array.from(
    document.body.querySelectorAll('.agent-detail-pane button'),
  ).find((button) => button.textContent.trim() === 'Set to default');
}

export function getAgentUpdateCalls() {
  return rpcMock.mock.calls.filter((call) => call[0] === 'agent.update');
}

export async function flushAsyncUpdates(iterations = 4) {
  for (let index = 0; index < iterations; index += 1) {
    await Promise.resolve();
    flushSync();
  }
}

export function textInputValue(controlId) {
  return document.getElementById(controlId)?.value;
}

// The server's presets (`permissions.validate`), each the change it makes.
export const PERMISSION_PRESETS = Object.freeze({
  full_access: {
    read: 'anywhere',
    write: 'anywhere',
    commands: 'any',
    web: 'any',
    allow: [],
    deny: [],
  },
  work_dir: {
    read: 'work_area',
    write: 'work_area',
    commands: null,
    web: null,
  },
  work_dir_read_only: {
    read: 'work_area',
    write: 'scratch',
    commands: null,
    web: null,
  },
});

function permissionRulesRestrict(rules) {
  const unrestricted = ['anywhere', 'any', undefined];
  return (
    ['read', 'write', 'commands', 'web'].some(
      (part) => !unrestricted.includes(rules[part]),
    ) ||
    (rules.allow ?? []).length > 0 ||
    (rules.deny ?? []).length > 0
  );
}

export function createAgentsRpcMock(options = {}) {
  const models = options.models ?? [openaiModel(), anthropicModel()];
  const agents = options.agents ?? [baseAgent()];
  const connections = options.connections ?? [
    usableConnection('openai:api-key', 'openai', 'API Key'),
  ];
  let orderRevision = options.orderRevision ?? 1;
  const memoryVersions = { agent: 'initial', user: 'initial' };
  const memoryScopes = structuredClone(
    options.memories ?? { agent: [], user: [] },
  );
  // Every Agent's SOUL.md by id; a write must name the revision it replaces.
  // A test passes its own Map to change a file behind the editor's back.
  const souls = options.souls ?? new Map();
  const soulOf = (id) =>
    souls.get(id) ?? { content: options.soul ?? '# Soul\n', revision: 'r1' };
  const soulResponse = (id) => ({
    ...soulOf(id),
    path: `/data/agents/${id}/workspace/SOUL.md`,
    prompt_limit_bytes: 131072,
  });

  return async (method, params) => {
    if (method === 'agent.soul.get') {
      return soulResponse(params.id);
    }

    if (method === 'agent.soul.set') {
      const current = soulOf(params.id);
      if (params.revision !== current.revision) {
        const conflict = new Error('SOUL.md changed since it was read');
        conflict.code = 'soul_conflict';
        conflict.details = { data: current };
        throw conflict;
      }
      souls.set(params.id, {
        content: params.content,
        revision: `${current.revision}+`,
      });
      return soulResponse(params.id);
    }

    if (method === 'model.list') {
      return { models };
    }

    if (method === 'connection.list') {
      return { connections };
    }

    if (method === 'tool.list') {
      return { tools: options.tools ?? [] };
    }

    if (method === 'skill.inventory') {
      return options.skills ?? skillInventory(agents);
    }

    // Projects carry their cached `scan` (Team) the way `include_scan`
    // lists them.
    if (method === 'project.list') {
      return {
        projects: (options.projects ?? []).map((project) => ({
          scan: { team: [] },
          ...project,
        })),
      };
    }

    if (method === 'agent.list') {
      return { agents, order_revision: orderRevision };
    }

    if (method === 'memory.list') {
      return {
        agent_id: params.agent_id,
        scope_versions: { ...memoryVersions },
        scopes: structuredClone(memoryScopes),
      };
    }

    if (method === 'memory.add') {
      const entries = memoryScopes[params.scope];
      const entry = {
        id: entries.length + 1,
        scope: params.scope,
        content: params.content.trim(),
      };
      entries.push(entry);
      return {
        agent_id: params.agent_id,
        entry,
        scope_versions: { ...memoryVersions },
        scopes: structuredClone(memoryScopes),
      };
    }

    if (method === 'memory.replace') {
      const entries = memoryScopes[params.scope];
      const entry = entries.find((item) => item.id === params.entry_id);
      if (!entry) {
        throw new Error('Memory entry not found');
      }
      entry.content = params.content.trim();
      memoryVersions[params.scope] = 'after-edit';
      return {
        agent_id: params.agent_id,
        entry: structuredClone(entry),
        scope_versions: { ...memoryVersions },
        scopes: structuredClone(memoryScopes),
      };
    }

    if (method === 'memory.remove') {
      const entries = memoryScopes[params.scope];
      const index = entries.findIndex((item) => item.id === params.entry_id);
      if (index < 0) {
        throw new Error('Memory entry not found');
      }
      const [entry] = entries.splice(index, 1);
      entries.forEach((item, entryIndex) => {
        item.id = entryIndex + 1;
      });
      return {
        agent_id: params.agent_id,
        entry,
        scope_versions: { ...memoryVersions },
        scopes: structuredClone(memoryScopes),
      };
    }

    if (method === 'agent.reorder') {
      if (typeof options.agentReorder === 'function') {
        return options.agentReorder(params);
      }
      const agentsById = new Map(agents.map((agent) => [agent.id, agent]));
      agents.splice(
        0,
        agents.length,
        ...params.agent_ids.map((agentId) => agentsById.get(agentId)),
      );
      orderRevision += 1;
      return { agents, order_revision: orderRevision };
    }

    if (method === 'settings.get') {
      // The create modal fetches the global agent defaults for its inherit
      // labels. `settingsDefaults` (or an empty object) stands in for
      // `defaults.agent`.
      return { defaults: { agent: options.settingsDefaults ?? {} } };
    }

    if (method === 'prompt.list') {
      // The disable-custom-prompt confirm fetches scopes to read
      // has_customizations for the current agent.
      return {
        scopes: options.scopes ?? [{ type: 'default', label: 'Default' }],
      };
    }

    if (method === 'agent.create' || method === 'agent.update') {
      if (typeof options.agentUpdate === 'function') {
        return options.agentUpdate(params, method);
      }

      if (params.subagent_allow) {
        const agent = agents.find((entry) => entry.id === params.id);
        return {
          ...agent,
          tools: {
            ...agent.tools,
            subagent: {
              ...agent.tools?.subagent,
              allowed_agents: params.subagent_allow,
            },
          },
        };
      }

      return { ...params, current_session_id: 'session-saved' };
    }

    if (method === 'agent.delete') {
      if (typeof options.agentDelete === 'function') {
        await options.agentDelete(params);
      }
      const index = agents.findIndex((agent) => agent.id === params.id);
      if (index >= 0) agents.splice(index, 1);
      return {
        agent_id: params.id,
        archive_entry_id: `arc_${params.id}`,
        purged: params.permanent === true,
        purge_pending: false,
        purge_reason: null,
      };
    }

    if (method === 'agent.rename') {
      if (typeof options.agentRename === 'function') {
        return options.agentRename(params);
      }
      const source = agents.find((agent) => agent.id === params.id) ?? {};
      return { ...source, id: params.new_id };
    }

    // The Permissions section checks the Agent's rules as it shows them.
    // A new Agent inherits `permissionRulesDefault` (named by its preset).
    if (method === 'permissions.profiles') {
      return {
        profiles: ['full_access', 'restricted'].map((name) => ({
          name,
          builtin: true,
          rules: {},
        })),
      };
    }
    if (method === 'permissions.validate') {
      const own = params.permission_rules ?? null;
      const inherited = params.new_agent
        ? (options.permissionRulesDefault ?? null)
        : null;
      const effective = own ?? inherited;
      const free = effective === null || !permissionRulesRestrict(effective);
      return {
        valid: true,
        permission_rules: own,
        notes: [],
        errors: [],
        preset: free ? 'full_access' : 'custom',
        presets: PERMISSION_PRESETS,
        inherited_preset: inherited
          ? (options.permissionRulesDefaultPreset ?? 'custom')
          : 'full_access',
        inherited,
        effective: free ? null : effective,
        preview: null,
      };
    }

    throw new Error(`Unexpected RPC method: ${method}`);
  };
}

// The Skills manager projection: a loadable global Skill, one whose
// requirements are unmet, and one invalid package; each Agent's grants follow
// its saved allowlist pair.
function skillInventory(agents) {
  const skill = (id, name, extra) => ({
    id,
    name,
    description: '',
    origin: 'global',
    owner_id: null,
    project_id: null,
    shared: false,
    shared_with: [],
    disabled: false,
    status: 'available',
    missing: [],
    optional_missing: [],
    warnings: [],
    ...extra,
  });
  const skills = [
    skill('pkg-sample', 'sample-skill', {
      description: 'A loadable sample skill.',
    }),
    skill('pkg-warning', 'warning-skill', {
      description: 'Needs a token.',
      status: 'unavailable',
      missing: ['env:WARNING_TOKEN'],
    }),
    skill('pkg-broken', 'broken-skill', {
      status: 'invalid',
      warnings: ['missing description'],
    }),
  ];
  return {
    skills,
    agents: agents.map((agent) => {
      const allowed = agent.allowed_skills ?? ['*'];
      const excluded = agent.excluded_skills ?? [];
      const grant = (name) =>
        excluded.includes(name)
          ? 'excluded'
          : allowed.includes('*') || allowed.includes(name)
            ? 'allowed'
            : 'not_selected';
      return {
        id: agent.id,
        name: agent.name,
        root_project_id: agent.root_project_id ?? null,
        allowed_skills: allowed,
        excluded_skills: excluded,
        mode: allowed.includes('*') ? 'all' : 'selected',
        skills: skills
          .filter((entry) => entry.status !== 'invalid')
          .map((entry) => ({
            name: entry.name,
            package_id: entry.id,
            grant: grant(entry.name),
            available: entry.status === 'available',
          })),
      };
    }),
    projects: [],
    stale_shared: [],
    policy_diagnostics: [],
  };
}

export function usableConnection(id, providerId, label) {
  return {
    id,
    provider_id: providerId,
    type: id.endsWith(':subscription') ? 'oauth' : 'api_key',
    label,
    usable: true,
  };
}

export function openaiModel() {
  return {
    id: 'openai/gpt-5.2',
    provider_id: 'openai',
    model_id: 'gpt-5.2',
    name: 'GPT-5.2',
    capabilities: { tools: true },
    context_window: 256000,
    effective_context_window: 256000,
  };
}

export function anthropicModel() {
  return {
    id: 'anthropic/claude-sonnet-4-20250219',
    provider_id: 'anthropic',
    model_id: 'claude-sonnet-4-20250219',
    name: 'Claude Sonnet 4',
    capabilities: { tools: true },
    context_window: 200000,
    effective_context_window: 200000,
  };
}

export function baseAgent() {
  return {
    id: 'alpha',
    name: 'Alpha',
    model: 'openai/gpt-5.2::api-key',
    fallback_models: [],
    workspace: 'C:/agents/alpha',
    current_session_id: 'session-1',
    temperature: '0.1',
    thinking_effort: null,
    // The server always resolves the effort the Agent inherits.
    effective: {
      thinking_effort: {
        value: 'medium',
        source: 'global_default',
        inherited: 'medium',
      },
    },
    memory_prompt_mode: 'agent_user',
    tool_access: { mode: 'all' },
    allowed_skills: ['*'],
    tools: {},
    custom_system_prompt_enabled: false,
    created_at: '2026-05-08T00:00:00+00:00',
    updated_at: '2026-05-08T00:00:00+00:00',
  };
}

export { waitForCondition };

export async function waitForText(text, attempts = 20) {
  await waitForCondition(
    () => document.body.textContent?.includes(text),
    attempts,
  );
}
