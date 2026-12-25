// @vitest-environment jsdom

import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { flushSync, mount } from 'svelte';

import { t } from '../../lib/i18n.js';
import { trackSettingsResponse } from '../../lib/settingsResponseOrder.js';
import { createStandaloneNavigation } from '../../lib/navigation.svelte.js';
import {
  dateTimePrefs,
  setApplicationTimeZone,
} from '../../lib/dateTimePrefs.svelte.js';
import {
  applyAppearanceSettings,
  appearancePrefs,
} from '../../lib/appearancePrefs.svelte.js';
import {
  agentsPayload,
  buttonByAriaLabel,
  buttonByText,
  channelConfig,
  cleanupSettingsViewHarness,
  createSettingsRpcMock,
  flushAsyncUpdates,
  getButton,
  getSettingsUpdateCalls,
  getSimpleTrigger,
  openRecallPanel,
  openSearchableDropdown,
  openSettingsSection,
  openSimpleDropdown,
  openSubAgentsPanel,
  openWebSearchPanel,
  recallIndexStatusPayload,
  resetSettingsViewHarness,
  rpcMock,
  saveStateText,
  selectSearchableOption,
  selectSimpleOption,
  setInputValue,
  settingsPayload,
  settleSettingsPanels,
  waitForCondition,
} from './SettingsView.support.js';
import { reactiveProps } from './reactiveProps.support.svelte.js';
import { settingsPanelLoaders } from '../../lib/settingsView/panelLoaders.js';

vi.mock('svelte', async () => {
  return import('../../../node_modules/svelte/src/index-client.js');
});

const { default: SettingsView } = await import('../SettingsView.svelte');
// Compile panel fixtures before the test clock starts. The view still decides
// when to request and mount them; first-use compilation is not polling behavior.
await Promise.all(Object.values(settingsPanelLoaders).map((load) => load()));

async function clickButton(label) {
  getButton(label).click();
  flushSync();
  await settleSettingsPanels();
}

async function search(query) {
  const input = document.querySelector('input[type="search"]');
  input.value = query;
  input.dispatchEvent(new Event('input', { bubbles: true }));
  flushSync();
  if (query.trim())
    await waitForCondition(
      () =>
        !document.querySelector('.settings-search-results[aria-busy="true"]'),
      150,
      10,
    );
  await settleSettingsPanels();
  return input;
}

function isSectionHidden(sectionId) {
  return document.querySelector(`[data-settings-section="${sectionId}"]`)
    .hidden;
}

function searchResultRows() {
  return Array.from(
    document.querySelectorAll('.settings-search-result'),
    (result) => ({
      title: result.querySelector('.settings-search-result__title').textContent,
      location: result.querySelector('.settings-search-result__description')
        .textContent,
    }),
  );
}

function searchLocation(page, section) {
  return t('settings.search.location', { page, section });
}

async function openFirstSearchResult() {
  document.querySelector('.settings-search-result').click();
  await new Promise((resolve) => setTimeout(resolve, 0));
  flushSync();
}

describe('SettingsView', () => {
  let mountedComponent;

  beforeEach(() => {
    resetSettingsViewHarness();
    mountedComponent = null;
  });

  afterEach(async () => {
    mountedComponent = await cleanupSettingsViewHarness(mountedComponent);
    vi.restoreAllMocks();
  });

  async function mountSettings(options = {}, props = {}) {
    rpcMock.mockImplementation(createSettingsRpcMock(options));
    mountedComponent = mount(SettingsView, { target: document.body, props });
    flushSync();
    await settleSettingsPanels();
  }

  it.each(['initial load', 'released save'])(
    'leaves the App settings alone when a %s settles after unmount',
    async (operation) => {
      const pending = Promise.withResolvers();
      const onSettingsCommit = vi.fn();
      const backend = createSettingsRpcMock();
      const heldMethod =
        operation === 'initial load' ? 'settings.get' : 'settings.update';
      rpcMock.mockImplementation((method, params) =>
        method === heldMethod ? pending.promise : backend(method, params),
      );
      mountedComponent = mount(SettingsView, {
        target: document.body,
        props: { onSettingsCommit },
      });
      flushSync();
      expect(rpcMock).toHaveBeenCalledExactlyOnceWith('settings.get');
      if (operation === 'released save') {
        await openSubAgentsPanel();
        setInputValue('#settings-subagents-max-depth', '6');
        getButton('Save').click();
        expect(getSettingsUpdateCalls()).toHaveLength(1);
      }
      mountedComponent = await cleanupSettingsViewHarness(mountedComponent);

      setApplicationTimeZone('Europe/Berlin');
      try {
        const saved = settingsPayload();
        saved.general.timezone = 'America/New_York';
        pending.resolve(saved);
        await flushAsyncUpdates();
        expect(dateTimePrefs.timeZone).toBe('Europe/Berlin');
        expect(onSettingsCommit).not.toHaveBeenCalled();
      } finally {
        setApplicationTimeZone('UTC');
      }
    },
  );

  function tavilySettings(configured) {
    const settings = settingsPayload();
    for (const section of ['web_search', 'web_fetch']) {
      settings[section] = {
        ...settings[section],
        provider: 'tavily',
        available_providers: ['tavily'],
        services: [{ id: 'tavily', api_key_env: 'TAVILY_API_KEY', configured }],
      };
    }
    return settings;
  }

  async function saveSearchKey() {
    const key = '#settings-web-search-api-key';
    setInputValue(key, 'placeholder');
    document
      .querySelector(key)
      .closest('form')
      .dispatchEvent(new Event('submit', { bubbles: true, cancelable: true }));
    await flushAsyncUpdates();
  }

  it('rechecks overlapping writes to the same key without waiting for a push', async () => {
    let configured = true;
    const pending = Promise.withResolvers();
    const backend = createSettingsRpcMock();
    rpcMock.mockImplementation((method, params) => {
      if (method === 'settings.get')
        return Promise.resolve(tavilySettings(configured));
      if (method !== 'settings.set_service_key') return backend(method, params);
      configured = Boolean(params.value);
      const saved = tavilySettings(configured);
      return trackSettingsResponse(
        configured ? pending.promise.then(() => saved) : Promise.resolve(saved),
      );
    });
    mountedComponent = mount(SettingsView, { target: document.body });
    flushSync();
    await openWebSearchPanel();
    getButton('Replace').click();
    flushSync();
    await saveSearchKey();
    await openSettingsSection('Tools', 'web_fetch');
    getButton('Remove').click();
    await flushAsyncUpdates();
    expect(configured).toBe(false);
    rpcMock.mockClear();
    pending.resolve();
    await flushAsyncUpdates(10);
    expect(rpcMock).toHaveBeenCalledWith('settings.get');
    const statuses = Array.from(
      document.querySelectorAll('[data-api-key]'),
      (row) => row.dataset.apiKey,
    );
    expect(statuses).toEqual(['missing', 'missing']);
  });

  it.each(['settings.set_service_key', 'settings.update'])(
    'keeps the shared key status and search count when %s replies last',
    async (late) => {
      const settings = tavilySettings(false);
      const pending = Promise.withResolvers();
      const onSettingsCommit = vi.fn();
      const backend = createSettingsRpcMock({ settings });
      rpcMock.mockImplementation(async (method, params) => {
        const result =
          method === 'settings.set_service_key'
            ? await backend('settings.get')
            : await backend(method, params);
        if (method === 'settings.set_service_key')
          for (const key of ['web_search', 'web_fetch'])
            result[key].services[0].configured = true;
        if (method === late) await pending.promise;
        return result;
      });
      mountedComponent = mount(SettingsView, {
        target: document.body,
        props: { onSettingsCommit },
      });
      flushSync();
      await openWebSearchPanel();
      vi.useFakeTimers();
      const count = '#settings-web-search-default-count';
      async function saveCount() {
        setInputValue(count, '18');
        await vi.advanceTimersByTimeAsync(800);
      }
      if (late === 'settings.update') {
        await saveCount();
        await saveSearchKey();
      } else {
        await saveSearchKey();
        await saveCount();
      }
      expect(onSettingsCommit).toHaveBeenCalledOnce();
      pending.resolve();
      await flushAsyncUpdates();
      expect(onSettingsCommit).toHaveBeenCalledTimes(2);
      const saved = onSettingsCommit.mock.lastCall[0];
      expect(saved.web_search.services[0].configured).toBe(true);
      expect(saved.web_fetch.services[0].configured).toBe(true);
      expect(document.querySelector(count).value).toBe('18');
    },
  );

  describe('layout and navigation', () => {
    it('retains editors but polls speech memory only on the visible Voice page', async () => {
      await mountSettings();
      const calls = () =>
        rpcMock.mock.calls.filter(
          ([method]) => method === 'speech.local_memory_status',
        ).length;
      expect(
        document.getElementById('settings-specialized-speech_to_text'),
      ).toBeNull();
      expect(calls()).toBe(0);

      await clickButton('Voice');
      const editor = document.getElementById(
        'settings-specialized-speech_to_text',
      );
      expect(editor).toBeTruthy();
      await flushAsyncUpdates();
      expect(calls()).toBe(1);
      await search('speech');
      await flushAsyncUpdates();
      vi.useFakeTimers();
      await vi.advanceTimersByTimeAsync(6000);
      expect(calls()).toBe(1);
      await search('');
      await flushAsyncUpdates();
      expect(calls()).toBe(2);
      await clickButton('General');
      await flushAsyncUpdates();
      await vi.advanceTimersByTimeAsync(6000);
      expect(calls()).toBe(2);
      expect(
        document.getElementById('settings-specialized-speech_to_text'),
      ).toBe(editor);
    });

    it('renders the split layout, loads settings, and keeps token-count controls absent', async () => {
      rpcMock.mockImplementation(createSettingsRpcMock());
      mountedComponent = mount(SettingsView, { target: document.body });
      flushSync();

      const root = document.body.querySelector(
        'section.settings-layout.view.active',
      );
      expect(root.firstElementChild.classList.contains('settings-nav')).toBe(
        true,
      );
      expect(root.firstElementChild.classList.contains('secondary-pane')).toBe(
        true,
      );
      expect(root.lastElementChild.classList.contains('settings-content')).toBe(
        true,
      );
      // The loading banner shows until settings.get answers.
      expect(document.querySelector('.s-doc > .banner--neutral')).toBeTruthy();
      await settleSettingsPanels();
      expect(document.querySelector('.s-doc > .banner--neutral')).toBeNull();
      expect(rpcMock).toHaveBeenCalledWith('settings.get');
      // Opening General does not mount the other pages or read their catalogs.
      expect(document.querySelector('.s-provider-card')).toBeNull();
      for (const method of [
        'extensions.list',
        'channel.list',
        'speech.local_memory_status',
      ]) {
        expect(rpcMock.mock.calls.map(([called]) => called)).not.toContain(
          method,
        );
      }
      await clickButton('Providers');
      expect(document.body.textContent).toContain('OpenAI');
      expect(document.querySelector('.s-provider-card .chip')).toBeTruthy();

      await clickButton('System');
      expect(document.body.textContent).toContain('127.0.0.1:8420');
      expect(document.body.textContent).toContain('C:/data');
      expect(document.body.textContent).not.toMatch(
        /show[_ -]?token[_ -]?counts/i,
      );
      expect(document.body.textContent).not.toMatch(/token count/i);
    });

    it('renders load failures and retries settings.get successfully', async () => {
      rpcMock.mockImplementation(createSettingsRpcMock());
      rpcMock.mockRejectedValueOnce(new Error('server offline'));
      mountedComponent = mount(SettingsView, { target: document.body });
      flushSync();

      await waitForCondition(() => document.querySelector('.banner--error'));
      expect(document.querySelector('.banner--error').textContent).toContain(
        'server offline',
      );

      await clickButton('Retry');
      expect(rpcMock).toHaveBeenNthCalledWith(1, 'settings.get');
      expect(rpcMock).toHaveBeenNthCalledWith(2, 'settings.get');
      await settleSettingsPanels();
      expect(document.querySelector('.banner--error')).toBeNull();
    });

    it('uses the compact section picker to open one Settings topic', async () => {
      await mountSettings();
      document.querySelector('.settings-content').scrollTo = vi.fn();

      const picker = document.querySelector('#settings-mobile-section');
      expect(picker.textContent).toContain('General');
      picker.click();
      flushSync();
      Array.from(document.body.querySelectorAll('.dropdown-option'))
        .find((option) => option.textContent.includes('Voice'))
        .click();
      flushSync();

      expect(picker.textContent).toContain('Voice');
      expect(isSectionHidden('speech_models')).toBe(false);
      expect(isSectionHidden('providers')).toBe(true);
    });

    it('shows running background work at the top of General only while there is some', async () => {
      const props = reactiveProps({ backgroundActivity: [] });
      await mountSettings({}, props);
      const general = () =>
        document.querySelector('[data-settings-page="general"]');
      expect(general().querySelector('[data-activity]')).toBeNull();

      props.backgroundActivity = [
        {
          id: 'local_setup:local/parakeet',
          kind: 'local_model_install',
          label: 'Parakeet',
          state: 'running',
          phase: 'downloading',
          error: '',
          message: '',
          target: 'local/parakeet',
          task_type: 'speech_to_text',
          progress: { completed: 1e8, total: 4e8, unit: 'bytes' },
        },
      ];
      flushSync();
      const row = general().querySelector('[data-activity]');
      expect(row.querySelector('.s-row-label').textContent.trim()).toBe(
        'Downloading Parakeet',
      );
      // Above the first section, without a section or heading of its own.
      const firstSection = general().querySelector('[data-settings-section]');
      expect(firstSection.dataset.settingsSection).toBe('appearance');
      expect(
        row.compareDocumentPosition(firstSection) &
          Node.DOCUMENT_POSITION_FOLLOWING,
      ).toBeTruthy();

      props.backgroundActivity = [];
      flushSync();
      expect(general().querySelector('[data-activity]')).toBeNull();
    });

    it('warns on the pages that manage credentials while the Secret Store cannot be read', async () => {
      const props = reactiveProps({ secretStore: { state: 'available' } });
      await mountSettings({}, props);
      const warnedPages = () =>
        Array.from(
          document.querySelectorAll('[data-secret-store-problem]'),
          (banner) => [
            banner.closest('[data-settings-page]').dataset.settingsPage,
            banner.textContent.trim(),
          ],
        );
      expect(warnedPages()).toEqual([]);

      props.secretStore = { state: 'unavailable', damaged: [] };
      flushSync();
      const unavailable = t('settings.secretStore.unavailable');
      expect(warnedPages()).toEqual([
        ['providers', unavailable],
        ['tools', unavailable],
        ['integrations', unavailable],
        ['secrets', unavailable],
      ]);

      props.secretStore = {
        state: 'available',
        damaged: ['credentials/OPENAI_API_KEY', 'oauth_tokens/openai-codex'],
      };
      flushSync();
      expect(warnedPages()[0][1]).toBe(
        t('settings.secretStore.damaged', {
          names: 'OPENAI_API_KEY, openai-codex',
        }),
      );
    });

    it('groups settings by purpose and keeps small controls out of page navigation', async () => {
      const navigate = vi.fn();
      const navigation = createStandaloneNavigation();
      await mountSettings(
        {},
        { navigation, onNavigateToAgentDefaults: navigate },
      );
      // The empty place shows the start page and records it.
      expect(navigation.place).toEqual(['general']);
      const visiblePages = () =>
        Array.from(document.querySelectorAll('[data-settings-page]'))
          .filter((page) => !page.hidden)
          .map((page) => page.dataset.settingsPage);
      expect(visiblePages()).toEqual(['general']);
      const buttons = document.querySelectorAll('.settings-nav .snav-item');
      expect(
        Array.from(buttons, (button) => button.textContent.trim()),
      ).toEqual([
        'General',
        'Providers',
        'Voice',
        'Memory',
        'Tools',
        'Integrations',
        'Secrets',
        'Archive',
        'System',
        'Debug',
      ]);
      const expectedSections = {
        general: [
          'appearance',
          'session_titles',
          'notifications',
          'preferences',
        ],
        voice: [
          'live_voice_model',
          'speech_models',
          'voice_controls',
          'microphone',
        ],
        memory: ['reflection', 'librarian', 'recall', 'external_history'],
        tools: [
          'web_search',
          'web_fetch',
          'media_models',
          'decision_model',
          'subagents',
        ],
        integrations: ['channels', 'extensions'],
        secrets: ['agent_secrets', 'credentials'],
        archive: ['archive_retention', 'archive_entries'],
        system: ['server', 'access', 'computers'],
        debug: ['debug_capture', 'debug_speech', 'debug_traces'],
      };
      for (const [pageId, sectionIds] of Object.entries(expectedSections)) {
        const page = document.querySelector(`[data-settings-page="${pageId}"]`);
        expect(
          Array.from(
            page.querySelectorAll('[data-settings-section]'),
            (section) => section.dataset.settingsSection,
          ),
        ).toEqual(sectionIds);
      }
      for (const button of buttons) {
        button.click();
        await settleSettingsPanels();
        await new Promise((resolve) => setTimeout(resolve, 0));
        flushSync();
        expect(visiblePages()).toHaveLength(1);
        expect(navigation.place).toEqual(visiblePages());
        expect(document.activeElement.textContent).toBe(button.textContent);
        expect(button.getAttribute('aria-current')).toBe('page');
      }
      // Task-specific Models sit beside their consumers, exactly once.
      for (const [task, pageId] of [
        ['speech_to_text', 'voice'],
        ['text_to_speech', 'voice'],
        ['live_voice', 'voice'],
        ['text_embedding', 'memory'],
        ['image_generation', 'tools'],
        ['decision', 'tools'],
      ]) {
        const inputs = document.querySelectorAll(
          '#settings-specialized-' + task,
        );
        expect(inputs).toHaveLength(1);
        expect(
          inputs[0].closest('[data-settings-page]').dataset.settingsPage,
        ).toBe(pageId);
      }
      await clickButton('Providers');
      document.querySelector('.settings-defaults-link').click();
      expect(navigate).toHaveBeenCalledWith('defaults');
      expect(document.querySelector('#settings-defaults-model')).toBeNull();
    });

    it('finds the Archive retention and opens an archived item as a sub-page of the Archive page', async () => {
      const navigation = createStandaloneNavigation();
      await mountSettings(
        {
          archiveEntries: [
            {
              entry_id: 'e-coder',
              kind: 'agent',
              subject_id: 'coder',
              agent_id: 'coder',
              project_id: null,
              owner_name: null,
              label: 'Coder',
              state: 'archived',
              archived_at: '2026-09-20T10:00:00+00:00',
              purge_at: '2026-10-20T10:00:00+00:00',
              session_count: 0,
              restorable: true,
              not_restorable_reason: null,
              may_hold_user_folders: false,
            },
          ],
        },
        { navigation },
      );
      // The hidden Archive page does not load its items.
      expect(rpcMock.mock.calls.map(([method]) => method)).not.toContain(
        'archive.list',
      );

      await search('archive');
      expect(searchResultRows()).toEqual(
        expect.arrayContaining([
          {
            title: t('settings.archive.title'),
            location: t('settings.pages.archiveDescription'),
          },
          {
            title: t('settings.archive.days'),
            location: searchLocation(
              t('settings.archive.title'),
              t('settings.archive.retentionTitle'),
            ),
          },
        ]),
      );
      await search('days archive');
      await openFirstSearchResult();
      expect(navigation.place).toEqual(['archive', 'archive_retention']);
      expect(document.activeElement.id).toBe('settings-archive-retention-days');

      const archivePage = document.querySelector(
        '[data-settings-page="archive"]',
      );
      const pageHeading = archivePage.querySelector('.settings-page-heading');
      await waitForCondition(() =>
        document.querySelector('.archive-row[data-entry-id="e-coder"]'),
      );
      document
        .querySelector(
          '.archive-row[data-entry-id="e-coder"] .archive-row__main',
        )
        .click();
      await waitForCondition(() =>
        document.activeElement?.classList.contains('archive-detail'),
      );
      // The item replaces the page heading and the retention setting.
      expect(navigation.place).toEqual(['archive', 'e-coder']);
      expect(document.getElementById('archive-detail-title').textContent).toBe(
        'Coder',
      );
      expect(pageHeading.hidden).toBe(true);
      expect(isSectionHidden('archive_retention')).toBe(true);
      expect(isSectionHidden('archive_entries')).toBe(false);
      expect(
        document
          .getElementById('settings-section-archive_entries')
          .closest('header').hidden,
      ).toBe(true);
      expect(
        document.querySelector('.snav-item[aria-current="page"]').textContent,
      ).toBe('Archive');

      buttonByAriaLabel(t('archive.detail.backToList')).click();
      await waitForCondition(() =>
        document.activeElement?.classList.contains('archive-row__main'),
      );
      expect(navigation.place).toEqual(['archive']);
      expect(pageHeading.hidden).toBe(false);
      expect(isSectionHidden('archive_retention')).toBe(false);
    });

    it('opens a section place inside its page and records opened sections as steps', async () => {
      rpcMock.mockImplementation(createSettingsRpcMock());
      // An App deep link names a bare section id.
      const navigation = createStandaloneNavigation(['decision_model']);
      const replace = vi.spyOn(navigation, 'replace');
      const navigate = vi.spyOn(navigation, 'navigate');
      mountedComponent = mount(SettingsView, {
        target: document.body,
        props: { navigation },
      });
      flushSync();
      await waitForCondition(
        () => document.activeElement?.id === 'settings-section-decision_model',
      );
      expect(
        document.querySelector('[data-settings-page="tools"]').hidden,
      ).toBe(false);
      expect(
        document.querySelector('.snav-item[aria-current="page"]').textContent,
      ).toBe('Tools');
      expect(isSectionHidden('web_search')).toBe(false);
      expect(replace).toHaveBeenCalledWith(['tools', 'decision_model']);
      expect(navigate).not.toHaveBeenCalled();

      await search('timezone');
      document.querySelector('.settings-search-result').click();
      await new Promise((resolve) => setTimeout(resolve, 0));
      flushSync();
      expect(navigate).toHaveBeenLastCalledWith(['general', 'appearance']);
      expect(navigation.place).toEqual(['general', 'appearance']);
      // The found setting takes focus; revealing it is no further step.
      expect(document.activeElement.id).toBe('settings-general-timezone');
      expect(navigate).toHaveBeenCalledTimes(1);
      navigation.navigate(['integrations', 'credentials']);
      await waitForCondition(
        () => document.activeElement?.id === 'settings-section-credentials',
      );
      expect(navigation.place).toEqual(['secrets', 'credentials']);
    });

    it.each([
      ['resumes on its own page', ['tools'], 640],
      ['is not applied on another page', ['voice'], 0],
    ])('a kept reading position %s', async (_case, place, expectedTop) => {
      rpcMock.mockImplementation(createSettingsRpcMock());
      mountedComponent = mount(SettingsView, {
        target: document.body,
        props: {
          navigation: createStandaloneNavigation(place),
          initialScrollPosition: {
            top: 640,
            pageId: 'tools',
            place: ['tools'],
          },
        },
      });
      flushSync();
      await settleSettingsPanels();
      const scrollport = document.querySelector('.settings-content');
      await new Promise((resolve) => setTimeout(resolve, 40));
      expect(scrollport.scrollTop).toBe(expectedTop);
      expect(
        document.querySelector('.snav-item[aria-current="page"]').textContent,
      ).toBe(place[0] === 'tools' ? 'Tools' : 'Voice');
    });

    it('keeps a deep-link destination in view as earlier content loads, until the user scrolls', async () => {
      let finishOptions;
      const options = new Promise((resolve) => {
        finishOptions = resolve;
      });
      const settings = settingsPayload();
      settings.model_tasks = {
        image_generation: { target: 'test/image', options: {} },
      };
      const backend = createSettingsRpcMock({ settings });
      rpcMock.mockImplementation((method, params) =>
        method === 'task_model.options' ? options : backend(method, params),
      );
      mountedComponent = mount(SettingsView, {
        target: document.body,
        props: {
          navigation: createStandaloneNavigation(['tools', 'decision_model']),
        },
      });
      flushSync();
      await waitForCondition(
        () => document.activeElement?.id === 'settings-section-decision_model',
      );
      const scrollport = document.querySelector('.settings-content');
      const heading = document.activeElement;
      let contentTop = 800;
      heading.getBoundingClientRect = () => ({
        top: contentTop - scrollport.scrollTop,
      });
      finishOptions({
        fields: [{ name: 'size', label: 'Size', type: 'text' }],
      });
      await waitForCondition(() => scrollport.scrollTop === 776, 40, 10);

      // Content moves again, but the user scrolls before the queued restore
      // frame runs; neither that frame nor later content changes move them.
      contentTop = 1000;
      heading.append(document.createTextNode(' '));
      await Promise.resolve();
      scrollport.dispatchEvent(new Event('wheel'));
      scrollport.scrollTop = 120;
      heading.append(document.createTextNode(' '));
      await new Promise((resolve) => setTimeout(resolve, 40));
      expect(scrollport.scrollTop).toBe(120);
    });
  });

  describe('search', () => {
    it('finds settings across hidden topics with spacing-insensitive search and preserves drafts', async () => {
      await mountSettings();
      await clickButton('Tools');
      const input = document.querySelector(
        '#settings-web-search-default-count',
      );
      input.value = '9';
      input.dispatchEvent(new Event('input', { bubbles: true }));
      flushSync();

      // One word matches the two-word label; the result names the setting
      // and where it lives.
      await search('timezone');
      expect(document.querySelector('#settings-recall-backend')).toBeTruthy();
      expect(rpcMock.mock.calls.map(([method]) => method)).not.toContain(
        'recall.status',
      );
      expect(searchResultRows()[0]).toEqual({
        title: t('settings.general.timezone'),
        location: searchLocation(
          t('settings.pages.general'),
          t('settings.appearance.title'),
        ),
      });
      // A topic a panel heads itself is found like a row of its section.
      await search('connected clients');
      expect(searchResultRows()[0]).toEqual({
        title: t('settings.general.clients.title'),
        location: searchLocation(
          t('settings.pages.system'),
          t('settings.sections.server'),
        ),
      });

      await search('timezone');
      await openFirstSearchResult();
      expect(isSectionHidden('appearance')).toBe(false);
      expect(isSectionHidden('server')).toBe(true);
      expect(document.activeElement.id).toBe('settings-general-timezone');
      expect(document.querySelector('#settings-recall-backend')).toBeNull();

      await clickButton('Tools');
      expect(document.querySelector('#settings-web-search-default-count')).toBe(
        input,
      );
      expect(input.value).toBe('9');
    });

    it('offers reload for a failed search import and preserves the mounted draft until then', async () => {
      const loader = vi
        .spyOn(settingsPanelLoaders, 'providers')
        .mockRejectedValue(new Error('chunk unavailable'));
      await mountSettings();
      await clickButton('Tools');
      const input = document.querySelector(
        '#settings-web-search-default-count',
      );
      setInputValue('#settings-web-search-default-count', '9');

      await search('openai example');
      const error = document.querySelector('.s-doc > .banner--error');
      expect(error?.getAttribute('role')).toBe('alert');
      expect(error.hidden).toBe(false);
      const reload = Array.from(error.querySelectorAll('button')).find(
        (button) => button.textContent.trim() === t('common.reloadPage'),
      );
      expect(reload).toBeTruthy();
      expect(reload.disabled).toBe(false);
      expect(loader).toHaveBeenCalledTimes(1);
      expect(
        document.querySelector('.settings-search-results .empty-state'),
      ).toBeNull();
      await clickButton('Tools');
      expect(document.querySelector('#settings-web-search-default-count')).toBe(
        input,
      );
      expect(input.value).toBe('9');
    });

    it('matches closed help hints and opens the Debug trace limit even while capture is off', async () => {
      const navigation = createStandaloneNavigation();
      await mountSettings({}, { navigation });

      await search('sleep');
      expect(searchResultRows()).toEqual([
        {
          title: t('settings.general.keepAwake'),
          location: searchLocation(
            t('settings.pages.system'),
            t('settings.sections.server'),
          ),
        },
      ]);

      // Retention can be configured before capture is enabled.
      const input = await search('trace limit');
      expect(searchResultRows()[0]).toEqual({
        title: t('debug.traceLimit'),
        location: searchLocation(
          t('debug.title'),
          t('debug.captureAndStorage'),
        ),
      });
      input.dispatchEvent(
        new KeyboardEvent('keydown', { key: 'Enter', bubbles: true }),
      );
      await new Promise((resolve) => setTimeout(resolve, 0));
      flushSync();
      expect(navigation.place).toEqual(['debug', 'debug_capture']);
      expect(input.value).toBe('');
      const traceLimit = document.querySelector('#settings-debug-trace-limit');
      expect(document.activeElement).toBe(traceLimit);
      expect(
        traceLimit.closest('.s-row').classList.contains('settings-search-hit'),
      ).toBe(true);
      expect(
        document.querySelector('#settings-debug-trace-limit').closest('.s-row')
          .hidden,
      ).toBe(false);
    });

    it('ranks label matches above help and content matches', async () => {
      await mountSettings();
      await search('record');
      const titles = searchResultRows().map((row) => row.title);
      // Document order puts the Debug switch, whose help mentions recordings,
      // before the speech recording limit.
      expect(titles.indexOf(t('debug.speechLimit'))).toBeLessThan(
        titles.indexOf(t('debug.enabled')),
      );
      expect(titles).toContain(t('debug.enabled'));
    });

    it('opens an entity row when the match lies in its collapsed details', async () => {
      await mountSettings();
      // The endpoint is shown only in the Provider's details.
      await search('openai example');
      expect(searchResultRows()).toEqual([
        { title: 'OpenAI', location: t('settings.providers.title') },
      ]);
      await openFirstSearchResult();
      const chevron = buttonByAriaLabel(
        t('settings.providers.detailsAria', { id: 'openai' }),
      );
      expect(chevron.getAttribute('aria-expanded')).toBe('true');
      expect(
        document.getElementById(chevron.getAttribute('aria-controls')).hidden,
      ).toBe(false);
      expect(document.activeElement).toBe(chevron);
    });

    it('finds Channel settings that are rendered only while a Channel is edited', async () => {
      const navigation = createStandaloneNavigation();
      await mountSettings({ channels: [channelConfig('ops')] }, { navigation });
      const dmScope = {
        title: t('settings.channels.dm_scope'),
        location: searchLocation(
          t('settings.pages.integrations'),
          t('settings.channels.title'),
        ),
      };

      await search('DM scope');
      await waitForCondition(() =>
        searchResultRows().some((row) => row.title === dmScope.title),
      );
      expect(searchResultRows()).toEqual([dmScope]);
      await openFirstSearchResult();
      expect(navigation.place).toEqual(['integrations', 'channels']);
      const list = document.querySelector('.s-channel-list');
      expect(list.classList.contains('settings-search-hit')).toBe(true);
      expect(list.contains(document.activeElement)).toBe(true);

      // An open edit form renders the field, which takes the declaration's
      // place.
      buttonByAriaLabel(t('settings.channels.edit', { id: 'ops' })).click();
      await waitForCondition(() =>
        document.querySelector('#channel-dm-scope-select'),
      );
      await search('DM scope');
      expect(searchResultRows()).toEqual([dmScope]);
      await openFirstSearchResult();
      expect(document.activeElement.id).toBe('channel-dm-scope-select');
    });

    it('routes shared Agent defaults search to Agents without duplicating its editor', async () => {
      const navigate = vi.fn();
      await mountSettings({}, { onNavigateToAgentDefaults: navigate });
      await search('thinking');
      Array.from(document.querySelectorAll('.settings-search-result'))
        .find((item) => item.textContent.includes(t('agents.shared.title')))
        .click();
      expect(navigate).toHaveBeenCalledWith('defaults');
      expect(document.querySelector('#settings-defaults-model')).toBeNull();
    });

    it('finds connected Providers while another topic is selected', async () => {
      await mountSettings();
      await clickButton('General');
      await search('OpenAI');
      expect(
        Array.from(document.querySelectorAll('.settings-search-result')).map(
          (result) => result.textContent,
        ),
      ).toContainEqual(expect.stringContaining('Providers'));
    });

    it('shows an empty search state and can navigate out of it', async () => {
      await mountSettings();
      const input = await search('no-such-setting-sentinel');
      expect(
        document.querySelector('.settings-search-results .empty-state'),
      ).toBeTruthy();
      await clickButton('Providers');
      expect(input.value).toBe('');
      expect(isSectionHidden('providers')).toBe(false);
    });
  });

  describe('General page', () => {
    it('persists the language through the appearance save state', async () => {
      const settings = settingsPayload();
      settings.appearance.available_languages = ['en', 'fr'];
      await mountSettings({ settings });
      await openSettingsSection('General', 'appearance');

      openSimpleDropdown('settings-appearance-language');
      selectSimpleOption('settings-appearance-language', 'fr');
      getButton('Save').click();
      flushSync();

      expect(getSettingsUpdateCalls()).toEqual([
        [
          'settings.update',
          {
            appearance: {
              language: 'fr',
              chat_width: 'comfortable',
              chat_working_mode: 'normal',
            },
            base: {
              appearance: {
                language: 'en',
                chat_width: 'comfortable',
                chat_working_mode: 'normal',
              },
            },
          },
        ],
      ]);
      await waitForCondition(
        () => saveStateText('appearance') === t('common.saved'),
      );
      expect(document.querySelector('.banner--success')).toBeNull();
      expect(
        getSimpleTrigger('settings-appearance-language').textContent.trim(),
      ).toBe('fr');
    });

    describe('Chat appearance preferences', () => {
      beforeEach(() => {
        applyAppearanceSettings();
      });

      afterEach(() => {
        applyAppearanceSettings();
      });

      it('refreshes the global Chat preferences when Settings loads', async () => {
        const settings = settingsPayload();
        settings.appearance.chat_width = 'wide';
        settings.appearance.chat_working_mode = 'compact';
        await mountSettings({ settings });

        expect(appearancePrefs.chatWidth).toBe('wide');
        expect(appearancePrefs.chatWorkingMode).toBe('compact');
        expect(getSettingsUpdateCalls()).toHaveLength(0);
      });

      it('applies the saved response while preserving a newer draft after a failed follow-up save', async () => {
        let finishFirstSave;
        const onToast = vi.fn();
        const save = vi
          .fn()
          .mockImplementationOnce(
            (patch, currentSettings) =>
              new Promise((resolve) => {
                finishFirstSave = () =>
                  resolve({
                    ...currentSettings,
                    appearance: {
                      ...currentSettings.appearance,
                      ...patch.appearance,
                    },
                  });
              }),
          )
          .mockRejectedValueOnce(new Error('save unavailable'));
        await mountSettings({ settingsUpdate: save }, { onToast });
        vi.useFakeTimers();

        openSimpleDropdown('settings-appearance-chat-width');
        selectSimpleOption('settings-appearance-chat-width', 'Wide');
        await vi.advanceTimersByTimeAsync(800);
        await flushAsyncUpdates();
        expect(save).toHaveBeenCalledTimes(1);
        expect(appearancePrefs.chatWidth).toBe('comfortable');

        openSimpleDropdown('settings-appearance-chat-width');
        selectSimpleOption('settings-appearance-chat-width', 'Full width');
        finishFirstSave();
        await flushAsyncUpdates();
        expect(appearancePrefs.chatWidth).toBe('wide');

        await vi.advanceTimersByTimeAsync(800);
        await flushAsyncUpdates();
        expect(save).toHaveBeenCalledTimes(2);
        expect(getSettingsUpdateCalls()[1][1].appearance.chat_width).toBe(
          'full',
        );
        expect(appearancePrefs.chatWidth).toBe('wide');
        expect(
          getSimpleTrigger('settings-appearance-chat-width').textContent,
        ).toContain('Full');
        expect(onToast).toHaveBeenCalledWith(
          expect.objectContaining({ variant: 'error' }),
        );
      });
    });

    it('enables automatic Session titles and saves a separate Title Model', async () => {
      await mountSettings();
      await openSettingsSection('General', 'session_titles');

      // The Title model only appears while automatic titles are on.
      expect(
        document
          .querySelector('#settings-session-title-model')
          .closest('.s-row').hidden,
      ).toBe(true);
      document
        .querySelector(
          'button[role="switch"][aria-label="Automatic Session titles"]',
        )
        .click();
      flushSync();
      expect(
        document.querySelector('#settings-session-title-model').disabled,
      ).toBe(false);
      await openSearchableDropdown('settings-session-title-model');
      await waitForCondition(
        () =>
          document.body.querySelectorAll('.searchable-dropdown__option')
            .length > 1,
      );
      selectSearchableOption('settings-session-title-model', 'openai/gpt-5.2');
      await clickButton('Save');

      expect(rpcMock).toHaveBeenCalledWith('settings.update', {
        session_titles: {
          enabled: true,
          model: 'openai/gpt-5.2::api-key',
        },
        base: { session_titles: { enabled: false, model: '' } },
      });
      await waitForCondition(
        () => saveStateText('session_titles') === t('common.saved'),
      );
    });

    it('reports a failed Session titles model catalog as an error toast', async () => {
      const toastMock = vi.fn();
      const backend = createSettingsRpcMock();
      rpcMock.mockImplementation((method, params) =>
        method === 'model.list'
          ? Promise.reject(new Error('catalog offline'))
          : backend(method, params),
      );
      mountedComponent = mount(SettingsView, {
        target: document.body,
        props: { onToast: toastMock },
      });
      flushSync();

      await waitForCondition(() => toastMock.mock.calls.length > 0);
      expect(toastMock).toHaveBeenCalledWith({
        title: t('errors.appError'),
        message: `${t('settings.models.loadError')} catalog offline`,
        variant: 'error',
      });
    });

    it('persists the application timezone from the Appearance section', async () => {
      const settings = settingsPayload();
      settings.general.timezone = 'UTC';
      await mountSettings(
        { settings },
        { navigation: createStandaloneNavigation(['system']) },
      );
      expect(rpcMock).not.toHaveBeenCalledWith('settings.timezones');
      await openSettingsSection('General', 'appearance');
      expect(rpcMock).toHaveBeenCalledWith('settings.timezones');

      await openSearchableDropdown('settings-general-timezone');
      selectSearchableOption('settings-general-timezone', 'Europe/Berlin');

      await waitForCondition(() => getSettingsUpdateCalls().length === 1);
      expect(getSettingsUpdateCalls()).toEqual([
        ['settings.update', { server: { timezone: 'Europe/Berlin' } }],
      ]);
    });
  });

  describe('Voice page', () => {
    it('shows server-wide Voice settings but hides Desktop-only connection settings', async () => {
      await mountSettings();
      await clickButton('Voice');

      expect(
        document.querySelector('[data-settings-section="desktop_connection"]'),
      ).toBeNull();
      for (const desktopSection of [
        'computer_sharing',
        'desktop_dictation',
        'desktop_quick_chat',
      ]) {
        expect(
          document.querySelector(`[data-settings-section="${desktopSection}"]`),
        ).toBeNull();
      }
      expect(buttonByText('Voice')).toBeTruthy();
      // The recording format shows everywhere; the Desktop's microphone and
      // Live voice shortcut rows do not.
      expect(
        document.querySelector(
          `[data-settings-section="microphone"] button[aria-label="${t('settings.voice.transcriptionProfile')}"]`,
        ),
      ).toBeTruthy();
      expect(
        document.querySelector(
          '[data-settings-section="microphone"] [role="switch"][aria-label="Use echo cancellation"]',
        ),
      ).toBeNull();
      expect(
        document.querySelector(
          '[data-settings-section="live_voice_model"] .shortcut-combination__capture',
        ),
      ).toBeNull();
      expect(
        document.querySelector(
          '[role="switch"][aria-label="Enable wakeword listening"]',
        ),
      ).toBeNull();
    });

    it('adds the Desktop microphone, shortcut and dictation to Voice when the Desktop supports them', async () => {
      rpcMock.mockImplementation(createSettingsRpcMock());
      window.history.pushState({}, '', '/?accessor=desktop');
      const hotkey = (key) => ({
        ctrl: true,
        alt: true,
        shift: false,
        win: false,
        key,
      });
      window.pywebview = {
        api: {
          getLiveHotkey: vi.fn().mockResolvedValue({
            supported: true,
            enabled: false,
            hotkey: hotkey('Space'),
            error_code: null,
          }),
          getMicrophone: vi
            .fn()
            .mockResolvedValue({ device: null, echo_cancellation: true }),
          listMicrophones: vi.fn().mockResolvedValue([]),
          getDictation: vi.fn().mockResolvedValue({
            supported: true,
            enabled: true,
            hotkey: hotkey('KeyD'),
            mode: 'toggle',
            error_code: null,
            state: 'idle',
            last_failure: null,
          }),
        },
      };

      mountedComponent = mount(SettingsView, {
        target: document.body,
        props: {
          desktopCapabilities: {
            liveHotkey: true,
            microphone: true,
            dictation: true,
          },
        },
      });
      flushSync();

      await clickButton('Voice');
      const combination = (section) =>
        document
          .querySelector(
            `[data-settings-section="${section}"] .shortcut-combination__capture`,
          )
          ?.textContent.trim();
      await waitForCondition(
        () =>
          combination('live_voice_model') === 'Ctrl + Alt + Space' &&
          combination('desktop_dictation') === 'Ctrl + Alt + D',
      );
      expect(
        document.querySelector(
          '[data-settings-section="microphone"] [role="switch"][aria-label="Use echo cancellation"]',
        ),
      ).toBeTruthy();
      const page = document.querySelector('[data-settings-page="voice"]');
      expect(
        Array.from(
          page.querySelectorAll('[data-settings-section]'),
          (section) => section.dataset.settingsSection,
        ),
      ).toEqual([
        'live_voice_model',
        'desktop_dictation',
        'speech_models',
        'voice_controls',
        'microphone',
      ]);
    });

    it('opens the Voice page with its Desktop sections from a place naming it', async () => {
      rpcMock.mockImplementation(createSettingsRpcMock());
      window.history.pushState({}, '', '/?accessor=desktop');
      window.pywebview = {
        api: {
          listServers: vi.fn().mockResolvedValue([
            {
              host: 'pi.lan',
              port: 8420,
              label: 'Home',
              active: true,
            },
          ]),
          listWakewordModels: vi.fn().mockResolvedValue([]),
          getQuickChat: vi.fn().mockResolvedValue({
            supported: true,
            enabled: false,
            hover: false,
            ctrl: true,
            alt: true,
            shift: true,
            win: false,
            key: 'KeyQ',
            agent: '',
            mode: 'ephemeral',
            session: '',
          }),
          getComputerSharing: vi.fn().mockResolvedValue({
            computer_id: 'pc_laptop',
            name: 'Work laptop',
            connected: true,
            capabilities: { terminal: true, computer_use: false },
            available: { terminal: true, computer_use: true },
          }),
        },
      };

      mountedComponent = mount(SettingsView, {
        target: document.body,
        props: {
          agents: agentsPayload(),
          desktopCapabilities: {
            wakeword: true,
            voiceApi: 4,
            serverSelection: true,
            computerSharing: true,
            quickChat: true,
          },
          desktopVoice: {
            available: true,
            status: {
              enabled: false,
              mode: 'real',
              state: 'off',
              error_code: null,
              sequence: 1,
              active_microphone: null,
              echo_cancellation: { enabled: true, state: 'off' },
              default_agent_id: null,
              default_session_behavior: 'active',
              phrases: [],
              recording: null,
              commands: [],
              calibration: null,
              limits: {
                max_active_phrases: 8,
                min_sensitivity: 0.05,
                max_sensitivity: 0.95,
              },
            },
            adopt: vi.fn(),
            refresh: vi.fn(),
          },
          navigation: createStandaloneNavigation(['voice']),
        },
      });
      flushSync();

      // The Voice section renders (desktop capability) and the place marks
      // its index entry active.
      await waitForCondition(
        () =>
          document.querySelector(
            '[role="switch"][aria-label="Enable wakeword listening"]',
          ) !== null,
      );
      expect(
        document.querySelector('[data-settings-section="desktop_connection"]'),
      ).toBeTruthy();
      await waitForCondition(
        () => buttonByText('Voice')?.getAttribute('aria-current') === 'page',
      );

      // Navigating elsewhere moves the index highlight; the Voice section stays
      // in the document (sections are never unmounted).
      await clickButton('System');
      await waitForCondition(
        () => buttonByText('System')?.getAttribute('aria-current') === 'page',
      );
      expect(buttonByText('Voice')?.hasAttribute('aria-current')).toBe(false);
      expect(
        document.querySelector(
          '[role="switch"][aria-label="Enable wakeword listening"]',
        ),
      ).toBeTruthy();
      expect(
        document.querySelector('.desktop-connection-settings'),
      ).toBeTruthy();
      expect(
        document.querySelector(
          '[data-settings-section="desktop_quick_chat"] #quick-chat-agent',
        ),
      ).toBeTruthy();
      expect(
        document
          .querySelector('[role="switch"][aria-label="Share Terminal"]')
          ?.getAttribute('aria-checked'),
      ).toBe('true');
    });
  });

  describe('Memory and Tools pages', () => {
    const embeddingTargets = [
      {
        id: 'openai/text-embedding-3-small',
        label: 'OpenAI / Text Embedding 3 Small',
        kind: 'provider',
        provider_id: 'openai',
        task_types: ['text_embedding'],
        usable: true,
        facts: {
          local: false,
          multilingual: true,
          recommended_rank: 3,
          input_price_per_million: 0.02,
          note: 'Inexpensive general-purpose OpenAI model.',
        },
      },
      {
        id: 'local/granite-embedding-r2',
        label: 'Granite Embedding R2',
        kind: 'local',
        task_types: ['text_embedding'],
        usable: false,
        facts: { local: true, multilingual: true, recommended_rank: 1 },
        metadata: { license: 'Apache-2.0', download_bytes: 346_806_730 },
      },
      {
        id: 'openrouter/unranked-embed::api-key',
        label: 'OpenRouter / Unranked Embed',
        kind: 'provider',
        provider_id: 'openrouter',
        task_types: ['text_embedding'],
        usable: true,
        facts: { local: false, recommended_rank: null },
      },
    ];
    const embeddingOptions = {
      'openai/text-embedding-3-small': {
        fields: [{ name: 'dimensions', type: 'number', label: 'Dimensions' }],
      },
    };

    function recallElement(selector) {
      return document.querySelector(
        `[data-settings-section="recall"] ${selector}`,
      );
    }

    // The open Model picker's options as [group, [option ids]].
    function pickerGroups() {
      const panel = document.body.querySelector('.searchable-dropdown__panel');
      return Array.from(
        panel.querySelectorAll('.searchable-dropdown__group'),
        (group) => [
          group
            .querySelector('.searchable-dropdown__group-label')
            .textContent.trim(),
          Array.from(
            group.querySelectorAll('.searchable-dropdown__option'),
            (option) =>
              option
                .querySelector('.searchable-dropdown__option-label')
                .textContent.trim(),
          ),
        ],
      );
    }

    function installDialog() {
      return document.body.querySelector('.modal [data-local-install]')
        ?.parentElement;
    }

    it('chooses the search method first, then an embedding model in the Model picker, and follows the index status', async () => {
      const settings = settingsPayload();
      settings.recall.available_backends = ['sqlite_fts', 'vector', 'hybrid'];
      const onSettingsCommit = vi.fn();
      const props = reactiveProps({
        recallIndexStatus: null,
        onSettingsCommit,
      });
      await mountSettings(
        {
          settings,
          taskModelTargets: embeddingTargets,
          taskModelOptions: embeddingOptions,
        },
        props,
      );
      await openRecallPanel();
      const modelRow = recallElement('[data-recall-model]');
      const modelLine = recallElement('[data-recall-model-line]');
      const indexRow = recallElement('[data-recall-index]');
      expect(getSimpleTrigger('settings-recall-backend').textContent).toContain(
        'Keywords',
      );
      // Keyword search needs no embedding model.
      expect(modelRow.hidden).toBe(true);
      expect(indexRow.hidden).toBe(true);

      openSimpleDropdown('settings-recall-backend');
      selectSimpleOption('settings-recall-backend', 'Keywords and meaning');
      expect(modelRow.hidden).toBe(false);
      await waitForCondition(
        () => modelLine.dataset.recallModelLine === 'attention',
      );
      // The best recommended Model is suggested while none is chosen.
      expect(modelLine.textContent).toContain(
        'Granite Embedding R2 is a good start.',
      );
      expect(indexRow.hidden).toBe(true);

      await openSearchableDropdown('settings-specialized-text_embedding');
      expect(pickerGroups()).toEqual([
        ['On this computer', ['Granite Embedding R2']],
        [
          'Cloud',
          ['OpenAI / Text Embedding 3 Small', 'OpenRouter / Unranked Embed'],
        ],
      ]);
      selectSearchableOption(
        'settings-specialized-text_embedding',
        'OpenAI / Text Embedding 3 Small',
      );
      expect(modelLine.dataset.recallModelLine).toBe('chosen');
      expect(modelLine.textContent).toContain(
        'Conversation text is sent to OpenAI to build the search index, at $0.02 per 1M tokens.',
      );
      // The Model's options stay folded until asked for.
      await waitForCondition(() =>
        recallElement('#settings-recall-model-options-toggle'),
      );
      expect(recallElement('#task-model-text_embedding-dimensions')).toBeNull();
      recallElement('#settings-recall-model-options-toggle').click();
      flushSync();
      expect(
        recallElement('#task-model-text_embedding-dimensions'),
      ).toBeTruthy();

      // One Save starts both writes. The backend reply predates the Model
      // selection but arrives after the binding has already been confirmed.
      const backend = rpcMock.getMockImplementation();
      const release = Promise.withResolvers();
      rpcMock.mockImplementation(async (method, params) => {
        const result = await backend(method, params);
        if (method === 'settings.update') await release.promise;
        return result;
      });
      getButton('Save').click();
      await waitForCondition(
        () =>
          getSettingsUpdateCalls().length >= 1 &&
          onSettingsCommit.mock.lastCall?.[0].model_tasks?.text_embedding
            ?.target === embeddingTargets[0].id,
      );
      release.resolve();
      expect(getSettingsUpdateCalls()[0][1]).toEqual({
        recall: { backend: 'hybrid' },
        base: { recall: { backend: 'sqlite_fts' } },
      });
      expect(
        rpcMock.mock.calls.find((call) => call[0] === 'task_model.update')[1],
      ).toEqual({
        model_tasks: {
          text_embedding: {
            target: 'openai/text-embedding-3-small',
            options: {},
          },
        },
      });
      await waitForCondition(
        () => saveStateText('recall') === t('common.saved'),
      );
      expect(onSettingsCommit.mock.lastCall[0]).toMatchObject({
        recall: { backend: 'hybrid' },
        model_tasks: { text_embedding: { target: embeddingTargets[0].id } },
      });

      // Saving reads the status again; nothing indexed offers no rebuild.
      await waitForCondition(() => indexRow.hidden === false);
      expect(indexRow.textContent).toContain(t('settings.recall.status.empty'));
      expect(indexRow.textContent).not.toContain(t('settings.recall.rebuild'));
      // Pushed updates replace it.
      props.recallIndexStatus = recallIndexStatusPayload({
        state: 'indexing',
        indexed: 812,
        waiting: 183,
        estimate: { characters: 1_600_000, tokens: 400_000, cost: 0.004 },
      });
      flushSync();
      expect(indexRow.dataset.recallIndex).toBe('indexing');
      expect(indexRow.textContent).toContain(
        'Indexing: 812 of 995 passages · about 400K tokens waiting (~$0.004)',
      );

      openSimpleDropdown('settings-recall-backend');
      selectSimpleOption('settings-recall-backend', 'Keywords');
      expect(modelRow.hidden).toBe(true);
      expect(indexRow.hidden).toBe(true);
    });

    it('clears only the embedding dimensions to use the native length', async () => {
      const settings = settingsPayload();
      settings.recall = {
        backend: 'vector',
        available_backends: ['sqlite_fts', 'vector'],
      };
      const target = embeddingTargets[0].id;
      const extra_options = { input_type: 'query' };
      settings.model_tasks = {
        text_embedding: { target, options: { dimensions: 256, extra_options } },
      };
      await mountSettings({
        settings,
        taskModelTargets: embeddingTargets,
        taskModelOptions: embeddingOptions,
      });
      await openRecallPanel();
      const toggle = () =>
        recallElement('#settings-recall-model-options-toggle');
      const dimensions = '#task-model-text_embedding-dimensions';
      await waitForCondition(() => recallElement(dimensions));
      expect(recallElement(dimensions).value).toBe('256');
      setInputValue(dimensions, '');
      flushSync();
      getButton('Save').click();
      await waitForCondition(
        () => saveStateText('recall') === t('common.saved'),
      );
      expect(
        rpcMock.mock.calls.find(([method]) => method === 'task_model.update')[1]
          .model_tasks.text_embedding,
      ).toEqual({ target, options: { extra_options } });
      toggle().click();
      flushSync();
      toggle().click();
      flushSync();
      expect(recallElement(dimensions).value).toBe('');
    });

    it('installs a local embedding model once when it is chosen, then uses it', async () => {
      const settings = settingsPayload();
      settings.recall = {
        backend: 'hybrid',
        available_backends: ['sqlite_fts', 'vector', 'hybrid'],
      };
      const localSetups = new Map();
      await mountSettings({
        settings,
        taskModelTargets: embeddingTargets,
        taskModelOptions: embeddingOptions,
        localSetups,
        localSetupInstall: {
          phase: 'downloading',
          progress: { completed: 120_000_000, total: 346_806_730 },
        },
      });
      await openRecallPanel();
      await waitForCondition(
        () => !getSimpleTrigger('settings-specialized-text_embedding').disabled,
      );
      await openSearchableDropdown('settings-specialized-text_embedding');
      const granite = Array.from(
        document.body.querySelectorAll('.searchable-dropdown__option'),
      ).find((option) => option.textContent.includes('Granite'));
      expect(granite.disabled).toBe(false);
      expect(granite.textContent).toContain('Not installed · 347 MB');
      selectSearchableOption(
        'settings-specialized-text_embedding',
        'Granite Embedding R2',
      );

      // Choosing it opens its installation instead of selecting it.
      await waitForCondition(() =>
        installDialog()?.querySelector('[data-local-install="missing"]'),
      );
      const dialog = document.body.querySelector('.modal');
      expect(dialog.textContent).toContain('Install Granite Embedding R2');
      expect(dialog.textContent).toContain(
        '347 MB download · Apache-2.0 license',
      );
      expect(
        getSimpleTrigger('settings-specialized-text_embedding').textContent,
      ).toContain(t('settings.recall.model.placeholder'));

      vi.useFakeTimers();
      buttonByText('Install').click();
      await flushAsyncUpdates();
      expect(rpcMock).toHaveBeenCalledWith('task_model.local_setup_install', {
        target: 'local/granite-embedding-r2',
      });
      expect(
        dialog
          .querySelector('[role="progressbar"]')
          .getAttribute('aria-valuenow'),
      ).toBe('34');
      expect(dialog.textContent).toContain('120 MB of 347 MB');

      // The finished installation closes the dialog and chooses the Model.
      localSetups.set('local/granite-embedding-r2', {
        state: 'ready',
        phase: 'verifying',
        error: '',
        restart_available: true,
      });
      await vi.advanceTimersByTimeAsync(1500);
      await flushAsyncUpdates(20);
      expect(document.body.querySelector('.modal')).toBeNull();
      expect(
        getSimpleTrigger('settings-specialized-text_embedding').textContent,
      ).toContain('Granite Embedding R2');
      expect(recallElement('[data-recall-model-line]').textContent).toContain(
        'Runs on this computer, free. Conversation text stays here.',
      );
    });

    it('shows a stored meaning-only method and rebuilds a failed index after confirmation', async () => {
      const settings = settingsPayload();
      settings.recall = {
        backend: 'vector',
        available_backends: ['sqlite_fts', 'vector', 'hybrid'],
      };
      settings.model_tasks = {
        text_embedding: {
          target: 'openrouter/unranked-embed::openrouter:api-key',
          options: {},
        },
      };
      await mountSettings({
        settings,
        taskModelTargets: embeddingTargets,
        taskModelOptions: {
          'openrouter/unranked-embed::openrouter:api-key': { fields: [] },
        },
        recallIndexStatus: recallIndexStatusPayload({
          state: 'error',
          indexed: 3,
          waiting: 2,
          estimate: { tokens: 500 },
          last_error: { code: 'provider_auth', message: 'English' },
        }),
        recallRebuildStatus: recallIndexStatusPayload({
          state: 'indexing',
          waiting: 5,
          estimate: { tokens: 900 },
        }),
      });
      await openRecallPanel();

      expect(getSimpleTrigger('settings-recall-backend').textContent).toContain(
        'Meaning only',
      );
      await waitForCondition(() =>
        getSimpleTrigger(
          'settings-specialized-text_embedding',
        ).textContent.includes('OpenRouter / Unranked Embed'),
      );
      // A Model without options offers no options disclosure.
      expect(recallElement('#settings-recall-model-options-toggle')).toBeNull();
      const indexRow = recallElement('[data-recall-index]');
      await waitForCondition(() => indexRow.dataset.recallIndex === 'error');
      expect(
        indexRow.querySelector('[data-recall-index-problem]').textContent,
      ).toContain(t('settings.recall.indexError.provider_auth'));

      buttonByText(t('settings.recall.rebuild')).click();
      flushSync();
      expect(document.body.textContent).toContain(
        t('settings.recall.rebuildTitle'),
      );
      getButton(t('settings.recall.rebuildConfirm')).click();
      await waitForCondition(() => indexRow.dataset.recallIndex === 'indexing');
      expect(
        rpcMock.mock.calls.filter((call) => call[0] === 'recall.rebuild_index'),
      ).toHaveLength(1);
      expect(indexRow.textContent).toContain(
        'Indexing: 0 of 5 passages · about 900 tokens waiting',
      );
    });

    it('selects SearXNG and saves the Web Search provider settings', async () => {
      await mountSettings();
      await openWebSearchPanel();

      openSimpleDropdown('settings-web-search-provider');
      selectSimpleOption(
        'settings-web-search-provider',
        t('settings.webSearch.providers.searxng'),
      );
      setInputValue(
        '#settings-web-search-searxng-base-url',
        'http://localhost:9999',
      );
      getButton('Save').click();
      await waitForCondition(() => getSettingsUpdateCalls().length >= 1);

      expect(getSettingsUpdateCalls()[0][1]).toEqual({
        web_search: {
          provider: 'searxng',
          fallback_provider: 'none',
          default_count: 12,
          searxng: { base_url: 'http://localhost:9999' },
        },
        base: {
          web_search: {
            provider: 'brave',
            fallback_provider: 'none',
            default_count: 12,
            searxng: { base_url: 'http://localhost:8888' },
          },
        },
      });
      await waitForCondition(
        () => saveStateText('web_search') === t('common.saved'),
      );
    });
  });
});
