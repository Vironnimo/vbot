import { agentDisplayOrder, agentDisplayName } from '$lib/agentPlacement.js';
import { onMount } from 'svelte';
import {
  deleteChannel as deleteChannelRequest,
  disableChannel,
  enableChannel,
  grantChannelAdmin,
  revokeTelegramChat,
  revokeChannelAdmin,
  setChannelIdentity,
  updateChannel,
} from '$lib/api.js';
import { useAutosaveContext } from '$lib/autosave.js';
import { t } from '$lib/i18n.js';
import { CHANNEL_DM_SCOPES, EMAIL_SMTP_SECURITIES } from '$lib/settingsView.js';

import { createChannelForm } from './form.svelte.js';
import { createChannelList } from './list.svelte.js';

// A Channel platform's display name; an unknown platform shows its id.
export function channelPlatformLabel(platformId) {
  switch (platformId) {
    case 'telegram':
      return t('settings.channels.platform.telegram');
    case 'discord':
      return t('settings.channels.platform.discord');
    case 'slack':
      return t('settings.channels.platform.slack');
    case 'mattermost':
      return t('settings.channels.platform.mattermost');
    case 'whatsapp':
      return t('settings.channels.platform.whatsapp');
    case 'email':
      return t('settings.channels.platform.email');
    default:
      return platformId;
  }
}

export function createChannelsSettings(context) {
  const autosaveContext = useAutosaveContext();
  const form = createChannelForm(context, autosaveContext, () =>
    channels.load(),
  );
  const channels = createChannelList(context, form);
  let channelActionChannelId = $state('');
  // The channel awaiting delete confirmation (null = dialog closed). The delete
  // only runs once the confirm dialog resolves.
  let deleteConfirmChannel = $state(null);
  let telegramDialog = $state(null);
  let lastChannelsRefreshToken = $state(null);
  let pendingExternalReload = $state(false);
  let lastPanelActive = null;

  let channelPlatformOptions = $derived([
    ...channels.platforms.map((platform) => {
      const label = channelPlatformLabel(platform.id);
      return {
        value: platform.id,
        label: label === platform.id ? platform.label : label,
      };
    }),
    ...(form.values.platform &&
    !channels.platforms.some((platform) => platform.id === form.values.platform)
      ? [
          {
            value: form.values.platform,
            label: form.values.platform,
            disabled: true,
          },
        ]
      : []),
  ]);
  let channelDmScopeOptions = $derived(
    CHANNEL_DM_SCOPES.map((scopeId) => ({
      value: scopeId,
      label: channelDmScopeLabel(scopeId),
    })),
  );
  let channelSmtpSecurityOptions = $derived(
    EMAIL_SMTP_SECURITIES.map((security) => ({
      value: security,
      label:
        security === 'ssl'
          ? t('settings.channels.email.smtp_security.ssl')
          : security === 'starttls'
            ? t('settings.channels.email.smtp_security.starttls')
            : t('settings.channels.email.smtp_security.auto'),
    })),
  );
  let channelAgentOptions = $derived(
    agentDisplayOrder(channels.agents).map((agent) => ({
      value: agent.id,
      label: agentDisplayName(agent, channels.agents),
    })),
  );
  let channelPanelBusy = $derived(
    form.busy || channels.panel.loading || channelActionChannelId.length > 0,
  );

  onMount(() => {
    void channels.load();
  });

  $effect(() => {
    const active = context.active;
    if (lastPanelActive === false && active) pendingExternalReload = true;
    lastPanelActive = active;
  });

  $effect(() => {
    const token = context.channelsRefreshToken;
    if (lastChannelsRefreshToken === null) {
      lastChannelsRefreshToken = token;
      return;
    }
    if (token === lastChannelsRefreshToken) {
      return;
    }
    lastChannelsRefreshToken = token;
    pendingExternalReload = true;
  });

  // An open row's edit form does not hold outside changes back; only a new
  // Channel form and unsaved edits do.
  $effect(() => {
    if (
      !pendingExternalReload ||
      form.creating ||
      channelPanelBusy ||
      form.participant.hasChanges()
    ) {
      return;
    }
    pendingExternalReload = false;
    void channels.load();
  });

  function startCreateChannel() {
    return autosaveContext.requestTransition(() => form.open());
  }

  function cancelChannelForm() {
    return autosaveContext.requestTransition(form.close);
  }

  function openTelegramDialog(mode, channel, chat) {
    return autosaveContext.requestTransition(() => {
      if (channels.disposed || telegramDialog) return;
      telegramDialog = {
        mode,
        channelId: channel?.id,
        chat,
        bot: channel?.telegram_username
          ? '@' + channel.telegram_username
          : channel?.id,
      };
    });
  }

  function closeTelegramDialog() {
    telegramDialog = null;
  }

  async function completeTelegramSetup() {
    closeTelegramDialog();
    if (form.creating) form.close();
    await channels.load();
  }

  async function confirmRevokeTelegramChat() {
    const { channelId, chat } = telegramDialog;
    await runChannelAction(channelId, async () => {
      await revokeTelegramChat({ id: channelId, chat_id: chat.chat_id });
      context.onToast({
        title: t('settings.telegram.revoked', { chat: chat.label }),
        variant: 'success',
      });
    });
    closeTelegramDialog();
  }

  function channelDmScopeLabel(dmScope) {
    switch (dmScope) {
      case 'main':
        return t('settings.channels.dm_scope.main');
      case 'per_peer':
        return t('settings.channels.dm_scope.per_peer');
      case 'per_account_channel_peer':
        return t('settings.channels.dm_scope.per_account_channel_peer');
      case 'per_conversation':
      default:
        return t('settings.channels.dm_scope.per_conversation');
    }
  }

  function channelAgentName(agentId) {
    return agentDisplayName(
      channels.agents.find((agent) => agent.id === agentId) ?? { id: agentId },
      channels.agents,
    );
  }

  // The one status chip in a Channel row. A disabled Channel shows none (its
  // switch already says so); an enabled one shows whether it actually runs,
  // since a saved and enabled Channel is not necessarily connected.
  function channelStatusChip(channel) {
    if (channel.failure_reason) {
      return { label: t('settings.channels.failed'), variant: 'error' };
    }
    if (!channel.enabled) {
      return null;
    }
    if (channel.running === true) {
      return { label: t('settings.channels.running'), variant: 'success' };
    }
    if (channel.running === false) {
      return { label: t('settings.channels.stopped'), variant: 'warn' };
    }
    return { label: t('common.unknown'), variant: 'neutral' };
  }

  // Expanding a Channel row opens its settings for editing; collapsing it
  // closes the form. Both go through the autosave transition, so pending
  // edits are flushed first.
  function toggleChannelDetails(channel) {
    if (form.isEditing(channel)) return cancelChannelForm();
    return autosaveContext.requestTransition(() => {
      form.open(channel);
      void channels.loadAccess(channel.id);
    });
  }

  // A stray click on a row must not discard a new Channel form; the chevron
  // still switches explicitly.
  function handleChannelHeadClick(event, channel, rowBusy) {
    if (
      rowBusy ||
      form.creating ||
      event.target.closest('button, a, input, select, textarea') ||
      window.getSelection()?.toString()
    ) {
      return;
    }
    toggleChannelDetails(channel);
  }

  async function toggleChannelEnabled(channel) {
    await runChannelAction(channel.id, async () => {
      if (channel.enabled) {
        await disableChannel(channel.id);
        context.onToast({
          title: t('settings.channels.disableSuccess'),
          variant: 'success',
        });
        return;
      }

      await enableChannel(channel.id);
      context.onToast({
        title: t('settings.channels.enableSuccess'),
        variant: 'success',
      });
    });
  }

  async function allowDeniedChat(channel, chatId) {
    await runChannelAction(channel.id, async () => {
      const allowedChatIds = Array.isArray(channel.allowed_chat_ids)
        ? channel.allowed_chat_ids.map((value) => String(value))
        : [];
      if (!allowedChatIds.includes(chatId)) {
        allowedChatIds.push(chatId);
      }

      const payload = {
        id: channel.id,
        allowed_chat_ids: allowedChatIds,
      };
      if (channel.platform === 'telegram') {
        // Check the whole displayed allowlist under the server's write lock.
        // Send only the saved grants, never the open form's draft.
        payload.telegram_grants = channel.telegram_grants ?? {};
        payload.telegram_grants_basis = channel.telegram_grants_basis;
      }
      const saved = await updateChannel(payload);
      form.adoptAllowedChat(channel, saved, allowedChatIds, chatId);
      context.onToast({
        title: t('settings.channels.denied.allowSuccess'),
        variant: 'success',
      });
    });
  }

  async function setOwnIdentity(channel, participant) {
    await runChannelAction(channel.id, async () => {
      await setChannelIdentity(channel.id, participant.user_id);
      context.onToast({
        title: t('settings.channels.access.identitySuccess'),
        variant: 'success',
      });
    });
  }

  async function toggleParticipantRole(channel, group, participant) {
    await runChannelAction(channel.id, async () => {
      if (participant.role === 'admin') {
        await revokeChannelAdmin(
          channel.id,
          group.access_scope_id,
          participant.user_id,
        );
      } else {
        await grantChannelAdmin(
          channel.id,
          group.access_scope_id,
          participant.user_id,
        );
      }
      context.onToast({
        title: t('settings.channels.access.roleSuccess'),
        variant: 'success',
      });
    });
  }

  function deniedChatLabel(entry) {
    const kindLabel =
      entry.kind === 'group'
        ? t('settings.channels.denied.group')
        : t('settings.channels.denied.direct');
    const namePart = entry.display_name ? `${entry.display_name} Â· ` : '';
    return `${namePart}${kindLabel} Â· ID ${entry.chat_id}`;
  }

  function deleteChannel(channel) {
    deleteConfirmChannel = channel;
  }

  function cancelDeleteChannel() {
    deleteConfirmChannel = null;
  }

  async function confirmDeleteChannel() {
    const channel = deleteConfirmChannel;
    deleteConfirmChannel = null;
    if (!channel) {
      return;
    }

    await runChannelAction(channel.id, async () => {
      await deleteChannelRequest(channel.id);
      // The edits of a deleted Channel have nowhere to go.
      if (form.isEditing(channel)) form.close();
      context.onToast({
        title: t('settings.channels.deleteSuccess'),
        variant: 'success',
      });
    });
  }

  async function runChannelAction(channelId, action) {
    if (channelActionChannelId.length > 0) {
      return;
    }

    channelActionChannelId = channelId;
    form.clearFeedback();

    try {
      await action();
      await channels.load();
    } catch (error) {
      if (error?.code === 'channel_telegram_grants_conflict') {
        await form.reloadAfterTelegramGrantsConflict(channelId);
        return;
      }
      context.onError(`${t('settings.saveError')} ${error.message}`);
    } finally {
      channelActionChannelId = '';
    }
  }
  return {
    get channelPanelState() {
      return channels.panel;
    },
    get channelTools() {
      return channels.tools;
    },
    saveChannelMemberTools: channels.saveMemberTools,
    get channelAgents() {
      return channels.agents;
    },
    get creatingChannel() {
      return form.creating;
    },
    get channelFormMode() {
      return form.mode;
    },
    get channelFormValues() {
      return form.values;
    },
    get channelBusy() {
      return form.busy;
    },
    get mailboxGrantAvailable() {
      return form.mailboxGrantAvailable;
    },
    get telegramGrantsBasis() {
      return form.telegramGrantsBasis;
    },
    get channelActionChannelId() {
      return channelActionChannelId;
    },
    get channelFormError() {
      return form.error;
    },
    get deleteConfirmChannel() {
      return deleteConfirmChannel;
    },
    get telegramDialog() {
      return telegramDialog;
    },
    openTelegramDialog,
    closeTelegramDialog,
    completeTelegramSetup,
    confirmRevokeTelegramChat,
    participant: form.participant,
    get channelSettingsSchema() {
      return (
        channels.platforms.find(
          (platform) => platform.id === form.values.platform,
        )?.settings_schema ?? {}
      );
    },
    get channelPlatformOptions() {
      return channelPlatformOptions;
    },
    get channelDmScopeOptions() {
      return channelDmScopeOptions;
    },
    get channelSmtpSecurityOptions() {
      return channelSmtpSecurityOptions;
    },
    get channelAgentOptions() {
      return channelAgentOptions;
    },
    get channelPanelBusy() {
      return channelPanelBusy;
    },
    submitChannelForm: form.submit,
    startCreateChannel,
    cancelChannelForm,
    setChannelFormField: form.setField,
    channelPlatformLabel,
    channelAgentName,
    channelStatusChip,
    isEditingChannel: form.isEditing,
    toggleChannelDetails,
    handleChannelHeadClick,
    loadChannelsPanel: channels.load,
    toggleChannelEnabled,
    allowDeniedChat,
    setOwnIdentity,
    toggleParticipantRole,
    deniedChatLabel,
    deleteChannel,
    cancelDeleteChannel,
    confirmDeleteChannel,
  };
}
