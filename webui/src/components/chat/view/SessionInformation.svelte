<script module>
  const loadSessionAdvancedSettings = () =>
    import('../../sessions/SessionAdvancedSettings.svelte');
</script>

<script>
  import ChatActivityPanel from '../ChatActivityPanel.svelte';
  import { reflectionTaskRows } from '$lib/chatTimelinePresentation.js';
  import { applySessionCompletionActivity } from '$lib/chatState/sessionState.js';
  import LazyContent from '../../ui/LazyContent.svelte';
  let {
    panels,
    active,
    interactive,
    componentId,
    chatState,
    activity,
    actions,
    target,
    navigation,
    chatController,
    subAgentOtherArea,
  } = $props();
  const sessionInfo = $derived(panels.sessionInfo);
  const session = $derived(target.activeSessionState);
</script>

<ChatActivityPanel
  bind:open={() => panels.infoOpen, panels.setInfoPanelOpen}
  keyboardActive={active && interactive}
  onRunningCountChange={(count) => (panels.runningCount = count)}
  id={`${componentId}-info`}
  toggleId={`${componentId}-info-toggle`}
  timelineItems={activity.toolRuns}
  sessionWork={session?.workProjection}
  subAgentStatuses={chatState.subAgentStatuses}
  subAgentWork={chatState.subAgentWork}
  onSubAgentWorkWanted={actions.handleSubAgentWorkWanted}
  subAgentCommands={activity.subAgentCommands}
  backgroundCommandStatuses={session?.backgroundCommandStatuses}
  commandStatuses={activity.commandStatuses}
  reflectionTasks={reflectionTaskRows(session)}
  sessionStats={sessionInfo.stats}
  onRetrySessionStats={sessionInfo.retryStats}
  session={sessionInfo.summary}
  usage={sessionInfo.usage}
  subAgentTree={sessionInfo.subAgents}
  onSessionStatsWanted={sessionInfo.setWanted}
  parentSession={navigation.sessionParentLink}
  onNavigateToSubAgent={navigation.handleNavigateToSubAgentLink}
  otherArea={subAgentOtherArea}
  onNavigateToParentSession={navigation.navigateToParentSession}
  onOpenReflection={navigation.handleOpenReflection}
  onLoadReflectionChanges={(row) =>
    chatController.loadReflectionChanges(session, row.runId)}
  onUndoReflection={(row) => chatController.undoReflection(session, row.runId)}
  onCancelSubAgent={actions.handleCancelSubAgent}
  onStopSubAgentWork={actions.handleStopSubAgentWork}
  onStopBackgroundCommand={actions.handleStopBackgroundCommand}
  onLoadCommandOutput={actions.loadCommandOutput}
  onLoadToolCall={(call) => chatController.loadToolCall(session, call)}
>
  {#snippet advancedSettings()}
    {#if session?.sessionId}
      {#key session.key}
        {@const settingsSession = session}
        <LazyContent load={loadSessionAdvancedSettings}>
          {#snippet children(Component)}
            <Component
              agentId={settingsSession.agentId}
              sessionId={settingsSession.sessionId}
              session={sessionInfo.row}
              policy={settingsSession.notificationPolicy ?? 'all'}
              onChanged={panels.onSessionEdited}
              onCompactionPolicyChange={chatController.applySessionCompactionPolicy}
              onCommit={(summary) =>
                applySessionCompletionActivity(settingsSession, summary)}
            />
          {/snippet}
        </LazyContent>
      {/key}
    {/if}
  {/snippet}
</ChatActivityPanel>
