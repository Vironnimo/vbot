import { onDestroy, untrack } from 'svelte';
import {
  createAutosaveParticipant,
  useAutosaveContext,
} from '$lib/autosave.js';
import { isDesktopAccessor, updateVoiceConfig } from '$lib/desktopBridge.js';
import {
  buildVoiceConfigChanges,
  cloneVoiceConfig,
  rebaseVoiceConfig,
  voiceConfigFromStatus,
} from '$lib/wakewordSettings.js';

export function createWakewordDraft(readVoice, errorToast) {
  // The Desktop status is authoritative. `baseline` is the configuration of
  // the last applied snapshot, `draft` the edited one; `appliedSequence`
  // keeps an older snapshot from replacing a newer one.
  let draft = $state(null);
  let baseline = $state(null);
  let appliedSequence = -1;
  let destroyed = false;
  let saving = $state(false);
  let voiceReady = $derived(
    isDesktopAccessor() && readVoice()?.available === true,
  );
  let status = $derived(voiceReady ? readVoice().status : null);
  let dirty = $derived(
    draft !== null &&
      baseline !== null &&
      Object.keys(buildVoiceConfigChanges(draft, baseline)).length > 0,
  );
  const autosaveContext = useAutosaveContext();
  const voiceAutosave = createAutosaveParticipant({
    getSnapshot: () => (draft ? cloneVoiceConfig(draft) : null),
    hasChanges: () => voiceReady && dirty,
    save: persistDraft,
  });
  const unregisterVoiceAutosave = autosaveContext.register(voiceAutosave);

  onDestroy(() => {
    destroyed = true;
    unregisterVoiceAutosave();
  });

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
    readVoice()?.adopt(snapshot);
    if (!destroyed) syncFromStatus(readVoice()?.status ?? snapshot);
  }

  $effect(() => {
    const snapshot = status;
    untrack(() => syncFromStatus(snapshot));
  });

  async function persistDraft() {
    if (!draft || !baseline) return true;
    const changes = buildVoiceConfigChanges(draft, baseline);
    if (Object.keys(changes).length === 0) return true;
    const submitted = cloneVoiceConfig(draft);
    saving = true;
    try {
      const snapshot = await updateVoiceConfig(changes);
      if (destroyed) return true;
      readVoice()?.adopt(snapshot);
      const current = readVoice()?.status;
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

  async function refresh() {
    syncFromStatus(await readVoice()?.refresh());
  }

  return {
    get ready() {
      return voiceReady;
    },
    get status() {
      return status;
    },
    // A native call can settle after the panel's derived status retired.
    get desktopStatus() {
      return readVoice()?.status;
    },
    get draft() {
      return draft;
    },
    get saving() {
      return saving;
    },
    participant: voiceAutosave,
    refresh,
    adopt: adoptStatus,
    edit: editDraft,
    savedSensitivity(modelId) {
      return baseline?.model_sensitivities[modelId] ?? null;
    },
    setSensitivity: handleSensitivityInput,
    setPhraseAction: handlePhraseActionChange,
    save: saveConfig,
  };
}
