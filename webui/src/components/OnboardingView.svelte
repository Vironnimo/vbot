<script>
  import '../styles/settings.css';
  import '$lib/i18n/installViews.js';
  import { onMount, tick, untrack } from 'svelte';
  import brandMark from '../assets/vbot-mark.webp?inline';

  import { getSettings, getSetup, updateSetup, finishSetup } from '$lib/api.js';
  import { t } from '$lib/i18n.js';
  import { useAutosaveContext } from '$lib/autosave.js';
  import { useNavigation } from '$lib/navigation.svelte.js';
  import {
    CORE_ONBOARDING_STEPS,
    ONBOARDING_TARGET_AGENT_ID,
    connectedProviderId,
  } from '$lib/onboarding.js';
  import { createOnboardingModel } from './onboarding/model.svelte.js';

  import ProviderConnectModal from './settings/ProviderConnectModal.svelte';
  import OnboardingProviders from './OnboardingProviders.svelte';
  import OnboardingComponents from './OnboardingComponents.svelte';
  import OnboardingServices from './OnboardingServices.svelte';
  import ModelPicker from './ModelPicker.svelte';
  import SearchableDropdown from './SearchableDropdown.svelte';
  import Banner from './ui/Banner.svelte';
  import Button from './ui/Button.svelte';
  import EmptyState from './ui/EmptyState.svelte';
  import '../styles/onboarding.css';

  const noop = () => {};
  let {
    targetAgentId = ONBOARDING_TARGET_AGENT_ID,
    initialSetup = null,
    onSetupChange = noop,
    providerAuthEvent = null,
    modelsRefreshToken = 0,
    onComplete = noop,
    onDismiss = noop,
    onToast = noop,
  } = $props();

  let disposed = false;
  let settingsRequest = 0;
  let settingsRead = null;
  let setupRevision = 0;
  let lastModelsRefreshToken = null;
  let settings = $state(null);
  let loadingSettings = $state(true);
  let settingsError = $state('');
  let step = $state('provider');
  let activeAgentId = $state('');
  let setupReadError = $state('');
  let setupError = $state('');
  let transitioning = $state(false);
  let pendingLeave = null;
  let observedSetup = null;
  let pendingSharedSetup = $state(null);
  let attemptedSetupRevision = -1;
  let fieldFocused = $state(false);
  const autosave = useAutosaveContext();
  const coreStepIds = CORE_ONBOARDING_STEPS;
  const stepIds = ['provider', 'model', 'components', 'services'];
  let stepHeading = $state();
  let modalScope = $state(null);
  let hadProviderBeforeConnect = false;
  let connectionRevision = $state(0);
  const model = createOnboardingModel({
    get settings() {
      return settings;
    },
    get settingsReady() {
      return !settingsError && !loadingSettings;
    },
    get agentId() {
      return activeAgentId || targetAgentId;
    },
  });
  const usableProviders = $derived(model.usableProviders);
  const connectedProvider = $derived(model.connectedProvider);
  const activeProvider = $derived(model.activeProvider);
  const modelsBusy = $derived(loadingSettings || model.loading);
  let canStart = $derived(model.canSave && !model.assigning && !transitioning);

  onMount(() => {
    void loadSettings();
    if (!initialSetup) void loadInitialSetup();
    return () => {
      disposed = true;
      settingsRequest += 1;
    };
  });

  $effect(() => {
    const shared = initialSetup;
    if (!shared || shared === observedSetup) return;
    observedSetup = shared;
    setupRevision += 1;
    setupReadError = '';
    untrack(() => {
      pendingSharedSetup = shared;
    });
  });

  $effect(() => {
    if (
      !pendingSharedSetup ||
      transitioning ||
      autosave.saving ||
      autosave.prompt ||
      model.assigning ||
      modalScope ||
      fieldFocused
    )
      return;
    const shared = pendingSharedSetup;
    // Closing a failed flush keeps the editor open. Resume the shared step
    // only once its draft is clean, without reopening the same prompt.
    if (attemptedSetupRevision === setupRevision && autosave.hasChanges())
      return;
    untrack(() => {
      const revision = setupRevision;
      attemptedSetupRevision = revision;
      const apply = () => {
        if (disposed || revision !== setupRevision) return;
        pendingSharedSetup = null;
        applySetup(shared.step, shared.agent_id || targetAgentId);
      };
      // A step change from another client can also replace an editor.
      if (step === shared.step) apply();
      else void autosave.requestTransition(apply);
    });
  });

  function applySetup(next, agentId) {
    setupReadError = '';
    const changedAgent = agentId !== (activeAgentId || targetAgentId);
    if (changedAgent) model.resetTarget();
    activeAgentId = agentId;
    if (!stepIds.includes(next) || (next === step && !changedAgent)) return;
    step = next;
    if (step === 'model') void model.load();
  }

  function reflectFocus() {
    queueMicrotask(() => {
      if (!disposed)
        fieldFocused = Boolean(
          document.activeElement?.matches(
            'input, textarea, select, [role="combobox"]',
          ),
        );
    });
  }

  $effect(() => {
    if (lastModelsRefreshToken === null) {
      lastModelsRefreshToken = modelsRefreshToken;
    } else if (modelsRefreshToken !== lastModelsRefreshToken) {
      lastModelsRefreshToken = modelsRefreshToken;
      untrack(() => void reflectResourceChange());
    }
  });

  async function loadInitialSetup() {
    const request = ++setupRevision;
    setupReadError = '';
    const isCurrent = () =>
      !disposed && !initialSetup && request === setupRevision;
    try {
      const state = await getSetup();
      if (isCurrent()) pendingSharedSetup = state;
    } catch (error) {
      if (isCurrent()) setupReadError = error.message;
    }
  }

  function stepLabel(id) {
    if (id === 'provider') return t('onboarding.progress.service');
    return t('onboarding.progress.model');
  }

  function isStepComplete(id) {
    if (id === 'provider') {
      return usableProviders.length > 0 && step !== 'provider';
    }
    if (id === 'model') {
      return (
        Boolean(model.selectedOption) &&
        (step === 'components' || step === 'services')
      );
    }
    return false;
  }

  function stepTitle() {
    if (step === 'provider') return t('onboarding.step.service.title');
    if (step === 'model') return t('onboarding.step.model.title');
    if (step === 'components') return t('onboarding.step.components.title');
    return t('onboarding.step.services.title');
  }

  function stepDescription() {
    if (step === 'provider') return t('onboarding.step.service.subtitle');
    if (step === 'model') return t('onboarding.step.model.subtitle');
    if (step === 'components') return t('onboarding.step.components.subtitle');
    return t('onboarding.step.services.subtitle');
  }

  async function moveToStep(next) {
    if (transitioning || model.assigning || disposed) return false;
    return autosave.requestTransition(async () => {
      transitioning = true;
      setupError = '';
      try {
        if (
          step === 'model' &&
          next !== 'provider' &&
          model.canSave &&
          !(await model.save())
        )
          return false;
        const result = await updateSetup(next);
        if (disposed) return false;
        setupRevision += 1;
        pendingSharedSetup = null;
        applySetup(next, result.agent_id || targetAgentId);
        onSetupChange(result);
        void focusStep();
        return true;
      } catch (error) {
        if (!disposed) setupError = error.message;
        return false;
      } finally {
        if (!disposed) {
          transitioning = false;
          if (pendingLeave) {
            const leave = pendingLeave;
            pendingLeave = null;
            void finish(leave, { saveSelection: false });
          }
        }
      }
    });
  }

  // Main-menu navigation also replaces the editors. Keep the destination
  // inside the autosave transition so Retry can resume it.
  export function leaveFor(open) {
    const leave = () => {
      onDismiss();
      return open();
    };
    // A step write must settle first. An in-flight finish can use the new
    // destination directly instead of finishing twice or opening Chat.
    if (transitioning) {
      pendingLeave = leave;
      return;
    }
    return finish(leave, { saveSelection: false });
  }

  async function finish(callback = onDismiss, { saveSelection = true } = {}) {
    if (transitioning || model.assigning || disposed) return;
    return autosave.requestTransition(async () => {
      transitioning = true;
      setupError = '';
      try {
        if (
          saveSelection &&
          step === 'model' &&
          model.canSave &&
          !(await model.save()) &&
          !pendingLeave
        )
          return false;
        const result = await finishSetup();
        if (disposed) return false;
        setupRevision += 1;
        pendingSharedSetup = null;
        onSetupChange(result);
        return (pendingLeave ?? callback)() ?? true;
      } catch (error) {
        if (!disposed) setupError = error.message;
        return false;
      } finally {
        pendingLeave = null;
        if (!disposed) transitioning = false;
      }
    });
  }

  function loadSettings() {
    settingsRead = readSettings();
    return settingsRead;
  }

  // A read that a newer one replaced returns nothing. Wait for the newest.
  async function reloadSettings() {
    void loadSettings();
    let read;
    do {
      read = settingsRead;
      await read;
    } while (read !== settingsRead);
  }

  async function readSettings() {
    const request = ++settingsRequest;
    loadingSettings = true;
    settingsError = '';
    try {
      const result = await getSettings();
      if (disposed || request !== settingsRequest) return null;
      settings = result;
      return result;
    } catch (error) {
      if (!disposed && request === settingsRequest) {
        settingsError = `${t('onboarding.service.loadError')} ${error.message}`;
      }
      return null;
    } finally {
      if (!disposed && request === settingsRequest) loadingSettings = false;
    }
  }

  async function reflectResourceChange() {
    model.invalidate();
    const result = await loadSettings();
    if (!result || modalScope) return;
    if (step === 'model') void model.load();
  }

  function providerName(provider) {
    return provider?.name ?? provider?.id ?? t('onboarding.provider');
  }

  async function focusStep() {
    await tick();
    if (!disposed) stepHeading?.focus();
  }

  function goToServiceStep() {
    void moveToStep('provider');
  }

  // The wizard covers every view: Back returns to its first step, and from
  // there sets the wizard aside like dismissing it.
  const navigation = useNavigation();
  $effect(() =>
    navigation?.registerLayer({
      close: () =>
        step === 'provider'
          ? finish()
          : moveToStep(stepIds[stepIds.indexOf(step) - 1]),
    }),
  );

  function goToModelStep() {
    if (disposed || !connectedProvider || loadingSettings || settingsError)
      return;
    void moveToStep('model');
  }

  async function handleConnected() {
    const hadConnectedBefore = hadProviderBeforeConnect;
    const scope = modalScope;
    const providerId = scope?.scopedProvider?.id ?? '';
    // The server also announces the new credential, which reads Settings again.
    await reloadSettings();
    if (disposed || modalScope !== scope) return;
    if (providerId) model.selectProvider(providerId);
    modalScope = null;
    connectionRevision += 1;
    void model.refresh();
    if (!hadConnectedBefore && connectedProviderId(settings, providerId)) {
      void moveToStep('model');
    }
  }

  async function retryModels() {
    await loadSettings();
    if (!disposed) void model.refresh();
  }
</script>

{#snippet arrow()}
  <svg
    viewBox="0 0 24 24"
    width="18"
    height="18"
    fill="none"
    stroke="currentColor"
    stroke-width="1.6"
    aria-hidden="true"><path d="M5 12h14m-5-5 5 5-5 5" /></svg
  >
{/snippet}
{#snippet check()}
  <svg
    viewBox="0 0 24 24"
    width="18"
    height="18"
    fill="none"
    stroke="currentColor"
    stroke-width="1.8"
    aria-hidden="true"><path d="m5 12 4 4L19 6" /></svg
  >
{/snippet}

<section
  class="view onboarding-view active"
  aria-labelledby="onboarding-title"
  onfocusin={reflectFocus}
  onfocusout={reflectFocus}
>
  <div class="onboarding-scroll">
    <div class="onboarding-layout">
      <header class="onboarding-overview">
        <div class="onboarding-brand">
          <img src={brandMark} alt="" width="44" height="32" />
          <h2 id="onboarding-title">{t('onboarding.title')}</h2>
        </div>
        <Button
          variant="tertiary"
          disabled={model.assigning || transitioning}
          onClick={() => finish()}
        >
          {t('onboarding.dismiss')}
        </Button>
      </header>

      <nav aria-label={t('onboarding.progress')}>
        <ol class="onboarding-progress">
          {#each coreStepIds as id, index (id)}
            <li class:current={step === id} class:complete={isStepComplete(id)}>
              <button
                type="button"
                aria-current={step === id ? 'step' : undefined}
                disabled={step === id ||
                  model.assigning ||
                  transitioning ||
                  (id === 'model' && !connectedProvider)}
                onclick={() =>
                  id === 'model' ? goToModelStep() : moveToStep(id)}
              >
                <span class="onboarding-step-number" aria-hidden="true"
                  >{index + 1}</span
                >
                <span>{stepLabel(id)}</span>
              </button>
            </li>
          {/each}
          {#if step === 'components' || step === 'services'}
            <li class="current" aria-current="step">
              <span>{t('onboarding.optional.badge')}</span>
            </li>
          {/if}
        </ol>
      </nav>

      <div
        class="onboarding-panel"
        inert={transitioning && (step === 'components' || step === 'services')}
      >
        <header class="onboarding-step-header">
          <h3
            class="onboarding-step-title"
            bind:this={stepHeading}
            tabindex="-1"
          >
            {stepTitle()}
          </h3>
          <p class="onboarding-step-subtitle">
            {stepDescription()}
          </p>
        </header>

        {#if setupError}<Banner variant="error" role="alert"
            >{setupError}</Banner
          >{/if}

        {#if setupReadError}
          <Banner variant="error" role="alert">
            {setupReadError}
            <Button
              variant="secondary"
              disabled={transitioning}
              onClick={loadInitialSetup}>{t('onboarding.retry')}</Button
            >
          </Banner>
        {/if}

        {#if settingsError}
          <Banner variant="error" role="alert">
            {settingsError}
            <Button
              variant="secondary"
              disabled={loadingSettings}
              onClick={step === 'provider' ? loadSettings : retryModels}
              >{t('onboarding.retry')}</Button
            >
          </Banner>
        {/if}

        {#if step === 'provider'}
          {#if loadingSettings && !settings}
            <p class="onboarding-loading" role="status">
              <span class="s-inline-spinner" aria-hidden="true"></span>{t(
                'onboarding.service.loading',
              )}
            </p>
          {:else if settings}
            <OnboardingProviders
              {settings}
              disabled={loadingSettings ||
                transitioning ||
                Boolean(settingsError)}
              resetToken={connectionRevision}
              onSelect={(scope) => {
                hadProviderBeforeConnect = usableProviders.length > 0;
                modalScope = scope;
              }}
            />
          {/if}

          <div
            class="onboarding-connected-summary"
            aria-live="polite"
            aria-atomic="true"
          >
            {#if usableProviders.length}
              <p>
                <span class="onboarding-connected-icon">{@render check()}</span
                ><strong
                  >{t('onboarding.service.connectedCount', {
                    count: usableProviders.length,
                  })}</strong
                ><span>{t('onboarding.service.addMore')}</span>
              </p>
              <ul aria-label={t('onboarding.service.existing')}>
                {#each usableProviders as provider (provider.id)}
                  <li>{providerName(provider)}</li>
                {/each}
              </ul>
            {:else}
              <p>
                {t('onboarding.service.required')}
              </p>
            {/if}
          </div>
          <footer class="onboarding-footer">
            <p class="onboarding-footnote">
              {t('onboarding.service.later')}
            </p>
            <Button
              variant="primary"
              class="onboarding-continue"
              disabled={!connectedProvider ||
                loadingSettings ||
                Boolean(settingsError)}
              onClick={goToModelStep}
            >
              {t('onboarding.service.continue')}{@render arrow()}
            </Button>
          </footer>
        {:else if step === 'model'}
          <div class="onboarding-model-provider">
            {#if usableProviders.length > 1}
              <label for="onboarding-model-provider"
                >{t('onboarding.provider')}</label
              >
              <SearchableDropdown
                id="onboarding-model-provider"
                panelClass="onboarding-model-menu"
                value={connectedProvider}
                options={usableProviders.map((provider) => ({
                  value: provider.id,
                  label: providerName(provider),
                }))}
                disabled={model.assigning || transitioning}
                ariaLabel={t('onboarding.provider')}
                searchPlaceholder={t('onboarding.service.search')}
                onValueChange={model.selectProvider}
              />
            {:else if activeProvider}
              <div class="onboarding-connection-summary">
                <span class="onboarding-connected-icon">{@render check()}</span
                ><strong>{providerName(activeProvider)}</strong><span
                  >{t('onboarding.service.connected')}</span
                >
              </div>
            {:else}
              <p class="onboarding-help">
                {t('onboarding.model.disconnected')}
              </p>
            {/if}
          </div>
          <div class="onboarding-model-body" aria-busy={modelsBusy}>
            {#if modelsBusy && model.empty}
              <p class="onboarding-loading" role="status">
                <span class="s-inline-spinner" aria-hidden="true"></span>{t(
                  'onboarding.model.loading',
                )}
              </p>
            {:else if model.loadError}
              <Banner variant="error" role="alert">{model.loadError}</Banner>
              <Button variant="secondary" onClick={retryModels}
                >{t('onboarding.retry')}</Button
              >
            {:else if model.empty}
              <EmptyState
                density="compact"
                title={t('onboarding.model.emptyTitle')}
                description={t('onboarding.model.empty')}
              >
                {#snippet actions()}<Button
                    variant="secondary"
                    onClick={retryModels}>{t('onboarding.retry')}</Button
                  >{/snippet}
              </EmptyState>
            {:else}
              <div class="onboarding-model-label">
                <label for="onboarding-model"
                  >{t('onboarding.model.label')}</label
                >{#if connectedProvider === 'openrouter'}<Button
                    variant="secondary"
                    class="onboarding-free-filter"
                    aria-pressed={model.onlyFree}
                    disabled={model.assigning || transitioning}
                    onClick={model.toggleFree}
                    >{t('onboarding.model.freeOnly')}</Button
                  >{/if}
              </div>
              <ModelPicker
                id="onboarding-model"
                panelClass="onboarding-model-menu"
                value={model.value}
                options={model.options}
                bind:showAll={model.showAll}
                onOpenChange={model.trackPickerOpen}
                disabled={model.assigning || transitioning}
                placeholder={t('onboarding.model.placeholder')}
                searchPlaceholder={t('onboarding.model.searchPlaceholder')}
                emptyLabel={model.filterFree
                  ? t('onboarding.model.noFree')
                  : t('onboarding.model.searchEmpty')}
                ariaLabel={t('onboarding.model.label')}
                ariaDescribedby="onboarding-model-help"
                onValueChange={model.choose}
              />
              <p id="onboarding-model-help" class="onboarding-help">
                {t('onboarding.model.help')}
              </p>
              {#if model.selectedOption}
                <div class="onboarding-selection" role="status">
                  <span class="onboarding-selection-icon"
                    >{@render check()}</span
                  >
                  <div>
                    <strong>{model.selectedOption.label}</strong>
                    <p>
                      {t('onboarding.model.ready')}
                    </p>
                  </div>
                </div>
              {:else}
                <p class="onboarding-model-prompt">
                  {t('onboarding.model.prompt')}
                </p>
              {/if}
            {/if}
            {#if model.assignError}
              <Banner variant="error" role="alert">
                {model.assignError}
                <p>{t('onboarding.model.finishSavedHelp')}</p>
                <Button
                  variant="secondary"
                  disabled={model.assigning || transitioning}
                  onClick={() => finish(onDismiss, { saveSelection: false })}
                  >{t('onboarding.model.finishSaved')}</Button
                >
              </Banner>
            {/if}
          </div>

          <footer class="onboarding-footer">
            <Button
              variant="tertiary"
              disabled={model.assigning || transitioning}
              onClick={goToServiceStep}>{t('onboarding.model.back')}</Button
            >
            <div class="onboarding-footer-actions">
              <Button
                variant="secondary"
                disabled={model.assigning || transitioning}
                onClick={() => moveToStep('components')}
                >{t('onboarding.model.customize')}</Button
              >
              <Button
                variant="primary"
                disabled={!canStart}
                loading={model.assigning}
                onClick={() => finish(onComplete)}
                >{model.assigning
                  ? t('common.saving')
                  : t('onboarding.model.start')}{@render arrow()}</Button
              >
            </div>
          </footer>
        {:else}
          {#if step === 'components'}<OnboardingComponents
            />{:else}<OnboardingServices />{/if}
          <footer class="onboarding-footer">
            <Button
              variant="tertiary"
              disabled={transitioning}
              onClick={() =>
                moveToStep(step === 'services' ? 'components' : 'model')}
              >{step === 'services'
                ? t('onboarding.optional.backToComponents')
                : t('onboarding.optional.backToModel')}</Button
            >
            <div class="onboarding-footer-actions">
              {#if step === 'components'}<Button
                  variant="secondary"
                  disabled={transitioning}
                  onClick={() => moveToStep('services')}
                  >{t('onboarding.components.continue')}</Button
                >{/if}
              <Button
                variant="primary"
                disabled={transitioning}
                onClick={() => finish(onComplete)}
                >{t('onboarding.finish')}{@render arrow()}</Button
              >
            </div>
          </footer>
        {/if}
      </div>
    </div>
  </div>

  {#if modalScope}
    <ProviderConnectModal
      providers={modalScope.providers}
      scopedProvider={modalScope.scopedProvider}
      scopedConnection={modalScope.scopedConnection}
      setupMode={true}
      {providerAuthEvent}
      {onToast}
      onCompleted={handleConnected}
      onClose={() => (modalScope = null)}
    />
  {/if}
</section>
