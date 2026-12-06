<script>
  // Used by: the Agents that may start this Helper as a Sub-Agent, as a
  // closed selection group under the Helper's Placement. A toggle changes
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
  let open = $state(false);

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
    return autosave.requestTransition(async () => {
      const holder = agents.find((candidate) => candidate.id === id);
      if (!holder) return;
      const next = subagentAllowedAgents(holder.tools).filter(
        (name) => name !== agent.id,
      );
      if (allowed) next.push(agent.id);
      saving = true;
      error = '';
      try {
        await updateAgent({ id, subagent_allow: next });
        await onChanged();
      } catch (failure) {
        error = failure?.message || t('agents.saveError');
      } finally {
        saving = false;
      }
    });
  }
</script>

<AgentSelectionGroup
  title={t('agents.usedBy.title')}
  titleId="agent-used-by-group"
  items={usedBy}
  groupToggle={false}
  collapsible
  {open}
  toggleId="agent-used-by-toggle"
  contentId="agent-used-by"
  onOpenChange={(next) => (open = next)}
  toggleLabel={(name) => t('agents.access.toggleAgent', { name })}
  onToggle={toggleHolder}
/>
{#if error}<Banner variant="error" role="alert">{error}</Banner>{/if}
