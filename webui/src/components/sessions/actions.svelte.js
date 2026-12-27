import { tick } from 'svelte';
import { asText, sessionDeleteErrorText } from './presentation.js';
import {
  renameSession,
  setSessionCompactionPolicy,
  setSessionPinned,
  deleteSession,
} from '$lib/api.js';
import { t } from '$lib/i18n.js';
import { isImeComposing } from '$lib/keyboard.js';
import {
  compactionPolicyErrors,
  normalizeCompactionPolicy,
} from '$lib/compactionPolicy.js';
import { sessionDisplayName } from '$lib/sessionListView.js';

export function createSessionActions(context) {
  let editingSessionId = $state(null);

  let editingAgentAddress = $state('');

  let editValue = $state('');

  // The name the rename field started from; saving it unchanged is no rename.
  let editInitialValue = '';

  let renameError = $state(null);

  let renameSaving = $state(false);

  let renameEditorVersion = 0;

  // Row-delete state: a transient error surfaced when a delete is refused (for
  // example a busy session, #4) and an in-flight guard against double-clicks.
  let actionError = $state(null);

  let deleting = $state(false);

  // The session awaiting delete confirmation (null = dialog closed). The delete
  // only runs once the confirm dialog resolves.
  let deleteConfirmSession = $state(null);

  // Whether the confirmed delete skips the Archive.
  let deletePermanently = $state(false);

  let policySession = $state(null);

  let policyUsesOverride = $state(false);

  let policyDraft = $state(null);

  let policySaving = $state(false);

  let policyError = $state(null);

  const SESSION_TITLE_MAX_LENGTH = 200;
  // JavaScript's \s would also discard U+FEFF. Count code points after joining.
  // eslint-disable-next-line no-control-regex -- Python's str.split() includes four extra separators.
  const titleWords = /[^\p{White_Space}\u001c-\u001f]+/gu;
  const titleTooLong = $derived(
    [...(editValue.match(titleWords) ?? []).join(' ')].length >
      SESSION_TITLE_MAX_LENGTH,
  );

  // Enter inline-rename for a row. Seeds the field with the name the row
  // shows, so the user edits it; a Session without any name yet (listed as
  // "New Session") starts empty.
  const startRename = (session) => {
    context.closeMenu();
    renameEditorVersion += 1;
    editingSessionId = session.id;
    editingAgentAddress = session.agent_address || asText(context.agentId);
    const named =
      session.title ||
      session.auto_title ||
      (session.platform && session.platform_conv_id);
    editValue = named ? sessionDisplayName(session) : '';
    editInitialValue = editValue;
    renameError = null;
  };

  const cancelRename = () => {
    renameEditorVersion += 1;
    editingSessionId = null;
    editingAgentAddress = '';
    editValue = '';
    editInitialValue = '';
    renameError = null;
  };

  const submitRename = async () => {
    const sessionId = editingSessionId;
    const targetAgentId = editingAgentAddress || asText(context.agentId);
    if (!sessionId || !targetAgentId || renameSaving) {
      return;
    }
    // An untouched automatic name stays automatic instead of becoming the
    // Session's own title.
    if (editValue === editInitialValue) {
      cancelRename();
      return;
    }
    if (titleTooLong) return;

    renameSaving = true;
    renameError = null;
    actionError = null;
    const editorVersion = renameEditorVersion;
    try {
      await renameSession(targetAgentId, sessionId, editValue);
      if (editorVersion === renameEditorVersion) cancelRename();
      // Re-fetch so the row reflects the server-normalized title (and the
      // fallback label when the name was cleared).
      await context.loadSessions();
    } catch (error) {
      const message = error.message || t('sessions.rename_error');
      if (editorVersion === renameEditorVersion) renameError = message;
      else actionError = message;
    } finally {
      renameSaving = false;
    }
  };

  const togglePin = async (session) => {
    context.closeMenu();
    actionError = null;
    try {
      await setSessionPinned(
        session.agent_address || asText(context.agentId),
        session.id,
        !session.pinned_at,
      );
      await context.loadSessions();
    } catch (error) {
      actionError = error.message || t('sessions.pinError');
    }
  };

  // Delete a session from the row menu: it moves to the Archive, or with the
  // dialog's permanent option is deleted right away. The shared ConfirmDialog
  // guards the click (#3); for a channel-bound session the body also notes it
  // will resume empty on the next inbound message (#5a). The server returns
  // where to land, which ChatView uses to navigate if it was viewing the
  // removed session.
  const requestDelete = (session) => {
    context.closeMenu();
    const targetAgentId = asText(context.agentId);
    if (!targetAgentId || deleting) {
      return;
    }
    deletePermanently = false;
    deleteConfirmSession = session;
  };

  const startPolicyEdit = (session) => {
    context.closeMenu();
    policySession = session;
    policyUsesOverride = Boolean(session.compaction_policy_override);
    policyDraft = normalizeCompactionPolicy(
      session.compaction_policy_override ?? session.compaction_policy_effective,
    );
    policyError = null;
  };

  const closePolicyEdit = () => {
    if (policySaving) return;
    policySession = null;
    policyDraft = null;
    policyError = null;
  };

  const savePolicy = async () => {
    const targetAgentId =
      policySession?.agent_address || asText(context.agentId);
    if (!targetAgentId || !policySession || policySaving) return;
    if (policyUsesOverride && compactionPolicyErrors(policyDraft)) return;
    policySaving = true;
    policyError = null;
    try {
      const sessionId = policySession.id;
      const result = await setSessionCompactionPolicy(
        targetAgentId,
        sessionId,
        policyUsesOverride ? normalizeCompactionPolicy(policyDraft) : null,
      );
      context.onCompactionPolicyChange(
        targetAgentId,
        sessionId,
        result?.effective,
      );
      policySession = null;
      policyDraft = null;
      await context.loadSessions();
    } catch (error) {
      policyError = error.message || t('sessions.compactionSaveError');
    } finally {
      policySaving = false;
    }
  };

  // The confirm dialog names the pending Session in its question; the body
  // reflects whether it is channel-bound.
  let deleteConfirmTitle = $derived.by(() => {
    const session = deleteConfirmSession;
    if (!session) {
      return '';
    }
    const name = session.display_name || sessionDisplayName(session);
    return deletePermanently
      ? t('sessions.delete_permanent_confirm_title', { name })
      : t('sessions.delete_confirm_title', { name });
  });

  let deleteConfirmMessage = $derived.by(() => {
    const session = deleteConfirmSession;
    if (!session) {
      return '';
    }
    if (deletePermanently) {
      return session.is_channel_session
        ? t('sessions.delete_permanent_confirm_channel')
        : t('sessions.delete_permanent_confirm');
    }
    return session.is_channel_session
      ? t('sessions.delete_confirm_channel')
      : t('sessions.delete_confirm');
  });

  const cancelDelete = () => {
    deleteConfirmSession = null;
  };

  const confirmDelete = async () => {
    const session = deleteConfirmSession;
    const permanent = deletePermanently;
    deleteConfirmSession = null;
    const targetAgentId = session?.agent_address || asText(context.agentId);
    if (!session || !targetAgentId || deleting) {
      return;
    }

    deleting = true;
    actionError = null;
    let focusIntent;
    try {
      // Let the closed confirmation restore focus before this action owns it.
      await tick();
      focusIntent = context.onSessionDeleteStarted?.({
        sessionId: session.id,
        agentAddress: targetAgentId,
      });
      const result = await deleteSession(targetAgentId, session.id, {
        permanent,
      });
      const deleted = {
        deletedSessionId: session.id,
        nextSessionId: asText(result?.next_session_id),
        agentAddress: targetAgentId,
      };
      const completion = focusIntent
        ? context.onSessionDeleted?.(deleted, {
            focusAfterLoad: focusIntent.focusAfterLoad,
          })
        : context.onSessionDeleted?.(deleted);
      // Re-fetch so the deleted row disappears immediately, without waiting for
      // the resource_changed round-trip.
      await Promise.all([completion, context.loadSessions()]);
    } catch (error) {
      actionError = sessionDeleteErrorText(error);
    } finally {
      focusIntent?.release();
      deleting = false;
    }
  };

  const handleRenameKeydown = (event) => {
    if (isImeComposing(event)) {
      return;
    }
    if (event.key === 'Enter') {
      event.preventDefault();
      submitRename();
    } else if (event.key === 'Escape') {
      event.preventDefault();
      cancelRename();
    }
  };
  return {
    togglePin,
    get editingSessionId() {
      return editingSessionId;
    },
    set editingSessionId(value) {
      editingSessionId = value;
    },
    get editingAgentAddress() {
      return editingAgentAddress;
    },
    set editingAgentAddress(value) {
      editingAgentAddress = value;
    },
    get editValue() {
      return editValue;
    },
    set editValue(value) {
      editValue = value;
    },
    get renameError() {
      return titleTooLong
        ? t('sessions.renameTooLong', { max: SESSION_TITLE_MAX_LENGTH })
        : renameError;
    },
    set renameError(value) {
      renameError = value;
    },
    get renameSaving() {
      return renameSaving;
    },
    set renameSaving(value) {
      renameSaving = value;
    },
    get actionError() {
      return actionError;
    },
    set actionError(value) {
      actionError = value;
    },
    get deleteConfirmSession() {
      return deleteConfirmSession;
    },
    set deleteConfirmSession(value) {
      deleteConfirmSession = value;
    },
    get deletePermanently() {
      return deletePermanently;
    },
    set deletePermanently(value) {
      deletePermanently = value;
    },
    get policySession() {
      return policySession;
    },
    set policySession(value) {
      policySession = value;
    },
    get policyUsesOverride() {
      return policyUsesOverride;
    },
    set policyUsesOverride(value) {
      policyUsesOverride = value;
    },
    get policyDraft() {
      return policyDraft;
    },
    set policyDraft(value) {
      policyDraft = value;
    },
    get policySaving() {
      return policySaving;
    },
    set policySaving(value) {
      policySaving = value;
    },
    get policyError() {
      return policyError;
    },
    set policyError(value) {
      policyError = value;
    },
    get startRename() {
      return startRename;
    },
    get cancelRename() {
      return cancelRename;
    },
    get submitRename() {
      return submitRename;
    },
    get requestDelete() {
      return requestDelete;
    },
    get startPolicyEdit() {
      return startPolicyEdit;
    },
    get closePolicyEdit() {
      return closePolicyEdit;
    },
    get savePolicy() {
      return savePolicy;
    },
    get deleteConfirmTitle() {
      return deleteConfirmTitle;
    },
    get deleteConfirmMessage() {
      return deleteConfirmMessage;
    },
    get cancelDelete() {
      return cancelDelete;
    },
    get confirmDelete() {
      return confirmDelete;
    },
    get handleRenameKeydown() {
      return handleRenameKeydown;
    },
  };
}
