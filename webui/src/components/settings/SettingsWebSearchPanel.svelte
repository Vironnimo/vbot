<script>
  import {
    getSettings as reloadDraftSettings,
    updateSettings as submitDraftSettings,
  } from '$lib/api.js';

  import { onDestroy, untrack } from 'svelte';

  import Dropdown from '../Dropdown.svelte';
  import Button from '../ui/Button.svelte';
  import InfoHint from '../ui/InfoHint.svelte';
  import SaveStatus from '../ui/SaveStatus.svelte';
  import TextField from '../ui/TextField.svelte';
  import ServiceApiKey from './ServiceApiKey.svelte';
  import {
    createDebouncedAutosave,
    useAutosaveContext,
  } from '$lib/autosave.js';
  import { t } from '$lib/i18n.js';
  import { createSettingsEditorDraft } from '$lib/settingsEditorDraft.svelte.js';
  import {
    buildWebSearchProviderOptions,
    buildWebSearchSettingsPayload,
    getWebSearchSettings,
    getWebServiceKeys,
  } from '$lib/settingsView.js';

  const noop = () => {};

  let {
    settings = null,
    onCommit = noop,
    onToast = noop,
    onError = noop,
  } = $props();

  let webSearchSettings = $state(untrack(() => getWebSearchSettings(settings)));
  let saving = $state(false);
  const webSearchDraft = createSettingsEditorDraft({
    reload: reloadDraftSettings,
    submit: submitDraftSettings,
    getSettings: () => settings,
    onError: (message) => onError(message),
    fromSettings: getWebSearchSettings,
    read: () => webSearchSettings,
    write: (next) => (webSearchSettings = next),
    toPayload: buildWebSearchSettingsPayload,
  });

  // Whether each keyed provider's API key is set is a server fact read from
  // the current settings, never part of the draft or its dirty comparison.
  let services = $derived(getWebServiceKeys(settings, 'web_search'));
  let webSearchProviderOptions = $derived(
    buildWebSearchProviderOptions(webSearchSettings, services),
  );
  // Keyless providers (SearXNG, DuckDuckGo) have no service entry.
  let service = $derived(
    services.find((item) => item.id === webSearchSettings.provider) ?? null,
  );
  // The search provider is the row that matters; its API key, the fallback,
  // the SearXNG address and the result count open under it. They start open
  // while the chosen provider still lacks its key.
  const uid = $props.id();
  let open = $state(untrack(() => Boolean(service && !service.configured)));

  // The row's text toggles the details too; its controls keep their own
  // clicks.
  function handleProviderRowClick(event) {
    if (
      event.target.closest('button, a, input, select, textarea') ||
      window.getSelection()?.toString()
    )
      return;
    open = !open;
  }

  let fallbackService = $derived(
    services.find((item) => item.id === webSearchSettings.fallback_provider),
  );
  let fallbackOptions = $derived([
    { value: 'none', label: t('settings.webSearch.noFallback') },
    ...webSearchProviderOptions.filter(
      (option) => option.value !== webSearchSettings.provider,
    ),
  ]);
  let saveDisabled = $derived(saving || !webSearchDraftHasChanges());
  const autosaveContext = useAutosaveContext();
  const webSearchAutosave = createDebouncedAutosave({
    getSnapshot: () => ({
      ...webSearchSettings,
      searxng: { ...(webSearchSettings.searxng ?? {}) },
    }),
    hasChanges: webSearchDraftHasChanges,
    save: saveWebSearchSettings,
  });
  const unregisterWebSearchAutosave = autosaveContext.register(
    webSearchAutosave.participant,
  );

  $effect(() => {
    if (saveDisabled) {
      return;
    }

    webSearchAutosave.scheduleRun();

    return () => {
      webSearchAutosave.cancelPendingTimer();
    };
  });

  onDestroy(() => {
    unregisterWebSearchAutosave();
    webSearchAutosave.cancelPendingTimer();
  });

  function webSearchSettingsMatch(left, right) {
    const normalizedLeft = getWebSearchSettings({ web_search: left });
    const normalizedRight = getWebSearchSettings({ web_search: right });

    return (
      normalizedLeft.provider === normalizedRight.provider &&
      normalizedLeft.fallback_provider === normalizedRight.fallback_provider &&
      normalizedLeft.default_count === normalizedRight.default_count &&
      normalizedLeft.searxng.base_url === normalizedRight.searxng.base_url
    );
  }

  // Dirty state, scheduling and saving all compare the normalized draft (the
  // payload that would be sent) with the persisted values, so a cleared field
  // that normalizes to the stored value is not a pending change.
  function webSearchDraftHasChanges() {
    return !webSearchSettingsMatch(
      webSearchSettings,
      getWebSearchSettings(settings),
    );
  }

  function handleWebSearchProviderChange(provider) {
    webSearchSettings = {
      ...webSearchSettings,
      provider,
      fallback_provider:
        provider === webSearchSettings.fallback_provider
          ? 'none'
          : webSearchSettings.fallback_provider,
    };
    // A newly chosen provider shows its key and the rest.
    open = true;
    onError('');
  }

  function handleWebSearchDefaultCountChange(next) {
    webSearchSettings = {
      ...webSearchSettings,
      default_count: next,
    };
    onError('');
  }

  function handleWebSearchSearxngBaseUrlChange(event) {
    webSearchSettings = {
      ...webSearchSettings,
      searxng: {
        ...(webSearchSettings.searxng ?? {}),
        base_url: event.currentTarget.value,
      },
    };
    onError('');
  }

  async function saveWebSearchSettings() {
    if (!webSearchDraftHasChanges()) {
      return true;
    }

    return webSearchDraft.save({
      onCommit,
      onError,
      setSaving: (value) => (saving = value),
    });
  }
</script>

<div class="s-group">
  <!-- svelte-ignore a11y_click_events_have_key_events, a11y_no_static_element_interactions (pointer shortcut for the row; the details button is the keyboard control) -->
  <div class="s-row s-entity__head--toggle" onclick={handleProviderRowClick}>
    <div class="s-row-info">
      <div class="s-row-label">
        {t('settings.webSearch.provider')}
        <InfoHint text={t('settings.webSearch.providerHelp')} />
      </div>
    </div>
    <div class="s-row-control s-row-control--web-search">
      <Dropdown
        id="settings-web-search-provider"
        value={webSearchSettings.provider}
        options={webSearchProviderOptions}
        ariaLabel={t('settings.webSearch.provider')}
        triggerClass="settings-view__dropdown"
        listClass="settings-view__thinking-list"
        onValueChange={handleWebSearchProviderChange}
      />
      <Button
        variant="tertiary"
        icon
        class="s-disclosure-btn"
        aria-controls={`${uid}-details`}
        aria-expanded={open}
        ariaLabel={t('settings.webSearch.detailsAria')}
        onClick={() => (open = !open)}
      >
        <span
          class="disclosure-chevron"
          class:disclosure-chevron--open={open}
          aria-hidden="true"
        ></span>
      </Button>
    </div>
  </div>
  <div
    id={`${uid}-details`}
    class="s-group__rows s-group__rows--flush"
    hidden={!open}
  >
    {#if service}
      <ServiceApiKey
        id="settings-web-search-api-key"
        {service}
        {onCommit}
        {onToast}
        {onError}
      />
    {/if}
    <div class="s-row">
      <div class="s-row-info">
        <div class="s-row-label">
          {t('settings.webSearch.fallbackProvider')}
          <InfoHint text={t('settings.webSearch.fallbackHelp')} />
        </div>
      </div>
      <div class="s-row-control s-row-control--web-search">
        <Dropdown
          id="settings-web-search-fallback"
          value={webSearchSettings.fallback_provider}
          options={fallbackOptions}
          ariaLabel={t('settings.webSearch.fallbackProvider')}
          triggerClass="settings-view__dropdown"
          listClass="settings-view__thinking-list"
          onValueChange={(value) => {
            webSearchSettings.fallback_provider = value;
            onError('');
          }}
        />
      </div>
    </div>
    {#if fallbackService}
      <ServiceApiKey
        id="settings-web-search-fallback-key"
        service={fallbackService}
        {onCommit}
        {onToast}
        {onError}
      />
    {/if}
    {#if [webSearchSettings.provider, webSearchSettings.fallback_provider].includes('searxng')}
      <div class="s-row">
        <div class="s-row-info">
          <div class="s-row-label">
            {t('settings.webSearch.searxngBaseUrl')}
            <InfoHint text={t('settings.webSearch.searxngBaseUrlHelp')} />
          </div>
          <div class="s-row-desc">
            {t('settings.webSearch.searxngBaseUrlDescription')}
          </div>
        </div>
        <div class="s-row-control s-row-control--web-search-url">
          <TextField
            id="settings-web-search-searxng-base-url"
            code
            type="url"
            value={webSearchSettings.searxng.base_url}
            placeholder={t('settings.webSearch.searxngBaseUrlPlaceholder')}
            ariaLabel={t('settings.webSearch.searxngBaseUrl')}
            onInput={(_next, event) =>
              handleWebSearchSearxngBaseUrlChange(event)}
          />
        </div>
      </div>
    {/if}
    <div class="s-row">
      <div class="s-row-info">
        <div class="s-row-label">
          {t('settings.webSearch.defaultCount')}
          <InfoHint text={t('settings.webSearch.defaultCountHelp')} />
        </div>
      </div>
      <div class="s-row-control s-row-control--number">
        <TextField
          id="settings-web-search-default-count"
          type="number"
          min="1"
          max="20"
          step="1"
          value={webSearchSettings.default_count}
          ariaLabel={t('settings.webSearch.defaultCount')}
          onInput={(next) => handleWebSearchDefaultCountChange(next)}
        />
      </div>
    </div>
  </div>
</div>

<div class="s-footer">
  <SaveStatus
    {saving}
    pending={webSearchAutosave.participant.hasChanges()}
    onClick={() => webSearchAutosave.participant.runSave('manual')}
  />
</div>
