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
  import { onDestroy, untrack } from 'svelte';
  import {
    createAutosaveParticipant,
    useAutosaveContext,
  } from '$lib/autosave.js';
  import {
    addWakewordModel,
    cancelWakewordModelDownload,
    desktopErrorCode,
    deleteWakewordModel,
    importWakewordModel,
    isDesktopAccessor,
    isDesktopDeclined,
    listWakewordModels,
    retryVoice,
    setVoiceEnabled,
    startVoiceCalibration,
    stopVoiceCalibration,
    updateVoiceConfig,
  } from '$lib/desktopBridge.js';
  import {
    buildVoiceConfigChanges,
    cloneVoiceConfig,
    overlappingPhraseConflicts,
    rebaseVoiceConfig,
    voiceConfigFromStatus,
  } from '$lib/wakewordSettings.js';
  import WakewordCatalog from './voice/WakewordCatalog.svelte';
  import VoicePhraseCard from './voice/VoicePhraseCard.svelte';
  import VoiceUnavailablePhraseCard from './voice/VoiceUnavailablePhraseCard.svelte';
  import WakewordCalibration from './voice/WakewordCalibration.svelte';

  const MAX_CUSTOM_WAKEWORD_MODEL_BYTES = 20 * 1024 * 1024;
  const VOICE_LIST_RETRY_MS = 3000;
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

  // The Desktop status is authoritative. `baseline` is the configuration of
  // the last applied snapshot, `draft` the edited one; `appliedSequence`
  // keeps an older snapshot from replacing a newer one.
  let draft = $state(null);
  let baseline = $state(null);
  let appliedSequence = -1;
  let wakewordModels = $state([]);
  let listsLoaded = $state(false);
  let listsError = $state(false);
  let listsLoading = false;
  let listsRetryTimer = null;
  let destroyed = false;
  let saving = $state(false);
  let modelFileInput = $state();
  let modelActionState = $state('idle');
  let enablePending = $state(null);
  let enableError = $state(null);
  let calibrationStarting = $state(null);
  let calibrationStopping = null;
  let deleteConfirmModel = $state(null);
  let catalogOpen = $state(false);
  let addingModelId = $state(null);
  let catalogError = $state(null);
  let selectedModels = $derived(
    (draft?.selected_model_ids ?? [])
      .map((id) => wakewordModels.find((model) => model.id === id))
      .filter(Boolean),
  );

  let voiceReady = $derived(
    isDesktopAccessor() && desktopVoice?.available === true,
  );
  let updateRequired = $derived(
    !voiceReady && isDesktopAccessor() && wakewordAvailable,
  );
  let status = $derived(voiceReady ? desktopVoice.status : null);
  let loaded = $derived(status !== null && draft !== null && listsLoaded);
  let limits = $derived(status?.limits ?? null);
  let maxActivePhrases = $derived(limits?.max_active_phrases ?? null);
  let calibration = $derived(status?.calibration ?? null);
  let calibrating = $derived(calibration !== null);
  let modelActionBusy = $derived(
    modelActionState !== 'idle' || Boolean(status?.model_download),
  );
  let downloadWasRunning = false;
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
    if (!listsLoaded || !draft) return [];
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

  let dirty = $derived(
    draft !== null &&
      baseline !== null &&
      Object.keys(buildVoiceConfigChanges(draft, baseline)).length > 0,
  );
  // Changes that restart listening wait while a calibration or a model
  // action runs.
  let captureLocked = $derived(
    !loaded ||
      calibrating ||
      calibrationStarting !== null ||
      modelActionBusy ||
      enableBusy,
  );
  let routingLocked = $derived(!loaded || modelActionBusy);

  const autosaveContext = useAutosaveContext();
  const voiceAutosave = createAutosaveParticipant({
    getSnapshot: () => (draft ? cloneVoiceConfig(draft) : null),
    hasChanges: () => voiceReady && dirty,
    save: persistDraft,
  });
  const unregisterVoiceAutosave = autosaveContext.register(voiceAutosave);

  // Apply a status snapshot to the draft: unedited values follow it, edits
  // stay. Idempotent per sequence.
  function syncFromStatus(snapshot) {
    if (!snapshot || (baseline && snapshot.sequence <= appliedSequence)) return;
    const next = voiceConfigFromStatus(snapshot);
    draft =
      draft && baseline
        ? rebaseVoiceConfig(draft, baseline, next)
        : cloneVoiceConfig(next);
    baseline = next;
    appliedSequence = snapshot.sequence;
  }

  // A snapshot a bridge call returned: hand it to the app-level owner, which
  // keeps the newest one, and apply whatever is current.
  function adoptStatus(snapshot) {
    desktopVoice?.adopt(snapshot);
    syncFromStatus(desktopVoice?.status ?? snapshot);
  }

  $effect(() => {
    const snapshot = status;
    untrack(() => syncFromStatus(snapshot));
  });

  $effect(() => {
    const running = Boolean(status?.model_download);
    untrack(() => {
      if (downloadWasRunning && !running) void loadLists();
      downloadWasRunning = running;
    });
  });

  $effect(() => {
    if (!voiceReady) return;
    untrack(() => {
      if (!listsLoaded) void loadLists();
    });
  });

  $effect(() => {
    // Settings keeps visited sections mounted while another section is shown.
    if (!active && calibration !== null) {
      untrack(() => void releaseCalibration().catch(errorToast));
    }
  });

  function releaseCalibration() {
    if (calibrationStopping) return calibrationStopping;
    calibrationStopping = stopVoiceCalibration()
      .then((snapshot) => {
        desktopVoice?.adopt(snapshot);
        if (!destroyed) syncFromStatus(desktopVoice?.status ?? snapshot);
      })
      .finally(() => {
        calibrationStopping = null;
      });
    return calibrationStopping;
  }

  onDestroy(() => {
    destroyed = true;
    unregisterVoiceAutosave();
    if (listsRetryTimer !== null) {
      clearTimeout(listsRetryTimer);
      listsRetryTimer = null;
    }
    // Commands stay paused while a calibration runs; leaving the panel ends it.
    if (untrack(() => calibrating)) void releaseCalibration().catch(errorToast);
  });

  async function loadLists() {
    if (destroyed || listsLoading) return;
    listsLoading = true;
    try {
      const availableModels = await listWakewordModels();
      if (destroyed) return;
      wakewordModels = availableModels;
      listsLoaded = true;
      listsError = false;
    } catch {
      if (destroyed) return;
      listsError = true;
      if (listsRetryTimer === null) {
        listsRetryTimer = setTimeout(() => {
          listsRetryTimer = null;
          void loadLists();
        }, VOICE_LIST_RETRY_MS);
      }
    } finally {
      listsLoading = false;
    }
  }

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

  async function persistDraft() {
    if (!draft || !baseline) return true;
    const changes = buildVoiceConfigChanges(draft, baseline);
    if (Object.keys(changes).length === 0) return true;
    const submitted = cloneVoiceConfig(draft);
    saving = true;
    try {
      const snapshot = await updateVoiceConfig(changes);
      if (destroyed) return true;
      desktopVoice?.adopt(snapshot);
      const current = desktopVoice?.status;
      const latest =
        current && current.sequence >= snapshot.sequence ? current : snapshot;
      // Everything submitted is saved as the Desktop reports it; edits made
      // while the save ran stay in the draft.
      const saved = voiceConfigFromStatus(latest);
      draft = rebaseVoiceConfig(draft, submitted, saved);
      baseline = saved;
      appliedSequence = latest.sequence;
      return true;
    } catch (error) {
      if (!destroyed) errorToast(error);
      return false;
    } finally {
      saving = false;
    }
  }

  function saveConfig() {
    return voiceAutosave.runSave('manual', { force: true });
  }

  function editDraft(changes) {
    draft = { ...draft, ...changes };
    void saveConfig();
  }

  function changeDefaultSession(behavior) {
    if (behavior === 'fixed') {
      defaultFixedPending = draft.default_session_behavior !== 'fixed';
      return;
    }
    defaultFixedPending = false;
    editDraft({ default_session_behavior: behavior, default_session_id: null });
  }

  function pickDefaultSession(sessionId) {
    defaultFixedPending = false;
    editDraft({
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

    editDraft({
      active_model_ids: checked
        ? [...ids, modelId]
        : ids.filter((activeId) => activeId !== modelId),
    });
  }

  function removeSelection(modelId) {
    editDraft({
      selected_model_ids: draft.selected_model_ids.filter(
        (id) => id !== modelId,
      ),
      active_model_ids: draft.active_model_ids.filter((id) => id !== modelId),
    });
  }

  async function addModel(modelId) {
    if (modelActionBusy) return;
    addingModelId = modelId;
    modelActionState = 'adding';
    catalogError = null;
    try {
      if (!(await voiceAutosave.flush())) return;
      await addWakewordModel(modelId);
      await refreshAfterModelChange();
    } catch (error) {
      if (
        !isDesktopDeclined(error) &&
        desktopErrorCode(error) !== 'wakeword_model_download_cancelled'
      )
        catalogError =
          bridgeErrorMessage(error) ||
          t('settings.voice.error.modelDownloadFailed');
    } finally {
      addingModelId = null;
      modelActionState = 'idle';
    }
  }

  async function cancelDownload() {
    try {
      await cancelWakewordModelDownload();
    } catch (error) {
      errorToast(error);
    }
  }

  function handleSensitivityInput(modelId, value) {
    draft = {
      ...draft,
      model_sensitivities: { ...draft.model_sensitivities, [modelId]: value },
    };
  }

  function handlePhraseActionChange(modelId, action) {
    editDraft({
      phrase_actions: { ...draft.phrase_actions, [modelId]: action },
    });
  }

  async function handleCalibrate(modelId) {
    if (calibrationStarting) return;
    calibrationStarting = modelId;
    try {
      if (!(await voiceAutosave.flush())) return;
      if (destroyed || !active) return;
      const snapshot = await startVoiceCalibration(modelId);
      // The native request can finish after navigation destroyed this panel.
      // Its calibration still needs an owner to release the command pause.
      if (destroyed || !active) {
        const current = desktopVoice?.status;
        // A push may already have caused the hidden panel to stop it.
        if (
          current?.sequence > snapshot.sequence &&
          current.calibration === null
        )
          return;
        await releaseCalibration();
        return;
      }
      adoptStatus(snapshot);
    } catch (error) {
      errorToast(error, t('settings.voice.calibrationStartFailed'));
    } finally {
      calibrationStarting = null;
    }
  }

  // Calibration stops first: a new sensitivity may restart listening.
  async function applyCalibration(modelId, value) {
    adoptStatus(await stopVoiceCalibration());
    draft = {
      ...draft,
      model_sensitivities: { ...draft.model_sensitivities, [modelId]: value },
    };
    return saveConfig();
  }

  function calibrateDisabled(modelId) {
    if (!savedActiveIds.has(modelId)) return null;
    return (
      !loaded ||
      calibrating ||
      calibrationStarting !== null ||
      modelActionBusy ||
      enableBusy ||
      status.mode !== 'real' ||
      !status.enabled ||
      status.state !== 'listening' ||
      status.recording !== null
    );
  }

  function calibrateDisabledReason() {
    if (calibrationStarting !== null || calibrating)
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

  async function refreshAfterModelChange() {
    wakewordModels = await listWakewordModels();
    syncFromStatus(await desktopVoice?.refresh());
  }

  function chooseWakewordModelFile() {
    modelFileInput?.click();
  }

  async function handleWakewordModelFile(event) {
    const input = event.currentTarget;
    const file = input.files?.[0];
    input.value = '';
    if (!file) return;

    if (file.size > MAX_CUSTOM_WAKEWORD_MODEL_BYTES) {
      onToast({
        title: t('settings.voice.importTooLargeTitle'),
        message: t('settings.voice.importTooLargeMessage'),
        variant: 'error',
      });
      return;
    }

    modelActionState = 'importing';
    try {
      if (!(await voiceAutosave.flush())) return;
      const contentBase64 = await readFileAsBase64(file);
      const imported = await importWakewordModel(file.name, contentBase64);
      await refreshAfterModelChange();
      onToast({
        title: imported?.activated
          ? t('settings.voice.importSuccessActive')
          : t('settings.voice.importSuccessInactive'),
        variant: 'success',
      });
    } catch (error) {
      // The user declined the install in the Desktop's own dialog.
      if (!isDesktopDeclined(error)) errorToast(error);
    } finally {
      modelActionState = 'idle';
    }
  }

  async function confirmDeleteWakewordModel() {
    const model = deleteConfirmModel;
    deleteConfirmModel = null;
    if (!model?.removable) return;

    modelActionState = 'deleting';
    try {
      if (!(await voiceAutosave.flush())) return;
      await deleteWakewordModel(model.id);
      await refreshAfterModelChange();
      onToast({
        title: t('settings.voice.deleteSuccess'),
        variant: 'success',
      });
    } catch (error) {
      errorToast(error);
      await refreshAfterModelChange().catch(() => {});
    } finally {
      modelActionState = 'idle';
    }
  }

  function readFileAsBase64(file) {
    return new Promise((resolve, reject) => {
      const reader = new FileReader();
      reader.onload = () => {
        const result = String(reader.result || '');
        const separator = result.indexOf(',');
        if (separator < 0) {
          reject(new Error(t('settings.voice.importReadFailed')));
          return;
        }
        resolve(result.slice(separator + 1));
      };
      reader.onerror = () =>
        reject(reader.error || new Error(t('settings.voice.importReadFailed')));
      reader.readAsDataURL(file);
    });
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
    {#if status === null || listsError}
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
              calibrationStarting !== null ||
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
                  handleSensitivityInput(model.id, value)}
                onSensitivityCommit={() => void saveConfig()}
                onActionChange={(action) =>
                  handlePhraseActionChange(model.id, action)}
                onCalibrate={() => handleCalibrate(model.id)}
                onRemove={() => removeSelection(model.id)}
                onDownload={() => {
                  catalogOpen = true;
                  void addModel(model.id);
                }}
                downloading={addingModelId === model.id}
                calibration={phraseCalibration ? calibrationPanel : null}
              />
              {#snippet calibrationPanel()}
                <WakewordCalibration
                  calibration={phraseCalibration}
                  label={model.label}
                  currentSensitivity={baseline?.model_sensitivities[model.id] ??
                    null}
                  onStatus={adoptStatus}
                  onApply={(value) => applyCalibration(model.id, value)}
                  {onToast}
                />
              {/snippet}
            {/each}
          </div>
          {#if selectedModels.length === 0 && unavailablePhrases.length === 0}
            <p class="voice-model-help">{t('settings.voice.selectionEmpty')}</p>
          {/if}
          {#if catalogError && !catalogOpen}
            <Banner variant="error">{catalogError}</Banner>
          {/if}
          <div class="voice-model-actions">
            <Button
              variant="secondary"
              disabled={captureLocked && !status?.model_download}
              onClick={() => {
                catalogError = null;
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
              onchange={handleWakewordModelFile}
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
              editDraft({ default_agent_id: value || null })}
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
    {saving}
    pending={voiceAutosave.hasChanges()}
    onClick={() => voiceAutosave.runSave('manual')}
  />
</div>

{#if catalogOpen && active}
  <WakewordCatalog
    models={wakewordModels}
    selectedIds={draft?.selected_model_ids ?? []}
    activeIds={draft?.active_model_ids ?? []}
    busy={modelActionBusy}
    {addingModelId}
    download={status?.model_download}
    onCancelDownload={cancelDownload}
    error={catalogError}
    onAdd={addModel}
    onImport={chooseWakewordModelFile}
    onDelete={(model) => (deleteConfirmModel = model)}
    onClose={() => {
      catalogOpen = false;
      catalogError = null;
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
