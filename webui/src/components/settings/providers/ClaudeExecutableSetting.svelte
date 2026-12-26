<script>
  import { onDestroy, untrack } from 'svelte';
  import { getSettings, updateSettings } from '$lib/api.js';
  import { CLAUDE_CODE_PROVIDER } from '$lib/claudeCodeLogin.js';
  import { getProviderItems } from '$lib/settingsView.js';
  import {
    createSettingsDraft,
    isSettingsConflict,
  } from '$lib/settingsSave.js';
  import {
    createDebouncedAutosave,
    useAutosaveContext,
  } from '$lib/autosave.js';
  import { t } from '$lib/i18n.js';
  import Banner from '../../ui/Banner.svelte';
  import FormField from '../../ui/FormField.svelte';
  import PathField from '../../ui/PathField.svelte';
  import SaveStatus from '../../ui/SaveStatus.svelte';

  let { provider, setup = false, onEdit = null, onConflict = null } = $props();
  const controlId = $props.id();
  const automatic = !untrack(() => setup);
  const pathOf = (item) => item.executable_path ?? '';
  let observedPath = untrack(() => pathOf(provider));
  let baseline = $state(observedPath);
  let path = $state(observedPath);
  let saving = $state(false);
  let error = $state('');
  let reloaded = false;

  function claudeProvider(settings) {
    const item = getProviderItems(settings).find(
      ({ id }) => id === CLAUDE_CODE_PROVIDER,
    );
    if (typeof item?.executable_path !== 'string')
      throw new Error(t('settings.loadError'));
    return item;
  }

  const draft = createSettingsDraft({
    settings: untrack(() => provider),
    fromSettings: pathOf,
    read: () => path.trim(),
    write: (next) => (path = next),
    toPayload: (executable_path) => ({
      providers: { claude_agent: { executable_path } },
    }),
    submit: async (params) => {
      try {
        return claudeProvider(await updateSettings(params));
      } catch (failure) {
        // Suspend an open Connection's checks even while the fresh path loads.
        if (isSettingsConflict(failure)) onConflict?.();
        throw failure;
      }
    },
    reload: async () => {
      reloaded = true;
      return claudeProvider(await getSettings());
    },
    recoverOnReconnect: automatic,
  });

  function save() {
    reloaded = false;
    return draft.save({
      onCommit: (item) => (baseline = pathOf(item)),
      onError: (message) => (error = message),
      setSaving: (value) => (saving = value),
    });
  }

  // A conflict can leave a fully reconciled draft but no consent to run
  // the saved executable. Only a new explicit action can grant that.
  export async function confirmBeforeLogin() {
    const requested = path.trim();
    if (requested === baseline) return;
    if (!(await save())) throw new Error(error);
    if (reloaded || baseline !== requested || path.trim() !== requested)
      throw new Error(t('settings.providers.claudeAgent.confirmExecutable'));
  }

  const context = useAutosaveContext();
  const autosave = automatic
    ? createDebouncedAutosave({
        getSnapshot: () => path,
        hasChanges: () => path.trim() !== baseline,
        save,
      })
    : null;
  const unregister = autosave && context.register(autosave.participant);
  $effect.pre(() => {
    if (setup || saving) return;
    const current = pathOf(provider);
    if (current === observedPath) return;
    observedPath = current;
    untrack(() => {
      if (draft.adopt(provider)) {
        onConflict?.();
        error = t('settings.saveConflict');
      }
      baseline = current;
    });
  });
  $effect(() => {
    if (!autosave || saving || !autosave.participant.hasChanges()) return;
    autosave.scheduleRun();
    return autosave.cancelPendingTimer;
  });
  onDestroy(() => {
    unregister?.();
    autosave?.cancelPendingTimer();
  });
</script>

<div>
  <FormField
    controlId={setup ? 'claude-executable-connect' : controlId}
    label={t('settings.providers.claudeAgent.executable')}
    help={t('settings.providers.claudeAgent.executableHelp')}
  >
    {#snippet children(field)}
      <PathField
        id={field.controlId}
        aria-describedby={field.describedBy}
        mode="file"
        value={path}
        disabled={setup && saving}
        onInput={(value) => {
          path = value;
          onEdit?.();
        }}
        ariaLabel={t('settings.providers.claudeAgent.executable')}
        placeholder={t('settings.providers.claudeAgent.executablePlaceholder')}
      />
    {/snippet}
  </FormField>
  {#if autosave}
    {#if error}<Banner variant="error">{error}</Banner>{/if}
    <SaveStatus
      {saving}
      pending={autosave.participant.hasChanges()}
      onClick={() => autosave.participant.runSave('manual')}
    />
  {/if}
</div>
