// @vitest-environment jsdom

import { afterEach, beforeEach, expect, vi } from 'vitest';
import {
  flushSync as svelteFlushSync,
  mount,
  tick as svelteTick,
  unmount,
} from 'svelte';

import { init, t } from '../../lib/i18n.js';
import {
  HOVER_CARD_SHOW_DELAY_MS,
  TOOLTIP_SHOW_DELAY_MS,
} from '../../lib/tooltip.js';
import { rpcBackedApiMock } from './apiMock.support.js';
import { messageItem } from './timelineItems.support.js';

export const rpcMock = vi.fn();
export const subscribeServerEventsMock = vi.fn(() => ({ close: vi.fn() }));
export const uploadAttachmentMock = vi.fn();
export const subscribeRunEventsMock = vi.fn(() => ({
  close: vi.fn(),
  source: null,
}));
export const listSessionsMock = vi.fn(async () => ({ sessions: [] }));
export const listSessionActivityMock = vi.fn(async () => ({ agents: [] }));
export const getSessionPermissionsMock = vi.fn();
export const getSessionMock = vi.fn(async () => ({ session: null }));
export const listQueueMock = vi.fn(async () => ({ items: [] }));
export const removeFromQueueMock = vi.fn(async () => ({ ok: true }));
export const cancelRunMock = vi.fn(async () => ({ ok: true }));
export const showProjectMock = vi.fn(async () => ({ project: {}, scan: {} }));
export const applyConnectionSnapshotMock = vi.fn();
export const closeSubscriptionForMock = vi.fn();
const updateQueueItemMock = vi.fn(async () => ({ ok: true }));
const cancelToolCallMock = vi.fn(async () => ({ ok: true }));
// Per-mount references to the real chatState and runStream created inside
// ChatView, in mount order. Tests read live Session state through them and
// push accessor events into the run stream.
export const testChatStateRefs = [];
export const testRunStreamRefs = [];

vi.mock('svelte', async () => {
  return import('../../../node_modules/svelte/src/index-client.js');
});

vi.mock('$lib/api.js', () =>
  rpcBackedApiMock(rpcMock, {
    RUN_EVENT_ASSISTANT_OUTPUT_DELTA: 'assistant_output_delta',
    RUN_EVENT_REASONING_DELTA: 'reasoning_delta',
    RUN_EVENT_PROVIDER_HEARTBEAT: 'provider_heartbeat',
    RUN_EVENT_PROVIDER_REQUEST_STATUS: 'provider_request_status',
    RUN_EVENT_CHANGE_STATS: 'run_change_stats',
    RUN_EVENT_STREAM_ATTEMPT_RESTARTED: 'stream_attempt_restarted',
    RUN_EVENT_TOOL_CALL_DELTA: 'tool_call_delta',
    RUN_EVENT_TOOL_CALL_OUTPUT: 'tool_call_output',
    subscribeRunEvents: (...args) => subscribeRunEventsMock(...args),
    subscribeServerEvents: (...args) => subscribeServerEventsMock(...args),
    uploadAttachment: (...args) => uploadAttachmentMock(...args),
    prepareExtensionPageSession: (name, page, target, draftKey, requestId) =>
      rpcMock('extensions.page_session_draft', {
        name,
        page,
        target,
        draft_key: draftKey,
        request_id: requestId,
      }),
    resolveExtensionPageSession: (
      name,
      page,
      group,
      participant,
      options = {},
    ) =>
      rpcMock('extensions.page_session', {
        name,
        page,
        group_id: group,
        participant_id: participant,
        interaction: options.interaction,
        generation_id: options.generationId,
      }),
    listSessions: (...args) => listSessionsMock(...args),
    listSessionActivity: (...args) => listSessionActivityMock(...args),
    getSessionPermissions: (...args) => getSessionPermissionsMock(...args),
    setSessionPermissions: ({ agentId, sessionId, profile }) =>
      rpcMock('permissions.set_session_rules', {
        agent_id: agentId,
        session_id: sessionId,
        profile,
      }),
    setSessionApprovals: ({ agentId, sessionId, refuseApprovals }) =>
      rpcMock('permissions.set_session_approvals', {
        agent_id: agentId,
        session_id: sessionId,
        refuse_approvals: refuseApprovals,
      }),
    getSession: (...args) => getSessionMock(...args),
    editChatMessage: (params) => rpcMock('chat.edit', params),
    markSessionRead: (agentId, sessionId, through) =>
      rpcMock('session.mark_read', {
        agent_id: agentId,
        session_id: sessionId,
        through,
      }),
    listQueue: (...args) => listQueueMock(...args),
    removeFromQueue: (...args) => removeFromQueueMock(...args),
    updateQueueItem: (...args) => updateQueueItemMock(...args),
    cancelRun: (...args) => cancelRunMock(...args),
    cancelToolCall: (...args) => cancelToolCallMock(...args),
    showProject: (...args) => showProjectMock(...args),
  }),
);

// Wrap the real run-stream factory: the real `chatRunStream.js` runs
// untouched, while `applyConnectionSnapshot` and `closeSubscriptionFor` calls
// are observable through their mocks.
vi.mock('../../lib/chatRunStream.js', async () => {
  const actual = await vi.importActual('../../lib/chatRunStream.js');
  return {
    ...actual,
    createChatRunStream: (options) => {
      const stream = actual.createChatRunStream(options);
      testChatStateRefs.push(options.chatState);
      testRunStreamRefs.push(stream);
      return {
        ...stream,
        // The spy runs with the real stream as `this`, so a test can opt into
        // the real projection with `mockImplementation(function (s) {
        // return this.applyConnectionSnapshot(s); })`.
        applyConnectionSnapshot: (snapshot) =>
          applyConnectionSnapshotMock.call(stream, snapshot),
        closeSubscriptionFor: (sessionKey) => {
          closeSubscriptionForMock(sessionKey);
          return stream.closeSubscriptionFor(sessionKey);
        },
      };
    },
  };
});

const { default: ChatView } = await import('../ChatView.svelte');

function resetMock(mock, value) {
  mock.mockReset();
  mock.mockResolvedValue(value);
}

// Chat acknowledges results only while the page is visible and focused. jsdom
// reports a visible page without focus, so every test starts on an attended
// page; `setPageAttention` changes what the page reports.
const pageAttention = { visible: true, focused: true };

export function setPageAttention({ visible = true, focused = true } = {}) {
  pageAttention.visible = visible;
  pageAttention.focused = focused;
}

export function setupChatViewTestSuite() {
  let mountedComponent = null;
  let pageAttentionSpies = [];

  beforeEach(() => {
    document.body.innerHTML = '';
    init('en');
    setPageAttention();
    pageAttentionSpies = [
      vi
        .spyOn(document, 'visibilityState', 'get')
        .mockImplementation(() =>
          pageAttention.visible ? 'visible' : 'hidden',
        ),
      vi
        .spyOn(document, 'hasFocus')
        .mockImplementation(() => pageAttention.focused),
    ];
    rpcMock.mockReset();
    subscribeServerEventsMock.mockClear();
    uploadAttachmentMock.mockReset();
    // A fresh subscription object per call, so close() assertions never
    // cross between subscriptions or tests.
    subscribeRunEventsMock.mockReset();
    subscribeRunEventsMock.mockImplementation(() => ({
      close: vi.fn(),
      source: null,
    }));
    resetMock(listSessionsMock, { sessions: [] });
    resetMock(listSessionActivityMock, { agents: [] });
    resetMock(getSessionPermissionsMock, null);
    resetMock(getSessionMock, { session: null });
    resetMock(listQueueMock, { items: [] });
    resetMock(removeFromQueueMock, { ok: true });
    resetMock(updateQueueItemMock, { ok: true });
    resetMock(cancelRunMock, { ok: true });
    resetMock(cancelToolCallMock, { ok: true });
    resetMock(showProjectMock, { project: {}, scan: {} });
    servedProjectScan = null;
    applyConnectionSnapshotMock.mockReset();
    closeSubscriptionForMock.mockReset();
    testChatStateRefs.length = 0;
    testRunStreamRefs.length = 0;
    mountedComponent = null;
  });

  async function unmountMounted() {
    if (mountedComponent) {
      await unmount(mountedComponent);
      mountedComponent = null;
    }
  }

  afterEach(async () => {
    await unmountMounted();
    document.body.innerHTML = '';
    vi.clearAllTimers();
    vi.useRealTimers();
    for (const spy of pageAttentionSpies) spy.mockRestore();
    pageAttentionSpies = [];
    agentBarLayout?.mockRestore();
    agentBarLayout = null;
  });

  return {
    get mountedComponent() {
      return mountedComponent;
    },
    mount(options, Component = ChatView) {
      mountedComponent = mount(Component, options);
      return mountedComponent;
    },
    unmount: unmountMounted,
    // Mounts ChatView into the body and, unless `ready` is null, waits until
    // that text is displayed (the default History says "Hello").
    async mountChat(props = {}, { ready = 'Hello', context } = {}) {
      mountedComponent = mount(ChatView, {
        target: document.body,
        props,
        context,
      });
      flushSync();
      if (ready !== null) await waitForText(ready);
      return mountedComponent;
    },
  };
}

export function flushSync() {
  return svelteFlushSync();
}

export function tick() {
  return svelteTick();
}

export function createChatRpcMock({
  usage,
  sessionUsage,
  runUsage,
  contextUsage,
  contextWindow = 262144,
  sessionMessages,
  sessionItems,
  activeRuns,
  streamResponse,
  streamHandler,
  commandsError = false,
  commandItems,
  agents,
} = {}) {
  // The Agent's own window never sizes the ring; the Session's Context names it.
  const resolvedAgents = agents ?? [createAgent()];
  const resolvedSessionMessages = {
    'session-1': [
      {
        id: 'assistant-one',
        role: 'assistant',
        content: 'Hello',
        usage,
      },
    ],
    'sub-session-1': [message('sub-assistant-one', 'Sub-agent response')],
    ...(sessionMessages ?? {}),
  };

  return async (method, params) => {
    if (method === 'agent.list') {
      return { agents: resolvedAgents };
    }

    if (method === 'chat.timeline') {
      const messages = resolvedSessionMessages[params.session_id];
      if (messages) {
        const beforeIndex = params.before
          ? messages.findIndex((entry) => entry.id === params.before)
          : messages.length;
        if (beforeIndex < 0) {
          throw new Error(`Unexpected before message id: ${params.before}`);
        }
        const sourceMessages = messages.slice(0, beforeIndex);
        const pageMessages = params.limit
          ? sourceMessages.slice(-params.limit)
          : sourceMessages;
        const response = {
          session_id: params.session_id,
          // Windowed transport keeps only raw User records; the semantic
          // items carry visible bodies and last_usage carries accounting.
          messages: params.child_limit
            ? pageMessages.filter((entry) => entry.role === 'user')
            : pageMessages,
          last_usage:
            pageMessages.findLast(
              (entry) => entry.role === 'assistant' && entry.usage,
            )?.usage ?? null,
          runs: pageMessages
            .filter((entry) => entry.role === 'run_summary')
            .map((entry) => ({
              run_id: entry.run_id,
              status: entry.status,
              terminal_sequence: messages.indexOf(entry) + 1,
              complete: true,
            })),
          // Plain, independent message rows have no reconstruction semantics.
          // Tests with Runs, Tools or separators supply their authoritative
          // server items explicitly through sessionItems.
          items:
            sessionItems?.[params.session_id] ??
            pageMessages
              .filter(
                (entry) =>
                  ['user', 'assistant', 'error'].includes(entry.role) &&
                  !entry.tool_calls,
              )
              .map((entry) => messageItem(entry)),
          next_before: pageMessages[0]?.id ?? '',
          timeline_version: 1,
          has_more: sourceMessages.length > pageMessages.length,
        };
        response.run_usage = runUsage ?? null;
        if (sessionUsage) {
          response.session_usage = sessionUsage;
        }
        const resolvedContextUsage =
          contextUsage ??
          (usage
            ? {
                tokens: (usage.input_tokens ?? 0) + (usage.output_tokens ?? 0),
                estimated: usage.estimated === true,
              }
            : null);
        if (resolvedContextUsage) {
          response.context_usage =
            contextWindow === null ||
            Object.hasOwn(resolvedContextUsage, 'context_window')
              ? resolvedContextUsage
              : { ...resolvedContextUsage, context_window: contextWindow };
        }
        if (activeRuns?.[params.session_id]) {
          response.active_run = activeRuns[params.session_id];
        }
        return response;
      }

      throw new Error(`Unexpected session id: ${params.session_id}`);
    }

    if (method === 'chat.reflections') {
      return { reflection_runs: [] };
    }

    if (method === 'chat.commands') {
      if (commandsError) {
        throw new Error('chat.commands unavailable');
      }
      return {
        items: commandItems ?? [
          {
            name: 'stop',
            description: 'Cancel the active run for this session.',
            type: 'command',
          },
          {
            name: 'debugging',
            description: 'Investigate unclear bugs.',
            type: 'skill',
          },
        ],
      };
    }

    if (method === 'chat.stream') {
      if (typeof streamHandler === 'function') {
        return streamHandler(params ?? {});
      }
      if (streamResponse) {
        return streamResponse;
      }
      throw new Error('Unexpected stream call');
    }

    if (method === 'chat.stop_all') {
      return { ok: true, stopped: 0 };
    }
    if (method === 'chat.work') {
      return { run_active: false, background_work_running: false };
    }

    if (method === 'chat.control_run') {
      return {
        run_id: params.run_id,
        status: 'running',
        sse_url: `/api/runs/${params.run_id}/events`,
        timeline_url: `/api/runs/${params.run_id}/timeline`,
        controls: { compaction: 'unavailable', background_tool_call_ids: [] },
        events: [],
      };
    }

    if (method === 'session.mark_read') {
      return {
        agent_id: params.agent_id,
        session_id: params.session_id,
        ...completionActivity(params.through, 0, 2),
        marked_read: true,
      };
    }

    throw new Error(`Unexpected RPC method: ${method}`);
  };
}

export function createHistoryMessages(count) {
  return Array.from({ length: count }, (_item, index) => {
    const number = index + 1;
    return {
      id: `message-${String(number).padStart(3, '0')}`,
      role: 'user',
      content: `History message ${number}`,
    };
  });
}

export function createAgent(overrides = {}) {
  return {
    id: 'alpha',
    name: 'Alpha',
    model: 'openrouter/anthropic/claude-sonnet-4',
    fallback_models: [],
    workspace: 'C:/agents/alpha',
    temperature: '',
    thinking_effort: '',
    tool_access: { mode: 'all' },
    allowed_skills: ['*'],
    current_session_id: 'session-1',
    context_window: 262144,
    created_at: '2026-05-09T00:00:00+00:00',
    updated_at: '2026-05-09T00:00:00+00:00',
    ...overrides,
  };
}

// A persisted History message.
export function message(id, content, role = 'assistant') {
  return { id, role, content };
}

// A persisted Run summary that ends a finished Run in History.
export function runSummary(id, runId, status = 'completed') {
  return { id, role: 'run_summary', run_id: runId, status };
}

// The `chat.stream` / `active_run` descriptor of a running Run.
export function runningRun(runId, events = []) {
  return {
    run_id: runId,
    sse_url: `/api/runs/${runId}/events`,
    timeline_url: `/api/runs/${runId}/timeline`,
    status: 'running',
    events,
  };
}

// The `chat.stream` response of a handled slash command.
export function handledCommand(reply, { output, data } = {}) {
  return {
    command_handled: true,
    reply,
    ...(output ? { output } : {}),
    ...(data ? { data } : {}),
  };
}

// A `chat.stream` handler answering each sent content from `responses`; any
// other content fails the send.
export function streamResponses(responses) {
  return ({ content }) => {
    if (Object.hasOwn(responses, content)) return responses[content];
    throw new Error(`Unexpected stream content: ${content}`);
  };
}

// Serves `session.list` with the given Session ids or rows.
export function listedSessions(...sessions) {
  listSessionsMock.mockResolvedValue({
    sessions: sessions.map((session) =>
      typeof session === 'string' ? { id: session } : session,
    ),
  });
}

// Serves Session activity: `sessionsByAddress` maps an Agent address to its
// activity rows; `unread(sessionId, runId)` builds an unread result row.
export function serveSessionActivity(sessionsByAddress) {
  listSessionActivityMock.mockImplementation(async (addresses) => ({
    agents: addresses.map((address) => {
      const [agentId, projectId] = address.split('@');
      const sessions =
        typeof sessionsByAddress === 'function'
          ? sessionsByAddress(address)
          : sessionsByAddress[address];
      return {
        agent_id: agentId,
        project_id: projectId ?? null,
        sessions: sessions ?? [],
      };
    }),
  }));
}

export function completionActivity(runId, count = 1, revision = 1) {
  const at = '2026-07-20T10:00:00+00:00';
  return {
    latest_completion_run_id: runId,
    notification_revision: revision,
    notification_count: count,
    notification_run_at: count ? at : null,
    local_unread_count: count,
    unread_run_status: count ? 'completed' : null,
    unread_run_at: count ? at : null,
  };
}

export function unread(sessionId, runId) {
  return { id: sessionId, ...completionActivity(runId) };
}

// The scan `serveProject` last served; the Project list carries it as the
// cached scan.
let servedProjectScan = null;

// Serves `project.show` for the `vbot` Project with a scanned Team of
// `[agentId, displayName]` members.
export function serveProject({
  defaultAgent = 'builder',
  team = [['builder', 'Builder']],
  findings = [],
} = {}) {
  servedProjectScan = {
    team: team.map(([agentId, name]) => ({
      agent_id: agentId,
      display_name: name,
      model: 'm',
    })),
    report: { clean: findings.length === 0, findings },
  };
  showProjectMock.mockResolvedValue({
    project: { project_id: 'vbot', default_agent: defaultAgent },
    scan: servedProjectScan,
  });
}

// The `vbot` Project as the Project list reports it, with the cached scan
// `serveProject` served.
export function vbotProject() {
  return {
    project_id: 'vbot',
    display_name: 'vBot',
    scan: servedProjectScan,
  };
}

// ChatView props with the `vbot` Project open next to the Identity Agent
// Alpha.
export function projectChatProps(overrides = {}) {
  return {
    sharedAgents: [createAgent()],
    sharedSelectedAgentId: 'alpha',
    projects: [vbotProject()],
    selectedProjectId: 'vbot',
    ...overrides,
  };
}

// The picker name of a Project Agent: "Builder · vBot".
export function projectAgentName(name, project = 'vBot') {
  return t('chat.agentPicker.projectAgent', { agent: name, project });
}

// Selects a Project Agent the way a user does: open the picker, open its
// Project's group, choose the Agent.
export function selectProjectAgentFromPicker(name, project = 'vBot', root) {
  return selectAgentFromPicker(projectAgentName(name, project), root);
}

// Whether the Agent bar shows an unread result for the named Agent: on its
// button, or for an Agent off the bar in the "More agents" list.
export function agentShowsUnread(name, root = document) {
  const pill = agentPill(name, root);
  if (pill) {
    return Boolean(pill.querySelector('.tab-indicator--unread'));
  }
  const trigger = allAgentsTrigger(root);
  if (!trigger || trigger.disabled) {
    return false;
  }
  trigger.click();
  flushSync();
  const option = Array.from(
    document.querySelectorAll('[role="option"], [role="treeitem"]'),
  ).find((item) => item.getAttribute('aria-label')?.startsWith(`${name}:`));
  const unread = Boolean(option?.querySelector('.tab-indicator--unread'));
  trigger.click();
  flushSync();
  return unread;
}

// Params of every RPC call to `method`.
export function rpcCalls(method) {
  return rpcMock.mock.calls
    .filter(([name]) => name === method)
    .map(([, params]) => params ?? {});
}

export function historyReads(sessionId, agentId) {
  return rpcCalls('chat.timeline').filter(
    (params) =>
      params.session_id === sessionId &&
      (agentId === undefined || params.agent_id === agentId),
  ).length;
}

export function markedRead(agentId, sessionId, runId) {
  return rpcCalls('session.mark_read').some(
    (params) =>
      params.agent_id === agentId &&
      params.session_id === sessionId &&
      params.through === runId,
  );
}

// Emits Run events into the `index`-th run event subscription, numbering
// their sequence unless a test passes one.
export function runEventSource(runId, index = 0) {
  const handlers = subscribeRunEventsMock.mock.calls[index][1];
  let sequence = 0;
  return {
    runId,
    handlers,
    emit(type, payload = {}, eventSequence = sequence + 1) {
      const baseSequence = sequence;
      sequence = eventSequence;
      handlers.onEvent({
        type,
        data: {
          run_id: runId,
          sequence,
          ...(type === 'timeline_update'
            ? { base_sequence: baseSequence }
            : {}),
          ...payload,
        },
      });
    },
  };
}

// An accessor-level Run lifecycle event as App forwards it to ChatView.
export function runServerEvent(type, { sequence, ...payload }) {
  return {
    type,
    payload: {
      project_id: null,
      run_event_type: type,
      run_event_sequence: sequence,
      run_event_timestamp: '2026-07-20T10:00:00+00:00',
      ...([
        'run_completed',
        'run_failed',
        'run_interrupted',
        'run_cancelled',
      ].includes(type)
        ? {
            notification_activity: completionActivity(
              payload.run_id,
              payload.completion_read ||
                payload.contributes_to_agent_activity === false
                ? 0
                : 1,
            ),
            terminal_sequence: sequence,
          }
        : {}),
      ...payload,
    },
  };
}

export function findButtonByText(text) {
  return Array.from(document.querySelectorAll('button')).find((button) =>
    button.textContent.includes(text),
  );
}

// The run-level cancel is the icon-only stop button in the composer, matched
// by its aria-label.
export function findCancelRunButton() {
  return Array.from(document.querySelectorAll('button')).find(
    (button) => button.getAttribute('aria-label') === 'Cancel run',
  );
}

// The New Session action: the Session list's first entry while the list is
// open, else the Agent bar's icon-only button, matched by its aria-label.
export function findNewSessionButton() {
  return (
    document.querySelector('button.session-drawer__new') ??
    Array.from(document.querySelectorAll('button')).find(
      (button) => button.getAttribute('aria-label') === 'New session',
    )
  );
}

// The Chat header's toggle for the Session list.
export function sessionListButton(root = document) {
  return root.querySelector(
    `.chat-header button[aria-label="${t('chat.agentBar.sessionList')}"]`,
  );
}

export async function openSessionList() {
  sessionListButton().click();
  flushSync();
  await vi.dynamicImportSettled();
  flushSync();
  expect(document.querySelector('.session-drawer')).toBeTruthy();
}

let agentBarLayout = null;

// jsdom lays nothing out, so every Agent fits on the Agent bar; this makes
// the tabs from index `fitting` on report a second line, as on a narrow bar,
// until the test ends.
export function narrowAgentBar(fitting) {
  agentBarLayout = vi
    .spyOn(HTMLElement.prototype, 'offsetTop', 'get')
    .mockImplementation(function () {
      const roster = this.parentElement;
      if (!roster?.classList.contains('chat-header__roster')) return 0;
      return Array.prototype.indexOf.call(roster.children, this) >= fitting
        ? 38
        : 0;
    });
}

// Trigger of the Agent bar's "More agents" list, which offers the Agents
// without a tab on the bar and every Project Team.
export function allAgentsTrigger(root = document) {
  return root.querySelector('.chat-header__more-agents button[aria-haspopup]');
}

// Name of the Agent the Agent bar shows as displayed ("Builder · vBot" for a
// Project Agent outside the bar); '' when none is.
export function selectedAgentName(root = document) {
  const pill = root.querySelector(
    '.agent-pill[aria-pressed="true"], .agent-pill--current',
  );
  return pill ? pill.textContent.trim() : '';
}

// The Agent bar's button for an Agent, found by the Agent name that starts
// its accessible label.
export function agentPill(name, root = document) {
  return Array.from(root.querySelectorAll('button.agent-pill')).find((pill) =>
    pill.getAttribute('aria-label')?.startsWith(`${name}:`),
  );
}

// Selects an Agent the way a user does: its button on the Agent bar, else
// the "More agents" list with its closed Project groups opened. The list is
// portaled to <body>.
export async function selectAgentFromPicker(name, root = document) {
  await waitForCondition(
    () =>
      agentPill(name, root)?.disabled === false ||
      allAgentsTrigger(root)?.disabled === false,
  );
  const pill = agentPill(name, root);
  if (pill) {
    pill.click();
    flushSync();
    return;
  }
  allAgentsTrigger(root).click();
  const option = () =>
    Array.from(
      document.querySelectorAll('[role="option"], [role="treeitem"]'),
    ).find((item) => item.getAttribute('aria-label')?.startsWith(`${name}:`));
  await waitForCondition(() =>
    document.querySelector('[role="listbox"], [role="tree"]'),
  );
  for (const group of document.querySelectorAll(
    '[role="treeitem"][aria-expanded="false"]',
  )) {
    group.click();
    flushSync();
  }
  await waitForCondition(() => Boolean(option()));
  option().click();
  flushSync();
}

export function setInputValue(input, value) {
  input.value = value;
  input.dispatchEvent(new Event('input', { bubbles: true }));
}

export function sendComposerMessage(content) {
  const composerInput = document.querySelector('.msg-input');
  expect(composerInput).toBeTruthy();
  setInputValue(composerInput, content);
  flushSync();

  const sendButton = document.querySelector('.btn-primary.btn-icon');
  expect(sendButton).toBeTruthy();
  sendButton.click();
  flushSync();
}

export async function waitForCondition(check, attempts = 100) {
  for (let index = 0; index < attempts; index += 1) {
    await Promise.resolve();
    await new Promise((resolve) => setTimeout(resolve, 0));
    flushSync();

    if (check()) {
      return;
    }
  }

  throw new Error('Timed out waiting for condition.');
}

export function waitForText(text, root = document.body) {
  return waitForCondition(() => root.textContent.includes(text));
}

// Lets any pending (possibly unwanted) async work of the last action land.
export async function settle(ticks = 1) {
  for (let tick = 0; tick < ticks; tick += 1) {
    await new Promise((resolve) => setTimeout(resolve, 0));
    flushSync();
  }
}

// Hovers the context ring and reads its hover card: the headline
// "tokens / context window" and the remaining usage breakdown. Usage data may
// still be streaming in when the ring first renders; the card updates in place.
export async function hoveredContextRingCard() {
  await waitForCondition(
    () => document.body.querySelector('.context-ring') !== null,
  );
  vi.useFakeTimers();
  const anchor = document.body.querySelector('.context-ring');
  anchor.dispatchEvent(new Event('pointerenter'));
  await vi.advanceTimersByTimeAsync(HOVER_CARD_SHOW_DELAY_MS);
  flushSync();
  const card = document.body.querySelector('.context-card');
  expect(card.dataset.floatingOpen).toBe('true');
  const content = {
    summary: card.querySelector('.context-card__usage')?.textContent ?? '',
    headers: [...card.querySelectorAll('th')].map((cell) =>
      cell.textContent.trim(),
    ),
    rows: [...card.querySelectorAll('tbody tr')].map((row) =>
      [...row.cells].map((cell) => cell.textContent.trim()),
    ),
  };
  anchor.dispatchEvent(new Event('pointerleave'));
  return content;
}

// Opens the context card without hover intent (a press on the ring) and
// returns its Compaction action.
export function contextCompactionButton() {
  const trigger = document.body.querySelector('.context-ring-trigger');
  trigger.dispatchEvent(new Event('pointerdown', { bubbles: true }));
  flushSync();
  return document.body.querySelector('.context-card .context-card__action');
}

export async function hoveredTooltipText(element) {
  element.dispatchEvent(new Event('pointerenter'));
  await vi.advanceTimersByTimeAsync(TOOLTIP_SHOW_DELAY_MS);
  flushSync();
  // One line per tooltip block; details rows read as "Label: value".
  const blocks = [...(document.getElementById('app-tooltip')?.children ?? [])];
  const tooltipText = blocks
    .flatMap((block) =>
      block.tagName === 'DL'
        ? [...block.querySelectorAll('dt')].map(
            (term) =>
              `${term.textContent}: ${term.nextElementSibling?.textContent}`,
          )
        : [block.textContent],
    )
    .join('\n');
  element.dispatchEvent(new Event('pointerleave'));
  return tooltipText;
}
