<script>
  import {
    getSettings as reloadDraftSettings,
    updateSettings as submitDraftSettings,
  } from '$lib/api.js';

  import { onDestroy, untrack } from 'svelte';
  import { t } from '$lib/i18n.js';

  import CompactionPolicyEditor from '../compaction/CompactionPolicyEditor.svelte';
  import SaveStatus from '../ui/SaveStatus.svelte';
  import {
    createDebouncedAutosave,
    useAutosaveContext,
  } from '$lib/autosave.js';
  import {
    compactionPoliciesEqual,
    invalidCompactionCap,
    normalizeCompactionPolicy,
  } from '$lib/compactionPolicy.js';
  import { createSettingsEditorDraft } from '$lib/settingsEditorDraft.svelte.js';
  import { createModelCatalog } from '$lib/modelCatalog.svelte.js';

  const noop = () => {};

  let {
    settings = null,
    onCommit = noop,
    onError = noop,
    modelsRefreshToken = 0,
  } = $props();

  let policy = $state(
    untrack(() => normalizeCompactionPolicy(settings?.compaction)),
  );
  let saving = $state(false);
  const compactionDraft = createSettingsEditorDraft({
    reload: reloadDraftSettings,
    submit: submitDraftSettings,
    getSettings: () => settings,
    onError: (message) => onError(message),
    fromSettings: (next) => normalizeCompactionPolicy(next?.compaction),
    read: () => policy,
    write: (next) => (policy = next),
    toPayload: (value, origin) => {
      // A conflict retry can capture a newer draft than the original save.
      if (origin && invalidCompactionCap(value))
        throw new Error(t('compaction.trigger.invalidCap'));
      return { compaction: normalizeCompactionPolicy(value) };
    },
  });
  const catalog = createModelCatalog(
    () => modelsRefreshToken,
    (message) => onError(message),
  );
  let saveDisabled = $derived(
    saving || compactionPoliciesEqual(policy, settings?.compaction),
  );
  const autosaveContext = useAutosaveContext();
  const compactionAutosave = createDebouncedAutosave({
    getSnapshot: () => normalizeCompactionPolicy(policy),
    hasChanges: () => !compactionPoliciesEqual(policy, settings?.compaction),
    save,
  });
  const unregisterCompactionAutosave = autosaveContext.register(
    compactionAutosave.participant,
  );

  onDestroy(() => {
    unregisterCompactionAutosave();
    compactionAutosave.cancelPendingTimer();
  });

  $effect(() => {
    if (saveDisabled) return;
    compactionAutosave.scheduleRun();
    return () => compactionAutosave.cancelPendingTimer();
  });

  function update(next) {
    policy = next;
    onError('');
  }

  async function save() {
    if (invalidCompactionCap(policy)) return false;
    if (compactionPoliciesEqual(policy, settings?.compaction)) return true;
    return compactionDraft.save({
      onCommit,
      onError,
      setSaving: (value) => (saving = value),
    });
  }
</script>

<div class="s-group">
  <CompactionPolicyEditor
    layout="rows"
    value={policy}
    onChange={update}
    idPrefix="settings-compaction"
    summaryModelPicker={{ catalog }}
  />
</div>

<div class="s-footer">
  <SaveStatus
    {saving}
    pending={compactionAutosave.participant.hasChanges()}
    onClick={() => compactionAutosave.participant.runSave('manual')}
  />
</div>
