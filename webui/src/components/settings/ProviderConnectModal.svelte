<script>
  import { onDestroy, untrack } from 'svelte';
  import Banner from '../ui/Banner.svelte';
  import Button from '../ui/Button.svelte';
  import FormField from '../ui/FormField.svelte';
  import Modal from '../ui/Modal.svelte';
  import TextField from '../ui/TextField.svelte';
  import PathField from '../ui/PathField.svelte';
  import ClaudeCodeLogin from '../ClaudeCodeLogin.svelte';
  import {
    connectProvider as connectProviderRequest,
    disconnectProvider as disconnectProviderRequest,
    getProviderConnectionStatus,
    setConnectionEnabled,
    setProviderKey,
    updateSettings,
  } from '$lib/api.js';
  import { t } from '$lib/i18n.js';
  import { setupConnectionChoices } from '$lib/onboarding.js';
  import { writeClipboardText } from '$lib/clipboard.js';
  import {
    DEFAULT_ACCOUNT_ID,
    isSharedOpenCodeConnection,
    describeSharedOpenCodeKey,
    deriveAccountCredentialKey,
    getAddableConnections,
    getPublicConnectionId,
    isValidAccountId,
    normalizeAccountId,
    describeExternalStatus,
  } from '$lib/settingsView.js';

  const noop = () => {};
  // A Provider list longer than this gets a search field.
  const PROVIDER_SEARCH_THRESHOLD = 6;

  let {
    providers = [],
    scopedProvider = null,
    scopedConnection = null,
    scopedAccount = null,
    // First-run setup uses the default Account and keeps storage details out of
    // the connection task. Provider management retains its full account form.
    setupMode = false,
    providerAuthEvent = null,
    connectProvider = null,
    disconnectProvider = null,
    onToast = noop,
    onCompleted = noop,
    onClose = noop,
  } = $props();

  function connectionChoices(provider) {
    return setupMode
      ? setupConnectionChoices(provider)
      : getAddableConnections(provider);
  }

  function initialConnection() {
    if (scopedConnection) {
      return scopedConnection;
    }
    if (scopedProvider) {
      const addable = connectionChoices(scopedProvider);
      if (addable.length === 1) {
        return addable[0];
      }
    }
    return null;
  }

  // Seeded once from the props at mount (untrack avoids a reactive read that
  // would only capture the initial value anyway — the modal is recreated per open).
  let selectedProvider = $state(untrack(() => scopedProvider) ?? null);
  let selectedConnection = $state(initialConnection());
  let executablePath = $state(
    untrack(() => scopedProvider?.executable_path ?? ''),
  );
  let apiKeyValue = $state('');
  let accountValue = $state(untrack(() => scopedAccount) ?? '');
  let saving = $state(false);
  let errorMessage = $state('');
  let keyCheck = $state('');
  let oauthData = $state(null);
  let oauthActive = $state(false);
  let activeOAuthAccount = $state(DEFAULT_ACCOUNT_ID);
  let copiedCode = $state(false);
  let providerQuery = $state('');
  let handledAuthEvent = null;
  let claudeEnrolled = false;
  let closed = false;
  onDestroy(() => {
    closed = true;
  });

  function finishClose() {
    if (closed) return;
    closed = true;
    onClose();
  }

  let accountFixed = $derived(scopedAccount !== null);
  let accountInvalid = $derived(
    accountValue.trim().length > 0 && !isValidAccountId(accountValue.trim()),
  );

  let step = $derived(
    !selectedProvider
      ? 'provider'
      : !selectedConnection
        ? 'method'
        : selectedConnection.type === 'api_key'
          ? 'api-key'
          : selectedConnection.type === 'none'
            ? 'keyless'
            : selectedConnection.type === 'external'
              ? 'external'
              : 'oauth',
  );
  let methodOptions = $derived(
    selectedProvider ? connectionChoices(selectedProvider) : [],
  );
  let canGoBack = $derived(computeCanGoBack(step));
  let filteredProviders = $derived(filterProviders(providers, providerQuery));
  let providerRange = $state(null);

  // Overlay scrollbars can disappear completely. Keep the visible range
  // beside Cancel so even a list ending on a whole row signals more choices.
  function showProviderRange(list) {
    function measure() {
      if (!list.clientHeight || list.scrollHeight <= list.clientHeight + 1) {
        providerRange = null;
        return;
      }
      const top = list.getBoundingClientRect().top + list.clientTop;
      const bottom = top + list.clientHeight;
      const rows = Array.from(list.children);
      // A sliver of the next row does not make its name readable.
      function middle(row) {
        const rect = row.getBoundingClientRect();
        return rect.top + rect.height / 2;
      }
      const first = rows.findIndex((row) => middle(row) >= top);
      const last = rows.findLastIndex((row) => middle(row) <= bottom);
      providerRange =
        first >= 0 && last >= first
          ? { first: first + 1, last: last + 1, total: rows.length }
          : null;
    }

    const observer =
      typeof ResizeObserver === 'function' ? new ResizeObserver(measure) : null;
    observer?.observe(list);
    list.addEventListener('scroll', measure, { passive: true });
    measure();
    return {
      update() {
        list.scrollTop = 0;
        measure();
      },
      destroy() {
        observer?.disconnect();
        list.removeEventListener('scroll', measure);
        providerRange = null;
      },
    };
  }
  // The step's one-line lead under the title.
  let stepDescription = $derived(describeStep(step));

  $effect(() => {
    if (providerAuthEvent && providerAuthEvent !== handledAuthEvent) {
      handledAuthEvent = providerAuthEvent;
      handleAuthEvent(providerAuthEvent);
    }
  });

  function providerName(provider) {
    return provider?.name ?? provider?.id ?? 'Provider';
  }

  function filterProviders(list, query) {
    const needle = query.trim().toLocaleLowerCase();
    if (!needle) {
      return list;
    }
    return list.filter((provider) =>
      [providerName(provider), provider.id, provider.base_url]
        .filter(Boolean)
        .some((value) => String(value).toLocaleLowerCase().includes(needle)),
    );
  }

  function describeStep(currentStep) {
    if (currentStep === 'provider') {
      return providers.length > 0
        ? t('settings.providers.add.chooseProvider')
        : '';
    }
    if (currentStep === 'method') {
      return t('settings.providers.add.chooseMethod', {
        provider: providerName(selectedProvider),
      });
    }
    if (currentStep === 'api-key') {
      if (setupMode) {
        return t('onboarding.connect.keyHelp');
      }
      // Several connections: name the one this key is for.
      return methodOptions.length > 1
        ? connectionMethodLabel(selectedConnection)
        : '';
    }
    if (currentStep === 'keyless') {
      return t('settings.providers.add.localIntro');
    }
    if (currentStep === 'external') {
      if (selectedProvider.id === 'claude-agent') return '';
      return t('settings.providers.external.setupHelp', {
        provider: providerName(selectedProvider),
      });
    }
    return oauthActive
      ? ''
      : t('settings.providers.add.oauthIntro', {
          provider: providerName(selectedProvider),
        });
  }

  function computeCanGoBack(currentStep) {
    if (saving || oauthActive) {
      return false;
    }
    if (currentStep === 'method') {
      return !scopedProvider;
    }
    if (
      currentStep === 'api-key' ||
      currentStep === 'keyless' ||
      currentStep === 'external' ||
      currentStep === 'oauth'
    ) {
      if (scopedConnection) {
        return false;
      }
      return methodOptions.length > 1 || !scopedProvider;
    }
    return false;
  }

  function chooseProvider(provider) {
    selectedProvider = provider;
    executablePath = provider.executable_path ?? '';
    errorMessage = '';
    const addable = connectionChoices(provider);
    if (addable.length === 1) {
      selectedConnection = addable[0];
    }
  }

  function chooseConnection(connection) {
    selectedConnection = connection;
    errorMessage = '';
  }

  function effectiveAccount() {
    return scopedAccount ?? normalizeAccountId(accountValue);
  }

  function goBack() {
    keyCheck = '';
    errorMessage = '';
    apiKeyValue = '';
    if (!accountFixed) {
      accountValue = '';
    }
    if (selectedConnection && methodOptions.length > 1) {
      selectedConnection = null;
      return;
    }
    selectedConnection = null;
    if (!scopedProvider) {
      selectedProvider = null;
    }
  }

  function close() {
    if (saving) {
      return;
    }
    if (keyCheck === 'verified' || keyCheck === 'saved') {
      void completeKey();
      return;
    }
    if (oauthActive) {
      void cancelOAuthFlow();
    }
    finishClose();
  }

  async function submitApiKey(event, verify = true) {
    event.preventDefault();

    const value = apiKeyValue.trim();
    if (!value || saving || accountInvalid) {
      return;
    }

    saving = true;
    errorMessage = '';

    try {
      const result = await setProviderKey({
        provider_id: selectedProvider.id,
        connection_id: getPublicConnectionId(selectedConnection),
        account: effectiveAccount(),
        value,
        ...(verify ? { verify: true } : {}),
      });
      if (closed) return;
      keyCheck = verify ? result?.verification || 'unavailable' : 'saved';
      if (keyCheck === 'verified' || keyCheck === 'saved') {
        apiKeyValue = '';
      } else if (keyCheck === 'rejected') {
        errorMessage = t('settings.providers.add.keyRejected');
      } else if (keyCheck === 'overridden') {
        errorMessage = t('settings.providers.add.keyOverridden');
      } else if (keyCheck === 'unsupported') {
        errorMessage = t('settings.providers.add.keyUnsupported');
      } else {
        errorMessage = t('settings.providers.add.keyUnavailable');
      }
    } catch (error) {
      errorMessage = `${t('settings.providers.add.keyError')} ${error.message}`;
    } finally {
      saving = false;
    }
  }

  async function completeKey() {
    if (saving || closed) return;
    saving = true;
    try {
      await onCompleted();
    } catch (error) {
      onToast({
        title: t('settings.loadError'),
        message: error.message,
        variant: 'error',
      });
    } finally {
      saving = false;
      finishClose();
    }
  }

  async function addKeylessProvider() {
    if (saving) {
      return;
    }

    saving = true;
    errorMessage = '';
    try {
      const result = await setConnectionEnabled({
        provider_id: selectedProvider.id,
        connection_id: getPublicConnectionId(selectedConnection),
        enabled: true,
      });
      onToast({
        title:
          result?.reachable === false
            ? t('settings.providers.add.localUnreachable', {
                provider: providerName(selectedProvider),
              })
            : t('settings.providers.add.localSuccess', {
                provider: providerName(selectedProvider),
              }),
        variant: result?.reachable === false ? 'warn' : 'success',
      });
      await onCompleted();
      finishClose();
    } catch (error) {
      errorMessage = `${t('settings.providers.add.localError')} ${error.message}`;
    } finally {
      saving = false;
    }
  }

  async function startOAuthFlow() {
    if (oauthActive || accountInvalid) {
      return;
    }

    errorMessage = '';
    copiedCode = false;
    oauthActive = true;
    activeOAuthAccount = effectiveAccount();
    oauthData = null;

    try {
      const response = await callConnectProvider(
        selectedProvider.id,
        getPublicConnectionId(selectedConnection),
        activeOAuthAccount,
      );
      oauthData = response?.user_code ? response : null;
    } catch (error) {
      oauthActive = false;
      errorMessage = `${t('settings.providers.connectError')} ${error.message}`;
    }
  }

  async function saveClaudeExecutable() {
    const previous = selectedProvider.executable_path ?? '';
    const path = executablePath.trim();
    if (path === previous) return;
    saving = true;
    try {
      await updateSettings({
        providers: { claude_agent: { executable_path: path } },
        base: { providers: { claude_agent: { executable_path: previous } } },
      });
      selectedProvider = { ...selectedProvider, executable_path: path };
    } finally {
      saving = false;
    }
  }

  async function applyExternalEnrollment(result) {
    if (closed) return;
    // Settings refreshes after enrollment, even when login needs a retry.
    // In setup, completion closes the dialog and advances to the Model step.
    if (!setupMode || result?.connected === true) await onCompleted();
    if (closed || result?.connected !== true) return;
    onToast({
      title: t('settings.providers.device_flow.success_toast', {
        provider: providerName(selectedProvider),
      }),
      variant: 'success',
    });
    finishClose();
  }

  async function checkClaudeConnection({ signal, manual, recheckRejected }) {
    if (manual) await saveClaudeExecutable();
    if (closed || signal.aborted) return null;
    const providerId = selectedProvider.id;
    const connectionId = getPublicConnectionId(selectedConnection);
    if (!claudeEnrolled && !(setupMode && selectedConnection.added)) {
      const result = await callConnectProvider(
        providerId,
        connectionId,
        DEFAULT_ACCOUNT_ID,
      );
      claudeEnrolled = true;
      await applyExternalEnrollment(result);
      return result;
    }
    const result = await getProviderConnectionStatus(providerId, connectionId, {
      signal,
      recheckRejected,
    });
    if (result?.connected === true) await applyExternalEnrollment(result);
    return result;
  }

  async function connectExternalProvider() {
    if (saving) return;
    saving = true;
    errorMessage = '';
    try {
      const result = await callConnectProvider(
        selectedProvider.id,
        getPublicConnectionId(selectedConnection),
        DEFAULT_ACCOUNT_ID,
      );
      await applyExternalEnrollment(result);
      if (!closed && result?.connected !== true) {
        errorMessage = describeExternalStatus(selectedProvider, result?.status);
      }
    } catch (error) {
      if (!closed) errorMessage = error.message;
    } finally {
      saving = false;
    }
  }

  async function cancelOAuthFlow() {
    try {
      await callDisconnectProvider(
        selectedProvider.id,
        getPublicConnectionId(selectedConnection),
        activeOAuthAccount,
      );
    } catch {
      // Cancelling a pending flow is best-effort; the dialog closes anyway.
    }
    oauthActive = false;
    oauthData = null;
    copiedCode = false;
  }

  function handleAuthEvent(event) {
    const payload = event.payload ?? event;
    if (
      !oauthActive ||
      !selectedProvider ||
      !selectedConnection ||
      payload.provider_id !== selectedProvider.id ||
      payload.connection_id !== getPublicConnectionId(selectedConnection) ||
      payload.account !== activeOAuthAccount
    ) {
      return;
    }

    if (payload.success === true) {
      completeOAuthFlow();
      return;
    }

    oauthActive = false;
    oauthData = null;
    errorMessage = t('settings.providers.device_flow.error_toast');
  }

  async function completeOAuthFlow() {
    oauthActive = false;
    oauthData = null;
    onToast({
      title: t('settings.providers.device_flow.success_toast', {
        provider: providerName(selectedProvider),
      }),
      variant: 'success',
    });
    try {
      await onCompleted();
      finishClose();
    } catch (error) {
      if (!closed)
        errorMessage = `${t('settings.providers.connectError')} ${error.message}`;
    }
  }

  async function copyUserCode() {
    const userCode = oauthData?.user_code;
    if (!userCode) {
      return;
    }

    try {
      await writeClipboardText(userCode);
      copiedCode = true;
      onToast({
        title: t('settings.providers.device_flow.copy_success'),
        variant: 'success',
      });
    } catch {
      onToast({
        title: t('settings.providers.device_flow.copy_error'),
        variant: 'error',
      });
    }
  }

  async function callConnectProvider(providerId, connectionId, account) {
    if (typeof connectProvider === 'function') {
      return connectProvider(providerId, connectionId, account);
    }

    return connectProviderRequest(providerId, connectionId, account);
  }

  async function callDisconnectProvider(providerId, connectionId, account) {
    if (typeof disconnectProvider === 'function') {
      return disconnectProvider(providerId, connectionId, account);
    }

    return disconnectProviderRequest(providerId, connectionId, account);
  }

  // A connection's own name ("Kimi Code API Key (Subscription)") tells
  // several connections of one kind apart; the kind is the fallback.
  function connectionMethodLabel(connection) {
    if (connection.label) {
      return connection.label;
    }
    if (connection.type === 'api_key') {
      return t('settings.providers.add.methodApiKey');
    }
    if (connection.type === 'none') {
      return t('settings.providers.add.methodLocal');
    }
    return t('settings.providers.add.methodOAuth');
  }

  function connectionMethodDescription(connection) {
    if (connection.type === 'external') {
      return t('settings.providers.external.setupHelp', {
        provider: providerName(selectedProvider),
      });
    }
    if (setupMode) {
      if (connection.type === 'api_key') {
        return t('onboarding.connect.apiKeyDescription');
      }
      if (connection.type === 'none') {
        return t('onboarding.connect.localDescription');
      }
      return t('onboarding.connect.signInDescription');
    }
    if (connection.type === 'api_key') {
      return t('settings.providers.add.methodApiKeyDescription');
    }
    if (connection.type === 'none') {
      return t('settings.providers.add.methodLocalDescription');
    }
    return t('settings.providers.add.methodOAuthDescription');
  }
</script>

{#snippet accountField(fieldDisabled)}
  <FormField
    controlId="provider-account-name"
    label={t('settings.providers.accounts.nameLabel')}
    help={!accountInvalid && !accountFixed
      ? t('settings.providers.accounts.nameHint')
      : ''}
    error={accountInvalid ? t('settings.providers.accounts.invalidId') : ''}
  >
    {#snippet children(field)}
      <TextField
        id={field.controlId}
        autocomplete="off"
        placeholder={DEFAULT_ACCOUNT_ID}
        value={accountValue}
        invalid={field.invalid}
        aria-describedby={field.describedBy}
        disabled={fieldDisabled || accountFixed}
        onInput={(next) => {
          accountValue = next;
          keyCheck = '';
          errorMessage = '';
        }}
      />
    {/snippet}
  </FormField>
{/snippet}

{#snippet pickChevron()}
  <span class="disclosure-chevron provider-pick-item__go" aria-hidden="true"
  ></span>
{/snippet}

<Modal
  title={selectedProvider
    ? t('settings.providers.device_flow.title', {
        provider: providerName(selectedProvider),
      })
    : t('settings.providers.add.title')}
  description={keyCheck === 'verified' || keyCheck === 'saved'
    ? ''
    : stepDescription}
  labelledById="provider-connect-modal-title"
  class={setupMode
    ? 'provider-connect-modal provider-connect-modal--setup'
    : 'provider-connect-modal'}
  closeDisabled={saving}
  onClose={close}
>
  {#snippet body()}
    <div class="modal-body provider-connect-modal__body">
      {#if keyCheck === 'verified' || keyCheck === 'saved'}
        <Banner
          variant={keyCheck === 'verified' ? 'success' : 'warn'}
          role="status"
        >
          {keyCheck === 'verified'
            ? t('settings.providers.add.keyVerified', {
                provider: providerName(selectedProvider),
              })
            : t('settings.providers.add.keySavedUnchecked')}
        </Banner>
      {:else if step === 'provider'}
        {#if providers.length === 0}
          <p>{t('settings.providers.add.allConnected')}</p>
        {:else}
          {#if providers.length > PROVIDER_SEARCH_THRESHOLD}
            <TextField
              id="provider-connect-search"
              type="search"
              autocomplete="off"
              value={providerQuery}
              placeholder={t('settings.providers.add.search')}
              ariaLabel={t('settings.providers.add.search')}
              onInput={(next) => (providerQuery = next)}
            />
          {/if}
          {#if filteredProviders.length === 0}
            <p class="provider-connect-modal__empty">
              {t('settings.providers.add.noMatch', {
                query: providerQuery.trim(),
              })}
            </p>
          {:else}
            <div
              class="provider-pick-list"
              role="list"
              use:showProviderRange={filteredProviders}
            >
              {#each filteredProviders as provider (provider.id)}
                <div role="listitem">
                  <button
                    type="button"
                    class="provider-pick-item"
                    onclick={() => chooseProvider(provider)}
                  >
                    <span class="provider-pick-item__text">
                      <span class="provider-pick-item__name">
                        {providerName(provider)}
                      </span>
                      {#if provider.base_url}
                        <span
                          class="provider-pick-item__detail provider-pick-item__detail--code"
                        >
                          {provider.base_url}
                        </span>
                      {/if}
                    </span>
                    {@render pickChevron()}
                  </button>
                </div>
              {/each}
            </div>
          {/if}
        {/if}
      {:else if step === 'method'}
        <div class="provider-pick-list" role="list">
          {#each methodOptions as connection (connection.id)}
            <div role="listitem">
              <button
                type="button"
                class="provider-pick-item"
                onclick={() => chooseConnection(connection)}
              >
                <span class="provider-pick-item__text">
                  <span class="provider-pick-item__name">
                    {connectionMethodLabel(connection)}
                  </span>
                  <span class="provider-pick-item__detail">
                    {connectionMethodDescription(connection)}
                  </span>
                </span>
                {@render pickChevron()}
              </button>
            </div>
          {/each}
        </div>
      {:else if step === 'api-key'}
        <!-- The form takes no box of its own, so its fields follow the
             dialog body's rhythm. -->
        <form
          id="provider-connect-key-form"
          class="provider-connect-modal__form"
          onsubmit={submitApiKey}
        >
          {#if setupMode && selectedProvider.id === 'openrouter'}
            <a
              class="device-flow-link"
              href="https://openrouter.ai/settings/keys"
              target="_blank"
              rel="noreferrer"
            >
              {t('onboarding.connect.openrouterKeys')}
            </a>
          {/if}
          {#if isSharedOpenCodeConnection(selectedConnection)}
            <p class="provider-connect-modal__note" role="note">
              {describeSharedOpenCodeKey()}
            </p>
          {/if}
          <FormField
            controlId="provider-api-key"
            label={t('settings.providers.add.apiKeyLabel')}
            help={!setupMode && selectedConnection.credential_key
              ? t('settings.providers.add.apiKeyHint', {
                  credentialKey: deriveAccountCredentialKey(
                    selectedConnection.credential_key,
                    effectiveAccount(),
                  ),
                })
              : ''}
          >
            {#snippet children(field)}
              <TextField
                id={field.controlId}
                type="password"
                autocomplete="off"
                placeholder={t('settings.providers.add.apiKeyPlaceholder')}
                value={apiKeyValue}
                disabled={saving}
                aria-describedby={field.describedBy}
                onInput={(next) => {
                  apiKeyValue = next;
                  keyCheck = '';
                  errorMessage = '';
                }}
              />
            {/snippet}
          </FormField>
          {#if !setupMode}{@render accountField(saving)}{/if}
        </form>
      {:else if step === 'external'}
        {#if selectedProvider.id === 'claude-agent'}
          <FormField
            controlId="claude-executable-connect"
            label={t('settings.providers.claudeAgent.executable')}
            help={t('settings.providers.claudeAgent.executableHelp')}
          >
            {#snippet children(field)}
              <PathField
                id={field.controlId}
                aria-describedby={field.describedBy}
                mode="file"
                value={executablePath}
                onInput={(value) => (executablePath = value)}
                disabled={saving}
                ariaLabel={t('settings.providers.claudeAgent.executable')}
                placeholder={t(
                  'settings.providers.claudeAgent.executablePlaceholder',
                )}
              />
            {/snippet}
          </FormField>
          <ClaudeCodeLogin
            setup
            auth={selectedConnection.external_auth}
            beforeLaunch={saveClaudeExecutable}
            checkConnection={checkClaudeConnection}
          />
        {:else if selectedConnection.setup_command}
          <code class="device-flow-code"
            >{selectedConnection.setup_command}</code
          >
        {/if}
        {#if selectedConnection.setup_url}
          <a
            class="device-flow-link"
            href={selectedConnection.setup_url}
            target="_blank"
            rel="noreferrer"
          >
            {t('settings.providers.external.installGuide')}
          </a>
        {/if}
      {:else if step === 'oauth'}
        {#if oauthActive && oauthData}
          <p class="device-flow-instructions">
            {t('settings.providers.device_flow.instructions')}
          </p>
          <div class="device-flow-code-row">
            <code class="device-flow-code">{oauthData.user_code}</code>
            <Button
              variant="secondary"
              class="device-flow-copy"
              ariaLabel={t('settings.providers.device_flow.copy_aria', {
                code: oauthData.user_code,
              })}
              onClick={copyUserCode}
            >
              {copiedCode
                ? t('settings.providers.device_flow.copied')
                : t('common.copy')}
            </Button>
          </div>
          <a
            class="device-flow-link"
            href={oauthData.verification_uri}
            target="_blank"
            rel="noreferrer"
          >
            {oauthData.verification_uri}
          </a>
          <div class="device-flow-waiting" aria-live="polite">
            <span class="s-inline-spinner" aria-hidden="true"></span>
            <span>
              {t('settings.providers.device_flow.waiting', {
                provider: providerName(selectedProvider),
              })}
            </span>
          </div>
        {:else if oauthActive}
          <div class="device-flow-waiting" aria-live="polite">
            <span class="s-inline-spinner" aria-hidden="true"></span>
            <span>
              {t('settings.providers.device_flow.waiting', {
                provider: providerName(selectedProvider),
              })}
            </span>
          </div>
        {:else if !setupMode}
          {@render accountField(false)}
        {/if}
      {/if}

      {#if errorMessage}
        <Banner variant="error" role="alert">{errorMessage}</Banner>
      {/if}
    </div>
  {/snippet}

  {#snippet footer()}
    {#if keyCheck === 'verified' || keyCheck === 'saved'}
      <Button variant="primary" disabled={saving} onClick={completeKey}
        >{setupMode ? t('common.next') : t('common.close')}</Button
      >
    {:else}
      {#if step === 'provider' && providerRange}
        <span class="modal-footer__start">
          {t('settings.providers.add.visibleRange', {
            first: providerRange.first,
            last: providerRange.last,
            total: providerRange.total,
          })}
        </span>
      {:else if canGoBack}
        <div class="modal-footer__start">
          <Button variant="tertiary" disabled={saving} onClick={goBack}>
            {t('common.back')}
          </Button>
        </div>
      {/if}
      <Button variant="secondary" disabled={saving} onClick={close}>
        {t('common.cancel')}
      </Button>
      {#if step === 'api-key'}
        {#if keyCheck === 'unsupported' || keyCheck === 'unavailable'}
          <Button
            variant="secondary"
            disabled={saving || accountInvalid}
            onClick={(event) => submitApiKey(event, false)}
            >{t('settings.providers.add.saveUnchecked')}</Button
          >
        {/if}
        <Button
          type="submit"
          form="provider-connect-key-form"
          variant="primary"
          disabled={saving || apiKeyValue.trim().length === 0 || accountInvalid}
        >
          {saving
            ? t('settings.providers.add.checkingKey')
            : t('settings.providers.add.saveKey')}
        </Button>
      {:else if step === 'keyless'}
        <Button
          variant="primary"
          disabled={saving}
          onClick={addKeylessProvider}
        >
          {saving
            ? t('common.saving')
            : t('settings.providers.add.localSubmit')}
        </Button>
      {:else if step === 'external' && selectedProvider.id !== 'claude-agent'}
        <Button
          variant="primary"
          disabled={saving}
          onClick={connectExternalProvider}
        >
          {saving
            ? t('common.loading')
            : t('settings.providers.external.checkLogin')}
        </Button>
      {:else if step === 'oauth' && !oauthActive}
        <Button
          variant="primary"
          disabled={accountInvalid}
          onClick={startOAuthFlow}
        >
          {t('settings.providers.connect')}
        </Button>
      {/if}
    {/if}
  {/snippet}
</Modal>
