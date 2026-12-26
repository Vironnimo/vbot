import { onDestroy } from 'svelte';
import {
  getChannelAccess,
  listAgents,
  listChannels,
  listTools,
  setChannelMemberTools,
} from '$lib/api.js';
import { t } from '$lib/i18n.js';
import {
  applyChannelPanelList,
  createChannelPanelState,
  getAgentItems,
  mergeChannelStatuses,
} from '$lib/settingsView.js';

// Agent names can refresh independently. A list refresh also reconciles
// the form and the expanded Channel's access projection.
export function createChannelList(context, form) {
  let channelPanelState = $state(createChannelPanelState());
  let channelAgents = $state([]);
  let channelTools = $state([]);
  let channelPlatforms = $state([]);
  let lastAgentsRefreshToken = null;
  // Agent list reads are numbered; a response older than the shown Agents is
  // dropped, also when a newer read failed.
  let channelAgentsRequested = 0;
  let channelAgentsShown = 0;
  let channelsRequested = 0;
  let disposed = false;
  let accessRevision = 0;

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

  onDestroy(() => {
    disposed = true;
    ++channelsRequested;
    ++accessRevision;
  });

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
        form.isEditing(channel),
      );
      if (editedChannel) {
        form.rebase(editedChannel);
        await loadChannelAccess(editedChannel.id);
      }
      if (request !== channelsRequested) return;
      // A Channel removed elsewhere takes its open edit form with it.
      if (form.editing && !channelPanelState.channels.some(form.isEditing)) {
        form.close();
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
        (entry) => entry.id === channelId && form.isEditing(entry),
      );
      if (!channel) return;
      applyAccess(channel, access);
    } catch (error) {
      if (request === accessRevision)
        context.onError(`${t('settings.loadError')} ${error.message}`);
    }
  }

  function applyAccess(channel, access) {
    channelPanelState = {
      ...channelPanelState,
      channels: mergeChannelStatuses(channelPanelState.channels, [
        { ...channel, access },
      ]),
    };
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
      applyAccess(channel, { ...current, member_tools: memberTools, groups });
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

  return {
    get panel() {
      return channelPanelState;
    },
    get platforms() {
      return channelPlatforms;
    },
    get tools() {
      return channelTools;
    },
    get agents() {
      return channelAgents;
    },
    get disposed() {
      return disposed;
    },
    load: loadChannelsPanel,
    loadAccess: loadChannelAccess,
    saveMemberTools: saveChannelMemberTools,
  };
}
