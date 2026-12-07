<script>
  import {
    getSettings as reloadDraftSettings,
    updateSettings as submitDraftSettings,
  } from '$lib/api.js';

  import { onDestroy, onMount, untrack } from 'svelte';

  import AgentModelSettings from '../agents/AgentModelSettings.svelte';
  import { formatSkillTime } from '../skills/skillRecords.js';
  import Banner from '../ui/Banner.svelte';
  import Button from '../ui/Button.svelte';
  import InfoHint from '../ui/InfoHint.svelte';
  import SaveStatus from '../ui/SaveStatus.svelte';
  import TextField from '../ui/TextField.svelte';
  import Toggle from '../ui/Toggle.svelte';
  import { librarianOverview, listConnections, listModels } from '$lib/api.js';
  import { createBuiltinAgentEditor } from './builtinAgentEditor.svelte.js';
  import {
    createDebouncedAutosave,
    useAutosaveContext,
  } from '$lib/autosave.js';
  import { t } from '$lib/i18n.js';
  import {
    LIBRARIAN_AGENT_ID,
    librarianMergeText,
    librarianProblemText,
    librarianTriggerText,
  } from '$lib/librarian.js';
  import { createSettingsEditorDraft } from '$lib/settingsEditorDraft.svelte.js';
  import { createModelCatalogLoader } from '$lib/modelSelection.js';

  // Skill maintenance: the `librarian` settings section (the schedule, when
  // unused background-made Skills are retired, whether a pass merges
  // overlapping Skills), the Model settings of the Librarian, a hidden Agent
  // of its own that runs the merges (saved with `agent.update`), and its
  // recent passes over all Agents, each opening the Librarian Session of its
  // merge. A pass started by hand from the Skills manager uses the settings
  // even while the schedule is off.

  const noop = () => {};

  const LIBRARIAN_SETTING_DEFAULTS = Object.freeze({
    enabled: true,
    interval_days: 7,
    archive_after_days: 90,
    consolidate: true,
  });
  const SWITCH_FIELDS = ['enabled', 'consolidate'];
  const DAY_FIELDS = ['interval_days', 'archive_after_days'];
  const MIN_DAYS = 1;
  const MAX_DAYS = 3650;

  function validDays(value) {
    return Number.isInteger(value) && value >= MIN_DAYS && value <= MAX_DAYS;
  }

  function daysOr(value, fallback) {
    const parsed = Number(value);
    return validDays(parsed) ? parsed : fallback;
  }

  function getLibrarianSettings(rawSettings) {
    const librarian = rawSettings?.librarian ?? {};
    const result = {};
    for (const field of SWITCH_FIELDS)
      result[field] =
        typeof librarian[field] === 'boolean'
          ? librarian[field]
          : LIBRARIAN_SETTING_DEFAULTS[field];
    for (const field of DAY_FIELDS)
      result[field] = daysOr(
        librarian[field],
        LIBRARIAN_SETTING_DEFAULTS[field],
      );
    return result;
  }

  let {
    settings = null,
    agents = [],
    onCommit = noop,
    onError = noop,
    onOpenSession = noop,
    modelsRefreshToken = 0,
    agentsRefreshToken = 0,
    skillsRefreshToken = 0,
  } = $props();

  let librarianSettings = $state(untrack(() => getLibrarianSettings(settings)));
  let saving = $state(false);
  const librarianDraft = createSettingsEditorDraft({
    reload: reloadDraftSettings,
    submit: submitDraftSettings,
    getSettings: () => settings,
    onError: (message) => onError(message),
    fromSettings: getLibrarianSettings,
    read: () => librarianSettings,
    write: (next) => (librarianSettings = next),
    toPayload: (values) => ({
      librarian: getLibrarianSettings({ librarian: values }),
    }),
  });

  let availableModels = $state([]);
  let availableConnections = $state([]);
  const modelCatalogLoader = createModelCatalogLoader({
    listModels,
    listConnections,
    applyCatalogs: (catalogs) => {
      availableModels = catalogs.models;
      availableConnections = catalogs.connections;
    },
  });

  // The Librarian Agent and its Model draft. `overview` says whether it is
  // available; an Agent of the user that holds its id is never edited here.
  let overview = $state(null);
  let overviewError = $state('');
  let passesOpen = $state(false);
  const agentEditor = createBuiltinAgentEditor({
    agentId: LIBRARIAN_AGENT_ID,
    builtin: 'librarian',
    onError: (message) => onError(message),
  });
  let disposed = false;
  let overviewVersion = 0;
  let agentVersion = 0;

  let problem = $derived(
    typeof overview?.problem === 'string' ? overview.problem : '',
  );
  let passes = $derived(
    Array.isArray(overview?.passes)
      ? overview.passes.filter((pass) => pass && typeof pass === 'object')
      : [],
  );
  let runningName = $derived(agentName(overview?.running));
  let runningSessionId = $derived(
    typeof overview?.running_session_id === 'string'
      ? overview.running_session_id
      : '',
  );
  let saveDisabled = $derived(
    saving ||
      librarianSettingsMatch(librarianSettings, getLibrarianSettings(settings)),
  );
  const autosaveContext = useAutosaveContext();
  const librarianAutosave = createDebouncedAutosave({
    getSnapshot: () => ({ ...librarianSettings }),
    hasChanges: () =>
      !librarianSettingsMatch(
        librarianSettings,
        getLibrarianSettings(settings),
      ),
    save: saveLibrarianSettings,
  });
  const unregisterLibrarianAutosave = autosaveContext.register(
    librarianAutosave.participant,
  );
  $effect(() => {
    if (saveDisabled) {
      return;
    }

    librarianAutosave.scheduleRun();

    return () => {
      librarianAutosave.cancelPendingTimer();
    };
  });

  onMount(() => {
    void loadModelCatalogs();
    void loadLibrarian();
  });
  onDestroy(() => {
    modelCatalogLoader.invalidate();
    disposed = true;
    unregisterLibrarianAutosave();
    librarianAutosave.cancelPendingTimer();
  });

  watchToken(
    () => modelsRefreshToken,
    () => void loadModelCatalogs(),
  );
  // A pass starts and ends as a Skills change.
  watchToken(
    () => skillsRefreshToken,
    () => void loadOverview(),
  );
  watchToken(
    () => agentsRefreshToken,
    () => void loadLibrarian(),
  );

  // Runs `reload` when the token changes after mount.
  function watchToken(read, reload) {
    let last = null;
    $effect(() => {
      const token = read();
      if (last === null) {
        last = token;
        return;
      }
      if (token !== last) {
        last = token;
        untrack(reload);
      }
    });
  }

  async function loadModelCatalogs() {
    try {
      await modelCatalogLoader.load();
    } catch (error) {
      onError(`${t('settings.models.loadError')} ${error.message}`);
    }
  }

  async function loadOverview() {
    const current = ++overviewVersion;
    try {
      const result = await librarianOverview();
      if (disposed || current !== overviewVersion) return null;
      overview = result ?? {};
      if (typeof overview.problem === 'string') agentEditor.clear();
      overviewError = '';
      return overview;
    } catch (error) {
      if (!disposed && current === overviewVersion) {
        if (!overviewError && error.message) passesOpen = true;
        overviewError = error.message;
      }
      return null;
    }
  }

  // The overview first: while the Librarian is unavailable, `agent.get
  // librarian` may name an Agent of the user.
  async function loadLibrarian() {
    const current = ++agentVersion;
    const result = await loadOverview();
    if (disposed || current !== agentVersion || !result) return;
    if (typeof result.problem === 'string') {
      agentEditor.clear();
      return;
    }
    await agentEditor.load();
  }

  function agentName(agentId) {
    if (typeof agentId !== 'string' || !agentId) return '';
    return agents.find((agent) => agent?.id === agentId)?.name || agentId;
  }

  function passAgentName(pass) {
    return pass.agent_name || agentName(pass.agent_id);
  }

  function passText(pass) {
    return [
      t('skills.librarian.passValue', {
        time: formatSkillTime(pass.finished_at),
        trigger: librarianTriggerText(pass),
      }),
      librarianMergeText(pass),
    ].join(' · ');
  }

  // The closed Recent passes row says what runs now or how many passes
  // it lists.
  function passesSummary() {
    if (overviewError) return '';
    if (!overview) return t('settings.librarian.passesLoading');
    if (runningName)
      return t('settings.librarian.running', { name: runningName });
    if (passes.length === 0) return t('settings.librarian.passesEmpty');
    return String(passes.length);
  }

  function librarianSettingsMatch(left, right) {
    const normalizedLeft = getLibrarianSettings({ librarian: left });
    const normalizedRight = getLibrarianSettings({ librarian: right });

    return [...SWITCH_FIELDS, ...DAY_FIELDS].every(
      (field) => normalizedLeft[field] === normalizedRight[field],
    );
  }

  function setSwitch(field, next) {
    librarianSettings = { ...librarianSettings, [field]: next };
    onError('');
  }

  function handleDaysInput(field, next) {
    if (next === '') {
      librarianSettings = { ...librarianSettings, [field]: next };
      onError('');
      return;
    }
    const numberValue = Number(next);
    if (validDays(numberValue)) {
      librarianSettings = { ...librarianSettings, [field]: numberValue };
      onError('');
    }
  }

  async function saveLibrarianSettings() {
    if (
      librarianSettingsMatch(librarianSettings, getLibrarianSettings(settings))
    ) {
      return true;
    }

    return librarianDraft.save({
      onCommit,
      onError,
      setSaving: (value) => (saving = value),
    });
  }

  function saveNow() {
    void librarianAutosave.participant.runSave('manual');
    void agentEditor.participant.runSave('manual');
  }
</script>

<div class="s-group">
  <div class="s-row s-row--compact">
    <div class="s-row-info">
      <div class="s-row-label">
        {t('settings.librarian.enabled')}
        <InfoHint text={t('settings.librarian.enabledHelp')} />
      </div>
      <div class="s-row-desc">
        {t('settings.librarian.enabledDescription')}
      </div>
    </div>
    <div class="s-row-control">
      <Toggle
        checked={librarianSettings.enabled === true}
        ariaLabel={t('settings.librarian.enabled')}
        onChange={(next) => setSwitch('enabled', next)}
      />
    </div>
  </div>

  <!-- The interval only matters while the schedule is on. The hidden row
       stays mounted so settings search still finds it. A pass started by
       hand uses the rows below, so they stay visible. -->
  <div class="s-row s-row--compact" hidden={librarianSettings.enabled !== true}>
    <div class="s-row-info">
      <div class="s-row-label">
        {t('settings.librarian.interval')}
        <InfoHint text={t('settings.librarian.intervalHelp')} />
      </div>
      <div class="s-row-desc">
        {t('settings.librarian.intervalDescription')}
      </div>
    </div>
    <div class="s-row-control s-row-control--number">
      <TextField
        id="settings-librarian-interval"
        type="number"
        min={MIN_DAYS}
        max={MAX_DAYS}
        step="1"
        value={librarianSettings.interval_days}
        ariaLabel={t('settings.librarian.interval')}
        onInput={(next) => handleDaysInput('interval_days', next)}
      />
    </div>
  </div>

  <div class="s-row s-row--compact">
    <div class="s-row-info">
      <div class="s-row-label">
        {t('settings.librarian.archiveAfter')}
        <InfoHint text={t('settings.librarian.archiveAfterHelp')} />
      </div>
      <div class="s-row-desc">
        {t('settings.librarian.archiveAfterDescription')}
      </div>
    </div>
    <div class="s-row-control s-row-control--number">
      <TextField
        id="settings-librarian-archive-after"
        type="number"
        min={MIN_DAYS}
        max={MAX_DAYS}
        step="1"
        value={librarianSettings.archive_after_days}
        ariaLabel={t('settings.librarian.archiveAfter')}
        onInput={(next) => handleDaysInput('archive_after_days', next)}
      />
    </div>
  </div>

  <div class="s-row s-row--compact">
    <div class="s-row-info">
      <div class="s-row-label">
        {t('settings.librarian.consolidate')}
        <InfoHint text={t('settings.librarian.consolidateHelp')} />
      </div>
      <div class="s-row-desc">
        {t('settings.librarian.consolidateDescription')}
      </div>
    </div>
    <div class="s-row-control">
      <Toggle
        checked={librarianSettings.consolidate === true}
        ariaLabel={t('settings.librarian.consolidate')}
        onChange={(next) => setSwitch('consolidate', next)}
      />
    </div>
  </div>
</div>

<div class="s-footer">
  <SaveStatus
    saving={saving || agentEditor.saving}
    pending={librarianAutosave.participant.hasChanges() ||
      agentEditor.participant.hasChanges()}
    onClick={saveNow}
  />
</div>

<!-- The Librarian is a topic of its own: its heading is a section heading
     with the explanation behind the "?" (webui/design.md -> Configuration
     page design requirement). -->
<header class="s-section__head s-section__head--inner">
  <h3 class="s-section__title">
    {t('settings.librarian.agent')}
    <InfoHint text={t('settings.librarian.agentDescription')} />
  </h3>
</header>

{#if problem}
  <Banner variant="warn">
    {t('skills.librarian.unavailable', {
      problem: librarianProblemText(problem),
    })}
  </Banner>
{:else if agentEditor.loadError}
  <Banner variant="error"
    >{t('settings.librarian.agentLoadError')}
    {agentEditor.loadError}</Banner
  >
{:else if agentEditor.agent}
  <AgentModelSettings
    bind:formValues={agentEditor.form}
    {availableModels}
    {availableConnections}
    formErrors={agentEditor.formErrors}
    fieldError={agentEditor.fieldError}
    inheritSource={agentEditor.inheritSource}
    inheritDisplayValue={agentEditor.inheritDisplayValue}
    inheritedValue={agentEditor.inheritedValue}
    onModelDropdownOpenChange={modelCatalogLoader.trackPickerOpen}
    idPrefix="settings-librarian"
  >
    {@render passesDisclosure()}
  </AgentModelSettings>
{/if}
{#if problem || agentEditor.loadError || !agentEditor.agent}
  <div class="s-group">{@render passesDisclosure()}</div>
{/if}

<!-- The Librarian's passes belong to it, so they close its group: a
     disclosure row whose head says what is running or how many passes it
     lists. A load problem opens it to show the problem. -->
{#snippet passesDisclosure()}
  <details class="s-disclosure" data-librarian-passes bind:open={passesOpen}>
    <summary>
      <span class="s-row-label">
        {t('settings.librarian.passes')}
        <InfoHint
          text={t('settings.librarian.passesDescription')}
          ariaLabel={t('settings.specializedModels.aboutAria', {
            name: t('settings.librarian.passes'),
          })}
        />
      </span>
      <span class="s-disclosure__meta">{passesSummary()}</span>
    </summary>
    {#if overviewError}
      <div class="s-disclosure__body">
        <Banner variant="error"
          >{t('settings.librarian.passesError')} {overviewError}</Banner
        >
      </div>
    {:else if !overview}
      <p class="s-disclosure__body librarian-passes__note">
        {t('settings.librarian.passesLoading')}
      </p>
    {:else if !runningName && passes.length === 0}
      <p class="s-disclosure__body librarian-passes__note">
        {t('settings.librarian.passesEmpty')}
      </p>
    {:else}
      <div class="s-group__rows librarian-passes__rows">
        {#if runningName}
          <div class="s-row s-row--compact">
            <div class="s-row-info">
              <div class="s-row-desc">
                {t('settings.librarian.running', { name: runningName })}
              </div>
            </div>
            {#if runningSessionId}
              <div class="s-row-control">
                <Button
                  variant="secondary"
                  ariaLabel={t('settings.librarian.openRunningSessionLabel', {
                    name: runningName,
                  })}
                  onClick={() =>
                    onOpenSession(LIBRARIAN_AGENT_ID, runningSessionId)}
                  >{t('settings.librarian.openSession')}</Button
                >
              </div>
            {/if}
          </div>
        {/if}
        {#each passes as pass (`${pass.agent_id}:${pass.started_at}`)}
          <div class="s-row s-row--compact">
            <div class="s-row-info">
              <div class="s-row-label">{passAgentName(pass)}</div>
              <div class="s-row-desc">{passText(pass)}</div>
            </div>
            {#if typeof pass.session_id === 'string' && pass.session_id}
              <div class="s-row-control">
                <Button
                  variant="secondary"
                  ariaLabel={t('settings.librarian.openSessionLabel', {
                    name: passAgentName(pass),
                    time: formatSkillTime(pass.finished_at),
                  })}
                  onClick={() =>
                    onOpenSession(LIBRARIAN_AGENT_ID, pass.session_id)}
                  >{t('settings.librarian.openSession')}</Button
                >
              </div>
            {/if}
          </div>
        {/each}
      </div>
    {/if}
  </details>
{/snippet}

<style>
  .librarian-passes__note {
    color: var(--text-lo);
    font-size: var(--fs-body-sm);
  }

  .librarian-passes__rows {
    border-top: 1px solid var(--border);
  }
</style>
