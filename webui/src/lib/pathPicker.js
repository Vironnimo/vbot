// Pure rules of the server path picker (`ui/PathField.svelte` and
// `ui/PathBrowserDialog.svelte`). The server lists one directory at a time
// (`filesystem.list`). Its paths are absolute with forward slashes (`C:/x`,
// `/x`, `//host/share/x`), or relative posix paths inside a fixed root, where
// '' is the root itself. Typed text keeps whatever separators the user chose.

import { t } from './i18n.js';
import { foldChar, foldText } from './caseFold.js';

const DRIVE_ROOT = /^[A-Za-z]:\/$/;
const DRIVE_PREFIX = /^[A-Za-z]:[\\/]/;
const UNC_SHARE = /^\/\/[^/]+\/[^/]+$/;
// A typed filesystem root: `/`, `\`, `C:/` or `C:\`.
const TYPED_ROOT = /^(?:[A-Za-z]:)?[\\/]$/;

const LISTING_REASONS = new Set([
  'not_found',
  'not_a_directory',
  'unreadable',
  'timeout',
]);

const nameCollator = new Intl.Collator(undefined, {
  sensitivity: 'base',
  numeric: true,
});

/** Absolute on the server: `/x`, `\x`, `C:/x`, `C:\x`, `~` or `~/x`. */
export function isAbsolutePath(text, nativeSeparator) {
  if (typeof text !== 'string' || text === '') return false;
  return (
    text.startsWith('/') ||
    text === '~' ||
    text.startsWith('~/') ||
    (nativeSeparator !== '/' &&
      (text.startsWith('\\') ||
        DRIVE_PREFIX.test(text) ||
        text.startsWith('~\\')))
  );
}

/**
 * Split typed text at its last separator into the directory part (with its
 * trailing separator) and the name prefix being typed.
 */
export function splitTypedPath(text, nativeSeparator) {
  const value = typeof text === 'string' ? text : '';
  const index =
    nativeSeparator === '/'
      ? value.lastIndexOf('/')
      : Math.max(value.lastIndexOf('/'), value.lastIndexOf('\\'));
  return { parent: value.slice(0, index + 1), prefix: value.slice(index + 1) };
}

/** A drive path already identifies Windows. Otherwise a backslash might
 * name a POSIX character, even at the start of a root-relative name. */
export function needsServerSeparator(text, root) {
  return (
    typeof text === 'string' &&
    text.includes('\\') &&
    (Boolean(root) || !DRIVE_PREFIX.test(text))
  );
}

/**
 * An absolute typed path in the server's listing form: forward slashes, no
 * repeated or trailing separator except on a root (`/`, `C:/`).
 */
export function normalizeServerPath(text, nativeSeparator) {
  const value = String(text ?? '');
  const slashed = nativeSeparator === '/' ? value : value.replace(/\\/g, '/');
  const unc = slashed.startsWith('//');
  let path = `${unc ? '//' : ''}${slashed.slice(unc ? 2 : 0).replace(/\/{2,}/g, '/')}`;
  while (path.length > 1 && path.endsWith('/') && !DRIVE_ROOT.test(path)) {
    path = path.slice(0, -1);
  }
  return path;
}

/**
 * Typed text without its trailing separators, in the separators the user
 * chose; a root (`/`, `C:/`, `C:\`) keeps its own. A folder accepted while
 * typing ends with one so completion can continue, the field's value not.
 */
export function trimTrailingSeparator(text, nativeSeparator) {
  let path = typeof text === 'string' ? text : '';
  const trailing = nativeSeparator === '/' ? /\/$/ : /[\\/]$/;
  while (trailing.test(path) && !TYPED_ROOT.test(path)) {
    path = path.slice(0, -1);
  }
  return path;
}

/**
 * Whether two typed paths spell the same server folder: trailing separators
 * aside and, on a Windows path (a drive or `\\host\share`), with `\` and `/`
 * alike and the drive letter in either case.
 */
export function sameServerPath(left, right) {
  return comparablePath(left) === comparablePath(right);
}

function comparablePath(text) {
  const path = trimTrailingSeparator(text);
  if (!DRIVE_PREFIX.test(path) && !path.startsWith('\\\\')) return path;
  const slashed = path.replace(/\\/g, '/');
  return `${slashed.charAt(0).toUpperCase()}${slashed.slice(1)}`;
}

/** A path inside a root in listing form ('' = the root); null leaves it. */
export function normalizeRootPath(text, nativeSeparator) {
  const segments = String(text ?? '')
    .split(nativeSeparator === '/' ? '/' : /[\\/]/)
    .filter((segment) => segment && segment !== '.');
  if (segments.includes('..')) return null;
  return segments.join('/');
}

/**
 * The directory to list for the directory part of typed text, or null when
 * the text names nothing listable: relative text without a root, or absolute
 * text (or text leaving the root) with one.
 */
export function listingPathFor(parent, { root = '', nativeSeparator } = {}) {
  if (typeof parent !== 'string') return null;
  const absolute = isAbsolutePath(parent, nativeSeparator);
  if (root) {
    return absolute ? null : normalizeRootPath(parent, nativeSeparator);
  }
  if (!absolute) return null;
  return normalizeServerPath(parent, nativeSeparator);
}

/** The listed directory's parent, or null at a root. */
export function parentPath(path, { relative = false } = {}) {
  if (typeof path !== 'string') return null;
  if (relative) {
    if (!path) return null;
    const index = path.lastIndexOf('/');
    return index < 0 ? '' : path.slice(0, index);
  }
  if (path === '/' || path === '~' || DRIVE_ROOT.test(path)) return null;
  if (UNC_SHARE.test(path)) return null;
  const index = path.lastIndexOf('/');
  if (index < 0) return null;
  const head = path.slice(0, index);
  if (head === '') return '/';
  if (/^[A-Za-z]:$/.test(head)) return `${head}/`;
  return head;
}

/** The last segment of a path (`C:/` for a drive root). */
export function baseName(path) {
  const normalized = normalizeServerPath(path);
  if (normalized === '/' || DRIVE_ROOT.test(normalized)) return normalized;
  return normalized.slice(normalized.lastIndexOf('/') + 1);
}

export function joinPath(base, name) {
  if (!base) return name;
  return base.endsWith('/') ? `${base}${name}` : `${base}/${name}`;
}

/** A listing path in the server OS's own separators. */
export function toNativePath(path, separator = '/') {
  return separator === '\\' ? path.replace(/\//g, '\\') : path;
}

/** Directories first, then names in natural, case-insensitive order. */
export function sortEntries(entries) {
  return [...entries].sort(
    (left, right) =>
      Number(right.kind === 'directory') - Number(left.kind === 'directory') ||
      nameCollator.compare(left.name, right.name),
  );
}

/**
 * Listed entries the typed name prefix can complete to, case-insensitively.
 * Hidden entries are included; directory mode offers only directories.
 */
export function matchingEntries(entries, prefix, { mode = 'directory' } = {}) {
  const needle = foldText(String(prefix ?? ''));
  return sortEntries(
    (entries ?? []).filter(
      (entry) =>
        (mode !== 'directory' || entry.kind === 'directory') &&
        (!needle || foldText(entry.name).startsWith(needle)),
    ),
  );
}

/**
 * The typed text after choosing `entry`: the name replaces the prefix, and a
 * directory gets the separator the user typed last (`/` by default) so
 * completion can continue inside it.
 */
export function completeTypedPath(text, entry, nativeSeparator) {
  const { parent } = splitTypedPath(text, nativeSeparator);
  const completed = `${parent}${entry.name}`;
  if (
    entry.kind !== 'directory' ||
    entry.name.endsWith('/') ||
    (nativeSeparator !== '/' && entry.name.endsWith('\\'))
  ) {
    return completed;
  }
  return `${completed}${parent.endsWith('\\') ? '\\' : '/'}`;
}

/**
 * The longest name start every match shares (case-insensitively, spelled as
 * the first match has it), when it is longer than the typed prefix; else the
 * prefix itself.
 */
export function extendPrefix(matches, prefix) {
  if (!matches.length) return prefix;
  const typedLength = foldText(prefix).length;
  const first = matches[0].name;
  let common = foldText(first);
  for (const { name } of matches.slice(1)) {
    const folded = foldText(name);
    let index = 0;
    while (index < common.length && common[index] === folded[index]) {
      index += 1;
    }
    if (index <= typedLength) return prefix;
    common = common.slice(0, index);
  }
  // A folded prefix can end inside a character (e.g. the first s of ß).
  let extended = '';
  let length = 0;
  for (const char of first) {
    const next = length + foldChar(char).length;
    if (next > common.length) break;
    extended += char;
    length = next;
  }
  return length > typedLength ? extended : prefix;
}

/**
 * The dialog's view of a listing: entries containing the filter text,
 * including hidden ones when requested. A dot-prefixed filter
 * still reaches hidden entries.
 */
export function filterEntries(entries, query = '', { showHidden = true } = {}) {
  const needle = foldText(String(query ?? '').trim());
  const revealHidden = showHidden || needle.startsWith('.');
  return sortEntries(
    (entries ?? []).filter(
      (entry) =>
        (revealHidden || !entry.hidden) &&
        (!needle || foldText(entry.name).includes(needle)),
    ),
  );
}

/**
 * Breadcrumbs for a listed directory, each `{ label, path }`. With a root the
 * first crumb is the root folder itself (path '').
 */
export function breadcrumbTrail(path, { root = '' } = {}) {
  if (root) {
    const crumbs = [{ label: baseName(root) || root, path: '' }];
    let current = '';
    for (const segment of String(path ?? '')
      .split('/')
      .filter(Boolean)) {
      current = joinPath(current, segment);
      crumbs.push({ label: segment, path: current });
    }
    return crumbs;
  }
  if (typeof path !== 'string' || !path) return [];
  const unc = /^(\/\/[^/]+\/[^/]+)\/?/.exec(path);
  const drive = /^([A-Za-z]:)\/?/.exec(path);
  let head;
  let rest;
  if (unc) {
    head = { label: unc[1], path: unc[1] };
    rest = path.slice(unc[0].length);
  } else if (drive) {
    head = { label: drive[1], path: `${drive[1]}/` };
    rest = path.slice(drive[0].length);
  } else if (path.startsWith('/')) {
    head = { label: '/', path: '/' };
    rest = path.slice(1);
  } else {
    return [{ label: path, path }];
  }
  const crumbs = [head];
  let current = head.path;
  for (const segment of rest.split('/').filter(Boolean)) {
    current = joinPath(current, segment);
    crumbs.push({ label: segment, path: current });
  }
  return crumbs;
}

/**
 * Where a picker tries to start for a path, nearest first: the path as a
 * directory, then each ancestor up to the filesystem root (or the `root`
 * itself), highlighting the name it came from. Empty when the path names
 * nothing listable (start at the places or the root).
 */
export function browseStartPaths(value, { root = '' } = {}) {
  const text = typeof value === 'string' ? value.trim() : '';
  if (!text) return [];
  let path;
  if (root) {
    path = isAbsolutePath(text) ? null : normalizeRootPath(text);
    if (!path) return [];
  } else {
    if (!isAbsolutePath(text)) return [];
    path = normalizeServerPath(text);
  }
  const candidates = [{ path, highlight: '' }];
  for (
    let child = path, parent = parentPath(path, { relative: Boolean(root) });
    parent !== null;
    child = parent, parent = parentPath(parent, { relative: Boolean(root) })
  ) {
    candidates.push({ path: parent, highlight: baseName(child) });
  }
  return candidates;
}

/**
 * Whether a start candidate's parent is worth trying after the candidate
 * failed for `reason`: not after a folder that did not answer in time or a
 * failed request, which its parents would only repeat.
 */
export function parentMayList(reason) {
  return reason !== 'timeout' && reason !== 'failed';
}

/**
 * Why a listing failed: a `filesystem.list` reason, `invalid` for a refused
 * request (such as a path leaving the root), or `failed`.
 */
export function listingErrorReason(error) {
  const reason = error?.details?.data?.reason;
  if (LISTING_REASONS.has(reason)) return reason;
  if (error?.code === 'invalid_request') return 'invalid';
  return 'failed';
}

/**
 * The sentence for a `listingErrorReason`. With the `root` a picker keeps
 * to, a refused folder is one that lies outside it, such as a link.
 */
export function listingFailureText(reason, { root = '' } = {}) {
  switch (reason) {
    case 'not_found':
      return t('pathPicker.failure.notFound');
    case 'not_a_directory':
      return t('pathPicker.failure.notADirectory');
    case 'unreadable':
      return t('pathPicker.failure.unreadable');
    case 'timeout':
      return t('pathPicker.failure.timeout');
    case 'invalid':
      return root
        ? t('pathPicker.failure.outsideRoot', { root })
        : t('pathPicker.failure.invalid');
    default:
      return t('pathPicker.failure.failed');
  }
}

/**
 * The sentence for a failed picker creation request. With the `root` a
 * picker keeps to, a refused folder is one that lies outside it.
 */
export function creationFailureText(error, { root = '' } = {}) {
  switch (error?.details?.data?.reason) {
    case 'exists':
      return t('pathPicker.createFailure.exists');
    case 'invalid_name':
      return t('pathPicker.createFailure.invalidName');
    case 'denied':
      return t('pathPicker.createFailure.denied');
    case 'not_found':
    case 'not_a_directory':
      return t('pathPicker.createFailure.gone');
    case 'timeout':
      return t('pathPicker.createFailure.timeout');
    default:
      return error?.code === 'invalid_request'
        ? listingFailureText('invalid', { root })
        : t('pathPicker.createFailure.failed');
  }
}

/**
 * A name for a new folder that no listed entry has, case-insensitively:
 * `base`, else `base (2)`, `base (3)`, ... as desktop file managers do.
 */
export function unusedFolderName(base, entries) {
  const taken = new Set(
    (entries ?? []).map((entry) => entry.name.toLowerCase()),
  );
  if (!taken.has(base.toLowerCase())) return base;
  for (let number = 2; ; number += 1) {
    const name = `${base} (${number})`;
    if (!taken.has(name.toLowerCase())) return name;
  }
}

/**
 * Per-picker memory of listings: per folder (path, root and file inclusion)
 * and name `prefix`, a listing is requested once. A folder failure applies
 * only to uncached prefixes. The closest successful prefix answers a longer
 * one only when complete: a truncated result can contain names missing from
 * a broader snapshot. `refresh` forgets the folder and asks again.
 */
export function createListingCache(listDirectory) {
  const folders = new Map();
  // One listing source represents one server filesystem. Until it answers,
  // typed paths accept both Windows and POSIX syntax.
  let separator;
  return {
    get separator() {
      return separator;
    },
    list(params, { refresh = false } = {}) {
      const key = JSON.stringify([
        params.path ?? null,
        params.root ?? '',
        Boolean(params.include_files),
      ]);
      let folder = folders.get(key);
      if (!folder || refresh) {
        folder = { requests: new Map(), snapshots: [], failed: null };
        folders.set(key, folder);
      }
      const needle = foldText(String(params.prefix ?? ''));
      if (folder.requests.has(needle)) return folder.requests.get(needle);
      const covering = folder.snapshots.find((known) =>
        needle.startsWith(known.needle),
      );
      if (covering && !covering.listing?.truncated)
        return Promise.resolve(covering.listing);
      if (folder.failed) return folder.failed;
      const pending = Promise.resolve().then(() => listDirectory(params));
      folder.requests.set(needle, pending);
      // Callers handle the failure; the cached copy must not report it again.
      pending.then(
        (listing) => {
          separator = listing?.separator;
          // Overlapping reads can return different snapshots. Prefer the
          // closest prefix regardless of which request finished first.
          folder.snapshots.push({ needle, listing });
          folder.snapshots.sort((a, b) => b.needle.length - a.needle.length);
        },
        () => {
          folder.requests.delete(needle);
          folder.failed ??= pending;
        },
      );
      return pending;
    },
    clear() {
      folders.clear();
    },
  };
}
