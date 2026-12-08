<script>
  import { t } from '$lib/i18n.js';
  import ClaudeCodeLogin from './ClaudeCodeLogin.svelte';
  import Button from './ui/Button.svelte';
  import Modal from './ui/Modal.svelte';

  let { auth = null, onClose } = $props();
</script>

<Modal size="sm" title={t('claudeCodeLogin.open')} {onClose}>
  {#snippet body()}
    <div class="modal-body">
      <ClaudeCodeLogin {auth} showExpiryRange />
    </div>
  {/snippet}
  {#snippet footer()}
    <Button variant="secondary" onClick={onClose}>{t('common.close')}</Button>
  {/snippet}
</Modal>
