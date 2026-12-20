import { onMount } from 'svelte';
import { t } from './i18n.js';
import {
  configureModelFavorites,
  loadModelFavorites,
} from './modelFavorites.svelte.js';
import { createModelCatalogLoader } from './modelSelection.js';
import {
  RESOURCE_KIND_MODEL_FAVORITES,
  RESOURCE_TOKEN_MODELS,
  tokenKeysForKind,
} from './resourceInvalidation.js';

// Create once in a page and pass the result to every ModelPicker as catalog.
// Declare model.list on the page. Only pickers offering Connection selection
// also need connection.list.
export function createExtensionModelCatalog(
  client,
  { modelOnly = false, filters = {} } = {},
) {
  let catalog = $state.raw(null);
  let failed = false;
  const loader = createModelCatalogLoader({
    listModels: () => client.services.query('model.list', filters),
    listConnections: () =>
      modelOnly ? null : client.services.query('connection.list'),
    applyCatalogs: (next) => (catalog = next),
  });

  async function refresh() {
    failed = false;
    loader.invalidate();
    try {
      return await loader.load();
    } catch {
      failed = true;
      client.toast(t('settings.models.loadError'), 'error');
      return null;
    }
  }

  onMount(() => {
    configureModelFavorites({
      load: () => client.readModelFavorites(),
      save: (model, favorite) => client.setModelFavorite(model, favorite),
      onError: (message) => client.toast(message, 'error'),
    });
    // A page root mounts before the host handshake. An editor can also
    // mount later, when the current context is already available.
    let ready = false;
    function start() {
      if (ready) return;
      ready = true;
      void loadModelFavorites();
      void refresh();
    }
    const offContext = client.onContext(start);
    if (client.context) start();
    const offInvalidation = client.onInvalidation(({ reason, change }) => {
      if (!ready || (change && reason !== 'public_resource_changed')) return;
      if (!change || change.resource === RESOURCE_KIND_MODEL_FAVORITES)
        void loadModelFavorites();
      if (
        !change ||
        tokenKeysForKind(change.resource).includes(RESOURCE_TOKEN_MODELS)
      )
        void refresh();
    });
    return () => {
      offContext();
      offInvalidation();
      loader.invalidate();
      configureModelFavorites(null);
    };
  });

  return {
    modelOnly,
    refresh,
    get ready() {
      return catalog !== null;
    },
    get models() {
      return catalog?.models ?? [];
    },
    get connections() {
      return catalog?.connections ?? [];
    },
    trackPickerOpen(open) {
      loader.trackPickerOpen(open);
      if (open && failed) void refresh();
    },
  };
}
