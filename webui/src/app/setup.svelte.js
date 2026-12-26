import { isOperational } from '$lib/onboarding.js';
import { setApplicationTimeZone } from '$lib/dateTimePrefs.svelte.js';
import { finishSetup, getSettings, getSetup } from '$lib/api.js';
import { applyAppearanceSettings } from '$lib/appearancePrefs.svelte.js';
import { applyArchiveSettings } from '$lib/archiveRetention.svelte.js';

export function createAppSetup(context) {
  let settings = $state(null);
  let setupState = $state(null);
  let onboardingActive = $state(false);
  let lastRefreshToken = null;
  let lastSetupToken = null;
  let settingsRequest = 0;
  let pendingSettings = null;
  let setupRequest = 0;
  let disposed = false;
  let evaluated = false;
  let operational = $derived(isOperational(settings));

  async function loadSetup() {
    const request = ++setupRequest;
    try {
      const result = await getSetup();
      if (disposed || request !== setupRequest) return;
      setupState = result;
      if (!evaluated) {
        evaluated = true;
        onboardingActive = result.auto_show === true;
      }
      // Completion is durable, but an open guide stays open while the user
      // chooses optional components after saving their first Model.
    } catch {
      // A failed read is not evidence that setup is pending.
    }
  }

  function readSettings() {
    const token = context.modelsRefreshToken;
    if (pendingSettings && pendingSettings.token === token)
      return pendingSettings.read;
    const request = ++settingsRequest;
    const read = fetchSettings(request).finally(() => {
      if (request === settingsRequest) pendingSettings = null;
    });
    pendingSettings = { token, read };
    return read;
  }

  function acceptEditorSettings(value) {
    // Settings editors can publish a newer snapshot while this owner is
    // still loading. Its earlier reply must not restore global preferences.
    if (disposed) return;
    settingsRequest += 1;
    pendingSettings = null;
    settings = value;
  }

  async function fetchSettings(request) {
    const result = await getSettings();
    if (disposed) return null;
    if (request !== settingsRequest) return pendingSettings?.read ?? settings;
    settings = result;
    setApplicationTimeZone(result?.general?.timezone);
    applyAppearanceSettings(result?.appearance);
    applyArchiveSettings(result?.archive);
    return result;
  }

  async function loadAppSettings() {
    const setupRead = loadSetup();
    try {
      await readSettings();
    } catch {
      // Keep the last settings projection during a connection failure.
    } finally {
      await setupRead;
    }
  }

  $effect(() => {
    const token = context.modelsRefreshToken;
    if (lastRefreshToken !== null && token !== lastRefreshToken)
      void loadAppSettings();
    lastRefreshToken = token;
  });

  $effect(() => {
    const token = context.setupRefreshToken;
    if (lastSetupToken !== null && token !== lastSetupToken) void loadSetup();
    lastSetupToken = token;
  });

  const closeOnboarding = () => {
    onboardingActive = false;
    evaluated = true;
    void loadAppSettings();
  };

  async function dismissOnboarding() {
    if (!onboardingActive) return true;
    const result = await finishSetup();
    if (!disposed) {
      setupState = result;
      closeOnboarding();
    }
    return true;
  }

  const reopenOnboarding = () => {
    evaluated = true;
    onboardingActive = true;
  };

  return {
    get settings() {
      return settings;
    },
    acceptEditorSettings,
    acceptLayoutSettings(value) {
      // Layout recovery reads can predate saves by other editors.
      const current = settings ?? value;
      acceptEditorSettings({
        ...current,
        appearance: {
          ...current.appearance,
          ui_layout: value.appearance.ui_layout,
        },
      });
    },
    refreshSettings() {
      pendingSettings = null;
      return readSettings().catch(() => {});
    },
    readSettings,
    get state() {
      return setupState;
    },
    get onboardingActive() {
      return onboardingActive;
    },
    get operational() {
      return operational;
    },
    loadAppSettings,
    closeOnboarding,
    completeOnboarding() {
      closeOnboarding();
      context.selectView('chat');
    },
    dismissOnboarding,
    reopenOnboarding,
    acceptState(result) {
      setupRequest += 1;
      setupState = result;
    },
    destroy() {
      disposed = true;
      settingsRequest += 1;
      setupRequest += 1;
    },
  };
}
