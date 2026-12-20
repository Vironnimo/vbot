<script>
  import {
    getSettings as reloadDraftSettings,
    updateSettings as submitDraftSettings,
  } from '$lib/api.js';

  import { onDestroy, untrack } from 'svelte';

  import ModelPicker from '../ModelPicker.svelte';
  import InfoHint from '../ui/InfoHint.svelte';
  import SaveStatus from '../ui/SaveStatus.svelte';
  import Toggle from '../ui/Toggle.svelte';
  import {
    createDebouncedAutosave,
    useAutosaveContext,
  } from '$lib/autosave.js';
  import { t } from '$lib/i18n.js';
  import { createModelCatalog } from '$lib/modelCatalog.svelte.js';
  import { createSettingsEditorDraft } from '$lib/settingsEditorDraft.svelte.js';
  import {
    buildSessionTitleSettingsPayload,
    normalizeSessionTitleSettings,
  } from '$lib/settingsView.js';

  const noop = () => {};

  let {
    settings = null,
    onCommit = noop,
    onError = noop,
    modelsRefreshToken = 0,
  } = $props();

  let formValues = $state(
    untrack(() => normalizeSessionTitleSettings(settings)),
  );
  let saving = $state(false);
  const sessionTitlesDraft = createSettingsEditorDraft({
    reload: reloadDraftSettings,
    submit: submitDraftSettings,
    getSettings: () => settings,
    onError: (message) => onError(message),
    fromSettings: normalizeSessionTitleSettings,
    read: () => formValues,
    write: (next) => (formValues = next),
    toPayload: buildSessionTitleSettingsPayload,
  });
  const catalog = createModelCatalog(
    () => modelsRefreshToken,
    (message) => onError(message),
  );
  let saveDisabled = $derived(
    saving || sessionTitleSettingsMatch(formValues, settings),
  );
  const autosaveContext = useAutosaveContext();
  const sessionTitlesAutosave = createDebouncedAutosave({
    getSnapshot: () => ({ ...formValues }),
    hasChanges: () => !sessionTitleSettingsMatch(formValues, settings),
    save,
  });
  const unregisterSessionTitlesAutosave = autosaveContext.register(
    sessionTitlesAutosave.participant,
  );

  onDestroy(() => {
    unregisterSessionTitlesAutosave();
    sessionTitlesAutosave.cancelPendingTimer();
  });

  $effect(() => {
    if (saveDisabled) return;
    sessionTitlesAutosave.scheduleRun();
    return () => sessionTitlesAutosave.cancelPendingTimer();
  });

  function sessionTitleSettingsMatch(left, right) {
    const normalizedLeft = normalizeSessionTitleSettings(left);
    const normalizedRight = normalizeSessionTitleSettings(right);
    return (
      normalizedLeft.enabled === normalizedRight.enabled &&
      normalizedLeft.model === normalizedRight.model
    );
  }

  function update(next) {
    formValues = { ...formValues, ...next };
    onError('');
  }

  async function save() {
    if (sessionTitleSettingsMatch(formValues, settings)) return true;
    return sessionTitlesDraft.save({
      onCommit,
      onError,
      setSaving: (value) => (saving = value),
    });
  }
</script>

<!-- The Title model only matters while automatic titles are on; its draft
     stays in the form while the row is hidden. -->
<div class="s-group">
  <div class="s-row s-row--compact">
    <div class="s-row-info">
      <div class="s-row-label">
        {t('settings.sessionTitles.enabled')}
        <InfoHint text={t('settings.sessionTitles.enabledHelp')} />
      </div>
      <div class="s-row-desc">
        {t('settings.sessionTitles.enabledDescription')}
      </div>
    </div>
    <div class="s-row-control">
      <Toggle
        checked={formValues.enabled}
        ariaLabel={t('settings.sessionTitles.enabled')}
        onChange={(enabled) => update({ enabled })}
      />
    </div>
  </div>

  <div class="s-row" hidden={!formValues.enabled}>
    <div class="s-row-info">
      <div class="s-row-label">
        {t('settings.sessionTitles.model')}
        <InfoHint text={t('settings.sessionTitles.modelHelp')} />
      </div>
    </div>
    <div class="s-row-control s-row-control--model">
      <ModelPicker
        id="settings-session-title-model"
        {catalog}
        value={formValues.model}
        emptyOptionLabel={t('settings.sessionTitles.agentModel')}
        placeholder={t('settings.sessionTitles.agentModel')}
        ariaLabel={t('settings.sessionTitles.model')}
        triggerClass="settings-view__dropdown"
        panelClass="settings-view__model-panel"
        onValueChange={(model) => update({ model })}
      />
    </div>
  </div>
</div>

<div class="s-footer">
  <SaveStatus
    {saving}
    pending={sessionTitlesAutosave.participant.hasChanges()}
    onClick={() => sessionTitlesAutosave.participant.runSave('manual')}
  />
</div>
