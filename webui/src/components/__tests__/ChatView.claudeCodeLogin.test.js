// @vitest-environment jsdom

import { afterEach, describe, expect, it, vi } from 'vitest';

import { CLAUDE_CODE_LOGIN_CONTEXT } from '$lib/claudeCodeLogin.js';
import { t } from '$lib/i18n.js';
import {
  createAgent,
  createChatRpcMock,
  findButtonByText,
  flushSync,
  rpcMock,
  setupChatViewTestSuite,
  waitForCondition,
  waitForText,
} from './ChatView.support.js';

const command = '& "C:/Program Files/Claude/claude.exe" auth login';
const desktopContext = () =>
  new Map([[CLAUDE_CODE_LOGIN_CONTEXT, { nativeAvailable: () => true }]]);
const claude = createAgent({ model: 'claude-agent/sonnet::subscription' });
const route = {
  provider_id: 'claude-agent',
  connection_id: 'claude-agent:subscription',
};

describe('Claude Code recovery in Chat', () => {
  const chat = setupChatViewTestSuite();
  const dialog = () => document.querySelector('[role="dialog"]');
  afterEach(() => vi.unstubAllGlobals());

  async function openSignIn({
    context,
    status = 'expired',
    check = () => ({ connected: true, status: 'ready' }),
  } = {}) {
    const base = createChatRpcMock({ agents: [claude] });
    const providers = [
      {
        id: route.provider_id,
        connections: [
          {
            id: route.connection_id,
            type: 'external',
            enabled: true,
            external_auth: { connected: false, status, login_command: command },
          },
        ],
      },
    ];
    rpcMock.mockImplementation((method, params) =>
      method === 'provider.connection_status'
        ? check(params)
        : base(method, params),
    );
    await chat.mountChat(
      { providers, hasConnectedProvider: false },
      { context },
    );
    await waitForText(t('claudeCodeLogin.open'));
    findButtonByText(t('claudeCodeLogin.open')).click();
    flushSync();
    expect(dialog()).toBeTruthy();
  }

  it('shows the server command for an expired sign-in and checks on return', async () => {
    await openSignIn();

    expect(dialog().textContent).toContain(t('claudeCodeLogin.expired'));
    expect(dialog().textContent).toContain(command);
    expect(findButtonByText(t('claudeCodeLogin.launch'))).toBeFalsy();
    window.dispatchEvent(new Event('focus'));

    await waitForText(t('claudeCodeLogin.ready'), dialog());
    expect(rpcMock).toHaveBeenCalledWith('provider.connection_status', route);
    // Success replaces the prominent check with a quiet recheck.
    expect(findButtonByText(t('claudeCodeLogin.check'))).toBeFalsy();
    expect(findButtonByText(t('claudeCodeLogin.checkAgain'))).toBeTruthy();
  });

  it('starts native sign-in and rechecks even without a focus event', async () => {
    vi.useFakeTimers({ toFake: ['setInterval', 'clearInterval'] });
    const startClaudeCodeLogin = vi.fn(async () => ({ started: true }));
    vi.stubGlobal('pywebview', { api: { startClaudeCodeLogin } });
    await openSignIn({ context: desktopContext() });

    expect(dialog().textContent).not.toContain(command);
    findButtonByText(t('claudeCodeLogin.launch')).click();
    await waitForText(t('claudeCodeLogin.launched'), dialog());
    expect(startClaudeCodeLogin).toHaveBeenCalledWith();
    expect(dialog().textContent).toContain(t('claudeCodeLogin.launched'));

    await vi.advanceTimersByTimeAsync(15_000);
    await waitForText(t('claudeCodeLogin.ready'), dialog());
  });

  it('offers the server command when the native launcher cannot start', async () => {
    vi.stubGlobal('pywebview', {
      api: {
        startClaudeCodeLogin: vi.fn(async () => {
          throw new Error('claude_code_login_unavailable');
        }),
      },
    });
    await openSignIn({ context: desktopContext() });

    findButtonByText(t('claudeCodeLogin.launch')).click();
    await waitForCondition(() => dialog().textContent.includes(command));
    expect(dialog().textContent).toContain(t('claudeCodeLogin.launchFailed'));
  });

  it('only rechecks a rejected login for provisional recovery when explicitly requested', async () => {
    await openSignIn({
      status: 'auth_rejected',
      check: ({ recheck_rejected }) =>
        recheck_rejected
          ? { connected: true, status: 'login_unverified' }
          : { connected: false, status: 'auth_rejected' },
    });
    window.dispatchEvent(new Event('focus'));
    const check = () => findButtonByText(t('claudeCodeLogin.check'));
    await waitForCondition(() => check()?.disabled === false);
    expect(rpcMock).toHaveBeenCalledWith('provider.connection_status', route);
    expect(dialog().textContent).toContain(t('claudeCodeLogin.rejected'));

    check().click();
    await waitForText(t('claudeCodeLogin.unverified'), dialog());
    expect(rpcMock).toHaveBeenCalledWith('provider.connection_status', {
      ...route,
      recheck_rejected: true,
    });
  });
});
