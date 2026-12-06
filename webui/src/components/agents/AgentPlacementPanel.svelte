<script>
  // The Placement of an existing Agent in the identity header's meta line:
  // a small segmented control (In chat, Helper, Private) and, for a Private
  // Agent, its owner. Why an option is unavailable is part of the "?".
  // Placement saves on its own, outside the autosaved form, after pending
  // edits settle. A Helper's callers are edited in `AgentUsedBy.svelte`.
  import { t } from '$lib/i18n.js';
  import {
    agentProfileParams,
    useAgentProfileBinding,
  } from '$lib/agentProfileBinding.js';
  import { updateAgent } from '$lib/api.js';
  import { useAutosaveContext } from '$lib/autosave.js';
  import {
    agentPlacement,
    isChatAgent,
    privateAgents,
  } from '$lib/agentPlacement.js';
  import { subagentAllowedAgents } from '$lib/agentForm.js';
  import Dropdown from '../Dropdown.svelte';
  import ConfirmDialog from '../ui/ConfirmDialog.svelte';
  import InfoHint from '../ui/InfoHint.svelte';
  import SegmentedControl from '../ui/SegmentedControl.svelte';

  let { agent, agents = [], onChanged = async () => {} } = $props();
  const profileBinding = useAgentProfileBinding();
  const autosave = useAutosaveContext();
  let saving = $state(false);
  let error = $state('');
  let pending = $state(null);
  let placement = $derived(agentPlacement(agent));
  let owners = $derived(
    agents.filter(
      (candidate) => candidate.id !== agent.id && isChatAgent(candidate),
    ),
  );
  let ownerOptions = $derived(
    owners.map((owner) => ({ value: owner.id, label: owner.name || owner.id })),
  );
  let restriction = $derived(
    privateAgents(agents, agent.id).length
      ? t('agents.placement.hasPrivateAgents')
      : isChatAgent(agent) && agents.filter(isChatAgent).length < 2
        ? t('agents.placement.lastChatAgent')
        : '',
  );
  let options = $derived([
    {
      value: 'chat',
      label: t('agents.placement.chat'),
      tooltip: t('agents.placement.chatHelp'),
    },
    {
      value: 'helper',
      label: t('agents.placement.helper'),
      tooltip: t('agents.placement.helperHelp'),
      disabled: Boolean(restriction),
    },
    {
      value: 'private',
      label: t('agents.placement.privateShort'),
      tooltip: t('agents.placement.privateHelp'),
      disabled: Boolean(restriction) || owners.length === 0,
    },
  ]);
  let help = $derived(
    [
      placement.orphaned
        ? t('agents.placement.orphanedHelp')
        : placement.kind === 'chat'
          ? t('agents.placement.chatHelp')
          : placement.kind === 'helper'
            ? t('agents.placement.helperHelp')
            : t('agents.placement.privateHelp'),
      restriction,
    ]
      .filter(Boolean)
      .join('\n\n'),
  );
  let holders = $derived(
    agents.filter(
      (candidate) =>
        candidate.id !== agent.id &&
        subagentAllowedAgents(candidate.tools).includes(agent.id),
    ),
  );
  function errorText(failure) {
    switch (failure?.details?.data?.reason) {
      case 'owner_invalid':
        return t('agents.placement.ownerInvalid');
      case 'has_private_agents':
        return t('agents.placement.hasPrivateAgents');
      case 'last_chat_agent':
        return t('agents.placement.lastChatAgent');
      default:
        return failure?.message || t('agents.saveError');
    }
  }
  async function savePlacement(next) {
    saving = true;
    error = '';
    try {
      await updateAgent({
        id: agent.id,
        ...agentProfileParams(profileBinding, agent.id),
        placement: next,
      });
      await onChanged();
    } catch (failure) {
      error = errorText(failure);
    } finally {
      saving = false;
    }
  }
  function losingHolders(next) {
    const groupIds = new Set([
      next.owner_id,
      ...privateAgents(agents, next.owner_id).map((member) => member.id),
    ]);
    return holders.filter((holder) => !groupIds.has(holder.id));
  }

  function choose(next) {
    if (saving) return;
    return autosave.requestTransition(() => {
      if (next.kind === 'private' && losingHolders(next).length) pending = next;
      else return savePlacement(next);
    });
  }
  function chooseKind(kind) {
    if (kind === placement.kind) return;
    choose(kind === 'private' ? { kind, owner_id: owners[0]?.id } : { kind });
  }
</script>

<span class="agent-placement">
  <SegmentedControl
    id="agent-placement"
    size="sm"
    ariaLabel={t('agents.placement.title')}
    value={placement.kind}
    {options}
    disabled={saving}
    onChange={chooseKind}
  />
  {#if placement.kind === 'private'}
    <span class="agent-placement__owner">
      <span>{t('agents.placement.ownerShort')}</span>
      <Dropdown
        id="agent-placement-owner"
        ariaLabel={t('agents.placement.owner')}
        value={placement.owner_id}
        options={ownerOptions}
        placeholder={placement.orphaned ? t('agents.placement.orphaned') : ''}
        disabled={saving}
        triggerClass="agent-identity__pill"
        onValueChange={(owner_id) => choose({ kind: 'private', owner_id })}
      />
    </span>
  {/if}
  <InfoHint text={help} />
  {#if error}
    <span class="cfg-error agent-placement__error" role="alert">{error}</span>
  {/if}
</span>
{#if pending}
  <ConfirmDialog
    title={t('agents.placement.privateConfirmTitle', {
      name: agent.name || agent.id,
      owner:
        owners.find((owner) => owner.id === pending.owner_id)?.name ||
        pending.owner_id,
    })}
    body={t('agents.placement.privateConfirm', {
      holders: losingHolders(pending)
        .map((holder) => holder.name || holder.id)
        .join(', '),
    })}
    confirmLabel={t('common.confirm')}
    onCancel={() => (pending = null)}
    onConfirm={() => {
      const next = pending;
      pending = null;
      return savePlacement(next);
    }}
  />
{/if}
