import { describe, expect, it } from 'vitest';

import {
  AGENT_DESCRIPTION_MAX_LENGTH,
  AGENT_FORM_MODE_EDIT,
  THINKING_EFFORT_OPTIONS,
  agentIdValidationError,
  buildAgentTargetCatalog,
  createAgentFormValues,
  effortOptionsForReasoning,
  effortForReasoning,
  normalizeAgentForm,
  rebaseAgentFormValues,
  reasoningForModelValue,
  subagentAllowedAgents,
  withSubagentAllowedAgents,
} from '../agentForm.js';

describe('createAgentFormValues', () => {
  it('creates default values for a new agent form', () => {
    expect(createAgentFormValues()).toEqual({
      id: '',
      placement: { kind: 'chat' },
      name: '',
      description: '',
      model: '',
      fallback_models: [],
      workspace: '',
      root_project_id: null,
      temperature: '',
      top_p: '',
      thinking_effort: '',
      memory_prompt_mode: 'agent_user',
      project_memory_enabled: true,
      tool_access: null,
      allowed_skills: null,
      excluded_skills: [],
      context_commands: '',
      tools: {},
      compaction_policy: null,
      custom_system_prompt_enabled: false,
      librarian_enabled: true,
      tool_loading: null,
      permission_rules: null,
      permission_profile: null,
    });
  });

  it.each([
    [
      'the raw config, not the baked values',
      {
        config: {
          model: '',
          fallback_models: [],
          temperature: null,
          top_p: null,
          thinking_effort: null,
        },
      },
      {
        model: '',
        fallback_models: [],
        temperature: '',
        top_p: '',
        thinking_effort: '',
      },
    ],
    [
      'the top-level values without a config block',
      {},
      {
        model: 'openai/gpt-5.2',
        fallback_models: ['openai/gpt-5.2-mini'],
        temperature: '0.7',
        top_p: '0.9',
        thinking_effort: 'high',
      },
    ],
  ])('seeds the inheritable fields from %s', (_label, extra, expected) => {
    const values = createAgentFormValues({
      id: 'coder',
      name: 'Coder',
      model: 'openai/gpt-5.2',
      fallback_models: ['openai/gpt-5.2-mini'],
      temperature: 0.7,
      top_p: 0.9,
      thinking_effort: 'high',
      ...extra,
    });

    expect(values).toMatchObject({ ...expected, name: 'Coder' });
  });

  it('maps access and prompt fields without reinterpreting legacy shapes', () => {
    expect(
      createAgentFormValues({
        temperature: 0.2,
        memory_prompt_mode: 'agent',
        tool_access: { mode: 'selected', allowed: ['read', 'write'] },
        allowed_skills: ['debugging'],
        custom_system_prompt_enabled: true,
      }),
    ).toMatchObject({
      temperature: '0.2',
      memory_prompt_mode: 'agent',
      tool_access: { mode: 'selected', allowed: ['read', 'write'] },
      allowed_skills: ['debugging'],
      custom_system_prompt_enabled: true,
    });
    // Memory prompt visibility and a Memory Tool denial stay independent.
    expect(
      createAgentFormValues({
        memory_prompt_mode: 'agent_user',
        tool_access: { mode: 'all', denied: ['memory'] },
      }),
    ).toMatchObject({
      memory_prompt_mode: 'agent_user',
      tool_access: { mode: 'all', denied: ['memory'] },
    });
    expect(
      createAgentFormValues({ allowed_skills: 'debugging\nctx7' })
        .allowed_skills,
    ).toEqual(['*']);
    expect(
      createAgentFormValues({ memory_prompt_mode: 'off' })
        .project_memory_enabled,
    ).toBe(false);
    expect(
      createAgentFormValues({
        memory_prompt_mode: 'off',
        project_memory_enabled: true,
      }),
    ).toMatchObject({
      memory_prompt_mode: 'off',
      project_memory_enabled: true,
    });
  });
});

describe('normalizeAgentForm', () => {
  it('normalizes create payloads with trimmed scalar fields and array-based access lists', () => {
    const result = normalizeAgentForm({
      id: ' coder ',
      name: ' Coder ',
      description: ' Reviews code\n changes ',
      model: ' openai/gpt-4.1 ',
      fallback_models: [' openai/gpt-4.1-mini ', ' '],
      workspace: ' C:/workspace-coder ',
      root_project_id: 'vbot',
      temperature: '0.25',
      top_p: '',
      thinking_effort: ' low ',
      memory_prompt_mode: ' off ',
      tool_access: {
        mode: 'selected',
        allowed: [' read ', '', 'write '],
      },
      allowed_skills: [' debugging ', ''],
      excluded_skills: [' ctx7 ', ''],
      tools: {
        subagent: { allowed_agents: [' worker ', 'builder@vbot'] },
      },
      custom_system_prompt_enabled: true,
      librarian_enabled: false,
    });

    expect(result.isValid).toBe(true);
    // Workspace and Project are edit-only and an unset sampling field stays
    // inherited; create payloads omit them.
    expect(result.payload).toEqual({
      id: 'coder',
      placement: { kind: 'chat' },
      name: 'Coder',
      description: 'Reviews code changes',
      model: 'openai/gpt-4.1',
      fallback_models: ['openai/gpt-4.1-mini'],
      temperature: 0.25,
      thinking_effort: 'low',
      memory_prompt_mode: 'off',
      project_memory_enabled: false,
      tool_access: { mode: 'selected', allowed: ['read', 'write'] },
      allowed_skills: ['debugging'],
      excluded_skills: ['ctx7'],
      tools: {
        subagent: { allowed_agents: ['worker', 'builder@vbot'] },
      },
      compaction_policy: null,
      custom_system_prompt_enabled: true,
      librarian_enabled: false,
    });
  });

  it.each([
    ['', 'required'],
    ['../unsafe', 'invalid_id'],
    ['minimal', ''],
  ])('validates Agent id %j as %j for rename and create', (id, error) => {
    expect(agentIdValidationError(id)).toBe(error);
    const result = normalizeAgentForm({ id, name: '' });
    expect(result.errors).toEqual(error ? { id: error } : {});
    expect(result.isValid).toBe(!error);
    expect(result.payload.id).toBe(id);
    expect(result.payload).not.toHaveProperty('name');
    expect(result.payload).not.toHaveProperty('description');
  });

  it('counts Unicode code points at the server description limit', () => {
    const description = 'x'.repeat(AGENT_DESCRIPTION_MAX_LENGTH - 1) + '𠮷';
    expect(normalizeAgentForm({ id: 'coder', description }).isValid).toBe(true);
    const initialValues = createAgentFormValues({ id: 'coder', description });
    const rename = normalizeAgentForm(
      { ...initialValues, name: 'Renamed' },
      { mode: AGENT_FORM_MODE_EDIT, initialValues },
    );
    expect(rename.isValid).toBe(true);
    expect(rename.payload).toEqual({ id: 'coder', name: 'Renamed' });
    const result = normalizeAgentForm({
      id: 'coder',
      description: description + 'x',
    });
    expect(result.errors).toEqual({ description: 'too_long' });
    expect(result.isValid).toBe(false);
  });

  it.each([
    ['temperature', '0,25', 0.25, {}],
    ['top_p', '1', 1, {}],
    ['top_p', '', null, {}],
    ['temperature', 'warm', null, { temperature: 'invalid_number' }],
    ['temperature', '2.5', null, { temperature: 'out_of_range' }],
    ['top_p', '1.2', null, { top_p: 'out_of_range' }],
  ])('parses %s %j as %j', (field, text, expected, errors) => {
    const result = normalizeAgentForm(
      { id: 'coder', [field]: text, thinking_effort: '' },
      { mode: AGENT_FORM_MODE_EDIT },
    );

    expect(result.errors).toEqual(errors);
    expect(result.payload).toMatchObject({
      [field]: expected,
      thinking_effort: null,
      memory_prompt_mode: 'agent_user',
    });
  });

  it.each([
    ['all Tools with a Memory denial', { mode: 'all', denied: ['memory'] }],
    ['no Tools', { mode: 'none' }],
  ])('round-trips %s explicitly', (_label, toolAccess) => {
    const formValues = createAgentFormValues({ tool_access: toolAccess });
    const result = normalizeAgentForm({
      id: 'coder',
      tool_access: formValues.tool_access,
    });

    expect(formValues.tool_access).toEqual(toolAccess);
    expect(result.payload.tool_access).toEqual(toolAccess);
  });

  it('does not reinterpret the retired allowed_tools field or string Skill lists', () => {
    const result = normalizeAgentForm({
      id: 'coder',
      allowed_tools: 'read\nwrite',
      allowed_skills: 'debugging\nctx7',
    });

    expect(result.isValid).toBe(true);
    expect(result.payload).not.toHaveProperty('tool_access');
    expect(result.payload.allowed_skills).toEqual(['*']);
    expect(result.payload).not.toHaveProperty('allowed_tools');
  });

  it('keeps id create-only and sends empty name and workspace in full edit payloads', () => {
    const result = normalizeAgentForm(
      { id: 'coder', name: '', workspace: '' },
      { mode: AGENT_FORM_MODE_EDIT },
    );

    expect(result.isValid).toBe(true);
    expect(result.errors).toEqual({});
    expect(result.payload).toMatchObject({
      id: 'coder',
      name: '',
      workspace: '',
      root_project_id: null,
      tools: {},
    });
  });

  it('sends only the id and the changed fields when editing against a baseline', () => {
    const initialValues = createAgentFormValues({
      id: 'coder',
      name: 'Coder',
      model: 'openai/gpt-5.2',
      fallback_models: ['openai/gpt-5.2-mini'],
      workspace: 'C:/workspace-coder',
      temperature: 0.2,
      top_p: 0.9,
      thinking_effort: 'high',
      memory_prompt_mode: 'agent_user',
      tool_access: { mode: 'all' },
      allowed_skills: ['*'],
      custom_system_prompt_enabled: false,
    });
    const edit = (change) =>
      normalizeAgentForm(
        { ...initialValues, ...change },
        { mode: AGENT_FORM_MODE_EDIT, initialValues },
      ).payload;
    const change = {
      name: 'Coder Prime',
      description: 'Reviews code changes',
      workspace: 'D:/workspace-coder',
      root_project_id: 'vbot',
      custom_system_prompt_enabled: true,
      memory_prompt_mode: 'agent',
      excluded_skills: ['debugging'],
    };

    expect(edit({})).toEqual({ id: 'coder' });
    expect(edit(change)).toEqual({ id: 'coder', ...change });
    // Context commands are edited one per line and saved as a list.
    expect(
      edit({ context_commands: ' git status \n\ngit log -3\ngit status' }),
    ).toEqual({ id: 'coder', context_commands: ['git status', 'git log -3'] });
    // Sampling text compares as the number it saves; clearing sends null.
    expect(edit({ top_p: '0,90' })).toEqual({ id: 'coder' });
    expect(edit({ top_p: '0.5', temperature: '' })).toEqual({
      id: 'coder',
      top_p: 0.5,
      temperature: null,
    });

    // The targets changed here while a new environment grant arrived.
    const fresh = createAgentFormValues({
      id: 'coder',
      tools: { bash: { allowed_env: ['NEW'] } },
    });
    const draft = rebaseAgentFormValues(
      { ...initialValues, tools: withSubagentAllowedAgents({}, ['worker']) },
      initialValues,
      fresh,
    );
    expect(draft.tools.bash).toEqual(fresh.tools.bash);
    expect(
      normalizeAgentForm(draft, {
        mode: AGENT_FORM_MODE_EDIT,
        initialValues: fresh,
      }).payload,
    ).toEqual({ id: 'coder', subagent_allow: ['worker'] });
  });

  it('omits Tool access and Skills on create so the server seeds them, and sends own edits', () => {
    const createPayload = normalizeAgentForm(
      createAgentFormValues({ id: 'coder' }),
    ).payload;
    expect(createPayload).not.toHaveProperty('tool_access');
    expect(createPayload).not.toHaveProperty('allowed_skills');

    const own = createAgentFormValues({
      id: 'coder',
      tool_access: { mode: 'selected', allowed: ['read'] },
      allowed_skills: ['*'],
    });
    const edit = (initialValues, change) =>
      normalizeAgentForm(
        { ...initialValues, ...change },
        { mode: AGENT_FORM_MODE_EDIT, initialValues },
      ).payload;
    expect(edit(own, {})).toEqual({ id: 'coder' });
    expect(edit(own, { tool_access: { mode: 'all' } })).toEqual({
      id: 'coder',
      tool_access: { mode: 'all' },
    });
    expect(edit(own, { allowed_skills: ['debugging'] })).toEqual({
      id: 'coder',
      allowed_skills: ['debugging'],
    });
  });

  // On-demand Tools: an edit sends the Agent's whole own value and null
  // returns both parts to the shared default. A new Agent sends it only when
  // it is set (the create payload above omits it).
  it.each([
    ['switched on', null, { on_demand: true }, { on_demand: true }],
    [
      'switched off with a list',
      { on_demand: true, always_loaded: ['read'] },
      { on_demand: false, always_loaded: ['read'] },
      { on_demand: false, always_loaded: ['read'] },
    ],
    [
      'switched off',
      { on_demand: true },
      { on_demand: false },
      { on_demand: false },
    ],
    ['back to the default', { on_demand: false }, null, null],
  ])('sends On-demand Tools %s', (_label, saved, edited, sent) => {
    const initialValues = createAgentFormValues({
      id: 'coder',
      tool_loading: saved,
    });
    const { payload } = normalizeAgentForm(
      { ...initialValues, tool_loading: edited },
      { mode: AGENT_FORM_MODE_EDIT, initialValues },
    );

    expect(payload).toEqual(
      sent === undefined
        ? { id: 'coder' }
        : { id: 'coder', tool_loading: sent },
    );
    expect(
      normalizeAgentForm({ id: 'coder', tool_loading: edited }).payload
        .tool_loading,
    ).toEqual(sent ?? undefined);
  });

  // Permission Rules: an edit sends the own rule set, null removes it; a rule
  // without a pattern keeps the form from saving.
  it.each([
    ['set', null, { read: 'work_area' }, { read: 'work_area' }, true],
    ['removed', { write: 'scratch' }, null, null, true],
    ['incomplete', null, { allow: ['Read()'] }, { allow: ['Read()'] }, false],
  ])('sends Permission Rules %s', (_label, saved, edited, sent, valid) => {
    const initialValues = createAgentFormValues({
      id: 'coder',
      config: { permission_rules: saved },
    });
    const result = normalizeAgentForm(
      { ...initialValues, permission_rules: edited },
      { mode: AGENT_FORM_MODE_EDIT, initialValues },
    );

    expect(result.isValid).toBe(valid);
    expect(result.payload).toEqual({ id: 'coder', permission_rules: sent });
  });
});

describe('buildAgentTargetCatalog', () => {
  it('builds canonical Identity and Project Agent target addresses', () => {
    expect(
      buildAgentTargetCatalog({
        identityAgents: [
          { id: 'alpha', name: 'Alpha' },
          { id: 'worker', name: 'Worker' },
        ],
        projectTeams: [
          {
            projectId: 'vbot',
            displayName: 'vBot',
            team: [{ agent_id: 'builder', display_name: 'Builder' }],
          },
        ],
      }),
    ).toEqual([
      {
        name: 'alpha',
        displayName: 'Alpha',
        kind: 'identity',
        placement: { kind: 'chat' },
      },
      {
        name: 'worker',
        displayName: 'Worker',
        kind: 'identity',
        placement: { kind: 'chat' },
      },
      {
        name: 'builder@vbot',
        displayName: 'Builder',
        kind: 'project',
        projectId: 'vbot',
        projectName: 'vBot',
      },
    ]);
  });
});

describe('thinking-effort gating', () => {
  const reasoning = { supported: true, levels: ['high', 'xhigh'] };
  const models = [{ id: 'openai/gpt-5.2', capabilities: { reasoning } }];

  it('reads the reasoning block by canonical model id', () => {
    expect(reasoningForModelValue('openai/gpt-5.2', models)).toEqual(reasoning);
    expect(reasoningForModelValue('openai/gpt-5.2::api-key', models)).toEqual(
      reasoning,
    );
    expect(reasoningForModelValue('', models)).toBeNull();
    expect(reasoningForModelValue('unknown/model', models)).toBeNull();
  });

  it('keeps the full ladder without a published one and narrows to it otherwise', () => {
    expect(effortOptionsForReasoning(null)).toEqual(THINKING_EFFORT_OPTIONS);
    expect(effortOptionsForReasoning({ levels: [] })).toEqual(
      THINKING_EFFORT_OPTIONS,
    );
    expect(effortOptionsForReasoning(reasoning)).toEqual([
      'none',
      'high',
      'xhigh',
    ]);
  });

  it('never offers turning mandatory reasoning off', () => {
    expect(
      effortOptionsForReasoning({ supported: true, mandatory: true }),
    ).toEqual(THINKING_EFFORT_OPTIONS.filter((option) => option !== 'none'));
    expect(
      effortOptionsForReasoning({ ...reasoning, mandatory: true }),
    ).toEqual(['high', 'xhigh']);
  });

  it.each([
    ['medium', { levels: ['high', 'xhigh'] }, 'high'],
    ['medium', { levels: ['high', 'low'] }, 'low'],
    ['max', { levels: ['low', 'high'] }, 'high'],
    ['minimal', { levels: ['none', 'high'] }, 'high'],
    ['high', { levels: ['low', 'high'] }, 'high'],
    ['', { levels: ['low', 'high'] }, ''],
    ['none', { levels: ['low', 'high'] }, 'none'],
    ['none', { mandatory: true, levels: ['high'] }, ''],
    ['high', { supported: false }, ''],
    ['medium', null, 'medium'],
    ['medium', { levels: [] }, 'medium'],
    ['medium', { levels: ['none'] }, ''],
  ])('maps %j onto %j as %j', (effort, capabilities, expected) => {
    expect(effortForReasoning(effort, capabilities)).toBe(expected);
  });
});

it('preserves literal Helper grants beside a wildcard and sends placement only on create', () => {
  const tools = withSubagentAllowedAgents({}, ['*', 'helper']);
  expect(subagentAllowedAgents(tools)).toEqual(['*', 'helper']);
  const values = createAgentFormValues({
    id: 'helper',
    placement: { kind: 'helper' },
    tools,
  });
  expect(normalizeAgentForm(values).payload).toMatchObject({
    placement: { kind: 'helper' },
    tools,
  });
  expect(
    normalizeAgentForm(
      { ...values, placement: { kind: 'chat' } },
      { mode: AGENT_FORM_MODE_EDIT, initialValues: values },
    ).payload,
  ).toEqual({ id: 'helper' });
});
