// Public Timeline presentation surface; internal files own message, Tool,
// child-Run and activity projections without changing consumer imports.
export { conversationTimelineRows } from './chatTimelinePresentation/conversation.js';
export {
  toolRowFromEvent,
  toolStatusLabel,
  toolStatusDetails,
  toolRowPresentation,
  toolCategory,
} from './chatTimelinePresentation/toolRows.js';
export {
  subAgentAction,
  subAgentLastToolName,
  subAgentToolStatusLabel,
  isSubAgentSpawnTool,
  isSubAgentSendTool,
  isSubAgentTargetTool,
  subAgentAgentId,
  subAgentEffectiveRunId,
  resolveSubAgentCancelPlan,
  subAgentDescription,
  subAgentPreview,
  subAgentMessages,
  subAgentMessageTarget,
  subAgentTask,
  subAgentStatusDetails,
  subAgentSessionStatusDetails,
  subAgentDotStatus,
  subAgentNavigationTarget,
  subAgentNeedsStatusVerification,
  subAgentResultData,
} from './chatTimelinePresentation/subagents.js';
export {
  visibleRunChildren,
  isRunChildWorking,
  latestRunActivity,
  reasoningDurationLabel,
  latestLiveClockStart,
  isRowCancellable,
  backgroundTasks,
  backgroundTaskTimeLabel,
  activitySections,
} from './chatTimelinePresentation/activity.js';
export {
  runSpanGroups,
  createRunSpanLookup,
  runFooterParts,
  runFooterDetails,
  runFooterNotice,
} from './chatTimelinePresentation/runFooter.js';
export {
  backgroundCommandRowState,
  backgroundCommandToolStatusLabel,
  backgroundCommandStatusDetails,
  laterCommandState,
  runningSubAgentCommands,
} from './chatTimelinePresentation/backgroundCommands.js';
export {
  groupRunChildren,
  workingGroupDetails,
  workingGroupSummary,
  workingSpanStarts,
} from './chatTimelinePresentation/working.js';
export {
  isReflectionRunKind,
  reflectionTaskRows,
  reflectionElapsedLabel,
  reflectionHasChanges,
  reflectionOutcomeLabel,
  reflectionChangeItems,
  reflectionUndoErrorText,
} from './chatTimelinePresentation/reflections.js';
export {
  runChangeStats,
  runsChangeStats,
  sessionChangeStats,
  changeStatsLabel,
  changeStatsParts,
  changedFilesCard,
} from './chatTimelinePresentation/changeStats.js';
export {
  isUserItem,
  isAssistantItem,
  shouldRenderMessage,
  labelForMessage,
  labelForEvent,
  textFromMessage,
  errorMessagePresentation,
  userContentBlocks,
  hasUserContentBlocks,
  isTextContentBlock,
  isMediaContentBlock,
  isImageMediaContentBlock,
  isAudioMediaContentBlock,
  audioTranscription,
  isFileContentBlock,
  isFileMentionContentBlock,
  fileMentionStatusLabel,
  fileMentionDetails,
  attachmentUrlForBlock,
  attachmentFilename,
  imageReferenceLabel,
  attachmentPreviewLabel,
  hasReadableReasoning,
  messageFromEvent,
  toolCallFromEvent,
  textFromEvent,
  toolNameForEvent,
  toolResultValueForEvent,
  isTextToSpeechResult,
  speechArtifactFromResult,
  isTextToSpeechTool,
  speechArtifactFromTool,
  timestampForItem,
  createTimelineDates,
  groupTransientCards,
  takeoverSeparatorLabel,
  goalEventLabel,
  compactionSeparatorLabel,
  compactionSeparatorDetails,
  compactionSummaryText,
  metaForEvent,
  isToolEvent,
  isTerminalEvent,
} from './chatTimelinePresentation/messages.js';
export {
  isShowWidgetTool,
  showWidgetFromTool,
  widgetStateEntries,
  widgetStateJson,
  widgetStatePreview,
} from './chatTimelinePresentation/widgets.js';
export {
  PORTAL_STATUS_CLOSED,
  PORTAL_STATUS_LOADING,
  PORTAL_STATUS_RUNNING,
  PORTAL_STATUS_UNKNOWN,
  PORTAL_STATUS_WAITING,
  isLoopbackHostname,
  isPortalTool,
  portalFromTool,
  portalStatus,
  portalUrl,
  portalsReachable,
} from './chatTimelinePresentation/portals.js';
export {
  toolStatus,
  isToolPreparing,
  toolArguments,
  toolNameForRunTool,
} from './chatTimelinePresentation/toolFacts.js';
export {
  formatTime,
  formatDate,
  dateKeyForTimestamp,
} from './chatTimelinePresentation/time.js';
export { toolDetailPresentation } from '$lib/chatToolDetails.js';

export { currentPlan } from './chatTimelinePresentation/plan.js';
