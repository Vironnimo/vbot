import { parseModelSelectionValue } from './modelSelection.js';
import { describeExternalStatus } from './settingsView/providers.js';
import { t } from './i18n.js';

export const CLAUDE_CODE_PROVIDER = 'claude-agent';
export const CLAUDE_CODE_CONNECTION = 'claude-agent:subscription';
export const CLAUDE_CODE_LOGIN_CONTEXT = Symbol('Claude Code login');
export const CLAUDE_CODE_WARNING_MS = 10 * 24 * 60 * 60 * 1000;

export function claudeCodeAuth(providers) {
  const provider = providers.find(
    (provider) => provider.id === CLAUDE_CODE_PROVIDER,
  );
  const connection = provider?.connections?.find(
    (connection) => connection.id === CLAUDE_CODE_CONNECTION,
  );
  return connection?.enabled === false
    ? null
    : (connection?.external_auth ?? null);
}

export function isClaudeCodeModel(selection) {
  const { model, connectionLocalId } = parseModelSelectionValue(selection);
  return (
    model.startsWith(`${CLAUDE_CODE_PROVIDER}/`) &&
    (!connectionLocalId || connectionLocalId.split(':')[0] === 'subscription')
  );
}

export function claudeCodeLoginNeeded(auth) {
  return (
    auth?.connected !== true &&
    ['logged_out', 'expired', 'auth_rejected'].includes(auth?.status)
  );
}

export function describeClaudeCodeLogin(auth) {
  if (auth?.status === 'logged_out') return t('claudeCodeLogin.signedOut');
  return describeExternalStatus(
    { name: t('claudeCodeLogin.provider') },
    auth?.status,
  );
}

// Claude reports the latest date. The sign-in can stop working sooner, so
// open the same ten-day warning window used by Claude Code itself.
export function claudeCodeWarningDelay(auth, now = Date.now()) {
  if (auth?.connected !== true || !auth.login_expires_at) return null;
  const remaining = Date.parse(auth.login_expires_at) - now;
  return Number.isFinite(remaining) && remaining > 0
    ? Math.max(remaining - CLAUDE_CODE_WARNING_MS, 0)
    : null;
}
