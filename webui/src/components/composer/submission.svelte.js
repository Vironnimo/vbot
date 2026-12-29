import {
  clearDraft,
  getDraft,
  getDraftFiles,
  pushHistory,
  sameDraftFiles,
  setDraft,
  subscribeComposerAgentRenames,
} from '$lib/composerMemory.js';
import {
  extractMentionTokens,
  resolveMentionFiles,
  retainedFileSelections,
} from '$lib/fileMentions.js';
import { isBareSecretCommand } from '$lib/agentSecrets.js';
import { t } from '$lib/i18n.js';
import { pendingWidgetStates } from '$lib/widgetStates.svelte.js';

// A picked path belongs to the directory that offered it. A restored or
// retargeted draft has to confirm that directory again, even if the same
// relative path exists at its new location.
function resolveDraftFiles(snapshot) {
  const {
    selectedFiles,
    mentionTokens,
    fileCandidates,
    listedEntries,
    listFiles,
  } = snapshot;
  function checkRoot(root) {
    const changed = selectedFiles.find(
      (file) => file.root && file.root !== root,
    );
    if (changed)
      throw new Error(
        t('chat.fileMention.changedFolder', { name: changed.path }),
      );
  }
  // A Project can be repointed without replacing the mounted picker.
  // A cached match cannot verify a selection at the time of this send.
  return resolveMentionFiles(mentionTokens, {
    files: selectedFiles.length ? null : fileCandidates,
    listedEntries: selectedFiles.length ? null : listedEntries,
    listFiles,
    checkRoot,
    selectedPaths: selectedFiles.map((file) => file.path),
  });
}

// Snapshot a submission before asynchronous lookups, then consume only its admitted draft.
export function createComposerSubmission(context) {
  const { media, picker, captures } = context;
  let inFlight = $state(false);
  let failedDraft = $state.raw(null);
  let pendingSnapshot = null;
  let destroyed = false;
  const unsubscribeAgentRenames = subscribeComposerAgentRenames((rename) => {
    if (pendingSnapshot) {
      const moved = rename.key(pendingSnapshot.draftKey);
      if (
        pendingSnapshot.historyKey === rename.fromAgent &&
        (!pendingSnapshot.draftKey?.startsWith(`${rename.fromAgent}::`) ||
          moved !== pendingSnapshot.draftKey)
      )
        pendingSnapshot.historyKey = rename.toAgent;
      pendingSnapshot.draftKey = moved;
    }
    if (failedDraft) {
      failedDraft = {
        ...failedDraft,
        key: rename.key(failedDraft.key),
      };
    }
  });

  function displaced(snapshot) {
    return Boolean(
      snapshot.preview &&
      !snapshot.recalled &&
      snapshot.content &&
      getDraft(snapshot.draftKey) !== snapshot.content,
    );
  }

  function recordFailure(snapshot, error) {
    failedDraft = {
      key: snapshot.draftKey,
      content: snapshot.content,
      // The composer may already contain the user's next message. Keep
      // the rejected text separately, without replacing that newer draft.
      displaced: displaced(snapshot),
      selectedFiles: snapshot.selectedFiles,
      attachments: snapshot.attachments.map((entry) => entry.source),
      captures: snapshot.captures,
      message: String(error?.message ?? error),
    };
  }

  const createSubmitSnapshot = () => ({
    content: context.content,
    recalled: context.recalled,
    trimmedContent: context.content.trim(),
    inputOrigin: context.inputOrigin,
    draftKey: context.draftKey,
    historyKey: context.historyKey,
    mentionTokens: extractMentionTokens(context.content),
    selectedFiles: context.selectedFiles,
    fileCandidates:
      picker.fileCandidates === null ? null : Array.from(picker.fileCandidates),
    listedEntries: picker.listedEntries(),
    listFiles: context.onListFilesForSubmit ?? context.onListFiles,
    sendMessage: context.onSendMessage,
    // The changed widget states of the Session this draft writes to, which
    // the send attaches; the controller marks them sent once accepted.
    widgetStates: pendingWidgetStates(context.widgetSessionKey),
    captures: captures?.pending ?? [],
    attachments: media.pendingAttachments.map((attachment) => ({
      source: attachment,
      attachment_id: attachment.attachment_id,
      filename: attachment.filename,
      media_type: attachment.media_type,
    })),
  });

  const submitBlocked = (snapshot) =>
    context.disabled ||
    inFlight ||
    media.hasUploadingAttachments ||
    media.voiceBusy ||
    media.retryRecording ||
    media.isRecording ||
    (!snapshot.trimmedContent &&
      snapshot.attachments.length === 0 &&
      snapshot.captures.length === 0);

  const submit = async (snapshot = createSubmitSnapshot()) => {
    if (submitBlocked(snapshot)) {
      return;
    }
    if (
      snapshot.attachments.length === 0 &&
      snapshot.captures.length === 0 &&
      isBareSecretCommand(snapshot.content) &&
      typeof context.onOpenSecretForm === 'function'
    ) {
      openSecretForm(snapshot);
      return;
    }

    failedDraft = null;
    try {
      // Capture the visible UI at the click, before asynchronous file lookup.
      // A closing or retired source refuses the send and leaves its draft.
      snapshot.uiContext = $state.snapshot(context.getUIContext?.());
    } catch (error) {
      recordFailure(snapshot, error);
      return;
    }
    inFlight = true;
    pendingSnapshot = snapshot;
    let accepted = false;
    try {
      // Preview the same content before file lookup and admission. Native
      // captures require approval and upload before they can be shown.
      if (!snapshot.captures.length && context.onPreviewMessage) {
        snapshot.outgoingContent = outgoingMessage(
          snapshot,
          snapshot.attachments,
        );
        snapshot.preview = context.onPreviewMessage(snapshot.outgoingContent);
        // Clear only the visible input. Its saved draft and attachments
        // remain available for refusal, retry, or a switch to another Session.
        if (snapshot.preview && !snapshot.recalled) {
          context.content = '';
          context.inputOrigin = '';
          picker.triggerContext = null;
          context.resetInputHistory();
        }
      }
      // The native popup must still be visible to request approval. A user
      // can switch back to work while a file mention is being resolved.
      if (snapshot.captures.length) await captures.approve(snapshot.captures);
      const fileMentions =
        snapshot.mentionTokens.length === 0
          ? []
          : await resolveDraftFiles(snapshot);
      const missing = snapshot.selectedFiles.find(
        (file) => !fileMentions.includes(file.path),
      );
      if (missing)
        throw new Error(
          t('chat.fileMention.unconfirmed', { name: missing.path }),
        );
      accepted = await finishSubmit(snapshot, fileMentions);
      // A failed settings flush can stop a send without throwing. The
      // existing error explains why, but the displaced input still needs Copy.
      if (!accepted && displaced(snapshot))
        recordFailure(snapshot, t('chat.sendError'));
    } catch (error) {
      recordFailure(snapshot, error);
    } finally {
      if (!accepted && snapshot.preview && !snapshot.recalled && !destroyed)
        context.refreshDraft(snapshot.draftKey, snapshot);
      snapshot.preview?.finish();
      inFlight = false;
      pendingSnapshot = null;
      if (destroyed) {
        media.finishDetachedSubmission();
        unsubscribeAgentRenames();
      }
    }
  };

  function outgoingMessage(snapshot, attachments) {
    if (attachments.length === 0) {
      return snapshot.content;
    }
    const contentBlocks = attachments
      .filter((attachment) => attachment.attachment_id)
      .flatMap((attachment) => {
        if (media.hasMediaMediaType(attachment.media_type)) {
          return [
            {
              type: 'media',
              attachment_id: attachment.attachment_id,
              filename: attachment.filename,
              media_type: attachment.media_type,
              ...(attachment.quick_chat
                ? { quick_chat: attachment.quick_chat }
                : {}),
            },
          ];
        }

        const fileBlock = {
          type: 'file',
          attachment_id: attachment.attachment_id,
          filename: attachment.filename,
          media_type: attachment.media_type,
        };

        return [fileBlock];
      });

    if (snapshot.trimmedContent) {
      contentBlocks.unshift({
        type: 'text',
        text: snapshot.trimmedContent,
      });
    }

    if (contentBlocks.length === 0) {
      return false;
    }
    return contentBlocks;
  }

  const finishSubmit = async (snapshot, fileMentions) => {
    const expectedFileRoot = snapshot.selectedFiles.find(
      (file) => file.root,
    )?.root;
    const sendOptionCandidates = {
      ...(snapshot.preview ? { pendingMessage: snapshot.preview.item } : {}),
      ...(snapshot.uiContext ? { uiContext: snapshot.uiContext } : {}),
      ...(snapshot.inputOrigin ? { inputOrigin: snapshot.inputOrigin } : {}),
      ...(fileMentions.length > 0 ? { fileMentions } : {}),
      ...(expectedFileRoot ? { expectedFileRoot } : {}),
      ...(snapshot.widgetStates.length > 0
        ? { widgetStates: snapshot.widgetStates }
        : {}),
    };
    const sendOptions =
      Object.keys(sendOptionCandidates).length > 0
        ? sendOptionCandidates
        : null;

    const attachments = snapshot.captures.length
      ? [...snapshot.attachments, ...(await captures.upload(snapshot.captures))]
      : snapshot.attachments;
    const outgoingContent =
      snapshot.outgoingContent ?? outgoingMessage(snapshot, attachments);
    if (!outgoingContent) return false;

    if (typeof snapshot.sendMessage !== 'function') {
      return false;
    }

    const result = sendOptions
      ? await snapshot.sendMessage(outgoingContent, sendOptions)
      : await snapshot.sendMessage(outgoingContent);
    const continuedDraftKey =
      typeof result?.draftKey === 'string' ? result.draftKey : '';
    if (result !== true && !continuedDraftKey) {
      return false;
    }

    // Only successful admission makes this a sent-history entry. A failed RPC
    // leaves both the draft and its recall history untouched.
    pushHistory(result?.historyKey ?? snapshot.historyKey, snapshot.content);

    const submittedAttachmentSources = snapshot.attachments.map(
      (attachment) => attachment.source,
    );
    const submittedAttachmentsStillPresent = media
      .attachmentsForScope(media.attachmentScopeForDraftKey(snapshot.draftKey))
      .filter((attachment) => submittedAttachmentSources.includes(attachment));
    for (const attachment of submittedAttachmentsStillPresent) {
      media.safeRevokeObjectUrl(attachment.preview_url);
    }
    media.updateAttachmentsForDraftKey(snapshot.draftKey, (attachments) =>
      attachments.filter(
        (attachment) => !submittedAttachmentSources.includes(attachment),
      ),
    );

    consumeInput(snapshot);
    if (continuedDraftKey && continuedDraftKey !== snapshot.draftKey) {
      moveDraft(snapshot.draftKey, continuedDraftKey);
    }
    if (snapshot.captures.length) await captures.sent(snapshot.captures);
    return true;
  };

  // What a draft holds (text, attachments, uploads still running) moves to
  // `toKey`. A send that created the draft's Session moves what was added
  // meanwhile, as it would have stayed in a Session's composer, unless the
  // Session already holds its own. A draft moved to another Agent (`merge`)
  // adds its text and attachments after what that Agent's draft holds.
  const moveDraft = (fromKey, toKey, { merge = false } = {}) => {
    if (!fromKey || !toKey || fromKey === toKey) {
      return;
    }
    const movedText = getDraft(fromKey);
    const keptText = getDraft(toKey);
    if (movedText && (merge || !keptText)) {
      const text = keptText ? `${keptText}\n\n${movedText}` : movedText;
      const files = [...getDraftFiles(toKey), ...getDraftFiles(fromKey)];
      setDraft(toKey, text, retainedFileSelections(text, files));
      clearDraft(fromKey);
    }
    const fromScope = media.attachmentScopeForDraftKey(fromKey);
    const movedAttachments = media.attachmentsForScope(fromScope);
    if (
      movedAttachments.length > 0 &&
      (merge ||
        media.attachmentsForScope(media.attachmentScopeForDraftKey(toKey))
          .length === 0)
    ) {
      media.updateAttachmentsForDraftKey(toKey, (attachments) => [
        ...attachments,
        ...movedAttachments,
      ]);
      media.updateAttachmentsForDraftKey(fromKey, (attachments) =>
        attachments.filter(
          (attachment) => !movedAttachments.includes(attachment),
        ),
      );
    }
    // A composer already showing the Session shows what moved there; one
    // that has not switched yet loads it when it does.
    context.refreshDraft(toKey);
  };

  // A recalled entry belongs to a separate editing slot, even if its text
  // matches the live draft. Clearing the draft notifies listeners immediately.
  function consumeInput(snapshot) {
    // A preview freed the input for another message, even an identical one.
    if (snapshot.draftEdited) return;
    const stillShown =
      context.draftKey === snapshot.draftKey &&
      context.recalled === snapshot.recalled &&
      context.content === snapshot.content &&
      sameDraftFiles(context.selectedFiles, snapshot.selectedFiles);
    if (
      !snapshot.recalled &&
      getDraft(snapshot.draftKey) === snapshot.content &&
      sameDraftFiles(getDraftFiles(snapshot.draftKey), snapshot.selectedFiles)
    ) {
      clearDraft(snapshot.draftKey);
    }
    if (stillShown) {
      context.content = '';
      context.inputOrigin = '';
      picker.triggerContext = null;
      picker.activeSkillIndex = 0;
      media.isDragOver = false;
      context.resetInputHistory();
    }
  }

  // A bare `/secret` opens the Secret form instead of being sent; the form
  // takes the value, so the command leaves the composer and its history.
  const openSecretForm = (snapshot) => {
    consumeInput(snapshot);
    context.onOpenSecretForm();
  };

  function submitCommand(command) {
    const snapshot = {
      ...createSubmitSnapshot(),
      content: command,
      trimmedContent: command,
      inputOrigin: '',
      mentionTokens: [],
      selectedFiles: [],
      attachments: [],
      captures: [],
      widgetStates: [],
    };
    if (submitBlocked(snapshot)) return;
    context.content = command;
    if (!snapshot.recalled) {
      setDraft(context.draftKey, command);
      context.resetInputHistory();
    }
    context.inputOrigin = '';
    picker.triggerContext = null;
    picker.activeSkillIndex = 0;
    picker._triggerClosed = true;
    media.isDragOver = false;
    void submit(snapshot);
  }

  return {
    noteDraftEdit(key) {
      if (
        pendingSnapshot?.preview &&
        !pendingSnapshot.recalled &&
        pendingSnapshot.draftKey === key
      )
        pendingSnapshot.draftEdited = true;
    },
    destroy() {
      destroyed = true;
      if (!pendingSnapshot) unsubscribeAgentRenames();
    },
    get displacedFailure() {
      return failedDraft?.displaced &&
        failedDraft.key === context.draftKey &&
        failedDraft.content !== context.content
        ? failedDraft
        : null;
    },
    get error() {
      if (
        !failedDraft ||
        failedDraft.key !== context.draftKey ||
        failedDraft.content !== context.content ||
        !sameDraftFiles(failedDraft.selectedFiles, context.selectedFiles) ||
        (captures &&
          (failedDraft.captures.length !== captures.pending.length ||
            failedDraft.captures.some(
              (entry, index) => captures.pending[index] !== entry,
            )))
      )
        return '';
      const attachments = media.pendingAttachments;
      return failedDraft.attachments.length === attachments.length &&
        failedDraft.attachments.every(
          (source, index) => source === attachments[index],
        )
        ? failedDraft.message
        : '';
    },
    get inFlight() {
      return inFlight;
    },
    submit,
    submitCommand,
    moveDraft,
  };
}
