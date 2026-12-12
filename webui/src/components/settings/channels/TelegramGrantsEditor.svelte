<script>
  import { t } from '$lib/i18n.js';
  import { parseAllowedChatIds } from '$lib/settingsView.js';
  import Dropdown from '../../Dropdown.svelte';
  import Button from '../../ui/Button.svelte';
  import Checkbox from '../../ui/Checkbox.svelte';
  import DisclosureRow from '../../ui/DisclosureRow.svelte';

  let {
    agentOptions,
    mainAgentId,
    allowedChatIds,
    names = {},
    grants,
    available,
    basis,
    disabled,
    onChange,
  } = $props();

  let candidate = $state(null);
  let chatIds = $derived(parseAllowedChatIds(allowedChatIds));
  let addOptions = $derived(
    agentOptions.filter(
      ({ value }) => value !== mainAgentId && !Object.hasOwn(grants, value),
    ),
  );
  let agentNames = $derived(
    Object.fromEntries(agentOptions.map(({ value, label }) => [value, label])),
  );

  $effect(() => {
    if (!candidate) return;
    if (
      !available ||
      candidate.basis !== basis ||
      candidate.mainAgentId !== mainAgentId ||
      !addOptions.some(({ value }) => value === candidate.agentId)
    ) {
      candidate = null;
      return;
    }
    const remaining = candidate.chats.filter((chatId) =>
      chatIds.includes(chatId),
    );
    if (remaining.length !== candidate.chats.length)
      candidate.chats = remaining;
  });

  function confirmCandidate() {
    const { agentId, chats } = candidate;
    candidate = null;
    setAgentChats(agentId, chats);
  }

  function setAgentChats(agentId, chats) {
    const next = { ...grants, [agentId]: chats };
    if (!chats.length) delete next[agentId];
    onChange(next);
  }
</script>

{#snippet chatChoices(agent, selected, setChats)}
  {#each chatIds as chatId (chatId)}
    {@const chat = Object.hasOwn(names, chatId) ? names[chatId] : chatId}
    <Checkbox
      variant="chip"
      checked={selected.includes(chatId)}
      ariaLabel={t('settings.channels.telegram.grants.chat', {
        agent,
        chatId: chat,
      })}
      {disabled}
      onChange={(checked) =>
        setChats(
          checked
            ? [...selected, chatId]
            : selected.filter((id) => id !== chatId),
        )}
    >
      <bdi>{chat}</bdi>
    </Checkbox>
  {/each}
{/snippet}

<DisclosureRow
  label={t('settings.channels.telegram.grants')}
  help={t('settings.channels.telegram.grants.description')}
  summary={t('settings.telegram.additionalAgents', {
    count: Object.keys(grants).length,
  })}
>
  <div class="s-group__rows s-channel-settings">
    <div class="s-row">
      <div class="s-row-info">
        <span class="s-row-label"
          >{t('settings.channels.telegram.grants.select')}</span
        >
      </div>
      <div class="s-row-control">
        <Dropdown
          id="channel-telegram-add-agent"
          value={candidate?.agentId ?? ''}
          options={addOptions}
          placeholder={!available
            ? t('settings.channels.telegram.grants.saveFirst')
            : !chatIds.length
              ? t('settings.channels.telegram.grants.noChats')
              : !addOptions.length
                ? t('settings.channels.telegram.grants.noAgents')
                : t('settings.channels.agent.placeholder')}
          ariaLabel={t('settings.channels.telegram.grants.select')}
          disabled={disabled ||
            !available ||
            !mainAgentId ||
            !chatIds.length ||
            !addOptions.length}
          triggerClass="settings-view__dropdown"
          listClass="settings-view__thinking-list"
          onValueChange={(agentId) => {
            candidate = { agentId, chats: chatIds, basis, mainAgentId };
          }}
        />
      </div>
    </div>

    {#if candidate}
      <div class="s-row">
        <div class="s-row-info">
          <span class="s-row-label"
            >{t('settings.channels.telegram.grants.selectChats')}</span
          >
        </div>
        <div class="s-row-control telegram-grant-controls">
          {@render chatChoices(
            agentNames[candidate.agentId],
            candidate.chats,
            (chats) => {
              candidate.chats = chats;
            },
          )}
          <Button
            variant="secondary"
            disabled={disabled || !candidate.chats.length}
            onClick={confirmCandidate}
          >
            {t('settings.channels.telegram.grants.add')}
          </Button>
          <Button
            variant="tertiary"
            {disabled}
            onClick={() => (candidate = null)}
          >
            {t('common.cancel')}
          </Button>
        </div>
      </div>
    {/if}

    {#each Object.entries(grants) as [agentId, grantedChatIds] (agentId)}
      {@const agent = Object.hasOwn(agentNames, agentId)
        ? agentNames[agentId]
        : agentId}
      <div class="s-row">
        <div class="s-row-info">
          <span class="s-row-label">{agent}</span>
        </div>
        <div class="s-row-control telegram-grant-controls">
          {@render chatChoices(agent, grantedChatIds, (chats) =>
            setAgentChats(agentId, chats),
          )}
          <Button
            variant="tertiary"
            ariaLabel={t('settings.channels.telegram.grants.remove', { agent })}
            {disabled}
            onClick={() => setAgentChats(agentId, [])}
          >
            {t('common.remove')}
          </Button>
        </div>
      </div>
    {/each}
  </div>
</DisclosureRow>

<style>
  .telegram-grant-controls {
    flex-wrap: wrap;
    gap: 6px;
  }
</style>
