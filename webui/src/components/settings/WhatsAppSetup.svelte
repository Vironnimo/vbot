<script>
  import { onDestroy, untrack } from 'svelte';
  import {
    getWhatsAppStatus,
    setupWhatsApp,
    pairWhatsApp,
    selectWhatsAppAccount,
  } from '$lib/api.js';
  import { t } from '$lib/i18n.js';
  import Button from '../ui/Button.svelte';
  import Banner from '../ui/Banner.svelte';
  import InfoHint from '../ui/InfoHint.svelte';
  import { createViewVisibility } from '$lib/viewVisibility.svelte.js';

  // `hideWhenConnected` lets the Channel row drop a finished setup from its
  // collapsed view; errors and unfinished steps always show.
  let {
    channelId,
    enabled = false,
    onChanged = () => {},
    hideWhenConnected = false,
    active = true,
  } = $props();
  const visibility = createViewVisibility(() => active);
  let status = $state(null);
  let error = $state('');
  let busy = $state(false);
  let timer;
  let disposed = false;
  let revision = 0;

  function schedule() {
    clearTimeout(timer);
    // A displayed choice stays bound to the pairing the operator saw.
    if (status?.state === 'account_choice') return;
    const pending =
      status?.setup === 'installing' ||
      status?.state === 'starting' ||
      status?.state === 'pairing';
    if (!disposed && visibility.visible && !busy && (pending || error))
      timer = setTimeout(refresh, 3000);
  }
  async function refresh() {
    if (!visibility.visible || busy) return;
    clearTimeout(timer);
    const request = ++revision;
    try {
      const next = await getWhatsAppStatus(channelId);
      if (!disposed && request === revision) {
        status = next;
        error = '';
      }
    } catch (failure) {
      if (!disposed && request === revision) error = failure.message;
    } finally {
      if (request === revision) schedule();
    }
  }
  async function act(operation) {
    busy = true;
    error = '';
    ++revision;
    clearTimeout(timer);
    try {
      const next = await operation();
      if (!disposed) {
        status = next;
        onChanged();
      }
    } catch (failure) {
      if (!disposed) error = failure.message;
    } finally {
      busy = false;
      schedule();
    }
  }
  function selectAccount(choice) {
    const confirmation = status?.confirmation;
    if (status?.state === 'account_choice' && confirmation) {
      void act(() => selectWhatsAppAccount(channelId, choice, confirmation));
    }
  }
  let connected = $derived(
    Boolean(status?.installed) && status?.state === 'connected',
  );
  let failure = $derived(error || status?.error || '');
  let visible = $derived(
    Boolean(failure) || (status !== null && !(hideWhenConnected && connected)),
  );

  $effect(() => {
    const visible = visibility.visible;
    const collapsed = hideWhenConnected;
    untrack(() => {
      ++revision;
      clearTimeout(timer);
      if (visible && (!collapsed || !connected)) void refresh();
    });
  });
  onDestroy(() => {
    disposed = true;
    ++revision;
    clearTimeout(timer);
  });
</script>

{#if visible}
  <div class="whatsapp-setup">
    {#if failure}<Banner variant="error">{failure}</Banner>{/if}
    {#if status}
      <div class="whatsapp-setup__status">
        {#if status.setup === 'installing'}
          <p role="status">{t('settings.channels.whatsapp.installing')}</p>
        {:else if !status.installed}
          <p>
            {t(
              enabled
                ? 'settings.channels.whatsapp.disableForSetup'
                : 'settings.channels.whatsapp.notInstalled',
            )}
          </p>
        {:else if status.state === 'connected'}
          <p role="status">{t('settings.channels.whatsapp.connected')}</p>
        {:else if status.state === 'account_choice'}
          <p role="status">
            {t(
              status.legacy
                ? 'settings.channels.whatsapp.legacyChoice'
                : 'settings.channels.whatsapp.accountChoice',
            )}
          </p>
        {:else if status.qr_image}
          <p>{t('settings.channels.whatsapp.scan')}</p>
        {:else}
          <p role="status">{t('settings.channels.whatsapp.waiting')}</p>
        {/if}
        <InfoHint
          text={t('settings.channels.whatsapp.help')}
          ariaLabel={t('settings.channels.whatsapp.helpAria')}
        />
      </div>
      {#if !connected && status.state !== 'account_choice'}
        <p class="whatsapp-setup__risk">
          {t('settings.channels.whatsapp.risk')}
        </p>
      {/if}
      {#if status.setup !== 'installing'}
        {#if !status.installed}
          <Button
            disabled={busy || enabled}
            onClick={() => act(() => setupWhatsApp(channelId))}
            >{t('settings.channels.whatsapp.install')}</Button
          >
        {:else if status.state === 'account_choice'}
          <div class="whatsapp-setup__actions">
            {#if error}
              <Button disabled={busy} onClick={refresh}
                >{t('common.refresh')}</Button
              >
            {:else}
              <Button
                disabled={busy || !status.confirmation}
                onClick={() => selectAccount('separate')}
              >
                {t('settings.channels.whatsapp.separate')}
              </Button>
              <Button
                variant="tertiary"
                disabled={busy || !status.confirmation}
                onClick={() => selectAccount('transfer')}
              >
                {t('settings.channels.whatsapp.transfer')}
              </Button>
            {/if}
          </div>
        {:else if status.qr_image}
          <img
            src={status.qr_image}
            alt={t('settings.channels.whatsapp.qr')}
            width="256"
            height="256"
          />
        {:else}
          <div class="whatsapp-setup__actions">
            {#if !connected}
              <Button
                disabled={busy}
                onClick={() => act(() => pairWhatsApp(channelId, false))}
                >{t('settings.channels.whatsapp.connect')}</Button
              >
            {/if}
            <Button
              variant="tertiary"
              disabled={busy}
              onClick={() => act(() => pairWhatsApp(channelId, true))}
              >{t('settings.channels.whatsapp.repair')}</Button
            >
          </div>
        {/if}
      {/if}
    {/if}
  </div>
{/if}

<style>
  /* Setup steps for a WhatsApp Channel, shown under its row head in the
     Channel list: one status line with its help, the account risk while not
     connected, then the next action. */
  .whatsapp-setup {
    display: grid;
    gap: var(--space-sm);
    justify-items: start;
  }
  .whatsapp-setup p {
    max-width: 66ch;
    margin: 0;
    color: var(--text-med);
    font-size: var(--fs-body-sm);
    line-height: 1.5;
  }
  .whatsapp-setup__status {
    display: flex;
    align-items: center;
    gap: 6px;
  }
  .whatsapp-setup p.whatsapp-setup__risk {
    color: var(--text-lo);
    font-size: var(--fs-label-sm);
  }
  .whatsapp-setup__actions {
    display: flex;
    flex-wrap: wrap;
    gap: var(--space-sm);
  }
  .whatsapp-setup img {
    max-width: 100%;
    height: auto;
    background: white;
  }
</style>
