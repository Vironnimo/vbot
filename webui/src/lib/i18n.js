import { englishCatalog } from './i18n/core.js';

export { englishCatalog } from './i18n/core.js';

const DEFAULT_LOCALE = 'en';
const extensionText = Object.create(null);
const locales = new Set([DEFAULT_LOCALE]);

let activeLocale = DEFAULT_LOCALE;

function hasText(value) {
  return typeof value === 'string' && value.length > 0;
}

function interpolate(template, values) {
  if (!values) {
    return template;
  }

  return template.replace(/\{([A-Za-z0-9_]+)\}/g, (match, name) => {
    if (!Object.prototype.hasOwnProperty.call(values, name)) {
      return match;
    }

    return String(values[name]);
  });
}

function lookup(key) {
  const translation = englishCatalog[key] ?? extensionText[key];
  return hasText(translation) ? translation : null;
}

// Renders the catalog text of `key` with its `{name}` placeholders filled from
// `values`. A key without an entry renders as the key itself.
export function t(key, values) {
  return interpolate(lookup(key) ?? key, values);
}

// Resolves a composed key built from a server-sent code. A code without a
// catalog entry renders `fallback` (usually the code itself) instead of the key.
export function tOr(key, fallback, values) {
  return interpolate(lookup(key) ?? fallback, values);
}

// Adds an Extension page's own English text. Keys the core catalog or an
// earlier registration already defines are rejected, so a page cannot replace
// existing text.
export function registerCatalog(entries) {
  const duplicates = Object.keys(entries).filter(
    (key) =>
      Object.hasOwn(englishCatalog, key) || Object.hasOwn(extensionText, key),
  );
  if (duplicates.length > 0) {
    throw new Error(`Duplicate i18n keys: ${duplicates.join(', ')}`);
  }
  Object.assign(extensionText, entries);
}

export function init(locale = DEFAULT_LOCALE) {
  activeLocale = locales.has(locale) ? locale : DEFAULT_LOCALE;

  return activeLocale;
}

// BCP 47 tag of the active UI language, for Intl formatters. Dates and times
// must follow the app language, not the browser/OS locale — a German OS must
// not inject German month names or comma decimals into the English UI.
export function activeLocaleTag() {
  return activeLocale;
}

// File size in the largest fitting unit: "812 bytes", "12.4 kB", "3.1 MB".
export function formatFileSize(bytes) {
  if (!Number.isFinite(bytes) || bytes < 0) {
    return '';
  }
  const [unit, size] =
    bytes < 1000
      ? ['byte', bytes]
      : bytes < 1_000_000
        ? ['kilobyte', bytes / 1000]
        : ['megabyte', bytes / 1_000_000];
  return new Intl.NumberFormat(activeLocaleTag(), {
    style: 'unit',
    unit,
    unitDisplay: unit === 'byte' ? 'long' : 'short',
    maximumFractionDigits: 1,
  }).format(size);
}
