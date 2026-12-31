import { formatAgentAddress } from './agentAddress.js';
import {
  acknowledgeDataStoreIncident,
  getApplicationUpdateStatus,
  getDataStoreStatus,
  invalidateCatalogReads,
  isRunServerEvent,
  listBackgroundActivity,
  listModelFavorites,
  setModelFavorite,
} from './api.js';
import { mergeBoundedEntries } from './clientCaches.js';
import { refreshPermissionProfiles } from './permissionProfiles.js';
import { clearProviderUsage } from './providerUsage.svelte.js';
import { noteInvalidation } from './clientMetrics.js';
import {
  CONNECTION_REPLAY_STATUS_EPOCH_CHANGED,
  CONNECTION_REPLAY_STATUS_FRESH,
  CONNECTION_REPLAY_STATUS_GAP,
  CONNECTION_STATUS_CONNECTED,
  CONNECTION_STATUS_DISCONNECTED,
  connect,
  createConnectionState,
  disconnect,
} from './connectionState.js';
import {
  RESOURCE_TOKEN_AGENT_SECRETS,
  RESOURCE_TOKEN_AGENTS,
  RESOURCE_TOKEN_MEMORIES,
  RESOURCE_TOKEN_ARCHIVE,
  RESOURCE_TOKEN_CALENDAR,
  RESOURCE_TOKEN_CHANNELS,
  RESOURCE_TOKEN_CLIENTS,
  RESOURCE_TOKEN_CRON,
  RESOURCE_TOKEN_COMMANDS,
  RESOURCE_TOKEN_CREDENTIALS,
  RESOURCE_TOKEN_DEBUG_TRACES,
  RESOURCE_TOKEN_DEVICES,
  RESOURCE_TOKEN_MODELS,
  RESOURCE_TOKEN_SETUP,
  RESOURCE_TOKEN_STATISTICS,
  RESOURCE_TOKEN_PROJECTS,
  RESOURCE_TOKEN_SESSIONS,
  RESOURCE_TOKEN_SKILLS,
  RESOURCE_TOKEN_TERMINALS,
  RESOURCE_KIND_APPLICATION,
  RESOURCE_KIND_MODEL_FAVORITES,
  RESOURCE_KIND_NEW_TOOLS,
  RESOURCE_KIND_DATA_STORE,
  tokenKeysForKind,
} from './resourceInvalidation.js';
import {
  configureModelFavorites,
  loadModelFavorites,
} from './modelFavorites.svelte.js';
import { createRunEventFeed } from './runEventFeed.svelte.js';
import {
  applySessionActivityChange,
  renameSessionActivityAgent,
  sessionActivityFromSnapshot,
} from './sessionActivity.js';
import { appendSessionInvalidation } from './sessionInvalidation.js';
import { isPlainObject } from './values.js';

// The live statuses of background shell commands, oldest evicted first.
// ChatView re-applies the whole map, so no per-event bookkeeping is needed.
const MAX_COMMAND_STATUSES = 200;
const CONNECTION_READY_EVENT_TYPE = 'connection_ready';
const SERVER_UNAVAILABLE_NOTICE_DELAY_MS = 1000;
const SERVER_RESTORED_NOTICE_DURATION_MS = 1400;
const SERVER_NOTICE_OFFLINE = 'offline';
const SERVER_NOTICE_RESTORED = 'restored';

function validProviderObservation(entry) {
  return (
    typeof entry?.connection === 'string' &&
    Array.isArray(entry.windows) &&
    entry.windows.every(isPlainObject)
  );
}

function approvalSnapshot(value) {
  if (!Number.isSafeInteger(value?.revision) || !Array.isArray(value.requests))
    return null;
  return {
    ...value,
    requests: value.requests.filter(
      (request) =>
        typeof request?.id === 'string' &&
        (request.ancestors == null ||
          (Array.isArray(request.ancestors) &&
            request.ancestors.every(isPlainObject))),
    ),
  };
}

// A `session.delete` names the archived Session and its landing in the
// `sessions` scope. Every event yields a fresh object so a repeated deletion
// still reaches the Chat areas.
function sessionDeletionFromScope(scope) {
  const agentId = typeof scope?.agent_id === 'string' ? scope.agent_id : '';
  const deletedSessionId =
    typeof scope?.deleted_session_id === 'string'
      ? scope.deleted_session_id
      : '';
  if (!agentId || !deletedSessionId) {
    return null;
  }
  return {
    agentAddress: formatAgentAddress(agentId, scope.project_id),
    deletedSessionId,
    nextSessionId:
      typeof scope.next_session_id === 'string' ? scope.next_session_id : '',
  };
}

export function createAppControllerState() {
  return {
    archiveRefreshToken: 0,
    calendarRefreshToken: 0,
    channelsRefreshToken: 0,
    cronRefreshToken: 0,
    clientsRefreshToken: 0,
    commandsRefreshToken: 0,
    connectionSnapshot: null,
    providerObservations: [],
    permissionApprovals: { revision: -1, requests: [] },
    connectionState: createConnectionState(),
    debugTracesRefreshToken: 0,
    devicesRefreshToken: 0,
    modelsRefreshToken: 0,
    setupRefreshToken: 0,
    statisticsRefreshToken: 0,
    memoriesRefreshToken: 0,
    projectsRefreshToken: 0,
    providerAuthEvent: null,
    queueInvalidation: null,
    // The latest pushed `recall_index_status` payload; Settings reads the
    // full status on open and applies later pushes.
    recallIndexStatus: null,
    // The server's background activity list: loaded on every connection,
    // then replaced by each `activity_status` push.
    backgroundActivity: [],
    // Background shell commands by command id, from `command_status_changed`
    // (bounded, newest last): `{ status, stillRunning, sessionId }`, where
    // `stillRunning` marks processes the command started that still run after
    // its shell exited. A replay gap or a server restart may have lost an
    // end, so the map starts over then.
    commandStatuses: {},
    // The server's Session activity (`sessionActivity.js`): every working or
    // waiting Session by Session key. Null until the first
    // `connection_ready`, whose `session_activity` replaces it each time;
    // `session_activity_changed` updates one entry and idle removes it.
    sessionActivity: null,
    serverNoticeState: '',
    serverRecoveryGeneration: 0,
    sessionDeletion: null,
    // Bounded, id-ordered window of `resource_changed(kind:"sessions")`
    // scopes; owners refresh only what each scope names.
    sessionInvalidations: [],
    // Full Session-list refresh, bumped only when continuity is uncertain
    // (replay gap or server restart).
    sessionsRefreshToken: 0,
    dataStoreIncident: null,
    // The Secret Store projection of `data_store.status` (`secrets`).
    secretStore: null,
    // Saved credentials changed (Settings -> Credentials).
    credentialsRefreshToken: 0,
    // Agent Secrets, Secret requests or their Sources changed.
    agentSecretsRefreshToken: 0,
    // The server serves a newer WebUI build than this page runs.
    webuiOutdated: false,
    // The server installation's update check (`application.update_status`).
    applicationUpdate: null,
    skillsRefreshToken: 0,
    terminalsRefreshToken: 0,
    // Tools the user was not offered yet appeared or were decided.
    newToolsRefreshToken: 0,
  };
}

// The application boundary for connection lifecycle, server-event projection,
// and global invalidation. App.svelte supplies application actions (reload
// data, show a toast) and renders this state; navigation belongs to
// `navigation.svelte.js`.
export function createAppController({
  state,
  onAppError,
  onLoadProjects,
  canRemountViews = () => true,
  onConnectionReady = () => {},
  onAgentIdChanged = () => {},
  onReloadAgents,
  onRecoverInitialAgents = () => {},
  onReloadExtensionPages = async () => {},
  onExtensionChange = () => {},
  onPublicResourceChange = () => {},
  onScheduleSessionChange = () => {},
  onExtensionResourceChange = () => {},
  onExtensionNotification = () => {},
  // A Session's Portals changed (its `portals` scope), or, with null, every
  // Session's may have.
  onPortalsChanged = () => {},
  readDataStoreStatus = getDataStoreStatus,
  readApplicationUpdate = getApplicationUpdateStatus,
  readBackgroundActivity = listBackgroundActivity,
  acknowledgeIncident = acknowledgeDataStoreIncident,
  onCheckWebuiBuild = async () => {},
  onSpeechEvent = () => {},
  onComputersChanged = async () => {},
  unavailableNoticeDelayMs = SERVER_UNAVAILABLE_NOTICE_DELAY_MS,
  restoredNoticeDurationMs = SERVER_RESTORED_NOTICE_DURATION_MS,
}) {
  configureModelFavorites({
    load: listModelFavorites,
    save: setModelFavorite,
    onError: onAppError,
  });
  let sessionInvalidationSequence = state.sessionInvalidations?.at(-1)?.id ?? 0;
  let destroyed = false;
  let activityRevision = 0;
  let dataStoreRevision = 0;
  let applicationUpdateRevision = 0;
  let pendingAcknowledgement = null;
  // Run events bypass `state`: copying a window of them into reactive state
  // on every event made each one cost the whole window.
  const runEvents = createRunEventFeed();
  let unavailableNoticeTimer = null;
  let refreshRosterOnHello = false;
  let restoredNoticeTimer = null;

  async function loadBackgroundActivity() {
    const revision = ++activityRevision;
    try {
      const result = await readBackgroundActivity();
      if (destroyed || revision !== activityRevision) return;
      state.backgroundActivity = Array.isArray(result?.activities)
        ? result.activities
        : [];
    } catch {
      // Preserve the last snapshot until another push or connection succeeds.
    }
  }

  async function loadApplicationUpdate() {
    const revision = ++applicationUpdateRevision;
    try {
      const result = await readApplicationUpdate();
      if (destroyed || revision !== applicationUpdateRevision) return;
      state.applicationUpdate = result ?? null;
    } catch {
      // An older server has no update check; a failed read keeps the last answer.
    }
  }

  function applyDataStoreStatus(result) {
    if (Array.isArray(result?.incidents))
      state.dataStoreIncident = result.incidents[0] ?? null;
    if (result?.secrets) state.secretStore = result.secrets;
  }

  async function loadDataStoreStatus() {
    const revision = ++dataStoreRevision;
    // A read triggered by the acknowledgement's invalidation must observe
    // its completed mutation, not race its response with an older snapshot.
    if (pendingAcknowledgement) await pendingAcknowledgement.catch(() => {});
    if (destroyed || revision !== dataStoreRevision) return;
    try {
      const result = await readDataStoreStatus({
        noticesOnly: isPlainObject(state.connectionSnapshot?.app),
      });
      if (destroyed || revision !== dataStoreRevision) return;
      applyDataStoreStatus(result);
    } catch {
      // A transient read failure must not erase a durable recovery notice.
    }
  }

  function acknowledgeDataStoreRecovery() {
    if (pendingAcknowledgement) return pendingAcknowledgement;
    const incidentId = state.dataStoreIncident?.incident_id;
    if (destroyed || !incidentId) return Promise.resolve();
    // Invalidate reads already in flight; later reads wait for this write.
    dataStoreRevision += 1;
    pendingAcknowledgement = Promise.resolve()
      .then(() => acknowledgeIncident(incidentId))
      .then((result) => {
        if (!destroyed) applyDataStoreStatus(result);
      })
      .finally(() => {
        pendingAcknowledgement = null;
      });
    return pendingAcknowledgement;
  }

  function clearConnectionTimers() {
    if (unavailableNoticeTimer) {
      clearTimeout(unavailableNoticeTimer);
      unavailableNoticeTimer = null;
    }
    if (restoredNoticeTimer) {
      clearTimeout(restoredNoticeTimer);
      restoredNoticeTimer = null;
    }
  }

  function handleConnectionStatusChange() {
    const status = state.connectionState.status;
    if (status === CONNECTION_STATUS_DISCONNECTED) {
      if (restoredNoticeTimer) {
        clearTimeout(restoredNoticeTimer);
        restoredNoticeTimer = null;
      }
      if (state.serverNoticeState === SERVER_NOTICE_RESTORED) {
        state.serverNoticeState = '';
      }
      if (
        state.serverNoticeState !== SERVER_NOTICE_OFFLINE &&
        !unavailableNoticeTimer
      ) {
        unavailableNoticeTimer = setTimeout(() => {
          unavailableNoticeTimer = null;
          if (state.connectionState.status !== CONNECTION_STATUS_DISCONNECTED) {
            return;
          }
          state.serverNoticeState = SERVER_NOTICE_OFFLINE;
        }, unavailableNoticeDelayMs);
      }
      return;
    }

    if (unavailableNoticeTimer) {
      clearTimeout(unavailableNoticeTimer);
      unavailableNoticeTimer = null;
    }
    if (
      status === CONNECTION_STATUS_CONNECTED &&
      state.serverNoticeState === SERVER_NOTICE_OFFLINE
    ) {
      state.serverNoticeState = SERVER_NOTICE_RESTORED;
      if (canRemountViews()) state.serverRecoveryGeneration += 1;
      refreshRosterOnHello = true;
      restoredNoticeTimer = setTimeout(() => {
        restoredNoticeTimer = null;
        if (state.connectionState.status === CONNECTION_STATUS_CONNECTED) {
          state.serverNoticeState = '';
        }
      }, restoredNoticeDurationMs);
    }
  }

  // Replay can follow a newer snapshot. Only ignore a delta when that
  // specific projection was actually included in the hello.
  function snapshotCovers(event, rows) {
    const last = state.connectionSnapshot?.last_sequence;
    return (
      Array.isArray(rows) &&
      Number.isSafeInteger(last) &&
      Number.isSafeInteger(event.sequence) &&
      event.sequence <= last
    );
  }

  async function handleServerEvent(event) {
    if (destroyed) return;
    if (event.type === 'app_error') {
      onAppError(event.payload?.message ?? '');
      return;
    }
    if (event.type === 'provider_usage_observed') {
      if (event.sequence > (state.connectionSnapshot?.last_sequence ?? 0)) {
        const snapshot = event.payload;
        if (!validProviderObservation(snapshot)) return;
        const others = state.providerObservations.filter(
          (entry) =>
            entry.connection !== snapshot.connection ||
            entry.account !== snapshot.account,
        );
        state.providerObservations =
          snapshot.windows.length ||
          snapshot.credits?.enabled ||
          Number.isFinite(snapshot.credits?.balance)
            ? [...others, snapshot]
            : others;
      }
      return;
    }
    if (event.type === 'provider_auth_completed') {
      state.providerAuthEvent = event;
      return;
    }
    if (event.type === 'extension_notification') {
      onExtensionNotification(event.payload);
      return;
    }
    if (event.type === 'extension_resource_changed') {
      onExtensionResourceChange(event.payload);
      return;
    }
    if (event.type === CONNECTION_READY_EVENT_TYPE) {
      onConnectionReady();
      onSpeechEvent(event);
      invalidateCatalogReads();
      state.connectionSnapshot = event;
      clearProviderUsage();
      state.providerObservations = Array.isArray(event.provider_usage)
        ? event.provider_usage.filter(validProviderObservation)
        : [];
      // The hello is authoritative even after a server restart resets revision.
      state.permissionApprovals = approvalSnapshot(
        event.permissions_approvals,
      ) ?? {
        revision: -1,
        requests: [],
      };
      runEvents.resetActiveRuns(event.active_runs);
      state.sessionActivity = sessionActivityFromSnapshot(
        event.session_activity,
      );
      const shell = event.app;
      if (Array.isArray(shell?.activities)) {
        activityRevision += 1;
        state.backgroundActivity = shell.activities;
      }
      if (isPlainObject(shell?.application_update)) {
        applicationUpdateRevision += 1;
        state.applicationUpdate = shell.application_update;
      }
      const refreshOwners = [
        loadDataStoreStatus,
        loadModelFavorites,
        () => onReloadExtensionPages({ replacePending: true }),
        () => onCheckWebuiBuild(shell?.webui_build_id),
        () => onComputersChanged({ replacePending: true }),
        refreshPermissionProfiles,
      ];
      if (!Array.isArray(shell?.activities))
        refreshOwners.push(loadBackgroundActivity);
      if (!isPlainObject(shell?.application_update))
        refreshOwners.push(loadApplicationUpdate);
      // The server registers this client before the fresh replay cursor.
      if (event.replay_status === CONNECTION_REPLAY_STATUS_FRESH)
        state.clientsRefreshToken += 1;
      if (
        event.replay_status === CONNECTION_REPLAY_STATUS_GAP ||
        event.replay_status === CONNECTION_REPLAY_STATUS_EPOCH_CHANGED
      ) {
        state.commandStatuses = {};
        state.modelsRefreshToken += 1;
        state.setupRefreshToken += 1;
        state.statisticsRefreshToken += 1;
        state.memoriesRefreshToken += 1;
        state.projectsRefreshToken += 1;
        state.sessionsRefreshToken += 1;
        state.clientsRefreshToken += 1;
        state.devicesRefreshToken += 1;
        state.channelsRefreshToken += 1;
        state.credentialsRefreshToken += 1;
        state.agentSecretsRefreshToken += 1;
        state.cronRefreshToken += 1;
        state.calendarRefreshToken += 1;
        state.commandsRefreshToken += 1;
        state.debugTracesRefreshToken += 1;
        state.terminalsRefreshToken += 1;
        state.skillsRefreshToken += 1;
        state.archiveRefreshToken += 1;
        state.newToolsRefreshToken += 1;
        onPortalsChanged(null);
        refreshOwners.push(onLoadProjects);
        refreshRosterOnHello = true;
      }
      refreshOwners.push(
        refreshRosterOnHello ? onReloadAgents : onRecoverInitialAgents,
      );
      refreshRosterOnHello = false;
      // Recovery owners are independent. Optional projections cannot hold up
      // resource invalidation or another owner's refresh, even on failure.
      await Promise.all(
        refreshOwners.map((refresh) => Promise.resolve().then(refresh)),
      );
      return;
    }
    if (isRunServerEvent(event.type)) {
      onSpeechEvent(event);
      if (event.payload?.schedule_id || event.payload?.history === 'replaced')
        onScheduleSessionChange(event.payload);
      // Retain start times and completions even for a Run that started and
      // ended offline. Only the hello can say which of these Runs is active.
      runEvents.append(
        snapshotCovers(event, state.connectionSnapshot?.active_runs)
          ? { ...event, snapshotReplay: true }
          : event,
      );
      return;
    }
    if (event.type === 'permissions_approvals') {
      const snapshot = approvalSnapshot(event.payload);
      if (snapshot && snapshot.revision > state.permissionApprovals.revision) {
        state.permissionApprovals = snapshot;
        onExtensionChange({
          owner: null,
          resource: 'permissions_approvals',
          ids: [],
          revision: snapshot.revision,
        });
      }
      return;
    }
    if (event.type === 'command_status_changed') {
      const commandId = event.payload?.command_id;
      const status = event.payload?.status;
      const sessionId = event.payload?.session_id;
      if (
        typeof commandId === 'string' &&
        commandId &&
        typeof status === 'string' &&
        status &&
        typeof sessionId === 'string' &&
        sessionId
      ) {
        state.commandStatuses = mergeBoundedEntries(
          state.commandStatuses,
          {
            [commandId]: {
              status,
              stillRunning: event.payload.still_running === true,
              ...(Array.isArray(event.payload.processes)
                ? {
                    processes: event.payload.processes,
                    processesObservedAt: event.payload.processes_observed_at,
                  }
                : {}),
              sessionId,
            },
          },
          MAX_COMMAND_STATUSES,
        ).entries;
      }
      return;
    }
    if (event.type === 'session_activity_changed') {
      if (snapshotCovers(event, state.connectionSnapshot?.session_activity)) {
        return;
      }
      state.sessionActivity = applySessionActivityChange(
        state.sessionActivity,
        event.payload,
      );
      onScheduleSessionChange(event.payload, true);
      return;
    }
    if (event.type === 'recall_index_status') {
      state.recallIndexStatus = event.payload ?? null;
      return;
    }
    if (event.type === 'activity_status') {
      if (snapshotCovers(event, state.connectionSnapshot?.app?.activities))
        return;
      activityRevision += 1;
      const activities = event.payload?.activities;
      state.backgroundActivity = Array.isArray(activities) ? activities : [];
      return;
    }
    if (event.type !== 'resource_changed') {
      return;
    }

    const kind = event.payload?.kind;
    onPublicResourceChange(kind);
    noteInvalidation(kind);
    if (
      kind === 'providers' &&
      !snapshotCovers(event, state.connectionSnapshot?.provider_usage)
    )
      clearProviderUsage();
    if (kind === 'settings') void refreshPermissionProfiles();
    if (kind === 'computers') {
      state.terminalsRefreshToken += 1;
      await onComputersChanged();
    }
    if (kind === 'extensions') {
      // An owner-scoped change names data that Extension shows; an unscoped
      // one follows a reload, whose page descriptors may differ.
      const scope = event.payload?.scope;
      if (typeof scope?.owner === 'string' && scope.owner) {
        onExtensionChange(scope);
      } else {
        await onReloadExtensionPages();
      }
    }
    if (kind === RESOURCE_KIND_DATA_STORE) {
      await loadDataStoreStatus();
    }
    if (kind === RESOURCE_KIND_APPLICATION) {
      await loadApplicationUpdate();
    }
    if (kind === RESOURCE_KIND_MODEL_FAVORITES) {
      await loadModelFavorites();
    }
    if (kind === RESOURCE_KIND_NEW_TOOLS) {
      state.newToolsRefreshToken += 1;
    }
    if (kind === 'agents') {
      const scope = event.payload?.scope ?? {};
      if (
        typeof scope.old_agent_id === 'string' &&
        scope.old_agent_id &&
        typeof scope.new_agent_id === 'string' &&
        scope.new_agent_id
      ) {
        if (
          !snapshotCovers(event, state.connectionSnapshot?.session_activity)
        ) {
          state.sessionActivity = renameSessionActivityAgent(
            state.sessionActivity,
            scope.old_agent_id,
            scope.new_agent_id,
          );
        }
        const activeRuns = state.connectionSnapshot?.active_runs;
        onAgentIdChanged(
          scope.old_agent_id,
          scope.new_agent_id,
          snapshotCovers(event, activeRuns) ? activeRuns : undefined,
        );
      }
    }
    const tokenKeys = tokenKeysForKind(kind);
    if (tokenKeys.includes(RESOURCE_TOKEN_SETUP)) {
      state.setupRefreshToken += 1;
    }
    if (tokenKeys.includes(RESOURCE_TOKEN_STATISTICS)) {
      state.statisticsRefreshToken += 1;
    }
    if (tokenKeys.includes(RESOURCE_TOKEN_MODELS)) {
      invalidateCatalogReads();
      state.modelsRefreshToken += 1;
    }
    if (tokenKeys.includes(RESOURCE_TOKEN_MEMORIES)) {
      state.memoriesRefreshToken += 1;
    }
    if (tokenKeys.includes(RESOURCE_TOKEN_PROJECTS)) {
      state.projectsRefreshToken += 1;
      await onLoadProjects();
    }
    if (tokenKeys.includes(RESOURCE_TOKEN_SESSIONS)) {
      onScheduleSessionChange(event.payload?.scope);
      sessionInvalidationSequence += 1;
      state.sessionInvalidations = appendSessionInvalidation(
        state.sessionInvalidations,
        sessionInvalidationSequence,
        event.payload?.scope,
      );
      const deletion = sessionDeletionFromScope(event.payload?.scope);
      if (deletion) {
        state.sessionDeletion = deletion;
      }
    }
    if (kind === 'portals') {
      onPortalsChanged(event.payload?.scope ?? null);
    }
    if (kind === 'queue') {
      const scope = event.payload?.scope ?? {};
      state.queueInvalidation = {
        agentId: typeof scope.agent_id === 'string' ? scope.agent_id : '',
        projectId:
          typeof scope.project_id === 'string' ? scope.project_id : null,
        sessionId: typeof scope.session_id === 'string' ? scope.session_id : '',
      };
    }
    if (tokenKeys.includes(RESOURCE_TOKEN_CLIENTS)) {
      state.clientsRefreshToken += 1;
    }
    if (tokenKeys.includes(RESOURCE_TOKEN_DEVICES)) {
      state.devicesRefreshToken += 1;
    }
    if (tokenKeys.includes(RESOURCE_TOKEN_CHANNELS)) {
      state.channelsRefreshToken += 1;
    }
    if (tokenKeys.includes(RESOURCE_TOKEN_CREDENTIALS)) {
      state.credentialsRefreshToken += 1;
    }
    if (tokenKeys.includes(RESOURCE_TOKEN_AGENT_SECRETS)) {
      state.agentSecretsRefreshToken += 1;
    }
    if (tokenKeys.includes(RESOURCE_TOKEN_CRON)) {
      state.cronRefreshToken += 1;
    }
    if (tokenKeys.includes(RESOURCE_TOKEN_CALENDAR)) {
      state.calendarRefreshToken += 1;
    }
    if (tokenKeys.includes(RESOURCE_TOKEN_COMMANDS)) {
      state.commandsRefreshToken += 1;
    }
    if (tokenKeys.includes(RESOURCE_TOKEN_DEBUG_TRACES)) {
      state.debugTracesRefreshToken += 1;
    }
    if (tokenKeys.includes(RESOURCE_TOKEN_TERMINALS)) {
      state.terminalsRefreshToken += 1;
    }
    if (tokenKeys.includes(RESOURCE_TOKEN_SKILLS)) {
      state.skillsRefreshToken += 1;
    }
    if (tokenKeys.includes(RESOURCE_TOKEN_ARCHIVE)) {
      onScheduleSessionChange();
      state.archiveRefreshToken += 1;
    }
    if (tokenKeys.includes(RESOURCE_TOKEN_AGENTS)) {
      await onReloadAgents();
    }
  }

  function connectServerEvents() {
    connect(state.connectionState, {
      onEvent: handleServerEvent,
      onStatusChange: handleConnectionStatusChange,
    });
  }

  function destroy() {
    destroyed = true;
    disconnect(state.connectionState);
    clearConnectionTimers();
  }

  return {
    acknowledgeDataStoreRecovery,
    connectServerEvents,
    destroy,
    handleConnectionStatusChange,
    handleServerEvent,
    // The Run event feed every Chat owner reads (`runEventFeed.svelte.js`).
    runEvents,
    // Both the full App and the Desktop's Quick Chat are SessionView hosts.
    // Read through the reactive state at the host's projection boundary.
    sessionViewEvents() {
      return {
        runEvents,
        providerObservations: state.providerObservations,
        commandStatuses: state.commandStatuses,
        sessionActivity: state.sessionActivity,
        terminalsRefreshToken: state.terminalsRefreshToken,
        agentSecretsRefreshToken: state.agentSecretsRefreshToken,
        channelsRefreshToken: state.channelsRefreshToken,
        connectionSnapshot: state.connectionSnapshot,
        sessionsRefreshToken: state.sessionsRefreshToken,
        sessionInvalidations: state.sessionInvalidations,
        commandsRefreshToken: state.commandsRefreshToken,
        queueInvalidation: state.queueInvalidation,
      };
    },
  };
}
