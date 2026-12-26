<script>
  // Used by: the Agents that may start this Helper as a Sub-Agent, as one
  // chip row at the end of the Access section. A toggle changes
  // that caller's own `subagent_allow` at once (after pending edits settle);
  // no second grant list is stored.
  import { t } from '$lib/i18n.js';
  import { updateAgent } from '$lib/api.js';
  import { useAutosaveContext } from '$lib/autosave.js';
  import { agentDisplayName, agentDisplayOrder } from '$lib/agentPlacement.js';
  import { subagentAllowedAgents } from '$lib/agentForm.js';
  import Banner from '../ui/Banner.svelte';
  import AgentSelectionGroup from './AgentSelectionGroup.svelte';

  let { agent, agents = [], onChanged = async () => {} } = $props();
  const autosave = useAutosaveContext();
  let saving = $state(false);
  let error = $state('');

  let usedBy = $derived(
    agentDisplayOrder(agents)
      .filter((candidate) => candidate.id !== agent.id)
      .map((candidate) => ({
        name: candidate.id,
        detailTitle: agentDisplayName(candidate, agents),
        allowed: subagentAllowedAgents(candidate.tools).includes(agent.id),
        locked: saving,
      })),
  );

  function toggleHolder(id, allowed) {
    if (saving) return;
    const selected = agents.find((candidate) => candidate.id === id);
    if (!selected) return;
    return autosave.requestTransition(async () => {
      if (saving) return;
      const holder = agents.find((candidate) => candidate.id === id);
      if (!holder || holder.created_at !== selected.created_at) return;
      const next = subagentAllowedAgents(holder.tools).filter(
        (name) => name !== agent.id,
      );
      if (allowed) next.push(agent.id);
      saving = true;
      error = '';
      try {
        await updateAgent({
          id,
          expected_incarnation: holder.created_at,
          subagent_allow: next,
        });
        await onChanged();
      } catch (failure) {
        error = failure?.message || t('agents.saveError');
      } finally {
        saving = false;
      }
    });
  }
</script>

<div class="cfg-rows agents-view__used-by">
  <AgentSelectionGroup
    layout="chips"
    title={t('agents.usedBy.title')}
    titleId="agent-used-by-group"
    items={usedBy}
    groupToggle={false}
    contentId="agent-used-by"
    toggleLabel={(name) => t('agents.access.toggleAgent', { name })}
    onToggle={toggleHolder}
  />
</div>
{#if error}<Banner variant="error" role="alert">{error}</Banner>{/if}
