<script module>
  const loadContributionPreferences = () =>
    import('../components/extensions/ContributionPreferences.svelte');
  const loadDesktopConnectionSettings = () =>
    import('../components/settings/DesktopConnectionSettings.svelte');
</script>

<script>
  import { t } from '$lib/i18n.js';
  import LazyContent from '../components/ui/LazyContent.svelte';
  import Button from '../components/ui/Button.svelte';
  import ExtensionRequests from '../components/ExtensionRequests.svelte';
  import NewToolsDialog from '../components/tools/NewToolsDialog.svelte';
  import Modal from '../components/ui/Modal.svelte';
  import ConfirmDialog from '../components/ui/ConfirmDialog.svelte';
  import AutosaveTransitionPrompt from './AutosaveTransitionPrompt.svelte';

  let {
    desktop,
    acknowledgeDataStoreRecovery,
    dataStoreIncident,
    autosave,
    confirmRestartDiscardingCronDraft,
    restartDiscardConfirmOpen = $bindable(),
    serverSwitcherOpen = $bindable(),
    customized,
    subscribeInvalidations,
    onExtensionNotice,
    newToolsRefreshToken,
    onboardingActive,
  } = $props();

  let layoutEditorOpen = $state(false);
</script>

{#if customized}
  <div class="interface-layout-recovery">
    <Button variant="secondary" onClick={() => (layoutEditorOpen = true)}>
      {t('contributions.title')}
    </Button>
  </div>
{/if}
{#if layoutEditorOpen}
  <Modal
    title={t('contributions.title')}
    size="lg"
    onClose={() => (layoutEditorOpen = false)}
  >
    {#snippet body()}
      <div class="modal-body">
        <LazyContent load={loadContributionPreferences}>
          {#snippet children(Component)}
            <div class="s-group"><Component /></div>
          {/snippet}
        </LazyContent>
      </div>
    {/snippet}
  </Modal>
{/if}

<ExtensionRequests
  {subscribeInvalidations}
  onNoticeChange={onExtensionNotice}
/>

<NewToolsDialog
  onToast={desktop.showToast}
  refreshToken={newToolsRefreshToken}
  paused={onboardingActive}
/>

{#if dataStoreIncident}
  <!-- Data may be missing, so this is confirmed, not closed. -->
  {@const pending = dataStoreIncident.verification === 'pending'}
  <Modal
    title={pending
      ? t('dataStore.pendingTitle')
      : t('dataStore.recoveredTitle')}
    closeDisabled
  >
    {#snippet body()}
      <div class="modal-body app-data-store-incident" role="alert">
        <p>
          {pending
            ? t('dataStore.pendingMessage')
            : t('dataStore.recoveredMessage')}
        </p>
        <p class="app-data-store-incident__meta">
          {t('dataStore.database')}: {dataStoreIncident.database}
          · {t('dataStore.snapshot')}: {dataStoreIncident.restored_snapshot_id}
          · {t('dataStore.possibleLoss')}: {dataStoreIncident
            .possible_loss_interval?.start}
          → {dataStoreIncident.possible_loss_interval?.end}
        </p>
      </div>
    {/snippet}
    {#snippet footer()}
      <Button variant="primary" onClick={acknowledgeDataStoreRecovery}>
        {t('dataStore.acknowledge')}
      </Button>
    {/snippet}
  </Modal>
{/if}

<AutosaveTransitionPrompt transition={autosave} />

{#if restartDiscardConfirmOpen}
  <ConfirmDialog
    title={t('app.desktopRestart.cronDraftTitle')}
    body={t('app.desktopRestart.cronDraftBody')}
    confirmLabel={t('app.desktopRestart.cronDraftConfirm')}
    onConfirm={confirmRestartDiscardingCronDraft}
    onCancel={() => (restartDiscardConfirmOpen = false)}
  />
{/if}

{#if serverSwitcherOpen}
  <Modal
    title={t('settings.desktop.switchModalTitle')}
    labelledById="desktop-server-switch-title"
    size="lg"
    onClose={() => (serverSwitcherOpen = false)}
  >
    {#snippet body()}
      <div class="modal-body">
        <LazyContent load={loadDesktopConnectionSettings}>
          {#snippet children(Component)}
            <Component
              idPrefix="desktop-outage-server"
              onToast={desktop.showToast}
            />
          {/snippet}
        </LazyContent>
      </div>
    {/snippet}
  </Modal>
{/if}

<style>
  .interface-layout-recovery {
    position: fixed;
    right: var(--space-md);
    bottom: var(--space-md);
    z-index: 1050;
  }

  .app-data-store-incident p {
    margin: 0;
    color: var(--text-med);
    font-size: var(--fs-body-sm);
  }

  .app-data-store-incident .app-data-store-incident__meta {
    margin-top: var(--space-sm);
    overflow-wrap: anywhere;
    font-size: var(--fs-caption);
  }
</style>
