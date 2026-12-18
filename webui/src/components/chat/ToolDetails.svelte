<script>
  import ContributionSurface from '../extensions/ContributionSurface.svelte';
  // The expanded body of a Tool row. Ordinary Run rows and standalone Tool
  // events share it.
  //
  // A Tool whose display declares detail blocks shows those to the user
  // (texts such as its command and output, the files it changed, what it
  // found, the Memory entries it changed, notices),
  // with the unfiltered raw call and result behind a disclosure. The live
  // Output (the command's newest output lines) takes the place of an Output
  // block, or follows the blocks while the call runs. Any other Tool shows
  // a parameter strip, live Output and a framed Result.
  //
  // A row may carry only previews of a long call (`tool.rawTruncated`); the
  // whole call loads through `loadRaw` once a section showing it opens.
  import { untrack } from 'svelte';
  import { toolDetailBlocks, toolOutputPreview } from '$lib/chatToolDetails.js';
  import { t } from '$lib/i18n.js';
  import CollapseRail from './CollapseRail.svelte';
  import ToolDetailSection from './ToolDetailSection.svelte';
  import ToolDiff from './ToolDiff.svelte';
  import ToolMemoryChanges from './ToolMemoryChanges.svelte';
  import PlanSteps from './PlanSteps.svelte';
  import ToolNotice from './ToolNotice.svelte';
  import ToolResults from './ToolResults.svelte';
  import {
    onDisclosureChange,
    timelineViewState,
  } from './timelineViewState.svelte.js';

  let {
    tool,
    open = true,
    toolName = '',
    args,
    result,
    resultFailed = false,
    showResult = true,
    // Output is still arriving: its sections keep showing the newest lines.
    live = false,
    // The Tool row's stable key; the raw-call disclosure keeps its state
    // under it while the row is unmounted.
    viewKey = '',
    // Reads the whole call, () => { arguments, result }, or null when `args`
    // and `result` are complete.
    loadRaw = null,
    // Calls made by the program, between its input and its output.
    callsLabel = '',
    nestedCalls,
  } = $props();

  const viewState = timelineViewState();
  // First open pays for formatting. Keep that mounted afterwards so
  // collapsing a Tool cannot reset selection or internal scroll.
  let revealed = $state(false);
  $effect(() => {
    if (open) revealed = true;
  });

  const TEXT_LABELS = {
    command: () => t('chat.toolDetailLabel.command'),
    content: () => t('chat.toolDetailLabel.content'),
    input: () => t('chat.toolDetailLabel.input'),
    output: () => t('chat.toolDetailLabel.output'),
    page: () => t('chat.toolDetailLabel.page'),
    query: () => t('chat.toolDetailLabel.query'),
    response: () => t('chat.toolDetailLabel.response'),
    results: () => t('chat.toolDetailLabel.results'),
    screen: () => t('chat.toolDetailLabel.screen'),
    scrollback: () => t('chat.toolDetailLabel.scrollback'),
    task: () => t('chat.toolDetailLabel.task'),
  };

  // Readers mostly want a command's output, so its command starts at two
  // lines and opens on request.
  const CLAMPED_TEXT_LINES = { command: 2 };

  let blocks = $derived(toolDetailBlocks(tool, { args, result }));
  let inputIndex = $derived(
    callsLabel
      ? blocks?.findIndex(
          (block) => block.type === 'text' && block.label === 'input',
        )
      : undefined,
  );
  let output = $derived(toolOutputPreview(tool));
  let streamsReplaceOutput = $derived(
    output &&
      Boolean(
        blocks?.some(
          (block) => block.type === 'text' && block.label === 'output',
        ),
      ),
  );
  // A shell command and the output right after it read as one block: the
  // output attaches to the command's box, unless a shortening notice stands
  // between them. Live output that streams in after the blocks attaches to
  // a command that ends them.
  const isCommandBlock = (block) =>
    block?.type === 'text' && block.label === 'command' && !block.truncated;
  const joinsCommand = (index) =>
    blocks?.[index]?.label === 'output' && isCommandBlock(blocks[index - 1]);
  let liveOutputJoinsCommand = $derived(
    !streamsReplaceOutput && isCommandBlock(blocks?.at(-1)),
  );
  let rawKey = $derived(`${viewKey}:raw-call`);
  // Detail blocks take the place of the call, which waits behind the
  // raw-call disclosure; otherwise the details show it directly.
  let rawDisclosure = $derived(Boolean(blocks?.length));
  let callShown = $derived(
    rawDisclosure ? viewState.isOpen(rawKey) : open || revealed,
  );

  // The whole call, or why it could not be read, as read while the row was in
  // one state. A call that finishes after the read loads again to show its
  // result; a failed read waits until its section is shown again.
  let loaded = $state(null);
  let loading = $state(false);
  let attempt = $derived(
    loaded && loaded.finished === Boolean(tool?.finished) ? loaded : null,
  );
  let loadedCall = $derived(attempt?.call ?? null);
  let awaitingCall = $derived(Boolean(loadRaw) && !loadedCall);
  let shownArgs = $derived(loadedCall ? loadedCall.arguments : args);
  let shownResult = $derived(loadedCall ? loadedCall.result : result);
  // The section that shows the call is open now; `callShown` stays true for
  // a collapsed row that keeps its details mounted.
  let callOpen = $derived(rawDisclosure ? viewState.isOpen(rawKey) : open);

  async function loadCall() {
    const finished = Boolean(tool?.finished);
    loading = true;
    try {
      loaded = { finished, call: await loadRaw() };
    } catch (error) {
      loaded = {
        finished,
        failed: true,
        error: error instanceof Error ? error.message : String(error),
      };
    } finally {
      loading = false;
    }
  }

  $effect(() => {
    if (callShown && awaitingCall && !attempt && !loading) untrack(loadCall);
  });

  // Opening the call's section again retries a read that failed.
  $effect(() => {
    if (!callOpen) return;
    untrack(() => {
      if (loaded?.failed) loaded = null;
    });
  });
</script>

{#snippet callStatus()}
  {#if attempt?.failed}
    <ToolNotice
      notice={{
        level: 'error',
        text: t('chat.toolRawUnavailable', { error: attempt.error }),
      }}
    />
  {:else}
    <p class="teb-row tool-raw-call__status">{t('chat.toolRawLoading')}</p>
  {/if}
{/snippet}

{#snippet argsSection(mode)}
  <ToolDetailSection
    label={t('chat.toolArgs')}
    value={shownArgs}
    variant={rawDisclosure ? 'default' : 'parameters'}
    {mode}
    {toolName}
    {tool}
  />
{/snippet}

{#snippet outputSections(joined = false)}
  {#if output}
    <ToolDetailSection
      label={t('chat.toolDetailLabel.output')}
      value={output}
      mode="literal"
      follow={live}
      variant={joined ? 'joined' : 'default'}
    />
  {/if}
{/snippet}

{#snippet resultSection(mode = 'result')}
  {#if showResult}
    <ToolDetailSection
      label={t('chat.toolResultLabel')}
      value={shownResult}
      variant={rawDisclosure ? 'default' : 'result'}
      isError={resultFailed}
      {mode}
      {toolName}
      {tool}
    />
  {/if}
{/snippet}

{#snippet callList()}
  {#if callsLabel}
    {@const key = `${viewKey}:calls`}
    <details
      class="tool-code-calls"
      open={viewState.isOpen(key)}
      {@attach onDisclosureChange((open) => viewState.setOpen(key, open))}
    >
      <summary class="tool-disclosure-summary">{callsLabel}</summary>
      {#if viewState.isOpen(key)}
        <div
          class="programmatic-tool collapse-host"
          data-parent-tool-call-id={tool.toolCallId}
        >
          <CollapseRail />
          {@render nestedCalls()}
        </div>
      {/if}
    </details>
  {/if}
{/snippet}

{#snippet toolResultContribution()}
  {#if blocks}
    {#if rawDisclosure && inputIndex === -1}
      {@render callList()}
    {/if}
    {#each blocks as block, index (index)}
      {#if block.type === 'text'}
        {#if block.label === 'output' && output}
          {@render outputSections(joinsCommand(index))}
        {:else}
          {@const clampKey = `${viewKey}:${block.label}:${index}`}
          <ToolDetailSection
            label={TEXT_LABELS[block.label]()}
            value={block.text}
            mode="literal"
            clampLines={CLAMPED_TEXT_LINES[block.label] ?? 0}
            expanded={viewState.isOpen(clampKey)}
            onExpandedChange={(next) => viewState.setOpen(clampKey, next)}
            variant={block.label === 'command'
              ? 'command'
              : joinsCommand(index)
                ? 'joined'
                : 'default'}
          />
          {#if block.truncated}
            <p class="teb-row tool-detail-truncated">
              {t('chat.toolDetailTruncated')}
            </p>
          {/if}
        {/if}
      {:else if block.type === 'file_changes'}
        <ToolDiff changes={block.files} />
      {:else if block.type === 'results'}
        <ToolResults items={block.items} />
      {:else if block.type === 'memory_changes'}
        <ToolMemoryChanges {block} />
      {:else if block.type === 'plan'}
        <div class="teb-row teb-section tool-plan">
          <div class="teb-section-header">
            <span class="teb-label">{t('chat.plan.label')}</span>
          </div>
          <PlanSteps steps={block.steps} />
        </div>
      {:else}
        <ToolNotice notice={block} />
      {/if}
      {#if index === inputIndex}
        {@render callList()}
      {/if}
    {/each}
    {#if !streamsReplaceOutput}
      {@render outputSections(liveOutputJoinsCommand)}
    {/if}
    {#if rawDisclosure}
      <details
        class="tool-raw-call"
        open={viewState.isOpen(rawKey)}
        {@attach onDisclosureChange((open) => viewState.setOpen(rawKey, open))}
      >
        <summary class="tool-disclosure-summary">
          {t('chat.toolRawCall')}
        </summary>
        {#if viewState.isOpen(rawKey)}
          <div class="tool-raw-call__body">
            {#if awaitingCall}
              {@render callStatus()}
            {:else}
              {@render argsSection('raw')}
              {@render resultSection('raw-result')}
            {/if}
          </div>
        {/if}
      </details>
    {:else}
      {@render unstructuredCall('raw')}
    {/if}
  {:else}
    {@render unstructuredCall('arguments')}
  {/if}
{/snippet}

{#snippet unstructuredCall(mode)}
  {#if awaitingCall}
    {@render callStatus()}
  {:else}
    {@render argsSection(mode)}
  {/if}
  {@render callList()}
  {#if !blocks}
    {@render outputSections()}
  {/if}
  {#if !awaitingCall}
    {@render resultSection()}
  {/if}
{/snippet}

{#if open || revealed}
  <div class="tool-event-body tool-event-details collapse-host">
    <CollapseRail />
    <ContributionSurface
      surface="chat.tool-result"
      data={{
        tool_name: toolName,
        arguments: shownArgs,
        result: shownResult,
        output,
        truncated: awaitingCall,
        failed: resultFailed,
      }}
      commands={{
        'tool.read': async () =>
          loadRaw
            ? await loadRaw()
            : { arguments: shownArgs, result: shownResult },
      }}
      context={{
        tool_name: toolName,
        tool_call_id: tool?.id ?? '',
        tool_status: live ? 'running' : resultFailed ? 'failed' : 'completed',
      }}
      builtins={[
        {
          id: 'core:chat.tool-result',
          title: t('chat.toolResultLabel'),
          order: 10,
          render: toolResultContribution,
        },
      ]}
    />
  </div>
{/if}
