<script>
  import { getContext } from 'svelte';
  import Banner from '../ui/Banner.svelte';
  import AudioPlayer from '../ui/AudioPlayer.svelte';
  import Button from '../ui/Button.svelte';
  import CopyButton from '../ui/CopyButton.svelte';
  import { isContextMenuKey } from '../ui/contextMenu.js';
  import { qualifyAgentAddress } from '$lib/agentAddress.js';
  import { revealApprovalCard } from '$lib/permissionApprovals.js';
  import { t } from '$lib/i18n.js';
  import { formatAbsoluteTime, formatMoment } from '$lib/timeText.js';
  import { INTENTIONAL_HOVER_SHOW_DELAY_MS, tooltip } from '$lib/tooltip.js';
  import ChangeStats from './ChangeStats.svelte';
  import CopyableValueCard from './CopyableValueCard.svelte';
  import ChatReasoning from './ChatReasoning.svelte';
  import CollapseRail from './CollapseRail.svelte';
  import { toolRowMedia, workingGroupMedia } from '$lib/chatToolDetails.js';
  import ToolMedia from './ToolMedia.svelte';
  import ToolDetails from './ToolDetails.svelte';
  import ToolPrimaryLine from './ToolPrimaryLine.svelte';
  import ToolRowStatus from './ToolRowStatus.svelte';
  import ToolCategoryIcon from './ToolCategoryIcon.svelte';
  import ToolSecretsUsed from './ToolSecretsUsed.svelte';
  import {
    backgroundCommandRowState,
    backgroundCommandStatusDetails,
    backgroundCommandToolStatusLabel,
    changeStatsLabel,
    formatTime,
    groupRunChildren,
    isRowCancellable,
    isRunChildWorking,
    latestRunActivity,
    isSubAgentSendTool,
    isSubAgentSpawnTool,
    isTextToSpeechTool,
    isToolPreparing,
    reasoningDurationLabel,
    runsChangeStats,
    runFooterDetails,
    runFooterNotice,
    runFooterParts,
    showWidgetFromTool,
    portalFromTool,
    speechArtifactFromTool,
    subAgentAgentId,
    subAgentDescription,
    subAgentDotStatus,
    subAgentLastToolName,
    subAgentNavigationTarget,
    subAgentPreview,
    subAgentStatusDetails,
    subAgentTask,
    subAgentToolStatusLabel,
    timestampForItem,
    toolRowPresentation,
    toolCategory,
    toolArguments,
    toolNameForRunTool,
    toolStatus,
    toolStatusDetails,
    toolStatusLabel,
    visibleRunChildren,
    goalEventLabel,
    workingGroupDetails,
    workingGroupSummary,
  } from '$lib/chatTimelinePresentation.js';

  import ChatTimelineEntry from './ChatTimelineEntry.svelte';
  import MessageContributionSurface from './MessageContributionSurface.svelte';
  import ChatCompactionSeparator from './ChatCompactionSeparator.svelte';
  import ChatSubAgentMessage from './ChatSubAgentMessage.svelte';
  import ChatWidget from './ChatWidget.svelte';
  import ChatWidgetState from './ChatWidgetState.svelte';
  import ChatPortal from './ChatPortal.svelte';
  import MarkdownContent from './MarkdownContent.svelte';
  import { searchHighlight } from './searchHighlight.svelte.js';
  import { timelineViewState } from './timelineViewState.svelte.js';

  let {
    item,
    agentName = '',
    uiContext = {},
    chatWorkingMode = 'normal',
    summarizeSingleSteps = false,
    subAgentStatuses = {},
    isReasoningOpen = () => false,
    onReasoningOpenChange = () => {},
    onNavigateToSubAgent = () => {},
    // Called with (event, target) for a right click or the context menu key
    // on a Sub-Agent link; null keeps the native menu.
    onSubAgentContextMenu = null,
    onCancelToolCall = null,
    onStopBackgroundCommand = null,
    onBackgroundToolCall = () => {},
    // Reads the complete arguments and result of a Tool row, which the row
    // only previews: ({ runId, toolId }) => { arguments, result }.
    loadToolCall = null,
    backgroundToolCallIds = [],
    onCancelSubAgent = () => {},
    messageEditingDisabledReason = '',
    onEditMessage = async () => false,
    // Background command status by command id, durable from the Session and
    // live from the server. A view that follows no commands passes neither
    // and keeps their Tool rows plain; otherwise a command missing from both
    // has ended.
    backgroundCommandStatuses = null,
    commandStatuses = null,
    // This is the Session's latest Run and the Session waits for work that
    // will wake it: a completed Run's footer says `Waiting` and keeps ticking.
    sessionWaiting = false,
    retryButton = null,
    // This is the Session's latest Run and the Session is working or
    // waiting: when its work span began (Session activity), else null.
    sessionWorkStartedAt = null,
    // The Runs of this Run's work span whose footer it shows, ending with
    // it (`runSpanGroups`); [] shows none, null shows this Run alone.
    footerRuns = null,
    // The Runs whose header this Run shows, starting with it: the span's
    // Runs that directly follow it. [] shows none, because a Run of its span
    // directly above already does; null shows this Run's own.
    headerRuns = null,
    firstRunWithOlderHistory = null,
    nowMs = Date.now(),
  } = $props();

  const approvals = getContext('permissionApprovals');
  // A frozen /btw Run keeps the source's Run id, not its pending requests.
  const pendingApprovals = $derived(
    item.inherited ? [] : (approvals?.requests ?? []),
  );
  const waitingForApproval = $derived(
    pendingApprovals.some((request) => request.run_id === item.runId),
  );

  function usageLimitWindow(window) {
    switch (window) {
      case 'five_hour':
        return t('chat.usageLimit.window.five_hour');
      case 'seven_day':
        return t('chat.usageLimit.window.seven_day');
      case 'seven_day_opus':
        return t('chat.usageLimit.window.seven_day_opus');
      case 'seven_day_sonnet':
        return t('chat.usageLimit.window.seven_day_sonnet');
      case 'overage':
        return t('chat.usageLimit.window.overage');
      default:
        return t('chat.usageLimit.window.default');
    }
  }

  // Refresh an open tooltip as the Run advances. A closed tooltip only
  // captures its inputs and leaves the detail rows unbuilt.
  function footerTooltip(run, options) {
    return () => runFooterDetails(run, Date.now(), options);
  }

  // The approval requests a Tool row of this Run waits on.
  function approvalsForTool(child) {
    if (!child?.toolCallId) return [];
    return pendingApprovals.filter(
      (request) =>
        request.run_id === item.runId &&
        request.tool_call_id === child.toolCallId,
    );
  }

  // The requests waiting in the Session a Sub-Agent row started.
  function approvalsInSubAgent(child) {
    const target = subAgentNavigationTarget(child);
    if (!target) return [];
    return pendingApprovals.filter(
      (request) =>
        request.session_id === target.sessionId &&
        qualifyAgentAddress(request.agent_id, request.project_id) ===
          target.agentId,
    );
  }

  // Disclosure and pending-action state lives in the timeline's view state,
  // so it survives this Run being unmounted and mounted again.
  const viewState = timelineViewState();
  let revealedWorkingGroups = $state({});

  function setWorkingGroupOpen(id, open) {
    if (open) revealedWorkingGroups[id] = true;
    viewState.setOpen(id, open);
  }

  let runDisplayGroups = $derived(
    groupRunChildren(
      visibleRunChildren(item),
      chatWorkingMode,
      summarizeSingleSteps,
    ),
  );

  // The running Run's latest activity, also when this item is one viewport
  // part of a long Run.
  let latestActivityId = $derived(latestRunActivity(item)?.id ?? null);

  // The header's copy action takes the answers of every Run it heads.
  const answerItems = $derived(
    headerRuns?.length > 1
      ? headerRuns.flatMap((run) => visibleRunChildren(run))
      : (item.runItems ?? visibleRunChildren(item)),
  );
  const hasAnswer = $derived(
    answerItems.some(
      (child) =>
        child.type === 'assistant_output' &&
        typeof child.content === 'string' &&
        /\S/.test(child.content),
    ),
  );
  function outputCopyText(child) {
    return typeof child.content === 'string'
      ? (child.copy_content ?? child.content)
      : '';
  }
  function answerCopyText() {
    return answerItems
      .filter((child) => child.type === 'assistant_output')
      .map((child) => outputCopyText(child).trim())
      .filter(Boolean)
      .join('\n\n');
  }

  async function handleSubAgentNavigate(event, tool) {
    event.preventDefault();
    event.stopPropagation();

    const target = subAgentNavigationTarget(tool);
    if (target) {
      await onNavigateToSubAgent(target);
    }
  }

  function handleSubAgentContextMenu(event, tool) {
    if (!onSubAgentContextMenu || event.defaultPrevented) return;
    if (event.type === 'keydown' && !isContextMenuKey(event)) return;
    const target = subAgentNavigationTarget(tool);
    if (target) onSubAgentContextMenu(event, target);
  }

  function actionKey(kind, id) {
    return `action:${item?.runId ?? ''}:${kind}:${id ?? ''}`;
  }

  async function handleBackgroundToolCall(event, tool) {
    event.preventDefault();
    event.stopPropagation();
    const key = actionKey('background', tool.toolCallId);
    if (viewState.isPending(key)) return;
    await viewState.runPending(key, () =>
      onBackgroundToolCall({
        runId: item.runId,
        toolCallId: tool.toolCallId,
      }),
    );
  }

  // Loads the whole call of a Tool row that previews it, or null.
  function rawCallLoader(tool, needed = tool?.rawTruncated) {
    if (!needed || !loadToolCall || !item?.runId) return null;
    return () => loadToolCall({ runId: item.runId, toolId: tool.id });
  }

  async function handleCancelToolCall(event, tool) {
    // The cancel button lives inside <details><summary> — keep the disclosure
    // closed/toggled state untouched so the rest of the row keeps its layout.
    event.preventDefault();
    event.stopPropagation();

    const runId = item?.runId ?? '';
    const toolCallId = tool?.toolCallId ?? '';
    if (!runId || !toolCallId) {
      return;
    }
    await viewState.runPending(actionKey('tool', toolCallId), () =>
      onCancelToolCall?.({ runId, toolCallId }),
    );
  }

  async function handleStopBackgroundCommand(event, commandId) {
    event.preventDefault();
    event.stopPropagation();
    await viewState.runPending(actionKey('command', commandId), () =>
      onStopBackgroundCommand({ commandId }),
    );
  }

  async function handleCancelSubAgent(event, tool) {
    event.preventDefault();
    event.stopPropagation();

    await viewState.runPending(
      actionKey('subagent', tool?.toolCallId ?? tool?.id),
      () => onCancelSubAgent({ tool }),
    );
  }

  function toolDisclosureKey(tool) {
    return `tool:${tool.id}`;
  }

  function workingGroupIsActive(group) {
    return (
      latestActivityId !== null &&
      latestActivityId === group.children.at(-1)?.id
    );
  }

  function workingGroupTooltip(node, getSummary) {
    // Let a thumbnail's image card own hover and focus within its link.
    return tooltip(node, () =>
      node.querySelector('.tool-media-preview--image:is(:hover, :focus)')
        ? ''
        : workingGroupDetails(getSummary()),
    );
  }

  // The name a Tool row shows, also listed by the Working line.
  function runToolName(tool) {
    if (isSubAgentSpawnTool(tool)) return t('chat.subagent.label');
    if (isSubAgentSendTool(tool)) return t('chat.subagent.sendLabel');
    return toolNameForRunTool(tool);
  }

  // An inherited call shows the recorded Tool result, never the state of
  // work that the call started in another Session.
  function commandState(tool) {
    if (item.inherited) return null;
    return backgroundCommandRowState(
      tool,
      backgroundCommandStatuses,
      commandStatuses,
    );
  }

  // The dot state a Tool row shows, also summarized by the Working line.
  function toolRowStatus(tool) {
    if (!item.inherited && isSubAgentSpawnTool(tool)) {
      return subAgentDotStatus(tool, subAgentStatuses);
    }
    return commandState(tool)?.dotStatus ?? toolStatus(tool);
  }

  function thoughtsLabel(count) {
    return count === 1
      ? t('chat.working.thoughtOne')
      : t('chat.working.thoughtCount', { count });
  }

  function toolCallCountLabel(count) {
    return count === 1
      ? t('chat.working.toolCallOne')
      : t('chat.working.toolCallCount', { count });
  }

  function codeCallsLabel(calls) {
    const count = toolCallCountLabel(calls.length);
    const failed = calls.filter(
      (call) => toolRowStatus(call) === 'failed',
    ).length;
    return failed
      ? `${count} · ${t('chat.working.failedCount', { count: failed })}`
      : count;
  }

  function summarizeWorkingGroup(group) {
    const active = workingGroupIsActive(group);
    const ticking =
      active || (item.status === 'running' && group.timing.pendingTool);
    return workingGroupSummary(group, {
      active,
      nowMs: ticking ? nowMs : null,
      rowStatus: toolRowStatus,
      toolName: runToolName,
    });
  }
</script>

{#snippet toolFacts(facts)}
  {#each facts as fact, index (`${fact.kind}:${index}`)}
    <span
      class="te-fact"
      class:te-fact--added={fact.variant === 'added'}
      class:te-fact--removed={fact.variant === 'removed'}>{fact.text}</span
    >
  {/each}
{/snippet}

<article class="msg assistant assistant-run">
  {#if item.segment_first !== false && headerRuns?.length !== 0}
    <div class="msg-header">
      <span class="msg-author"
        >{agentName || t('chat.role.assistant').toUpperCase()}</span
      >
      {#if formatTime(timestampForItem(item))}
        <button
          type="button"
          class="msg-timestamp"
          use:tooltip={() => formatMoment(timestampForItem(item))}
          >{formatTime(timestampForItem(item))}</button
        >
      {/if}
      {#if hasAnswer}
        <CopyButton
          text={answerCopyText}
          class="chat-copy-action message-copy"
          label={t('chat.copyAnswer')}
          copiedLabel={t('chat.answerCopied')}
        />
      {/if}
    </div>
  {/if}
  <div class="msg-content assistant-run-content">
    {#snippet runChild(row)}
      {@const child = row.child}
      {#if child.type === 'tool_call' && child.parentToolCallId && !child.proxied}
        <div
          class="programmatic-tool"
          role="group"
          aria-label={t('chat.toolCalledFromCode')}
          data-parent-tool-call-id={child.parentToolCallId}
        >
          {@render runChildContent(child, row.calls)}
        </div>
      {:else}
        {@render runChildContent(child, row.calls)}
      {/if}
      {#if child.type === 'tool_call'}
        {@render approvalCards(child)}
        {@render toolOutput(child)}
        <!-- Approval requests and user-facing output stay outside the program. -->
        {#if pendingApprovals.length}
          {#each row.calls as call (call.id)}
            {@render approvalCards(call)}
          {/each}
        {/if}
        {#each row.outputs as call (call.id)}
          {@render toolOutput(call)}
        {/each}
      {/if}
    {/snippet}
    {#snippet toolOutput(child)}
      {#if isTextToSpeechTool(child)}
        {@const speechArtifact = speechArtifactFromTool(child)}
        {@const playback = ['running', 'success'].includes(child.status)
          ? child.speechPlayback
          : ''}
        {#if speechArtifact || playback}
          <!-- App owns speech across navigation. The autoplay claim is a
               fallback for this renderer without an App speech context. -->
          <AudioPlayer
            class="speech-audio-player"
            speechKey={`${item.runId ?? item.id}:${child.toolCallId ?? child.id}`}
            src={speechArtifact?.url ?? ''}
            {playback}
            cancelled={item.status === 'cancelled'}
            autoplay={!viewState.readOnly &&
              speechArtifact?.autoplay !== false &&
              item.source === 'live' &&
              item.status !== 'cancelled' &&
              viewState.claimAutoplay(
                `${item.runId ?? item.id}:${child.toolCallId ?? child.id}`,
              )}
          />
        {/if}
      {/if}
      {@const shownWidget = showWidgetFromTool(child)}
      {#if shownWidget}
        <ChatWidget widget={shownWidget} />
      {/if}
      {@const shownPortal = portalFromTool(child)}
      {#if shownPortal}
        <ChatPortal portal={shownPortal} />
      {/if}
    {/snippet}
    {#snippet approvalCards(child)}
      <!-- A Tool row says it waits for approval, a Sub-Agent row that its
           Session does; the request is answered in the composer tray only. -->
      {#if pendingApprovals.length && !viewState.readOnly}
        {@const subAgent = isSubAgentSpawnTool(child)}
        {@const waiting = subAgent
          ? approvalsInSubAgent(child)
          : approvalsForTool(child)}
        {#if waiting.length}
          <button
            type="button"
            class="run-approval-wait"
            onclick={() => revealApprovalCard(waiting[0].id)}
          >
            <span
              >{subAgent
                ? t('approvals.subAgentWaiting', {
                    agent: subAgentAgentId(child),
                  })
                : t('approvals.waiting')}</span
            >
            <span class="run-approval-wait__action"
              >{t('approvals.answerBelow')}</span
            >
          </button>
        {/if}
      {/if}
    {/snippet}
    {#snippet runChildContent(child, calls = [])}
      {#if child.type === 'history_gap'}
        <!-- The timeline's scroll controller loads the omitted steps once
             this marker comes near the visible area. -->
        <div
          class="run-history-gap"
          aria-hidden="true"
          data-history-gap={child.run_id}
          data-history-gap-before={child.before}
        ></div>
      {:else if child.type === 'reasoning'}
        {@const working = isRunChildWorking(item, child)}
        <ChatReasoning
          source={child.content ?? ''}
          sections={child.reasoningSummary}
          {working}
          open={isReasoningOpen(child.id)}
          durationLabel={reasoningDurationLabel(child, nowMs)}
          onOpenChange={(open) => onReasoningOpenChange(child.id, open)}
        />
      {:else if child.type === 'tool_call'}
        {#if !item.inherited && isSubAgentSpawnTool(child)}
          {@const dotStatus = subAgentDotStatus(child, subAgentStatuses)}
          {@const subAgentTimeLabel = subAgentToolStatusLabel(
            child,
            dotStatus,
            subAgentStatuses,
            nowMs,
          )}
          {@const lastToolName =
            dotStatus === 'running'
              ? subAgentLastToolName(child, subAgentStatuses)
              : ''}
          {@const statusDetails = () =>
            subAgentStatusDetails(
              child,
              dotStatus,
              subAgentStatuses,
              Date.now(),
            )}
          {@const task = subAgentTask(child)}
          {@const description = subAgentDescription(child)}
          <details
            class="tool-event run-tool-event subagent-tool-event"
            open={viewState.isOpen(toolDisclosureKey(child))}
            ontoggle={(event) =>
              viewState.setOpen(
                toolDisclosureKey(child),
                event.currentTarget.open,
              )}
          >
            <summary class="tool-event-line subagent-line">
              <ToolCategoryIcon category="agent" />
              <span class="te-fn">
                {t('chat.subagent.label')}
              </span>
              <span class="subagent-agent">
                {subAgentAgentId(child)}
              </span>
              {#if description}
                <span
                  class="te-arg subagent-preview"
                  use:tooltip={{ text: description, whenTruncated: true }}
                >
                  {description}
                </span>
              {:else if !lastToolName && subAgentPreview(child)}
                <!-- A call from before titles were required: the preview
                     must receive focus so the complete task and its Copy
                     action reach keyboard users. -->
                <!-- svelte-ignore a11y_no_noninteractive_tabindex -->
                <span
                  class="te-arg subagent-preview"
                  tabindex={task ? 0 : undefined}
                >
                  {subAgentPreview(child)}<CopyableValueCard
                    value={task}
                    copyLabel={t('chat.subagent.copyTask')}
                    copiedLabel={t('chat.subagent.taskCopied')}
                    whenTruncated={subAgentPreview(child) === task}
                    showDelayMs={INTENTIONAL_HOVER_SHOW_DELAY_MS}
                  />
                </span>
              {/if}
              {#if lastToolName}
                <span
                  class="te-arg subagent-activity"
                  use:tooltip={statusDetails}
                >
                  {lastToolName}
                </span>
              {/if}
              {#if subAgentNavigationTarget(child)}
                <Button
                  variant="tertiary"
                  icon
                  class="tool-row-action subagent-session-action subagent-link"
                  tooltip={t('chat.subagent.openSession')}
                  ariaLabel={t('chat.subagent.openSession')}
                  onClick={(event) => handleSubAgentNavigate(event, child)}
                  oncontextmenu={(event) =>
                    handleSubAgentContextMenu(event, child)}
                  onkeydown={(event) => handleSubAgentContextMenu(event, child)}
                >
                  <svg
                    viewBox="0 0 16 16"
                    width="14"
                    height="14"
                    aria-hidden="true"
                  >
                    <path d="M2.5 3.5h7v6h-4l-2.5 2v-2h-.5z" />
                    <path d="M9 6h4.5v4.5M13.5 6 8 11.5" />
                  </svg>
                </Button>
              {/if}
              <ToolRowStatus
                status={dotStatus}
                label={subAgentTimeLabel}
                details={statusDetails}
              />
              {#if !viewState.readOnly && isRowCancellable( { kind: 'sub_agent', dotStatus } )}
                <Button
                  variant="danger"
                  icon
                  class="tool-row-action row-cancel"
                  data-cancel="subagent"
                  loading={viewState.isPending(
                    actionKey('subagent', child?.toolCallId ?? child?.id),
                  )}
                  tooltip={t('chat.cancelSubAgentAria')}
                  ariaLabel={t('chat.cancelSubAgentAria')}
                  onClick={(event) => handleCancelSubAgent(event, child)}
                >
                  <svg
                    viewBox="0 0 16 16"
                    width="13"
                    height="13"
                    aria-hidden="true"
                  >
                    <path d="m4 4 8 8M12 4l-8 8" />
                  </svg>
                </Button>
              {/if}
              <ToolMedia items={toolRowMedia(child)} />
            </summary>
            <ToolDetails
              tool={child}
              open={viewState.isOpen(toolDisclosureKey(child))}
              toolName={toolNameForRunTool(child)}
              args={toolArguments(child)}
              result={child.result}
              resultFailed={toolStatus(child) === 'failed'}
              live={toolStatus(child) === 'running'}
              viewKey={toolDisclosureKey(child)}
              loadRaw={rawCallLoader(child)}
            />
          </details>
        {:else if !item.inherited && isSubAgentSendTool(child)}
          {@const sendStatus = toolStatus(child)}
          {@const sendTimeLabel = toolStatusLabel(child, nowMs)}
          {@const sendStatusDetails = () =>
            toolStatusDetails(child, Date.now())}
          {@const message = subAgentTask(child)}
          {@const sendTarget = subAgentNavigationTarget(child)}
          <details
            class="tool-event run-tool-event subagent-tool-event"
            open={viewState.isOpen(toolDisclosureKey(child))}
            ontoggle={(event) =>
              viewState.setOpen(
                toolDisclosureKey(child),
                event.currentTarget.open,
              )}
          >
            <summary class="tool-event-line subagent-line">
              <ToolCategoryIcon category="agent" />
              <span class="te-fn">
                {t('chat.subagent.sendLabel')}
              </span>
              {#if sendTarget}
                <span class="subagent-agent">
                  {sendTarget.agentId}
                </span>
              {/if}
              {#if subAgentPreview(child)}
                <!-- The preview must receive focus so the complete message
                     and its Copy action reach keyboard users. -->
                <!-- svelte-ignore a11y_no_noninteractive_tabindex -->
                <span
                  class="te-arg subagent-preview"
                  tabindex={message ? 0 : undefined}
                >
                  {subAgentPreview(child)}<CopyableValueCard
                    value={message}
                    copyLabel={t('chat.subagent.copyMessage')}
                    copiedLabel={t('chat.subagent.messageCopied')}
                    whenTruncated={subAgentPreview(child) === message}
                    showDelayMs={INTENTIONAL_HOVER_SHOW_DELAY_MS}
                  />
                </span>
              {/if}
              {#if sendTarget}
                <Button
                  variant="tertiary"
                  icon
                  class="tool-row-action subagent-session-action subagent-link"
                  tooltip={t('chat.subagent.openSession')}
                  ariaLabel={t('chat.subagent.openSession')}
                  onClick={(event) => handleSubAgentNavigate(event, child)}
                  oncontextmenu={(event) =>
                    handleSubAgentContextMenu(event, child)}
                  onkeydown={(event) => handleSubAgentContextMenu(event, child)}
                >
                  <svg
                    viewBox="0 0 16 16"
                    width="14"
                    height="14"
                    aria-hidden="true"
                  >
                    <path d="M2.5 3.5h7v6h-4l-2.5 2v-2h-.5z" />
                    <path d="M9 6h4.5v4.5M13.5 6 8 11.5" />
                  </svg>
                </Button>
              {/if}
              <ToolRowStatus
                status={sendStatus}
                label={sendTimeLabel}
                details={sendStatusDetails}
              />
              <ToolMedia items={toolRowMedia(child)} />
            </summary>
            <ToolDetails
              tool={child}
              open={viewState.isOpen(toolDisclosureKey(child))}
              toolName={toolNameForRunTool(child)}
              args={toolArguments(child)}
              result={child.result}
              resultFailed={sendStatus === 'failed'}
              live={sendStatus === 'running'}
              viewKey={toolDisclosureKey(child)}
              loadRaw={rawCallLoader(child)}
            />
          </details>
        {:else}
          {@const isToolCancellable =
            !item.inherited &&
            isRowCancellable({
              kind: 'tool_call',
              toolName: toolNameForRunTool(child),
              toolStatus: toolStatus(child),
              streaming: Boolean(child.streaming),
            })}
          {@const preparing = isToolPreparing(child)}
          {@const rowPresentation = toolRowPresentation(child)}
          {@const callsLabel = calls.length ? codeCallsLabel(calls) : ''}
          {@const commandRowState = commandState(child)}
          {@const rowDotStatus =
            commandRowState?.outcomeDotStatus ?? toolStatus(child)}
          {@const rowTimeLabel = commandRowState
            ? backgroundCommandToolStatusLabel(child, commandRowState, nowMs)
            : toolStatusLabel(child, nowMs)}
          {@const rowStatusDetails = () =>
            commandRowState
              ? backgroundCommandStatusDetails(
                  child,
                  commandRowState,
                  Date.now(),
                )
              : toolStatusDetails(child, Date.now())}
          <details
            class="tool-event run-tool-event"
            open={viewState.isOpen(toolDisclosureKey(child))}
            ontoggle={(event) =>
              viewState.setOpen(
                toolDisclosureKey(child),
                event.currentTarget.open,
              )}
          >
            <summary class="tool-event-line">
              <ToolCategoryIcon
                category={toolCategory(toolNameForRunTool(child))}
              />
              <span class="te-fn">{toolNameForRunTool(child)}</span>
              {#if rowPresentation.primary.length > 0}
                <ToolPrimaryLine
                  primary={rowPresentation.primary}
                  loadRaw={rawCallLoader(
                    child,
                    rowPresentation.primary.some(
                      (part) => part.reveal?.needsRaw,
                    ),
                  )}
                />
              {/if}
              {@render toolFacts(rowPresentation.facts)}
              {#if callsLabel}
                <span class="te-fact te-code-calls">{callsLabel}</span>
              {/if}
              <ToolSecretsUsed uses={rowPresentation.secretsUsed} />
              <ToolRowStatus
                status={rowDotStatus}
                label={rowTimeLabel}
                details={rowStatusDetails}
                running={commandRowState
                  ? commandRowState.dotStatus === 'running'
                  : rowDotStatus === 'running' && !preparing}
              />
              {#if !viewState.readOnly && commandRowState?.dotStatus === 'running' && onStopBackgroundCommand}
                <Button
                  variant="danger"
                  icon
                  class="tool-row-action row-cancel"
                  data-cancel="command"
                  loading={viewState.isPending(
                    actionKey('command', commandRowState.commandId),
                  )}
                  tooltip={t('chat.stopBackgroundCommandAria')}
                  ariaLabel={t('chat.stopBackgroundCommandAria')}
                  onClick={(event) =>
                    handleStopBackgroundCommand(
                      event,
                      commandRowState.commandId,
                    )}
                >
                  <svg
                    viewBox="0 0 16 16"
                    width="13"
                    height="13"
                    aria-hidden="true"
                  >
                    <path d="m4 4 8 8M12 4l-8 8" />
                  </svg>
                </Button>
              {:else if isToolCancellable && (!viewState.readOnly || onCancelToolCall)}
                {#if !viewState.readOnly && backgroundToolCallIds.includes(child.toolCallId)}
                  <Button
                    variant="tertiary"
                    icon
                    class="tool-row-action"
                    loading={viewState.isPending(
                      actionKey('background', child.toolCallId),
                    )}
                    tooltip={t('chat.moveToBackground')}
                    ariaLabel={t('chat.moveToBackground')}
                    onClick={(event) => handleBackgroundToolCall(event, child)}
                  >
                    <svg
                      viewBox="0 0 16 16"
                      width="13"
                      height="13"
                      aria-hidden="true"
                    >
                      <path d="M2 6V2h8M6 6h8v8H6zM3 3l6 6M5 9h4V5" />
                    </svg>
                  </Button>
                {/if}
                <Button
                  variant="danger"
                  icon
                  class="tool-row-action row-cancel"
                  data-cancel="tool"
                  loading={viewState.isPending(
                    actionKey('tool', child?.toolCallId),
                  )}
                  tooltip={t('chat.cancelToolCallAria')}
                  ariaLabel={t('chat.cancelToolCallAria')}
                  onClick={(event) => handleCancelToolCall(event, child)}
                >
                  <svg
                    viewBox="0 0 16 16"
                    width="13"
                    height="13"
                    aria-hidden="true"
                  >
                    <path d="m4 4 8 8M12 4l-8 8" />
                  </svg>
                </Button>
              {/if}
              <ToolMedia
                items={calls.length
                  ? workingGroupMedia([child, ...calls])
                  : toolRowMedia(child)}
              />
            </summary>
            <ToolDetails
              tool={child}
              open={viewState.isOpen(toolDisclosureKey(child))}
              toolName={toolNameForRunTool(child)}
              args={toolArguments(child)}
              result={child.result}
              resultFailed={rowDotStatus === 'failed'}
              live={toolStatus(child) === 'running'}
              viewKey={toolDisclosureKey(child)}
              loadRaw={rawCallLoader(child)}
              {callsLabel}
            >
              {#snippet nestedCalls()}
                {#each calls as call (call.id)}
                  {@render runChildContent(call)}
                {/each}
              {/snippet}
            </ToolDetails>
          </details>
        {/if}
      {:else if child.type === 'user_message'}
        <ChatTimelineEntry
          item={{ type: 'message', message: child.message }}
          uiContext={{ ...uiContext, run_id: item.runId ?? '' }}
          {messageEditingDisabledReason}
          {onEditMessage}
        />
      {:else if child.type === 'assistant_output'}
        {@const working = isRunChildWorking(item, child)}
        {@const text = outputCopyText(child)}
        {@const message = {
          id: child.messageId ?? child.id,
          role: 'assistant',
          run_id: item.runId,
          timestamp: child.timestamp,
        }}
        {#snippet messageContent()}
          <div
            data-search-message={message.id}
            use:searchHighlight={() =>
              viewState.searchFor(child.messages?.[0] ?? message)}
          >
            <MarkdownContent
              contentId={child.id}
              source={child.content ?? ''}
              streaming={working}
              caret={working}
              fileLinks={child.file_links}
              class={`msg-markdown${working ? ' streaming-text' : ''}`}
            />
          </div>
        {/snippet}
        <MessageContributionSurface
          {message}
          {text}
          {uiContext}
          builtins={[
            {
              id: 'core:chat.message.content',
              title: t('chat.title'),
              order: 10,
              render: messageContent,
            },
          ]}
        />
        <MessageContributionSurface
          surface="chat.message.actions"
          {message}
          {text}
          {uiContext}
        />
      {:else if child.type === 'model_fallback'}
        <Banner variant="info" class="run-inline-banner">
          {child.from_model && child.retry_at
            ? t('chat.modelFallbackUntil', {
                from: child.from_model,
                to: child.to_model,
                time: formatAbsoluteTime(child.retry_at),
              })
            : child.from_model
              ? t('chat.modelFallbackFrom', {
                  from: child.from_model,
                  to: child.to_model,
                })
              : t('chat.modelFallbackActivated', {
                  model: child.to_model,
                })}
        </Banner>
      {:else if child.type === 'usage_limit_warning'}
        <Banner variant="warn" role="status" class="run-inline-banner">
          {t('chat.usageLimit.warning', {
            window: usageLimitWindow(child.window),
          })}
          {#if child.resets_at}
            {t('chat.usageLimit.resets', {
              time: formatAbsoluteTime(child.resets_at),
            })}
          {/if}
        </Banner>
      {:else if child.type === 'compaction_separator'}
        <ChatCompactionSeparator item={child} inRun />
      {:else if child.type === 'goal_event'}
        <div class="date-sep goal-sep run-goal-sep">
          {goalEventLabel(child)}
        </div>
      {:else if child.type === 'subagent_message'}
        <ChatSubAgentMessage
          item={child}
          {onNavigateToSubAgent}
          {onSubAgentContextMenu}
        />
      {:else if child.type === 'widget_state'}
        <ChatWidgetState item={child} />
      {/if}
    {/snippet}
    {#each runDisplayGroups as group (group.id)}
      {#if group.type === 'working'}
        {@const summary = summarizeWorkingGroup(group)}
        {@const groupOpen = viewState.isOpen(group.id)}
        <details
          class="working-block"
          open={groupOpen}
          ontoggle={(event) =>
            setWorkingGroupOpen(group.id, event.currentTarget.open)}
        >
          <summary
            class="working-block__summary tool-event-line"
            use:workingGroupTooltip={() => summary}
          >
            <!-- A quiet heading over the rows it folds: a spinner and
                 "Working…", or "Thinking…" while the Agent thinks, while it is
                 still at it here, else a Tool icon; then how many calls
                 (thoughts only in a group without calls), the Sub-Agents it
                 started, failed and still running calls, and the time, bare
                 like the Run footer's. Thinking and the Tools used are counted
                 in the tooltip; row states stay on the rows themselves. -->
            {#if summary.active}
              <svg
                class="working-block__icon working-block__icon--active"
                viewBox="1.4 1.4 13.2 13.2"
                aria-hidden="true"
              >
                <path d="M8 2.5a5.5 5.5 0 1 0 5.5 5.5" />
              </svg>
              <span class="working-block__label">
                {waitingForApproval
                  ? t('approvals.waitingStatus')
                  : summary.thinking
                    ? t('chat.working.thinking')
                    : t('chat.working.active')}
              </span>
            {:else}
              <svg
                class="working-block__icon"
                viewBox="1.9 1.6 12.8 12.8"
                aria-hidden="true"
              >
                <path
                  d="M10.5 2.5a3 3 0 0 0-2.8 4.1l-4.9 4.9a1.2 1.2 0 0 0 1.7 1.7l4.9-4.9a3 3 0 0 0 4.1-2.8l-1.8 1.8-1.7-.4-.4-1.7z"
                />
              </svg>
            {/if}
            <span class="working-block__facts">
              <span class="working-block__fact working-block__count">
                {#if summary.toolCount > 0}
                  {toolCallCountLabel(summary.toolCount)}
                {:else}
                  {thoughtsLabel(summary.thoughtCount)}
                {/if}
              </span>
              {#if summary.subAgentCount > 0}
                <span class="working-block__fact working-block__subagents">
                  {summary.subAgentCount === 1
                    ? t('chat.working.subAgentOne')
                    : t('chat.working.subAgentCount', {
                        count: summary.subAgentCount,
                      })}
                </span>
              {/if}
              {#if summary.failedCount > 0}
                <span class="working-block__fact working-block__note">
                  {t('chat.working.failedCount', {
                    count: summary.failedCount,
                  })}
                </span>
              {/if}
              {#if summary.runningCount > 0}
                <span class="working-block__fact working-block__note">
                  {t('chat.working.runningCount', {
                    count: summary.runningCount,
                  })}
                </span>
              {/if}
              {#if summary.durationLabel}
                <span class="working-block__fact working-block__time">
                  {summary.durationLabel}
                </span>
              {/if}
            </span>
            <svg
              class="working-block__chevron"
              viewBox="0 0 16 16"
              width="10"
              height="10"
              style:transform={groupOpen ? 'rotate(180deg)' : 'none'}
              aria-hidden="true"
            >
              <path d="M4 6l4 4 4-4" />
            </svg>
            <ToolMedia items={workingGroupMedia(group.children)} />
          </summary>
          <div class="working-block__body collapse-host">
            <CollapseRail />
            {#each group.rows as row (row.id)}
              {#if groupOpen || revealedWorkingGroups[group.id]}
                {@render runChild(row)}
              {/if}
            {/each}
          </div>
        </details>
        {#if !groupOpen}
          <!-- A folded row still shows the approval it waits on. -->
          {#each group.children as child (child.id)}
            {@render approvalCards(child)}
          {/each}
        {/if}
      {:else}
        {@render runChild(group)}
      {/if}
    {/each}
    {#if item.segment_tail !== false}
      <!-- The Runs of one work span show one footer, on the last one, with
           the change statistics of them all. -->
      {@const footerOptions = {
        waiting: sessionWaiting,
        workStartedAt: sessionWorkStartedAt,
        runs: footerRuns ?? [item],
        firstRunWithOlderHistory,
      }}
      {@const footerParts =
        footerOptions.runs.length > 0
          ? runFooterParts(item, nowMs, footerOptions)
          : []}
      {@const shownFooterParts =
        waitingForApproval && footerParts.length
          ? [t('approvals.waitingStatus'), ...footerParts.slice(1)]
          : footerParts}
      {@const changeStats = runsChangeStats(footerOptions.runs)}
      {@const footerLabel = [
        ...shownFooterParts,
        ...(changeStats ? [changeStatsLabel(changeStats)] : []),
      ].join(' · ')}
      {#if footerLabel}
        <div class="run-footer" aria-label={footerLabel}>
          {#if footerParts.length > 0}
            <button
              type="button"
              class="run-footer__summary"
              use:tooltip={footerTooltip(item, footerOptions)}
            >
              {#each shownFooterParts as footerPart, index (footerPart)}
                {#if index > 0}
                  <span class="run-footer__sep" aria-hidden="true">·</span>
                {/if}
                <span class="run-footer__part">{footerPart}</span>
              {/each}
            </button>
            {#if changeStats}
              <span class="run-footer__sep" aria-hidden="true">·</span>
            {/if}
          {/if}
          {#if changeStats}
            <ChangeStats stats={changeStats} class="run-footer__changes" />
          {/if}
          {@render retryButton?.()}
        </div>
      {/if}
      {#if runFooterNotice(item, nowMs)}
        <!-- Transient problem/liveness notices live on their own line so they
             can never push the stable footer parts onto a wrap line. -->
        <div class="run-footer__notice">{runFooterNotice(item, nowMs)}</div>
      {/if}
    {/if}
  </div>
</article>
