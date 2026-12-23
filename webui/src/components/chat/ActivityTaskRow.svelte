<script>
  import { backgroundCommandStatusDetails } from '$lib/chatTimelinePresentation.js';
  import { t } from '$lib/i18n.js';
  import { tooltip } from '$lib/tooltip.js';
  import Button from '../ui/Button.svelte';
  import { isContextMenuKey } from '../ui/contextMenu.js';
  import CommandOutput from './CommandOutput.svelte';
  import CopyableValueCard from './CopyableValueCard.svelte';
  import ActivityStatus from './ActivityStatus.svelte';
  import { subAgentRowDetails, taskLabel } from './activityPresentation.js';

  let {
    task,
    panelId,
    state,
    subAgentStatuses,
    subAgentWork,
    subAgentTree,
    onSubAgentWorkWanted,
    onNavigateToSubAgent,
    onCancelSubAgent,
    onStopSubAgentWork,
    onStopBackgroundCommand,
    onLoadCommandOutput,
    onLoadToolCall,
    onOpenTaskMenu,
  } = $props();

  // Refresh an open card when inspection or a live event changes the row.
  const rowDetails = (task) => {
    const work = subAgentWork[task.subAgentId];
    const statuses = subAgentStatuses;
    return () => subAgentRowDetails(task, statuses, work);
  };

  const cancelTaskLabel = (task) => {
    if (task.kind === 'command') {
      return t('chat.activity.cancelCommandAria', { command: task.label });
    }
    if (task.workRunning) {
      return t('chat.activity.stopSubAgentWorkAria', { agent: task.agentId });
    }
    return t('chat.activity.cancelSubAgentAria', { agent: task.agentId });
  };

  const isTaskCancelling = (task) => state.cancellingTaskIds.has(task.id);
  const subAgentRequest = (task) =>
    task.tool && !task.sessionEntry
      ? { tool: task.tool }
      : { target: task.target, subAgentId: task.subAgentId };
  const handleCancelTask = async (task) => {
    if (isTaskCancelling(task)) {
      return;
    }
    state.cancellingTaskIds.add(task.id);
    try {
      if (task.kind === 'command') {
        await onStopBackgroundCommand({ commandId: task.commandId });
      } else if (task.workRunning) {
        await onStopSubAgentWork(subAgentRequest(task));
      } else {
        await onCancelSubAgent(subAgentRequest(task));
      }
    } finally {
      state.cancellingTaskIds.delete(task.id);
    }
  };

  const outputId = (task) => `${panelId}-${task.id}-output`;

  const toggleOutput = (task) => {
    if (state.expandedOutputs.has(task.id)) {
      state.expandedOutputs.delete(task.id);
    } else {
      state.expandedOutputs.add(task.id);
    }
  };

  // The Sub-Agents each Sub-Agent works with, by its id; a row with any
  // offers to show them below it. Expanded rows are view state only.
  let subAgentChildren = $derived(
    (subAgentTree ?? []).reduce((children, entry) => {
      if (entry?.parent_id && entry.id) {
        (children[entry.parent_id] ??= []).push(entry);
      }
      return children;
    }, Object.create(null)),
  );
  const childrenOf = (subAgentId) =>
    (subAgentId && subAgentChildren[subAgentId]) || [];
  const nestedListId = (subAgentId) => `${panelId}-nested-${subAgentId}`;
  const toggleNested = (subAgentId) => {
    if (state.expandedSubAgents.has(subAgentId)) {
      state.expandedSubAgents.delete(subAgentId);
    } else {
      state.expandedSubAgents.add(subAgentId);
    }
  };
  // A nested Sub-Agent's state as `subagent.tree` reports it.
  const treeDotStatus = (status) =>
    status === 'working' ? 'running' : status === 'queued' ? 'queued' : 'idle';
  const treeStatusLabel = (status) =>
    status === 'working'
      ? t('chat.activity.status.running')
      : status === 'queued'
        ? t('chat.activity.status.queued')
        : t('chat.activity.status.idle');
</script>

{#snippet cancelButton(task)}
  {#if task.dotStatus === 'running'}
    <Button
      variant="danger"
      icon
      class="chat-activity__cancel"
      ariaLabel={cancelTaskLabel(task)}
      tooltip={{ text: cancelTaskLabel(task), placement: 'left' }}
      loading={isTaskCancelling(task)}
      data-cancel-kind={task.kind}
      onClick={() => handleCancelTask(task)}
    >
      <svg viewBox="0 0 16 16" width="12" height="12" aria-hidden="true">
        <path d="m4.5 4.5 7 7m0-7-7 7" />
      </svg>
    </Button>
  {/if}
{/snippet}

{#snippet commandContent(task)}
  <span class="chat-activity__task-copy">
    <span
      class="chat-activity__task-title"
      class:chat-activity__task-command={!task.description}
    >
      {task.label}
    </span>
    <span class="chat-activity__task-meta">
      <span
        class="chat-activity__task-state"
        use:tooltip={() => ({
          ...backgroundCommandStatusDetails(
            task.tool,
            task.rowState,
            Date.now(),
          ),
          placement: 'left',
        })}
      >
        <ActivityStatus dotStatus={task.dotStatus} />
        <span class="chat-activity__task-kind"
          >{t('chat.activity.kind.command')}</span
        >
        {#if task.timeLabel}
          <span class="chat-activity__task-time">· {task.timeLabel}</span>
        {/if}
      </span>
    </span>
  </span>
  <CopyableValueCard
    value={task.fullCommand}
    needsRaw={task.rowState.needsRaw}
    loadValue={onLoadToolCall && task.runId && task.tool?.id
      ? async () =>
          (await onLoadToolCall({ runId: task.runId, toolId: task.tool.id }))
            .shell_command
      : null}
    title={task.description}
    mono
    copyLabel={t('chat.copyCommand')}
    copiedLabel={t('chat.commandCopied')}
    whenTruncated={!task.description && task.command === task.fullCommand}
    placement="left"
  />
{/snippet}

<!-- Every row reads as two lines: what the work is about, then a quiet line
     with its state symbol, its kind and how long it ran. -->
{#snippet taskRow(task)}
  {#if task.kind === 'command'}
    <div
      class="chat-activity__task-row chat-activity__task-row--bash"
      aria-label={taskLabel(task)}
    >
      {#if onLoadCommandOutput}
        <Button
          variant="tertiary"
          class="chat-activity__task-link"
          ariaLabel={t('chat.activity.commandOutput.aria', {
            command: task.label,
          })}
          aria-expanded={state.expandedOutputs.has(task.id)}
          aria-controls={state.expandedOutputs.has(task.id)
            ? outputId(task)
            : undefined}
          onClick={() => toggleOutput(task)}
        >
          {@render commandContent(task)}
        </Button>
      {:else}
        <!-- Keep the complete command and Copy reachable by keyboard even
             when this view cannot load output. -->
        <!-- svelte-ignore a11y_no_noninteractive_tabindex -->
        <span
          class="chat-activity__task-copy"
          tabindex={task.fullCommand || task.rowState.needsRaw ? 0 : undefined}
        >
          {@render commandContent(task)}
        </span>
      {/if}
      {@render cancelButton(task)}
    </div>
    {#if onLoadCommandOutput && state.expandedOutputs.has(task.id)}
      <CommandOutput
        id={outputId(task)}
        commandId={task.commandId}
        running={task.dotStatus === 'running'}
        load={onLoadCommandOutput}
        label={t('chat.activity.commandOutput.aria', {
          command: task.label,
        })}
      />
    {/if}
  {:else}
    <!-- The whole row shows the Sub-Agent's status details, not only its
         status symbol. -->
    <!-- A new function whenever the Sub-Agent's work was read again, so an
         open card shows what arrived. Pointer and focus only ask for that
         work; the row's controls stay the interactive elements. -->
    <!-- svelte-ignore a11y_no_static_element_interactions -->
    <div
      class="chat-activity__task-row"
      use:tooltip={rowDetails(task)}
      onpointerenter={() => onSubAgentWorkWanted(subAgentRequest(task))}
      onfocusin={() => onSubAgentWorkWanted(subAgentRequest(task))}
    >
      <Button
        variant="tertiary"
        class="chat-activity__task-link"
        ariaLabel={taskLabel(task)}
        aria-describedby={task.description
          ? `${panelId}-${task.id}-description`
          : undefined}
        disabled={!task.target}
        onClick={() => task.target && onNavigateToSubAgent(task.target)}
        oncontextmenu={(event) => onOpenTaskMenu(task, event)}
        onkeydown={(event) => {
          if (isContextMenuKey(event)) onOpenTaskMenu(task, event);
        }}
      >
        <span class="chat-activity__task-copy">
          {#if task.description}
            <span
              id={`${panelId}-${task.id}-description`}
              class="chat-activity__task-title chat-activity__task-description"
              >{task.description}</span
            >
          {:else}
            <span class="chat-activity__task-title">{task.agentId}</span>
          {/if}
          <span class="chat-activity__task-meta">
            <ActivityStatus dotStatus={task.dotStatus} />
            <span class="chat-activity__task-kind"
              >{t('chat.activity.kind.subagent')}</span
            >
            {#if task.description}
              <span class="chat-activity__task-name">{task.agentId}</span>
            {/if}
            {#if task.timeLabel}
              <span class="chat-activity__task-time">· {task.timeLabel}</span>
            {/if}
          </span>
        </span>
      </Button>
      {@render nestedToggle(task.subAgentId, task.description || task.agentId)}
      {@render cancelButton(task)}
    </div>
    {#if state.expandedSubAgents.has(task.subAgentId)}
      {@render nestedList(task.subAgentId)}
    {/if}
  {/if}
{/snippet}

<!-- How many Sub-Agents a Sub-Agent works with; shows them below its row. -->
{#snippet nestedToggle(subAgentId, name)}
  {@const count = childrenOf(subAgentId).length}
  {#if count > 0}
    {@const expanded = state.expandedSubAgents.has(subAgentId)}
    {@const label = t('chat.activity.nested.toggle', { count, name })}
    <Button
      variant="tertiary"
      class="chat-activity__nested-toggle"
      ariaLabel={label}
      tooltip={{ text: label, placement: 'left' }}
      aria-expanded={expanded}
      aria-controls={expanded ? nestedListId(subAgentId) : undefined}
      onClick={() => toggleNested(subAgentId)}
    >
      <span class="chat-activity__nested-count">{count}</span>
      <svg
        class="chat-activity__disclosure"
        viewBox="0 0 16 16"
        width="10"
        height="10"
        aria-hidden="true"><path d="m6 4 4 4-4 4" /></svg
      >
    </Button>
  {/if}
{/snippet}

<!-- The Sub-Agents below one Sub-Agent, each opening its own Session and
     showing its own Sub-Agents in turn. -->
{#snippet nestedList(parentId)}
  <ul id={nestedListId(parentId)} class="chat-activity__nested">
    {#each childrenOf(parentId) as child (child.id)}
      {@const name = child.title || child.agent_id}
      {@const nested = {
        subAgentId: child.id,
        sessionEntry: child,
        agentId: child.agent_id,
        description: child.title,
        target: { agentId: child.agent_id, sessionId: child.session_id },
      }}
      <li>
        <!-- svelte-ignore a11y_no_static_element_interactions -->
        <div
          class="chat-activity__task-row chat-activity__task-row--nested"
          use:tooltip={rowDetails(nested)}
          onpointerenter={() => onSubAgentWorkWanted(subAgentRequest(nested))}
          onfocusin={() => onSubAgentWorkWanted(subAgentRequest(nested))}
        >
          <Button
            variant="tertiary"
            class="chat-activity__task-link"
            ariaLabel={t('chat.activity.taskAria', {
              agent: child.agent_id,
              status: treeStatusLabel(child.status),
            })}
            onClick={() => onNavigateToSubAgent(nested.target)}
          >
            <span class="chat-activity__task-copy">
              <span class="chat-activity__task-title">{name}</span>
              <span class="chat-activity__task-meta">
                <ActivityStatus dotStatus={treeDotStatus(child.status)} />
                <span class="chat-activity__task-kind"
                  >{treeStatusLabel(child.status)}</span
                >
                {#if child.title}
                  <span class="chat-activity__task-name">{child.agent_id}</span>
                {/if}
              </span>
            </span>
          </Button>
          {@render nestedToggle(child.id, name)}
        </div>
        {#if state.expandedSubAgents.has(child.id)}
          {@render nestedList(child.id)}
        {/if}
      </li>
    {/each}
  </ul>
{/snippet}

{@render taskRow(task)}
