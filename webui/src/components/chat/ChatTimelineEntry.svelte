<script>
  import { t } from '$lib/i18n.js';
  import { formatMentionToken } from '$lib/fileMentions.js';
  import { isImeComposing } from '$lib/keyboard.js';
  import { tooltip } from '$lib/tooltip.js';
  import { imagePreviewUrl } from '$lib/mediaUrls.js';
  import { formatMoment } from '$lib/timeText.js';
  import { linkifiedTextSegments } from '$lib/markdown.js';
  import { mountHold } from '$lib/mountHold.js';
  import {
    attachmentFilename,
    attachmentPreviewLabel,
    attachmentUrlForBlock,
    audioTranscription,
    fileMentionDetails,
    fileMentionStatusLabel,
    errorMessagePresentation,
    formatTime,
    hasAssistantContent,
    hasReadableReasoning,
    hasUserContentBlocks,
    isAssistantItem,
    isFileContentBlock,
    isFileMentionContentBlock,
    isAudioMediaContentBlock,
    isImageMediaContentBlock,
    imageReferenceLabel,
    isMediaContentBlock,
    isReasoningOnlyAssistantMessage,
    isTerminalEvent,
    isTextContentBlock,
    isTextToSpeechResult,
    isToolEvent,
    isUserItem,
    labelForEvent,
    labelForMessage,
    messageFromEvent,
    metaForEvent,
    reasoningDurationLabel,
    shouldRenderMessage,
    showWidgetFromTool,
    portalFromTool,
    speechArtifactFromResult,
    takeoverSeparatorLabel,
    goalEventLabel,
    textFromEvent,
    textFromMessage,
    toolCallFromEvent,
    toolNameForEvent,
    toolResultValueForEvent,
    toolRowFromEvent,
    toolRowPresentation,
    toolCategory,
    toolStatusDetails,
    toolStatusLabel,
    userContentBlocks,
  } from '$lib/chatTimelinePresentation.js';

  import CopyButton from '../ui/CopyButton.svelte';
  import MessageContributionSurface from './MessageContributionSurface.svelte';
  import AudioPlayer from '../ui/AudioPlayer.svelte';
  import AttachmentHoverPreview from './AttachmentHoverPreview.svelte';
  import Button from '../ui/Button.svelte';
  import TextArea from '../ui/TextArea.svelte';
  import ChatCompactionSeparator from './ChatCompactionSeparator.svelte';
  import ChatSubAgentMessage from './ChatSubAgentMessage.svelte';
  import ChatWidget from './ChatWidget.svelte';
  import ChatWidgetState from './ChatWidgetState.svelte';
  import ChatPortal from './ChatPortal.svelte';
  import MarkdownContent from './MarkdownContent.svelte';
  import ChatReasoning from './ChatReasoning.svelte';
  import { toolRowMedia } from '$lib/chatToolDetails.js';
  import ToolMedia from './ToolMedia.svelte';
  import ToolDetails from './ToolDetails.svelte';
  import ToolPrimaryLine from './ToolPrimaryLine.svelte';
  import ToolRowStatus from './ToolRowStatus.svelte';
  import ToolCategoryIcon from './ToolCategoryIcon.svelte';
  import ToolSecretsUsed from './ToolSecretsUsed.svelte';
  import UserMessageText from './UserMessageText.svelte';
  import { searchHighlight } from './searchHighlight.svelte.js';
  import { timelineViewState } from './timelineViewState.svelte.js';

  let {
    item,
    agentName = '',
    uiContext = {},
    isReasoningOpen = () => false,
    onReasoningOpenChange = () => {},
    messageEditingDisabledReason = '',
    onEditMessage = async () => false,
    onChooseModel = null,
    onClaudeCodeLogin = null,
    onNavigateToSubAgent = () => {},
    onSubAgentContextMenu = null,
  } = $props();

  let editing = $state(false);
  let editedContent = $state('');
  let editSaving = $state(false);
  let messageElement = $state();
  // The user's own messages carry no author label (`labelForMessage`).
  let messageAuthor = $derived(
    item.type !== 'message'
      ? ''
      : item.message.role === 'assistant'
        ? agentName || labelForMessage(item.message)
        : labelForMessage(item.message),
  );
  // Disclosure state lives in the timeline's view state, so it survives this
  // row being unmounted and mounted again.
  const viewState = timelineViewState();
  const holdMounted = mountHold();

  // A virtualizing timeline keeps a message in inline edit mounted while it
  // is scrolled out of view, so the draft and its focus survive.
  $effect(() => {
    if (!editing || !messageElement) return undefined;
    return holdMounted(messageElement);
  });

  function disclosureKey(kind) {
    return `${kind}:${item.id ?? item.message?.id ?? ''}`;
  }

  function beginEditing(message) {
    editedContent = typeof message?.content === 'string' ? message.content : '';
    editing = true;
  }

  function cancelEditing(force = false) {
    if (editSaving && !force) {
      return;
    }
    editing = false;
    editedContent = '';
  }

  async function submitEdit(message) {
    if (viewState.readOnly || editSaving || editedContent.trim().length === 0) {
      return;
    }
    editSaving = true;
    try {
      const accepted = await onEditMessage(message.id, editedContent);
      if (accepted) {
        cancelEditing(true);
      }
    } finally {
      editSaving = false;
    }
  }

  function handleEditKeydown(event, message) {
    if (isImeComposing(event)) {
      return;
    }
    if (event.key === 'Escape') {
      event.preventDefault();
      cancelEditing();
      return;
    }
    if (event.key === 'Enter' && (event.ctrlKey || event.metaKey)) {
      event.preventDefault();
      void submitEdit(message);
    }
  }

  function copyableMessageText(message) {
    if (typeof message?.content === 'string') {
      return message.copy_content ?? message.content;
    }
    if (message?.role !== 'user') {
      return '';
    }

    return userContentBlocks(message)
      .flatMap((block) => {
        if (isTextContentBlock(block)) {
          return [block.text];
        }
        if (isFileMentionContentBlock(block)) {
          return [formatMentionToken(block.path)];
        }
        if (isAudioMediaContentBlock(block) && audioTranscription(block)) {
          return [audioTranscription(block)];
        }
        return [];
      })
      .join('\n\n');
  }

  function copyLabelForMessage(message) {
    return message?.role === 'assistant'
      ? t('chat.copyAnswer')
      : t('chat.copyUserMessage');
  }

  function copiedLabelForMessage(message) {
    return message?.role === 'assistant'
      ? t('chat.answerCopied')
      : t('chat.userMessageCopied');
  }
</script>

{#snippet linkifiedText(text)}
  {#each linkifiedTextSegments(text) as segment, segmentIndex (segmentIndex)}
    {#if segment.href}
      <a href={segment.href} target="_blank" rel="noopener noreferrer"
        >{segment.text}</a
      >
    {:else}
      {segment.text}
    {/if}
  {/each}
{/snippet}

{#snippet userText(text, key)}
  <UserMessageText
    {text}
    open={viewState.isOpen(disclosureKey(key))}
    onOpenChange={(open) => viewState.setOpen(disclosureKey(key), open)}
  />
{/snippet}

{#snippet userContentBlock(block, blockIndex)}
  {#if isTextContentBlock(block)}
    {@render userText(block.text, `user-text-${blockIndex}`)}
  {:else if isImageMediaContentBlock(block)}
    {@const mediaUrl = attachmentUrlForBlock(block)}
    {#if mediaUrl}
      <div class="attachment-item attachment-item-image inline-attachment-card">
        <!-- The enlarged preview is a decorative pointer/keyboard aid; a tap
             follows the link instead of opening it. -->
        <a
          class="inline-attachment"
          href={mediaUrl}
          target="_blank"
          rel="noopener noreferrer"
          aria-label={attachmentPreviewLabel(block)}
        >
          <img
            class="attachment-thumb"
            src={imagePreviewUrl(mediaUrl)}
            alt={attachmentPreviewLabel(block)}
            loading="lazy"
          />
          <AttachmentHoverPreview src={mediaUrl} touch={false} />
        </a>
        <div class="attachment-meta">
          <span class="attachment-name" use:tooltip={attachmentFilename(block)}
            >{imageReferenceLabel(block)}</span
          >
        </div>
      </div>
    {/if}
  {:else if isAudioMediaContentBlock(block) && attachmentUrlForBlock(block)}
    {@const audioUrl = attachmentUrlForBlock(block)}
    {@const transcription = audioTranscription(block)}
    <div class="inline-voice">
      <AudioPlayer src={audioUrl} ariaLabel={attachmentFilename(block)} />
      <div class="inline-voice-file">
        <a
          href={audioUrl}
          download={attachmentFilename(block)}
          use:tooltip={{ text: attachmentFilename(block), whenTruncated: true }}
          >{attachmentFilename(block)}</a
        >{#if transcription}
          · {t('chat.attachment.transcription')}{/if}
      </div>
    </div>
    {#if transcription}
      {@render userText(transcription, `user-transcription-${blockIndex}`)}
    {/if}
  {:else if isFileContentBlock(block) || isMediaContentBlock(block)}
    {@const fileUrl = attachmentUrlForBlock(block)}
    <div class="inline-file">
      <svg
        class="inline-file-icon"
        viewBox="0 0 16 16"
        width="14"
        height="14"
        aria-hidden="true"
      >
        <path
          d="M3.5 1.5h6.5l2.5 2.5v10.5H3.5z"
          fill="none"
          stroke="currentColor"
          stroke-width="1.2"
        />
        <path
          d="M10 1.5V4h2.5"
          fill="none"
          stroke="currentColor"
          stroke-width="1.2"
        />
      </svg>
      {#if fileUrl}
        <a
          class="inline-file-link"
          href={fileUrl}
          download={attachmentFilename(block)}
          use:tooltip={{ text: attachmentFilename(block), whenTruncated: true }}
        >
          {attachmentFilename(block)}
        </a>
      {:else}
        <span
          class="inline-file-name"
          use:tooltip={{ text: attachmentFilename(block), whenTruncated: true }}
          >{attachmentFilename(block)}</span
        >
      {/if}
    </div>
  {:else if isFileMentionContentBlock(block)}
    {@const statusLabel = fileMentionStatusLabel(block)}
    <div class="inline-file" use:tooltip={() => fileMentionDetails(block)}>
      <svg
        class="inline-file-icon"
        viewBox="0 0 16 16"
        width="14"
        height="14"
        aria-hidden="true"
      >
        <path
          d="M3.5 1.5h6.5l2.5 2.5v10.5H3.5z"
          fill="none"
          stroke="currentColor"
          stroke-width="1.2"
        />
        <path
          d="M10 1.5V4h2.5"
          fill="none"
          stroke="currentColor"
          stroke-width="1.2"
        />
      </svg>
      <span class="inline-file-name">@{block.path}</span>
      {#if statusLabel}
        <span class="inline-file-status">({statusLabel})</span>
      {/if}
    </div>
  {/if}
{/snippet}

{#if item.type === 'external_history'}
  <article class="msg external-history-entry">
    <div class="msg-header">
      <span class="msg-author"
        >{t('external.imported', {
          source: item.message.external_history.source,
        })}</span
      >
      <span>{item.message.external_history.role}</span>
      <span class="msg-timestamp">{formatTime(item.message.timestamp)}</span>
    </div>
    {#if item.message.external_history.kind === 'message'}
      <div
        data-search-message={item.message.id}
        use:searchHighlight={() => viewState.searchFor(item.message)}
      >
        <MarkdownContent source={item.message.content} class="msg-markdown" />
      </div>
    {:else}
      <details>
        <summary>{t('external.historicalActivity')}</summary>
        <pre class="external-history-entry__content">{item.message
            .content}</pre>
      </details>
    {/if}
  </article>
{:else if item.type === 'message' && shouldRenderMessage(item.message)}
  <article
    bind:this={messageElement}
    class:assistant={item.message.role === 'assistant'}
    class:user={item.message.role === 'user'}
    class:error={item.message.role === 'error'}
    data-run-id={item.message.run_id ?? ''}
    class="msg"
  >
    <div class="msg-header">
      {#if messageAuthor}
        <span class="msg-author">{messageAuthor}</span>
      {/if}
      {#if formatTime(item.message.timestamp)}
        <span
          class="msg-timestamp"
          use:tooltip={() => formatMoment(item.message.timestamp)}
          >{formatTime(item.message.timestamp)}</span
        >
      {/if}
      {#snippet copyMessage()}
        {#if ['assistant', 'user'].includes(item.message.role) && copyableMessageText(item.message)}
          <CopyButton
            text={copyableMessageText(item.message)}
            class="chat-copy-action message-copy"
            label={copyLabelForMessage(item.message)}
            copiedLabel={copiedLabelForMessage(item.message)}
          />
        {/if}
      {/snippet}
      {#snippet editMessage()}
        {#if !viewState.readOnly && item.message.editable === true && !editing}
          <Button
            variant="tertiary"
            icon
            class="chat-edit-action message-edit"
            ariaLabel={t('chat.editMessage')}
            tooltip={t('chat.editMessage')}
            disabled={Boolean(messageEditingDisabledReason)}
            disabledReason={messageEditingDisabledReason}
            onClick={() => beginEditing(item.message)}
          >
            <svg viewBox="0 0 24 24" width="14" height="14" aria-hidden="true">
              <path d="M4 20h4l11-11-4-4L4 16v4ZM13.5 6.5l4 4" />
            </svg>
          </Button>
        {/if}
      {/snippet}
      <MessageContributionSurface
        surface="chat.message.actions"
        message={item.message}
        text={copyableMessageText(item.message)}
        {uiContext}
        builtins={[
          {
            id: 'core:chat.message.copy',
            title: t('common.copy'),
            order: 10,
            render: copyMessage,
          },
          {
            id: 'core:chat.message.edit',
            title: t('chat.editMessage'),
            order: 20,
            render: editMessage,
          },
        ]}
      />
    </div>
    <div
      class="msg-content"
      data-search-message={item.message.id}
      use:searchHighlight={() => viewState.searchFor(item.message)}
    >
      {#if editing && !viewState.readOnly}
        <div class="message-edit-form">
          <TextArea
            value={editedContent}
            onInput={(value) => {
              editedContent = value;
            }}
            rows={3}
            autofocus
            disabled={editSaving}
            ariaLabel={t('chat.editMessageInput')}
            onkeydown={(event) => handleEditKeydown(event, item.message)}
          />
          <div class="message-edit-actions">
            <Button
              variant="tertiary"
              disabled={editSaving}
              onClick={cancelEditing}
            >
              {t('common.cancel')}
            </Button>
            <Button
              variant="primary"
              loading={editSaving}
              disabled={editedContent.trim().length === 0}
              onClick={() => submitEdit(item.message)}
            >
              {t('chat.saveAndRestart')}
            </Button>
          </div>
          <span class="message-edit-hint">
            {t('chat.editRestartHint')}
          </span>
        </div>
      {:else}
        {#snippet messageContent()}
          {#if hasReadableReasoning(item.message) && (hasAssistantContent(item.message) || item.message.reasoning_summary?.length)}
            <ChatReasoning
              source={item.message.reasoning ?? ''}
              summary={item.message.reasoning_summary}
              open={isReasoningOpen(item.id)}
              durationLabel={reasoningDurationLabel({
                durationMs: item.message.reasoning_timing?.duration_ms,
              })}
              onOpenChange={(open) => onReasoningOpenChange(item.id, open)}
            />
          {/if}
          {#if hasUserContentBlocks(item.message)}
            <div class="msg-body-blocks">
              {#each userContentBlocks(item.message) as block, blockIndex (`${item.id}-block-${blockIndex}`)}
                {@render userContentBlock(block, blockIndex)}
              {/each}
            </div>
          {:else if textFromMessage(item.message)}
            {#if item.message.role === 'assistant'}
              {#if isReasoningOnlyAssistantMessage(item.message)}
                {#if !item.message.reasoning_summary?.length}<p
                    class="msg-body-text"
                  >
                    {textFromMessage(item.message)}
                  </p>{/if}
              {:else}
                <MarkdownContent
                  source={textFromMessage(item.message)}
                  fileLinks={item.message.file_links}
                  class="msg-markdown"
                />
              {/if}
            {:else if item.message.role === 'error'}
              {@const errorPresentation = errorMessagePresentation(
                textFromMessage(item.message),
                item.message.error_kind,
              )}
              <p class="msg-body-text">{errorPresentation.summary}</p>
              {#if item.message.error_kind === 'claude_agent_model_unavailable' && onChooseModel}
                <Button variant="secondary" onClick={onChooseModel}>
                  {t('chat.chooseAnotherModel')}
                </Button>
              {:else if item.message.error_kind === 'claude_agent_login_required' && onClaudeCodeLogin}
                <Button variant="secondary" onClick={onClaudeCodeLogin}>
                  {t('claudeCodeLogin.open')}
                </Button>
              {:else if item.message.error_kind === 'claude_agent_account_on_hold'}
                <a
                  href="https://claude.ai/restricted"
                  target="_blank"
                  rel="noopener noreferrer"
                  >{t('chat.claudeCodeReviewAccount')}</a
                >
              {/if}
              {#if errorPresentation.details}
                <details
                  class="error-details"
                  open={viewState.isOpen(disclosureKey('error'))}
                  ontoggle={(event) =>
                    viewState.setOpen(
                      disclosureKey('error'),
                      event.currentTarget.open,
                    )}
                >
                  <summary class="error-details-summary">
                    {t('chat.errorDetails')}
                  </summary>
                  <pre
                    class="error-details-body">{errorPresentation.details}</pre>
                </details>
              {/if}
            {:else if item.message.role === 'user'}
              {@render userText(textFromMessage(item.message), 'user-text')}
            {:else}
              <p class="msg-body-text">
                {@render linkifiedText(textFromMessage(item.message))}
              </p>
            {/if}
          {/if}
        {/snippet}
        <MessageContributionSurface
          message={item.message}
          text={copyableMessageText(item.message)}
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
      {/if}
    </div>
  </article>
{:else if item.type === 'compaction_separator'}
  <ChatCompactionSeparator {item} />
{:else if item.type === 'takeover_separator'}
  <div class="date-sep takeover-sep">
    {takeoverSeparatorLabel(item.message)}
  </div>
{:else if item.type === 'goal_event'}
  <div class="date-sep goal-sep">
    {goalEventLabel(item.message)}
  </div>
{:else if item.type === 'subagent_message'}
  <div class="subagent-message-row">
    <ChatSubAgentMessage
      {item}
      {onNavigateToSubAgent}
      {onSubAgentContextMenu}
    />
  </div>
{:else if item.type === 'widget_state'}
  <div class="widget-state-message-row">
    <ChatWidgetState {item} />
  </div>
{:else if item.type === 'event'}
  {#if isToolEvent(item.event)}
    {@const eventToolRow = toolRowFromEvent(item.event)}
    {@const status = eventToolRow.status}
    {@const eventPresentation = toolRowPresentation(eventToolRow)}
    {@const eventWidget = showWidgetFromTool(eventToolRow)}
    {@const eventPortal = portalFromTool(eventToolRow)}
    <article class="msg assistant">
      <div class="msg-header">
        <span class="msg-author">{labelForEvent(item.event)}</span>
        {#if formatTime(item.event.timestamp)}
          <span
            class="msg-timestamp"
            use:tooltip={() => formatMoment(item.event.timestamp)}
            >{formatTime(item.event.timestamp)}</span
          >
        {/if}
        {#if (isAssistantItem(item) || isUserItem(item)) && (copyableMessageText(messageFromEvent(item.event)) || textFromEvent(item.event))}
          <CopyButton
            text={copyableMessageText(messageFromEvent(item.event)) ||
              textFromEvent(item.event)}
            class="chat-copy-action message-copy"
            label={copyLabelForMessage(messageFromEvent(item.event))}
            copiedLabel={copiedLabelForMessage(messageFromEvent(item.event))}
          />
        {/if}
      </div>
      <div class="msg-content">
        <details
          class="tool-event"
          open={viewState.isOpen(disclosureKey('tool'))}
          ontoggle={(event) =>
            viewState.setOpen(disclosureKey('tool'), event.currentTarget.open)}
        >
          <summary class="tool-event-line">
            <ToolCategoryIcon
              category={toolCategory(toolNameForEvent(item.event))}
            />
            <span class="te-fn">{toolNameForEvent(item.event)}</span>
            {#if eventPresentation.primary.length > 0}
              <ToolPrimaryLine primary={eventPresentation.primary} />
            {/if}
            {#each eventPresentation.facts as fact, index (`${fact.kind}:${index}`)}
              <span
                class="te-fact"
                class:te-fact--added={fact.variant === 'added'}
                class:te-fact--removed={fact.variant === 'removed'}
                >{fact.text}</span
              >
            {/each}
            <ToolSecretsUsed uses={eventPresentation.secretsUsed} />
            <ToolRowStatus
              {status}
              label={toolStatusLabel(eventToolRow)}
              details={() => toolStatusDetails(eventToolRow)}
            />
            <ToolMedia
              items={toolRowMedia(
                eventToolRow,
                toolResultValueForEvent(item.event),
              )}
            />
          </summary>
          <ToolDetails
            tool={eventToolRow}
            open={viewState.isOpen(disclosureKey('tool'))}
            toolName={toolNameForEvent(item.event)}
            args={toolCallFromEvent(item.event)?.arguments}
            result={toolResultValueForEvent(item.event)}
            resultFailed={status === 'failed'}
            showResult={Boolean(toolResultValueForEvent(item.event))}
            viewKey={disclosureKey('tool')}
          />
        </details>
        {#if isTextToSpeechResult(item.event)}
          {@const speechArtifact = speechArtifactFromResult(item.event)}
          {#if speechArtifact}
            <AudioPlayer
              class="speech-audio-player"
              speechKey={item.event?.run_id && toolCallFromEvent(item.event)?.id
                ? `${item.event.run_id}:${toolCallFromEvent(item.event).id}`
                : ''}
              src={speechArtifact.url}
              autoplay={!viewState.readOnly &&
                speechArtifact.autoplay !== false &&
                viewState.claimAutoplay(speechArtifact.url)}
            />
          {/if}
        {/if}
        {#if eventWidget}
          <ChatWidget widget={eventWidget} />
        {/if}
        {#if eventPortal}
          <ChatPortal portal={eventPortal} />
        {/if}
      </div>
    </article>
  {:else if isTerminalEvent(item.event)}
    <p class="chat-terminal-event">
      <span>{labelForEvent(item.event)}</span>
      {#if metaForEvent(item.event)}
        <span>· {metaForEvent(item.event)}</span>
      {/if}
    </p>
  {:else if textFromEvent(item.event) || hasUserContentBlocks(messageFromEvent(item.event))}
    <article
      class:assistant={isAssistantItem(item)}
      class:user={isUserItem(item)}
      data-run-id={item.event.run_id ?? ''}
      class="msg"
    >
      <div class="msg-header">
        {#if labelForEvent(item.event)}
          <span class="msg-author">{labelForEvent(item.event)}</span>
        {/if}
        {#if formatTime(item.event.timestamp)}
          <span
            class="msg-timestamp"
            use:tooltip={() => formatMoment(item.event.timestamp)}
            >{formatTime(item.event.timestamp)}</span
          >
        {/if}
      </div>
      <div class="msg-content">
        {#if item.event.type === 'reasoning'}
          <ChatReasoning
            source={textFromEvent(item.event)}
            summary={messageFromEvent(item.event)?.reasoning_summary}
            open={isReasoningOpen(item.id)}
            durationLabel={reasoningDurationLabel({
              durationMs: messageFromEvent(item.event)?.reasoning_timing
                ?.duration_ms,
            })}
            onOpenChange={(open) => onReasoningOpenChange(item.id, open)}
          />
        {:else if hasUserContentBlocks(messageFromEvent(item.event))}
          <div class="msg-body-blocks">
            {#each userContentBlocks(messageFromEvent(item.event)) as block, blockIndex (`${item.id}-block-${blockIndex}`)}
              {@render userContentBlock(block, blockIndex)}
            {/each}
          </div>
        {:else if isUserItem(item)}
          {@render userText(textFromEvent(item.event), 'user-text')}
        {:else}
          <p class="msg-body-text">
            {@render linkifiedText(textFromEvent(item.event))}
          </p>
        {/if}
      </div>
    </article>
  {/if}
{/if}
