import ContributionControl from '../components/extensions/ContributionControl.svelte';
export {
  provideContributions,
  useContributions,
} from './contributionContext.js';
import { SvelteMap } from 'svelte/reactivity';
import { contributionContext } from './contributions.js';
import {
  getSettings,
  updateSettings,
  readExtensionContributionSources,
} from './api.js';
import { createContributionSources } from './contributionSources.js';
import {
  createSettingsDraft,
  InterruptedSettingsSave,
  sameSettingsSections,
} from './settingsSave.js';
import { createAutosaveParticipant } from './autosave.js';
import { t } from './i18n.js';

const STORAGE_KEY = 'vbot.ui-layout.v1';

function readLayouts() {
  try {
    const value = JSON.parse(localStorage.getItem(STORAGE_KEY) ?? '{}');
    if (!value || typeof value !== 'object' || Array.isArray(value)) return {};
    return Object.fromEntries(
      Object.entries(value)
        .filter(
          ([, layout]) =>
            layout && typeof layout === 'object' && !Array.isArray(layout),
        )
        .map(([surface, layout]) => [
          surface,
          {
            ...layout,
            hidden: Array.isArray(layout.hidden)
              ? layout.hidden.filter((id) => typeof id === 'string')
              : [],
            order: Array.isArray(layout.order)
              ? layout.order.filter((id) => typeof id === 'string')
              : [],
            replacements:
              layout.replacements &&
              typeof layout.replacements === 'object' &&
              !Array.isArray(layout.replacements)
                ? Object.fromEntries(
                    Object.entries(layout.replacements).filter(
                      ([, id]) => typeof id === 'string',
                    ),
                  )
                : {},
          },
        ]),
    );
  } catch {
    return {};
  }
}

export function createContributions(source) {
  const sourceReads = createContributionSources({
    read: (requests, options) =>
      readExtensionContributionSources(requests, options),
    subscribe: (listener) => source.subscribe?.(listener),
  });
  let legacy = $state(readLayouts());
  let layouts = $state(null);
  let baseline = $state(null);
  let ready = $state(false);
  let saving = $state(false);
  let error = $state('');
  let loadError = $state('');
  let mounted = $state({});
  const registrations = new SvelteMap();
  let readRevision = 0;
  let refreshQueued = false;
  let refreshPromise = null;
  let unconfirmed = $state(false);
  let migration = null;
  const copy = (value) => JSON.parse(JSON.stringify(value));
  const fromSettings = (settings) => settings?.appearance?.ui_layout ?? null;
  const toPayload = (ui_layout) => ({ appearance: { ui_layout } });
  const sameLayout = (left, right) =>
    sameSettingsSections(toPayload(left), toPayload(right), [
      'appearance.ui_layout',
    ]);
  const current = () => layouts ?? legacy;
  const pending = () =>
    ready && (unconfirmed || !sameLayout(layouts, baseline));
  const migrationPending = () =>
    ready &&
    baseline === null &&
    layouts === null &&
    Object.keys(legacy).length > 0;

  const readSettings = source.readSettings ?? getSettings;
  const draft = createSettingsDraft({
    settings: null,
    fromSettings,
    read: () => layouts,
    write: (value) => {
      layouts = value;
    },
    toPayload,
    submit: source.writeSettings ?? updateSettings,
    // App's shared refresh can return another editor's partial projection.
    // Only a direct Settings read can confirm an interrupted write.
    reload: source.reloadSettings ?? readSettings,
    recoverOnReconnect: true,
  });

  function commit(settings) {
    baseline = copy(fromSettings(settings));
    unconfirmed = false;
    // A conflict also publishes Settings. Retire the backup only when
    // a write or a recovery read confirms the chosen migration.
    if (migration && baseline !== null) {
      if (sameLayout(migration, baseline)) {
        try {
          localStorage.removeItem(STORAGE_KEY);
        } catch {
          /* denied storage cleanup leaves a harmless backup */
        }
        legacy = {};
      }
      migration = null;
    }
    source.onSettingsCommit?.(settings);
  }

  function acceptSettings(settings) {
    if (!settings) return;
    if (saving) {
      refreshQueued = true;
      return;
    }
    const conflict = draft.adopt(settings);
    loadError = '';
    baseline = copy(fromSettings(settings));
    ready = true;
    if (conflict) error = t('settings.saveConflict');
  }

  async function refresh() {
    refreshQueued = true;
    if (saving) return false;
    if (refreshPromise) return refreshPromise;
    refreshPromise = (async () => {
      while (refreshQueued && !saving) {
        refreshQueued = false;
        const revision = ++readRevision;
        try {
          const settings = await readSettings();
          if (revision !== readRevision) continue;
          if (!pending()) error = '';
          acceptSettings(settings);
        } catch (failure) {
          if (revision !== readRevision) continue;
          loadError = `${t('contributions.loadError')} ${failure.message}`;
          if (!refreshQueued || saving) return false;
        }
      }
      return true;
    })();
    try {
      return await refreshPromise;
    } finally {
      refreshPromise = null;
    }
  }

  // Recovery runs outside draft.save(). Its read supersedes earlier reads,
  // but an invalidation arriving during reconciliation still needs a refresh.
  async function reconcile(interruption) {
    ++readRevision;
    saving = true;
    try {
      return await interruption.reconcile();
    } finally {
      saving = false;
      if (refreshQueued) void refresh();
    }
  }

  const participant = createAutosaveParticipant({
    getSnapshot: () => layouts,
    hasChanges: pending,
    save: async () => {
      ++readRevision;
      if (refreshPromise) refreshQueued = true;
      try {
        return await draft.save({
          onCommit: commit,
          onError: (message) => {
            error = message;
          },
          setSaving: (value) => {
            saving = value;
          },
        });
      } catch (failure) {
        // An undo can equal the old baseline while its first write is
        // still unconfirmed. Keep Save available for that case too.
        if (!(failure instanceof InterruptedSettingsSave)) throw failure;
        unconfirmed = true;
        throw new InterruptedSettingsSave(failure.cause, () =>
          reconcile(failure),
        );
      } finally {
        if (refreshQueued) void refresh();
      }
    },
  });
  acceptSettings(source.settings);

  function publishMounted() {
    const merged = {};
    for (const { surface, entries } of registrations.values()) {
      merged[surface] ??= [];
      for (const entry of entries) {
        if (!merged[surface].some((item) => item.id === entry.id))
          merged[surface].push({
            id: entry.id,
            title: entry.title,
            order: entry.order,
          });
      }
    }
    mounted = merged;
  }

  function save(surface, update) {
    if (!ready || migrationPending()) return Promise.resolve(false);
    layouts = { ...current(), [surface]: { ...current()[surface], ...update } };
    return participant.runSave();
  }

  return {
    Control: ContributionControl,
    get entries() {
      return source.entries ?? [];
    },
    get pages() {
      return source.pages ?? [];
    },
    get apiCapabilities() {
      return source.apiCapabilities ?? { version: null, features: [] };
    },
    get theme() {
      return source.theme ?? {};
    },
    get locale() {
      return source.locale ?? 'en';
    },
    get timezone() {
      return source.timezone ?? 'UTC';
    },
    get mounted() {
      return mounted;
    },
    get ready() {
      return ready;
    },
    get saving() {
      return saving;
    },
    get error() {
      return error;
    },
    get loadError() {
      return loadError;
    },
    get pending() {
      return pending();
    },
    get migrationPending() {
      return migrationPending();
    },
    participant,
    acceptSettings,
    refresh,
    retry: () =>
      !ready || loadError ? refresh() : participant.runSave('manual'),
    migrate(useLegacy) {
      if (!migrationPending()) return Promise.resolve(false);
      layouts = useLegacy ? copy(legacy) : {};
      migration = copy(layouts);
      return participant.runSave('manual');
    },
    get customized() {
      return Object.values(current()).some(
        (layout) =>
          layout?.hidden?.length ||
          layout?.order?.length ||
          Object.values(layout?.replacements ?? {}).some(Boolean),
      );
    },
    get commandNames() {
      return Object.keys(source.commands ?? {});
    },
    layout: (surface) => current()[surface] ?? {},
    save,
    reset(surface) {
      return save(surface, { hidden: [], order: [], replacements: {} });
    },
    register(surface, entries) {
      const key = {};
      registrations.set(key, { surface, entries });
      publishMounted();
      return () => {
        registrations.delete(key);
        publishMounted();
      };
    },
    subscribe(listener) {
      return source.subscribe?.(listener) ?? (() => {});
    },
    watchSource: sourceReads.watch,
    observeSource: sourceReads.observe,
    notifyError(error) {
      source.notifyError?.(error);
    },
    toast(message, variant) {
      source.toast?.(message, variant);
    },
    openSession(address) {
      return source.openSession?.(address);
    },
    async command(name, params = {}, local = {}) {
      const handler = Object.hasOwn(local, name)
        ? local[name]
        : Object.hasOwn(source.commands ?? {}, name)
          ? source.commands[name]
          : null;
      if (typeof handler !== 'function')
        throw new Error(t('contributions.actionUnavailable', { name }));
      if (!params || typeof params !== 'object' || Array.isArray(params))
        throw new Error(t('contributions.invalidActionParams'));
      return (await handler(JSON.parse(JSON.stringify(params)))) ?? {};
    },
    connect() {
      if (!ready) void refresh();
      const unsubscribe = source.subscribe?.((change) => {
        if (
          change.owner == null &&
          (!change.change?.resource || change.change.resource === 'settings')
        )
          void refresh();
      });
      const changed = (event) => {
        if (
          (event.key === STORAGE_KEY || event.key === null) &&
          baseline === null &&
          layouts === null
        )
          legacy = readLayouts();
      };
      window.addEventListener('storage', changed);
      return () => {
        ++readRevision;
        refreshQueued = false;
        unsubscribe?.();
        window.removeEventListener('storage', changed);
      };
    },
    context: contributionContext,
  };
}
