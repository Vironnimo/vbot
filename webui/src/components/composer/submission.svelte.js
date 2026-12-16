import {
  clearDraft,
  getDraft,
  pushHistory,
  setDraft,
  subscribeComposerAgentRenames,
} from '$lib/composerMemory.js';
import { renameAgentInKey } from '$lib/chatState/sessionState.js';
import {
  extractMentionTokens,
  resolveMentionFiles,
} from '$lib/fileMentions.js';
import { isBareSecretCommand } from '$lib/agentSecrets.js';
import { pendingWidgetStates } from '$lib/widgetStates.svelte.js';

// Snapshot a submission before asynchronous lookups, then consume only its admitted draft.
export function createComposerSubmission(context) {
  const { media, picker, captures } = context;
  let inFlight = $state(false);
  let failedDraft = $state.raw(null);
  let pendingSnapshot = null;
  let destroyed = false;
  const unsubscribeAgentRenames = subscribeComposerAgentRenames(
    (oldId, newId) => {
      if (pendingSnapshot) {
        pendingSnapshot.draftKey = renameAgentInKey(
          pendingSnapshot.draftKey,
          oldId,
          newId,
        );
        if (pendingSnapshot.historyKey === oldId)
          pendingSnapshot.historyKey = newId;
      }
      if (failedDraft) {
        failedDraft = {
          ...failedDraft,
          key: renameAgentInKey(failedDraft.key, oldId, newId),
        };
      }
    },
  );

  function recordFailure(snapshot, error) {
    failedDraft = {
      key: snapshot.draftKey,
      content: snapshot.content,
      attachments: snapshot.attachments.map((entry) => entry.source),
      captures: snapshot.captures,
      message: String(error?.message ?? error),
    };
  }

  // Which @-tokens in the outgoing text are actual files. Decided against the
  // picker's file list (fetched now if this draft never opened the picker, e.g.
  // a restored draft), then against the entries of a token's folder, so files
  // reached by browsing count too while pasted code decorators and handles
  // never expand.
  const collectFileMentions = async (snapshot) => {
    let files = snapshot.fileCandidates;
    if (files === null && typeof snapshot.listFiles === 'function') {
      try {
        const result = await snapshot.listFiles();
        files = Array.isArray(result?.files) ? result.files : [];
        if (
          context.draftKey === snapshot.draftKey &&
          context.onListFiles === snapshot.listFiles &&
          picker.fileCandidates === null
        ) {
          picker.fileCandidates = files;
          picker.fileDirectories = Array.isArray(result?.directories)
            ? result.directories
            : [];
          picker.fileListTruncated = Boolean(result?.truncated);
        }
      } catch (error) {
        if (snapshot.requiresFileScope) throw error;
        files = [];
      }
    }
    const listEntries = async (directory) => {
      const listed = snapshot.listedEntries?.(directory);
      if (listed) {
        return listed;
      }
      if (typeof snapshot.listFiles !== 'function') {
        return [];
      }
      const result = await snapshot.listFiles({ directory });
      return Array.isArray(result?.entries) ? result.entries : [];
    };
    return resolveMentionFiles(snapshot.mentionTokens, {
      files: files ?? [],
      listEntries,
    });
  };

  const createSubmitSnapshot = () => ({
    content: context.content,
    trimmedContent: context.content.trim(),
    inputOrigin: context.inputOrigin,
    draftKey: context.draftKey,
    historyKey: context.historyKey,
    mentionTokens: extractMentionTokens(context.content),
    fileCandidates:
      picker.fileCandidates === null ? null : Array.from(picker.fileCandidates),
    listedEntries: picker.listedEntries(),
    listFiles: context.onListFilesForSubmit ?? context.onListFiles,
    requiresFileScope:
      !context.onListFiles && Boolean(context.onListFilesForSubmit),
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
    try {
      // The native popup must still be visible to request approval. A user
      // can switch back to work while a file mention is being resolved.
      if (snapshot.captures.length) await captures.approve(snapshot.captures);
      const fileMentions =
        snapshot.mentionTokens.length === 0
          ? []
          : await collectFileMentions(snapshot);
      await finishSubmit(snapshot, fileMentions);
    } catch (error) {
      recordFailure(snapshot, error);
    } finally {
      inFlight = false;
      pendingSnapshot = null;
      if (destroyed) unsubscribeAgentRenames();
    }
  };

  const finishSubmit = async (snapshot, fileMentions) => {
    const sendOptionCandidates = {
      ...(snapshot.uiContext ? { uiContext: snapshot.uiContext } : {}),
      ...(snapshot.inputOrigin ? { inputOrigin: snapshot.inputOrigin } : {}),
      ...(fileMentions.length > 0 ? { fileMentions } : {}),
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
    let outgoingContent;
    if (attachments.length === 0) {
      outgoingContent = snapshot.content;
    } else {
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
      outgoingContent = contentBlocks;
    }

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

    // Typing and navigation stay available while admission is pending. Clear
    // only the exact draft snapshot that succeeded; later edits or another
    // Session's draft must survive the older request completing.
    if (getDraft(snapshot.draftKey) === snapshot.content) {
      clearDraft(snapshot.draftKey);
    }
    if (
      context.draftKey === snapshot.draftKey &&
      context.content === snapshot.content
    ) {
      context.content = '';
      context.inputOrigin = '';
      picker.triggerContext = null;
      picker.activeSkillIndex = 0;
      media.isDragOver = false;
      context.resetInputHistory();
    }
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
      setDraft(
        toKey,
        keptText
          ? `${keptText}

${movedText}`
          : movedText,
      );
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
    context.refreshMovedDraft(toKey);
  };

  // A bare `/secret` opens the Secret form instead of being sent; the form
  // takes the value, so the command leaves the composer and its history.
  const openSecretForm = (snapshot) => {
    if (getDraft(snapshot.draftKey) === snapshot.content) {
      clearDraft(snapshot.draftKey);
    }
    if (context.draftKey === snapshot.draftKey) {
      context.content = '';
      context.inputOrigin = '';
      picker.triggerContext = null;
      picker.activeSkillIndex = 0;
      context.resetInputHistory();
    }
    context.onOpenSecretForm();
  };

  function submitCommand(command) {
    const snapshot = {
      ...createSubmitSnapshot(),
      content: command,
      trimmedContent: command,
      inputOrigin: '',
      mentionTokens: [],
      attachments: [],
      captures: [],
      widgetStates: [],
    };
    if (submitBlocked(snapshot)) return;
    context.content = command;
    setDraft(context.draftKey, command);
    context.inputOrigin = '';
    picker.triggerContext = null;
    picker.activeSkillIndex = 0;
    picker._triggerClosed = true;
    media.isDragOver = false;
    context.resetInputHistory();
    void submit(snapshot);
  }

  return {
    destroy() {
      destroyed = true;
      if (!pendingSnapshot) unsubscribeAgentRenames();
    },
    get error() {
      if (
        !failedDraft ||
        failedDraft.key !== context.draftKey ||
        failedDraft.content !== context.content ||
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
