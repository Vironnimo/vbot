<script>
  import { tooltip } from '$lib/tooltip.js';
  import ContributionSurface from './extensions/ContributionSurface.svelte';
  import FileAutocomplete from './FileAutocomplete.svelte';
  import ModelAutocomplete from './ModelAutocomplete.svelte';
  import SkillAutocomplete from './SkillAutocomplete.svelte';
  import Banner from './ui/Banner.svelte';
  import Button from './ui/Button.svelte';
  import CopyButton from './ui/CopyButton.svelte';
  import { t } from '$lib/i18n.js';
  import { getContext, onDestroy, tick, untrack } from 'svelte';
  import { flushComposerMemory } from '$lib/composerMemory.js';
  import { createComposerInput } from './composer/input.svelte.js';
  import { imagePreviewUrl } from '$lib/mediaUrls.js';
  import { namesKnownCommand } from '$lib/chatState/submissions.js';
  import ContextUsageRing from './chat/ContextUsageRing.svelte';
  import AttachmentHoverPreview from './chat/AttachmentHoverPreview.svelte';
  import { createComposerMedia } from './composer/media.svelte.js';
  import { isAndroidAccessor } from '$lib/clientIdentity.js';
  import { createComposerPicker } from './composer/picker.svelte.js';
  import { createComposerSubmission } from './composer/submission.svelte.js';
  import ComposerWidgetStates from './composer/ComposerWidgetStates.svelte';
  import './composer/composer.css';

  const captures = getContext('quickChatCaptures');
  const ephemeralDraft = getContext('quickChatEphemeralDraft');
  let {
    disabled = false,
    receiveAndroidShares = false,
    isRunning = false,
    cancelling = false,
    availableSkills = [],
    contextUsage = null,
    providerLimits = null,
    compactionState = 'unavailable',
    compactionSubmitting = false,
    onForceCompaction = null,
    contextWindow = null,
    // The displayed Session's effective Compaction Policy (null while unknown).
    compactionPolicy = null,
    usage = null,
    sessionUsage = null,
    runUsage = null,
    // The Session's last measured streaming rate and first-token latency.
    outputSpeed = null,
    outputLatency = null,
    draftKey: sharedDraftKey = '',
    // The text of an empty field; by default it names the pickers.
    placeholder = captures ? t('chat.ownedMessagePlaceholder') : '',
    widgetSessionKey = null,
    historyKey: sharedHistoryKey = '',
    focusRequest = 0,
    // Resolves true when the message was accepted, false otherwise. A send
    // that created the Session of an unsaved draft resolves `{ draftKey }`,
    // the key the composer continues in.
    onSendMessage,
    onPreviewMessage = null,
    getUIContext = null,
    onCancelRun = () => {},
    // Known work of this Session that outlives its Run (a running Sub-Agent
    // or background command, or a waiting Session): Stop all stays offered
    // after the Run ended.
    backgroundWorkRunning = false,
    stoppingAll = false,
    onStopAll = () => {},
    onTranscriptionError,
    onListFiles = null,
    onListFilesForSubmit = null,
    onLoadModelCatalog = null,
    // Opens the Secret form; a bare `/secret` calls it instead of sending.
    onOpenSecretForm = null,
    uiContext = {},
    // A row under the input box (the Session settings pickers). It places
    // Add file and the context ring; without a footer both sit in the box.
    footer,
  } = $props();
  // An Ephemeral Session keeps using the popup's private draft after the
  // first send and never reads or appends to the Agent's shared history.
  const draftKey = $derived(ephemeralDraft?.() || sharedDraftKey);
  const historyKey = $derived(ephemeralDraft?.() ? '' : sharedHistoryKey);
  const media = createComposerMedia({
    get draftKey() {
      return draftKey;
    },
    get onTranscriptionError() {
      return onTranscriptionError;
    },
    get disabled() {
      return disabled;
    },
    get insertTranscript() {
      return input.insertTranscript;
    },
  });
  const hasAttachments = $derived(
    media.pendingAttachments.length > 0 || captures?.pending.length > 0,
  );
  const queuesMessage = $derived(
    isRunning &&
      !namesKnownCommand(input.content, availableSkills, hasAttachments),
  );
  const picker = createComposerPicker({
    get availableSkills() {
      return availableSkills;
    },
    get content() {
      return input.content;
    },
    set content(value) {
      input.content = value;
    },
    get inputElement() {
      return input.element;
    },
    get onListFiles() {
      return onListFiles;
    },
    get onLoadModelCatalog() {
      return onLoadModelCatalog;
    },
    get resizeInput() {
      return input.resizeInput;
    },
    get noteContentEdited() {
      return input.noteContentEdited;
    },
    get executeImmediateCommand() {
      return executeImmediateCommand;
    },
  });

  const input = createComposerInput({
    picker,
    media,
    captures,
    get disabled() {
      return disabled;
    },
    get focusRequest() {
      return focusRequest;
    },
    get draftKey() {
      return draftKey;
    },
    get historyKey() {
      return historyKey;
    },
    submit: () => submission.submit(),
    noteDraftEdit: (key) => submission.noteDraftEdit(key),
  });
  const submission = createComposerSubmission({
    media,
    picker,
    captures,
    get disabled() {
      return disabled;
    },
    get content() {
      return input.content;
    },
    set content(value) {
      input.replaceSubmittedText(value);
    },
    get selectedFiles() {
      return input.selectedFiles;
    },
    get inputOrigin() {
      return input.inputOrigin;
    },
    set inputOrigin(value) {
      input.inputOrigin = value;
    },
    get draftKey() {
      return draftKey;
    },
    get widgetSessionKey() {
      return widgetSessionKey ?? draftKey;
    },
    get historyKey() {
      return historyKey;
    },
    get onListFiles() {
      return onListFiles;
    },
    get onListFilesForSubmit() {
      return onListFilesForSubmit;
    },
    get getUIContext() {
      return getUIContext;
    },
    get onPreviewMessage() {
      return onPreviewMessage;
    },
    get onSendMessage() {
      return onSendMessage;
    },
    get onOpenSecretForm() {
      return onOpenSecretForm;
    },
    get recalled() {
      return input.recalled;
    },
    resetInputHistory: input.resetInputHistory,
    refreshDraft: input.refreshDraft,
  });

  // A phone's field is too narrow for the full sentence.
  const pickerPlaceholder = $derived(
    input.width > 0 && input.width < 220
      ? t('chat.composerPlaceholderShort')
      : t('chat.composerPlaceholder'),
  );
  // Why Send is unavailable right now. A disabled composer (no Agent, History
  // loading) explains itself, so it gives no reason here.
  const hasContent = $derived(Boolean(input.content.trim()) || hasAttachments);
  let sendDisabledReason = $derived(
    disabled
      ? ''
      : submission.inFlight
        ? t('chat.sendUnavailableSending')
        : media.hasUploadingAttachments
          ? t('chat.sendUnavailableUploading')
          : media.voiceBusy || media.isRecording || media.retryRecording
            ? t('chat.sendUnavailableVoice')
            : !hasContent
              ? t('chat.sendUnavailableEmpty')
              : '',
  );

  // Move this area's draft to another Agent's draft (the footer's Agent
  // picker): its text and attachments follow, after what that draft holds.
  export function moveDraft(fromKey, toKey) {
    submission.moveDraft(fromKey, toKey, { merge: true });
  }

  onDestroy(() => {
    submission.destroy();
    media.destroy(submission.inFlight);
    // Leaving the Chat tab tears this component down; make sure the latest
    // debounced draft reaches durable storage before it goes.
    flushComposerMemory();
  });

  // A new file listing (another draft Project) replaces the cached list.
  let lastListFiles = untrack(() => onListFiles);
  $effect(() => {
    const listFiles = onListFiles;
    if (listFiles === lastListFiles) {
      return;
    }
    lastListFiles = listFiles;
    untrack(() => picker.resetFileCandidates());
  });

  // A reload fires `beforeunload` while this component is still mounted; flush so
  // an in-progress draft survives it. The listener is removed on unmount.
  $effect(() => {
    if (typeof window === 'undefined') {
      return;
    }
    const handleBeforeUnload = () => flushComposerMemory();
    window.addEventListener('beforeunload', handleBeforeUnload);
    return () => window.removeEventListener('beforeunload', handleBeforeUnload);
  });

  // Only the active main Chat receives a share, never a hidden or embedded
  // composer. Append to the live draft even while browsing input history.
  $effect(() => {
    if (
      !receiveAndroidShares ||
      !isAndroidAccessor() ||
      !draftKey ||
      disabled ||
      submission.inFlight ||
      media.voiceBusy ||
      media.isRecording
    )
      return;
    function receive({ detail }) {
      const { text = '', files = [] } = detail ?? {};
      if (
        typeof text !== 'string' ||
        !Array.isArray(files) ||
        !files.every((file) => file instanceof File) ||
        (!text && !files.length)
      )
        return;

      input.appendShare(text);
      void media.addFiles(files);
      void tick().then(input.resizeInput);
    }
    // The WebView checks this identity again after reading shared files. A
    // change of conversation during a transfer must not redirect that share.
    const target = Symbol();
    window.addEventListener('vbot-android-share', receive);
    window.vbotAndroidTarget = target;
    window.vbotAndroidReady = true;
    return () => {
      window.removeEventListener('vbot-android-share', receive);
      if (window.vbotAndroidTarget === target) {
        delete window.vbotAndroidReady;
        delete window.vbotAndroidTarget;
      }
    };
  });

  // A no-argument built-in command runs the instant it is chosen from the `/`
  // popup — no second Enter is needed. Replace the partial token with the
  // canonical command before using the regular guarded submit path so failures
  // leave a retryable draft and successful admission clears it normally.
  const executeImmediateCommand = (skill) => {
    const normalizedName = String(skill.name).replace(/^\/+/, '');
    if (!normalizedName) {
      return;
    }
    const command = `/${normalizedName}`;
    submission.submitCommand(command);
  };

  // A model chosen from the /model argument popup is submitted immediately —
  // no second Enter is needed. The option's canonical value (including any
  // connection/account suffix) becomes the /model argument through the regular
  // guarded submit path so failures leave a retryable draft.
  const selectModel = (option) => {
    if (!picker.triggerContext || !option?.value) {
      return;
    }

    const command = `/model ${option.value}`;
    submission.submitCommand(command);
  };
  async function updateContributionDraft(text, insert = false) {
    if (disabled || submission.inFlight || media.voiceBusy || media.isRecording)
      throw new Error(t('chat.sendUnavailableSending'));
    if (typeof text !== 'string' || text.length > 1000000)
      throw new TypeError(
        'Draft text must be a string of at most 1000000 characters',
      );
    const capturedKey = draftKey;
    const start = input.element?.selectionStart ?? input.content.length;
    const end = input.element?.selectionEnd ?? start;
    input.content = insert
      ? input.content.slice(0, start) + text + input.content.slice(end)
      : text;
    input.inputOrigin = '';
    input.noteContentEdited();
    picker.triggerContext = null;
    await tick();
    if (draftKey === capturedKey) {
      input.resizeInput();
      input.element?.focus();
    }
    return {};
  }
  const contributionContext = $derived({
    ...uiContext,
    run_active: isRunning,
    has_draft: Boolean(input.content),
  });
  const contributionCommands = {
    'composer.insert': ({ text }) => updateContributionDraft(text, true),
    'composer.replace': ({ text }) => updateContributionDraft(text),
    'composer.clear': () => updateContributionDraft(''),
    'draft.insert': ({ text }) => updateContributionDraft(text, true),
    'draft.replace': ({ text }) => updateContributionDraft(text),
    'draft.clear': () => updateContributionDraft(''),
    'chat.cancel': () => (isRunning && !cancelling ? onCancelRun() : undefined),
  };
</script>

{#snippet usageContribution()}
  <ContextUsageRing
    {providerLimits}
    {contextUsage}
    {contextWindow}
    {usage}
    {sessionUsage}
    {runUsage}
    {compactionPolicy}
    {onForceCompaction}
    {compactionState}
    {compactionSubmitting}
    {outputSpeed}
    {outputLatency}
    {disabled}
  />
{/snippet}

{#snippet microphoneContribution()}
  <span class="tooltip-anchor" use:tooltip={media.microphoneLabel}>
    <Button
      variant="tertiary"
      icon
      class={media.isRecording ? 'btn-icon--active' : ''}
      disabled={disabled || media.voiceBusy || media.retryRecording}
      loading={media.voiceBusy}
      ariaLabel={media.microphoneLabel}
      onClick={media.handleMicrophoneClick}
    >
      <svg viewBox="0 0 16 16" width="14" height="14" aria-hidden="true">
        <path d="M8 2a2 2 0 0 1 2 2v4a2 2 0 1 1-4 0V4a2 2 0 0 1 2-2z" />
        <path d="M4 7v1a4 4 0 0 0 8 0V7M8 12v2M6 14h4" />
      </svg>
    </Button>
  </span>
{/snippet}

{#snippet attachmentContribution()}
  <Button
    variant="tertiary"
    icon
    class="composer-attach"
    {disabled}
    ariaLabel={t('chat.attachment.addFile')}
    tooltip={t('chat.attachment.addFile')}
    onClick={media.handleFilePickerClick}
  >
    <svg viewBox="0 0 16 16" width="14" height="14" aria-hidden="true">
      <path d="M8 3v10M3 8h10" />
    </svg>
  </Button>
{/snippet}

{#snippet stopContribution()}
  {#if isRunning}
    <!-- Run-level cancel stays offered for the whole Run, also beside Send,
         which queues. It is deliberately independent of the composer
         `disabled` state so a Run stays cancellable even while the input is
         locked. Once the Run ended, work it left behind offers Stop all. -->
    <Button
      variant="danger"
      icon
      class="composer-stop composer-stop-run"
      disabled={cancelling}
      disabledReason={cancelling ? t('cancel.cancelling') : ''}
      ariaLabel={cancelling ? t('cancel.cancelling') : t('chat.cancelRun')}
      tooltip={{
        title: t('chat.cancelRun'),
        text: t('chat.cancelRunHint'),
      }}
      onClick={onCancelRun}
    >
      <svg viewBox="0 0 14 14" width="13" height="13" aria-hidden="true">
        <rect
          x="3.5"
          y="3.5"
          width="7"
          height="7"
          rx="1"
          fill="currentColor"
          stroke="none"
        />
      </svg>
    </Button>
  {:else if backgroundWorkRunning}
    <Button
      variant="danger"
      icon
      class="composer-stop composer-stop-all"
      loading={stoppingAll}
      ariaLabel={t('chat.stopAll')}
      tooltip={{ title: t('chat.stopAll'), text: t('chat.stopAllHint') }}
      onClick={onStopAll}
    >
      <svg viewBox="0 0 14 14" width="13" height="13" aria-hidden="true">
        <rect
          x="1.5"
          y="1.5"
          width="7"
          height="7"
          rx="1"
          fill="currentColor"
          stroke="none"
          opacity="0.5"
        />
        <rect
          x="5.5"
          y="5.5"
          width="7"
          height="7"
          rx="1"
          fill="currentColor"
          stroke="none"
        />
      </svg>
    </Button>
  {/if}
{/snippet}

{#snippet sendContribution()}
  <!-- While a stop control is offered, Send joins it only with something to
       send; otherwise its idle place stays, so the row does not shift. -->
  {#if hasContent || !(isRunning || backgroundWorkRunning)}
    <Button
      type="submit"
      variant="primary"
      icon
      disabled={disabled || Boolean(sendDisabledReason)}
      disabledReason={sendDisabledReason}
      ariaLabel={queuesMessage ? t('chat.queueMessage') : t('chat.sendMessage')}
      tooltip={queuesMessage
        ? { title: t('chat.queueMessage'), text: t('chat.queueMessageHint') }
        : { title: t('chat.sendMessage'), text: t('chat.sendMessageHint') }}
    >
      <svg viewBox="0 0 14 14" width="13" height="13" aria-hidden="true">
        <path d="M12 7L2 2l2 5-2 5 10-5z" fill="currentColor" stroke="none" />
      </svg>
    </Button>
  {/if}
{/snippet}

{#if submission.displacedFailure}
  <Banner variant="error" role="alert">
    <span>{submission.displacedFailure.message}</span>
    <CopyButton
      text={submission.displacedFailure.content}
      label={t('chat.copyUserMessage')}
      copiedLabel={t('chat.userMessageCopied')}
    />
  </Banner>
{:else if submission.error}
  <Banner variant="error" role="alert">
    <span>{submission.error} {t('chat.draftRetained')}</span>
    <Button
      variant="tertiary"
      disabled={disabled || Boolean(sendDisabledReason)}
      onClick={() => submission.submit()}>{t('common.retry')}</Button
    >
  </Banner>
{/if}

{#if media.retryRecording}
  <Banner variant="warn" role="status">
    <span
      >{media.recordingOutcomeUnknown
        ? t('chat.voice.recordingUnknown')
        : t('chat.voice.recordingRetained')}</span
    >
    <Button variant="tertiary" onClick={() => media.transcribeRecording(true)}
      >{t('common.retry')}</Button
    >
    <Button variant="tertiary" onClick={media.discardRecording}
      >{t('common.discard')}</Button
    >
  </Banner>
{/if}

<form
  class="input-area"
  class:drag-over={media.isDragOver}
  aria-label={t('chat.composerLabel')}
  ondragover={media.handleDragOver}
  ondragleave={media.handleDragLeave}
  ondrop={media.handleDrop}
  onsubmit={(event) => {
    event.preventDefault();
    if (captures) input.element?.focus({ preventScroll: true });
    submission.submit();
  }}
>
  <input
    bind:this={media.fileInputElement}
    class="attachment-file-input"
    type="file"
    multiple
    {disabled}
    onchange={media.handleFilePickerChange}
  />
  {#if media.attachmentToastMessage}
    <div class="composer-toast" role="status" aria-live="polite">
      <p class="composer-toast-title">{t('errors.appError')}</p>
      <p class="composer-toast-message">{media.attachmentToastMessage}</p>
    </div>
  {/if}
  {#if picker.showSkillAutocomplete}
    <SkillAutocomplete
      bind:this={picker.autocompleteElement}
      skills={picker.autocompleteItems}
      query={picker.autocompleteQuery}
      marker={picker.triggerContext.marker}
      activeIndex={picker.activeSkillIndex}
      onSelect={picker.selectSkill}
      onHover={picker.moveActiveIndex}
    />
  {/if}
  {#if picker.showFileAutocomplete}
    <FileAutocomplete
      bind:this={picker.fileAutocompleteElement}
      candidates={picker.fileRows}
      truncated={picker.fileRowsTruncated}
      loading={picker.fileRowsLoading}
      activeIndex={picker.activeSkillIndex}
      onSelect={picker.selectFile}
      onHover={picker.moveActiveIndex}
    />
  {/if}
  {#if picker.showModelAutocomplete}
    <ModelAutocomplete
      bind:this={picker.modelAutocompleteElement}
      options={picker.modelOptions}
      query={picker.autocompleteQuery}
      loading={picker.modelCatalogLoading}
      footerLabel={picker.modelFilterFooter}
      onFooterAction={() => (picker.showAllModels = !picker.showAllModels)}
      activeIndex={picker.activeSkillIndex}
      onSelect={selectModel}
      onHover={picker.moveActiveIndex}
    />
  {/if}
  <!-- Speech progress shows in the placeholder and on the microphone; this
       region only announces it. -->
  <div class="composer-voice-status" role="status" aria-atomic="true">
    {media.voiceBusy ? media.voiceStatus : ''}
  </div>
  <div
    class="input-wrap"
    role="group"
    aria-label={t('chat.composerArea')}
    use:input.focusInputFromWrapAction
  >
    <div class="msg-input-field">
      {#if picker.commandArgumentHint}
        <!-- What may follow the typed command, greyed behind the caret. -->
        <div class="msg-input-ghost" aria-hidden="true">
          <span class="msg-input-ghost__typed"
            >{picker.commandArgumentHint.typed}</span
          ><span class="msg-input-ghost__hint"
            >{picker.commandArgumentHint.hint}</span
          >
        </div>
      {/if}
      <textarea
        bind:this={input.element}
        bind:clientWidth={input.width}
        bind:value={input.content}
        class="msg-input"
        {disabled}
        aria-label={t('chat.composerLabel')}
        oninput={input.handleInput}
        onkeydown={input.handleKeydown}
        onpaste={media.handlePaste}
        onclick={input.handleSelection}
        onkeyup={input.handleSelection}
        placeholder={media.voiceBusy
          ? media.voiceStatus
          : placeholder || pickerPlaceholder}
        rows="1"></textarea>
    </div>
    <ContributionSurface
      surface="chat.composer.context"
      context={contributionContext}
      commands={contributionCommands}
      builtins={footer
        ? []
        : [
            {
              id: 'core:composer.usage',
              title: t('chat.contextRingLabel'),
              order: 10,
              render: usageContribution,
            },
          ]}
    />
    <div class="input-btns">
      <ContributionSurface
        surface="chat.composer.actions"
        context={contributionContext}
        commands={contributionCommands}
        builtins={[
          {
            id: 'core:composer.microphone',
            title: media.microphoneLabel,
            order: 10,
            render: microphoneContribution,
          },
          ...(footer
            ? []
            : [
                {
                  id: 'core:composer.attachment',
                  title: t('chat.attachment.addFile'),
                  order: 20,
                  render: attachmentContribution,
                },
              ]),
          {
            id: 'core:composer.stop',
            title: t('chat.cancelRun'),
            order: 90,
            render: stopContribution,
          },
          {
            id: 'core:composer.send',
            title: t('chat.sendMessage'),
            order: 100,
            render: sendContribution,
          },
        ]}
      />
    </div>
  </div>
  {#if media.pendingAttachments.length > 0 || input.selectedFiles.length > 0}
    <div class="attachment-tray" aria-label={t('chat.attachment.preview')}>
      {#each input.selectedFiles as file (file)}
        <div class="attachment-item" data-file-mention={file.path}>
          <span class="attachment-file-icon" aria-hidden="true">@</span>
          <div class="attachment-meta">
            <span
              class="attachment-name"
              use:tooltip={{ text: file.path, whenTruncated: true }}
              >{file.path}</span
            >
            <span
              class="attachment-status"
              use:tooltip={{
                text: file.root || t('chat.fileMention.label'),
                whenTruncated: true,
              }}
            >
              {file.root || t('chat.fileMention.label')}
            </span>
          </div>
          <button
            type="button"
            class="attachment-remove"
            aria-label={t('chat.fileMention.keepText', { name: file.path })}
            use:tooltip={t('chat.fileMention.keepText', { name: file.path })}
            onclick={() => input.keepFileAsText(file.path)}
          >
            <svg viewBox="0 0 16 16" aria-hidden="true">
              <path d="M4 4l8 8M12 4l-8 8" />
            </svg>
          </button>
        </div>
      {/each}
      {#each media.pendingAttachments as attachment, index (attachment.local_id)}
        <div
          class="attachment-item"
          class:attachment-item-image={media.hasImageMediaType(
            attachment.media_type,
          )}
        >
          {#if media.hasImageMediaType(attachment.media_type)}
            <button
              type="button"
              class="attachment-thumb-trigger"
              aria-label={t('chat.attachment.preview')}
            >
              <img
                src={imagePreviewUrl(attachment.preview_url)}
                alt={attachment.filename}
                class="attachment-thumb"
              />
              <AttachmentHoverPreview src={attachment.preview_url} />
            </button>
          {:else}
            <span class="attachment-file-icon" aria-hidden="true">
              <svg viewBox="0 0 16 16">
                <path
                  d="M4 1h5l3 3v10a1 1 0 0 1-1 1H4a1 1 0 0 1-1-1V2a1 1 0 0 1 1-1zm4 1v2h2"
                />
              </svg>
            </span>
          {/if}
          <div class="attachment-meta">
            <span
              class="attachment-name"
              use:tooltip={{ text: attachment.filename, whenTruncated: true }}
              >{attachment.filename}</span
            >
            {#if attachment.retryAvailable}
              <Button
                variant="tertiary"
                tooltip={attachment.error}
                onClick={() => media.uploadFile(attachment.local_id, true)}
              >
                {t('chat.attachment.retryUpload')}
              </Button>
            {:else if attachment.uploading}
              <span class="attachment-status">
                {t('chat.attachment.uploading')}
              </span>
            {:else if !media.hasImageMediaType(attachment.media_type)}
              <span class="attachment-status">
                {t('chat.attachment.fileLabel')}
              </span>
            {/if}
          </div>
          <button
            type="button"
            class="attachment-remove"
            aria-label={t('chat.attachment.removeNamed', {
              name: attachment.filename,
            })}
            use:tooltip={t('chat.attachment.remove')}
            onclick={() => media._removeAttachment(index)}
          >
            <svg viewBox="0 0 16 16" aria-hidden="true">
              <path d="M4 4l8 8M12 4l-8 8" />
            </svg>
          </button>
        </div>
      {/each}
    </div>
  {/if}
  <ComposerWidgetStates sessionKey={widgetSessionKey ?? draftKey} />
  {#if footer}
    <div class="composer-footer">
      {@render footer({
        usage: usageContribution,
        attachment: attachmentContribution,
        context: contributionContext,
        commands: contributionCommands,
      })}
    </div>
  {/if}
</form>
