// File-change statistics of assistant Runs and whole Sessions, plus their
// presentation: the compact summary ("3 files changed, +151 -15") and the
// changed-files card listing every file with its own line counts.
//
// The server computes every value: a Run's `change_stats` (streamed while it
// runs, carried by its terminal event and History summary) and a Session's
// totals over its own Runs (`session.change_stats`). This module only
// validates and presents them. Statistics are `{ files, added, removed,
// fileStats }`, where `fileStats` lists `{ path, added, removed }` in path
// order. A file's counts are null when they are unknown (Runs recorded before
// the server reported per-file counts); `files` may exceed `fileStats.length`
// when the server listed only part of the files.

import { t } from '$lib/i18n.js';
import { isPlainObject } from '$lib/values.js';

// A Run's change statistics, or null when it changed no files (a reported
// zero means its edits netted to nothing).
export const runChangeStats = (assistantRun) => {
  const stats = serverRunStats(assistantRun?.changeStats);
  return stats && stats.files > 0 ? stats : null;
};

// The change statistics of the Runs of one work span, shown once in its
// footer, or null when they changed no files. Like the Session totals, line
// counts are sums over the Runs; a file changed in several Runs counts once,
// and its own counts add up. An unnamed file may occur in another Run, so
// files is an upper bound when minimumFiles is present.
export const runsChangeStats = (runs) => {
  const stats = (runs ?? []).map(runChangeStats).filter(Boolean);
  if (stats.length <= 1) {
    return stats[0] ?? null;
  }
  const byPath = new Map();
  let unlisted = 0;
  let largestRun = 0;
  let added = 0;
  let removed = 0;
  for (const run of stats) {
    added += run.added;
    removed += run.removed;
    unlisted += Math.max(0, run.files - run.fileStats.length);
    largestRun = Math.max(largestRun, run.files);
    for (const entry of run.fileStats) {
      const known = byPath.get(entry.path);
      byPath.set(
        entry.path,
        known
          ? {
              path: entry.path,
              added: sumOrUnknown(known.added, entry.added),
              removed: sumOrUnknown(known.removed, entry.removed),
            }
          : { ...entry },
      );
    }
  }
  const files = byPath.size + unlisted;
  const minimumFiles = Math.max(largestRun, byPath.size);
  return {
    files,
    ...(minimumFiles < files ? { minimumFiles } : {}),
    added,
    removed,
    fileStats: [...byPath.values()],
  };
};

// A Session's change statistics from its `session.change_stats` value, or
// null when it changed no files or the value is malformed.
export const sessionChangeStats = (changeStats) => {
  if (!isPlainObject(changeStats)) {
    return null;
  }
  const { files, added, removed } = changeStats;
  if (![files, added, removed].every(isLineCount) || files === 0) {
    return null;
  }
  const fileStats = Array.isArray(changeStats.file_stats)
    ? changeStats.file_stats.filter(
        (entry) =>
          isPlainObject(entry) &&
          typeof entry.path === 'string' &&
          entry.path &&
          isCountOrUnknown(entry.added) &&
          isCountOrUnknown(entry.removed),
      )
    : [];
  return {
    files,
    added,
    removed,
    ...(isLineCount(changeStats.listed_files)
      ? { listedFiles: changeStats.listed_files }
      : {}),
    fileStats: fileStats.map(({ path, added, removed }) => ({
      path,
      added,
      removed,
    })),
  };
};

// Compact one-line label for change statistics, e.g. "3 files changed, +151 -15".
export const changeStatsLabel = (stats) => {
  if (!stats) {
    return '';
  }
  return `${filesChangedLabel(stats)}, +${stats.added} -${stats.removed}`;
};

// Structured change-stat parts for colored rendering: the file-count label
// (carrying the trailing comma) plus separate added/removed line counts.
// Rendered as one contiguous block, e.g. "6 files changed, +497 -387".
// Returns an empty array when the run changed no files.
export const changeStatsParts = (stats) => {
  if (!stats) {
    return [];
  }
  return [
    { kind: 'files', text: `${filesChangedLabel(stats)},` },
    { kind: 'added', text: `+${stats.added}` },
    { kind: 'removed', text: `-${stats.removed}` },
  ];
};

// Model of the changed-files card: the heading with the totals, the directory
// all listed files share (`rootSegments`, empty when they share none), and the
// files grouped by their folder below that shared directory. A group carries
// its folder ('' for files directly in the shared directory), its line sums
// and its rows; a row carries the file's name and its own line counts (null
// when unknown). `countKinds`
// names the count columns worth showing ('added', 'removed'): a kind no file
// has is left out. `unlisted` counts changed files the statistics do not name.
// Returns null when no file is named.
export const changedFilesCard = (stats, { tree = false } = {}) => {
  const fileStats = Array.isArray(stats?.fileStats) ? stats.fileStats : [];
  if (fileStats.length === 0) {
    return null;
  }
  const splitPaths = fileStats.map((entry) => splitPath(entry.path));
  const rootLength = sharedDirectoryLength(splitPaths);
  const rootSegments = splitPaths[0].segments.slice(0, rootLength);
  const groups = new Map();
  fileStats.forEach((entry, index) => {
    const { segments, separator } = splitPaths[index];
    const folders = segments.slice(rootLength, -1);
    // Session Changes rolls up each path into every ancestor, while a Run
    // footer keeps one flat heading per directory.
    const parts = tree && folders.length ? folders : [folders.join(separator)];
    let siblings = groups;
    let group;
    for (const [depth, part] of parts.entries()) {
      const directory = part || (folders.length ? separator : '');
      group = siblings.get(directory);
      if (!group) {
        const path = !directory
          ? ''
          : segments
              .slice(0, tree ? rootLength + depth + 1 : -1)
              .join(separator) || separator;
        group = {
          path,
          directory,
          added: 0,
          removed: 0,
          files: 0,
          rows: [],
          children: new Map(),
        };
        siblings.set(directory, group);
      }
      group.files++;
      group.added = sumOrUnknown(group.added, entry.added);
      group.removed = sumOrUnknown(group.removed, entry.removed);
      siblings = group.children;
    }
    group.rows.push({
      path: entry.path,
      name: segments.at(-1),
      added: entry.added,
      removed: entry.removed,
    });
  });
  return {
    title: filesChangedLabel(stats),
    added: stats.added,
    removed: stats.removed,
    rootSegments: rootSegments.map((segment, index) =>
      // A lone first segment is a filesystem root ('' or a drive), which
      // reads as a directory only with its separator.
      index < rootSegments.length - 1 || rootSegments.length === 1
        ? `${segment}${splitPaths[0].separator}`
        : segment,
    ),
    countKinds: ['added', 'removed'].filter((kind) =>
      fileStats.some((entry) => entry[kind] > 0),
    ),
    groups: sortedFolders(groups),
    unlisted: Math.max(0, stats.files - fileStats.length),
    unlistedMinimum: Math.max(
      0,
      (stats.minimumFiles ?? stats.files) - fileStats.length,
    ),
  };
};

function sortedFolders(groups) {
  return [...groups.values()]
    .sort((left, right) => compareText(left.directory, right.directory))
    .map((group) => ({
      ...group,
      children: sortedFolders(group.children),
      rows: group.rows.sort((left, right) =>
        compareText(left.name, right.name),
      ),
    }));
}

function sumOrUnknown(sum, value) {
  return sum === null || value === null ? null : sum + value;
}

function compareText(left, right) {
  return left < right ? -1 : left > right ? 1 : 0;
}

function filesChangedLabel({ files, minimumFiles }) {
  return files === 1
    ? t('chat.changeStats.filesOne')
    : t('chat.changeStats.filesMany', {
        count: minimumFiles == null ? files : `${minimumFiles}–${files}`,
      });
}

// Validated Run statistics carried by the live event, the terminal event or
// the History summary. Returns null when absent or malformed. Per-file counts
// are used only when they describe exactly the reported paths.
function serverRunStats(candidate) {
  if (!isPlainObject(candidate)) {
    return null;
  }
  const { files, added, removed } = candidate;
  if (![files, added, removed].every(isLineCount)) {
    return null;
  }
  const paths = Array.isArray(candidate.paths)
    ? candidate.paths.filter((path) => typeof path === 'string' && path)
    : [];
  const counts = Array.isArray(candidate.file_stats)
    ? candidate.file_stats
    : [];
  const countsMatch =
    counts.length === paths.length &&
    counts.every(
      (entry, index) =>
        isPlainObject(entry) &&
        entry.path === paths[index] &&
        isLineCount(entry.added) &&
        isLineCount(entry.removed),
    );
  return {
    files,
    added,
    removed,
    fileStats: paths.map((path, index) => ({
      path,
      added: countsMatch ? counts[index].added : null,
      removed: countsMatch ? counts[index].removed : null,
    })),
  };
}

function isCountOrUnknown(value) {
  return value === null || isLineCount(value);
}

function isLineCount(value) {
  return Number.isInteger(value) && value >= 0;
}

// A path's segments and the separator it uses ('\' for Windows paths).
function splitPath(path) {
  const separator = path.includes('\\') && !path.includes('/') ? '\\' : '/';
  const segments = path.startsWith('/') ? path.split('/') : path.split(/[\\/]/);
  // Keep a network host together with its prefix. Two empty ancestor
  // segments would both be keyed by the separator in a mixed-root tree.
  if (segments.length > 3 && !segments[0] && !segments[1] && segments[2]) {
    segments.splice(0, 3, path.slice(0, 2) + segments[2]);
  }
  return { segments, separator };
}

// Number of leading directory segments every path shares; a file name never
// counts as a shared directory.
function sharedDirectoryLength(splitPaths) {
  let length = splitPaths[0].segments.length - 1;
  for (const { segments } of splitPaths.slice(1)) {
    length = Math.min(length, segments.length - 1);
    let index = 0;
    while (
      index < length &&
      segments[index] === splitPaths[0].segments[index]
    ) {
      index += 1;
    }
    length = index;
  }
  return length;
}
