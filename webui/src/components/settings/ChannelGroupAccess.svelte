<script>
  import MemberToolsEditor from './channels/MemberToolsEditor.svelte';
  import { t } from '$lib/i18n.js';
  import Button from '../ui/Button.svelte';
  import DisclosureRow from '../ui/DisclosureRow.svelte';
  import InfoHint from '../ui/InfoHint.svelte';
  import StatusChip from '../ui/StatusChip.svelte';
  let {
    channel,
    names = {},
    rowBusy,
    setOwnIdentity,
    toggleParticipantRole,
    tools = [],
    saveMemberTools,
    onError,
  } = $props();
  function displayName(id) {
    if (channel.platform !== 'telegram') return id;
    if (Object.hasOwn(names, id)) return names[id];
    return (
      channel.access?.groups
        ?.flatMap((group) => group.participants)
        .find((person) => person.user_id === id)?.display_name ?? id
    );
  }
</script>

{#snippet contents()}
  <div class="s-channel-access">
    {#if channel.platform !== 'telegram' || channel.access?.self_user_id}
      <div class="s-channel-access-heading">
        {#if channel.platform !== 'telegram'}
          <div class="s-channel-part-title">
            {t('settings.channels.access.title')}
            <InfoHint
              text={t('settings.channels.access.help')}
              ariaLabel={t('settings.channels.access.helpAria')}
            />
          </div>
        {/if}
        {#if channel.access?.self_user_id}
          <div class="s-row-desc">
            {t('settings.channels.access.identity')}:
            <bdi>{displayName(channel.access.self_user_id)}</bdi>
          </div>
        {/if}
      </div>
    {/if}

    {#if channel.access?.loaded}
      <p class="s-row-desc">{t('settings.channels.memberTools.help')}</p>
      <MemberToolsEditor
        channelId={channel.id}
        value={channel.access.member_tools}
        {tools}
        onSave={saveMemberTools}
        {onError}
      />
    {/if}

    {#if !channel.access?.groups?.length}
      <div class="s-row-desc">
        {t('settings.channels.access.empty')}
      </div>
    {:else}
      {#each channel.access.groups as group (group.access_scope_id)}
        <div class="s-channel-access-group">
          <div class="s-channel-access-group-title">
            {#if Object.hasOwn(names, group.access_scope_id)}
              <bdi>{names[group.access_scope_id]}</bdi>
            {:else}
              {t('settings.channels.access.group')} · ID {group.access_scope_id}
            {/if}
          </div>

          {#if channel.access?.loaded}
            <MemberToolsEditor
              channelId={channel.id}
              scopeId={group.access_scope_id}
              value={group.member_tools}
              inherited={channel.access.member_tools}
              {tools}
              onSave={saveMemberTools}
              {onError}
            />
          {/if}

          {#if group.participants.length === 0}
            <div class="s-row-desc">
              {t('settings.channels.access.noParticipants')}
            </div>
          {:else}
            {#each group.participants as participant (participant.user_id)}
              {@const isOwnIdentity =
                participant.user_id === channel.access.self_user_id}
              <div class="s-channel-access-row">
                <div class="s-channel-access-participant">
                  <span class="s-channel-access-name">
                    {participant.display_name}
                  </span>
                  <span class="s-row-desc">ID {participant.user_id}</span>
                </div>
                <StatusChip
                  variant={participant.role === 'admin' ? 'success' : 'info'}
                >
                  {participant.role === 'admin'
                    ? t('settings.channels.access.admin')
                    : t('settings.channels.access.member')}
                </StatusChip>
                <div class="s-entity__end">
                  <Button
                    variant="secondary"
                    disabled={rowBusy || isOwnIdentity}
                    ariaLabel={t('settings.channels.access.thisIsMeAria', {
                      name: participant.display_name,
                    })}
                    onClick={() => setOwnIdentity(channel, participant)}
                  >
                    {isOwnIdentity
                      ? t('settings.channels.access.me')
                      : t('settings.channels.access.thisIsMe')}
                  </Button>
                  <Button
                    variant="secondary"
                    disabled={rowBusy || isOwnIdentity}
                    ariaLabel={participant.role === 'admin'
                      ? t('settings.channels.access.makeMemberAria', {
                          name: participant.display_name,
                        })
                      : t('settings.channels.access.makeAdminAria', {
                          name: participant.display_name,
                        })}
                    onClick={() =>
                      toggleParticipantRole(channel, group, participant)}
                  >
                    {participant.role === 'admin'
                      ? t('settings.channels.access.makeMember')
                      : t('settings.channels.access.makeAdmin')}
                  </Button>
                </div>
              </div>
            {/each}
          {/if}
        </div>
      {/each}
    {/if}
  </div>
{/snippet}

{#if channel.platform === 'telegram'}
  <div class="s-group__rows s-channel-settings">
    <DisclosureRow
      label={t('settings.channels.access.title')}
      help={t('settings.channels.access.help')}
      summary={t('settings.telegram.groups')}
    >
      {@render contents()}
    </DisclosureRow>
  </div>
{:else}
  {@render contents()}
{/if}
