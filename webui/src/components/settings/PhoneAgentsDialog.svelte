<script>
  import Banner from '../ui/Banner.svelte';
  import Button from '../ui/Button.svelte';
  import EmptyState from '../ui/EmptyState.svelte';
  import Modal from '../ui/Modal.svelte';
  import StatusChip from '../ui/StatusChip.svelte';
  import { getPhoneAgents, setPhoneAgent } from '$lib/api.js';
  import {
    computerDescription,
    computerName,
    phoneControlActive,
  } from '$lib/computers.svelte.js';
  import { t } from '$lib/i18n.js';

  let { computer, agentsRefreshToken, onClose } = $props();
  let agents = $state(null);
  let changing = $state(null);
  let loadError = $state('');
  let changeError = $state('');
  let retry = $state(0);

  // A computers invalidation replaces the catalog entry. Cancel stale reads
  // while changing a grant, then reconcile with any concurrent changes.
  $effect(() => {
    if (changing) return;
    void agentsRefreshToken;
    void retry;
    const controller = new AbortController();
    void load(computer.id, controller.signal);
    return () => controller.abort();
  });

  async function load(id, signal) {
    loadError = '';
    try {
      const result = await getPhoneAgents(id, { signal });
      if (!signal.aborted) agents = result.agents;
    } catch (failure) {
      if (!signal.aborted)
        loadError = failure?.message || t('computers.phone.failed');
    }
  }

  async function change(agent) {
    if (changing) return;
    changing = agent.id;
    changeError = '';
    try {
      const result = await setPhoneAgent(computer.id, agent, !agent.allowed);
      agents = result.agents;
    } catch (failure) {
      changeError = failure?.message || t('computers.phone.changeFailed');
    } finally {
      changing = null;
    }
  }
</script>

<Modal
  title={t('computers.phone.title', { name: computerName(computer) })}
  description={t('computers.phone.help')}
  closeDisabled={Boolean(changing)}
  {onClose}
>
  {#snippet body()}
    <div class="modal-body">
      <div role="status">
        {computerDescription(computer)}
      </div>
      {#if phoneControlActive(computer)}
        <Banner variant="warn" role="alert">
          {t('computers.phone.useActive')}
        </Banner>
      {/if}
      {#if changeError}
        <Banner variant="error" role="alert">{changeError}</Banner>
      {/if}
      {#if loadError}
        <Banner variant="error" role="alert">
          {loadError}
          <Button onClick={() => retry++}>{t('common.retry')}</Button>
        </Banner>
      {:else if !agents}
        <Banner variant="neutral">{t('common.loading')}</Banner>
      {:else if agents.length === 0}
        <EmptyState
          density="compact"
          description={t('computers.phone.empty')}
        />
      {:else}
        <div class="s-group" role="list">
          {#each agents as agent (agent.id)}
            <div class="s-row s-row--compact" role="listitem">
              <div class="s-row-info">
                <span class="s-row-label">{agent.name}</span>
                <div class="s-row-desc">{agent.id}</div>
                {#if agent.allowed}
                  <StatusChip variant="success"
                    >{t('computers.phone.allowed')}</StatusChip
                  >
                {/if}
              </div>
              <div class="s-row-control">
                <Button
                  ariaLabel={agent.allowed
                    ? t('computers.phone.revokeAria', { name: agent.name })
                    : t('computers.phone.allowAria', { name: agent.name })}
                  disabled={Boolean(changing)}
                  loading={changing === agent.id}
                  onClick={() => change(agent)}
                >
                  {agent.allowed
                    ? t('computers.phone.revoke')
                    : t('computers.phone.allow')}
                </Button>
              </div>
            </div>
          {/each}
        </div>
        <div class="s-row-desc">{t('computers.phone.tools')}</div>
      {/if}
    </div>
  {/snippet}
</Modal>
