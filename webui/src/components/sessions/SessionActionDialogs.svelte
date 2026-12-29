<script>
  import { t } from '$lib/i18n.js';
  import ConfirmDialog from '../ui/ConfirmDialog.svelte';
  import ArchiveDeleteOption from '../archive/ArchiveDeleteOption.svelte';
  import SessionCompactionPolicyDialog from './SessionCompactionPolicyDialog.svelte';

  let { actions } = $props();
</script>

{#if actions.deleteConfirmSession}
  <ConfirmDialog
    title={actions.deleteConfirmTitle}
    body={actions.deleteConfirmMessage}
    confirmLabel={actions.deletePermanently
      ? t('archive.deletePermanently')
      : t('common.delete')}
    onConfirm={actions.confirmDelete}
    onCancel={actions.cancelDelete}
  >
    {#snippet bodyExtra()}
      <ArchiveDeleteOption
        permanent={actions.deletePermanently}
        onChange={(next) => (actions.deletePermanently = next)}
      />
    {/snippet}
  </ConfirmDialog>
{/if}

<SessionCompactionPolicyDialog {actions} />
