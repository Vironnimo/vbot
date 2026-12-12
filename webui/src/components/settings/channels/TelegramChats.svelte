<script>
  import { t } from '$lib/i18n.js';
  import Banner from '../../ui/Banner.svelte';
  import Button from '../../ui/Button.svelte';
  import InfoHint from '../../ui/InfoHint.svelte';

  let { channel, directory, busy, onOpen } = $props();
  let offline = $derived(!channel.enabled || channel.running === false);
</script>

<div class="telegram-chats">
  <div class="s-group-toolbar">
    <div class="s-row-info">
      <span class="s-row-label">
        {t('settings.telegram.chats')}
        <InfoHint text={t('settings.telegram.chatsHelp')} />
      </span>
      {#if offline}
        <div class="s-row-desc">{t('settings.telegram.offline')}</div>
      {:else if !directory.chats.length}
        <div class="s-row-desc">{t('settings.telegram.noChats')}</div>
      {/if}
    </div>
    <div class="s-group-toolbar__actions">
      <Button
        disabled={busy || offline}
        onClick={() => onOpen('invite', channel)}
        >{t('telegram.setup.invite')}</Button
      >
      <Button
        disabled={busy || offline}
        onClick={() => onOpen('group', channel)}
        >{t('telegram.setup.group')}</Button
      >
    </div>
  </div>

  {#if directory.error}
    <Banner variant="warn">
      <span>{t('settings.telegram.namesUnavailable')}</span>
      <Button variant="tertiary" onClick={directory.retry}
        >{t('common.retry')}</Button
      >
    </Banner>
  {/if}
  {#if directory.loading && directory.chats.length}
    <div class="s-row-desc" role="status">{t('common.loading')}</div>
  {/if}
  {#each directory.chats as chat (chat.chat_id)}
    <div class="telegram-chat">
      <div class="s-row-info">
        <bdi class="s-channel-access-name">{chat.label}</bdi>
        <div class="s-row-desc">
          {chat.group
            ? t('settings.channels.denied.group')
            : t('settings.channels.denied.direct')}
        </div>
      </div>
      <Button
        variant="tertiary"
        disabled={busy}
        ariaLabel={t('settings.telegram.revokeAria', { chat: chat.label })}
        onClick={() => onOpen('revoke', channel, chat)}
        >{t('common.remove')}</Button
      >
    </div>
  {/each}
</div>

<style>
  .telegram-chats {
    display: grid;
    gap: 8px;
    min-width: 0;
  }
  .telegram-chats > .s-group-toolbar {
    justify-content: space-between;
  }
  .telegram-chat {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 8px 12px;
    overflow-wrap: anywhere;
    border-top: 1px solid var(--border);
    padding-top: 8px;
  }
</style>
