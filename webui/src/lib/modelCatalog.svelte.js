import { untrack } from 'svelte';

import { listConnections, listModels } from './api.js';
import { t } from './i18n.js';
import { createModelCatalogLoader } from './modelSelection.js';

// One read per editor on mount and on each Models invalidation. A null token
// defers the read for a closed editor. All its pickers share the snapshot
// and hold updates while a selection is open.
export function createModelCatalog(readRefreshToken, onError) {
  let snapshot = $state.raw(null);
  let loadError = $state('');
  const loader = createModelCatalogLoader({
    listModels,
    listConnections,
    applyCatalogs: (next) => (snapshot = next),
  });
  $effect(() => {
    if (readRefreshToken() === null) return;
    loadError = '';
    untrack(() => loader.load()).catch((error) => {
      loadError = error.message;
      onError?.(`${t('settings.models.loadError')} ${error.message}`);
    });
    return loader.invalidate;
  });

  return {
    get ready() {
      return snapshot !== null;
    },
    get models() {
      return snapshot?.models ?? [];
    },
    get connections() {
      return snapshot?.connections ?? [];
    },
    get error() {
      return loadError;
    },
    trackPickerOpen: loader.trackPickerOpen,
  };
}
