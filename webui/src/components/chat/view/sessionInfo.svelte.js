import { untrack } from 'svelte';

import { isRunActive } from '$lib/chatState.js';
import { applySessionCompletionActivity } from '$lib/chatState/sessionState.js';
import { sessionChangeStats } from '$lib/chatTimelinePresentation.js';
import { sessionDisplayName } from '$lib/sessionListView.js';

// Live progress reads again at most this often; opening the panel, another
// Session, a Sessions refresh and the end of the displayed Session's Run read
// at once. Every Model request reports progress, and the tree-wide usage read
// is the server's most expensive one, so a shorter interval costs the server
// far more than the panel gains.
const LIVE_READ_INTERVAL_MS = 10_000;

// What the Session information panel shows about the displayed Session and
// the Sub-Agents below it: its list row (name, creation, last activity;
// `session.get`), its Sub-Agent tree (`subagent.tree`), and its change
// statistics and usage summed over its own Runs and those of its Sub-Agents
// at every depth (`session.change_stats` with `include_subagents`,
// `statistics.session_usage`), not only the loaded History. The server owns
// all of it, so it is read while the panel shows it: when it opens, when the
// displayed Session or a Sessions refresh changes, when the displayed
// Session's Run ends, and as work progresses - a loaded Run's own statistics
// or the Session's usage change, or a Sub-Agent status arrives. Reads run one
// at a time; progress arriving meanwhile is read once the last read ended and
// the interval passed, so the last progress is always read. The server stores
// a Run's statistics and usage before it streams them, so a read prompted by
// a live update or the Run's end already includes them.
//
// The Run events carry only the Session's own token counts, without cost and
// without its Sub-Agents, so the panel's usage cannot follow them and stays a
// server read.
//
// `stats` is null only for a confirmed empty result. With no result yet
// or after a failed read it is undefined, with a retry action on failure.
// `summary` and `usage` are null until their reads answer and `subAgents`
// is empty until then.
export function createSessionInfo(context) {
  let wanted = $state(false);
  let stats = $state.raw(undefined);
  let retryStats = $state.raw(null);
  let statsRequest = 0;
  let activeJob = null;
  let filesWanted = false;
  let summary = $state.raw(null);
  let row = $state.raw(null);
  let usage = $state.raw(null);
  let subAgents = $state.raw([]);
  let selection = null;
  let baseKey = '';
  let liveKey = '';
  let pending = null;
  let reading = false;
  let lastReadAt = 0;
  let timer = null;
  // Whether the displayed Session's Run was active at the last look.
  let wasRunning = false;

  let runRevision = $derived(runStatsRevision(context.timelineItems));
  let usageRevision = $derived(sessionUsageRevision(context.sessionUsage));

  $effect(() => {
    const open = wanted && context.ready;
    const addressing = context.target.activeAddressing();
    const displayKey = context.target.displayedSessionKey();
    const epoch = context.target.activeSessionState?.generationEpoch;
    // Closed, the panel does not follow the streaming timeline at all.
    const base = open ? `${displayKey}::${context.sessionsRefreshToken}` : '';
    const live = open
      ? `${runRevision}::${usageRevision}::${context.subAgentActivityRevision}`
      : '';
    const running = open && isRunActive(context.target.activeSessionState);
    untrack(() => {
      if (displayKey !== selection?.key || epoch !== selection?.epoch) {
        selection = { key: displayKey, epoch };
        activeJob = null;
        stats = undefined;
        retryStats = null;
        summary = null;
        row = null;
        usage = null;
        subAgents = [];
        baseKey = '';
        wasRunning = false;
      }
      // The Run's end reads its final figures without waiting.
      const runEnded = wasRunning && !running;
      wasRunning = running;
      if (
        !open ||
        !displayKey ||
        !addressing.agentAddress ||
        !addressing.sessionId
      ) {
        // Retain displayed values, but never let a response or file request
        // from a hidden panel update it after it becomes visible again.
        activeJob = null;
        retryStats = null;
        baseKey = '';
        pending = null;
        return;
      }
      const urgent = base !== baseKey || runEnded;
      if (!urgent && live === liveKey) {
        return;
      }
      baseKey = base;
      liveKey = live;
      pending = {
        agentAddress: addressing.agentAddress,
        sessionId: addressing.sessionId,
        urgent: urgent || Boolean(pending?.urgent),
      };
      pump();
    });
  });

  $effect(() => () => {
    clearTimeout(timer);
    timer = null;
    pending = null;
    activeJob = null;
  });

  function pump() {
    if (reading || !pending) {
      return;
    }
    if (timer) {
      if (!pending.urgent) {
        return;
      }
      clearTimeout(timer);
      timer = null;
    }
    const wait = pending.urgent
      ? 0
      : lastReadAt + LIVE_READ_INTERVAL_MS - Date.now();
    if (wait > 0) {
      timer = setTimeout(() => {
        timer = null;
        pump();
      }, wait);
      return;
    }
    const job = pending;
    pending = null;
    activeJob = job;
    reading = true;
    lastReadAt = Date.now();
    read(job).finally(() => {
      reading = false;
      pump();
    });
  }

  function currentSelection(job) {
    return wanted && context.ready && job === activeJob;
  }

  // Expansion and retry read only Changes, independent of a slower Usage
  // read. Never publish partial folder sums or pages from an older read.
  async function readStats(job) {
    const request = ++statsRequest;
    const current = () => request === statsRequest && currentSelection(job);
    retryStats = null;
    const page = (cursor = null) =>
      context.chatController.getSessionChangeStats(
        job.agentAddress,
        job.sessionId,
        {
          includeSubAgents: true,
          includeFiles: filesWanted,
          cursor,
        },
      );
    try {
      // A Run can replace paths without changing totals. Restart once before
      // offering a retry, without replacing the displayed tree meanwhile.
      for (let attempt = 0; attempt < 2; attempt++) {
        let result = await page();
        if (!current()) return;
        if (result?.change_stats === null) {
          stats = null;
          return;
        }
        const value = sessionChangeStats(result?.change_stats);
        if (!value) break;
        const revision = result.change_stats.files_revision;
        let cursor = result.next_cursor;
        while (cursor) {
          if (!filesWanted) return;
          result = await page(cursor);
          if (!current()) return;
          const next = sessionChangeStats(result?.change_stats);
          if (
            !next ||
            !revision ||
            result.change_stats.files_revision !== revision ||
            !sameTotals(value, next) ||
            cursor === result.next_cursor
          )
            break;
          value.fileStats.push(...next.fileStats);
          cursor = result.next_cursor;
        }
        if (cursor) continue;
        if (!sameChanges(stats, value)) stats = value;
        return;
      }
    } catch {
      // A missing or failed read is distinct from confirmed empty changes.
    }
    if (!current()) return;
    stats = undefined;
    retryStats = () => {
      if (wanted && current()) void readStats(job);
    };
  }

  // Full reads answer one at a time. Drop answers for another Session.
  async function read(job) {
    const { agentAddress, sessionId } = job;
    const current = () => currentSelection(job);
    const controller = context.chatController;
    const previousStatuses = context.subAgentStatuses;
    await Promise.all([
      readStats(job),
      controller
        .getSessionUsage(agentAddress, sessionId)
        .then((result) => {
          if (current() && result?.total) {
            usage = {
              session: result.session ?? null,
              subAgents: result.subagents ?? null,
              total: result.total,
              subAgentCount: Number(result.subagent_count) || 0,
            };
          }
        })
        .catch(() => {}),
      controller
        .getSubAgentTree(agentAddress, sessionId)
        .then((result) => {
          if (current() && Array.isArray(result?.subagents)) {
            subAgents = result.subagents;
            controller.reconcileSubAgentTree(subAgents, previousStatuses);
          }
        })
        .catch(() => {}),
      controller
        .getSession(agentAddress, sessionId)
        .then((result) => {
          const session = result?.session;
          if (current() && session) {
            row = session;
            applySessionCompletionActivity(
              context.target.activeSessionState,
              session,
            );
            summary = {
              displayName: sessionDisplayName(session),
              createdAt: session.created_at ?? null,
              lastActiveAt: session.last_active_at ?? null,
            };
          }
        })
        .catch(() => {}),
    ]);
  }

  return {
    get stats() {
      return stats;
    },
    get retryStats() {
      return retryStats;
    },
    get summary() {
      return summary;
    },
    get row() {
      return row;
    },
    get usage() {
      return usage;
    },
    get subAgents() {
      return subAgents;
    },
    setWanted(value, expanded) {
      const loadFiles =
        value && untrack(() => wanted) && expanded && !filesWanted;
      filesWanted = expanded;
      wanted = Boolean(value);
      if (loadFiles && activeJob && currentSelection(activeJob))
        void readStats(activeJob);
    },
  };
}

function sameTotals(left, right) {
  return (
    left.files === right.files &&
    left.added === right.added &&
    left.removed === right.removed
  );
}

// Keep the existing folder projection when only usage or task activity changed.
function sameChanges(left, right) {
  return (
    left &&
    sameTotals(left, right) &&
    left.listedFiles === right.listedFiles &&
    left.fileStats.length === right.fileStats.length &&
    left.fileStats.every((file, index) => {
      const next = right.fileStats[index];
      return (
        file.path === next.path &&
        file.added === next.added &&
        file.removed === next.removed
      );
    })
  );
}

// Changes whenever a loaded Run's own statistics change: live while it runs,
// final at its end, and when History adds or replaces Runs.
function runStatsRevision(items) {
  return (items ?? [])
    .filter((item) => item?.type === 'assistant_run')
    .map((item) => {
      const stats = item.changeStats;
      return stats ? `${stats.files}:${stats.added}:${stats.removed}` : '-';
    })
    .join('|');
}

// Changes with every model request the Session's own turns report.
function sessionUsageRevision(sessionUsage) {
  return `${sessionUsage?.input_tokens ?? 0}:${sessionUsage?.output_tokens ?? 0}`;
}
