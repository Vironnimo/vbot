// @vitest-environment jsdom
import { describe, expect, it } from 'vitest';
import { ApiClientError } from '../../lib/apiErrors.js';
import { t } from '../../lib/i18n.js';
import { loadHistory } from '../../lib/chatState.js';

import {
  agentPill,
  contextCompactionButton,
  createAgent,
  createChatRpcMock,
  findButtonByText,
  findNewSessionButton,
  flushSync,
  getSessionMock,
  getSessionPermissionsMock,
  handledCommand,
  listedSessions,
  message,
  openSessionList,
  projectChatProps,
  rpcCalls,
  rpcMock,
  runningRun,
  selectedAgentName,
  sendComposerMessage,
  settle,
  setInputValue,
  setupChatViewTestSuite,
  showProjectMock,
  streamResponses,
  testChatStateRefs,
  waitForCondition,
} from './ChatView.support.js';
import { createChatViewParentHarness } from './ChatView.parent.support.svelte.js';
import { reactiveProps } from './reactiveProps.support.svelte.js';
import {
  assistantRun,
  outputItem,
  reasoningItem,
} from './timelineItems.support.js';

const SONNET = 'openrouter/anthropic/claude-sonnet-4';
const MINI = 'openrouter/openai/gpt-4o-mini';
const R1 = 'openrouter/deepseek/deepseek-r1';
// The row names a Model by its catalog name and falls back to its id.
const SONNET_NAME = 'Anthropic: Claude Sonnet 4';

function catalogModel(id, reasoning, name) {
  return {
    id,
    name,
    provider_id: 'openrouter',
    context_window: 200000,
    capabilities: { tools: true, reasoning },
  };
}

const MODELS = [
  catalogModel(
    SONNET,
    { supported: true, levels: ['low', 'medium', 'high'] },
    SONNET_NAME,
  ),
  catalogModel(MINI, { supported: false }),
  catalogModel(R1, {
    supported: true,
    mandatory: true,
    levels: ['high', 'max'],
  }),
];

const PROJECTS = [
  { project_id: 'vbot', display_name: 'vBot' },
  { project_id: 'docs', display_name: 'Docs' },
];

// The Chat RPC mock plus the Model catalog, `files.list`, and Session Agent
// overrides that merge each change like the server does.
function settingsRpcMock(options = {}) {
  const agents = options.agents ?? [createAgent()];
  const base = createChatRpcMock({ ...options, agents });
  let stored = { ...(options.overrides ?? {}) };
  return async (method, params) => {
    if (method === 'agent.update') {
      const agent = agents.find((entry) => entry.id === params.id);
      Object.assign(agent, params);
      return { ...agent };
    }
    if (method === 'chat.stream' && params.content?.startsWith('/model ')) {
      agents[0].model = params.content.slice(7);
    }
    if (method === 'model.list') return { models: options.models ?? MODELS };
    if (method === 'connection.list')
      return { connections: options.connections ?? [] };
    if (method === 'files.list') return { files: ['notes.md'] };
    if (method === 'session.set_agent_overrides') {
      stored = Object.fromEntries(
        Object.entries({ ...stored, ...params.agent_overrides }).filter(
          ([, value]) => value !== null,
        ),
      );
      if (params.remember) {
        const agent = agents.find((entry) => entry.id === params.agent_id);
        if (agent) Object.assign(agent, params.agent_overrides);
      }
      return {
        agent_id: params.agent_id,
        session_id: params.session_id,
        agent_overrides: stored,
        effective: {},
      };
    }
    return base(method, params);
  };
}

const footer = () => document.querySelector('.session-settings');
const picker = (name) =>
  footer()?.querySelector(`button[aria-label="${name}"]`) ?? null;
const pickerText = (name) => picker(name)?.textContent.trim() ?? '';
const readOnlyProject = () =>
  footer()?.querySelector('[role="group"][aria-label="Project"]') ?? null;
const listedOptions = () =>
  Array.from(document.querySelectorAll('[role="option"]'));
const optionLabel = (option) =>
  option.querySelector('[class*="option-label"]').textContent.trim();

async function openPicker(name) {
  await waitForCondition(() => picker(name)?.disabled === false);
  picker(name).click();
  flushSync();
  await waitForCondition(() => listedOptions().length > 0);
}

async function pickerOptions(name) {
  await openPicker(name);
  const labels = listedOptions().map(optionLabel);
  picker(name).click();
  flushSync();
  return labels;
}

async function choose(name, label) {
  await openPicker(name);
  listedOptions()
    .find((option) => optionLabel(option) === label)
    .click();
  flushSync();
  await settle();
}

describe('ChatView Session settings', () => {
  const chat = setupChatViewTestSuite();

  const FAST = 'openai/gpt-6.1-sol';
  const fastModel = {
    ...catalogModel(
      FAST,
      { supported: true, levels: ['low', 'high'] },
      'GPT-6.1 Sol',
    ),
    provider_id: 'openai',
    fast_mode: true,
    wire_profiles: { subscription: { fast_mode: true } },
  };

  it.each([false, true])(
    'uses the chosen access from the first send (Session only: %s)',
    async (sessionOnly) => {
      const agent = createAgent({
        current_session_id: '',
        permission_profile: 'restricted',
      });
      const base = settingsRpcMock({
        agents: [agent],
        streamHandler: () => ({
          ...runningRun('first-run'),
          session_id: 'first-session',
        }),
      });
      const write = Promise.withResolvers();
      getSessionPermissionsMock.mockImplementation(async (params) => ({
        profiles: [
          { name: 'restricted', restricted: true },
          { name: 'full_access', restricted: false },
        ],
        agent_profile: agent.permission_profile,
        session_profile: params.profile ?? null,
        restricted:
          (params.profile ?? agent.permission_profile) === 'restricted',
      }));
      rpcMock.mockImplementation(async (method, params) => {
        if (method === 'agent.update') await write.promise;
        return base(method, params);
      });
      await chat.mountChat({}, { ready: null });
      const full = '[data-access-choice="profile:full_access"]';
      await waitForCondition(() => document.querySelector(full));
      if (sessionOnly)
        document
          .querySelector('.session-permissions-card__scope [role="switch"]')
          .click();
      document.querySelector(full).click();
      flushSync();
      sendComposerMessage('First');
      await settle();
      if (!sessionOnly) expect(rpcCalls('chat.stream')).toEqual([]);
      write.resolve();
      await waitForCondition(() => rpcCalls('chat.stream').length === 1);
      expect(rpcCalls('chat.stream')[0].new_session.permission_profile).toBe(
        'full_access',
      );
      expect(agent.permission_profile).toBe(
        sessionOnly ? 'restricted' : 'full_access',
      );
      expect(rpcCalls('permissions.set_session_rules')).toEqual([]);
      await waitForCondition(() => readOnlyProject() !== null);
      findNewSessionButton().click();
      flushSync();
      await waitForCondition(
        () =>
          document
            .querySelector('[data-session-permissions]')
            ?.getAttribute('data-session-permissions') ===
          (sessionOnly ? 'restricted' : 'full'),
      );
      sendComposerMessage('Next');
      await waitForCondition(() => rpcCalls('chat.stream').length === 2);
      expect(rpcCalls('chat.stream')[1].new_session.permission_profile).toBe(
        sessionOnly ? 'restricted' : 'full_access',
      );
    },
  );

  it('refuses approvals without asking as the draft and then the Session chose', async () => {
    const agent = createAgent({ current_session_id: '' });
    let sessionChoice = null;
    rpcMock.mockImplementation(async (method, params) => {
      if (method === 'permissions.set_session_approvals') {
        sessionChoice = params.refuse_approvals;
        return { session_refuse_approvals: sessionChoice };
      }
      // The server stores the draft's choice on the new Session.
      if (method === 'chat.stream')
        sessionChoice = params.new_session?.refuse_approvals ?? null;
      return settingsRpcMock({
        agents: [agent],
        streamHandler: () => ({
          ...runningRun('first-run'),
          session_id: 'first-session',
        }),
      })(method, params);
    });
    getSessionPermissionsMock.mockImplementation(async (params) => ({
      profiles: [{ name: 'restricted', restricted: true }],
      agent_profile: 'restricted',
      restricted: true,
      refuse_approvals_default: false,
      session_refuse_approvals: params.sessionId ? sessionChoice : null,
    }));
    const toggle = () =>
      document.querySelector(
        '.session-permissions-card__approvals [role="switch"]',
      );
    await chat.mountChat({}, { ready: null });
    await waitForCondition(() => toggle());
    toggle().click();
    flushSync();
    sendComposerMessage('First');
    await waitForCondition(() => rpcCalls('chat.stream').length === 1);
    expect(rpcCalls('chat.stream')[0].new_session.refuse_approvals).toBe(true);

    // The Session's choice of the Settings default is stored as none.
    await waitForCondition(
      () => toggle()?.getAttribute('aria-checked') === 'true',
    );
    toggle().click();
    await waitForCondition(
      () => rpcCalls('permissions.set_session_approvals').length === 1,
    );
    expect(rpcCalls('permissions.set_session_approvals')[0]).toMatchObject({
      session_id: 'first-session',
      refuse_approvals: null,
    });
  });

  it('waits for the new draft access before submitting after an Agent change', async () => {
    const fresh = Promise.withResolvers();
    const agents = [createAgent({ current_session_id: '' })];
    let current = { agent_profile: 'full_access' };
    getSessionPermissionsMock.mockImplementation(() =>
      Promise.resolve(current),
    );
    rpcMock.mockImplementation(
      settingsRpcMock({
        agents,
        streamHandler: () => ({
          ...runningRun('run-first'),
          session_id: 'first',
        }),
      }),
    );
    await chat.mountChat({}, { ready: null });
    await waitForCondition(() =>
      document.querySelector('[data-session-permissions="full"]'),
    );
    sendComposerMessage('First');
    await waitForCondition(() => readOnlyProject() !== null);
    current = fresh.promise;
    findNewSessionButton().click();
    flushSync();
    sendComposerMessage('After the external change');
    await settle();
    expect(rpcCalls('chat.stream')).toHaveLength(1);
    fresh.resolve({ agent_profile: 'restricted', restricted: true });
    await waitForCondition(() => rpcCalls('chat.stream').length === 2);
    expect(rpcCalls('chat.stream')[1].new_session.permission_profile).toBe(
      'restricted',
    );
  });

  it('retries a failed Agent write without applying the Session choice a second time', async () => {
    const base = settingsRpcMock();
    let fail = true;
    getSessionPermissionsMock.mockResolvedValue({
      profiles: [{ name: 'full_access', restricted: false }],
      agent_profile: 'restricted',
    });
    rpcMock.mockImplementation((method, params) => {
      if (method === 'permissions.set_session_rules') return {};
      if (method === 'agent.update' && fail)
        throw new Error('Agent write failed');
      return base(method, params);
    });
    await chat.mountChat({});
    const full = '[data-access-choice="profile:full_access"]';
    await waitForCondition(() => document.querySelector(full));
    document.querySelector(full).click();
    await waitForCondition(() => rpcCalls('agent.update').length === 1);
    expect(rpcCalls('permissions.set_session_rules')).toHaveLength(1);
    fail = false;
    sendComposerMessage('Retry the remaining setting');
    await waitForCondition(() => rpcCalls('chat.stream').length === 1);
    expect(rpcCalls('agent.update')).toHaveLength(2);
    expect(rpcCalls('permissions.set_session_rules')).toHaveLength(1);
  });

  it('starts a new chat in Standard and submits Fast only for the chosen draft', async () => {
    rpcMock.mockImplementation(
      settingsRpcMock({
        agents: [createAgent({ current_session_id: '', model: FAST })],
        models: [...MODELS, fastModel],
        streamHandler: () => ({
          ...runningRun('run-fast'),
          session_id: 'created-fast',
        }),
      }),
    );
    await chat.mountChat({}, { ready: null });
    await waitForCondition(() => picker('Fast mode') !== null);
    expect(picker('Fast mode').getAttribute('aria-pressed')).toBe('false');
    picker('Fast mode').click();
    flushSync();
    expect(picker('Fast mode').getAttribute('aria-pressed')).toBe('true');
    expect(
      picker('Fast mode').classList.contains('session-settings__fast--enabled'),
    ).toBe(true);
    expect(rpcCalls('agent.update')).toEqual([]);
    sendComposerMessage('Hi');
    await waitForCondition(() => rpcCalls('chat.stream').length === 1);
    expect(rpcCalls('chat.stream')[0].new_session.fast_mode).toBe(true);
    findNewSessionButton().click();
    flushSync();
    await waitForCondition(
      () => picker('Fast mode')?.getAttribute('aria-pressed') === 'false',
    );
    expect(rpcCalls('session.set_fast_mode')).toEqual([]);
  });

  it('persists Fast per Session, follows external changes, and clears it for an unsupported Model', async () => {
    let enabled = true;
    let failFastWrite = false;
    let storedModel = FAST;
    getSessionMock.mockImplementation(async () => ({
      session: {
        id: 'session-1',
        fast_mode: enabled,
        agent_overrides: { model: storedModel },
      },
    }));
    const base = settingsRpcMock({
      agents: [createAgent({ model: FAST })],
      models: [...MODELS, fastModel],
    });
    rpcMock.mockImplementation((method, params) => {
      if (method === 'session.set_fast_mode') {
        if (failFastWrite) throw new Error('fast-save-failure');
        enabled = params.enabled;
        return { fast_mode: enabled };
      }
      if (
        method === 'session.set_agent_overrides' &&
        params.agent_overrides.model
      )
        storedModel = params.agent_overrides.model;
      return base(method, params);
    });
    const props = reactiveProps({});
    await chat.mountChat(props);
    await waitForCondition(
      () => picker('Fast mode')?.getAttribute('aria-pressed') === 'true',
    );
    picker('Fast mode').click();
    await waitForCondition(
      () => rpcCalls('session.set_fast_mode').length === 1,
    );
    expect(rpcCalls('session.set_fast_mode')[0]).toEqual({
      agent_id: 'alpha',
      session_id: 'session-1',
      enabled: false,
    });
    expect(rpcCalls('agent.update')).toEqual([]);
    enabled = true;
    props.sessionInvalidations = [
      { id: 1, scope: { agent_id: 'alpha', session_id: 'session-1' } },
    ];
    await waitForCondition(
      () => picker('Fast mode')?.getAttribute('aria-pressed') === 'true',
    );
    failFastWrite = true;
    await choose('Model', SONNET);
    await waitForCondition(() => picker('Fast mode') === null);
    await waitForCondition(() => footer()?.textContent.includes('Save'));
    expect(rpcCalls('session.set_fast_mode')[1].enabled).toBe(false);
    // Another view switches Models while only the Fast write needs a retry.
    storedModel = R1;
    props.sessionInvalidations = [
      { id: 2, scope: { agent_id: 'alpha', session_id: 'session-1' } },
    ];
    await waitForCondition(() => pickerText('Model') === R1);
    failFastWrite = false;
    findButtonByText('Save').click();
    await waitForCondition(() => !enabled);
    expect(rpcCalls('session.set_agent_overrides')).toHaveLength(1);
    expect(storedModel).toBe(R1);
  });

  it('rereads Session settings after a draft and rejects the earlier pending read', async () => {
    let enabled = false;
    let holdNext = false;
    let releaseOldRead;
    getSessionMock.mockImplementation(async () => {
      const session = {
        id: 'session-1',
        fast_mode: enabled,
        agent_overrides: { model: FAST },
      };
      if (holdNext) {
        holdNext = false;
        return await new Promise((resolve) => {
          releaseOldRead = () => resolve({ session });
        });
      }
      return { session };
    });
    rpcMock.mockImplementation(
      settingsRpcMock({
        agents: [createAgent({ model: FAST })],
        models: [...MODELS, fastModel],
      }),
    );
    listedSessions({ id: 'session-1', title: 'Previous conversation' });
    const props = reactiveProps({});
    await chat.mountChat(props);
    await waitForCondition(
      () => picker('Fast mode')?.getAttribute('aria-pressed') === 'false',
    );

    holdNext = true;
    props.sessionInvalidations = [
      { id: 1, scope: { agent_id: 'alpha', session_id: 'session-1' } },
    ];
    await waitForCondition(() => typeof releaseOldRead === 'function');
    findNewSessionButton().click();
    await waitForCondition(
      () => testChatStateRefs[0].agents[0].current_session_id === '',
    );
    enabled = true;
    props.sessionInvalidations = [
      ...props.sessionInvalidations,
      { id: 2, scope: { agent_id: 'alpha', session_id: 'session-1' } },
    ];
    flushSync();
    await openSessionList();
    await waitForCondition(() =>
      Boolean(findButtonByText('Previous conversation')),
    );
    findButtonByText('Previous conversation').click();
    await waitForCondition(
      () => picker('Fast mode')?.getAttribute('aria-pressed') === 'true',
    );
    releaseOldRead();
    await settle();
    expect(picker('Fast mode').getAttribute('aria-pressed')).toBe('true');
  });

  describe('draft', () => {
    // An Identity Agent without a current Session shows its draft.
    const draftAgent = (overrides = {}) =>
      createAgent({
        current_session_id: '',
        root_project_id: 'vbot',
        model: SONNET,
        thinking_effort: 'medium',
        ...overrides,
      });

    it('retries SSH setup and starts a one-off Session without replacing the Agent default Project', async () => {
      const sshDirectory = { host: 'devbox', path: 'C:/shop' };
      const authenticationError =
        'Test SSH authentication failure on server account.';
      const directoryError = 'Test SSH shell could not enter directory.';
      let checks = 0;
      let sends = 0;
      const checkedDirectory = {
        ...sshDirectory,
        path: '/C:/shop',
        platform: 'windows',
      };
      const check = Promise.withResolvers();
      const sessionRpc = settingsRpcMock({
        agents: [draftAgent()],
        streamHandler: () => {
          if (sends++ === 0) {
            throw new ApiClientError('invalid_request', directoryError, {
              details: { data: { reason: 'directory' } },
            });
          }
          return { ...runningRun('run-first'), session_id: 'created-ssh' };
        },
      });
      rpcMock.mockImplementation(async (method, params) => {
        if (method === 'computers.check_ssh_directory') {
          if (checks++ === 0) return check.promise;
          return { ssh_directory: checkedDirectory };
        }
        return sessionRpc(method, params);
      });
      getSessionMock.mockResolvedValue({
        session: {
          id: 'created-ssh',
          ssh_directory: checkedDirectory,
          execution: {
            computer_id: 'ssh_test',
            allowed_computer_ids: ['ssh_test'],
          },
        },
      });
      const props = reactiveProps({
        projects: [
          PROJECTS[0],
          {
            ...PROJECTS[1],
            ssh_directory: { host: 'build', path: '/D:', platform: 'windows' },
          },
        ],
        active: true,
      });
      await chat.mountChat(props, { ready: null });
      await openPicker('Project');
      expect(
        listedOptions().find((option) => optionLabel(option) === 'Docs')
          .textContent,
      ).toContain('build:D:/');
      listedOptions()
        .find((option) => optionLabel(option) === 'Choose SSH directory…')
        .click();
      await settle();
      props.active = false;
      await waitForCondition(
        () => !document.querySelector('[role="dialog"] form'),
      );
      props.active = true;
      await choose('Project', 'Choose SSH directory…');
      const form = document.querySelector('[role="dialog"] form');
      const [host, path] = form.querySelectorAll('input');
      setInputValue(host, sshDirectory.host);
      flushSync();
      setInputValue(path, sshDirectory.path);
      flushSync();
      expect(rpcCalls('computers.check_ssh_directory')).toEqual([]);
      const submit = form.querySelector('button[type="submit"]');
      submit.click();
      flushSync();
      expect(submit.disabled).toBe(true);
      expect(rpcCalls('computers.check_ssh_directory')).toEqual([
        { ssh_directory: sshDirectory },
      ]);
      check.reject(
        new ApiClientError('invalid_request', authenticationError, {
          details: { data: { reason: 'authentication' } },
        }),
      );
      await waitForCondition(
        () =>
          form.querySelector('[role="alert"]')?.textContent ===
          authenticationError,
      );
      expect(submit.textContent.trim()).toBe('Retry');
      expect([host.value, path.value]).toEqual([
        sshDirectory.host,
        sshDirectory.path,
      ]);
      expect(pickerText('Project')).toBe('vBot');
      submit.click();
      await waitForCondition(
        () => !document.querySelector('[role="dialog"] form'),
      );
      expect(pickerText('Project')).toBe('devbox:C:/shop');
      expect(rpcCalls('computers.check_ssh_directory')).toEqual([
        { ssh_directory: sshDirectory },
        { ssh_directory: sshDirectory },
      ]);
      expect(rpcCalls('chat.stream')).toEqual([]);
      sendComposerMessage('Check this folder');
      await waitForCondition(() =>
        [...document.querySelectorAll('[role="alert"]')].some((alert) =>
          alert.textContent.includes(directoryError),
        ),
      );
      expect(document.querySelector('.msg-input').value).toBe(
        'Check this folder',
      );
      expect(pickerText('Project')).toBe('devbox:C:/shop');
      sendComposerMessage('Check this folder');
      await waitForCondition(() =>
        readOnlyProject()?.textContent.includes('devbox:C:/shop'),
      );
      expect(document.querySelector('.session-settings__computer')).toBeNull();
      expect(
        rpcCalls('chat.stream').map((params) => params.new_session),
      ).toEqual(
        Array(2).fill({
          ssh_directory: sshDirectory,
          agent_overrides: { model: SONNET, thinking_effort: 'medium' },
        }),
      );
      expect(rpcCalls('agent.update')).toEqual([]);
      findNewSessionButton().click();
      await waitForCondition(() => pickerText('Project') === 'vBot');
    });

    it('moves to another Agent with its text and Project and that Agent’s Model', async () => {
      const builderScan = {
        team: [
          {
            agent_id: 'builder',
            display_name: 'Builder',
            effective: {
              model: { value: R1, source: 'project' },
              thinking_effort: { value: 'high', source: 'project' },
            },
          },
        ],
        report: { clean: true, findings: [] },
      };
      showProjectMock.mockResolvedValue({
        project: { project_id: 'vbot', default_agent: 'builder' },
        scan: builderScan,
      });
      rpcMock.mockImplementation(
        settingsRpcMock({
          agents: [
            draftAgent(),
            draftAgent({
              id: 'beta',
              name: 'Beta',
              root_project_id: 'docs',
              model: MINI,
              thinking_effort: '',
            }),
          ],
          streamHandler: (params) => ({
            ...runningRun('run-builder'),
            session_id: params.session_id ?? 'created-builder',
          }),
        }),
      );
      const parent = createChatViewParentHarness();
      await chat.mountChat(
        parent.props(['agent', 'project'], {
          projects: [{ ...PROJECTS[0], scan: builderScan }, PROJECTS[1]],
        }),
        { ready: null },
      );
      await waitForCondition(() => pickerText('Project') === 'vBot');
      const input = document.querySelector('.msg-input');
      setInputValue(input, 'Plan the release');
      flushSync();

      expect(await pickerOptions('Agent')).toEqual([
        'Alpha',
        'Beta',
        'Builder',
      ]);
      await choose('Agent', 'Beta');
      await waitForCondition(() => pickerText('Agent') === 'Beta');
      // The draft keeps its Project, not Beta's default one, and takes
      // Beta's Model.
      expect(selectedAgentName()).toBe('Beta');
      expect(pickerText('Project')).toBe('vBot');
      expect(pickerText('Model')).toBe(MINI);
      expect(document.querySelector('.msg-input').value).toBe(
        'Plan the release',
      );

      await choose('Agent', 'Builder');
      await waitForCondition(() => readOnlyProject() !== null);
      expect(document.querySelector('.msg-input').value).toBe(
        'Plan the release',
      );
      await waitForCondition(() => pickerText('Model') === R1);
      sendComposerMessage('Plan the release');

      await waitForCondition(() => rpcCalls('chat.stream').length === 1);
      expect(rpcCalls('chat.stream')[0]).toMatchObject({
        agent_id: 'builder@vbot',
        content: 'Plan the release',
      });
      // A created Session has its Agent; the picker is gone.
      await waitForCondition(() => picker('Agent') === null);
      // Moving the draft changes no Agent's defaults.
      expect(rpcCalls('agent.update')).toEqual([]);
    });

    it('keeps a newer Agent selection when a draft move waits for the Project scan', async () => {
      const scan = {
        team: [{ agent_id: 'builder', display_name: 'Builder' }],
        report: { clean: true, findings: [] },
      };
      const reading = Promise.withResolvers();
      showProjectMock.mockReturnValue(reading.promise);
      rpcMock.mockImplementation(
        settingsRpcMock({
          agents: [draftAgent(), draftAgent({ id: 'beta', name: 'Beta' })],
        }),
      );
      const parent = createChatViewParentHarness();
      await chat.mountChat(
        parent.props(['agent', 'project'], {
          projects: [{ ...PROJECTS[0], scan }, PROJECTS[1]],
        }),
        { ready: null },
      );
      await waitForCondition(() => pickerText('Agent') === 'Alpha');
      setInputValue(document.querySelector('.msg-input'), 'Alpha draft');
      flushSync();
      await choose('Agent', 'Builder');
      expect(showProjectMock).toHaveBeenCalled();

      agentPill('Beta').click();
      flushSync();
      await waitForCondition(() => pickerText('Agent') === 'Beta');
      setInputValue(document.querySelector('.msg-input'), 'Beta draft');
      flushSync();
      reading.resolve({ project: { project_id: 'vbot' }, scan });
      await settle();

      expect(selectedAgentName()).toBe('Beta');
      expect(document.querySelector('.msg-input').value).toBe('Beta draft');
      agentPill('Alpha').click();
      flushSync();
      await waitForCondition(() => pickerText('Agent') === 'Alpha');
      expect(document.querySelector('.msg-input').value).toBe('Alpha draft');
    });

    it.each([
      ['a chosen Project', 'Docs', 'docs', false],
      ['the Workspace', 'Workspace', null, false],
      ['a Project changed during submission', 'Docs', 'docs', true],
      ['the Workspace changed during submission', 'Workspace', null, true],
    ])(
      'creates its Session from the submitted choices for %s',
      async (_case, projectLabel, projectId, editWhilePending) => {
        const listing = Promise.withResolvers();
        const alpha = draftAgent({ permission_profile: 'restricted' });
        getSessionPermissionsMock.mockImplementation(async () => ({
          profiles: [{ name: 'full_access', restricted: false }],
          agent_profile: alpha.permission_profile,
        }));
        const base = settingsRpcMock({
          agents: [alpha, draftAgent({ id: 'beta', name: 'Beta' })],
          streamHandler: ({ content }) => ({
            ...runningRun('run-first'),
            session_id:
              content === 'Next message' ? 'created-next' : 'created-alpha',
          }),
        });
        rpcMock.mockImplementation((method, params) =>
          editWhilePending && method === 'files.list'
            ? listing.promise
            : base(method, params),
        );
        await chat.mountChat({ projects: PROJECTS }, { ready: null });
        await waitForCondition(() => pickerText('Project') === 'vBot');
        await waitForCondition(() => pickerText('Thinking effort') !== '');
        expect(pickerText('Model')).toBe(SONNET_NAME);
        expect(pickerText('Thinking effort')).toBe('medium');

        // The Agent's default may change on the server while this draft
        // still displays (and will send) vBot.
        setInputValue(document.querySelector('.msg-input'), '@notes');
        await waitForCondition(() => rpcCalls('files.list').length > 0);
        expect(rpcCalls('files.list').at(-1).working_project_id).toBe('vbot');
        setInputValue(document.querySelector('.msg-input'), '');
        flushSync();
        rpcMock.mockClear();
        await choose('Project', projectLabel);
        await waitForCondition(() =>
          rpcCalls('chat.commands').some(
            (params) => params.working_project_id === projectId,
          ),
        );
        expect(rpcCalls('chat.commands').at(-1)).toEqual({
          agent_id: 'alpha',
          working_project_id: projectId,
        });
        await choose('Model', R1);
        await choose('Thinking effort', 'max');
        sendComposerMessage('Read @notes.md');

        if (editWhilePending) {
          await waitForCondition(() => rpcCalls('files.list').length > 0);
          expect(rpcCalls('chat.stream')).toEqual([]);
          document
            .querySelector('[data-access-choice="profile:full_access"]')
            .click();
          await choose('Project', 'vBot');
          await choose('Model', SONNET);
          expect(pickerText('Thinking effort')).toBe('high');
          // Leaving and returning while the original lookup is pending must
          // not replace either its settings or the newer draft choices.
          agentPill('Beta').click();
          flushSync();
          agentPill('Alpha').click();
          flushSync();
          expect(pickerText('Project')).toBe('vBot');
          listing.resolve({ files: ['notes.md'] });
        }

        await waitForCondition(() => readOnlyProject() !== null);
        // The file mention is looked up in the chosen Project.
        expect(rpcCalls('files.list')).toContainEqual({
          agent_id: 'alpha',
          working_project_id: projectId,
        });
        expect(
          rpcCalls('files.list').filter(
            (params) => params.working_project_id !== projectId,
          ),
        ).toEqual([]);
        expect(rpcCalls('chat.stream')).toEqual([
          expect.objectContaining({
            agent_id: 'alpha',
            new_session: {
              working_project_id: projectId,
              permission_profile: 'restricted',
              agent_overrides: { model: R1, thinking_effort: 'max' },
            },
          }),
        ]);
        // The created Session keeps its Project and shows its overrides.
        expect(picker('Project')).toBeNull();
        expect(readOnlyProject().textContent.trim()).toBe(projectLabel);
        expect(pickerText('Model')).toBe(R1);
        expect(pickerText('Thinking effort')).toBe('max');
        expect(rpcCalls('session.set_agent_overrides')).toEqual([]);

        findNewSessionButton().click();
        flushSync();
        await waitForCondition(() => picker('Project') !== null);
        expect(pickerText('Project')).toBe(
          editWhilePending ? 'vBot' : projectLabel,
        );
        expect(pickerText('Model')).toBe(editWhilePending ? SONNET_NAME : R1);
        expect(pickerText('Thinking effort')).toBe(
          editWhilePending ? 'high' : 'max',
        );
        expect(rpcCalls('agent.update')).toContainEqual({
          id: 'alpha',
          root_project_id: projectId,
        });
        if (editWhilePending) {
          sendComposerMessage('Next message');
          await waitForCondition(() => rpcCalls('chat.stream').length === 2);
          expect(rpcCalls('chat.stream')[1].new_session).toEqual({
            working_project_id: 'vbot',
            permission_profile: 'full_access',
            agent_overrides: { model: SONNET, thinking_effort: 'max' },
          });
        }
      },
    );

    it.each([
      { argument: R1, pick: false, newerChoice: false },
      { argument: R1, pick: true, newerChoice: false },
      { argument: R1, pick: true, newerChoice: true },
      { argument: 'reset', pick: true, newerChoice: false },
    ])(
      'sends the confirmed draft Model before the roster refresh after /model $argument (picked $pick, edited $newerChoice)',
      async ({ argument, pick, newerChoice }) => {
        const agent = draftAgent();
        const reply = Promise.withResolvers();
        const refresh = Promise.withResolvers();
        let holdRefresh = false;
        const model = argument === 'reset' ? '' : argument;
        const base = settingsRpcMock({
          agents: [agent],
          streamHandler: streamResponses({
            [`/model ${argument}`]: reply.promise,
            'First message': {
              ...runningRun('run-first'),
              session_id: 'created-alpha',
            },
          }),
        });
        rpcMock.mockImplementation(async (method, params) => {
          if (method === 'agent.list' && holdRefresh) await refresh.promise;
          return structuredClone(await base(method, params));
        });
        await chat.mountChat({ projects: PROJECTS }, { ready: null });
        await waitForCondition(() => pickerText('Model') === SONNET_NAME);
        if (pick) {
          await choose('Model', MINI);
          expect(pickerText('Model')).toBe(MINI);
          expect(picker('Thinking effort')).toBeNull();
          expect(rpcCalls('agent.update')).toEqual([
            { id: 'alpha', model: MINI },
          ]);
        }
        sendComposerMessage(`/model ${argument}`);
        await waitForCondition(() => rpcCalls('chat.stream').length === 1);
        if (newerChoice) await choose('Model', SONNET);
        const agentReads = rpcCalls('agent.list').length;
        holdRefresh = true;
        agent.model = model || SONNET;
        reply.resolve(
          handledCommand('Changed', {
            output: 'toast',
            data: { command: 'model', agent_id: 'alpha', model },
          }),
        );
        await waitForCondition(
          () => rpcCalls('agent.list').length > agentReads,
        );
        if (model) {
          await waitForCondition(
            () => pickerText('Model') === (newerChoice ? SONNET_NAME : R1),
          );
          expect(pickerText('Thinking effort')).toBe(
            newerChoice ? 'medium' : 'high',
          );
        }
        sendComposerMessage('First message');
        await waitForCondition(() => rpcCalls('chat.stream').length === 2);
        refresh.resolve();

        expect(rpcCalls('chat.stream')[1]).toEqual({
          agent_id: 'alpha',
          new_session: {
            working_project_id: 'vbot',
            agent_overrides: {
              ...(model ? { model: newerChoice ? SONNET : model } : {}),
              thinking_effort: 'medium',
            },
          },
          content: 'First message',
          input_id: expect.any(String),
        });
      },
    );
  });

  describe('existing Session', () => {
    it('fills an open Model picker when discovery supersedes the first catalog read', async () => {
      const first = Promise.withResolvers();
      const base = settingsRpcMock({
        agents: [createAgent({ model: SONNET })],
      });
      const props = reactiveProps({ modelsRefreshToken: 0 });
      rpcMock.mockImplementation((method, params) =>
        method === 'model.list' && props.modelsRefreshToken === 0
          ? first.promise
          : base(method, params),
      );
      await chat.mountChat(props);
      await openPicker('Model');
      props.modelsRefreshToken++;
      flushSync();
      first.resolve({ models: [{ ...MODELS[0], zdr: true }] });
      await waitForCondition(() =>
        listedOptions().some((row) => optionLabel(row) === MINI),
      );
      expect(pickerText('Model')).toBe(SONNET_NAME);
    });

    it('shows ZDR only in Model tooltips while the selection and catalog confirm it', async () => {
      const details = Promise.withResolvers();
      getSessionMock.mockReturnValue(details.promise);
      const catalog = {
        agents: [createAgent({ model: SONNET })],
        models: [{ ...MODELS[0], zdr: true }, MODELS[1]],
        connections: [
          { id: 'openrouter:key', provider_id: 'openrouter', usable: true },
        ],
      };
      rpcMock.mockImplementation(settingsRpcMock(catalog));
      const props = reactiveProps({ modelsRefreshToken: 0 });
      await chat.mountChat(props);
      await waitForCondition(() => pickerText('Model') === SONNET_NAME);
      const hint = t('models.zdr');
      const tooltip = () =>
        document.querySelector('#app-tooltip[data-floating-open="true"]')
          ?.textContent ?? '';
      document.dispatchEvent(
        new KeyboardEvent('keydown', { key: 'Tab', bubbles: true }),
      );
      picker('Model').focus();
      expect(tooltip()).toContain(SONNET);
      expect(tooltip()).not.toContain(hint);
      details.resolve({
        session: { id: 'session-1', agent_overrides: { model: SONNET } },
      });
      await waitForCondition(() => tooltip().includes(hint));
      expect(footer().textContent).not.toContain(hint);

      const input = document.querySelector('.msg-input');
      setInputValue(input, '/model anthropic');
      const suggestion = () =>
        document.querySelector('.model-autocomplete__option');
      await waitForCondition(suggestion);
      suggestion().focus();
      expect(tooltip()).toContain(hint);
      props.modelsRefreshToken++;
      flushSync();
      expect(tooltip()).not.toContain(hint);
      await settle();
      suggestion().blur();
      suggestion().focus();
      expect(tooltip()).toContain(hint);
      setInputValue(input, '');
      await settle();
      await openPicker('Model');
      const option = listedOptions().find((row) => optionLabel(row) === SONNET);
      expect(option.textContent).not.toContain(hint);
      option.focus();
      expect(tooltip()).toContain(SONNET);
      expect(tooltip()).toContain(hint);
      const reads = rpcCalls('model.list').length;
      catalog.models = [MODELS[1]];
      props.modelsRefreshToken++;
      flushSync();
      expect(tooltip()).not.toContain(hint);
      await waitForCondition(() => rpcCalls('model.list').length > reads);
      await settle();
      expect(option.isConnected).toBe(true);
      picker('Model').click();
      await settle();
      picker('Model').focus();
      expect(tooltip()).toContain(SONNET);
      expect(tooltip()).not.toContain(hint);
    });

    it('refreshes the displayed Compaction Policy after a scoped change without reading History again', async () => {
      rpcMock.mockImplementation(settingsRpcMock());
      let effective = { enabled: true, strategy: 'summary_tail' };
      getSessionMock.mockImplementation(async () => ({
        session: {
          id: 'session-1',
          agent_overrides: {},
          working_project_id: null,
          compaction_policy_effective: structuredClone(effective),
        },
      }));
      const props = reactiveProps({ projects: PROJECTS });
      await chat.mountChat(props);
      const session = () => testChatStateRefs[0].sessions['alpha::session-1'];
      await waitForCondition(
        () => session()?.compactionPolicy?.enabled === true,
      );
      const historyReads = rpcCalls('chat.timeline').length;
      effective = { ...effective, enabled: false };
      props.sessionInvalidations = [
        { id: 1, scope: { agent_id: 'alpha', session_id: 'session-1' } },
      ];
      await waitForCondition(
        () => session()?.compactionPolicy?.enabled === false,
      );
      expect(rpcCalls('chat.timeline')).toHaveLength(historyReads);
    });

    it('places Add file after the lock, and the context ring at the row end with speed and latency in its card, and latency alone without a rate', async () => {
      rpcMock.mockImplementation(settingsRpcMock());
      await chat.mountChat(reactiveProps({ projects: PROJECTS }));
      const session = () => testChatStateRefs[0].sessions['alpha::session-1'];
      await waitForCondition(() => session()?.historyLoaded === true);
      session().contextUsage = { tokens: 51000, context_window: 272000 };
      flushSync();
      await waitForCondition(() => footer()?.querySelector('.context-ring'));
      expect(document.querySelector('.input-wrap .context-ring')).toBeNull();
      expect(
        document.querySelectorAll('button[aria-label="Add file"]'),
      ).toHaveLength(1);
      expect(
        footer().querySelector(
          '.session-settings__start button[aria-label="Add file"]',
        ),
      ).not.toBeNull();
      const speed = () =>
        document.querySelector('.context-card .output-speed span')
          ?.textContent ?? '';
      expect(speed()).toBe('');

      session().outputLatency = { first_token_ms: 400, model: 'provider/new' };
      flushSync();
      expect(speed()).toBe('TTFT 0.4s');

      session().outputSpeed = {
        first_token_ms: 900,
        output_tokens_per_second: 75.9,
        basis: 'streaming',
        estimated: true,
      };
      flushSync();
      expect(speed()).toBe('≈76 tok/s · TTFT 0.9s');
      session().outputSpeed = {
        ...session().outputSpeed,
        provider: { output_tokens_per_second: 94 },
        estimated: false,
      };
      flushSync();
      expect(speed()).toBe('76 tok/s · Provider 94 tok/s · TTFT 0.9s');
    });

    it('shows the Session goal and sends its buttons as /goal commands', async () => {
      rpcMock.mockImplementation(
        settingsRpcMock({
          streamResponse: handledCommand('Goal paused.', { output: 'toast' }),
        }),
      );
      let goal = {
        objective: 'Ship the release',
        status: 'active',
        turns: 3,
        max_turns: 30,
      };
      getSessionMock.mockImplementation(async () => ({
        session: { id: 'session-1', agent_overrides: {}, goal },
      }));
      const props = reactiveProps({ projects: PROJECTS });
      await chat.mountChat(props);
      const bar = () => document.querySelector('.composer-goal');
      await waitForCondition(() => bar() !== null);
      expect(bar().textContent).toContain('Ship the release');
      expect(bar().textContent).toContain('3/30 turns');

      findButtonByText('Pause').click();
      await waitForCondition(() => rpcCalls('chat.stream').length > 0);
      expect(rpcCalls('chat.stream').at(-1).content).toBe('/goal pause');

      // The server publishes the goal change; the bar rereads the Session.
      goal = { ...goal, status: 'paused', pause_reason: 'user' };
      props.sessionInvalidations = [
        { id: 1, scope: { agent_id: 'alpha', session_id: 'session-1' } },
      ];
      await waitForCondition(() => bar()?.textContent.includes('Goal paused'));
      expect(findButtonByText('Resume')).toBeTruthy();
    });

    it('keeps an older Session when another view changes the remembered start values', async () => {
      const agents = [createAgent({ model: SONNET, thinking_effort: 'high' })];
      rpcMock.mockImplementation(settingsRpcMock({ agents }));
      let stored = {};
      getSessionMock.mockImplementation(async () => ({
        session: {
          id: 'session-1',
          working_project_id: null,
          agent_overrides: { ...stored },
        },
      }));
      const props = reactiveProps({
        projects: PROJECTS,
        agentsRefreshToken: 0,
      });
      await chat.mountChat(props);
      await waitForCondition(() => pickerText('Thinking effort') === 'high');
      const reads = getSessionMock.mock.calls.length;
      // The server captures legacy Sessions before changing the Agent defaults.
      stored = { model: SONNET, thinking_effort: 'high' };
      agents[0] = { ...agents[0], model: MINI, thinking_effort: '' };
      props.agentsRefreshToken += 1;
      await waitForCondition(() => getSessionMock.mock.calls.length > reads);
      await waitForCondition(() => pickerText('Thinking effort') === 'high');
      expect(pickerText('Model')).toBe(SONNET_NAME);
      expect(rpcCalls('agent.update')).toEqual([]);
      expect(rpcCalls('session.set_agent_overrides')).toEqual([]);
    });

    it.each([false, true])(
      'serializes newer choices and retains a failed save for retry (%s)',
      async (fail) => {
        const first = Promise.withResolvers();
        let stored = { model: SONNET, thinking_effort: 'low' };
        getSessionMock.mockImplementation(async () => ({
          session: {
            id: 'session-1',
            working_project_id: 'vbot',
            agent_overrides: { ...stored },
          },
        }));
        const base = settingsRpcMock();
        let writes = 0;
        rpcMock.mockImplementation(async (method, params) => {
          if (method !== 'session.set_agent_overrides')
            return base(method, params);
          writes += 1;
          if (writes === 1) await first.promise;
          stored = { ...stored, ...params.agent_overrides };
          return { agent_overrides: { ...stored } };
        });
        await chat.mountChat({ projects: PROJECTS });
        await waitForCondition(() => pickerText('Thinking effort') === 'low');
        await choose('Thinking effort', 'medium');
        await choose('Thinking effort', 'high');
        expect(writes).toBe(1);
        expect(pickerText('Thinking effort')).toBe('high');
        if (fail) first.reject(new Error('save-failure-sentinel'));
        else first.resolve();
        await waitForCondition(() => writes === 2);
        expect(stored.thinking_effort).toBe('high');
        expect(rpcCalls('session.set_agent_overrides').at(-1)).toEqual({
          agent_id: 'alpha',
          session_id: 'session-1',
          agent_overrides: { thinking_effort: 'high' },
          remember: true,
        });
        expect(pickerText('Thinking effort')).toBe('high');
      },
    );

    it('keeps a failed choice until the user retries and waits before sending', async () => {
      const write = Promise.withResolvers();
      const base = settingsRpcMock();
      let fail = true;
      rpcMock.mockImplementation((method, params) => {
        if (method === 'session.set_agent_overrides' && fail)
          return write.promise;
        return base(method, params);
      });
      await chat.mountChat({ projects: PROJECTS });
      await choose('Model', MINI);
      sendComposerMessage('Wait for the setting');
      await settle();
      expect(rpcCalls('chat.stream')).toEqual([]);
      const input = document.querySelector('.msg-input');
      expect(input.value).toBe('');
      setInputValue(input, 'Newer draft');
      write.reject(new Error('save-failure-sentinel'));
      await waitForCondition(() => footer()?.textContent.includes('Save'));
      expect(input.value).toBe('Newer draft');
      expect(
        document.querySelector(
          '[role="alert"] [aria-label="' + t('chat.copyUserMessage') + '"]',
        ),
      ).toBeTruthy();
      expect(pickerText('Model')).toBe(MINI);
      fail = false;
      const retry = Array.from(footer().querySelectorAll('button')).find(
        (button) => button.textContent.trim() === 'Save',
      );
      retry.click();
      await waitForCondition(
        () => rpcCalls('session.set_agent_overrides').length === 2,
      );
      sendComposerMessage('Saved now');
      await waitForCondition(() => rpcCalls('chat.stream').length === 1);
    });

    it.each(['session', 'agent', 'draft'])(
      'keeps a failed save in its own conversation while another %s saves and sends',
      async (destination) => {
        const agents = [
          createAgent(),
          createAgent({ id: 'beta', name: 'Beta' }),
        ];
        const base = settingsRpcMock({
          agents,
          sessionMessages: { 'session-2': [] },
          streamHandler: (params) => ({
            ...runningRun('run-other'),
            session_id: params.session_id || 'created-other',
          }),
        });
        rpcMock.mockImplementation((method, params) => {
          if (
            method === 'session.set_agent_overrides' &&
            params.agent_id === 'alpha' &&
            params.session_id === 'session-1'
          )
            return Promise.reject(new Error('save-failure-sentinel'));
          return base(method, params);
        });
        listedSessions({ id: 'session-2', title: 'Other conversation' });
        await chat.mountChat({
          projects: PROJECTS,
          preserveSessionSelection: true,
        });
        await choose('Model', MINI);
        await waitForCondition(() => footer()?.textContent.includes('Save'));
        expect(rpcCalls('session.set_agent_overrides')).toHaveLength(1);

        if (destination === 'agent') agentPill('Beta').click();
        else if (destination === 'draft') findNewSessionButton().click();
        else {
          await openSessionList();
          await waitForCondition(() =>
            Boolean(findButtonByText('Other conversation')),
          );
          findButtonByText('Other conversation').click();
        }
        flushSync();
        await waitForCondition(
          () => footer() && !footer().textContent.includes('Save'),
        );
        await choose('Model', R1);
        sendComposerMessage('Send from the other conversation');
        await waitForCondition(() => rpcCalls('chat.stream').length === 1);
        expect(
          rpcCalls('session.set_agent_overrides').filter(
            (params) =>
              params.agent_id === 'alpha' && params.session_id === 'session-1',
          ),
        ).toHaveLength(1);
        expect(
          testChatStateRefs[0].sessions['alpha::session-1'].actionError,
        ).toContain('save-failure-sentinel');
      },
    );

    it('retires a failed Model save before the replacement Session sends', async () => {
      const write = Promise.withResolvers();
      const base = settingsRpcMock({
        streamHandler: () => runningRun('replacement-run'),
      });
      rpcMock.mockImplementation((method, params) =>
        method === 'session.set_agent_overrides'
          ? write.promise
          : base(method, params),
      );
      await chat.mountChat();
      const session = testChatStateRefs[0].sessions['alpha::session-1'];
      session.historyGeneration = 'original';
      await choose('Model', R1);
      expect(rpcCalls('session.set_agent_overrides')).toMatchObject([
        { remember: true, expected_generation_id: 'original' },
      ]);
      loadHistory(session, [], { generation: 'replacement', items: [] });
      flushSync();
      write.reject(new Error('old-setting-error'));
      await settle();
      expect(session.actionError).toBe('');
      expect(pickerText('Model')).not.toBe(R1);
      sendComposerMessage('Use the new Session');
      await waitForCondition(() => rpcCalls('chat.stream').length === 1);
      expect(rpcCalls('session.set_agent_overrides')).toHaveLength(1);
      expect(rpcCalls('chat.stream')[0].expected_generation_id).toBe(
        'replacement',
      );
    });

    it.each([
      ['chat.edit', 'ready'],
      ['chat.edit', 'replacement'],
      ['chat.edit', 'queued'],
      ['chat.stream', 'ready'],
      ['chat.stream', 'replacement'],
    ])(
      'checks the Session after saving the selected Model for %s (%s)',
      async (rpc, state) => {
        const write = Promise.withResolvers();
        const base = settingsRpcMock({
          usage: { input_tokens: 1000, output_tokens: 100 },
          sessionMessages: {
            'session-1': [
              { ...message('first', 'Hello', 'user'), editable: true },
            ],
          },
        });
        rpcMock.mockImplementation(async (method, params) => {
          if (method === 'session.set_agent_overrides') await write.promise;
          if (method === rpc) return runningRun('new-model');
          if (method === 'chat.timeline')
            return {
              ...(await base(method, params)),
              history_generation: 'first',
            };
          return base(method, params);
        });
        await chat.mountChat();
        await choose('Model', R1);
        if (rpc === 'chat.edit') {
          document.querySelector('.message-edit').click();
          flushSync();
          setInputValue(
            document.querySelector('.message-edit-form textarea'),
            'Revised',
          );
          flushSync();
          document.querySelector('.message-edit-actions .btn-primary').click();
        } else {
          contextCompactionButton().click();
        }
        await settle();
        expect(rpcCalls(rpc)).toHaveLength(0);
        const session = testChatStateRefs[0].sessions['alpha::session-1'];
        if (state === 'replacement') session.historyGeneration = 'second';
        if (state === 'queued')
          session.queue = [{ id: 'queued', content: 'Next' }];
        write.resolve();
        if (state !== 'ready') {
          await settle();
          expect(rpcCalls(rpc)).toHaveLength(0);
          return;
        }
        await waitForCondition(() => rpcCalls(rpc).length === 1);
        expect(rpcCalls(rpc)[0].content).toBe(
          rpc === 'chat.edit' ? 'Revised' : '/compact',
        );
      },
    );

    it.each([
      ['none', R1, 'high', ['high', 'max']],
      ['medium', R1, 'high', ['low', 'high', 'max']],
      ['xhigh', R1, 'max', ['low', 'high', 'max']],
      ['none', R1 + '::api-key:spare', 'low', ['low', 'high', 'max']],
    ])(
      'shows the routed effort for %s after /model %s without rewriting it',
      async (saved, target, sent, levels) => {
        let model = SONNET;
        const routed = saved !== 'none' || target !== R1;
        const routeModel = {
          ...catalogModel(R1, {
            supported: true,
            levels: ['low', 'high', 'max'],
          }),
          wire_profiles: {
            'api-key': {
              effort_map: { none: 'low', medium: 'high', xhigh: 'max' },
            },
          },
        };
        routeModel.capabilities.effort_map = {
          none: 'high',
          medium: 'high',
          xhigh: 'max',
        };
        getSessionMock.mockImplementation(async () => ({
          session: {
            id: 'session-1',
            agent_overrides: { model, thinking_effort: saved },
          },
        }));
        rpcMock.mockImplementation(
          settingsRpcMock({
            models: routed ? [MODELS[0], routeModel] : MODELS,
            streamHandler: () => {
              model = target;
              return handledCommand('Changed', {
                data: { command: 'model', model },
              });
            },
          }),
        );
        await chat.mountChat();
        await waitForCondition(() => pickerText('Model') === SONNET_NAME);
        sendComposerMessage(`/model ${target}`);
        await waitForCondition(() => pickerText('Model').includes(R1));
        expect(pickerText('Thinking effort')).toBe(sent);
        expect(await pickerOptions('Thinking effort')).toEqual(levels);
        expect(rpcCalls('session.set_agent_overrides')).toHaveLength(0);
      },
    );

    it('keeps the chosen effort and the earlier Runs’ readable Reasoning across Model changes', async () => {
      let stored = { model: SONNET };
      getSessionMock.mockImplementation(async () => ({
        session: {
          id: 'session-1',
          working_project_id: 'vbot',
          agent_overrides: structuredClone(stored),
        },
      }));
      // The Agent's Model pins a Connection, which the label leaves out.
      const base = settingsRpcMock({
        agents: [createAgent({ model: `${R1}::default` })],
        overrides: stored,
        sessionItems: {
          'session-1': [
            assistantRun(
              'readable',
              [
                reasoningItem('Earlier reasoning'),
                outputItem('First answer', { messages: [{ model: R1 }] }),
              ],
              { source: 'history', status: 'completed' },
            ),
            assistantRun(
              'hidden',
              [
                outputItem('Hello', {
                  id: 'second-answer',
                  messages: [{ model: SONNET, thinking_effort: 'low' }],
                }),
              ],
              { source: 'history', status: 'completed' },
            ),
          ],
        },
      });
      rpcMock.mockImplementation(async (method, params) => {
        const result = await base(method, params);
        if (method === 'session.set_agent_overrides') {
          stored = result.agent_overrides;
        }
        return result;
      });
      await chat.mountChat({ projects: PROJECTS });
      await waitForCondition(() => pickerText('Model') === SONNET_NAME);
      expect(readOnlyProject().textContent.trim()).toBe('vBot');
      await waitForCondition(() => picker('Thinking effort') !== null);
      expect(await pickerOptions('Thinking effort')).toEqual([
        'none',
        'low',
        'medium',
        'high',
      ]);

      const readable = document.querySelector('.reasoning-block');
      readable.open = true;
      readable.dispatchEvent(new Event('toggle'));
      flushSync();
      await choose('Thinking effort', 'medium');
      expect(pickerText('Thinking effort')).toBe('medium');
      // The next Model starts at high. Only the displayed level changes.
      await choose('Model', R1);
      await waitForCondition(
        () => rpcCalls('session.set_agent_overrides').length === 2,
      );
      expect(pickerText('Model')).toBe(R1);
      expect(pickerText('Thinking effort')).toBe('high');
      expect(await pickerOptions('Thinking effort')).toEqual(['high', 'max']);
      await choose('Model', MINI);
      expect(pickerText('Model')).toBe(MINI);
      expect(picker('Thinking effort')).toBeNull();
      expect(document.querySelectorAll('.reasoning-block')).toHaveLength(1);
      expect(document.querySelector('.reasoning-body').textContent).toContain(
        'Earlier reasoning',
      );
      await choose('Model', SONNET);
      await waitForCondition(
        () => rpcCalls('session.set_agent_overrides').length === 4,
      );
      expect(pickerText('Thinking effort')).toBe('medium');
      expect(document.querySelectorAll('.reasoning-block')).toHaveLength(1);

      expect(rpcCalls('session.set_agent_overrides')).toEqual(
        [
          { thinking_effort: 'medium' },
          { model: R1 },
          { model: MINI },
          { model: SONNET },
        ].map((agent_overrides) => ({
          agent_id: 'alpha',
          session_id: 'session-1',
          agent_overrides,
          remember: true,
        })),
      );
    });
  });

  // A Project missing from the list is unknown until the list has been read.
  it.each([
    ['the default Project of a draft', { current_session_id: '' }, null],
    [
      'the Project of an existing Session',
      {},
      { id: 'session-1', working_project_id: 'gone' },
    ],
  ])(
    'warns that %s is no longer registered only once the Project list says so',
    async (_case, agent, session) => {
      getSessionMock.mockResolvedValue({ session });
      rpcMock.mockImplementation(
        settingsRpcMock({
          agents: [createAgent({ root_project_id: 'gone', ...agent })],
        }),
      );
      const props = reactiveProps({ projects: [], projectsLoaded: false });
      await chat.mountChat(props, { ready: null });
      const projectField = () =>
        footer()?.querySelector(
          '.session-settings__start .session-settings__field',
        ) ?? null;
      const warned = () =>
        projectField().classList.contains('session-settings__field--warning');

      await waitForCondition(
        () => projectField()?.textContent.trim() === 'gone',
      );
      await settle();
      expect(warned()).toBe(false);
      expect(picker('Project') !== null).toBe(session === null);

      props.projects = PROJECTS;
      props.projectsLoaded = true;
      await waitForCondition(warned);
      expect(projectField().textContent.trim()).toBe('gone');
    },
  );

  it('shows the Project of a Project team Agent read-only', async () => {
    showProjectMock.mockResolvedValue({
      project: { project_id: 'vbot', default_agent: 'builder' },
      scan: {
        team: [
          {
            agent_id: 'builder',
            display_name: 'Builder',
            effective: {
              model: { value: SONNET, source: 'project' },
              thinking_effort: { value: 'low', source: 'project' },
            },
          },
        ],
        report: { clean: true, findings: [] },
      },
    });
    rpcMock.mockImplementation(settingsRpcMock());
    await chat.mountChat(projectChatProps({ projects: PROJECTS }), {
      ready: null,
    });

    await waitForCondition(
      () => readOnlyProject()?.textContent.trim() === 'vBot',
    );
    expect(picker('Project')).toBeNull();
    expect(
      readOnlyProject().closest('.session-settings__field--warning'),
    ).toBeNull();
    await waitForCondition(() => pickerText('Thinking effort') === 'low');
    expect(pickerText('Model')).toBe(SONNET_NAME);
  });
});
