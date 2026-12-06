<script>
  // The server's time zone as one row of the Appearance group. It saves
  // `server.timezone` with its own autosave participant, apart from the
  // appearance draft; the group's save state shows both through `isSaving()`,
  // `hasChanges()` and `saveNow()`.
  import { onDestroy, untrack } from 'svelte';
  import {
    createDebouncedAutosave,
    useAutosaveContext,
  } from '$lib/autosave.js';
  import Banner from '../ui/Banner.svelte';
  import Button from '../ui/Button.svelte';
  import InfoHint from '../ui/InfoHint.svelte';
  import SearchableDropdown from '../SearchableDropdown.svelte';
  import { listSettingsTimezones, updateSettings } from '$lib/api.js';
  import { t } from '$lib/i18n.js';

  const noop = () => {};

  let {
    settings = null,
    active = true,
    onCommit = noop,
    onError = noop,
  } = $props();

  let timezoneValue = $state(
    untrack(() => settings?.general?.timezone ?? 'UTC'),
  );
  let timezones = $state(null);
  let loadFailed = $state(false);
  let options = $derived(
    (timezones ?? [timezoneValue]).map((timezone) => ({
      value: timezone,
      label: timezone,
    })),
  );
  $effect(() => {
    if (active && timezones === null) void loadTimezones();
  });

  async function loadTimezones() {
    loadFailed = false;
    try {
      timezones = (await listSettingsTimezones()).timezones;
    } catch {
      loadFailed = true;
    }
  }

  let baseline = untrack(() => timezoneValue);
  let writing = false;
  $effect(() => {
    const next = settings?.general?.timezone ?? 'UTC';
    untrack(() => {
      // A revert to the old baseline is still a newer choice while its write
      // runs. Refreshes may update the baseline, but cannot consume that edit.
      if (!writing && timezoneValue === baseline) timezoneValue = next;
      baseline = next;
    });
  });
  let saving = $state(false);

  const autosaveContext = useAutosaveContext();
  const autosave = createDebouncedAutosave({
    getSnapshot: () => timezoneValue,
    hasChanges: () => timezoneValue !== (settings?.general?.timezone ?? 'UTC'),
    save: async () => {
      onError('');
      saving = true;
      const submitted = timezoneValue;
      writing = true;
      try {
        const next = await updateSettings({
          server: { timezone: submitted },
        });
        // Reconcile against the value sent, before the committed snapshot
        // reaches the refresh effect or the participant checks its next pass.
        baseline = next?.general?.timezone ?? 'UTC';
        if (timezoneValue === submitted) timezoneValue = baseline;
        onCommit(next);
        return true;
      } catch (error) {
        onError(`${t('settings.saveError')} ${error.message}`);
        return false;
      } finally {
        writing = false;
        saving = false;
      }
    },
  });
  const unregisterAutosave = autosaveContext.register(autosave.participant);
  onDestroy(() => {
    unregisterAutosave();
    autosave.cancelPendingTimer();
  });

  export function isSaving() {
    return saving;
  }

  export function hasChanges() {
    return autosave.participant.hasChanges();
  }

  export function saveNow() {
    return autosave.participant.runSave('manual');
  }

  function change(next) {
    timezoneValue = next;
    void autosave.participant.runSave();
  }
</script>

<div class="s-row" data-setting-path="server.timezone">
  <div class="s-row-info">
    <div class="s-row-label">
      {t('settings.general.timezone')}
      <InfoHint text={t('settings.general.timezoneHelp')} />
    </div>
    {#if loadFailed}
      <Banner variant="error">
        {t('settings.general.timezoneLoadError')}
        <Button variant="tertiary" onClick={loadTimezones}
          >{t('common.retry')}</Button
        >
      </Banner>
    {/if}
  </div>
  <div
    class="s-row-control s-row-control--input"
    aria-busy={timezones === null && !loadFailed}
  >
    <SearchableDropdown
      id="settings-general-timezone"
      value={timezoneValue}
      {options}
      ariaLabel={t('settings.general.timezone')}
      searchPlaceholder={t('settings.general.timezoneSearch')}
      onValueChange={change}
    />
  </div>
</div>
