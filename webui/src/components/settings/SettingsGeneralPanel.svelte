<script>
  import { getContext, onDestroy, untrack } from 'svelte';
  import {
    createDebouncedAutosave,
    useAutosaveContext,
  } from '$lib/autosave.js';
  import Banner from '../ui/Banner.svelte';
  import Button from '../ui/Button.svelte';
  import CopyButton from '../ui/CopyButton.svelte';
  import SaveStatus from '../ui/SaveStatus.svelte';
  import EmptyState from '../ui/EmptyState.svelte';
  import InfoHint from '../ui/InfoHint.svelte';
  import StatusChip from '../ui/StatusChip.svelte';
  import Toggle from '../ui/Toggle.svelte';
  import { getSettings, listClients, updateSettings } from '$lib/api.js';
  import {
    InterruptedSettingsSave,
    interruptedWrite,
  } from '$lib/settingsSave.js';
  import { resolveClientConnectionId } from '$lib/clientIdentity.js';
  import { activeLocaleTag, t } from '$lib/i18n.js';
  import { formatDateTimeInApplicationZone } from '$lib/dateTimePrefs.svelte.js';
  import {
    buildClientPresenceRows,
    formatBuildIdentity,
    formatServerHost,
    getDataDirectoryValue,
  } from '$lib/settingsView.js';

  const openChangelog = getContext('openChangelog');
  const noop = () => {};

  let {
    settings = null,
    page = 'system',
    clientsRefreshToken = 0,
    onOpenSetupGuide = noop,
    onCommit = noop,
    onError = noop,
  } = $props();

  let serverHostValue = $derived(formatServerHost(settings?.general?.server));
  let buildValue = $derived(formatBuildIdentity(settings?.general?.build));
  let buildCopyValue = $derived(
    formatBuildIdentity(settings?.general?.build, { fullRevision: true }),
  );
  let buildKnown = $derived(
    typeof settings?.general?.build?.version === 'string' &&
      settings.general.build.version.length > 0,
  );
  let dataDirectoryValue = $derived(getDataDirectoryValue(settings));
  // Only a real path is worth copying, not the "Unknown" placeholder.
  let dataDirectoryKnown = $derived(
    typeof settings?.general?.data_directory === 'string' &&
      settings.general.data_directory.length > 0,
  );
  let keepAwakeValue = $state(
    untrack(() => settings?.general?.keep_awake === true),
  );
  let baselineKeepAwake = untrack(() => keepAwakeValue);
  let resumeInterruptedRunsValue = $state(
    untrack(() => settings?.general?.resume_interrupted_runs !== false),
  );
  let baselineResumeInterruptedRuns = untrack(() => resumeInterruptedRunsValue);
  let writing = $state.raw({});
  $effect(() => {
    const nextKeepAwake = settings?.general?.keep_awake === true;
    const nextResumeInterruptedRuns =
      settings?.general?.resume_interrupted_runs !== false;
    untrack(() => {
      // A revert to the old baseline is still a newer choice while its write
      // runs. Untouched switches still follow changes from other windows.
      if (
        !Object.hasOwn(writing, 'keep_awake') &&
        keepAwakeValue === baselineKeepAwake
      )
        keepAwakeValue = nextKeepAwake;
      baselineKeepAwake = nextKeepAwake;
      if (
        !Object.hasOwn(writing, 'resume_interrupted_runs') &&
        resumeInterruptedRunsValue === baselineResumeInterruptedRuns
      )
        resumeInterruptedRunsValue = nextResumeInterruptedRuns;
      baselineResumeInterruptedRuns = nextResumeInterruptedRuns;
    });
  });
  let saving = $state(false);
  const autosaveContext = useAutosaveContext();
  const autosave = createDebouncedAutosave({
    getSnapshot: () => ({
      keep_awake: keepAwakeValue,
      resume_interrupted_runs: resumeInterruptedRunsValue,
    }),
    hasChanges: () =>
      Object.keys(writing).length > 0 ||
      keepAwakeValue !== (settings?.general?.keep_awake === true) ||
      resumeInterruptedRunsValue !==
        (settings?.general?.resume_interrupted_runs !== false),
    save: async () => {
      onError('');
      saving = true;
      const submittedKeepAwake = keepAwakeValue;
      const submittedResume = resumeInterruptedRunsValue;
      const patch = {};
      if (submittedKeepAwake !== (settings?.general?.keep_awake === true)) {
        patch.keep_awake = submittedKeepAwake;
      }
      if (
        submittedResume !==
        (settings?.general?.resume_interrupted_runs !== false)
      ) {
        patch.resume_interrupted_runs = submittedResume;
      }
      if (Object.keys(patch).length === 0) {
        saving = false;
        return true;
      }
      writing = patch;
      function accept(next, confirmed) {
        // Reconcile against the value sent, before the committed snapshot
        // reaches the refresh effect or the participant checks its next pass.
        if (Object.hasOwn(patch, 'keep_awake')) {
          baselineKeepAwake = next?.general?.keep_awake === true;
          if (confirmed && keepAwakeValue === submittedKeepAwake)
            keepAwakeValue = baselineKeepAwake;
        }
        if (Object.hasOwn(patch, 'resume_interrupted_runs')) {
          baselineResumeInterruptedRuns =
            next?.general?.resume_interrupted_runs !== false;
          if (confirmed && resumeInterruptedRunsValue === submittedResume)
            resumeInterruptedRunsValue = baselineResumeInterruptedRuns;
        }
        writing = {};
        onCommit(next, ...Object.keys(patch));
      }
      try {
        accept(await updateSettings({ server: patch }), true);
        return true;
      } catch (error) {
        onError(`${t('settings.saveError')} ${error.message}`);
        // Keep only these switches protected across reconnect. A read can
        // establish the baseline but cannot confirm the user's latest choice.
        if (interruptedWrite(error))
          throw new InterruptedSettingsSave(error, async () => {
            accept(await getSettings(), false);
            onError('');
            return autosave.participant.hasChanges();
          });
        writing = {};
        return false;
      } finally {
        saving = false;
      }
    },
  });
  const unregisterAutosave = autosaveContext.register(autosave.participant);
  onDestroy(() => {
    clientsRequestId += 1;
    unregisterAutosave();
    autosave.cancelPendingTimer();
  });
  function handleKeepAwakeChange(next) {
    keepAwakeValue = next;
    void autosave.participant.runSave();
  }
  function handleResumeInterruptedRunsChange(next) {
    resumeInterruptedRunsValue = next;
    void autosave.participant.runSave();
  }

  // This window's own presence id — matches the row the WebSocket registered so
  // we can mark "this window". Resolved once; stable for the tab.
  const ownConnectionId = resolveClientConnectionId();

  let clientRows = $state([]);
  let clientsLoaded = $state(false);
  let clientsError = $state('');
  let clientsRequestId = 0;

  // Reload the roster on mount and on every clients signal App bumps (a window
  // connected or disconnected). A pure display surface, so it swaps immediately.
  // Only the first load shows a spinner; later reloads keep the current roster
  // visible and swap silently, so a live update never flashes "Loading…".
  $effect(() => {
    void clientsRefreshToken;
    if (page === 'system') void loadClients();
  });

  async function loadClients() {
    const requestId = ++clientsRequestId;
    clientsError = '';
    try {
      const result = await listClients();
      if (requestId !== clientsRequestId) return;
      clientRows = buildClientPresenceRows(
        result?.clients ?? [],
        ownConnectionId,
      );
      clientsLoaded = true;
    } catch (error) {
      if (requestId !== clientsRequestId) return;
      clientsError = `${t(
        'settings.general.clients.loadError',
      )} ${error.message}`;
    }
  }

  function accessorLabel(accessor) {
    if (accessor === 'android') {
      return t('settings.general.clients.accessor.android');
    }
    if (accessor === 'browser') {
      return t('settings.general.clients.accessor.browser');
    }
    if (accessor === 'desktop') {
      return t('settings.general.clients.accessor.desktop');
    }
    if (accessor === 'tray') {
      return t('settings.general.clients.accessor.tray');
    }
    if (accessor === 'tui') {
      return t('settings.general.clients.accessor.tui');
    }
    return t('settings.general.clients.accessor.unknown');
  }

  function connectedAtLabel(connectedAt) {
    if (!connectedAt) {
      return '';
    }
    const date = new Date(connectedAt);
    if (Number.isNaN(date.getTime())) {
      return '';
    }
    return formatDateTimeInApplicationZone(date, activeLocaleTag(), {
      dateStyle: 'medium',
      timeStyle: 'short',
    });
  }

  function clientDetail(row) {
    const parts = [];
    const device = [row.browser, row.os].filter(
      (part) => typeof part === 'string' && part.length > 0,
    );
    if (device.length > 0) {
      parts.push(device.join(' · '));
    }
    const since = connectedAtLabel(row.connectedAt);
    if (since) {
      parts.push(
        t('settings.general.clients.connectedAt', {
          time: since,
        }),
      );
    }
    return parts.join(' · ');
  }
</script>

{#if page === 'preferences'}
  <!-- The setup guide is an action, not a setting; the time zone moved to
       Appearance. -->
  <div class="s-group">
    <div class="s-row s-row--compact">
      <div class="s-row-info">
        <div class="s-row-label">
          {t('settings.general.setupGuide')}
        </div>
        <div class="s-row-desc">
          {t('settings.general.setupGuideDescription')}
        </div>
      </div>
      <div class="s-row-control">
        <Button
          variant="secondary"
          ariaLabel={t('settings.general.setupGuideAction')}
          onClick={onOpenSetupGuide}
        >
          {t('settings.general.setupGuideOpen')}
        </Button>
      </div>
    </div>
  </div>
{:else}
  <!-- The one setting comes first; the read-only facts about this server
       follow as plain values. -->
  <div class="s-group">
    <div
      class="s-row s-row--compact"
      data-setting-path="server.keep_awake"
      data-setting-options="true false"
    >
      <div class="s-row-info">
        <div class="s-row-label">
          {t('settings.general.keepAwake')}
          <InfoHint text={t('settings.general.keepAwakeHelp')} />
        </div>
      </div>
      <div class="s-row-control">
        <Toggle
          checked={keepAwakeValue}
          ariaLabel={t('settings.general.keepAwake')}
          onChange={handleKeepAwakeChange}
        />
      </div>
    </div>
    <div
      class="s-row s-row--compact"
      data-setting-path="server.resume_interrupted_runs"
      data-setting-options="true false"
    >
      <div class="s-row-info">
        <div class="s-row-label">
          {t('settings.general.resumeInterruptedRuns')}
          <InfoHint text={t('settings.general.resumeInterruptedRunsHelp')} />
        </div>
      </div>
      <div class="s-row-control">
        <Toggle
          checked={resumeInterruptedRunsValue}
          ariaLabel={t('settings.general.resumeInterruptedRuns')}
          onChange={handleResumeInterruptedRunsChange}
        />
      </div>
    </div>
    <div class="s-row">
      <div class="s-row-info">
        <div class="s-row-label">
          {t('settings.general.version')}
        </div>
      </div>
      <div class="s-row-control server-fact">
        {#if buildKnown}
          <Button variant="tertiary" onClick={() => openChangelog?.()}
            >{buildValue}</Button
          >
        {:else}
          <span class="server-fact__value">{buildValue}</span>
        {/if}
        {#if buildKnown}
          <CopyButton
            class="server-fact__copy"
            text={buildCopyValue}
            label={t('settings.general.copyVersion')}
          />
        {/if}
      </div>
    </div>
    <div class="s-row">
      <div class="s-row-info">
        <div class="s-row-label">
          {t('settings.general.serverHost')}
        </div>
      </div>
      <div class="s-row-control server-fact">
        <span class="server-fact__value">{serverHostValue}</span>
      </div>
    </div>
    <div class="s-row">
      <div class="s-row-info">
        <div class="s-row-label">
          {t('settings.general.dataDirectory')}
          <InfoHint text={t('settings.general.dataDirectoryHelp')} />
        </div>
      </div>
      <div class="s-row-control server-fact">
        <span class="server-fact__value">{dataDirectoryValue}</span>
        {#if dataDirectoryKnown}
          <CopyButton
            class="server-fact__copy"
            text={dataDirectoryValue}
            label={t('settings.general.copyDataDirectory')}
          />
        {/if}
      </div>
    </div>
  </div>

  {@render saveFooter()}

  <header class="s-section__head s-section__head--inner">
    <h3 class="s-section__title">
      {t('settings.general.clients.title')}
    </h3>
  </header>

  {#if clientsError}
    <Banner variant="error">{clientsError}</Banner>
  {:else if !clientsLoaded}
    <Banner variant="neutral">
      {t('settings.general.clients.loading')}
    </Banner>
  {:else if clientRows.length === 0}
    <EmptyState
      density="compact"
      description={t('settings.general.clients.empty')}
    />
  {:else}
    <!-- Every listed client is connected, so rows carry no status chip. -->
    <div class="s-group s-clients-list">
      {#each clientRows as row (row.id)}
        <div
          class="s-row s-row--compact s-client-row"
          class:s-client-row--own={row.isOwn}
        >
          <div class="s-row-info">
            <div class="s-client-row__head">
              <span class="s-row-label">{accessorLabel(row.accessor)}</span>
              {#if row.isOwn}
                <StatusChip variant="info">
                  {t('settings.general.clients.thisWindow')}
                </StatusChip>
              {/if}
            </div>
            <div class="s-row-desc">{clientDetail(row)}</div>
          </div>
        </div>
      {/each}
    </div>
  {/if}
{/if}

<!-- The save state covers only the editable rows (time zone or keep-awake);
     it renders on the section heading line, after those rows in DOM order. -->
{#snippet saveFooter()}
  <div class="s-footer">
    <SaveStatus
      {saving}
      pending={autosave.participant.hasChanges()}
      onClick={() => autosave.participant.runSave('manual')}
    />
  </div>
{/snippet}

<style>
  /* Read-only server facts read as plain values, not as input boxes. They
     start where the page's controls start, so they line up with the fields
     on other pages; the copy action sits at the row end. */
  .s-row > .s-row-control.server-fact {
    justify-content: flex-start;
    gap: 8px;
  }

  .server-fact__value {
    flex: 1 1 auto;
    min-width: 0;
    color: var(--text-med);
    font-family: var(--font-mono);
    font-size: var(--fs-mono-sm);
    line-height: 1.5;
    overflow-wrap: anywhere;
  }

  .server-fact :global(.server-fact__copy) {
    flex-shrink: 0;
  }
</style>
