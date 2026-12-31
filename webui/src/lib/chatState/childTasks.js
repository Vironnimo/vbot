import { qualifyAgentAddress } from '../agentAddress.js';
import { t } from '../i18n.js';
import {
  mergeBoundedEntries,
  replaceActiveSubAgentStatuses,
  subAgentGuardKeysForEvictedStatuses,
} from '../clientCaches.js';
import {
  isSubAgentSpawnTool,
  laterCommandState,
  resolveSubAgentCancelPlan,
  subAgentDotStatus,
  subAgentEffectiveRunId,
  subAgentNavigationTarget,
  subAgentNeedsStatusVerification,
  subAgentResultData,
  visibleRunChildren,
} from '../chatTimelinePresentation.js';
import {
  beginSessionAction,
  isRecord,
  sessionGenerationKey,
  sessionKey,
  TERMINAL_RUN_STATUSES,
} from './sessionState.js';

const SUBAGENT_LEGACY_HISTORY_LIMIT = 20;
const SUBAGENT_STATUS_CACHE_LIMIT = 2000;
// Leave room for interactive requests while restoring a long Timeline.
const TIMELINE_INSPECTION_LIMIT = 4;
const COMMAND_STATUS_CACHE_LIMIT = 200;
const SUBAGENT_WORK_CACHE_LIMIT = 200;
const SUBAGENT_WORK_KINDS = new Set(['subagent', 'command', 'terminal']);
// The WebUI's own state of a command the server no longer knows: it ended,
// but how is unknown.
const COMMAND_STATUS_ENDED = 'ended';
const RPC_ERROR_COMMAND_NOT_FOUND = 'command_not_found';

// Internal child-task lifecycle: the bounded Sub-Agent status cache,
// exact-work inspection, Sub-Agent cancellation, and the live statuses,
// stopping and output of background shell commands. A Sub-Agent's answers
// reach the Parent Session as delivered messages, so no result is fetched
// here.
export function createChatChildTasks({ chatState, operations, errorMessage }) {
  // A status update redraws the same rows. Advance each check only once
  // from a tree lookup to an exact fallback, including when either fails.
  const timelineChecks = new Map();
  const subAgentStatusInflightKeys = new Set();
  const subAgentInspections = new Map();
  let timelineScopes = new Set();
  const pendingRows = [];
  let pendingTree = null;
  let timelineRead = null;
  let timelineParent = '';
  // Consecutive calls can have the same Tool name. Track writes, bounded
  // by the same eviction as the status cache.
  const toolRevisions = new Map();
  const snapshotToolRevisions = new WeakMap();
  let toolRevision = 0;

  function trimmedString(value) {
    return typeof value === 'string' ? value.trim() : '';
  }

  // The suffix after the field name is a Run id, a Sub-Agent id or an
  // Agent::Session address. Evicting a loaded row's status makes its frozen
  // 'running' result visible again and triggers another inspection.
  function onTimeline(key) {
    return timelineScopes.has(key.slice(key.indexOf(':') + 1));
  }

  // Both the stream and inspection can move the Session to its next Run.
  // Carry only that Run's details across the switch. A Tool event may
  // already have reached its Run while the Session still followed another.
  function projectSelectedRunDetails(updates) {
    const statuses = chatState.subAgentStatuses;
    for (const [key, runId] of Object.entries(updates)) {
      if (!key.startsWith('sessionRun:') || statuses[key] === runId) continue;
      // Initial resolution can have live Session details but no known Run.
      if (runId && statuses[key] == null) continue;
      const sessionKey = key.slice('sessionRun:'.length);
      for (const field of ['Tool', 'Started', 'Duration']) {
        const runKey = `run${field}:${runId}`;
        const sessionField = `session${field}:${sessionKey}`;
        const value = runId ? (updates[runKey] ?? statuses[runKey]) : undefined;
        if (value != null || statuses[sessionField] != null)
          updates[sessionField] = value ?? (field === 'Duration' ? null : '');
      }
    }
  }

  function applySubAgentStatusUpdates(updates, options) {
    chatState.subAgentActivityRevision += 1;
    mergeSubAgentStatuses(updates, options);
  }

  function mergeSubAgentStatuses(updates, { replaceActive = false } = {}) {
    if (replaceActive) {
      timelineChecks.clear();
      timelineRead = null;
      pendingTree = null;
      pendingRows.length = 0;
    }
    projectSelectedRunDetails(updates);
    const { entries, evictedKeys } = replaceActive
      ? replaceActiveSubAgentStatuses(
          chatState.subAgentStatuses,
          updates,
          SUBAGENT_STATUS_CACHE_LIMIT,
          onTimeline,
        )
      : mergeBoundedEntries(
          chatState.subAgentStatuses,
          updates,
          SUBAGENT_STATUS_CACHE_LIMIT,
          onTimeline,
        );
    for (const key of Object.keys(updates)) {
      if (key.startsWith('runTool:') || key.startsWith('sessionTool:')) {
        toolRevisions.set(key, ++toolRevision);
      }
    }
    publishStatuses(entries, evictedKeys);
  }

  function publishStatuses(entries, evictedKeys) {
    chatState.subAgentStatuses = entries;
    snapshotToolRevisions.set(chatState.subAgentStatuses, toolRevision);
    for (const key of evictedKeys) toolRevisions.delete(key);
    for (const guardKey of subAgentGuardKeysForEvictedStatuses(evictedKeys)) {
      timelineChecks.delete(guardKey);
    }
  }

  function normalizedSubAgentStatus(value) {
    const status = trimmedString(value).toLowerCase();
    if (status === 'failed' || status === 'error') {
      return 'failed';
    }
    if (status === 'cancelled' || status === 'canceled') {
      return 'cancelled';
    }
    if (status === 'interrupted') {
      return 'interrupted';
    }
    if (status === 'queued') {
      return 'queued';
    }
    if (status === 'running') {
      return 'running';
    }
    if (status === 'idle') return 'idle';
    return 'completed';
  }

  function selectionCurrent(sessionKey, workId, previous) {
    return [
      `session:${sessionKey}`,
      `sessionStarted:${sessionKey}`,
      `sessionRun:${sessionKey}`,
      `workGeneration:${workId}`,
      `workQueue:${workId}`,
      `workRun:${workId}`,
    ].every((key) => chatState.subAgentStatuses[key] === previous[key]);
  }

  function recordSelection(updates, sessionKey, workId, entry, runId) {
    if (workId && entry.generation_id) {
      updates[`workGeneration:${workId}`] = entry.generation_id;
      updates[`workQueue:${workId}`] = entry.item_id ?? '';
    }
    // An empty selection clears the previous Run, an unknown one leaves it alone.
    if (runId == null) return;
    updates[`sessionRun:${sessionKey}`] = runId;
    if (workId) updates[`workRun:${workId}`] = runId;
  }

  // Repeated snapshots must not wake subscribers to the status cache.
  // Live events still record Tool writes even when the name repeats.
  function applySnapshot(updates) {
    for (const key of Object.keys(updates)) {
      if (chatState.subAgentStatuses[key] === updates[key]) delete updates[key];
    }
    if (Object.keys(updates).length) mergeSubAgentStatuses(updates);
  }

  function applySubAgentInspection(target, inspection, previous, revision) {
    const updates = {};
    collectSubAgentStatus(updates, target, inspection, previous, revision);
    applySnapshot(updates);
  }

  function collectSubAgentStatus(
    updates,
    { agentId, sessionId, runId = '', workId = '' },
    inspection,
    previousStatuses,
    previousToolRevision = toolRevision,
  ) {
    let status = normalizedSubAgentStatus(inspection?.status);
    const inspectedRunId =
      trimmedString(inspection?.run_id) ||
      (['queued', 'idle'].includes(status) ? '' : runId || null);
    const knownStatus = chatState.subAgentStatuses[`run:${inspectedRunId}`];
    const stale =
      inspectedRunId &&
      TERMINAL_RUN_STATUSES.has(knownStatus) &&
      ['running', 'queued'].includes(status);
    if (stale) status = knownStatus;
    if (inspectedRunId) {
      updates[`run:${inspectedRunId}`] = status;
    }
    // Session-scoped keys use the requesting row's address — the child's
    // outside address the row itself reads (`chatRunStream/activity.js`).
    const address = trimmedString(agentId);
    const sessionKey = `${address}::${sessionId}`;
    const sessionCurrent =
      address && selectionCurrent(sessionKey, workId, previousStatuses);
    if (sessionCurrent) {
      recordSelection(updates, sessionKey, workId, inspection, inspectedRunId);
      updates[`session:${sessionKey}`] = status;
    }

    const startedAt =
      trimmedString(inspection?.started_at) ||
      trimmedString(inspection?.timing?.started_at);
    if (!stale && startedAt) {
      if (inspectedRunId) updates[`runStarted:${inspectedRunId}`] = startedAt;
      if (sessionCurrent) updates[`sessionStarted:${sessionKey}`] = startedAt;
    }

    const durationMs =
      inspection?.duration_ms ?? inspection?.timing?.duration_ms;
    if (!stale && Number.isFinite(durationMs) && durationMs >= 0) {
      if (inspectedRunId) {
        updates[`runDuration:${inspectedRunId}`] = durationMs;
      }
      if (sessionCurrent) updates[`sessionDuration:${sessionKey}`] = durationMs;
    }
    const toolName = trimmedString(inspection?.tool_name);
    if (!stale && toolName) {
      // A Tool event can advance either projection without changing status.
      const runTool = `runTool:${inspectedRunId}`;
      const sessionTool = `sessionTool:${sessionKey}`;
      const unchanged = (key) =>
        (toolRevisions.get(key) ?? 0) <= previousToolRevision &&
        chatState.subAgentStatuses[key] === previousStatuses[key];
      if (inspectedRunId && unchanged(runTool)) {
        updates[runTool] = toolName;
      }
      if (sessionCurrent && unchanged(sessionTool)) {
        updates[sessionTool] = toolName;
      }
    }
  }

  function workAddress({ workId, agentId, sessionId, projectId = '' }) {
    return {
      id: workId,
      agent_id: qualifyAgentAddress(agentId, projectId),
      session_id: sessionId,
    };
  }

  // Rows from before Sub-Agent ids carry only the child Session: its History
  // says whether the row's Run (or any Run) is active or how it ended.
  async function legacySubAgentInspection({
    agentId,
    sessionId,
    runId = '',
    projectId = '',
  }) {
    const history = await operations.loadChatHistory({
      agent_id: qualifyAgentAddress(agentId, projectId),
      session_id: sessionId,
      limit: SUBAGENT_LEGACY_HISTORY_LIMIT,
    });
    const activeRunId = trimmedString(history?.active_run?.run_id);
    if (history?.active_run && (!runId || activeRunId === runId)) {
      return { run_id: activeRunId, status: 'running' };
    }

    const messages = Array.isArray(history?.messages) ? history.messages : [];
    const summary = [...messages].reverse().find((message) => {
      if (!message || message.role !== 'run_summary') {
        return false;
      }
      return !runId || trimmedString(message.run_id) === runId;
    });
    if (summary) {
      return {
        run_id: trimmedString(summary.run_id),
        status: normalizedSubAgentStatus(summary.status),
        timing: summary.timing,
      };
    }
    return { run_id: runId || null, status: 'completed' };
  }

  async function refreshSubAgent(target, { afterStop = false } = {}) {
    // A missing public id can mean the Session address now belongs to
    // different work. Only rows that never had an id may rely on History.
    const { workId } = target;
    if (!workId) {
      const previous = chatState.subAgentStatuses;
      const previousToolRevision = toolRevision;
      const inspection = await legacySubAgentInspection(target);
      applySubAgentInspection(
        target,
        inspection,
        previous,
        previousToolRevision,
      );
      return inspection;
    }

    // Share ordinary reads. A stop needs a fresh snapshot and supersedes
    // pending reads for both the row and its list of background work.
    const pending = subAgentInspections.get(workId);
    if (pending && !afterStop) return pending;
    const current = inspect();
    subAgentInspections.set(workId, current);
    try {
      return await current;
    } finally {
      if (subAgentInspections.get(workId) === current)
        subAgentInspections.delete(workId);
    }

    async function inspect() {
      const key = `${target.agentId}::${target.sessionId}`;
      for (;;) {
        const previous = chatState.subAgentStatuses;
        const previousToolRevision = toolRevision;
        const inspection = await operations.inspectSubAgentWork(
          workAddress(target),
        );
        if (subAgentInspections.get(workId) !== current) return null;
        // A delayed end event can describe the old Run while a successor
        // is already queued. Read again before committing either projection.
        if (!selectionCurrent(key, workId, previous)) continue;
        applySubAgentInspection(
          target,
          inspection,
          previous,
          previousToolRevision,
        );
        chatState.subAgentWork = mergeBoundedEntries(
          chatState.subAgentWork,
          { [workId]: inspectedWork(inspection) },
          SUBAGENT_WORK_CACHE_LIMIT,
        ).entries;
        return inspection;
      }
    }
  }

  async function verifySubAgentStatus(target) {
    const { guardKey } = target;
    timelineChecks.set(guardKey, 'exact');
    subAgentStatusInflightKeys.add(guardKey);
    try {
      await refreshSubAgent(target).catch(() => null);
    } finally {
      subAgentStatusInflightKeys.delete(guardKey);
      inspectPendingRows();
    }
  }

  // Keep the selection the operator saw. A refresh may discover a successor,
  // but must never turn that discovery into a second cancellation target.
  async function stopSelectedSubAgent(
    scope,
    { tool, target, subAgentId = '', sessionState, projectId = '' } = {},
  ) {
    const statuses = chatState.subAgentStatuses;
    const plan = target
      ? { kind: 'inspect', ...target, workId: subAgentId }
      : resolveSubAgentCancelPlan(tool, statuses);
    if (!plan || !sessionState) return false;
    const row = plan.kind === 'run' ? subAgentNavigationTarget(tool) : plan;
    if (!row) return false;
    const workId = plan.workId ?? trimmedString(subAgentResultData(tool).id);
    const request = { ...row, workId, projectId: target ? '' : projectId };
    const key = `${row.agentId}::${row.sessionId}`;
    const status = statuses[`session:${key}`];
    const runId =
      scope === 'turn' &&
      status !== 'queued' &&
      (plan.kind === 'run'
        ? plan.runId
        : status === 'running' && statuses[`sessionRun:${key}`]);
    const itemId =
      scope === 'turn' &&
      status === 'queued' &&
      statuses[`workQueue:${workId}`];
    const current = beginSessionAction(sessionState);
    try {
      // Legacy rows may cancel only their own explicitly identified Run.
      if (!workId && scope === 'turn' && plan.kind === 'run') {
        const run = await operations.cancelRun(plan.runId, { reason: 'user' });
        if (run.status) {
          applySubAgentStatusUpdates({ [`run:${plan.runId}`]: run.status });
        }
        return run.status === 'cancelled';
      }
      if (!workId || (scope === 'turn' && !runId && !itemId)) {
        await refreshSubAgent(request);
        return false;
      }
      const generationId =
        statuses[`workGeneration:${workId}`] ||
        (await refreshSubAgent(request))?.generation_id;
      if (!generationId || !current()) return false;
      let result;
      try {
        result = await operations.stopSubAgent({
          ...workAddress(request),
          expected_generation_id: generationId,
          scope,
          ...(runId && { run_id: runId }),
          ...(itemId && { item_id: itemId }),
        });
        return result.stopped > 0;
      } finally {
        // The Run may have finished or another task may be waiting, even
        // when the response to the stop was lost. Keep the stop outcome
        // (including its original error) if inspection fails too.
        await refreshSubAgent(request, { afterStop: true }).catch((error) => {
          if (!result || !current()) return;
          const prefix =
            result.stopped > 0
              ? t('chat.subAgentStoppedRefreshError')
              : t('chat.subAgentUnchangedRefreshError');
          sessionState.actionError = `${prefix} ${errorMessage(error)}`;
        });
      }
    } catch (error) {
      if (!current()) return false;
      const prefix =
        scope === 'turn' ? t('chat.cancelError') : t('chat.stopAllError');
      sessionState.actionError = `${prefix} ${errorMessage(error)}`;
      return false;
    }
  }

  const cancelSubAgent = (request) => stopSelectedSubAgent('turn', request);
  const stopSubAgentWork = (request) => stopSelectedSubAgent('tree', request);

  function inspectedWork(inspection) {
    const running = (
      Array.isArray(inspection.running) ? inspection.running : []
    )
      .filter(
        (entry) =>
          isRecord(entry) &&
          SUBAGENT_WORK_KINDS.has(entry.kind) &&
          trimmedString(entry.id),
      )
      .map((entry) => ({
        kind: entry.kind,
        id: trimmedString(entry.id),
        label: trimmedString(entry.label),
      }));
    return {
      runId: trimmedString(inspection.run_id),
      agentId: qualifyAgentAddress(inspection.agent_id, inspection.project_id),
      model: trimmedString(inspection.model),
      thinkingEffort: inspection.thinking_effort,
      repliesToUser: inspection.reply_target === 'user',
      running,
    };
  }

  // Reads what a Sub-Agent still runs besides its own Run, for its details
  // while the user looks at its row. The inspection also refreshes the row's
  // status. Rows without a Sub-Agent id predate inspection and stay as they
  // are; a failed read keeps the last known work.
  async function loadSubAgentWork({
    tool,
    target = tool ? subAgentNavigationTarget(tool) : null,
    subAgentId = '',
    projectId = '',
  } = {}) {
    const workId = subAgentId || trimmedString(subAgentResultData(tool).id);
    if (!target || !workId || subAgentInspections.has(workId)) {
      return false;
    }
    try {
      const request = {
        agentId: target.agentId,
        sessionId: target.sessionId,
        runId: tool
          ? subAgentEffectiveRunId(tool, chatState.subAgentStatuses)
          : '',
        workId,
        projectId: tool ? projectId : '',
      };
      return Boolean(await refreshSubAgent(request));
    } catch {
      return false;
    }
  }

  // The live state of background commands comes from two sources: App's
  // bounded map of `command_status_changed` (`{ status, stillRunning,
  // sessionId }` by command id), forwarded whole on every change, and what
  // this Chat's own stop and output reads learned (bounded). Both join into
  // `chatState.commandStatuses` by Session, the state that got further
  // winning, so a stop shown at once is not undone by a `running` the
  // forwarded map still holds. A Session learns only from its own replies:
  // a fork holds its source's command ids, and the server answers a fork
  // that the command is unknown while it still runs in the source. A
  // reconnect that may have missed an end forgets both: App starts its map
  // over, and so does this Chat.
  let forwardedCommandStatuses = {};
  let learnedCommandStatuses = {};

  function publishCommandStatuses() {
    const bySession = {};
    const join = (sessionId, commandId, entry) => {
      const state = laterCommandState(bySession[sessionId]?.[commandId], entry);
      if (sessionId && commandId && state) {
        bySession[sessionId] ??= {};
        bySession[sessionId][commandId] = state;
      }
    };
    for (const [commandId, entry] of Object.entries(forwardedCommandStatuses)) {
      join(trimmedString(entry?.sessionId), commandId, entry);
    }
    for (const entry of Object.values(learnedCommandStatuses)) {
      join(entry.sessionId, entry.commandId, entry);
    }
    chatState.commandStatuses = bySession;
  }

  function learnCommandStatus(sessionId, commandId, report) {
    const key = `${sessionId}\u0000${commandId}`;
    const state = laterCommandState(learnedCommandStatuses[key], report);
    if (!state) {
      return;
    }
    learnedCommandStatuses = mergeBoundedEntries(
      learnedCommandStatuses,
      { [key]: { ...state, sessionId, commandId } },
      COMMAND_STATUS_CACHE_LIMIT,
    ).entries;
    publishCommandStatuses();
  }

  // Stops a background command of the Session for the user, or the processes
  // it left running after its shell exited; a stopped command's Agent then
  // receives the stopped result. The reply's status shows at once, before
  // its event arrives. A command the server no longer knows has ended: it
  // shows as such, and there is nothing left to stop.
  async function stopCommand({ sessionState, commandId = '' } = {}) {
    const normalizedCommandId = trimmedString(commandId);
    const sessionId = sessionState?.sessionId;
    if (!sessionId || !normalizedCommandId) {
      return false;
    }

    const current = beginSessionAction(sessionState);
    try {
      const result = await operations.stopCommand(
        sessionId,
        normalizedCommandId,
      );
      if (!current()) return false;
      learnCommandStatus(sessionId, normalizedCommandId, {
        status: trimmedString(result?.status),
        stillRunning: false,
      });
      return true;
    } catch (error) {
      if (!current()) return false;
      if (error?.code === RPC_ERROR_COMMAND_NOT_FOUND) {
        learnCommandStatus(sessionId, normalizedCommandId, {
          status: COMMAND_STATUS_ENDED,
        });
        return true;
      }
      sessionState.actionError = `${t(
        'chat.cancelBackgroundTaskError',
      )} ${errorMessage(error)}`;
      return false;
    }
  }

  // Reads a background command's state and newest output for the Activity
  // panel's output view. The state the read reports joins the live states
  // (a further state is never undone). Resolves to
  // `{ ok: true, status, stillRunning, output }`, or
  // `{ ok: false, error, gone }` when the read failed; `gone` means the
  // server no longer knows the command, which then shows as ended.
  async function loadCommandOutput({ sessionState, commandId = '' } = {}) {
    const normalizedCommandId = trimmedString(commandId);
    const sessionId = sessionState?.sessionId;
    if (!sessionId || !normalizedCommandId) {
      return { ok: false, error: '', gone: true };
    }
    try {
      const result = await operations.loadCommandOutput(
        sessionId,
        normalizedCommandId,
      );
      const status = trimmedString(result?.status);
      const stillRunning = result?.still_running === true;
      learnCommandStatus(sessionId, normalizedCommandId, {
        status,
        stillRunning,
        ...(Array.isArray(result?.processes)
          ? {
              processes: result.processes,
              processesObservedAt: result.processes_observed_at,
            }
          : {}),
      });
      return {
        ok: true,
        status,
        stillRunning,
        output: typeof result?.output === 'string' ? result.output : '',
      };
    } catch (error) {
      const gone = error?.code === RPC_ERROR_COMMAND_NOT_FOUND;
      if (gone) {
        learnCommandStatus(sessionId, normalizedCommandId, {
          status: COMMAND_STATUS_ENDED,
        });
      }
      return { ok: false, error: errorMessage(error), gone };
    }
  }

  function treeParent(agentAddress, sessionId) {
    if (!agentAddress || !sessionId) return '';
    const key = sessionKey(agentAddress, sessionId);
    return sessionGenerationKey(key, chatState.sessions[key]?.generationEpoch);
  }

  // The Session panel and a freshly loaded Timeline often need the same
  // tree. Do not share a read across a live selection or Tool change.
  async function getSubAgentTree(agentAddress, sessionId, options) {
    if (options)
      return operations.getSubAgentTree(agentAddress, sessionId, options);
    const previous = chatState.subAgentStatuses;
    const parent = treeParent(agentAddress, sessionId);
    if (pendingTree?.parent === parent && pendingTree.previous === previous)
      return pendingTree.result;
    const result = operations.getSubAgentTree(agentAddress, sessionId);
    const reading = { parent, previous, result };
    pendingTree = reading;
    try {
      return await result;
    } finally {
      if (pendingTree === reading) pendingTree = null;
    }
  }

  function needsVerification(tool) {
    const statuses = chatState.subAgentStatuses;
    return subAgentNeedsStatusVerification(
      tool,
      subAgentDotStatus(tool, statuses),
      statuses,
    );
  }

  // Only the most recent projection may enqueue work. Inspect the newest
  // rows first and leave hovering and Stop independent of the backlog.
  function inspectPendingRows() {
    if (timelineRead) return;
    for (let i = pendingRows.length - 1; i >= 0; i--) {
      if (subAgentStatusInflightKeys.size >= TIMELINE_INSPECTION_LIMIT) break;
      const target = pendingRows[i];
      if (subAgentStatusInflightKeys.has(target.guardKey)) continue;
      pendingRows.splice(i, 1);
      if (
        timelineChecks.get(target.guardKey) === 'exact' ||
        !needsVerification(target.tool)
      )
        continue;
      void verifySubAgentStatus(target);
    }
  }

  async function verifyFromTree(agentAddress, sessionId) {
    for (const row of pendingRows) {
      if (row.workId) timelineChecks.set(row.guardKey, 'tree');
    }
    const reading = {};
    timelineRead = reading;
    const previous = chatState.subAgentStatuses;
    try {
      // A failed or incomplete read leaves the exact checks available.
      const result = await getSubAgentTree(agentAddress, sessionId).catch(
        () => null,
      );
      if (timelineRead !== reading) return;
      reconcileSubAgentTree(result?.subagents, previous);
    } finally {
      if (timelineRead === reading) {
        timelineRead = null;
        inspectPendingRows();
      }
    }
  }

  function reconcileSubAgentRows(
    items,
    { projectId = '', agentAddress, sessionId } = {},
  ) {
    const parent = treeParent(agentAddress, sessionId);
    if (timelineParent !== parent) {
      timelineParent = parent;
      timelineRead = null;
      // The panel can already have started the new Parent's read.
      if (pendingTree?.parent !== parent) pendingTree = null;
      timelineChecks.clear();
    }
    const previous = timelineScopes;
    timelineScopes = new Set();
    pendingRows.length = 0;
    let unresolved = 0;
    for (const item of Array.isArray(items) ? items : []) {
      for (const tool of visibleRunChildren(item).filter((child) =>
        isSubAgentSpawnTool(child),
      )) {
        const target = subAgentNavigationTarget(tool);
        if (!target) {
          continue;
        }
        const runId = subAgentEffectiveRunId(tool, chatState.subAgentStatuses);
        const workId = trimmedString(subAgentResultData(tool).id);
        const address = `${target.agentId}::${target.sessionId}`;
        const guardKey = runId || address;
        timelineScopes.add(address);
        if (runId) timelineScopes.add(runId);
        if (workId) timelineScopes.add(workId);
        if (
          timelineChecks.get(guardKey) !== 'exact' &&
          needsVerification(tool)
        ) {
          if (workId && !timelineChecks.has(guardKey)) unresolved++;
          pendingRows.push({
            ...target,
            runId,
            workId,
            projectId,
            tool,
            guardKey,
          });
        }
      }
    }
    // A Session change or unloaded page releases its extra space even
    // when no more updates arrive.
    let released = false;
    for (const key of previous) {
      if (timelineScopes.has(key)) continue;
      timelineChecks.delete(key);
      released = true;
    }
    if (released) {
      const { entries, evictedKeys } = mergeBoundedEntries(
        chatState.subAgentStatuses,
        {},
        SUBAGENT_STATUS_CACHE_LIMIT,
        onTimeline,
      );
      if (evictedKeys.length) publishStatuses(entries, evictedKeys);
    }
    if (timelineRead) return;
    if (parent && unresolved > TIMELINE_INSPECTION_LIMIT) {
      void verifyFromTree(agentAddress, sessionId);
    } else {
      inspectPendingRows();
    }
  }

  // The tree itself owns the history of finished tasks. Only active or
  // already tracked children need to update the live selection used by
  // Timeline rows and stop controls. Neither path requires an inspection.
  function reconcileSubAgentTree(entries, previousStatuses, previousWork = []) {
    const statuses = chatState.subAgentStatuses;
    const previousToolRevision =
      snapshotToolRevisions.get(previousStatuses) ?? 0;
    const updates = {};
    // A send withdrawn in another window never starts a Run, so no terminal
    // event retires its selection. Only a complete work snapshot can do so,
    // and only while the very same Queue item is still selected.
    if (previousWork.some((child) => child.status === 'queued')) {
      const active = new Set(entries.map((child) => child.id));
      for (const child of previousWork) {
        if (child.status !== 'queued' || active.has(child.id)) continue;
        const key = `${child.agent_id}::${child.session_id}`;
        if (
          statuses[`session:${key}`] !== 'queued' ||
          statuses[`workGeneration:${child.id}`] !== child.generation_id ||
          statuses[`workQueue:${child.id}`] !== (child.item_id ?? '') ||
          !selectionCurrent(key, child.id, previousStatuses)
        )
          continue;
        updates[`session:${key}`] = 'idle';
        updates[`workQueue:${child.id}`] = '';
      }
    }
    for (const entry of entries ?? []) {
      if (
        entry?.parent_id ||
        !entry?.id ||
        !entry.agent_id ||
        !entry.session_id
      )
        continue;
      const key = `${entry.agent_id}::${entry.session_id}`;
      const status =
        entry.status === 'working'
          ? 'running'
          : entry.status === 'queued'
            ? 'queued'
            : entry.last_run_status || 'idle';
      const runId = entry.run_id || entry.last_run_id || '';
      if (entry.status === 'idle') {
        const known = statuses[`session:${key}`];
        const selected = statuses[`workRun:${entry.id}`];
        if (!known && !selected && !timelineScopes.has(entry.id)) continue;
        if (
          known === status &&
          selected === runId &&
          statuses[`sessionRun:${key}`] === runId
        )
          continue;
      }
      if (!selectionCurrent(key, entry.id, previousStatuses)) continue;
      if (runId && timelineScopes.has(entry.id)) timelineScopes.add(runId);
      collectSubAgentStatus(
        updates,
        {
          agentId: entry.agent_id,
          sessionId: entry.session_id,
          workId: entry.id,
        },
        { ...entry, status, run_id: runId },
        previousStatuses,
        previousToolRevision,
      );
    }
    applySnapshot(updates);
  }

  // The View forwards App's live map of `command_status_changed` on every
  // change; applying it again is idempotent.
  function applyCommandStatuses(statuses) {
    forwardedCommandStatuses = isRecord(statuses) ? statuses : {};
    publishCommandStatuses();
  }

  // After a replay gap or a server restart, what this Chat learned may be
  // stale; App's map starts over at the same time.
  function forgetLearnedCommandStatuses() {
    learnedCommandStatuses = {};
    publishCommandStatuses();
  }

  return {
    getSubAgentTree,
    applyCommandStatuses,
    applySubAgentStatusUpdates,
    cancelSubAgent,
    forgetLearnedCommandStatuses,
    loadCommandOutput,
    loadSubAgentWork,
    reconcileSubAgentRows,
    reconcileSubAgentTree,
    stopCommand,
    stopSubAgentWork,
    dispose() {
      timelineRead = null;
      pendingTree = null;
      pendingRows.length = 0;
      timelineScopes.clear();
      subAgentInspections.clear();
      toolRevisions.clear();
      subAgentStatusInflightKeys.clear();
      timelineChecks.clear();
    },
  };
}
