import boot from './boot.js';

// The SDK and isolated components install the complete catalog. The app's
// Vite entry installs the shell first, then its management views add their text.
export let englishCatalog = Object.freeze({});

export function installCoreCatalogs(catalogs) {
  const entries = { ...englishCatalog };
  for (const catalog of catalogs) {
    for (const [key, value] of Object.entries(catalog)) {
      if (Object.hasOwn(entries, key))
        throw new Error(`Duplicate i18n key: ${key}`);
      entries[key] = value;
    }
  }
  englishCatalog = Object.freeze(entries);
}

installCoreCatalogs(boot);
