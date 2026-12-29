import { onDestroy } from 'svelte';
import { createChannel, updateChannel } from '$lib/api.js';
import { createDebouncedAutosave } from '$lib/autosave.js';
import { t } from '$lib/i18n.js';
import {
  CHANNEL_FORM_MODE_CREATE,
  CHANNEL_FORM_MODE_EDIT,
  buildChannelCreatePayload,
  buildChannelUpdatePayload,
  createChannelFormValues,
  restrictTelegramGrants,
} from '$lib/settingsView.js';

// A grant applies to the Agent and mail connection the operator selected.
const MAILBOX_GRANT_BINDING_FIELDS = [
  'platform',
  'agent_id',
  'token_env_var',
  'email_address',
  'email_username',
  'imap_host',
  'imap_port',
  'smtp_host',
  'smtp_port',
  'smtp_security',
];

export function createChannelForm(context, autosaveContext, loadChannelsPanel) {
  let channelFormVisible = $state(false);
  let channelFormMode = $state(CHANNEL_FORM_MODE_CREATE);
  let channelFormValues = $state(createChannelFormValues());
  let channelBusy = $state(false);
  // Local form-validation message only (e.g. "select an agent"). Operation and
  // server errors go to `context.onError` (a sticky error toast); success feedback goes
  // to `context.onToast`.
  let channelFormError = $state('');
  let channelBaseline = $state('');
  let mailboxGrantBasis = $state(null);
  let telegramGrantsBasis = $state(null);
  let telegramGrantsEdit = null;
  // Capture the basis at opt-in. A list refresh may update the saved
  // configuration while the unsaved grant is still in the form.
  let pendingMailboxGrant = null;
  // Re-enabling after a revocation was submitted is a new grant.
  let revokingMailboxAccess = false;
  const editing = $derived(
    channelFormVisible && channelFormMode === CHANNEL_FORM_MODE_EDIT,
  );
  let creatingChannel = $derived(
    channelFormVisible && channelFormMode === CHANNEL_FORM_MODE_CREATE,
  );

  const autosave = createDebouncedAutosave({
    getSnapshot: () => channelFormValues,
    hasChanges: () =>
      editing && JSON.stringify(channelFormValues) !== channelBaseline,
    save: persistChannelForm,
  });
  const unregisterAutosave = autosaveContext.register(autosave.participant);
  $effect(() => {
    if (channelBusy || !autosave.participant.hasPending()) return;
    autosave.scheduleRun();
    return autosave.cancelPendingTimer;
  });
  onDestroy(() => {
    unregisterAutosave();
    autosave.cancelPendingTimer();
  });
  function submitChannelForm(event) {
    event.preventDefault();
    if (channelFormMode === CHANNEL_FORM_MODE_CREATE)
      return persistChannelForm();
    return autosave.participant.runSave('manual');
  }

  function clearChannelFeedback() {
    channelFormError = '';
    context.onError('');
  }

  function open(channel = null) {
    channelFormMode = channel
      ? CHANNEL_FORM_MODE_EDIT
      : CHANNEL_FORM_MODE_CREATE;
    channelFormValues = channel
      ? createChannelFormValues(channel)
      : createChannelFormValues();
    channelBaseline = channel ? JSON.stringify(channelFormValues) : '';
    mailboxGrantBasis = channel ? channel.mailbox_grant_basis : null;
    pendingMailboxGrant = null;
    telegramGrantsBasis = channel ? channel.telegram_grants_basis : null;
    telegramGrantsEdit = null;
    channelFormVisible = true;
    clearChannelFeedback();
  }

  function cancelChannelFormNow() {
    channelFormMode = CHANNEL_FORM_MODE_CREATE;
    channelFormValues = createChannelFormValues();
    channelFormVisible = false;
    clearChannelFeedback();
  }

  // An action outside the form saved the edited Channel: fields the user has
  // not touched adopt the saved values, so the next autosave cannot send the
  // old ones back.
  function rebaseChannelForm(channel) {
    if (!isEditingChannel(channel)) return;
    const baseline = JSON.parse(channelBaseline);
    const saved = createChannelFormValues(channel);
    const next = { ...channelFormValues };
    for (const [field, value] of Object.entries(saved)) {
      if (JSON.stringify(next[field]) === JSON.stringify(baseline[field]))
        next[field] = value;
    }
    if (!next.mailbox_access) pendingMailboxGrant = null;
    const sameTelegramBot =
      next.platform === saved.platform && next.agent_id === saved.agent_id;
    next.telegram_grants =
      next.platform === 'telegram' && (sameTelegramBot || telegramGrantsEdit)
        ? restrictTelegramGrants(
            next.telegram_grants,
            next.allowed_chat_ids,
            next.agent_id,
          )
        : {};
    channelFormValues = next;
    channelBaseline = JSON.stringify(saved);
    mailboxGrantBasis = channel.mailbox_grant_basis;
    telegramGrantsBasis = channel.telegram_grants_basis;
    if (
      sameTelegramBot &&
      JSON.stringify(next.telegram_grants) ===
        JSON.stringify(saved.telegram_grants)
    ) {
      telegramGrantsEdit = null;
    }
  }

  function savedValues() {
    return channelFormMode === CHANNEL_FORM_MODE_EDIT
      ? JSON.parse(channelBaseline)
      : null;
  }

  function setChannelFormField(fieldName, value) {
    // A picker can confirm its current option. Only a real platform change
    // clears the connection fields and platform-specific settings.
    if (fieldName === 'platform' && channelFormValues.platform === value)
      return;
    const bindingChanged =
      MAILBOX_GRANT_BINDING_FIELDS.includes(fieldName) &&
      channelFormValues[fieldName] !== value;
    const previous = channelFormValues;
    channelFormValues = {
      ...previous,
      [fieldName]: value,
    };
    if (fieldName === 'mailbox_access') {
      const baseline = savedValues();
      const restoringSavedGrant =
        baseline?.mailbox_access &&
        !revokingMailboxAccess &&
        MAILBOX_GRANT_BINDING_FIELDS.every(
          (field) => channelFormValues[field] === baseline[field],
        );
      pendingMailboxGrant =
        value && !restoringSavedGrant ? { basis: mailboxGrantBasis } : null;
    } else if (pendingMailboxGrant && bindingChanged) {
      pendingMailboxGrant = null;
      channelFormValues.mailbox_access = false;
    }
    if (
      (fieldName === 'platform' || fieldName === 'agent_id') &&
      previous[fieldName] !== value
    ) {
      const baseline = savedValues();
      channelFormValues.telegram_grants =
        baseline?.platform === 'telegram' &&
        channelFormValues.platform === baseline.platform &&
        channelFormValues.agent_id === baseline.agent_id
          ? restrictTelegramGrants(
              baseline.telegram_grants,
              channelFormValues.allowed_chat_ids,
              channelFormValues.agent_id,
            )
          : {};
      telegramGrantsEdit = null;
    } else if (
      channelFormValues.platform === 'telegram' &&
      (fieldName === 'telegram_grants' || fieldName === 'allowed_chat_ids')
    ) {
      channelFormValues.telegram_grants = restrictTelegramGrants(
        channelFormValues.telegram_grants,
        channelFormValues.allowed_chat_ids,
        channelFormValues.agent_id,
      );
      if (
        JSON.stringify(previous.telegram_grants) !==
        JSON.stringify(channelFormValues.telegram_grants)
      ) {
        telegramGrantsEdit = {
          basis: telegramGrantsEdit
            ? telegramGrantsEdit.basis
            : telegramGrantsBasis,
        };
      }
    }
    if (fieldName === 'platform') {
      channelFormValues.settings = {};
      channelFormValues.app_token_env_var = '';
      channelFormValues.server_url = '';
      if (value === 'whatsapp') {
        channelFormValues.token_env_var = '';
        channelFormValues.allowed_chat_ids = 'self';
      } else if (channelFormValues.allowed_chat_ids === 'self') {
        channelFormValues.allowed_chat_ids = '';
      }
    }
    clearChannelFeedback();
  }

  function isEditingChannel(channel) {
    return editing && channelFormValues.id === channel.id;
  }

  function adoptAllowedChat(channel, saved, allowedChatIds, chatId) {
    // Carry a draft across our own allowlist addition only. Another
    // change to the bot or its grants still requires a fresh review.
    if (
      isEditingChannel(channel) &&
      channel.telegram_grants_basis &&
      telegramGrantsEdit?.basis === channel.telegram_grants_basis &&
      saved.telegram_grants_basis &&
      saved.agent_id === channel.agent_id &&
      saved.token_env_var === channel.token_env_var &&
      JSON.stringify(saved.allowed_chat_ids) ===
        JSON.stringify(allowedChatIds) &&
      JSON.stringify(saved.telegram_grants ?? {}) ===
        JSON.stringify(channel.telegram_grants ?? {})
    ) {
      telegramGrantsEdit = { basis: saved.telegram_grants_basis };
    }
    const draftIds = channelFormValues.allowed_chat_ids;
    rebaseChannelForm(saved);
    // A list the user is still editing keeps their text and gains the chat.
    if (
      isEditingChannel(channel) &&
      channelFormValues.allowed_chat_ids === draftIds &&
      !draftIds.split(/[\s,]+/).includes(chatId)
    ) {
      channelFormValues = {
        ...channelFormValues,
        allowed_chat_ids: draftIds.trim()
          ? `${draftIds.trim()}, ${chatId}`
          : chatId,
      };
    }
  }

  async function persistChannelForm() {
    if (channelBusy) return false;

    if (!channelFormValues.agent_id) {
      clearChannelFeedback();
      channelFormError = t('settings.channels.agent.required');
      return false;
    }

    const creating = channelFormMode === CHANNEL_FORM_MODE_CREATE;
    const submitted = JSON.stringify(channelFormValues);
    const submittedMailboxGrant = pendingMailboxGrant;
    const submittedTelegramGrants = telegramGrantsEdit;
    if (!creating && submitted === channelBaseline) return true;
    channelBusy = true;
    clearChannelFeedback();

    try {
      if (creating) {
        await createChannel(buildChannelCreatePayload(channelFormValues));
        context.onToast({
          title: t('settings.channels.createSuccess'),
          variant: 'success',
        });
      } else {
        const payload = buildChannelUpdatePayload(
          channelFormValues,
          JSON.parse(channelBaseline),
        );
        if (Object.keys(payload).length > 1) {
          if (
            channelFormValues.platform === 'email' &&
            channelFormValues.mailbox_access &&
            (submittedMailboxGrant || payload.email?.mailbox_access === true)
          ) {
            if (!submittedMailboxGrant?.basis) {
              channelFormError = t(
                'settings.channels.email.mailbox_access.save_first',
              );
              return false;
            }
            // An explicit grant after a binding edit also applies when the
            // previously saved binding already had access.
            payload.email = { ...payload.email, mailbox_access: true };
            payload.mailbox_grant_basis = submittedMailboxGrant.basis;
          }
          if (Object.hasOwn(payload, 'telegram_grants')) {
            if (submittedTelegramGrants?.basis) {
              payload.telegram_grants_basis = submittedTelegramGrants.basis;
            } else {
              return await reloadAfterTelegramGrantsConflict();
            }
          }
          revokingMailboxAccess = payload.email?.mailbox_access === false;
          const saved = await updateChannel(payload);
          if (
            Object.hasOwn(payload, 'telegram_grants') &&
            telegramGrantsEdit &&
            telegramGrantsEdit !== submittedTelegramGrants &&
            telegramGrantsEdit.basis === submittedTelegramGrants?.basis &&
            saved?.telegram_grants_basis
          ) {
            // A newer draft of the same edit follows this successful write.
            telegramGrantsEdit = { basis: saved.telegram_grants_basis };
          }
        }
      }

      if (telegramGrantsEdit === submittedTelegramGrants) {
        telegramGrantsEdit = null;
      }
      if (pendingMailboxGrant === submittedMailboxGrant) {
        pendingMailboxGrant = null;
      }
      if (creating) {
        channelFormVisible = false;
        channelFormMode = CHANNEL_FORM_MODE_CREATE;
        channelFormValues = createChannelFormValues();
      } else {
        channelBaseline = submitted;
      }
      await loadChannelsPanel();
      return true;
    } catch (error) {
      if (error?.code === 'channel_telegram_grants_conflict') {
        return await reloadAfterTelegramGrantsConflict();
      }
      if (error?.code === 'channel_mailbox_grant_conflict') {
        // Drop only the rejected grant so the refresh reconciles it to the
        // saved value and autosave cannot retry it with the new basis.
        channelFormValues.mailbox_access =
          JSON.parse(channelBaseline).mailbox_access;
        pendingMailboxGrant = null;
        context.onError(t('settings.channels.email.mailbox_access.conflict'));
        await loadChannelsPanel();
      } else {
        context.onError(`${t('settings.saveError')} ${error.message}`);
      }
      return false;
    } finally {
      revokingMailboxAccess = false;
      channelBusy = false;
    }
  }

  async function reloadAfterTelegramGrantsConflict(
    channelId = channelFormValues.id,
  ) {
    if (isEditingChannel({ id: channelId })) {
      channelFormValues.telegram_grants =
        JSON.parse(channelBaseline).telegram_grants;
      telegramGrantsEdit = null;
    }
    context.onError(t('settings.channels.telegram.grants.conflict'));
    await loadChannelsPanel();
    return false;
  }

  return {
    get mode() {
      return channelFormMode;
    },
    get creating() {
      return creatingChannel;
    },
    get editing() {
      return editing;
    },
    get values() {
      return channelFormValues;
    },
    get busy() {
      return channelBusy;
    },
    get error() {
      return channelFormError;
    },
    get mailboxGrantAvailable() {
      return mailboxGrantBasis !== null;
    },
    get telegramGrantsBasis() {
      return telegramGrantsBasis;
    },
    participant: autosave.participant,
    open,
    close: cancelChannelFormNow,
    clearFeedback: clearChannelFeedback,
    setField: setChannelFormField,
    isEditing: isEditingChannel,
    rebase: rebaseChannelForm,
    submit: submitChannelForm,
    adoptAllowedChat,
    reloadAfterTelegramGrantsConflict,
  };
}
