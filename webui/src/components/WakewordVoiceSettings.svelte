<script>
  import {
    bridgeErrorMessage,
    errorMessage,
    voiceIndicator,
  } from './voice/voiceLabels.js';
  import './voice/voice.css';
  import { t } from '$lib/i18n.js';
  import Toggle from './ui/Toggle.svelte';
  import Banner from './ui/Banner.svelte';
  import Button from './ui/Button.svelte';
  import InfoHint from './ui/InfoHint.svelte';
  import SaveStatus from './ui/SaveStatus.svelte';
  import StatusChip from './ui/StatusChip.svelte';
  import Dropdown from './Dropdown.svelte';
  import SessionPicker from './sessions/SessionPicker.svelte';
  import ConfirmDialog from './ui/ConfirmDialog.svelte';
  import {
    isDesktopAccessor,
    retryVoice,
    setVoiceEnabled,
  } from '$lib/desktopBridge.js';
  import { overlappingPhraseConflicts } from '$lib/wakewordSettings.js';
  import { createWakewordDraft } from './voice/wakewordDraft.svelte.js';
  import { createWakewordModels } from './voice/wakewordModels.svelte.js';
  import { createWakewordCalibration } from './voice/wakewordCalibration.svelte.js';
  import WakewordCatalog from './voice/WakewordCatalog.svelte';
  import VoicePhraseCard from './voice/VoicePhraseCard.svelte';
  import VoiceUnavailablePhraseCard from './voice/VoiceUnavailablePhraseCard.svelte';
  import WakewordCalibration from './voice/WakewordCalibration.svelte';

  const SESSION_BEHAVIOR_OPTIONS = Object.freeze([
    {
      value: 'active',
      label: t('settings.voice.sessionBehaviorActive'),
    },
    {
      value: 'new',
      label: t('settings.voice.sessionBehaviorNew'),
    },
  ]);

  let {
    active = true,
    agents = [],
    projects = [],
    // The Desktop advertises wakeword support (any Voice bridge version).
    wakewordAvailable = false,
    // The app-level Desktop Voice owner: `{available, status, adopt,
    // refresh}`; null outside the Desktop app.
    desktopVoice = null,
    onToast = () => {},
  } = $props();

  const editor = createWakewordDraft(() => desktopVoice, errorToast);
  const catalog = createWakewordModels(
    editor,
    (notice) => onToast(notice),
    errorToast,
  );
  const tuning = createWakewordCalibration(editor, () => active, errorToast);
  const voiceReady = $derived(editor.ready);
  const draft = $derived(editor.draft);
  const status = $derived(editor.status);
  const wakewordModels = $derived(catalog.models);
  const modelActionBusy = $derived(catalog.busy);
  const calibration = $derived(tuning.current);
  let modelFileInput = $state();
  let enablePending = $state(null);
  let enableError = $state(null);
  let deleteConfirmModel = $state(null);
  let catalogOpen = $state(false);
  let selectedModels = $derived(
    (draft?.selected_model_ids ?? [])
      .map((id) => wakewordModels.find((model) => model.id === id))
      .filter(Boolean),
  );

  let updateRequired = $derived(
    !voiceReady && isDesktopAccessor() && wakewordAvailable,
  );
  let loaded = $derived(status !== null && draft !== null && catalog.loaded);
  let limits = $derived(status?.limits ?? null);
  let maxActivePhrases = $derived(limits?.max_active_phrases ?? null);
  let calibrating = $derived(calibration !== null);
  let enableBusy = $derived(enablePending !== null);
  let enabled = $derived(enablePending ?? status?.enabled ?? false);
  let indicator = $derived(voiceIndicator(status));
  let savedActiveIds = $derived(
    new Set((status?.phrases ?? []).map((phrase) => phrase.model_id)),
  );
  let phraseProblems = $derived(
    new Map(
      (status?.phrases ?? []).map((phrase) => [
        phrase.model_id,
        phrase.problem,
      ]),
    ),
  );
  let modelLabels = $derived(
    new Map(wakewordModels.map((model) => [model.id, model.label])),
  );
  // Active phrases whose model is not in the catalog (its file was removed
  // or no longer loads): they cannot be tuned, only deactivated.
  let unavailablePhrases = $derived.by(() => {
    if (!catalog.loaded || !draft) return [];
    const statusLabels = new Map(
      (status?.selected_phrases ?? status?.phrases ?? []).map((phrase) => [
        phrase.model_id,
        phrase.label,
      ]),
    );
    return draft.selected_model_ids
      .filter((modelId) => !modelLabels.has(modelId))
      .map((modelId) => ({ modelId, label: statusLabels.get(modelId) ?? '' }));
  });
  let conflicts = $derived(
    draft ? overlappingPhraseConflicts(draft, wakewordModels) : new Map(),
  );
  let agentOptions = $derived(
    agents.map((agent) => ({
      value: agent.id,
      label: agent.name || agent.id,
    })),
  );
  let fixedSessionSupported = $derived(
    status?.session_behaviors?.includes('fixed') ?? false,
  );
  let sessionBehaviorOptions = $derived(
    fixedSessionSupported
      ? [
          ...SESSION_BEHAVIOR_OPTIONS,
          { value: 'fixed', label: t('sessionPicker.choice') },
        ]
      : SESSION_BEHAVIOR_OPTIONS,
  );
  // "Fixed Session" chosen as the default while no Session is picked yet:
  // nothing is saved until one is.
  let defaultFixedPending = $state(false);
  let defaultSessionPending = $derived(
    defaultFixedPending && draft?.default_session_behavior !== 'fixed',
  );
  let defaultSessionChoice = $derived(
    defaultSessionPending
      ? 'fixed'
      : (draft?.default_session_behavior ?? 'active'),
  );
  let defaultAgentOptions = $derived([
    { value: '', label: t('settings.voice.noDefaultAgent') },
    ...agentOptions,
    ...(draft?.default_agent_id &&
    !agentOptions.some((option) => option.value === draft.default_agent_id)
      ? [
          {
            value: draft.default_agent_id,
            label: draft.default_agent_id,
            secondaryLabel: t('settings.voice.agentUnavailable'),
            disabled: true,
          },
        ]
      : []),
  ]);
  let attention = $derived.by(() => {
    if (!status) return null;
    if (status.mode === 'unavailable')
      return { warn: false, code: 'voice_stack_unavailable', retry: false };
    if (status.state === 'error')
      return { warn: false, code: status.error_code, retry: true };
    if (status.state === 'microphone_disconnected')
      return {
        warn: true,
        code: status.error_code ?? 'microphone_unavailable',
        retry: true,
      };
    // A refused enable stays visible until the next toggle or until Voice
    // is enabled.
    if (enableError && !status.enabled)
      return { warn: false, code: enableError, retry: false };
    return null;
  });
  // Echo cancellation is set with the shared microphone; this is what the
  // running capture does with it.
  let echo = $derived.by(() => {
    if (!status) return null;
    if (!status.echo_cancellation.enabled)
      return {
        variant: 'neutral',
        label: t('settings.voice.echoOff'),
        detail: t('settings.voice.echoOffDetail'),
      };
    switch (status.echo_cancellation.state) {
      case 'starting':
        return {
          variant: 'neutral',
          label: t('settings.voice.echoStarting'),
          detail: t('settings.voice.echoStartingDetail'),
        };
      case 'active':
        return {
          variant: 'success',
          label: t('settings.voice.echoActive'),
          detail: '',
        };
      case 'no_reference':
        return {
          variant: 'warn',
          label: t('settings.voice.echoNoReference'),
          detail: t('settings.voice.echoNoReferenceDetail'),
        };
      case 'unavailable':
        return {
          variant: 'warn',
          label: t('settings.voice.echoUnavailable'),
          detail: t('settings.voice.echoUnavailableDetail'),
        };
      default:
        return null;
    }
  });

  // Changes that restart listening wait while a calibration or a model
  // action runs.
  let captureLocked = $derived(
    !loaded ||
      calibrating ||
      tuning.starting !== null ||
      modelActionBusy ||
      enableBusy,
  );
  let routingLocked = $derived(!loaded || modelActionBusy);

  function errorToast(error, title = null) {
    onToast({
      title: title ?? t('errors.generic'),
      message: bridgeErrorMessage(error),
      variant: 'error',
    });
  }

  async function handleEnabledChange() {
    if (enableBusy || !status) return;
    const next = !enabled;
    enablePending = next;
    enableError = null;
    try {
      const result = await setVoiceEnabled(next);
      enableError = result.error_code;
      await desktopVoice?.refresh();
    } catch (error) {
      errorToast(error);
    } finally {
      enablePending = null;
    }
  }

  function changeDefaultSession(behavior) {
    if (behavior === 'fixed') {
      defaultFixedPending = draft.default_session_behavior !== 'fixed';
      return;
    }
    defaultFixedPending = false;
    editor.edit({
      default_session_behavior: behavior,
      default_session_id: null,
    });
  }

  function pickDefaultSession(sessionId) {
    defaultFixedPending = false;
    editor.edit({
      default_session_behavior: 'fixed',
      default_session_id: sessionId,
    });
  }

  function handlePhraseToggle(modelId, checked) {
    const ids = draft.active_model_ids;
    const isActive = ids.includes(modelId);
    if (checked === isActive) return;
    if (
      checked &&
      (maxActivePhrases === null || ids.length >= maxActivePhrases)
    )
      return;

    editor.edit({
      active_model_ids: checked
        ? [...ids, modelId]
        : ids.filter((activeId) => activeId !== modelId),
    });
  }

  function removeSelection(modelId) {
    editor.edit({
      selected_model_ids: draft.selected_model_ids.filter(
        (id) => id !== modelId,
      ),
      active_model_ids: draft.active_model_ids.filter((id) => id !== modelId),
    });
  }

  function calibrateDisabled(modelId) {
    if (!savedActiveIds.has(modelId)) return null;
    return (
      captureLocked ||
      status.mode !== 'real' ||
      !status.enabled ||
      status.state !== 'listening' ||
      status.recording !== null
    );
  }

  function calibrateDisabledReason() {
    if (tuning.starting !== null || calibrating)
      return t('settings.voice.calibrationAlreadyRunning');
    if (status?.recording) return t('settings.voice.calibrationCommandBusy');
    if (
      status?.mode !== 'real' ||
      !status?.enabled ||
      status?.state !== 'listening'
    )
      return t('settings.voice.calibrationNeedsListening');
    return null;
  }

  function chooseWakewordModelFile() {
    modelFileInput?.click();
  }

  async function confirmDeleteWakewordModel() {
    const model = deleteConfirmModel;
    deleteConfirmModel = null;
    await catalog.remove(model);
  }

  async function handleRetry() {
    try {
      await retryVoice();
      await desktopVoice?.refresh();
    } catch (error) {
      errorToast(error, t('settings.voice.retryFailed'));
    }
  }
</script>

<div class="voice-settings">
  {#if !voiceReady}
    <!-- Browsers and Desktop apps without Voice only learn where wakeword
         listening is set up. -->
    <div class="s-group">
      <div class="s-row">
        <div class="s-row-info">
          <div class="s-row-label">
            {t('settings.voice.enabled')}
          </div>
          <div class="s-row-desc">
            {updateRequired
              ? t('settings.voice.desktopUpdateRequired')
              : t('settings.voice.desktopOnly')}
          </div>
        </div>
      </div>
    </div>
  {:else}
    {#if status === null || catalog.loadFailed}
      <Banner variant="error" class="voice-attention-banner" role="alert">
        <div class="voice-attention-copy">
          <strong>
            {t('settings.voice.statusUnavailableTitle')}
          </strong>
          <p>
            {t('settings.voice.statusUnavailableMessage')}
          </p>
        </div>
      </Banner>
    {/if}

    <!-- Wakeword listening: the switch with the live listening state, the
         phrases and where their commands go, then the running audio input. -->
    <div class="s-group">
      <div class="s-row s-row--compact">
        <div class="s-row-info">
          <div class="s-row-label">
            {t('settings.voice.enabled')}
            <InfoHint
              text={t('settings.voice.enabledHelp')}
              ariaLabel={t('settings.voice.aboutAria', {
                name: t('settings.voice.enabled'),
              })}
            />
          </div>
        </div>
        <div class="s-row-control voice-listening-control">
          <span class="voice-state" aria-live="polite">
            <span
              class="voice-state-dot voice-dot--{indicator.tone}"
              aria-hidden="true"
            ></span>
            <span class="voice-state-label">{indicator.label}</span>
          </span>
          <Toggle
            checked={enabled}
            onChange={handleEnabledChange}
            disabled={!status ||
              enableBusy ||
              modelActionBusy ||
              calibrating ||
              tuning.starting !== null ||
              (!status.enabled && status.mode === 'unavailable')}
            ariaLabel={t('settings.voice.enabledAria')}
          />
        </div>
      </div>

      {#if status?.mode === 'mock'}
        <div class="s-group__block s-group__block--attached">
          <div class="voice-mock-warning" role="alert">
            {t('settings.voice.mockWarning')}
          </div>
        </div>
      {/if}

      {#if attention}
        <div class="s-group__block s-group__block--attached">
          <Banner
            variant={attention.warn ? 'warn' : 'error'}
            class="voice-attention-banner"
            role={attention.warn ? 'status' : 'alert'}
          >
            <div class="voice-attention-copy">
              <strong>
                {attention.warn
                  ? t('settings.voice.microphoneDisconnectedTitle')
                  : t('settings.voice.errorTitle')}
              </strong>
              <p>{errorMessage(attention.code)}</p>
            </div>
            {#if attention.retry}
              <Button
                variant="secondary"
                class="voice-retry"
                onClick={handleRetry}
              >
                {t('settings.voice.retry')}
              </Button>
            {/if}
          </Banner>
        </div>
      {/if}

      <!-- The phrase catalog: activation, sensitivity, action, calibration,
           and imported model management. -->
      <div class="s-row s-row--stacked">
        <div class="s-row-info">
          <div class="s-row-label">
            {t('settings.voice.models')}
            <InfoHint
              text={t('settings.voice.modelsHelp')}
              ariaLabel={t('settings.voice.aboutAria', {
                name: t('settings.voice.models'),
              })}
            />
          </div>
        </div>
        <div class="s-row-control voice-model-control">
          <div class="voice-model-list">
            {#each unavailablePhrases as phrase (phrase.modelId)}
              <VoiceUnavailablePhraseCard
                modelId={phrase.modelId}
                label={phrase.label}
                deactivateDisabled={captureLocked}
                onDeactivate={() => removeSelection(phrase.modelId)}
              />
            {/each}
            {#each selectedModels as model (model.id)}
              {@const active =
                draft?.active_model_ids.includes(model.id) ?? false}
              {@const phraseCalibration =
                calibration?.model_id === model.id ? calibration : null}
              <VoicePhraseCard
                {projects}
                {model}
                {active}
                sensitivity={draft?.model_sensitivities[model.id] ?? null}
                {limits}
                action={draft?.phrase_actions[model.id] ?? null}
                {agentOptions}
                defaultAgentId={draft?.default_agent_id ?? null}
                defaultSessionBehavior={draft?.default_session_behavior ??
                  'active'}
                defaultSessionId={draft?.default_session_id ?? null}
                {fixedSessionSupported}
                problem={savedActiveIds.has(model.id)
                  ? (phraseProblems.get(model.id) ?? null)
                  : null}
                conflicts={(conflicts.get(model.id) ?? []).map(
                  (modelId) => modelLabels.get(modelId) ?? modelId,
                )}
                toggleDisabled={captureLocked ||
                  (!active &&
                    (model.installed === false ||
                      maxActivePhrases === null ||
                      draft.active_model_ids.length >= maxActivePhrases))}
                sensitivityDisabled={captureLocked}
                routingDisabled={routingLocked}
                calibrateDisabled={calibrateDisabled(model.id)}
                calibrateDisabledReason={calibrateDisabledReason()}
                removeDisabled={captureLocked}
                onToggle={(checked) => handlePhraseToggle(model.id, checked)}
                onSensitivityInput={(value) =>
                  editor.setSensitivity(model.id, value)}
                onSensitivityCommit={() => void editor.save()}
                onActionChange={(action) =>
                  editor.setPhraseAction(model.id, action)}
                onCalibrate={() => tuning.start(model.id)}
                onRemove={() => removeSelection(model.id)}
                onDownload={() => {
                  catalogOpen = true;
                  void catalog.add(model.id);
                }}
                downloading={catalog.addingModelId === model.id}
                calibration={phraseCalibration ? calibrationPanel : null}
              />
              {#snippet calibrationPanel()}
                <WakewordCalibration
                  calibration={phraseCalibration}
                  label={model.label}
                  currentSensitivity={editor.savedSensitivity(model.id)}
                  onStatus={editor.adopt}
                  onApply={(value) => tuning.apply(model.id, value)}
                  {onToast}
                />
              {/snippet}
            {/each}
          </div>
          {#if selectedModels.length === 0 && unavailablePhrases.length === 0}
            <p class="voice-model-help">{t('settings.voice.selectionEmpty')}</p>
          {/if}
          {#if catalog.error && !catalogOpen}
            <Banner variant="error">{catalog.error}</Banner>
          {/if}
          <div class="voice-model-actions">
            <Button
              variant="secondary"
              disabled={captureLocked && !status?.model_download}
              onClick={() => {
                catalog.clearError();
                catalogOpen = true;
              }}
            >
              {t('settings.voice.addWakeword')}
            </Button>
            <span class="voice-model-limit">
              {#if maxActivePhrases !== null}
                {t('settings.voice.phraseLimit', {
                  count: draft?.active_model_ids.length ?? 0,
                  max: maxActivePhrases,
                })}
              {/if}
            </span>
            <input
              bind:this={modelFileInput}
              class="voice-model-file"
              type="file"
              accept=".tflite,application/octet-stream"
              onchange={catalog.importFile}
            />
          </div>
        </div>
      </div>

      <!-- Where commands go when a phrase names no Agent of its own. -->
      <div class="s-row">
        <div class="s-row-info">
          <div class="s-row-label">
            {t('settings.voice.defaultAgent')}
            <InfoHint
              text={t('settings.voice.defaultAgentHelp')}
              ariaLabel={t('settings.voice.aboutAria', {
                name: t('settings.voice.defaultAgent'),
              })}
            />
          </div>
          <div class="s-row-desc">
            {t('settings.voice.defaultAgentDescription')}
          </div>
        </div>
        <div class="s-row-control">
          <Dropdown
            value={draft?.default_agent_id ?? ''}
            options={defaultAgentOptions}
            ariaLabel={t('settings.voice.defaultAgent')}
            onValueChange={(value) =>
              editor.edit({ default_agent_id: value || null })}
            disabled={routingLocked}
          />
        </div>
      </div>

      <div class="s-row">
        <div class="s-row-info">
          <div class="s-row-label">
            {t('settings.voice.defaultSession')}
            <InfoHint
              text={t('settings.voice.defaultSessionHelp')}
              ariaLabel={t('settings.voice.aboutAria', {
                name: t('settings.voice.defaultSession'),
              })}
            />
          </div>
        </div>
        <div class="s-row-control">
          <Dropdown
            value={defaultSessionChoice}
            options={sessionBehaviorOptions}
            ariaLabel={t('settings.voice.defaultSession')}
            onValueChange={changeDefaultSession}
            disabled={routingLocked}
          />
        </div>
      </div>

      {#if defaultSessionChoice === 'fixed'}
        <div class="s-row">
          <div class="s-row-info">
            <label class="s-row-label" for="voice-default-fixed-session"
              >{t('sessionPicker.label')}</label
            >
            {#if !draft?.default_agent_id}
              <div class="s-row-desc">
                {t('settings.voice.fixedSessionNeedsAgent')}
              </div>
            {/if}
          </div>
          <div class="s-row-control">
            <SessionPicker
              {projects}
              id="voice-default-fixed-session"
              agentId={draft?.default_agent_id ?? ''}
              value={defaultSessionPending
                ? null
                : (draft?.default_session_id ?? null)}
              disabled={routingLocked}
              onValueChange={pickDefaultSession}
            />
          </div>
        </div>
      {/if}

      <!-- What the running capture does with the shared microphone settings,
           which are changed in the Microphone section. -->
      {#if status?.active_microphone}
        <div class="s-row s-row--compact">
          <div class="s-row-info">
            <div class="s-row-label">
              {t('settings.voice.activeMicrophone')}
            </div>
          </div>
          <div class="s-row-control voice-active-microphone">
            {status.active_microphone.name}
          </div>
        </div>
      {/if}

      {#if echo}
        <div class="s-row s-row--compact">
          <div class="s-row-info">
            <div class="s-row-label">
              {t('settings.microphone.echoCancellation')}
            </div>
            <!-- Only a state that lets speaker output through is explained. -->
            {#if echo.detail}
              <div class="s-row-desc">{echo.detail}</div>
            {/if}
          </div>
          <div class="s-row-control voice-echo-control">
            <StatusChip variant={echo.variant}>{echo.label}</StatusChip>
          </div>
        </div>
      {/if}
    </div>
  {/if}
</div>

<!-- The section's save state: the Desktop Voice configuration saves as it
     changes. -->
<div class="s-footer">
  <SaveStatus
    saving={editor.saving}
    pending={editor.participant.hasChanges()}
    onClick={() => editor.participant.runSave('manual')}
  />
</div>

{#if catalogOpen && active}
  <WakewordCatalog
    models={wakewordModels}
    selectedIds={draft?.selected_model_ids ?? []}
    activeIds={draft?.active_model_ids ?? []}
    busy={modelActionBusy}
    addingModelId={catalog.addingModelId}
    download={status?.model_download}
    onCancelDownload={catalog.cancelDownload}
    error={catalog.error}
    onAdd={catalog.add}
    onImport={chooseWakewordModelFile}
    onDelete={(model) => (deleteConfirmModel = model)}
    onClose={() => {
      catalogOpen = false;
      catalog.clearError();
    }}
  />
{/if}

{#if deleteConfirmModel}
  <ConfirmDialog
    title={t('settings.voice.deleteConfirmTitle', {
      name: deleteConfirmModel.label,
    })}
    body={t('settings.voice.deleteConfirm')}
    confirmLabel={t('common.delete')}
    onConfirm={confirmDeleteWakewordModel}
    onCancel={() => (deleteConfirmModel = null)}
  />
{/if}
