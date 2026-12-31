import { getAttachmentUrl, readTextPreview } from '../../lib/api/media.js';
import {
  isTerminalRunEvent,
  isRunServerEvent,
  TERMINAL_RUN_EVENTS,
} from '../../lib/api/events.js';
import { accessLossFromClose } from '../../lib/api/accessLoss.js';

export function rpcBackedApiMock(rpcMock, overrides = {}) {
  const call = (method, params) =>
    params === undefined ? rpcMock(method) : rpcMock(method, params);
  const profileCall = (method, params, { expected_incarnation } = {}) =>
    call(
      method,
      expected_incarnation === undefined
        ? params
        : { ...params, expected_incarnation },
    );
  const providerParams = (providerId, connectionId, account) => ({
    provider_id: providerId,
    connection_id: connectionId,
    ...(account === undefined ? {} : { account }),
  });

  return {
    getAttachmentUrl,
    readTextPreview,
    TERMINAL_RUN_EVENTS,
    isTerminalRunEvent,
    isRunServerEvent,
    openFilePreview: (source) => call('file.preview_open', { source }),
    getFilePreviewRevision: (token) => call('file.preview_revision', { token }),
    rpc: (...args) => rpcMock(...args),
    resolvePermissionApproval: (id, decision, { remember } = {}) =>
      call('permissions.resolve', {
        id,
        decision,
        ...(remember === undefined ? {} : { remember }),
      }),
    extensionOperation: (name, operation, args = {}) =>
      call('extensions.operation', { name, operation, arguments: args }),
    getSettings: () => call('settings.get'),
    listSettingsTimezones: () => call('settings.timezones'),
    createAppChat: (profile, sessionId) =>
      call('session.create_app_chat', { profile, session_id: sessionId }),
    createSideChat: (agentId, sessionId, sourceGenerationId, launchId) =>
      call('session.create_side_chat', {
        agent_id: agentId,
        session_id: sessionId,
        source_generation_id: sourceGenerationId,
        launch_id: launchId,
      }),
    getSetup: () => call('setup.get'),
    updateSetup: (step) => call('setup.update', { step }),
    finishSetup: () => call('setup.finish'),
    getManagedService: (id = 'searxng') => call('managed_service.get', { id }),
    applyManagedService: (action, options = {}) =>
      call('managed_service.apply', { id: 'searxng', action, ...options }),
    listExtensionPages: () => call('extensions.pages'),
    listExtensionContributions: () => call('extensions.contributions'),
    readExtensionContributionSources: (requests) =>
      call('extensions.contribution_sources', { requests }),
    invokeExtensionContribution: (descriptor, operation, params = {}) =>
      call('extensions.contribution_operation', {
        extension: descriptor.extension,
        id: descriptor.local_id,
        epoch: descriptor.epoch,
        operation,
        params,
      }),
    reportClientMetrics: (report) => call('performance.client_report', report),
    updateSettings: (params) => call('settings.update', params),
    getRecallIndexStatus: () => call('recall.status'),
    getDataStoreStatus: () => call('data_store.status'),
    getApplicationChangelog: () => call('application.changelog'),
    getApplicationUpdateStatus: () => call('application.update_status'),
    acknowledgeDataStoreIncident: (incidentId) =>
      call('data_store.incident_acknowledge', { incident_id: incidentId }),
    listBackgroundActivity: () => call('activity.list'),
    listComputers: () => call('computers.list'),
    checkSshDirectory: (directory) =>
      call('computers.check_ssh_directory', { ssh_directory: directory }),
    setSessionExecution: (agentId, sessionId, execution) =>
      call('session.set_execution', {
        agent_id: agentId,
        session_id: sessionId,
        execution,
      }),
    dismissBackgroundActivity: (id) => call('activity.dismiss', { id }),
    cancelLocalSetup: (target) =>
      call('task_model.local_setup_cancel', { target }),
    rebuildRecallIndex: () => call('recall.rebuild_index'),
    setServiceKey: (params) => call('settings.set_service_key', params),
    // Named credentials: an available Secret Store without saved names.
    listCredentials: () =>
      Promise.resolve({ state: 'available', reason: null, credentials: [] }),
    setCredential: (name, value) => call('secrets.set', { name, value }),
    unsetCredential: (name) => call('secrets.unset', { name }),
    listAgents: () => call('agent.list'),
    reorderAgents: (agentIds, expectedRevision) =>
      call('agent.reorder', {
        agent_ids: agentIds,
        expected_revision: expectedRevision,
      }),
    getAgent: (id, options) => profileCall('agent.get', { id }, options),
    suggestAgentDescription: (id, options) =>
      profileCall('agent.suggest_description', { id }, options),
    getAgentSoul: (id, options) =>
      profileCall('agent.soul.get', { id }, options),
    setAgentSoul: (id, content, revision, options) =>
      profileCall('agent.soul.set', { id, content, revision }, options),
    createAgent: (params) => call('agent.create', params),
    updateAgent: (params) => call('agent.update', params),
    applyAgentAccessDefaults: ({ agentIds, toolAccess, allowedSkills }) =>
      call('agent.apply_access_defaults', {
        agent_ids: agentIds,
        ...(toolAccess === undefined ? {} : { tool_access: toolAccess }),
        ...(allowedSkills === undefined
          ? {}
          : { allowed_skills: allowedSkills }),
      }),
    renameAgent: (id, newId) => call('agent.rename', { id, new_id: newId }),
    deleteAgent: (id, { permanent = false } = {}, options) =>
      profileCall(
        'agent.delete',
        { id, ...(permanent ? { permanent } : {}) },
        options,
      ),
    listAgentMemories: (agentId) => call('memory.list', { agent_id: agentId }),
    listProjectMemories: (projectId) =>
      call('memory.list', { project_id: projectId }),
    addProjectMemory: (projectId, content) =>
      call('memory.add', { project_id: projectId, scope: 'project', content }),
    replaceProjectMemory: (projectId, entryId, content, options) =>
      call('memory.replace', {
        project_id: projectId,
        scope: 'project',
        entry_id: entryId,
        content,
        ...options,
      }),
    removeProjectMemory: (projectId, entryId, options) =>
      call('memory.remove', {
        project_id: projectId,
        scope: 'project',
        entry_id: entryId,
        ...options,
      }),
    listProjectMemoryHistory: (projectId) =>
      call('memory.history', { project_id: projectId }),
    revertProjectMemory: (projectId, revision) =>
      call('memory.revert', { project_id: projectId, revisions: [revision] }),
    addAgentMemory: (agentId, scope, content) =>
      call('memory.add', { agent_id: agentId, scope, content }),
    replaceAgentMemory: (agentId, scope, entryId, content, options) =>
      call('memory.replace', {
        agent_id: agentId,
        scope,
        entry_id: entryId,
        content,
        ...options,
      }),
    removeAgentMemory: (agentId, scope, entryId, options) =>
      call('memory.remove', {
        agent_id: agentId,
        scope,
        entry_id: entryId,
        ...options,
      }),
    listModelFavorites: () => call('model.favorites'),
    setModelFavorite: (model, favorite) =>
      call('model.set_favorite', { model, favorite }),
    listModels: (params = {}) =>
      Object.keys(params).length === 0
        ? call('model.list')
        : call('model.list', params),
    invalidateCatalogReads: () => {},
    refreshModelDatabase: (params = {}) =>
      Object.keys(params).length === 0
        ? call('model.refresh_db')
        : call('model.refresh_db', params),
    listConnections: () => call('connection.list'),
    getProviderConnectionStatus: (providerId, connectionId, options) =>
      call('provider.connection_status', {
        ...providerParams(providerId, connectionId, options?.account),
        ...(options?.recheckRejected ? { recheck_rejected: true } : {}),
      }),
    setConnectionEnabled: (params) => call('connection.set_enabled', params),
    listTools: () => call('tool.list'),
    createSkill: (params) => call('skill.create', params),
    installSkill: (params) => call('skill.install', params),
    updateSkill: (params) => call('skill.update', params),
    deleteSkill: (scope, name, binding) =>
      call('skill.delete', { scope, name, ...binding }),
    skillInventory: () => call('skill.inventory', { include_usage: false }),
    skillUsage: ({ includeOverview } = {}) =>
      call('skill.usage', includeOverview ? { include_overview: true } : {}),
    skillActivity: () => call('skill.activity', {}),
    undoLearningSkills: (agentId, runId, expected) =>
      call('learning.undo_skills', {
        agent_id: agentId,
        run_id: runId,
        expected,
      }),
    inspectSkill: (id, binding) => call('skill.inspect', { id, ...binding }),
    setSkillDisabled: (id, disabled, binding) =>
      call('skill.set_disabled', { id, disabled, ...binding }),
    setSkillPinned: (scope, name, pinned, binding) =>
      profileCall('skill.set_pinned', { scope, name, pinned }, binding),
    skillHistory: (scope, name, limit) =>
      call('skill.history', { scope, name, limit }),
    revertSkillRevisions: (scope, revisions, binding) =>
      profileCall('skill.revert', { scope, revisions }, binding),
    librarianStatus: (agentId) =>
      call('librarian.status', { agent_id: agentId }),
    librarianOverview: () => call('librarian.overview', {}),
    runLibrarian: (agentId) => call('librarian.run', { agent_id: agentId }),
    undoLibrarianPass: (agentId, { passId, startedAt }) =>
      call('librarian.undo', {
        agent_id: agentId,
        ...(passId ? { pass_id: passId } : { started_at: startedAt }),
      }),
    restoreSkill: (scope, archiveId) =>
      call('skill.restore', { scope, archive_id: archiveId }),
    purgeSkill: (scope, archiveId) =>
      call('skill.purge', { scope, archive_id: archiveId }),
    shareSkill: (agentId, name, shared, receivers = [], options) =>
      call('skill.share', {
        agent_id: agentId,
        name,
        shared,
        receivers,
        ...options,
      }),
    listChatCommands: (params = {}) => call('chat.commands', params),
    loadChatHistory: (params) => call('chat.history', params),
    loadChatTimeline: (params) => call('chat.timeline', params),
    loadChatToolCall: (params) => call('chat.tool_call', params),
    loadReflectionRuns: (params) => call('chat.reflections', params),
    deleteSession: (agentId, sessionId, { permanent = false } = {}) =>
      call('session.delete', {
        agent_id: agentId,
        session_id: sessionId,
        ...(permanent ? { permanent } : {}),
      }),
    setSessionPinned: (agentId, sessionId, pinned) =>
      call('session.set_pinned', {
        agent_id: agentId,
        session_id: sessionId,
        pinned,
      }),
    renameSession: (agentId, sessionId, title) =>
      call('session.rename', {
        agent_id: agentId,
        session_id: sessionId,
        title,
      }),
    setSessionCompactionPolicy: (agentId, sessionId, policy) =>
      call('session.set_compaction_policy', {
        agent_id: agentId,
        session_id: sessionId,
        policy,
      }),
    listSessionActivity: (agentIds) =>
      call('session.activity_list', { agent_ids: agentIds }),
    listSessions: (agentIds, query = {}) =>
      call('session.list', {
        ...(Array.isArray(agentIds)
          ? { agent_ids: agentIds }
          : { agent_id: agentIds }),
        ...(query.limit ? { limit: query.limit } : {}),
        ...(query.splitPinned ? { split_pinned: true } : {}),
      }),
    listSessionProjectGroups: (query = {}) =>
      call('session.project_groups', {
        ...(query.limit ? { limit: query.limit } : {}),
        ...(query.splitPinned ? { split_pinned: true } : {}),
      }),
    listProjectSessions: (projectId, query = {}) =>
      call('session.list', {
        working_project_id: projectId,
        ...(query.limit ? { limit: query.limit } : {}),
        ...(query.cursor ? { cursor: query.cursor } : {}),
        ...(query.splitPinned ? { split_pinned: true } : {}),
      }),
    getSession: (agentId, sessionId) =>
      call('session.get', { agent_id: agentId, session_id: sessionId }),
    getSessionChangeStats: (
      agentId,
      sessionId,
      { includeSubAgents, includeFiles, cursor } = {},
    ) =>
      call('session.change_stats', {
        agent_id: agentId,
        session_id: sessionId,
        ...(includeSubAgents ? { include_subagents: true } : {}),
        ...(includeFiles === false ? { include_files: false } : {}),
        ...(cursor != null ? { cursor } : {}),
      }),
    getSubAgentTree: (agentId, sessionId) =>
      call('subagent.tree', { agent_id: agentId, session_id: sessionId }),
    inspectSubAgentWork: (params) => call('subagent.inspect', params),
    stopSubAgent: (params) => call('subagent.stop', params),
    getStatisticsSessionUsage: (agentId, sessionId) =>
      call('statistics.session_usage', {
        agent_id: agentId,
        session_id: sessionId,
      }),
    getCalendarWindow: (params) => call('calendar.window', params),
    createCalendarEvent: (params) => call('calendar.create', params),
    updateCalendarEvent: (params) => call('calendar.update', params),
    deleteCalendarEvent: (id) => call('calendar.delete', { id }),
    startChatRun: (params) => call('chat.stream', params),
    retryChatRun: (params) => call('chat.retry', params),
    controlRun: ({ agentId, sessionId, runId, action, toolCallId } = {}) =>
      call('chat.control_run', {
        agent_id: agentId,
        session_id: sessionId,
        run_id: runId,
        action,
        ...(toolCallId ? { tool_call_id: toolCallId } : {}),
      }),
    cancelToolCall: ({ agentId, runId, toolCallId } = {}) =>
      call('chat.cancel_tool_call', {
        agent_id: agentId,
        run_id: runId,
        tool_call_id: toolCallId,
      }),
    stopAll: (agentId, sessionId) =>
      call('chat.stop_all', { agent_id: agentId, session_id: sessionId }),
    getSessionWork: (agentId, sessionId) =>
      call('chat.work', { agent_id: agentId, session_id: sessionId }),
    stopCommand: (sessionId, commandId) =>
      call('chat.stop_command', {
        session_id: sessionId,
        command_id: commandId,
      }),
    loadCommandOutput: (sessionId, commandId) =>
      call('chat.command_output', {
        session_id: sessionId,
        command_id: commandId,
      }),
    listFiles: (
      agentId,
      { sessionId = '', workingProjectId, directory } = {},
    ) =>
      call('files.list', {
        agent_id: agentId,
        ...(sessionId
          ? { session_id: sessionId }
          : workingProjectId !== undefined
            ? { working_project_id: workingProjectId }
            : {}),
        ...(typeof directory === 'string' ? { directory } : {}),
      }),
    createServerFile: (params) => call('filesystem.create_file', params),
    listServerDirectory: ({ path = null, root, include_files } = {}) =>
      call('filesystem.list', {
        path,
        ...(root === undefined ? {} : { root }),
        ...(include_files ? { include_files: true } : {}),
      }),
    setSessionAgentOverrides: (
      agentId,
      sessionId,
      agentOverrides,
      options = {},
    ) =>
      call('session.set_agent_overrides', {
        agent_id: agentId,
        session_id: sessionId,
        agent_overrides: agentOverrides,
        ...(options.remember ? { remember: true } : {}),
        ...(options.expectedGenerationId
          ? { expected_generation_id: options.expectedGenerationId }
          : {}),
      }),
    setSessionFastMode: (agentId, sessionId, enabled) =>
      call('session.set_fast_mode', {
        agent_id: agentId,
        session_id: sessionId,
        enabled,
      }),
    listPrompts: (params = {}) => call('prompt.list', params),
    updatePromptBlock: (params) => call('prompt.update', params),
    resetPromptBlock: (params) => call('prompt.reset', params),
    createPromptBlock: (params) => call('prompt.create_block', params),
    removePromptBlock: (params) => call('prompt.remove_block', params),
    resetPromptLayout: (params = {}) => call('prompt.reset_layout', params),
    setPromptLayout: (params) => call('prompt.set_layout', params),
    previewPrompt: (params) => call('prompt.preview', params),
    setProviderKey: (params) => call('provider.set_key', params),
    unsetProviderKey: (params) => call('provider.unset_key', params),
    saveCustomProvider: (params) => call('provider.custom_save', params),
    deleteCustomProvider: (params) => call('provider.custom_delete', params),
    connectProvider: (providerId, connectionId, account) =>
      call(
        'provider.connect',
        providerParams(providerId, connectionId, account),
      ),
    disconnectProvider: (providerId, connectionId, account) =>
      call(
        'provider.disconnect',
        providerParams(providerId, connectionId, account),
      ),
    getProviderUsage: () => call('provider.usage'),
    getProviderUsageHistory: (params = {}) =>
      call('provider.usage_history', params),
    clearProviderUsageHistory: () => call('provider.usage_history.clear', {}),
    listProviderRoutingOptions: (params) =>
      call('provider.routing_options', params),
    listChannels: () => call('channel.list'),
    startTelegramSetup: (params = {}) => call('channel.telegram.setup', params),
    getPendingTelegramSetup: (params) =>
      call('channel.telegram.pending', params),
    getTelegramSetup: (params) => call('channel.telegram.status', params),
    advanceTelegramSetup: (params) => call('channel.telegram.step', params),
    getTelegramDirectory: (params) =>
      call('channel.telegram.directory', params),
    revokeTelegramChat: (params) => call('channel.telegram.revoke', params),
    getChannelAccess: (id) => call('channel.access.get', { id }),
    setChannelMemberTools: (id, accessScopeId, policy) =>
      call('channel.member_tools.set', {
        id,
        ...(accessScopeId === null ? {} : { access_scope_id: accessScopeId }),
        policy,
      }),
    setChannelIdentity: (id, userId) =>
      call('channel.identity.set', { id, user_id: userId }),
    grantChannelAdmin: (id, accessScopeId, userId) =>
      call('channel.admin.grant', {
        id,
        access_scope_id: accessScopeId,
        user_id: userId,
      }),
    revokeChannelAdmin: (id, accessScopeId, userId) =>
      call('channel.admin.revoke', {
        id,
        access_scope_id: accessScopeId,
        user_id: userId,
      }),
    createChannel: (params) => call('channel.create', params),
    updateChannel: (params) => call('channel.update', params),
    enableChannel: (id) => call('channel.enable', { id }),
    disableChannel: (id) => call('channel.disable', { id }),
    deleteChannel: (id) => call('channel.delete', { id }),
    listExtensions: () => call('extensions.list'),
    listExtensionRequests: () => call('extensions.requests'),
    reloadExtensions: () => call('extensions.reload'),
    setExtensionSecret: (params) => call('extensions.set_secret', params),
    getStatisticsReport: (params) => call('statistics.report', params),
    getStatisticsPeriod: () => call('statistics.period', {}),
    startStatisticsPeriod: () => call('statistics.period.start', {}),
    clearStatisticsPeriod: () => call('statistics.period.clear', {}),
    getStatisticsRunActivity: (params) =>
      call('statistics.run_activity', params),
    listProjects: () => call('project.list'),
    listCronJobs: () => call('automation.list'),
    loadCronActivity: () => call('automation.activity'),
    listRecentCronRuns: ({
      before = null,
      limit = 20,
      failedOnly = false,
    } = {}) =>
      call('automation.recent_runs', {
        limit,
        ...(before === null ? {} : { before }),
        ...(failedOnly ? { failed_only: true } : {}),
      }),
    loadCronOverview: () => call('automation.overview'),
    listCronRuns: (id, { before = null, limit = 5 } = {}) =>
      call('automation.runs', {
        id,
        limit,
        ...(before === null ? {} : { before }),
      }),
    markCronRead: (id, activity) =>
      call('automation.mark_read', {
        id,
        ...(activity.read_through ? { through: activity.read_through } : {}),
        ...(activity.alert_at ? { alert_at: activity.alert_at } : {}),
      }),
    setSessionNotificationPolicy: (agentId, sessionId, policy) =>
      call('session.notification_policy', {
        agent_id: agentId,
        session_id: sessionId,
        policy,
      }),
    getCronWebhookSecret: (id) => call('automation.secret', { id }),
    rotateCronWebhookSecret: (id) => call('automation.rotate_secret', { id }),
    showProject: (projectId) => call('project.show', { project_id: projectId }),
    detectProject: (cwd) => call('project.detect', { cwd }),
    addProject: (params) => call('project.add', params),
    setProject: (projectId, changes) =>
      call('project.set', { project_id: projectId, ...changes }),
    reorderProjects: (projectIds, expectedRevision) =>
      call('project.reorder', {
        project_ids: projectIds,
        expected_revision: expectedRevision,
      }),
    removeProject: (
      projectId,
      { copyRootedAgentIdentityFiles = false, permanent = false } = {},
    ) =>
      call('project.rm', {
        project_id: projectId,
        copy_rooted_agent_identity_files: copyRootedAgentIdentityFiles,
        ...(permanent ? { permanent } : {}),
      }),
    setOverride: (projectId, agentId, field, value) =>
      call('project.set_override', {
        project_id: projectId,
        agent_id: agentId,
        field,
        value,
      }),
    clearOverride: (projectId, agentId, field) =>
      call('project.clear_override', {
        project_id: projectId,
        agent_id: agentId,
        field,
      }),
    listPermissionProfiles: () => call('permissions.profiles', {}),
    validatePermissionRules: (
      permissionRules,
      { agentId = '', newAgent = false } = {},
    ) =>
      call('permissions.validate', {
        permission_rules: permissionRules ?? null,
        ...(agentId
          ? { agent_id: agentId }
          : newAgent
            ? { new_agent: true }
            : {}),
      }),
    debugStatus: () => call('debug.status'),
    debugTraceList: () => call('debug.trace_list'),
    debugTraceGet: (traceId) => call('debug.trace_get', { trace_id: traceId }),
    debugTraceClear: () => call('debug.trace_clear'),
    listArchiveEntries: (params = {}) => call('archive.list', params),
    showArchiveEntry: (entryId) => call('archive.show', { entry_id: entryId }),
    restoreArchiveEntry: (entryId, { targetId = '' } = {}) =>
      call('archive.restore', {
        entry_id: entryId,
        ...(targetId ? { target_id: targetId } : {}),
      }),
    previewArchivePurge: (params = {}) => call('archive.purge_preview', params),
    purgeArchiveEntries: (params = {}) => call('archive.purge', params),
    // Access: a local server, where nobody signs in, without paired Devices.
    accessLossFromClose,
    getAuthStatus: () =>
      Promise.resolve({
        mode: 'local',
        mode_label: 'This computer only',
        authenticated: true,
        principal: 'open',
        device: null,
      }),
    listDevices: () => Promise.resolve({ devices: [] }),
    ...overrides,
  };
}
