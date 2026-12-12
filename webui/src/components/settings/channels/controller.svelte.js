import { agentDisplayOrder, agentDisplayName } from '$lib/agentPlacement.js';
import { onDestroy, onMount } from 'svelte';
import {
  createChannel,
  deleteChannel as deleteChannelRequest,
  disableChannel,
  enableChannel,
  getChannelAccess,
  grantChannelAdmin,
  listAgents,
  listChannels,
  listTools,
  revokeTelegramChat,
  setChannelMemberTools,
  revokeChannelAdmin,
  setChannelIdentity,
  updateChannel,
} from '$lib/api.js';
import { createDebouncedAutosave, useAutosaveContext } from '$lib/autosave.js';
import { t } from '$lib/i18n.js';
import {
  CHANNEL_DM_SCOPES,
  CHANNEL_FORM_MODE_CREATE,
  CHANNEL_FORM_MODE_EDIT,
  EMAIL_SMTP_SECURITIES,
  applyChannelPanelList,
  buildChannelCreatePayload,
  buildChannelUpdatePayload,
  createChannelFormValues,
  createChannelPanelState,
  getAgentItems,
  mergeChannelStatuses,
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
  let channelPanelState = $state(createChannelPanelState());
  let channelAgents = $state([]);
  let channelTools = $state([]);
  let channelPlatforms = $state([]);
  let channelFormVisible = $state(false);
  let channelFormMode = $state(CHANNEL_FORM_MODE_CREATE);
  let channelFormValues = $state(createChannelFormValues());
  let channelBusy = $state(false);
  let channelActionChannelId = $state('');
  // Local form-validation message only (e.g. "select an agent"). Operation and
  // server errors go to `context.onError` (a sticky error toast); success feedback goes
  // to `context.onToast`.
  let channelFormError = $state('');
  // The channel awaiting delete confirmation (null = dialog closed). The delete
  // only runs once the confirm dialog resolves.
  let deleteConfirmChannel = $state(null);
  let telegramDialog = $state(null);
  let lastChannelsRefreshToken = $state(null);
  let lastAgentsRefreshToken = null;
  // Agent list reads are numbered; a response older than the shown Agents is
  // dropped, also when a newer read failed.
  let channelAgentsRequested = 0;
  let channelAgentsShown = 0;
  let channelsRequested = 0;
  let disposed = false;
  let pendingExternalReload = $state(false);
  let accessRevision = 0;
  let lastPanelActive = null;

  let channelBaseline = $state('');
  let mailboxGrantBasis = $state(null);
  let telegramGrantsBasis = $state(null);
  let telegramGrantsEdit = null;
  // Capture the basis at opt-in. A list refresh may update the saved
  // configuration while the unsaved grant is still in the form.
  let pendingMailboxGrant = null;
  // Re-enabling after a revocation was submitted is a new grant.
  let revokingMailboxAccess = false;
  const autosaveContext = useAutosaveContext();
  const autosave = createDebouncedAutosave({
    getSnapshot: () => channelFormValues,
    hasChanges: () =>
      channelFormVisible &&
      channelFormMode === CHANNEL_FORM_MODE_EDIT &&
      JSON.stringify(channelFormValues) !== channelBaseline,
    save: persistChannelForm,
  });
  const unregisterAutosave = autosaveContext.register(autosave.participant);
  $effect(() => {
    if (channelBusy || !autosave.participant.hasPending()) return;
    autosave.scheduleRun();
    return autosave.cancelPendingTimer;
  });
  onDestroy(() => {
    disposed = true;
    ++channelsRequested;
    ++accessRevision;
    unregisterAutosave();
    autosave.cancelPendingTimer();
  });
  function submitChannelForm(event) {
    event.preventDefault();
    if (channelFormMode === CHANNEL_FORM_MODE_CREATE)
      return persistChannelForm();
    return autosave.participant.runSave('manual');
  }

  let channelPlatformOptions = $derived([
    ...channelPlatforms.map((platform) => ({
      value: platform.id,
      label:
        channelPlatformLabel(platform.id) === platform.id
          ? platform.label
          : channelPlatformLabel(platform.id),
    })),
    ...(channelFormValues.platform &&
    !channelPlatforms.some(
      (platform) => platform.id === channelFormValues.platform,
    )
      ? [
          {
            value: channelFormValues.platform,
            label: channelFormValues.platform,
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
    agentDisplayOrder(channelAgents).map((agent) => ({
      value: agent.id,
      label: agentDisplayName(agent, channelAgents),
    })),
  );
  let creatingChannel = $derived(
    channelFormVisible && channelFormMode === CHANNEL_FORM_MODE_CREATE,
  );
  let channelPanelBusy = $derived(
    channelBusy ||
      channelPanelState.loading ||
      channelActionChannelId.length > 0,
  );

  onMount(() => {
    void loadChannelsPanel();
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

  // Agent names and the Agent picker follow the roster at once: rereading the
  // Agents changes no form value or selection.
  $effect(() => {
    const token = context.agentsRefreshToken;
    if (lastAgentsRefreshToken === null) {
      lastAgentsRefreshToken = token;
      return;
    }
    if (token === lastAgentsRefreshToken) {
      return;
    }
    lastAgentsRefreshToken = token;
    void reloadChannelAgents();
  });

  // An open row's edit form does not hold outside changes back; only a new
  // Channel form and unsaved edits do.
  $effect(() => {
    if (
      !pendingExternalReload ||
      creatingChannel ||
      channelPanelBusy ||
      autosave.participant.hasChanges()
    ) {
      return;
    }
    pendingExternalReload = false;
    void loadChannelsPanel();
  });

  function clearChannelFeedback() {
    channelFormError = '';
    context.onError('');
  }

  function startCreateChannel() {
    return autosaveContext.requestTransition(() => startCreateChannelNow());
  }
  function startCreateChannelNow() {
    channelFormMode = CHANNEL_FORM_MODE_CREATE;
    channelFormValues = createChannelFormValues();
    mailboxGrantBasis = null;
    pendingMailboxGrant = null;
    telegramGrantsBasis = null;
    telegramGrantsEdit = null;
    channelFormVisible = true;
    clearChannelFeedback();
  }

  function startEditChannel(channel) {
    return autosaveContext.requestTransition(() =>
      startEditChannelNow(channel),
    );
  }
  function startEditChannelNow(channel) {
    channelFormMode = CHANNEL_FORM_MODE_EDIT;
    channelFormValues = createChannelFormValues(channel);
    channelBaseline = JSON.stringify(channelFormValues);
    mailboxGrantBasis = channel.mailbox_grant_basis;
    pendingMailboxGrant = null;
    telegramGrantsBasis = channel.telegram_grants_basis;
    telegramGrantsEdit = null;
    channelFormVisible = true;
    clearChannelFeedback();
    void loadChannelAccess(channel.id);
  }

  function cancelChannelForm() {
    return autosaveContext.requestTransition(() => cancelChannelFormNow());
  }
  function cancelChannelFormNow() {
    channelFormMode = CHANNEL_FORM_MODE_CREATE;
    channelFormValues = createChannelFormValues();
    channelFormVisible = false;
    clearChannelFeedback();
  }

  function openTelegramDialog(mode, channel, chat) {
    return autosaveContext.requestTransition(() => {
      if (disposed || telegramDialog) return;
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
    if (creatingChannel) cancelChannelFormNow();
    await loadChannelsPanel();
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

  function setChannelFormField(fieldName, value) {
    const bindingChanged =
      MAILBOX_GRANT_BINDING_FIELDS.includes(fieldName) &&
      channelFormValues[fieldName] !== value;
    const previous = channelFormValues;
    channelFormValues = {
      ...previous,
      [fieldName]: value,
    };
    if (fieldName === 'mailbox_access') {
      const baseline =
        channelFormMode === CHANNEL_FORM_MODE_EDIT
          ? JSON.parse(channelBaseline)
          : null;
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
      const baseline =
        channelFormMode === CHANNEL_FORM_MODE_EDIT
          ? JSON.parse(channelBaseline)
          : null;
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
      channelAgents.find((agent) => agent.id === agentId) ?? { id: agentId },
      channelAgents,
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
  function isEditingChannel(channel) {
    return (
      channelFormVisible &&
      channelFormMode === CHANNEL_FORM_MODE_EDIT &&
      channelFormValues.id === channel.id
    );
  }

  function toggleChannelDetails(channel) {
    return isEditingChannel(channel)
      ? cancelChannelForm()
      : startEditChannel(channel);
  }

  // A stray click on a row must not discard a new Channel form; the chevron
  // still switches explicitly.
  function handleChannelHeadClick(event, channel, rowBusy) {
    if (
      rowBusy ||
      creatingChannel ||
      event.target.closest('button, a, input, select, textarea') ||
      window.getSelection()?.toString()
    ) {
      return;
    }
    toggleChannelDetails(channel);
  }

  async function loadChannelsPanel() {
    if (disposed) return;
    const request = ++channelsRequested;
    channelPanelState = {
      ...channelPanelState,
      loading: true,
      error: null,
    };

    const agentsRequest = ++channelAgentsRequested;
    try {
      const [agentsResult, channelsResult] = await Promise.all([
        listAgents(),
        listChannels(),
      ]);
      if (request !== channelsRequested) return;
      showChannelAgents(agentsRequest, agentsResult);
      channelPlatforms = Array.isArray(channelsResult.platforms)
        ? channelsResult.platforms
        : [];

      const nextState = applyChannelPanelList(
        channelPanelState,
        channelsResult,
      );
      const previousById = Object.fromEntries(
        channelPanelState.channels.map((channel) => [channel.id, channel]),
      );
      channelPanelState = {
        ...nextState,
        channels: mergeChannelStatuses(
          nextState.channels,
          channelsResult.channels,
        ).map((channel) => ({
          ...channel,
          access:
            previousById[channel.id]?.platform === channel.platform
              ? (previousById[channel.id]?.access ?? channel.access)
              : channel.access,
        })),
        loading: false,
        error: null,
      };
      const editedChannel = channelPanelState.channels.find((channel) =>
        isEditingChannel(channel),
      );
      if (editedChannel) {
        rebaseChannelForm(editedChannel);
        await loadChannelAccess(editedChannel.id);
      }
      if (request !== channelsRequested) return;
      // A Channel removed elsewhere takes its open edit form with it.
      if (
        channelFormVisible &&
        channelFormMode === CHANNEL_FORM_MODE_EDIT &&
        !channelPanelState.channels.some(
          (channel) => channel.id === channelFormValues.id,
        )
      ) {
        cancelChannelFormNow();
      }
    } catch (error) {
      if (request !== channelsRequested) return;
      channelPanelState = {
        ...channelPanelState,
        loading: false,
        error: `${t('settings.loadError')} ${error.message}`,
      };
    }
  }

  async function loadChannelAccess(channelId) {
    if (disposed) return;
    const request = ++accessRevision;
    try {
      const [access, catalog] = await Promise.all([
        getChannelAccess(channelId),
        listTools(),
      ]);
      if (request !== accessRevision) return;
      channelTools = catalog.tools;
      const channel = channelPanelState.channels.find(
        (entry) => entry.id === channelId && isEditingChannel(entry),
      );
      if (!channel) return;
      channelPanelState = {
        ...channelPanelState,
        channels: mergeChannelStatuses(channelPanelState.channels, [
          { ...channel, access },
        ]),
      };
    } catch (error) {
      if (request === accessRevision)
        context.onError(`${t('settings.loadError')} ${error.message}`);
    }
  }

  async function saveChannelMemberTools(channelId, scopeId, policy) {
    ++accessRevision;
    const access = await setChannelMemberTools(channelId, scopeId, policy);
    ++accessRevision;
    const channel = channelPanelState.channels.find(
      (entry) => entry.id === channelId,
    );
    if (channel) {
      // Editors for different scopes save independently. A response contains a
      // whole projection from its own commit, so publish only its edited leaf.
      const current = channel.access;
      const memberTools =
        scopeId === null ? access.member_tools : current.member_tools;
      const savedGroup = access.groups.find(
        (group) => group.access_scope_id === scopeId,
      );
      const groups = current.groups.map((group) => {
        const policy =
          group.access_scope_id === scopeId
            ? (savedGroup?.member_tools ?? null)
            : group.member_tools;
        return {
          ...group,
          member_tools: policy,
          effective_member_tools: policy ?? memberTools,
        };
      });
      channelPanelState = {
        ...channelPanelState,
        channels: mergeChannelStatuses(channelPanelState.channels, [
          {
            ...channel,
            access: { ...current, member_tools: memberTools, groups },
          },
        ]),
      };
    }
    return access;
  }

  async function reloadChannelAgents() {
    const request = ++channelAgentsRequested;
    try {
      showChannelAgents(request, await listAgents());
    } catch {
      // The shown names stay until the next roster change or panel load.
    }
  }

  function showChannelAgents(request, result) {
    if (disposed || request < channelAgentsShown) return;
    channelAgentsShown = request;
    channelAgents = getAgentItems(result);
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
      if (channelFormMode === CHANNEL_FORM_MODE_CREATE) {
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
      if (isEditingChannel(channel)) cancelChannelFormNow();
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
    clearChannelFeedback();

    try {
      await action();
      await loadChannelsPanel();
    } catch (error) {
      if (error?.code === 'channel_telegram_grants_conflict') {
        await reloadAfterTelegramGrantsConflict(channelId);
        return;
      }
      context.onError(`${t('settings.saveError')} ${error.message}`);
    } finally {
      channelActionChannelId = '';
    }
  }
  return {
    get channelPanelState() {
      return channelPanelState;
    },
    get channelTools() {
      return channelTools;
    },
    saveChannelMemberTools,
    get channelAgents() {
      return channelAgents;
    },
    get creatingChannel() {
      return creatingChannel;
    },
    get channelFormMode() {
      return channelFormMode;
    },
    get channelFormValues() {
      return channelFormValues;
    },
    get channelBusy() {
      return channelBusy;
    },
    get mailboxGrantAvailable() {
      return mailboxGrantBasis !== null;
    },
    get telegramGrantsBasis() {
      return telegramGrantsBasis;
    },
    get channelActionChannelId() {
      return channelActionChannelId;
    },
    get channelFormError() {
      return channelFormError;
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
    participant: autosave.participant,
    get channelSettingsSchema() {
      return (
        channelPlatforms.find(
          (platform) => platform.id === channelFormValues.platform,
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
    submitChannelForm,
    startCreateChannel,
    cancelChannelForm,
    setChannelFormField,
    channelPlatformLabel,
    channelAgentName,
    channelStatusChip,
    isEditingChannel,
    toggleChannelDetails,
    handleChannelHeadClick,
    loadChannelsPanel,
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
