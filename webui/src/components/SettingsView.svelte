<script>
  import '$lib/i18n/installViews.js';
  import '../styles/settings.css';
  import SecondaryPane from './ui/SecondaryPane.svelte';
  import {
    settingsPages,
    panelById,
    modelTasksBySection,
  } from '$lib/settingsView/catalog.js';
  import { createSettingsPageNavigation } from '$lib/settingsView/pageNavigation.svelte.js';
  import { getAppChats } from '$lib/appChats.svelte.js';
  import { onDestroy, onMount, tick, untrack } from 'svelte';

  import SettingsActivityPanel from './settings/SettingsActivityPanel.svelte';
  import ContributionSurface from './extensions/ContributionSurface.svelte';
  import LazyContent from './ui/LazyContent.svelte';
  import { loadComponent } from '$lib/lazyContent.js';
  import { settingsPanelLoaders } from '$lib/settingsView/panelLoaders.js';
  import Banner from './ui/Banner.svelte';
  import Button from './ui/Button.svelte';
  import Dropdown from './Dropdown.svelte';
  import EmptyState from './ui/EmptyState.svelte';
  import InfoHint from './ui/InfoHint.svelte';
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
  import { createStandaloneNavigation } from '$lib/navigation.svelte.js';

  import {
    SETTINGS_LAYOUT_CLASS,
    describeSecretStoreProblem,
  } from '$lib/settingsView.js';

  const noop = () => {};
  // The pages where credentials are entered (Provider keys and sign-ins, web
  // service keys, Channel tokens, Extension secrets, named credentials and
  // Agent Secrets).
  const CREDENTIAL_PAGES = new Set([
    'providers',
    'tools',
    'integrations',
    'secrets',
  ]);
  let {
    // The place is `[page]` or `[page, section]`, or `[page, subPage]` on a
    // page with sub-pages (an Archive entry or Debug trace); an App
    // deep link may name a page or a section id alone. An empty place shows
    // the General page.
    navigation = createStandaloneNavigation(),
    providerAuthEvent = null,
    connectProvider = null,
    disconnectProvider = null,
    onToast = noop,
    onSettingsCommit = noop,
    onNavigateToAgentDefaults = noop,
    agents = [],
    projects = [],
    desktopCapabilities = null,
    quickChatRevision = 0,
    // The app-level Desktop Voice owner (see app/desktop.svelte.js).
    desktopVoice = null,
    // The app-level window zoom owner in a Desktop that offers it, else null
    // (see app/desktopZoom.svelte.js).
    desktopZoom = null,
    debugTracesRefreshToken = 0,
    onOpenSetupGuide = noop,
    modelsRefreshToken = 0,
    // The latest pushed Recall index status, applied by the Conversation
    // search panel.
    recallIndexStatus = null,
    // The server's running downloads, installations and indexing passes,
    // kept current by its pushes; General shows them at the top.
    backgroundActivity = [],
    // The `secrets` projection of `data_store.status`; the pages that manage
    // credentials warn while the Secret Store cannot be read.
    secretStore = null,
    clientsRefreshToken = 0,
    // Paired Devices and decided pairings changed (Access & devices).
    devicesRefreshToken = 0,
    // Saved credentials changed (Credentials).
    credentialsRefreshToken = 0,
    // Agent Secrets, Secret requests or their Sources changed (Secrets).
    agentSecretsRefreshToken = 0,
    channelsRefreshToken = 0,
    archiveRefreshToken = 0,
    agentsRefreshToken = 0,
    projectsRefreshToken = 0,
    sessionsRefreshToken = 0,
    // A Librarian pass starts and ends as a Skills change.
    skillsRefreshToken = 0,
    // Opens a Session in Chat (Skill maintenance opens the Librarian's).
    onOpenSession = noop,
    initialScrollPosition = null,
    onScrollPositionChange = noop,
    // The App's Extension invalidations (see app/extensions.svelte.js).
    subscribeExtensionInvalidations = null,
  } = $props();

  const secretStoreProblem = $derived(describeSecretStoreProblem(secretStore));
  const appChats = getAppChats();

  export function handleProviderAuthCompleted(event) {
    providersPanel?.handleProviderAuthCompleted(event);
  }

  export function getScrollPosition() {
    return pageNavigation.captureScrollPosition();
  }

  let pages = $derived(settingsPages(desktopCapabilities));
  let mobileSectionOptions = $derived(
    pages.map((page) => ({
      value: page.id,
      label: page.label(),
    })),
  );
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
  let providersPanel = $state(null);
  let lastModelsRefreshToken = untrack(() => modelsRefreshToken);
  let visitedPages = $state({});
  let searchPages = $state({});
  let searchLoading = $state(false);
  let searchLoadError = $state(false);
  const pageNavigation = createSettingsPageNavigation({
    get navigation() {
      return navigation;
    },
    get pages() {
      return pages;
    },
    get loading() {
      return loading;
    },
    get initialScrollPosition() {
      return initialScrollPosition;
    },
    get onScrollPositionChange() {
      return onScrollPositionChange;
    },
    get onNavigateToAgentDefaults() {
      return onNavigateToAgentDefaults;
    },
  });

  // Remember where the user was working when focus moves into the chat.
  // Only explicit field and option metadata can reach the specialist.
  let lastSettingsTarget = null;
  let settingsChat = null;
  onDestroy(() => settingsChat?.close());
  function trackChatTarget(event) {
    lastSettingsTarget = event.target;
  }

  function getUiContext() {
    const context = { view: 'settings', docs: 'references/configuration.md' };
    if (pageNavigation.searchActive) return { ...context, page: 'search' };
    const { page, sectionId, subPlace } = pageNavigation.shownPlace;
    context.page = page.id;
    const container = pageNavigation.scrollContainer;
    const viewport = container?.getBoundingClientRect();
    const visible = (element) => {
      if (!container?.contains(element) || element.closest('[hidden]'))
        return false;
      const rect = element.getBoundingClientRect();
      return rect.bottom >= viewport.top && rect.top <= viewport.bottom;
    };
    const target =
      lastSettingsTarget && visible(lastSettingsTarget)
        ? lastSettingsTarget
        : null;
    const section =
      target?.closest('[data-settings-section]') ??
      [...(container?.querySelectorAll('[data-settings-section]') ?? [])].find(
        visible,
      );
    context.section =
      section?.dataset.settingsSection ||
      sectionId ||
      (subPlace.length ? page.subPages : page.sections[0]);
    const field = target?.closest('[data-setting-path]');
    if (field) {
      context.field = field.dataset.settingPath;
      const options = field.dataset.settingOptions?.split(' ').filter(Boolean);
      if (options?.length) context.options = options;
    }
    return context;
  }

  function openSettingsChat() {
    settingsChat = appChats.openSpecialist({
      profile: 'app',
      key: 'settings',
      title: t('appChat.settingsTitle'),
      getUiContext,
    });
  }

  // Keep editors the user has actually opened, including drafts and sign-ins.
  $effect(() => {
    visitedPages[pageNavigation.activePageId] = true;
  });

  $effect(() => {
    if (!pageNavigation.searchActive || loading) return;
    const remaining = [...pages];
    const pending = [];
    let current = true;
    searchLoading = true;
    searchLoadError = false;

    // Quick searches can use the current page immediately. Let the browser
    // handle input between other pages, without a slow import holding them up.
    let timer = setTimeout(nextPage, 100);
    function nextPage() {
      const page = remaining.shift();
      searchPages[page.id] = true;
      for (const id of page.sections) {
        pending.push(
          Promise.resolve(loadComponent(settingsPanelLoaders[id])).catch(() => {
            if (current) searchLoadError = true;
          }),
        );
      }
      if (remaining.length) {
        timer = setTimeout(nextPage, 0);
      } else {
        void Promise.all(pending).then(async () => {
          await tick();
          if (current) {
            pageNavigation.refreshSearchResults();
            searchLoading = false;
          }
        });
      }
    }
    return () => {
      current = false;
      clearTimeout(timer);
      searchPages = {};
    };
  });

  // Before Providers has ever opened there is no panel to handle catalog
  // invalidations. Refresh its projection here; after mounting, the panel
  // retains its existing modal-aware refresh gate.
  $effect(() => {
    const token = modelsRefreshToken;
    if (loading) return;
    if (token !== lastModelsRefreshToken) {
      if (!providersPanel)
        void refreshProviderSettings().catch(reportSettingsLoadError);
    }
    lastModelsRefreshToken = token;
  });

  onMount(() => {
    loadSettings();
    const unsubscribe = subscribeExtensionInvalidations?.(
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

  // The single settings error seam: a panel's `onError` funnels here. A
  // non-empty message becomes a sticky error toast (a transport/server failure
  // the user must acknowledge); the empty-string "clear" calls panels make on a
  // fresh attempt are simply ignored, since a toast is dismissed by the user,
  // not by the next keystroke. Panels already build a full sentence, so it is
  // the toast body under a generic error title.
  function reportSettingsError(message) {
    if (!message) {
      return;
    }
    onToast({
      title: t('errors.appError'),
      message,
      variant: 'error',
    });
  }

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
    onSettingsCommit(settings);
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
    settings = {
      ...settings,
      providers: nextSettings.providers,
      local_models: nextSettings.local_models,
    };
    onSettingsCommit(settings);
    reconcileCommittedSections(response, ['providers', 'local_models']);
    if (refreshAfterCommit) {
      // A Model-refresh result may predate another Provider change. Re-read
      // after its commit rather than losing the pending invalidation.
      void refreshProviderSettings().catch(reportSettingsLoadError);
    }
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
    reportSettingsError(`${t('settings.loadError')} ${error.message}`);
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
      settings = {
        ...settings,
        providers: nextSettings.providers,
        local_models: nextSettings.local_models,
      };
      onSettingsCommit(settings);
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
    // The loaded content shows the current place afresh, also after a retry.
    pageNavigation.appliedPlaceKey = null;

    const requestedModelsToken = modelsRefreshToken;
    try {
      const nextSettings = await getSettings();
      if (disposed) return;
      applySettings(nextSettings);
      lastModelsRefreshToken = modelsRefreshToken;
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
        onSettingsCommit(settings);
      }
    } finally {
      savedDuringRead = null;
      refreshingSettings = false;
    }
  }
</script>

{#snippet panelContent(panelId, active, Panel)}
  {#if panelId === 'preferences'}
    <Panel
      page="preferences"
      {settings}
      {onOpenSetupGuide}
      onCommit={commitGeneralSettings}
      onError={reportSettingsError}
    />
  {:else if panelId === 'providers'}
    <Panel
      bind:this={providersPanel}
      {settings}
      visible={true}
      {providerAuthEvent}
      {connectProvider}
      {disconnectProvider}
      onCommitProviderSettings={commitProviderSettings}
      {onToast}
      onError={(message) => reportSettingsError(message)}
      onRefreshProviderSettings={refreshProviderSettings}
      {modelsRefreshToken}
    />
  {:else if panelId === 'channels'}
    <Panel
      {active}
      {onToast}
      {channelsRefreshToken}
      {agentsRefreshToken}
      onError={(message) => reportSettingsError(message)}
    />
  {:else if panelId === 'extensions'}
    <Panel
      {onToast}
      {subscribeExtensionInvalidations}
      {agentsRefreshToken}
      onError={(message) => reportSettingsError(message)}
    />
  {:else if panelId === 'credentials'}
    <Panel {credentialsRefreshToken} {onToast} />
  {:else if panelId === 'agent_secrets'}
    <Panel {agentSecretsRefreshToken} {agents} {onToast} />
  {:else if panelId === 'live_voice_model'}
    <Panel
      {active}
      {settings}
      onCommit={(next) => commitSettings(next, ['model_tasks.live_voice'])}
      onError={(message) => reportSettingsError(message)}
      {onOpenSession}
      {onToast}
      shortcutAvailable={desktopCapabilities?.liveHotkey === true}
      {modelsRefreshToken}
      {agentsRefreshToken}
      {sessionsRefreshToken}
    />
  {:else if modelTasksBySection[panelId]}
    <Panel
      {active}
      taskTypes={modelTasksBySection[panelId]}
      {settings}
      onCommit={(next) =>
        commitSettings(
          next,
          modelTasksBySection[panelId].map((task) => `model_tasks.${task}`),
        )}
      onError={(message) => reportSettingsError(message)}
      {modelsRefreshToken}
    />
  {:else if panelId === 'session_titles'}
    <Panel
      {settings}
      onCommit={(next) => commitSettings(next, ['session_titles'])}
      onError={(message) => reportSettingsError(message)}
      {modelsRefreshToken}
    />
  {:else if panelId === 'recall'}
    <Panel
      {active}
      {settings}
      onCommit={(next) =>
        commitSettings(next, ['recall', 'model_tasks.text_embedding'])}
      onError={(message) => reportSettingsError(message)}
      {modelsRefreshToken}
      {recallIndexStatus}
    />
  {:else if panelId === 'external_history'}
    <Panel {agents} {projects} {onOpenSession} />
  {:else if panelId === 'voice_controls'}
    <Panel
      {active}
      {agents}
      {projects}
      wakewordAvailable={desktopCapabilities?.wakeword === true}
      {desktopVoice}
      {onToast}
    />
  {:else if panelId === 'microphone'}
    <Panel
      {settings}
      microphoneAvailable={desktopCapabilities?.microphone === true}
      {desktopVoice}
      {onToast}
      onCommit={(next) => commitSettings(next, ['speech'])}
      onError={(message) => reportSettingsError(message)}
    />
  {:else if panelId === 'web_fetch'}
    <Panel
      {settings}
      onCommit={(next, variable) =>
        commitWebSettings(next, 'web_fetch', variable)}
      {onToast}
      onError={(message) => reportSettingsError(message)}
    />
  {:else if panelId === 'web_search'}
    <Panel
      {settings}
      onCommit={(next, variable) =>
        commitWebSettings(next, 'web_search', variable)}
      {onToast}
      onError={(message) => reportSettingsError(message)}
    />
  {:else if panelId === 'subagents'}
    <Panel
      {settings}
      onCommit={(next) => commitSettings(next, ['subagents'])}
      onError={(message) => reportSettingsError(message)}
    />
  {:else if panelId === 'reflection'}
    <Panel
      {settings}
      onCommit={(next) => commitSettings(next, ['reflection'])}
      onError={(message) => reportSettingsError(message)}
    />
  {:else if panelId === 'librarian'}
    <Panel
      {settings}
      {agents}
      onCommit={(next) => commitSettings(next, ['librarian'])}
      onError={(message) => reportSettingsError(message)}
      {onOpenSession}
      {modelsRefreshToken}
      {agentsRefreshToken}
      {skillsRefreshToken}
    />
  {:else if panelId === 'notifications'}
    <Panel
      {settings}
      onCommit={(next) => commitSettings(next, ['notifications'])}
      onError={(message) => reportSettingsError(message)}
    />
  {:else if panelId === 'appearance'}
    <Panel
      {settings}
      {desktopZoom}
      {active}
      onCommit={(next) => commitSettings(next, ['appearance'])}
      onTimezoneCommit={(next) => commitGeneralSettings(next, 'timezone')}
      onError={(message) => reportSettingsError(message)}
    />
  {:else if panelId === 'archive_retention'}
    <Panel
      {settings}
      onCommit={(next) => commitSettings(next, ['archive'])}
      onError={(message) => reportSettingsError(message)}
    />
  {:else if panelId === 'archive_entries'}
    <Panel
      navigation={pageNavigation.archiveNavigation}
      {active}
      {agents}
      {projects}
      {archiveRefreshToken}
      {agentsRefreshToken}
      {projectsRefreshToken}
      {sessionsRefreshToken}
      {onToast}
    />
  {:else if panelId === 'debug_capture'}
    <Panel
      {settings}
      onCommit={(next) => commitSettings(next, ['debug'])}
      onError={(message) => reportSettingsError(message)}
    />
  {:else if panelId === 'debug_speech'}
    <Panel {settings} {active} {debugTracesRefreshToken} />
  {:else if panelId === 'debug_traces'}
    <Panel
      {settings}
      {active}
      navigation={pageNavigation.debugNavigation}
      {debugTracesRefreshToken}
    />
  {:else if panelId === 'server'}
    <Panel
      {settings}
      {clientsRefreshToken}
      {onOpenSetupGuide}
      onCommit={commitGeneralSettings}
      onError={(message) => reportSettingsError(message)}
    />
  {:else if panelId === 'access'}
    <Panel {devicesRefreshToken} {onToast} />
  {:else if panelId === 'computers'}
    <Panel {agentsRefreshToken} {onToast} />
  {:else if panelId === 'desktop_connection'}
    <Panel {onToast} />
  {:else if panelId === 'desktop_quick_chat'}
    <Panel {agents} {projects} revision={quickChatRevision} />
  {:else if panelId === 'computer_sharing'}
    <Panel />
  {:else if panelId === 'desktop_dictation'}
    <Panel {onToast} />
  {/if}
{/snippet}

<section class={SETTINGS_LAYOUT_CLASS} aria-label={t('settings.title')}>
  <SecondaryPane
    paneKey="settings"
    tag="nav"
    class="settings-nav"
    aria-label={t('settings.sections')}
  >
    <div class="settings-nav-head secondary-pane__header">
      <span class="settings-nav-title secondary-pane__title">
        {t('settings.title')}
      </span>
    </div>
    <div class="settings-search secondary-pane__pinned">
      <div class="settings-search-field">
        <svg
          class="settings-search-icon"
          viewBox="0 0 16 16"
          width="16"
          height="16"
          fill="none"
          stroke="currentColor"
          aria-hidden="true"
          ><circle cx="7" cy="7" r="4.5" /><path d="m10.5 10.5 3 3" /></svg
        >
        <input
          class="settings-search-input"
          type="search"
          spellcheck="false"
          autocomplete="off"
          value={pageNavigation.searchQuery}
          oninput={pageNavigation.handleSearchInput}
          onkeydown={pageNavigation.handleSearchKeydown}
          placeholder={t('settings.search.placeholder')}
          aria-label={t('settings.search.label')}
        />
      </div>
      {#if appChats}
        <Button
          variant="tertiary"
          icon
          ariaLabel={t('appChat.askSettings')}
          tooltip={t('appChat.askSettings')}
          onClick={openSettingsChat}
          ><svg
            width="16"
            height="16"
            viewBox="0 0 16 16"
            fill="none"
            stroke="currentColor"
            stroke-linejoin="round"
            aria-hidden="true"
            ><path
              d="M3 2.5h10a1 1 0 0 1 1 1v7a1 1 0 0 1-1 1H7l-4 3v-3a1 1 0 0 1-1-1v-7a1 1 0 0 1 1-1Z"
            /></svg
          >
        </Button>
      {/if}
    </div>
    <div class="settings-desktop-index secondary-pane__scroll secondary-list">
      {#each pages as page (page.id)}
        <button
          class="snav-item secondary-list__item"
          class:active={!pageNavigation.searchActive &&
            page.id === pageNavigation.activePageId}
          type="button"
          aria-current={!pageNavigation.searchActive &&
          page.id === pageNavigation.activePageId
            ? 'page'
            : undefined}
          onclick={() => pageNavigation.openDestination(page.id)}
          >{page.label()}</button
        >
      {/each}
    </div>
    <div class="settings-mobile-section-picker">
      <Dropdown
        id="settings-mobile-section"
        value={pageNavigation.activePageId}
        options={mobileSectionOptions}
        ariaLabel={t('settings.sections')}
        onValueChange={pageNavigation.openDestination}
      />
    </div>
  </SecondaryPane>
  <!-- Keyboard interaction releases scroll restoration for this scrollable region. -->
  <!-- svelte-ignore a11y_no_noninteractive_tabindex, a11y_no_noninteractive_element_interactions -->
  <div
    class="settings-content page-scroll"
    role="region"
    aria-label={t('settings.content')}
    tabindex="0"
    bind:this={pageNavigation.scrollContainer}
    onscroll={pageNavigation.handleContentScroll}
    onwheel={pageNavigation.releaseRestore}
    ontouchstart={pageNavigation.releaseRestore}
    onfocusin={trackChatTarget}
    onpointerdown={(event) => {
      pageNavigation.releaseRestore();
      trackChatTarget(event);
    }}
    onkeydown={pageNavigation.releaseRestore}
  >
    <div class="s-doc" bind:this={pageNavigation.documentRoot}>
      {#if loading}
        <Banner variant="neutral">{t('settings.loading')}</Banner>
      {:else if loadError}
        <Banner variant="error"
          ><span>{loadError}</span><Button
            variant="secondary"
            onClick={loadSettings}>{t('common.retry')}</Button
          ></Banner
        >
      {:else}
        {#if pageNavigation.searchActive}
          <header class="settings-page-heading">
            <h2 class="view-header__title">{t('settings.search.results')}</h2>
            <p class="view-header__subtitle" role="status">
              {#if searchLoading}
                {t('settings.loading')}
              {:else}
                {t('settings.search.resultCount', {
                  count: pageNavigation.searchResults.length,
                })}
              {/if}
            </p>
          </header>
          {#if searchLoadError}
            <Banner variant="error" role="alert">
              <span>{t('common.viewLoadError')}</span>
              <Button
                variant="secondary"
                onClick={() => window.location.reload()}
              >
                {t('common.reloadPage')}
              </Button>
            </Banner>
          {/if}
          <div class="settings-search-results" aria-busy={searchLoading}>
            {#each pageNavigation.searchResults as result (result.key)}
              <Button
                class="settings-search-result"
                onClick={() => pageNavigation.openResult(result)}
              >
                <span class="settings-search-result__title"
                  >{pageNavigation.resultTitle(result)}</span
                >
                <span class="settings-search-result__description"
                  >{pageNavigation.resultLocation(result)}</span
                >
              </Button>
            {:else}
              {#if !searchLoading && !searchLoadError}
                <EmptyState
                  density="compact"
                  description={t('settings.search.noMatches')}
                />
              {/if}
            {/each}
          </div>
        {/if}
        <div class="settings-editors" bind:this={pageNavigation.editorsElement}>
          {#each pages as page (page.id)}
            <!-- A shown sub-page replaces its page's heading and other sections. -->
            {@const subPage =
              pageNavigation.subPageShown &&
              pageNavigation.activePageId === page.id}
            <article
              class="settings-page"
              class:settings-page--sub-page={subPage}
              data-settings-page={page.id}
              hidden={pageNavigation.searchActive ||
                pageNavigation.activePageId !== page.id}
              aria-labelledby={'settings-page-' + page.id}
            >
              <header class="settings-page-heading" hidden={subPage}>
                <h2
                  id={'settings-page-' + page.id}
                  class="view-header__title"
                  tabindex="-1"
                >
                  {page.label()}
                </h2>
                <p class="view-header__subtitle">{page.description()}</p>
              </header>
              {#if page.id === 'providers'}
                <p class="settings-related">
                  {t('settings.agentShortcut.hint')}
                  <button
                    type="button"
                    class="settings-defaults-link"
                    onclick={pageNavigation.navigateToDefaults}
                  >
                    {t('agents.shared.title')}<span aria-hidden="true">↗</span>
                  </button>
                </p>
              {/if}
              <!-- Only while something runs or needs attention; not a section,
                   so search and navigation never lead to it. -->
              {#if secretStoreProblem && CREDENTIAL_PAGES.has(page.id)}
                <Banner variant="error" data-secret-store-problem>
                  {secretStoreProblem}
                </Banner>
              {/if}
              {#if page.id === 'general' && backgroundActivity.length > 0}
                <SettingsActivityPanel
                  activities={backgroundActivity}
                  onOpen={pageNavigation.openDestination}
                  onError={(message) => reportSettingsError(message)}
                />
              {/if}
              {#each page.sections as panelId (panelId)}
                {@const panel = panelById.get(panelId)}
                <section
                  class="settings-editor s-section"
                  data-settings-section={panelId}
                  hidden={pageNavigation.searchActive ||
                    pageNavigation.activePageId !== page.id ||
                    (subPage && panelId !== page.subPages)}
                  aria-labelledby={page.sections.length === 1
                    ? 'settings-page-' + page.id
                    : 'settings-section-' + panelId}
                >
                  {#if page.sections.length > 1}
                    <header
                      class="settings-section-heading s-section__head"
                      hidden={subPage}
                    >
                      <h3
                        class="s-section__title"
                        id={'settings-section-' + panelId}
                        tabindex="-1"
                      >
                        {panel.label()}
                        {#if panel.help}
                          <InfoHint text={panel.help()} />
                        {/if}
                      </h3>
                    </header>
                  {/if}
                  <div class="settings-editor-body s-section__body">
                    {#if visitedPages[page.id] || pageNavigation.activePageId === page.id || searchPages[page.id]}
                      {#snippet builtInPanel()}
                        <LazyContent load={settingsPanelLoaders[panelId]}>
                          {#snippet children(Panel)}
                            {@render panelContent(
                              panelId,
                              !pageNavigation.searchActive &&
                                pageNavigation.activePageId === page.id &&
                                (!subPage || panelId === page.subPages),
                              Panel,
                            )}
                          {/snippet}
                        </LazyContent>
                      {/snippet}
                      <ContributionSurface
                        surface="settings.sections"
                        context={{
                          settings_section: panelId,
                          view: 'settings',
                        }}
                        builtins={[
                          {
                            id: `core:settings.${panelId}`,
                            title: panel.label(),
                            order: 0,
                            render: builtInPanel,
                          },
                        ]}
                      />
                    {/if}
                  </div>
                </section>
              {/each}
            </article>
          {/each}
        </div>
      {/if}
    </div>
  </div>
</section>
