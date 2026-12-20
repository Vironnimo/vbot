<script>
  import { onDestroy, untrack } from 'svelte';
  import { SvelteMap } from 'svelte/reactivity';

  import {
    getSettings,
    listModels,
    listProviderRoutingOptions,
    updateSettings,
  } from '$lib/api.js';
  import {
    createDebouncedAutosave,
    useAutosaveContext,
  } from '$lib/autosave.js';
  import { t } from '$lib/i18n.js';
  import {
    buildModelSelectOptions,
    createModelCatalogLoader,
  } from '$lib/modelSelection.js';
  import {
    isSettingsConflict,
    rebaseDraft,
    interruptedWrite,
    InterruptedSettingsSave,
  } from '$lib/settingsSave.js';
  import Dropdown from '../Dropdown.svelte';
  import ModelPicker from '../ModelPicker.svelte';
  import SearchableDropdown from '../SearchableDropdown.svelte';
  import Banner from '../ui/Banner.svelte';
  import Button from '../ui/Button.svelte';
  import SaveStatus from '../ui/SaveStatus.svelte';
  import InfoHint from '../ui/InfoHint.svelte';
  import TextField from '../ui/TextField.svelte';
  import Toggle from '../ui/Toggle.svelte';
  import ProviderDetailDisclosure from './providers/ProviderDetailDisclosure.svelte';

  const PROVIDER_SLUG_PATTERN =
    /^[a-z0-9][a-z0-9._-]*(?:\/[a-z0-9][a-z0-9._-]*)*$/;
  const MODE_OPTIONS = [
    {
      value: 'automatic',
      label: () => t('settings.providers.openrouter.mode.automatic'),
    },
    {
      value: 'allowed',
      label: () => t('settings.providers.openrouter.mode.allowed'),
    },
    {
      value: 'ordered',
      label: () => t('settings.providers.openrouter.mode.ordered'),
    },
  ];
  const noop = () => {};
  const MAX_SAVE_ATTEMPTS = 3;

  let {
    provider,
    active = false,
    // Changes when the server reports a changed model catalog.
    modelsRefreshToken = 0,
    onRefreshProviderSettings = noop,
    onToast = noop,
    onError = noop,
  } = $props();

  let routing = $state(untrack(() => normalizeRouting(provider?.routing)));
  // The saved routing the draft derives from, sent as `base`: the server
  // refuses a write over routing that was changed meanwhile.
  let routingOrigin = untrack(() => normalizeRouting(provider?.routing));
  let dirty = $state(false);
  let saving = $state(false);
  let loadingModels = $state(false);
  let selectedModelId = $state('');
  let models = $state([]);
  const providerOptionsByScope = new SvelteMap();
  let loadingProviders = $derived(
    providerOptionsByScope.get(selectedModelId) === null,
  );
  let customProviderSlug = $state('');
  let lastProviderRouting = $state('');

  let modelOptions = $derived(buildModelOptions(models, routing.models));
  let selectedHasOverride = $derived(
    selectedModelId === '' || Boolean(routing.models[selectedModelId]),
  );
  let currentPolicy = $derived(
    selectedModelId === ''
      ? routing.default
      : (routing.models[selectedModelId] ?? routing.default),
  );
  let currentProviderOptions = $derived(
    providerOptionsByScope.get(selectedModelId) ?? [],
  );
  let addableProviderOptions = $derived(
    currentProviderOptions
      .filter(
        (option) =>
          !currentPolicy.providers.includes(option.slug) &&
          !currentPolicy.blocked.includes(option.slug),
      )
      .map((option) => ({
        value: option.slug,
        label: option.name,
        secondaryLabel: option.slug,
        searchText: `${option.name} ${option.slug}`,
      })),
  );
  let modeOptions = $derived(
    MODE_OPTIONS.map((option) => ({
      value: option.value,
      label: option.label(),
    })),
  );
  let routingSummary = $derived(
    routing.default.mode === 'allowed'
      ? t('settings.providers.openrouter.summary.allowed')
      : routing.default.mode === 'ordered'
        ? t('settings.providers.openrouter.summary.ordered')
        : t('settings.providers.openrouter.summary.automatic'),
  );
  let saveError = $derived(validateRouting(routing));
  const autosaveContext = useAutosaveContext();
  const autosave = createDebouncedAutosave({
    getSnapshot: () => routing,
    hasChanges: () => dirty,
    save: saveRouting,
  });
  const unregisterAutosave = autosaveContext.register(autosave.participant);
  $effect(() => {
    if (!dirty || saving) return;
    autosave.scheduleRun();
    return autosave.cancelPendingTimer;
  });
  onDestroy(() => {
    unregisterAutosave();
    autosave.cancelPendingTimer();
  });

  $effect(() => {
    const serialized = JSON.stringify(provider?.routing ?? {});
    if (!dirty && serialized !== lastProviderRouting) {
      routing = normalizeRouting(provider?.routing);
      routingOrigin = normalizeRouting(provider?.routing);
      lastProviderRouting = serialized;
    }
  });

  // The catalog is read once per activation and again when the model catalog
  // changes; an empty or failed answer is not asked for again before then.
  let modelsRequestedFor = null;
  const modelCatalog = createModelCatalogLoader({
    listModels: () => listModels({ provider_id: 'openrouter', task: 'chat' }),
    listConnections: () => null,
    applyCatalogs: (next) => (models = next.models),
  });
  onDestroy(modelCatalog.invalidate);
  $effect(() => {
    const token = modelsRefreshToken;
    if (!active) {
      if (untrack(() => models.length === 0)) modelsRequestedFor = null;
      return;
    }
    if (modelsRequestedFor === token) return;
    modelsRequestedFor = token;
    untrack(loadOpenRouterModels);
  });

  // Retry failures when the scope becomes active again. Reading the cache
  // untracked keeps a failed request from triggering its own retry loop.
  $effect(() => {
    if (!active) return;
    const scope = selectedModelId;
    untrack(() => loadProviderOptions(scope));
  });

  function normalizePolicy(value) {
    const mode = ['automatic', 'allowed', 'ordered'].includes(value?.mode)
      ? value.mode
      : 'automatic';
    return {
      mode,
      providers: Array.isArray(value?.providers) ? [...value.providers] : [],
      blocked: Array.isArray(value?.blocked) ? [...value.blocked] : [],
      allow_fallbacks: value?.allow_fallbacks !== false,
    };
  }

  function buildModelOptions(catalog, overrides) {
    // Favorites use the full Model id. Routing rules store OpenRouter's
    // native id, including for Models that later leave the catalog.
    const byId = new Map(catalog.map((model) => [model.id, model]));
    const [, ...choices] = buildModelSelectOptions({
      models: catalog,
      modelOnly: true,
    });
    const options = choices.map((option) => {
      const model = byId.get(option.value);
      return {
        ...option,
        value: model.model_id,
        label: model.name || model.model_id,
        labelLead: '',
        secondaryLabel: [model.model_id, option.secondaryLabel]
          .filter(Boolean)
          .join(' · '),
        suitable: Boolean(overrides[model.model_id]) || option.suitable,
      };
    });
    const catalogIds = new Set(options.map((option) => option.value));
    // The scope remains selected when its last override is removed.
    const scopes = new Set(
      [...Object.keys(overrides), selectedModelId].filter(Boolean),
    );
    for (const modelId of scopes) {
      if (!catalogIds.has(modelId)) {
        options.push({
          value: modelId,
          label: modelId,
          secondaryLabel: '',
          searchText: modelId,
        });
      }
    }
    return options;
  }

  function normalizeRouting(value) {
    const normalized = {
      default: normalizePolicy(value?.default),
      models: {},
    };
    for (const [modelId, policy] of Object.entries(value?.models ?? {})) {
      normalized.models[modelId] = normalizePolicy(policy);
    }
    return normalized;
  }

  function updateCurrentPolicy(update) {
    if (!selectedHasOverride) {
      return;
    }
    const nextPolicy = { ...currentPolicy, ...update };
    if (selectedModelId === '') {
      routing = { ...routing, default: nextPolicy };
    } else {
      routing = {
        ...routing,
        models: { ...routing.models, [selectedModelId]: nextPolicy },
      };
    }
    dirty = true;
  }

  function setMode(mode) {
    updateCurrentPolicy({
      mode,
      providers: mode === 'automatic' ? [] : currentPolicy.providers,
    });
  }

  function setModelOverride(enabled) {
    if (!selectedModelId) {
      return;
    }
    if (enabled) {
      routing = {
        ...routing,
        models: {
          ...routing.models,
          [selectedModelId]: {
            ...routing.default,
            providers: [...routing.default.providers],
            blocked: [],
          },
        },
      };
    } else {
      const modelsWithoutOverride = { ...routing.models };
      delete modelsWithoutOverride[selectedModelId];
      routing = { ...routing, models: modelsWithoutOverride };
    }
    dirty = true;
  }

  function addProvider(slug, target) {
    const normalized = String(slug ?? '')
      .trim()
      .toLowerCase();
    if (!PROVIDER_SLUG_PATTERN.test(normalized)) {
      onToast({
        title: t('settings.providers.openrouter.invalidSlug'),
        variant: 'error',
      });
      return;
    }
    if (
      currentPolicy.providers.includes(normalized) ||
      currentPolicy.blocked.includes(normalized)
    ) {
      return;
    }
    updateCurrentPolicy({ [target]: [...currentPolicy[target], normalized] });
    customProviderSlug = '';
  }

  function removeProvider(slug, target) {
    updateCurrentPolicy({
      [target]: currentPolicy[target].filter((value) => value !== slug),
    });
  }

  function moveProvider(index, direction) {
    const nextIndex = index + direction;
    if (nextIndex < 0 || nextIndex >= currentPolicy.providers.length) {
      return;
    }
    const providers = [...currentPolicy.providers];
    [providers[index], providers[nextIndex]] = [
      providers[nextIndex],
      providers[index],
    ];
    updateCurrentPolicy({ providers });
  }

  async function loadOpenRouterModels() {
    modelCatalog.invalidate();
    loadingModels = true;
    try {
      if (await modelCatalog.load()) loadingModels = false;
    } catch (error) {
      loadingModels = false;
      onError(error?.message || String(error));
    }
  }

  async function loadProviderOptions(modelId) {
    if (providerOptionsByScope.has(modelId)) return;
    providerOptionsByScope.set(modelId, null);
    try {
      const params = { provider_id: 'openrouter' };
      if (modelId) {
        params.model_id = modelId;
      }
      const result = await listProviderRoutingOptions(params);
      providerOptionsByScope.set(
        modelId,
        Array.isArray(result?.providers) ? result.providers : [],
      );
    } catch (error) {
      providerOptionsByScope.delete(modelId);
      onError(error?.message || String(error));
    }
  }

  function validatePolicy(policy, label, globallyBlocked = []) {
    if (policy.mode !== 'automatic' && policy.providers.length === 0) {
      return t('settings.providers.openrouter.providerRequired', {
        scope: label,
      });
    }
    for (const slug of policy.providers) {
      const blocked = [...policy.blocked, ...globallyBlocked].some(
        (blockedSlug) =>
          slug === blockedSlug || slug.startsWith(`${blockedSlug}/`),
      );
      if (blocked) {
        return t('settings.providers.openrouter.providerConflict', {
          provider: slug,
          scope: label,
        });
      }
    }
    return '';
  }

  function validateRouting(value) {
    const defaultError = validatePolicy(
      value.default,
      t('settings.providers.openrouter.globalScope'),
    );
    if (defaultError) {
      return defaultError;
    }
    for (const [modelId, policy] of Object.entries(value.models)) {
      const modelError = validatePolicy(policy, modelId, value.default.blocked);
      if (modelError) {
        return modelError;
      }
    }
    return '';
  }

  function savedRouting(settings) {
    const item = settings?.providers?.items?.find(
      (candidate) => candidate?.id === 'openrouter',
    );
    return normalizeRouting(item?.routing);
  }

  async function adoptSavedRouting(submitted) {
    const saved = savedRouting(await getSettings());
    const rebased = rebaseDraft(routing, routingOrigin, saved, { submitted });
    routingOrigin = saved;
    routing = rebased.value;
    dirty = JSON.stringify(routing) !== JSON.stringify(saved);
    return rebased.conflicts.length > 0;
  }

  // Writes the draft; on a conflict, rebases it onto the saved routing (a
  // policy changed on both sides takes the saved one) and retries the rest.
  // Returns whether any of the draft's changes gave way to the saved routing.
  async function writeRouting() {
    let conflicted = false;
    for (let attempt = 1; ; attempt += 1) {
      const submitted = JSON.parse(JSON.stringify(routing));
      try {
        await updateSettings({
          providers: { openrouter: { routing: submitted } },
          base: { providers: { openrouter: { routing: routingOrigin } } },
        });
        routingOrigin = submitted;
        return conflicted;
      } catch (error) {
        if (interruptedWrite(error))
          throw new InterruptedSettingsSave(error, async () => {
            const conflict = await adoptSavedRouting(submitted);
            if (conflict)
              onToast({ title: t('settings.saveConflict'), variant: 'error' });
            return dirty;
          });
        if (!isSettingsConflict(error) || attempt >= MAX_SAVE_ATTEMPTS) {
          throw error;
        }
      }
      conflicted = (await adoptSavedRouting()) || conflicted;
      if (!dirty) {
        return conflicted;
      }
      const invalid = validateRouting(routing);
      if (invalid) throw new Error(invalid);
    }
  }

  async function saveRouting() {
    if (!dirty) return true;
    if (saveError) return false;
    saving = true;
    try {
      const conflicted = await writeRouting();
      const written = JSON.stringify(routingOrigin);
      onError('');
      await onRefreshProviderSettings();
      if (JSON.stringify(routing) === written) dirty = false;
      if (conflicted) {
        onToast({ title: t('settings.saveConflict'), variant: 'error' });
      }
      return true;
    } catch (error) {
      onToast({
        title: error?.message || t('settings.providers.openrouter.saveError'),
        variant: 'error',
      });
      if (error instanceof InterruptedSettingsSave) throw error;
      return false;
    } finally {
      saving = false;
    }
  }
</script>

<div class="openrouter-routing">
  <ProviderDetailDisclosure
    id="openrouter-routing"
    label={t('settings.providers.openrouter.title')}
    help={t('settings.providers.openrouter.help')}
    helpLabel={t('settings.providers.openrouter.helpAria')}
    summary={routingSummary}
  >
    <div class="openrouter-routing__rows">
      <div class="openrouter-routing__row">
        <div class="s-row-info">
          <div class="s-row-label">
            {t('settings.providers.openrouter.scopeLabel')}
            <InfoHint text={t('settings.providers.openrouter.scopeHelp')} />
          </div>
        </div>
        <div class="openrouter-routing__control">
          <ModelPicker
            id="openrouter-routing-model"
            value={selectedModelId}
            options={[
              {
                value: '',
                label: t('settings.providers.openrouter.globalScope'),
              },
              ...modelOptions,
            ]}
            placeholder={t('settings.providers.openrouter.globalScope')}
            searchPlaceholder={t('settings.providers.openrouter.modelSearch')}
            disabled={loadingModels && !models.length}
            onOpenChange={modelCatalog.trackPickerOpen}
            onValueChange={(value) => {
              selectedModelId = value;
              customProviderSlug = '';
            }}
          />
        </div>
      </div>

      {#if selectedModelId}
        <div
          class="openrouter-routing__row openrouter-routing__row--compact openrouter-routing__override-row"
        >
          <div class="s-row-info">
            <div class="s-row-label">
              {t('settings.providers.openrouter.modelOverride')}
            </div>
            <div class="s-row-desc">
              {selectedHasOverride
                ? t('settings.providers.openrouter.modelOverrideOn')
                : t('settings.providers.openrouter.modelOverrideOff')}
            </div>
          </div>
          <Toggle
            checked={selectedHasOverride}
            onChange={setModelOverride}
            ariaLabel={t('settings.providers.openrouter.modelOverrideAria', {
              model: selectedModelId,
            })}
          />
        </div>
      {/if}

      <div
        class="openrouter-routing__rows"
        class:openrouter-routing__disabled={!selectedHasOverride}
      >
        <div class="openrouter-routing__row">
          <div class="s-row-info">
            <div class="s-row-label">
              {t('settings.providers.openrouter.modeLabel')}
            </div>
          </div>
          <div class="openrouter-routing__control">
            <Dropdown
              id="openrouter-routing-mode"
              value={currentPolicy.mode}
              options={modeOptions}
              ariaLabel={t('settings.providers.openrouter.modeLabel')}
              disabled={!selectedHasOverride}
              onValueChange={setMode}
            />
          </div>
        </div>

        {#if currentPolicy.mode === 'ordered'}
          <Banner variant="warn">
            {t('settings.providers.openrouter.orderWarning')}
          </Banner>
        {/if}

        {#if currentPolicy.mode !== 'automatic'}
          <div class="openrouter-routing__row">
            <div class="s-row-info">
              <div class="s-row-label">
                {currentPolicy.mode === 'ordered'
                  ? t('settings.providers.openrouter.preferredProviders')
                  : t('settings.providers.openrouter.allowedProviders')}
              </div>
            </div>
            <div class="openrouter-routing__control">
              <div class="openrouter-routing__add-row">
                <SearchableDropdown
                  value=""
                  options={addableProviderOptions}
                  placeholder={t('settings.providers.openrouter.addProvider')}
                  searchPlaceholder={t(
                    'settings.providers.openrouter.providerSearch',
                  )}
                  disabled={!selectedHasOverride || loadingProviders}
                  onValueChange={(value) => addProvider(value, 'providers')}
                />
              </div>
              {#if currentPolicy.providers.length > 0}
                <div class="openrouter-routing__provider-list">
                  {#each currentPolicy.providers as slug, index (slug)}
                    <div class="openrouter-routing__provider-row">
                      <span class="openrouter-routing__provider-name"
                        >{slug}</span
                      >
                      <div class="openrouter-routing__provider-actions">
                        {#if currentPolicy.mode === 'ordered'}
                          <Button
                            variant="tertiary"
                            icon
                            disabled={!selectedHasOverride || index === 0}
                            ariaLabel={t(
                              'settings.providers.openrouter.moveUp',
                              { provider: slug },
                            )}
                            tooltip={t('settings.providers.openrouter.moveUp', {
                              provider: slug,
                            })}
                            onClick={() => moveProvider(index, -1)}>↑</Button
                          >
                          <Button
                            variant="tertiary"
                            icon
                            disabled={!selectedHasOverride ||
                              index === currentPolicy.providers.length - 1}
                            ariaLabel={t(
                              'settings.providers.openrouter.moveDown',
                              { provider: slug },
                            )}
                            tooltip={t(
                              'settings.providers.openrouter.moveDown',
                              {
                                provider: slug,
                              },
                            )}
                            onClick={() => moveProvider(index, 1)}>↓</Button
                          >
                        {/if}
                        <Button
                          variant="tertiary"
                          icon
                          disabled={!selectedHasOverride}
                          ariaLabel={t(
                            'settings.providers.openrouter.removeProvider',
                            { provider: slug },
                          )}
                          tooltip={t(
                            'settings.providers.openrouter.removeProvider',
                            {
                              provider: slug,
                            },
                          )}
                          onClick={() => removeProvider(slug, 'providers')}
                          >×</Button
                        >
                      </div>
                    </div>
                  {/each}
                </div>
              {/if}
            </div>
          </div>
        {/if}

        <div class="openrouter-routing__row">
          <div class="s-row-info">
            <div class="s-row-label">
              {selectedModelId
                ? t('settings.providers.openrouter.blockedProvidersModel')
                : t('settings.providers.openrouter.blockedProviders')}
            </div>
          </div>
          <div class="openrouter-routing__control">
            <div class="openrouter-routing__add-row">
              <SearchableDropdown
                value=""
                options={addableProviderOptions}
                placeholder={t('settings.providers.openrouter.blockProvider')}
                searchPlaceholder={t(
                  'settings.providers.openrouter.providerSearch',
                )}
                disabled={!selectedHasOverride || loadingProviders}
                onValueChange={(value) => addProvider(value, 'blocked')}
              />
            </div>
            {#if currentPolicy.blocked.length > 0}
              <div class="openrouter-routing__provider-list">
                {#each currentPolicy.blocked as slug (slug)}
                  <div class="openrouter-routing__provider-row">
                    <span class="openrouter-routing__provider-name">{slug}</span
                    >
                    <Button
                      variant="tertiary"
                      icon
                      disabled={!selectedHasOverride}
                      ariaLabel={t(
                        'settings.providers.openrouter.unblockProvider',
                        { provider: slug },
                      )}
                      tooltip={t(
                        'settings.providers.openrouter.unblockProvider',
                        {
                          provider: slug,
                        },
                      )}
                      onClick={() => removeProvider(slug, 'blocked')}>×</Button
                    >
                  </div>
                {/each}
              </div>
            {/if}
          </div>
        </div>

        <div
          class="openrouter-routing__row openrouter-routing__row--compact openrouter-routing__fallback-row"
        >
          <div class="s-row-info">
            <div class="s-row-label">
              {t('settings.providers.openrouter.fallbacks')}
            </div>
            <div class="s-row-desc">
              {t('settings.providers.openrouter.fallbacksDescription')}
            </div>
          </div>
          <Toggle
            checked={currentPolicy.allow_fallbacks}
            disabled={!selectedHasOverride}
            onChange={(value) =>
              updateCurrentPolicy({ allow_fallbacks: value })}
            ariaLabel={t('settings.providers.openrouter.fallbacksAria')}
          />
        </div>

        <div class="openrouter-routing__row">
          <div class="s-row-info">
            <div class="s-row-label">
              <label for="openrouter-custom-provider">
                {t('settings.providers.openrouter.customProvider')}
              </label>
              <InfoHint
                text={t('settings.providers.openrouter.customProviderHelp')}
              />
            </div>
          </div>
          <div class="openrouter-routing__control">
            <div class="openrouter-routing__custom-row">
              <TextField
                id="openrouter-custom-provider"
                code
                value={customProviderSlug}
                placeholder={t(
                  'settings.providers.openrouter.customProviderPlaceholder',
                )}
                disabled={!selectedHasOverride}
                onInput={(value) => (customProviderSlug = value)}
              />
              <Button
                variant="secondary"
                disabled={!selectedHasOverride ||
                  customProviderSlug.trim() === ''}
                onClick={() => addProvider(customProviderSlug, 'blocked')}
              >
                {t('settings.providers.openrouter.block')}
              </Button>
              {#if currentPolicy.mode !== 'automatic'}
                <Button
                  variant="secondary"
                  disabled={!selectedHasOverride ||
                    customProviderSlug.trim() === ''}
                  onClick={() => addProvider(customProviderSlug, 'providers')}
                >
                  {t('settings.providers.openrouter.select')}
                </Button>
              {/if}
            </div>
          </div>
        </div>
      </div>

      <div class="openrouter-routing__save-row">
        <SaveStatus
          {saving}
          pending={dirty}
          onClick={() => autosave.participant.runSave('manual')}
        />
      </div>
    </div>
  </ProviderDetailDisclosure>

  {#if saveError}
    <Banner variant="error">{saveError}</Banner>
  {/if}
</div>
