// @vitest-environment jsdom
import { describe, expect, it, vi } from 'vitest';

import { t } from '../../lib/i18n.js';
import {
  agentPill,
  agentShowsUnread,
  completionActivity,
  createAgent,
  createChatRpcMock,
  flushSync,
  handledCommand,
  historyReads,
  listSessionActivityMock,
  listSessionsMock,
  listedSessions,
  markedRead,
  message,
  projectAgentName,
  projectChatProps,
  rpcMock,
  runServerEvent,
  runSummary,
  selectAgentFromPicker,
  selectProjectAgentFromPicker,
  selectedAgentName,
  sendComposerMessage,
  serveProject,
  serveSessionActivity,
  setPageAttention,
  setupChatViewTestSuite,
  streamResponses,
  testChatStateRefs,
  testRunStreamRefs,
  unread,
  waitForCondition,
  waitForText,
} from './ChatView.support.js';
import { createChatViewParentHarness } from './ChatView.parent.support.svelte.js';
import { createRunEventFeed } from '../../lib/runEventFeed.svelte.js';
import { sessionActivityFromSnapshot } from '../../lib/sessionActivity.js';
import { reactiveProps } from './reactiveProps.support.svelte.js';

const beta = (currentSessionId) =>
  createAgent({
    id: 'beta',
    name: 'Beta',
    current_session_id: currentSessionId,
  });

const teamMemberIsUnread = (name) => agentShowsUnread(projectAgentName(name));

describe('ChatView Agent activity', () => {
  const chat = setupChatViewTestSuite();

  it.each([false, true])(
    'keeps approvals visible without a loaded spawn row (nested=%s)',
    async (nested) => {
      rpcMock.mockImplementation(createChatRpcMock());
      const parent = {
        agent_id: 'alpha',
        project_id: null,
        session_id: 'session-1',
      };
      const resolve = vi.fn(async () => ({}));
      const approvals = reactiveProps({
        resolve,
        requests: [
          {
            id: 'approval-child',
            run_id: 'child-run',
            tool_call_id: 'call-1',
            agent_id: 'worker',
            project_id: null,
            session_id: 'child-session',
            tool_name: 'powershell',
            arguments: { command: 'git status' },
            requirements: [{ kind: 'review', target: 'git status' }],
            ancestors: nested
              ? [
                  {
                    agent_id: 'worker',
                    project_id: 'other',
                    session_id: 'middle-session',
                  },
                  parent,
                ]
              : [parent],
          },
        ],
      });
      const onNavigationIndicator = vi.fn();
      const onUnattendedResults = vi.fn();
      await chat.mountChat(
        { onNavigationIndicator, onUnattendedResults },
        {
          context: new Map([['permissionApprovals', approvals]]),
        },
      );
      const pending = document.querySelector('.pending-approvals');
      expect(pending).toBeTruthy();
      expect(pending.querySelectorAll('[data-approval-id]')).toHaveLength(1);
      expect(
        agentPill('Alpha').querySelector('.tab-indicator--approval'),
      ).toBeTruthy();
      expect(onNavigationIndicator).toHaveBeenLastCalledWith({
        count: 1,
        tone: 'running',
        label: t('approvals.pendingOne'),
      });
      expect(onUnattendedResults).toHaveBeenLastCalledWith(1);
      pending.open = true;
      pending.querySelector('[data-approval="once"]').click();
      expect(resolve).toHaveBeenCalledExactlyOnceWith(
        'approval-child',
        'allow',
        {},
      );
      // The server's snapshot, rather than a local click, retires the request.
      approvals.requests = [];
      flushSync();
      expect(document.querySelector('.pending-approvals')).toBeNull();
      expect(onNavigationIndicator).toHaveBeenLastCalledWith(null);
      expect(onUnattendedResults).toHaveBeenLastCalledWith(0);
    },
  );

  describe('personal Agents', () => {
    it('shows background Agent work from Session activity without selecting that Agent', async () => {
      const agents = [createAgent(), beta('session-beta')];
      rpcMock.mockImplementation(createChatRpcMock({ agents }));
      const props = reactiveProps({
        sharedAgents: agents,
        sessionActivity: null,
      });
      await chat.mountChat(props);
      const betaWork = (state, fields = {}) =>
        sessionActivityFromSnapshot([
          {
            project_id: null,
            agent_id: 'beta',
            session_id: 'session-beta',
            state,
            work_started_at: '2026-05-09T00:00:00+00:00',
            ...fields,
          },
        ]);

      props.sessionActivity = betaWork('working');
      flushSync();
      expect(selectedAgentName()).toBe('Alpha');
      expect(
        agentPill('Beta')?.querySelector('.tab-indicator--running'),
      ).toBeTruthy();

      props.sessionActivity = betaWork('waiting', {
        waiting_for: { subagents: 1, commands: 0, results: 0 },
      });
      flushSync();
      expect(agentPill('Beta').getAttribute('aria-label')).toBe(
        t('chat.agentActivity.waiting', { name: 'Beta' }),
      );
      expect(
        agentPill('Beta').querySelector('.tab-indicator--waiting'),
      ).toBeTruthy();

      props.sessionActivity = {};
      flushSync();
      expect(agentPill('Beta').querySelector('.tab-indicator')).toBeNull();
    });

    it.each([
      [
        'its current Session',
        'session-beta',
        {
          'session-beta': [runSummary('summary-beta', 'run-beta')],
        },
        [{ id: 'session-beta', ...completionActivity('run-beta', 2) }],
        2,
      ],
      [
        'another Session',
        'beta-current',
        {
          'beta-current': [
            message('beta-current-reply', 'Beta current conversation'),
          ],
          'session-beta': [
            message('beta-unread-reply', 'Beta unread result'),
            runSummary('beta-unread-summary', 'run-beta'),
          ],
        },
        [
          {
            id: 'beta-current',
            ...completionActivity('run-beta-current', 0),
          },
          unread('session-beta', 'run-beta'),
        ],
        1,
      ],
    ])(
      'keeps an inactive Agent unread until its result in %s is opened',
      async (
        _case,
        currentSessionId,
        sessionMessages,
        activity,
        unreadCount,
      ) => {
        const agents = [createAgent(), beta(currentSessionId)];
        rpcMock.mockImplementation(
          createChatRpcMock({ agents, sessionMessages }),
        );
        serveSessionActivity({ beta: activity });
        const onNavigationIndicator = vi.fn();
        const onUnattendedResults = vi.fn();
        await chat.mountChat({
          sharedAgents: agents,
          onNavigationIndicator,
          onUnattendedResults,
        });

        await waitForCondition(() => agentShowsUnread('Beta'));
        expect(onUnattendedResults).toHaveBeenLastCalledWith(unreadCount);
        // The Main menu's Chat entry counts the unread result.
        expect(onNavigationIndicator).toHaveBeenLastCalledWith({
          count: unreadCount,
          tone: 'unread',
          label:
            unreadCount === 1
              ? t('chat.agentActivity.stateUnreadOne')
              : expect.stringContaining(String(unreadCount)),
        });
        const betaPill = agentPill('Beta');
        expect(betaPill.getAttribute('aria-label')).toContain('Beta');
        await waitForCondition(() => betaPill.disabled === false);
        betaPill.click();

        await waitForCondition(() => selectedAgentName() === 'Beta');
        expect(rpcMock).toHaveBeenCalledWith('chat.timeline', {
          agent_id: 'beta',
          session_id: 'session-beta',
          limit: 100,
          child_limit: 100,
        });
        await waitForCondition(() =>
          markedRead('beta', 'session-beta', 'run-beta'),
        );
        flushSync();

        // The displayed Agent shows no unread result.
        expect(historyReads('beta-current')).toBe(0);
        expect(agentShowsUnread('Beta')).toBe(false);
        expect(onNavigationIndicator).toHaveBeenLastCalledWith(null);
        expect(onUnattendedResults).toHaveBeenLastCalledWith(0);
        expect(
          testChatStateRefs[0].sessions['beta::session-beta'].localUnreadCount,
        ).toBe(0);
      },
    );

    it('does not resurrect a read result when retained events replay after remount', async () => {
      const agents = [createAgent(), beta('session-beta')];
      rpcMock.mockImplementation(createChatRpcMock({ agents }));
      serveSessionActivity({
        beta: [
          {
            id: 'session-beta',
            ...completionActivity('run-beta', 0, 2),
          },
        ],
      });
      const runEvents = createRunEventFeed();
      runEvents.append(
        runServerEvent('run_completed', {
          sequence: 2,
          run_id: 'run-beta',
          agent_id: 'beta',
          session_id: 'session-beta',
          status: 'completed',
        }),
      );
      await chat.mountChat({ sharedAgents: agents, runEvents });

      const betaSession = () =>
        testChatStateRefs[0].sessions['beta::session-beta'];
      await waitForCondition(() => betaSession()?.notificationRevision === 2);
      flushSync();

      expect(betaSession().notificationCount).toBe(0);
      expect(agentShowsUnread('Beta')).toBe(false);
    });

    it('clears a delivered child result and lands on the Agent user Session', async () => {
      const agents = [
        createAgent({ current_session_id: 'parent-session' }),
        beta('beta-user-session'),
      ];
      let childDelivered = false;
      rpcMock.mockImplementation(
        createChatRpcMock({
          agents,
          sessionMessages: {
            'parent-session': [],
            'beta-user-session': [
              message('beta-user-message', 'Beta user conversation'),
            ],
            'beta-child-session': [
              runSummary('beta-child-summary', 'beta-child-run'),
            ],
          },
        }),
      );
      serveSessionActivity((address) =>
        address === 'beta'
          ? [
              {
                id: 'beta-user-session',
                ...completionActivity(null, 0),
              },
              childDelivered
                ? {
                    id: 'beta-child-session',
                    ...completionActivity('beta-child-run', 0, 2),
                  }
                : unread('beta-child-session', 'beta-child-run'),
            ]
          : [],
      );
      const parent = createChatViewParentHarness();
      await chat.mountChat(
        parent.props(['agent', 'sessions'], { sharedAgents: agents }),
        { ready: null },
      );
      await waitForCondition(() => agentShowsUnread('Beta'));

      childDelivered = true;
      parent.bumpSessionsRefreshToken();
      flushSync();
      await waitForCondition(() => !agentShowsUnread('Beta'));

      await selectAgentFromPicker('Beta');
      await waitForText('Beta user conversation');
      expect(selectedAgentName()).toBe('Beta');
      expect(historyReads('beta-user-session', 'beta')).toBeGreaterThan(0);
      expect(historyReads('beta-child-session')).toBe(0);
    });

    it('waits for the terminal result to render before acknowledging it', async () => {
      let resolveMarkRead;
      let resolveHistory;
      let terminalReceived = false;
      const messages = [message('assistant-one', 'Earlier result')];
      const defaultRpc = createChatRpcMock({
        sessionMessages: { 'session-1': messages },
      });
      rpcMock.mockImplementation((method, params) => {
        if (method === 'session.mark_read') {
          return new Promise((resolve) => {
            resolveMarkRead = () => resolve(defaultRpc(method, params));
          });
        }
        if (terminalReceived && method === 'chat.timeline') {
          return new Promise((resolve) => {
            resolveHistory = () => resolve(defaultRpc(method, params));
          });
        }
        return defaultRpc(method, params);
      });
      await chat.mountChat(
        { sharedAgents: [createAgent()], sharedSelectedAgentId: 'alpha' },
        { ready: 'Earlier result' },
      );

      const run = {
        run_id: 'run-visible',
        agent_id: 'alpha',
        session_id: 'session-1',
      };
      testRunStreamRefs[0].handleServerEvent(
        runServerEvent('run_started', {
          ...run,
          sequence: 1,
          output: { status: 'running' },
        }),
      );
      terminalReceived = true;
      testRunStreamRefs[0].handleServerEvent(
        runServerEvent('run_completed', {
          ...run,
          sequence: 2,
          status: 'completed',
        }),
      );
      flushSync();
      await waitForCondition(() => Boolean(resolveHistory));
      expect(markedRead('alpha', 'session-1', 'run-visible')).toBe(false);
      messages.push(
        message('new-answer', 'Newest result'),
        runSummary('visible-summary', 'run-visible'),
      );
      resolveHistory();
      await waitForText('Newest result');
      await waitForCondition(() =>
        markedRead('alpha', 'session-1', 'run-visible'),
      );
      flushSync();

      expect(selectedAgentName()).toBe('Alpha');
      expect(agentShowsUnread('Alpha')).toBe(false);
      resolveMarkRead();
    });

    // The acknowledgement tells other apps (the vBot tray) the result was
    // seen, so a page that is not looked at must not send it.
    it.each([
      [
        'unfocused',
        { focused: false },
        () => window.dispatchEvent(new Event('focus')),
      ],
      [
        'hidden',
        { visible: false },
        () => document.dispatchEvent(new Event('visibilitychange')),
      ],
    ])(
      'acknowledges a displayed result only once the %s page is attended again',
      async (_case, unattended, regainAttention) => {
        const messages = [message('assistant-one', 'Hello')];
        rpcMock.mockImplementation(
          createChatRpcMock({ sessionMessages: { 'session-1': messages } }),
        );
        const onUnattendedResults = vi.fn();
        await chat.mountChat({
          sharedAgents: [createAgent()],
          sharedSelectedAgentId: 'alpha',
          onUnattendedResults,
        });
        setPageAttention(unattended);

        const run = {
          run_id: 'run-unseen',
          agent_id: 'alpha',
          session_id: 'session-1',
        };
        testRunStreamRefs[0].handleServerEvent(
          runServerEvent('run_started', {
            ...run,
            sequence: 1,
            output: { status: 'running' },
          }),
        );
        // Reconciliation after the lifecycle event observes the durable result.
        messages.push(runSummary('unseen-summary', 'run-unseen'));
        testRunStreamRefs[0].handleServerEvent(
          runServerEvent('run_completed', {
            ...run,
            sequence: 2,
            status: 'completed',
            // Four unread Runs in one work span give the taskbar one result.
            notification_activity: {
              ...completionActivity(run.run_id),
              local_unread_count: 4,
            },
          }),
        );
        const sessionState = () =>
          testChatStateRefs[0].sessions['alpha::session-1'];
        await waitForCondition(() => sessionState()?.notificationCount === 1);

        expect(markedRead('alpha', 'session-1', 'run-unseen')).toBe(false);
        // Nobody is reading the displayed Session: its result counts as unread.
        await waitForCondition(
          () => onUnattendedResults.mock.lastCall?.[0] === 1,
        );

        setPageAttention();
        regainAttention();
        await waitForCondition(() =>
          markedRead('alpha', 'session-1', 'run-unseen'),
        );
        await waitForCondition(
          () => onUnattendedResults.mock.lastCall?.[0] === 0,
        );
      },
    );
  });

  describe('Project Team members', () => {
    // A two-member Team (Orchestrator is the Project default) whose Session
    // activity is served from `unreadResults` (address -> { sessionId, runId }),
    // so a test can reveal a finished result later and signal it.
    // `session.mark_read` acknowledges the result the way the server does.
    async function mountTeamWithUnreadResults(unreadResults) {
      serveProject({
        defaultAgent: 'orchestrator',
        team: [
          ['orchestrator', 'Orchestrator'],
          ['explorer', 'Explorer'],
        ],
      });
      const landingSessions = {
        'orchestrator@vbot': 'orch-session',
        'explorer@vbot': 'explorer-held',
      };
      const readRunIds = new Set();
      const baseRpc = createChatRpcMock({
        sessionMessages: {
          'orch-session': [message('orch-reply', 'Orchestrator chat')],
          'orch-unread': [
            message('orch-result', 'Orchestrator unread result'),
            runSummary('orch-summary', 'run-orch'),
          ],
          'explorer-held': [message('explorer-reply', 'Explorer earlier')],
          'explorer-unread': [
            message('explorer-result', 'Explorer unread result'),
            runSummary('explorer-summary', 'run-explorer'),
          ],
        },
      });
      rpcMock.mockImplementation(async (method, params) => {
        if (method === 'session.mark_read') readRunIds.add(params.through);
        return baseRpc(method, params);
      });
      listSessionsMock.mockImplementation(async (address) => ({
        sessions: landingSessions[address]
          ? [{ id: landingSessions[address] }]
          : [],
      }));
      serveSessionActivity((address) => {
        const result = unreadResults[address];
        if (!result) return [];
        return readRunIds.has(result.runId)
          ? [
              {
                id: result.sessionId,
                ...completionActivity(result.runId, 0, 2),
              },
            ]
          : [unread(result.sessionId, result.runId)];
      });
      const parent = createChatViewParentHarness();
      await chat.mountChat(parent.props(['sessions'], projectChatProps()), {
        ready: 'Orchestrator chat',
      });
      return parent;
    }

    async function openTeamMember(name, text) {
      await selectProjectAgentFromPicker(name);
      await waitForText(text);
    }

    const explorerResult = {
      sessionId: 'explorer-unread',
      runId: 'run-explorer',
    };

    it.each([
      ['holds an older Session', true],
      ['was never opened', false],
    ])(
      'opens the unread Session of a Team member that %s and marks it read',
      async (_case, holdsOlderSession) => {
        const unreadResults = holdsOlderSession
          ? {}
          : { 'explorer@vbot': explorerResult };
        const parent = await mountTeamWithUnreadResults(unreadResults);
        if (holdsOlderSession) {
          // Explorer lands on (and holds) its earlier Session, then a result
          // finishes in another Explorer Session.
          await openTeamMember('Explorer', 'Explorer earlier');
          await openTeamMember('Orchestrator', 'Orchestrator chat');
          unreadResults['explorer@vbot'] = explorerResult;
          parent.bumpSessionsRefreshToken();
        }
        await waitForCondition(() => teamMemberIsUnread('Explorer'));

        await openTeamMember('Explorer', 'Explorer unread result');
        expect(rpcMock).toHaveBeenCalledWith('chat.timeline', {
          agent_id: 'explorer@vbot',
          session_id: 'explorer-unread',
          limit: 100,
          child_limit: 100,
        });
        expect(document.body.textContent).not.toContain('Explorer earlier');
        expect(selectedAgentName()).toBe(projectAgentName('Explorer'));
        await waitForCondition(() =>
          markedRead('explorer@vbot', 'explorer-unread', 'run-explorer'),
        );

        // The acknowledged result stays read once another Agent is displayed.
        await openTeamMember('Orchestrator', 'Orchestrator chat');
        expect(teamMemberIsUnread('Explorer')).toBe(false);
      },
    );

    it('switches the selected Team member to its unread Session when clicked again', async () => {
      const unreadResults = {};
      const parent = await mountTeamWithUnreadResults(unreadResults);
      await waitForCondition(() =>
        listSessionActivityMock.mock.calls.some(([addresses]) =>
          addresses.includes('explorer@vbot'),
        ),
      );
      listSessionActivityMock.mockClear();

      // A result finishes in another Session of the displayed Orchestrator.
      // This window holds no event of that Run, so only the named Agent's
      // activity is read again.
      unreadResults['orchestrator@vbot'] = {
        sessionId: 'orch-unread',
        runId: 'run-orch',
      };
      parent.pushSessionInvalidation({
        project_id: 'vbot',
        agent_id: 'orchestrator',
        session_id: 'orch-unread',
        run_id: 'run-orch',
      });
      await waitForCondition(() => teamMemberIsUnread('Orchestrator'));
      expect(listSessionActivityMock.mock.calls).toEqual([
        [['orchestrator@vbot']],
      ]);

      await openTeamMember('Orchestrator', 'Orchestrator unread result');
      expect(document.body.textContent).not.toContain('Orchestrator chat');
      await waitForCondition(() =>
        markedRead('orchestrator@vbot', 'orch-unread', 'run-orch'),
      );
      expect(teamMemberIsUnread('Orchestrator')).toBe(false);
    });

    it('lands a Session moved into a Team member on that Session, not its unread one', async () => {
      serveProject({
        team: [
          ['builder', 'Builder'],
          ['reviewer', 'Reviewer'],
        ],
      });
      listedSessions('builder-session');
      rpcMock.mockImplementation(
        createChatRpcMock({
          sessionMessages: {
            'builder-session': [message('b1', 'Builder project reply')],
            'reviewer-unread': [
              message('r1', 'Reviewer unread result'),
              runSummary('r2', 'run-r'),
            ],
          },
          streamHandler: streamResponses({
            '/agent reviewer@vbot': handledCommand('Moved to reviewer@vbot.', {
              output: 'action',
              data: {
                command: 'agent',
                session_id: 'builder-session',
                agent_id: 'reviewer@vbot',
              },
            }),
          }),
        }),
      );
      serveSessionActivity({
        'reviewer@vbot': [unread('reviewer-unread', 'run-r')],
      });
      await chat.mountChat(projectChatProps(), {
        ready: 'Builder project reply',
      });
      await waitForCondition(() => teamMemberIsUnread('Reviewer'));

      sendComposerMessage('/agent reviewer@vbot');

      // The same Session id opens under the new Project Agent's address.
      await waitForCondition(
        () => historyReads('builder-session', 'reviewer@vbot') > 0,
      );
      expect(historyReads('reviewer-unread')).toBe(0);
      await waitForCondition(
        () => selectedAgentName() === projectAgentName('Reviewer'),
      );
    });
  });
});
