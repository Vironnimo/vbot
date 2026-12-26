import { onMount, untrack } from 'svelte';
import { getSettings } from '$lib/api.js';
import {
  settingsInvalidationOrder,
  predatesSettingsInvalidation,
} from '$lib/settingsResponseOrder.js';
import { sameSettingsSections } from '$lib/settingsSave.js';
import { setApplicationTimeZone } from '$lib/dateTimePrefs.svelte.js';
import { applyAppearanceSettings } from '$lib/appearancePrefs.svelte.js';
import { applyArchiveSettings } from '$lib/archiveRetention.svelte.js';
import { t } from '$lib/i18n.js';

// The mounted Settings view owns the latest snapshot. A panel may publish
// only the sections it saved, while invalidations re-read all open editors.
export function createSettingsSnapshot(context) {
  let settings = $state(null);
  let loading = $state(true);
  let loadError = $state('');
  let latestInvalidationRead = null;
  let savedDuringRead = null;
  let refreshingSettings = false;
  let settingsRefreshPending = false;
  let latestSettingsInvalidation = 0;
  const serviceKeyCommits = Object.create(null);
  let disposed = false;
  let providerRefreshGeneration = 0;
  let providerRefreshPending = false;
  let lastModelsRefreshToken = untrack(() => context.modelsRefreshToken);

  // Before Providers has ever opened there is no panel to handle catalog
  // invalidations. Refresh its projection here; after mounting, the panel
  // retains its existing modal-aware refresh gate.
  $effect(() => {
    const token = context.modelsRefreshToken;
    if (loading) return;
    if (token !== lastModelsRefreshToken && !context.providersPanel)
      void refreshProviderSettings().catch(reportSettingsLoadError);
    lastModelsRefreshToken = token;
  });

  onMount(() => {
    loadSettings();
    const unsubscribe = context.subscribeExtensionInvalidations?.(
      ({ owner, change }) => {
        if (owner == null && (!change || change.resource === 'settings')) {
          latestSettingsInvalidation = settingsInvalidationOrder();
          requestSettingsRefresh();
        }
      },
    );
    return () => {
      unsubscribe?.();
      disposed = true;
      providerRefreshGeneration += 1;
      providerRefreshPending = false;
    };
  });

  function applySettings(nextSettings) {
    settings = nextSettings;
    setApplicationTimeZone(nextSettings?.general?.timezone);

    applyAppearanceSettings(nextSettings?.appearance);
    applyArchiveSettings(nextSettings?.archive);
  }

  function commitSettings(nextSettings, sections, response = nextSettings) {
    // Released saves can finish after this view has lost ownership of the
    // App's preferences. The server invalidation reaches the current owner.
    if (disposed) return;
    // A save owns only these sections or bindings; unrelated response values
    // may predate another editor's completed save.
    const merged = { ...settings };
    for (const section of sections) {
      const [key, child] = section.split('.');
      if (child) {
        merged[key] = { ...merged[key], [child]: nextSettings[key]?.[child] };
      } else {
        merged[key] = nextSettings[key];
      }
    }
    applySettings(merged);
    context.onSettingsCommit(settings);
    reconcileCommittedSections(response, sections);
  }

  function commitGeneralSettings(nextSettings, ...fields) {
    commitSettings(
      nextSettings,
      fields.map((field) => `general.${field}`),
    );
  }

  function commitWebSettings(nextSettings, section, variable) {
    if (!variable) {
      // Autosave and explicit key writes are independent, even within a panel.
      const fields =
        section === 'web_search'
          ? ['provider', 'fallback_provider', 'default_count', 'searxng']
          : ['provider', 'mode', 'browser'];
      commitSettings(
        nextSettings,
        fields.map((field) => `${section}.${field}`),
      );
      return;
    }

    // Both panels can save the same key. If their requests overlapped, only
    // a fresh read establishes their order, even when no push arrived.
    const previousCommit = serviceKeyCommits[variable];
    serviceKeyCommits[variable] = settingsInvalidationOrder();
    if (
      previousCommit &&
      predatesSettingsInvalidation(nextSettings, previousCommit)
    ) {
      requestSettingsRefresh();
      return;
    }

    // A single key can appear in both panels. Other services may already
    // have newer credentials by the time this response arrives.
    const changes = {};
    for (const key of ['web_search', 'web_fetch']) {
      const updated = nextSettings[key]?.services?.find(
        (service) => service.api_key_env === variable,
      );
      if (!updated || !settings[key]?.services) continue;
      changes[key] = {
        services: settings[key].services.map((service) =>
          service.api_key_env === variable ? updated : service,
        ),
      };
    }
    commitSettings(
      changes,
      Object.keys(changes).map((key) => `${key}.services`),
      nextSettings,
    );
  }

  function commitProviderSettings(nextSettings, response = nextSettings) {
    if (disposed) return;
    const refreshAfterCommit = providerRefreshPending;
    providerRefreshGeneration += 1;
    applyProviderSettings(nextSettings);
    reconcileCommittedSections(response, ['providers', 'local_models']);
    if (refreshAfterCommit) {
      // A Model-refresh result may predate another Provider change. Re-read
      // after its commit rather than losing the pending invalidation.
      void refreshProviderSettings().catch(reportSettingsLoadError);
    }
  }

  function applyProviderSettings(nextSettings) {
    settings = {
      ...settings,
      providers: nextSettings.providers,
      local_models: nextSettings.local_models,
    };
    context.onSettingsCommit(settings);
  }

  function reconcileCommittedSections(response, sections) {
    if (savedDuringRead) {
      savedDuringRead.push(...sections);
      return;
    }
    // The server also publishes an invalidation for our own write. The
    // resulting read already reconciled it if the saved bindings agree.
    if (
      predatesSettingsInvalidation(response, latestSettingsInvalidation) &&
      !settingsRefreshPending &&
      !(
        latestInvalidationRead?.invalidation === latestSettingsInvalidation &&
        sameSettingsSections(
          latestInvalidationRead.settings,
          settings,
          sections,
        )
      )
    )
      requestSettingsRefresh();
  }

  function reportSettingsLoadError(error) {
    context.reportSettingsError(`${t('settings.loadError')} ${error.message}`);
  }

  async function refreshProviderSettings() {
    const generation = ++providerRefreshGeneration;
    providerRefreshPending = true;
    try {
      const nextSettings = await getSettings();
      if (generation !== providerRefreshGeneration) return;
      // Provider invalidations also refresh local Model context limits. Other
      // editors retain their own baseline and pending draft; a Provider refresh
      // must neither remount them nor turn remote values into local edits.
      applyProviderSettings(nextSettings);
    } catch (error) {
      if (generation === providerRefreshGeneration) throw error;
    } finally {
      if (generation === providerRefreshGeneration)
        providerRefreshPending = false;
    }
  }

  async function loadSettings() {
    loading = true;
    loadError = '';

    const requestedModelsToken = context.modelsRefreshToken;
    try {
      const nextSettings = await getSettings();
      if (disposed) return;
      applySettings(nextSettings);
      lastModelsRefreshToken = context.modelsRefreshToken;
      // A Provider panel mounted on this first snapshot has not seen the
      // token change. Start the refresh here before handing off to its watcher.
      if (requestedModelsToken !== lastModelsRefreshToken)
        void refreshProviderSettings().catch(reportSettingsLoadError);
    } catch (error) {
      if (!disposed) loadError = `${t('settings.loadError')} ${error.message}`;
    } finally {
      if (!disposed) {
        loading = false;
        void refreshOpenEditors();
      }
    }
  }

  function requestSettingsRefresh() {
    settingsRefreshPending = true;
    void refreshOpenEditors();
  }

  async function refreshOpenEditors() {
    if (loading || disposed || refreshingSettings || !settings) return;
    refreshingSettings = true;
    try {
      while (settingsRefreshPending && !disposed) {
        settingsRefreshPending = false;
        const invalidation = latestSettingsInvalidation;
        const providerGeneration = providerRefreshGeneration;
        savedDuringRead = [];
        let next;
        try {
          next = await getSettings();
        } catch (error) {
          if (savedDuringRead.length) settingsRefreshPending = true;
          if (!disposed && !settingsRefreshPending)
            reportSettingsLoadError(error);
          continue;
        }
        if (disposed) return;
        if (!sameSettingsSections(next, settings, savedDuringRead))
          settingsRefreshPending = true;
        if (settingsRefreshPending) continue;
        latestInvalidationRead = { invalidation, settings: next };
        if (providerGeneration === providerRefreshGeneration) {
          // This snapshot supersedes any earlier provider-only read.
          providerRefreshGeneration++;
          providerRefreshPending = false;
        } else {
          // A provider-only read or save started after this full read.
          next = {
            ...next,
            providers: settings.providers,
            local_models: settings.local_models,
          };
        }
        applySettings(next);
        context.onSettingsCommit(settings);
      }
    } finally {
      savedDuringRead = null;
      refreshingSettings = false;
    }
  }
  return {
    get settings() {
      return settings;
    },
    get loading() {
      return loading;
    },
    get error() {
      return loadError;
    },
    load: loadSettings,
    commit: commitSettings,
    commitGeneral: commitGeneralSettings,
    commitWeb: commitWebSettings,
    commitProviders: commitProviderSettings,
    refreshProviders: refreshProviderSettings,
  };
}
