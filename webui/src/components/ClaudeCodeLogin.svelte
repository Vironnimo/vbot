<script>
  import { getContext, onDestroy } from 'svelte';
  import { getProviderConnectionStatus } from '$lib/api.js';
  import {
    CLAUDE_CODE_CONNECTION,
    CLAUDE_CODE_LOGIN_CONTEXT,
    CLAUDE_CODE_PROVIDER,
    claudeCodeLoginNeeded,
    claudeCodeWarningDelay,
    describeClaudeCodeLogin,
  } from '$lib/claudeCodeLogin.js';
  import { writeClipboardText } from '$lib/clipboard.js';
  import { formatDateTimeInApplicationZone } from '$lib/dateTimePrefs.svelte.js';
  import { startClaudeCodeLogin } from '$lib/desktopBridge.js';
  import { activeLocaleTag, t } from '$lib/i18n.js';
  import Button from './ui/Button.svelte';

  const POLL_INTERVAL_MS = 15_000;
  const POLL_WINDOW_MS = 5 * 60_000;
  const EXPIRY_WINDOW_MS = 3 * 24 * 60 * 60 * 1000;
  const request = new AbortController();
  const loginUi = getContext(CLAUDE_CODE_LOGIN_CONTEXT);

  let {
    auth = null,
    active = true,
    setup = false,
    showExpiryRange = false,
    beforeLaunch = null,
    onManualAction = null,
    checkConnection = ({ signal, recheckRejected }) =>
      getProviderConnectionStatus(
        CLAUDE_CODE_PROVIDER,
        CLAUDE_CODE_CONNECTION,
        {
          signal,
          recheckRejected,
        },
      ),
  } = $props();

  let result = $state.raw(null);
  let checking = $state(false);
  let launching = $state(false);
  let launched = $state(false);
  let launchFailed = $state(false);
  let optedIn = $state(false);
  let feedback = $state('');
  let copied = $state(false);

  const status = $derived(result?.against === auth ? result?.status : auth);
  const warning = $derived(claudeCodeWarningDelay(status) === 0);
  const expiryRange = $derived.by(() => {
    if (!showExpiryRange || !warning) return '';
    const latest = Date.parse(status.login_expires_at);
    const locale = activeLocaleTag();
    const options = { dateStyle: 'medium' };
    return t('claudeCodeLogin.expiryRange', {
      earliest: formatDateTimeInApplicationZone(
        latest - EXPIRY_WINDOW_MS,
        locale,
        options,
      ),
      latest: formatDateTimeInApplicationZone(latest, locale, options),
    });
  });
  const nativeAvailable = $derived(loginUi?.nativeAvailable() === true);
  const command = $derived(
    status?.login_command || auth?.login_command || 'claude auth login',
  );
  const needsSignIn = $derived(
    warning ||
      !status ||
      status.status === 'not_checked' ||
      claudeCodeLoginNeeded(status),
  );
  const showActions = $derived(setup || launched || needsSignIn);
  const ready = $derived(
    status?.connected === true &&
      status.status === 'ready' &&
      !warning &&
      !launched &&
      (!setup || result !== null),
  );
  const watch = $derived(
    active &&
      (!setup || optedIn) &&
      (launched || needsSignIn || (optedIn && status?.connected !== true)),
  );

  onDestroy(() => request.abort());

  async function check(reportFailure = false) {
    if (checking || launching) return;
    checking = true;
    if (reportFailure) feedback = '';
    const snapshot = auth;
    try {
      const next = await checkConnection({
        signal: request.signal,
        manual: reportFailure,
        recheckRejected: reportFailure && status?.status === 'auth_rejected',
      });
      if (request.signal.aborted || !next?.status) return;
      result = { against: snapshot, status: next };
      if (
        next.connected === true &&
        (claudeCodeWarningDelay(next) !== 0 ||
          next.login_expires_at !== snapshot?.login_expires_at)
      ) {
        feedback = '';
        launched = false;
        launchFailed = false;
        optedIn = false;
      }
    } catch (error) {
      if (!request.signal.aborted && reportFailure)
        feedback = setup ? error.message : t('claudeCodeLogin.checkFailed');
    } finally {
      checking = false;
    }
  }

  $effect(() => {
    if (!watch) return;
    const checkOnReturn = () => {
      if (document.visibilityState !== 'hidden') void check();
    };
    const interval = setInterval(checkOnReturn, POLL_INTERVAL_MS);
    const limit = setTimeout(() => clearInterval(interval), POLL_WINDOW_MS);
    window.addEventListener('focus', checkOnReturn);
    document.addEventListener('visibilitychange', checkOnReturn);
    return () => {
      clearInterval(interval);
      clearTimeout(limit);
      window.removeEventListener('focus', checkOnReturn);
      document.removeEventListener('visibilitychange', checkOnReturn);
    };
  });

  function checkNow() {
    onManualAction?.();
    optedIn = true;
    void check(true);
  }

  async function launch() {
    onManualAction?.();
    launching = true;
    feedback = '';
    try {
      await beforeLaunch?.();
    } catch (error) {
      if (!request.signal.aborted) feedback = error.message;
      launching = false;
      return;
    }
    try {
      if (request.signal.aborted) return;
      await startClaudeCodeLogin();
      if (request.signal.aborted) return;
      launched = true;
      optedIn = true;
    } catch {
      if (request.signal.aborted) return;
      launchFailed = true;
      feedback = t('claudeCodeLogin.launchFailed');
    } finally {
      launching = false;
    }
  }

  async function copyCommand() {
    try {
      await writeClipboardText(command);
      copied = true;
    } catch {
      feedback = t('claudeCodeLogin.copyFailed');
    }
  }
</script>

<div class="claude-code-login">
  {#if ready}
    <p role="status" class="claude-code-login__ready">
      <svg viewBox="0 0 16 16" width="16" height="16" aria-hidden="true">
        <path d="m3.5 8.5 3 3 6-7" />
      </svg>
      {t('claudeCodeLogin.ready')}
    </p>
  {:else if !setup || result}
    <p role="status">{describeClaudeCodeLogin(status)}</p>
  {/if}
  {#if warning}
    <p>
      {t('claudeCodeLogin.warningTitle')}. {t('claudeCodeLogin.warningBody')}
    </p>
  {/if}
  {#if expiryRange}
    <p>{expiryRange}</p>
  {/if}
  {#if launched}
    <p role="status">{t('claudeCodeLogin.launched')}</p>
  {/if}
  {#if feedback}
    <p role="status">{feedback}</p>
  {/if}
  {#if showActions && (!nativeAvailable || launchFailed)}
    <p>{t('claudeCodeLogin.manual')}</p>
    <div class="claude-code-login__actions">
      <code>{command}</code>
      <Button variant="tertiary" onClick={copyCommand}>
        {copied ? t('common.copied') : t('common.copy')}
      </Button>
    </div>
  {/if}
  <div class="claude-code-login__actions">
    {#if showActions && nativeAvailable && !launchFailed && !launched}
      <Button
        variant="primary"
        disabled={checking || launching}
        onClick={launch}
      >
        {t('claudeCodeLogin.launch')}
      </Button>
    {/if}
    <Button
      variant={ready
        ? 'tertiary'
        : setup && (!nativeAvailable || launchFailed)
          ? 'primary'
          : 'secondary'}
      disabled={checking || launching}
      onClick={checkNow}
    >
      {checking
        ? t('common.loading')
        : ready
          ? t('claudeCodeLogin.checkAgain')
          : setup
            ? t('settings.providers.external.checkLogin')
            : t('claudeCodeLogin.check')}
    </Button>
  </div>
</div>

<style>
  .claude-code-login {
    display: grid;
    gap: 8px;
  }

  .claude-code-login p {
    margin: 0;
  }

  .claude-code-login__ready {
    display: flex;
    align-items: center;
    gap: 8px;
    color: var(--text-hi);
    font-weight: 600;
  }

  .claude-code-login__ready svg {
    flex-shrink: 0;
    fill: none;
    stroke: var(--green);
    stroke-width: 2;
    stroke-linecap: round;
    stroke-linejoin: round;
  }

  .claude-code-login__actions {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: 8px;
    min-width: 0;
  }

  .claude-code-login code {
    overflow-wrap: anywhere;
    user-select: text;
  }
</style>
