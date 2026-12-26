<script>
  import Button from '../ui/Button.svelte';
  import { isContextMenuKey } from '../ui/contextMenu.js';
  import { t } from '$lib/i18n.js';
  import { INTENTIONAL_HOVER_SHOW_DELAY_MS, tooltip } from '$lib/tooltip.js';
  import CopyableValueCard from './CopyableValueCard.svelte';
  import { toolRowMedia } from '$lib/chatToolDetails.js';
  import { onDisclosureChange } from './timelineViewState.svelte.js';
  import ToolMedia from './ToolMedia.svelte';
  import ToolDetails from './ToolDetails.svelte';
  import ToolRowStatus from './ToolRowStatus.svelte';
  import ToolCategoryIcon from './ToolCategoryIcon.svelte';
  import {
    isRowCancellable,
    isSubAgentSpawnTool,
    subAgentAgentId,
    subAgentDescription,
    subAgentDotStatus,
    subAgentLastToolName,
    subAgentNavigationTarget,
    subAgentPreview,
    subAgentStatusDetails,
    subAgentTask,
    subAgentToolStatusLabel,
    toolArguments,
    toolNameForRunTool,
    toolStatus,
    toolStatusDetails,
    toolStatusLabel,
  } from '$lib/chatTimelinePresentation.js';

  let {
    child,
    subAgentStatuses,
    nowMs,
    viewState,
    viewKey,
    loadRaw,
    onNavigateToSubAgent,
    onSubAgentContextMenu,
    cancelKey,
    onCancelSubAgent,
  } = $props();
  const spawn = $derived(isSubAgentSpawnTool(child));
  const target = $derived(subAgentNavigationTarget(child));
  const dotStatus = $derived(
    spawn ? subAgentDotStatus(child, subAgentStatuses) : toolStatus(child),
  );
  const timeLabel = $derived(
    spawn
      ? subAgentToolStatusLabel(child, dotStatus, subAgentStatuses, nowMs)
      : toolStatusLabel(child, nowMs),
  );
  const lastToolName = $derived(
    spawn && dotStatus === 'running'
      ? subAgentLastToolName(child, subAgentStatuses)
      : '',
  );
  const task = $derived(subAgentTask(child));
  const description = $derived(spawn ? subAgentDescription(child) : '');
  const preview = $derived(subAgentPreview(child));
  function statusDetails() {
    return spawn
      ? subAgentStatusDetails(child, dotStatus, subAgentStatuses, Date.now())
      : toolStatusDetails(child, Date.now());
  }

  async function handleSubAgentNavigate(event) {
    event.preventDefault();
    event.stopPropagation();
    if (target) await onNavigateToSubAgent(target);
  }

  function handleSubAgentContextMenu(event) {
    if (!onSubAgentContextMenu || event.defaultPrevented) return;
    if (event.type === 'keydown' && !isContextMenuKey(event)) return;
    if (target) onSubAgentContextMenu(event, target);
  }

  async function cancel(event) {
    event.preventDefault();
    event.stopPropagation();
    await viewState.runPending(cancelKey, () =>
      onCancelSubAgent({ tool: child }),
    );
  }
</script>

<details
  class="tool-event run-tool-event subagent-tool-event"
  open={viewState.isOpen(viewKey)}
  {@attach onDisclosureChange((open) => viewState.setOpen(viewKey, open))}
>
  <summary class="tool-event-line subagent-line">
    <ToolCategoryIcon category="agent" />
    <span class="te-fn">
      {spawn ? t('chat.subagent.label') : t('chat.subagent.sendLabel')}
    </span>
    {#if spawn || target}
      <span class="subagent-agent"
        >{spawn ? subAgentAgentId(child) : target.agentId}</span
      >
    {/if}
    {#if description}
      <span
        class="te-arg subagent-preview"
        use:tooltip={{ text: description, whenTruncated: true }}
      >
        {description}
      </span>
    {:else if !lastToolName && preview}
      <!-- Focus the preview so the complete task or message and its
             Copy action reach keyboard users. -->
      <!-- svelte-ignore a11y_no_noninteractive_tabindex -->
      <span class="te-arg subagent-preview" tabindex={task ? 0 : undefined}>
        {preview}<CopyableValueCard
          value={task}
          copyLabel={spawn
            ? t('chat.subagent.copyTask')
            : t('chat.subagent.copyMessage')}
          copiedLabel={spawn
            ? t('chat.subagent.taskCopied')
            : t('chat.subagent.messageCopied')}
          whenTruncated={preview === task}
          showDelayMs={INTENTIONAL_HOVER_SHOW_DELAY_MS}
        />
      </span>
    {/if}
    {#if lastToolName}
      <span class="te-arg subagent-activity" use:tooltip={statusDetails}>
        {lastToolName}
      </span>
    {/if}

    {#if target}
      <Button
        variant="tertiary"
        icon
        class="tool-row-action subagent-session-action subagent-link"
        tooltip={t('chat.subagent.openSession')}
        ariaLabel={t('chat.subagent.openSession')}
        onClick={handleSubAgentNavigate}
        oncontextmenu={handleSubAgentContextMenu}
        onkeydown={handleSubAgentContextMenu}
      >
        <svg viewBox="0 0 16 16" width="14" height="14" aria-hidden="true">
          <path d="M2.5 3.5h7v6h-4l-2.5 2v-2h-.5z" />
          <path d="M9 6h4.5v4.5M13.5 6 8 11.5" />
        </svg>
      </Button>
    {/if}
    <ToolRowStatus
      status={dotStatus}
      label={timeLabel}
      details={statusDetails}
    />
    {#if spawn && !viewState.readOnly && isRowCancellable( { kind: 'sub_agent', dotStatus } )}
      <Button
        variant="danger"
        icon
        class="tool-row-action row-cancel"
        data-cancel="subagent"
        loading={viewState.isPending(cancelKey)}
        tooltip={t('chat.cancelSubAgentAria')}
        ariaLabel={t('chat.cancelSubAgentAria')}
        onClick={cancel}
      >
        <svg viewBox="0 0 16 16" width="13" height="13" aria-hidden="true">
          <path d="m4 4 8 8M12 4l-8 8" />
        </svg>
      </Button>
    {/if}
    <ToolMedia items={toolRowMedia(child)} />
  </summary>
  <ToolDetails
    tool={child}
    open={viewState.isOpen(viewKey)}
    toolName={toolNameForRunTool(child)}
    args={toolArguments(child)}
    result={child.result}
    resultFailed={toolStatus(child) === 'failed'}
    live={toolStatus(child) === 'running'}
    {viewKey}
    {loadRaw}
  />
</details>
