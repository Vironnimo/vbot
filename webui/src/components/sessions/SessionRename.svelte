<script>
  import { t } from '$lib/i18n.js';
  import { autofocusRename } from './presentation.js';

  let { actions } = $props();
</script>

<div class="session-row__edit">
  <input
    class="session-row__edit-input"
    type="text"
    value={actions.editValue}
    aria-invalid={Boolean(actions.renameError)}
    placeholder={t('sessions.rename_placeholder')}
    aria-label={t('sessions.rename_label')}
    disabled={actions.renameSaving}
    oninput={(event) => (actions.editValue = event.currentTarget.value)}
    onkeydown={actions.handleRenameKeydown}
    use:autofocusRename
  />
  {#if actions.renameError}
    <p class="session-row__edit-error" role="alert">
      {actions.renameError}
    </p>
  {/if}
</div>

<style>
  .session-row__edit {
    display: flex;
    flex-direction: column;
    gap: 5px;
    padding: 8px 10px;
  }

  .session-row__edit-input {
    width: 100%;
    box-sizing: border-box;
    padding: 7px 9px;
    border: 1px solid var(--accent);
    border-radius: var(--r-sm);
    background: var(--surface);
    color: var(--text-hi);
    font-family: var(--font-ui);
    font-size: var(--fs-label-md);
  }

  .session-row__edit-input:focus-visible {
    outline: none;
    border-color: var(--accent);
    box-shadow: var(--field-focus-ring);
  }

  .session-row__edit-error {
    margin: 0;
    color: var(--red);
    font-size: 11.5px;
    line-height: 1.35;
  }
</style>
