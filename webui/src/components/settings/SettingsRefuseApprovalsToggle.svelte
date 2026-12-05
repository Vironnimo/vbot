<script>
  import {
    getSettings as reloadDraftSettings,
    updateSettings as submitDraftSettings,
  } from '$lib/api.js';

  import { onDestroy, untrack } from 'svelte';

  import InfoHint from '../ui/InfoHint.svelte';
  import SaveStatus from '../ui/SaveStatus.svelte';
  import Toggle from '../ui/Toggle.svelte';
  import {
    createDebouncedAutosave,
    useAutosaveContext,
  } from '$lib/autosave.js';
  import { t } from '$lib/i18n.js';
  import { createSettingsEditorDraft } from '$lib/settingsEditorDraft.svelte.js';

  const noop = () => {};

  // The Settings default (`permissions.refuse_approvals`) for Sessions that
  // made no choice of their own in the access card of the chat footer.
  let { settings = null, onCommit = noop, onError = noop } = $props();

  function fromSettings(raw) {
    return { refuse_approvals: raw?.permissions?.refuse_approvals === true };
  }

  let form = $state(untrack(() => fromSettings(settings)));
  let saving = $state(false);
  const draft = createSettingsEditorDraft({
    reload: reloadDraftSettings,
    submit: submitDraftSettings,
    getSettings: () => settings,
    onError: (message) => onError(message),
    fromSettings,
    read: () => form,
    write: (next) => (form = next),
    toPayload: (values) => ({ permissions: { ...values } }),
  });

  function hasChanges() {
    return form.refuse_approvals !== fromSettings(settings).refuse_approvals;
  }

  let saveDisabled = $derived(saving || !hasChanges());
  const autosaveContext = useAutosaveContext();
  const autosave = createDebouncedAutosave({
    getSnapshot: () => ({ ...form }),
    hasChanges,
    save,
  });
  const unregisterAutosave = autosaveContext.register(autosave.participant);

  onDestroy(() => {
    unregisterAutosave();
    autosave.cancelPendingTimer();
  });

  $effect(() => {
    if (saveDisabled) return;
    autosave.scheduleRun();
    return () => autosave.cancelPendingTimer();
  });

  async function save() {
    if (!hasChanges()) return true;
    return draft.save({
      onCommit,
      onError,
      setSaving: (value) => (saving = value),
    });
  }
</script>

<div class="s-group">
  <div class="s-row s-row--compact">
    <div class="s-row-info">
      <div class="s-row-label">
        {t('permissions.refuseApprovals.default')}
        <InfoHint text={t('permissions.refuseApprovals.defaultHelp')} />
      </div>
    </div>
    <div class="s-row-control">
      <Toggle
        checked={form.refuse_approvals}
        ariaLabel={t('permissions.refuseApprovals.default')}
        onChange={(next) => {
          form = { refuse_approvals: next };
          onError('');
        }}
      />
    </div>
  </div>
  {#if saving || autosave.participant.hasChanges()}
    <div class="s-footer">
      <SaveStatus
        {saving}
        pending={autosave.participant.hasChanges()}
        onClick={() => autosave.participant.runSave('manual')}
      />
    </div>
  {/if}
</div>
