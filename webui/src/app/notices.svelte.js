import { setContext, untrack } from 'svelte';
import {
  CLAUDE_CODE_LOGIN_CONTEXT,
  claudeCodeAuth,
  claudeCodeLoginNeeded,
  claudeCodeWarningDelay,
  describeClaudeCodeLogin,
} from '$lib/claudeCodeLogin.js';
import { SvelteSet } from 'svelte/reactivity';

import {
  dismissUpdateNotice,
  releasesUrl,
  rememberRunningVersion,
  updateNoticeDismissed,
} from '$lib/applicationUpdate.js';
import { t } from '$lib/i18n.js';
import { approvalRootTarget } from '$lib/permissionApprovals.js';

// App-wide states for the toast stack, the only place for them: nothing
// app-wide may appear above the view (user decision 2026-11-04). `context`
// supplies the live state and the actions.
export function createAppNotices(context) {
  // Closed notices that return at the next connection.
  const closed = new SvelteSet();
  // Versions dismissed in this page; storage keeps the newest across reloads.
  let updated = $state(null);
  let dismissedUpdate = $state('');

  const closable = (id) => () => closed.add(id);

  const restartNotice = () => {
    const { restartBusy: busy, restartFailed: failed } = context;
    // A failure is news, so it shows even after the pending notice was closed.
    const id = failed ? 'desktop-restart-failed' : 'desktop-restart';
    if (closed.has(id)) return null;
    let label = t('app.desktopRestart.restart');
    if (busy) label = t('app.desktopRestart.restarting');
    else if (failed) label = t('common.retry');
    return {
      id,
      variant: 'info',
      message:
        failed && !busy
          ? t('app.desktopRestart.failed')
          : t('app.desktopRestart.pending'),
      actions: [
        { label, loading: busy, variant: 'primary', onClick: context.restart },
      ],
      onDismiss: busy ? undefined : closable(id),
    };
  };

  const reloadNotice = () => {
    const id = 'webui-outdated';
    if (!context.webuiOutdated || closed.has(id)) return null;
    return {
      id,
      variant: 'info',
      message: t('app.webuiOutdated'),
      actions: [
        {
          label: t('app.webuiOutdatedReload'),
          variant: 'primary',
          onClick: () => window.location.reload(),
        },
      ],
      onDismiss: closable(id),
    };
  };

  const updateNotice = () => {
    const update = context.applicationUpdate;
    if (
      !update ||
      update.version_id === dismissedUpdate ||
      updateNoticeDismissed(update.version_id)
    ) {
      return null;
    }
    const notes = context.updateStatus?.notes;
    const main = context.updateStatus?.channel === 'main';
    const tag = main ? 'main-build' : 'v' + update.version;
    const label = t('app.whatsNew');
    return {
      id: 'application-update',
      variant: 'info',
      message: t('app.updateReady', {
        version: main ? update.label : update.version,
      }),
      actions: [
        notes?.length
          ? { label, onClick: () => context.openChangelog({ releases: notes }) }
          : { label, href: releasesUrl + '/tag/' + encodeURIComponent(tag) },
      ],
      onDismiss: () => {
        dismissUpdateNotice(update.version_id);
        dismissedUpdate = update.version_id;
      },
    };
  };

  const approvalNotice = () => {
    const requests = context.approvalRequests ?? [];
    if (!requests.length) return null;
    return {
      id: 'pending-approvals',
      variant: 'warn',
      message:
        requests.length === 1
          ? t('approvals.pendingOne')
          : t('approvals.pendingMany', { count: requests.length }),
      actions: [
        {
          label: t('approvals.review'),
          onClick: () => context.openSession(approvalRootTarget(requests[0])),
        },
      ],
    };
  };

  const list = $derived(
    [
      approvalNotice(),
      // A Desktop restart also loads the new WebUI, so it replaces the reload.
      context.restartOffered ? restartNotice() : reloadNotice(),
      updateNotice(),
      updated &&
        !context.restartOffered &&
        !context.webuiOutdated && {
          id: 'application-updated',
          variant: 'info',
          message: t('app.updatedTo', { version: updated.until }),
          actions: [
            {
              label: t('app.whatsNew'),
              onClick: () => context.openChangelog(updated),
            },
          ],
          onDismiss: () => {
            updated = null;
          },
        },
      context.extensionNotice,
    ].filter(Boolean),
  );

  return {
    get list() {
      return list;
    },
    connectionOpened: () => closed.clear(),
    sawVersion(version) {
      const previous = rememberRunningVersion(version);
      if (previous) updated = { after: previous, until: version };
      // Another tab can already have announced this release.
      else if (version && updated?.until !== version) updated = null;
    },
  };
}

// Offer a sign-in once per sign-out or expiry, outside the guide and dialog.
export function createClaudeCodeLogin({ setup, desktop }) {
  const claudeAuth = $derived(
    claudeCodeAuth(setup.settings?.providers?.items ?? []),
  );
  let claudeLoginOpen = $state(false);
  const openClaudeCodeLogin = () => (claudeLoginOpen = true);
  setContext(CLAUDE_CODE_LOGIN_CONTEXT, {
    nativeAvailable: () =>
      desktop.desktopCapabilities?.claudeCodeLogin === true,
    open: openClaudeCodeLogin,
  });
  let warnedClaudeExpiry = null;
  let reportedClaudeSignOut = false;
  let claudeNotice = null;

  $effect(() => {
    const auth = claudeAuth;
    const expiresAt = auth?.login_expires_at;
    const signedOut = claudeCodeLoginNeeded(auth);
    const suppressNotice = setup.onboardingActive || claudeLoginOpen;
    if (!auth || auth.connected === true) reportedClaudeSignOut = false;
    const noticeKey = signedOut ? 'signed-out' : expiresAt;
    let timer;
    function showLoginNotice() {
      const delay = claudeCodeWarningDelay(auth);
      if (
        claudeNotice &&
        (suppressNotice ||
          claudeNotice.key !== noticeKey ||
          (!signedOut && delay === null))
      ) {
        untrack(() => desktop.dismissAppToast(claudeNotice.id));
        claudeNotice = null;
      }
      if (suppressNotice) return;
      if (signedOut) {
        if (reportedClaudeSignOut) return;
        reportedClaudeSignOut = true;
      } else {
        if (delay === null || warnedClaudeExpiry === expiresAt) return;
        if (delay > 0) {
          timer = setTimeout(
            showLoginNotice,
            Math.min(delay, 24 * 60 * 60 * 1000),
          );
          return;
        }
        warnedClaudeExpiry = expiresAt;
      }
      const id = untrack(() =>
        desktop.showToast({
          title: signedOut
            ? describeClaudeCodeLogin(auth)
            : t('claudeCodeLogin.warningTitle'),
          message: signedOut ? '' : t('claudeCodeLogin.warningBody'),
          variant: 'warn',
          autoDismiss: false,
          actions: [
            {
              label: t('claudeCodeLogin.open'),
              onClick: openClaudeCodeLogin,
            },
          ],
        }),
      );
      claudeNotice = { key: noticeKey, id };
    }
    showLoginNotice();
    return () => clearTimeout(timer);
  });

  return {
    get auth() {
      return claudeAuth;
    },
    get isOpen() {
      return claudeLoginOpen;
    },
    close() {
      claudeLoginOpen = false;
    },
  };
}
