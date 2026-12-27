// Client-side logic for @-file-mentions in the composer: the picker's rows
// (fuzzy matches over the listed index plus the typed directory's own entries)
// and mention extraction at send time. The server expands the mentions it
// receives into durable message snapshots; this module only decides what to
// show and which tokens count as mentions.

import { listingErrorReason } from './pathPicker.js';

// Mention grammar. A bare token is `@` followed by letters, digits and path
// punctuation in any script (`@docs/Übersicht.md`). Every other path (spaces,
// symbols, quotes, `@`) uses the quoted form `@"notes/meeting notes.md"`, where
// `\"` and `\\` escape a quote and a backslash. The char before the `@` must
// NOT be a bare token char (or another `@`), so `user@example.com` never reads
// as a mention of `example.com`. `formatMentionToken` writes the form the
// extractor reads back, so every listed path round-trips.
const BARE_TOKEN_CHARS = String.raw`\p{L}\p{M}\p{N}_./\\-`;
const MENTION_TOKEN_PATTERN = new RegExp(`[${BARE_TOKEN_CHARS}]`, 'u');
const BARE_PATH_PATTERN = new RegExp(`^[${BARE_TOKEN_CHARS}]+$`, 'u');
const QUOTED_BODY = String.raw`(?:[^"\\\n]|\\[^\n])*`;
const COMPLETE_MENTION = new RegExp(
  String.raw`@(?:"(${QUOTED_BODY})"|([${BARE_TOKEN_CHARS}]+))`,
  'uy',
);
// Keep even a multiline filename on one composer line, matching the TUI.
// Only decode line separators, leaving Windows paths like dir\notes intact.
const ESCAPED_BREAKS = new Map(
  Array.from('\n\r\v\f\u001c\u001d\u001e\u0085\u2028\u2029', (char) => [
    'u' + char.charCodeAt(0).toString(16).padStart(4, '0'),
    char,
  ]),
);

function unescapeQuotedPath(path) {
  return path.replace(/\\(["\\]|u[0-9a-fA-F]{4})/g, (raw, code) =>
    code.length === 1 ? code : (ESCAPED_BREAKS.get(code.toLowerCase()) ?? raw),
  );
}

// Recognize a quoted "@" before it can consume a later quote as a filename.
// An unfinished @" owns its quote, but it must not consume closing backticks.
// As on completion, a quote opening the next word or @"path" is not a closer.
const QUOTED_MARKER = String.raw`"${QUOTED_BODY}(?!(?<=[\s@])"[\p{L}\p{N}])"`;
const INLINE_MARKERS = new RegExp(
  String.raw`"@"(?![\p{L}\p{N}_])|(?<![@${BARE_TOKEN_CHARS}])@(?:${QUOTED_MARKER}|")?|\\\x60+|\\[^\n]|\x60+|["'“”‘’„‚«»‹›]`,
  'gu',
);
const QUOTE_END = {
  '"': '"',
  "'": "'",
  '“': '”',
  '‘': '’',
  '„': '“',
  '‚': '‘',
  '«': '»',
  '»': '«',
  '‹': '›',
  '›': '‹',
};
const WORD_BEFORE = /[\p{L}\p{M}\p{N}_]$/u;
const WORD_AFTER = /^[\p{L}\p{M}\p{N}_]/u;

// Trailing sentence punctuation is not part of a bare path: "see @foo.py."
// mentions foo.py. Trimming is retried against the file list, so a file
// literally named "foo.py." (matched exactly first) still wins.
function withoutTrailingPunctuation(token) {
  let end = token.length;
  while (end && '.,;:!?)'.includes(token[end - 1])) end--;
  return token.slice(0, end);
}

// Directories whose entries a send may list to confirm typed mentions.
const MAX_CONFIRMED_DIRECTORIES = 20;

export const isMentionTokenChar = (char) => MENTION_TOKEN_PATTERN.test(char);

// The text the picker inserts for a listed path (without the trailing space).
export const formatMentionToken = (path) => {
  if (BARE_PATH_PATTERN.test(path)) {
    return `@${path}`;
  }
  let escaped = path.replace(/["\\]/g, '\\$&');
  for (const [code, char] of ESCAPED_BREAKS) {
    escaped = escaped.replaceAll(char, '\\' + code);
  }
  return `@"${escaped}"`;
};

// A quoted mention still being typed before `cursor` (`@"my notes/me`):
// its start and its unescaped text so far, or null.
export const findOpenQuotedMention = (text, cursor) => {
  const value = typeof text === 'string' ? text : '';
  const end = Math.max(0, Math.min(cursor, value.length));
  const start = end < 2 ? -1 : value.lastIndexOf('@"', end - 2);
  if (start < 0) {
    return null;
  }
  const previous = start > 0 ? value[start - 1] : '';
  if (previous && (isMentionTokenChar(previous) || previous === '@')) {
    return null;
  }
  const inner = value.slice(start + 2, end);
  if (inner.includes('\n')) return null;
  for (let index = 0; index < inner.length; index += 1) {
    if (inner[index] === '\\') {
      index += 1;
    } else if (inner[index] === '"') {
      return null;
    }
  }
  return { start, query: unescapeQuotedPath(inner) };
};

// Split only at block boundaries. Inline code and quoted prose can wrap
// across lines, but cannot swallow a mention in the next paragraph.
function* proseBlocks(text) {
  let start = 0;
  let fence = '';
  let listIndent = 0;
  for (let offset = 0; offset < text.length;) {
    const newline = text.indexOf('\n', offset);
    const end = newline < 0 ? text.length : newline;
    const line = text.slice(offset, text[end - 1] === '\r' ? end - 1 : end);
    // Peel nested list markers, leaving any four-space code indent intact.
    const list =
      !fence && /^(?: {0,3}(?:[-+*]|[0-9]{1,9}[.)])[ \t])+/u.exec(line);
    const body = list ? line.slice(list[0].length) : line;
    const marker = /^( *)(`{3,}|~{3,})(.*)$/u.exec(body);
    const opens =
      marker &&
      marker[1].length <= 3 &&
      (marker[2][0] === '~' || !marker[3].includes('`'));
    if (fence || opens || /^(?:\s*$| {0,3}[>\t]| {4})/u.test(body)) {
      if (start < offset) yield [start, text.slice(start, offset)];
      start = end + 1;
      if (fence) {
        if (
          marker &&
          marker[1].length <= listIndent + 3 &&
          marker[2].startsWith(fence) &&
          !marker[3].trim()
        )
          fence = '';
      } else if (opens) {
        fence = marker[2];
        listIndent = list ? list[0].length : 0;
      }
    }
    offset = end + 1;
  }
  if (start < text.length) yield [start, text.slice(start)];
}

// Index the nearest closing marker in one reverse pass. Repeated unmatched
// delimiters must not make every keystroke rescan the rest of the message.
// Resolve code first so quotation marks inside it never end a prose quote.
function outsidePairs(markers, text, code) {
  const next = new Map();
  const ends = new Map();
  for (let i = markers.length - 1; i >= 0; i--) {
    const { 0: mark, index } = markers[i];
    // Backslashes inside code are literal. A trailing @ in quoted prose
    // can precede its closing quote. Neither marker can open a new span.
    if ((code && mark.startsWith('\\`')) || (!code && mark === '@"')) {
      next.set(mark.slice(1), index + mark.length);
      continue;
    }
    if (mark[0] === '@' || mark[0] === '\\' || code !== (mark[0] === '`'))
      continue;
    // An adjacent Unicode letter can span two UTF-16 code units.
    const afterWord = WORD_BEFORE.test(
      text.slice(Math.max(0, index - 2), index),
    );
    if (
      (mark === "'" || mark === '’') &&
      afterWord &&
      WORD_AFTER.test(text.slice(index + 1, index + 3))
    )
      continue;
    const close = code ? mark : QUOTE_END[mark];
    if (
      close &&
      (!afterWord || (mark !== '"' && mark !== "'")) &&
      next.has(close)
    ) {
      ends.set(index, next.get(close));
    }
    next.set(mark, index + mark.length);
  }

  let skipUntil = 0;
  return markers.filter(({ 0: mark, index }) => {
    if (index < skipUntil) return false;
    if (ends.has(index)) {
      skipUntil = ends.get(index);
      return false;
    }
    if (code && mark[0] === '`') {
      // While typing an unfinished code span, suppress the picker to EOL.
      const newline = text.indexOf('\n', index);
      skipUntil = newline < 0 ? text.length : newline;
      return false;
    }
    return true;
  });
}

function* mentionSites(text) {
  if (typeof text !== 'string' || !text.includes('@')) return;
  for (const [offset, block] of proseBlocks(text)) {
    if (!block.includes('@')) continue;
    const markers = [...block.matchAll(INLINE_MARKERS)];
    const prose = outsidePairs(markers, block, true);
    let pathEnd = 0;
    for (const marker of outsidePairs(prose, block, false)) {
      if (marker[0][0] !== '@' || marker.index < pathEnd) continue;
      const start = offset + marker.index;
      COMPLETE_MENTION.lastIndex = start;
      const match = COMPLETE_MENTION.exec(text);
      if (!match) {
        if (text[start + 1] === '"') {
          const newline = block.indexOf('\n', marker.index);
          pathEnd = newline < 0 ? block.length : newline;
        }
        yield { start };
        continue;
      }
      pathEnd = marker.index + match[0].length;
      const token =
        match[1] !== undefined ? unescapeQuotedPath(match[1]) : match[2];
      yield { start, end: start + match[0].length, token };
    }
  }
}

// A lone @ or an unfinished quoted path is a picker site but not a file yet.
export function isLiteralMention(text, start) {
  if (text?.[start] !== '@') return false;
  for (const site of mentionSites(text)) {
    if (site.start >= start) return site.start !== start;
  }
  return true;
}

// Offsets are the original textarea's UTF-16 indices, with an exclusive end.
export function mentionOccurrences(text) {
  return [...mentionSites(text)].filter(({ token }) => token);
}

export function extractMentionTokens(text) {
  return [...new Set(mentionOccurrences(text).map(({ token }) => token))];
}

// Completion is line-local. Never take a quote in the next paragraph as
// the end of the token, or consume sentence punctuation after the caret.
export function mentionReplacementEnd(text, start, cursor) {
  COMPLETE_MENTION.lastIndex = start;
  const first = COMPLETE_MENTION.exec(text);
  if (!first) return cursor;
  const token = withoutTrailingPunctuation(first[0]);
  const end = start + token.length;
  // In an unfinished quote followed by ` and @"other file"` or ` "text"`,
  // the next quote opens another word. Preserve that text on completion.
  if (
    end > cursor + 1 &&
    /[\s@]"$/.test(token) &&
    /^[\p{L}\p{N}]/u.test(text.slice(end))
  ) {
    return cursor;
  }
  return Math.max(cursor, end);
}

// The paths a token may name, best first: the exact text, then with typed
// backslash separators normalized, then with trailing sentence punctuation
// trimmed.
function mentionVariants(token) {
  const normalized = token.replaceAll('\\', '/');
  const trimmed = withoutTrailingPunctuation(normalized);
  return [...new Set([token, normalized, trimmed])].filter(Boolean);
}

export function matchesMentionPath(token, path) {
  return mentionVariants(token).includes(path);
}

// Two drafts can name the same file. Keep conflicting roots visible until
// the user selects the path again, even if it exists under both roots.
export function retainedFileSelections(text, files, picked = null) {
  if (!files.length && !picked) return files;
  const paths = new Set(extractMentionTokens(text).flatMap(mentionVariants));
  const seen = new Set();
  const kept = files.filter(({ path, root }) => {
    if (path === picked?.path || !paths.has(path)) return false;
    const key = `${root ?? ''}\0${path}`;
    if (seen.has(key)) return false;
    seen.add(key);
    return true;
  });
  if (picked && paths.has(picked.path)) kept.push(picked);
  return kept;
}

// A typed path that is absolute (`/x`, `C:/x`) or has a `..` segment would
// leave the listing's root, so its folder is never listed.
function leavesRoot(path) {
  return /^(?:\/|[A-Za-z]:)/.test(path) || path.split('/').includes('..');
}

function splitMentionPath(path) {
  const index = path.lastIndexOf('/');
  return index < 0
    ? { directory: '', name: path }
    : { directory: path.slice(0, index), name: path.slice(index + 1) };
}

/**
 * Which tokens are actual files, in token order and deduplicated. A token
 * counts when the listed index holds it, or else when the direct entries of
 * its directory do, so files reached by navigation, ignored ones included,
 * count too. A missing directory can just be a handle in the message.
 * A failed lookup must leave the message editable for retry.
 */
export async function resolveMentionFiles(
  tokens,
  {
    files = null,
    listedEntries = null,
    listFiles = null,
    checkRoot = null,
    selectedPaths = [],
  } = {},
) {
  if (files === null && listFiles) {
    const listing = await listFiles();
    checkRoot?.(listing?.root);
    files = listing?.files;
  }
  const indexed = new Set(Array.isArray(files) ? files : []);
  const selected = new Set(selectedPaths);
  const resolved = new Map();
  const required = [];
  const unresolved = [];
  for (const token of tokens) {
    const variants = mentionVariants(token);
    const picked = variants.filter((path) => selected.has(path));
    const paths = picked.length ? picked : variants;
    const match = paths.find((path) => indexed.has(path));
    if (match) resolved.set(token, match);
    else if (picked.length) required.push([token, paths]);
    else unresolved.push([token, paths]);
  }

  if ((required.length || unresolved.length) && listFiles) {
    // Reserve the bounded directory lookups for explicit selections first.
    const pending = [...required, ...unresolved];
    const listedFiles = new Map();
    for (const [, paths] of pending) {
      for (const path of paths) {
        const { directory } = splitMentionPath(path);
        if (
          !leavesRoot(path) &&
          !listedFiles.has(directory) &&
          listedFiles.size < MAX_CONFIRMED_DIRECTORIES
        ) {
          listedFiles.set(directory, null);
        }
      }
    }
    await Promise.all(
      [...listedFiles.keys()].map(async (directory) => {
        let names = new Set();
        try {
          let entries = listedEntries?.(directory);
          if (!entries) {
            const listing = await listFiles({ directory });
            checkRoot?.(listing?.root);
            entries = listing?.entries;
          }
          names = new Set(
            (Array.isArray(entries) ? entries : [])
              .filter((entry) => entry?.kind === 'file')
              .map((entry) => entry.name),
          );
        } catch (error) {
          if (
            !['not_found', 'not_a_directory', 'invalid'].includes(
              listingErrorReason(error),
            )
          ) {
            throw error;
          }
        }
        listedFiles.set(directory, names);
      }),
    );
    for (const [token, paths] of pending) {
      const match = paths.find((path) => {
        // Another token can have listed the root even when this path is absolute.
        if (leavesRoot(path)) return false;
        const { directory, name } = splitMentionPath(path);
        return listedFiles.get(directory)?.has(name);
      });
      if (match) resolved.set(token, match);
    }
  }

  const mentions = new Set();
  for (const token of tokens) {
    const match = resolved.get(token);
    if (match) mentions.add(match);
  }
  return [...mentions];
}

/**
 * The typed directory (posix, '' = the root) and the name typed in it. The
 * directory is null when the typed path would leave the root (absolute, or
 * with a `..` segment): the picker then lists no folder.
 */
export function mentionQueryParts(query) {
  const normalized = String(query ?? '').replaceAll('\\', '/');
  const index = normalized.lastIndexOf('/');
  let directory = index < 0 ? '' : normalized.slice(0, index);
  if (leavesRoot(normalized)) directory = null;
  return { directory, name: normalized.slice(index + 1) };
}

/**
 * The @ picker's rows, each `{ path, kind, ignored, root? }`: first the direct
 * entries of the typed directory whose names start with the typed name
 * (folders first, ignored ones included), then fuzzy matches over the index
 * (`createMentionIndex`), without duplicates and capped at `limit`.
 */
export function mentionCandidates({
  index = null,
  indexRoot = null,
  directory = '',
  entries = [],
  directoryRoot = null,
  query = '',
  limit = 50,
}) {
  const rows = [];
  const seen = new Set();
  const add = (row, root) => {
    if (rows.length < limit && !seen.has(row.path)) {
      seen.add(row.path);
      rows.push(root ? { ...row, root } : row);
    }
  };

  const name = mentionQueryParts(query).name.toLowerCase();
  const direct = (Array.isArray(entries) ? entries : [])
    .filter(
      (entry) =>
        typeof entry?.name === 'string' &&
        entry.name.toLowerCase().startsWith(name),
    )
    .sort(
      (left, right) =>
        Number(right.kind === 'directory') -
          Number(left.kind === 'directory') ||
        (left.name < right.name ? -1 : left.name > right.name ? 1 : 0),
    );
  for (const entry of direct) {
    add(
      {
        path: directory ? `${directory}/${entry.name}` : entry.name,
        kind: entry.kind === 'directory' ? 'directory' : 'file',
        ignored: Boolean(entry.ignored),
      },
      directoryRoot,
    );
  }
  for (const match of index?.search(query, limit) ?? []) {
    add({ ...match, ignored: false }, indexRoot);
  }
  return rows;
}

/**
 * A listing's index, prepared once for fast picker searches. `search(query,
 * limit)` returns `{ path, kind }` in editor-style fuzzy order. Tiers, best
 * first: the whole query as a substring of the last path segment, as a
 * substring of the path, then as a subsequence of the path (segment-boundary
 * and adjacency aware). Within a tier, earlier and shorter matches rank
 * higher; files and folders (named without their trailing slash) rank alike.
 * While the query only grows, a search looks only at the previous matches,
 * and it scores subsequence matches only when the substring tiers leave room.
 */
export function createMentionIndex({ files = [], directories = [] } = {}) {
  const items = [];
  const addItems = (paths, kind) => {
    for (const raw of Array.isArray(paths) ? paths : []) {
      if (typeof raw !== 'string') continue;
      const path = kind === 'directory' ? raw.replace(/\/+$/, '') : raw;
      if (!path) continue;
      const lower = path.toLowerCase();
      items.push({ path, kind, lower, nameStart: lower.lastIndexOf('/') + 1 });
    }
  };
  addItems(files, 'file');
  addItems(directories, 'directory');

  // Match positions of the previous query and of the current one, swapped
  // after each search, plus which current matches are subsequence-only.
  let previous = new Int32Array(items.length);
  let current = new Int32Array(items.length);
  const subsequenceOnly = new Uint8Array(items.length);
  let previousQuery = null;
  let previousCount = 0;

  function search(query, limit = 50) {
    const normalized = String(query ?? '')
      .trim()
      .toLowerCase()
      .replaceAll('\\', '/');
    if (!normalized) {
      previousQuery = null;
      return items.slice(0, limit).map(({ path, kind }) => ({ path, kind }));
    }

    // Every match of a longer query also matched its prefix.
    const narrowed =
      previousQuery !== null && normalized.startsWith(previousQuery);
    const total = narrowed ? previousCount : items.length;
    const best = createTopList(limit);
    let count = 0;
    for (let position = 0; position < total; position += 1) {
      const itemIndex = narrowed ? previous[position] : position;
      const item = items[itemIndex];
      const nameIndex = item.lower.indexOf(normalized, item.nameStart);
      const pathIndex =
        nameIndex === -1 ? item.lower.indexOf(normalized) : nameIndex;
      if (nameIndex !== -1) {
        best.offer(
          FILENAME_SUBSTRING_TIER -
            (nameIndex - item.nameStart) * 100 -
            (item.lower.length - item.nameStart),
          item,
        );
      } else if (pathIndex !== -1) {
        best.offer(
          PATH_SUBSTRING_TIER - pathIndex * 100 - item.lower.length,
          item,
        );
      } else if (!isSubsequence(item.lower, normalized)) {
        continue;
      }
      subsequenceOnly[count] = pathIndex === -1 ? 1 : 0;
      current[count] = itemIndex;
      count += 1;
    }
    // Only a list full of substring hits rules out every subsequence hit.
    if (!best.full()) {
      for (let position = 0; position < count; position += 1) {
        if (!subsequenceOnly[position]) continue;
        const item = items[current[position]];
        best.offer(subsequenceScore(item.lower, normalized), item);
      }
    }
    [previous, current] = [current, previous];
    previousQuery = normalized;
    previousCount = count;
    return best.items().map(({ path, kind }) => ({ path, kind }));
  }

  return { search };
}

const FILENAME_SUBSTRING_TIER = 2_000_000;
const PATH_SUBSTRING_TIER = 1_000_000;

// The `limit` best items, ordered by score, then shorter path, then path; an
// offer that cannot make the cut costs one comparison.
function createTopList(limit) {
  const scores = [];
  const kept = [];
  const before = (score, item, index) =>
    score > scores[index] ||
    (score === scores[index] &&
      (item.path.length < kept[index].path.length ||
        (item.path.length === kept[index].path.length &&
          item.path < kept[index].path)));
  return {
    offer(score, item) {
      if (limit <= 0) return;
      if (kept.length === limit && !before(score, item, limit - 1)) return;
      let position = kept.length;
      while (position > 0 && before(score, item, position - 1)) {
        position -= 1;
      }
      scores.splice(position, 0, score);
      kept.splice(position, 0, item);
      if (kept.length > limit) {
        scores.pop();
        kept.pop();
      }
    },
    full() {
      return kept.length >= limit;
    },
    items() {
      return kept;
    },
  };
}

function isSubsequence(path, query) {
  let pathIndex = 0;
  for (const queryChar of query) {
    pathIndex = path.indexOf(queryChar, pathIndex);
    if (pathIndex === -1) {
      return false;
    }
    pathIndex += 1;
  }
  return true;
}

// Greedy left-to-right subsequence match. Bonuses reward hits at segment
// boundaries (after / _ - . or the path start) and adjacent runs; each skipped
// character costs a little, so tight matches in short paths bubble up.
function subsequenceScore(path, query) {
  let score = 0;
  let pathIndex = 0;
  let previousHit = -2;

  for (const queryChar of query) {
    const found = path.indexOf(queryChar, pathIndex);
    const previousChar = found > 0 ? path[found - 1] : '';
    if (found === 0 || '/_-.'.includes(previousChar)) {
      score += 30;
    }
    if (found === previousHit + 1) {
      score += 20;
    }
    score -= Math.min(found - (previousHit + 1), 30);
    previousHit = found;
    pathIndex = found + 1;
  }

  return score - path.length * 0.1;
}
