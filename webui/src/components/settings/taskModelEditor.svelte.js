import { trackSettingsResponse } from '$lib/settingsResponseOrder.js';
import { getSettings as reloadDraftSettings } from '$lib/api.js';
// The editing owner behind every Task Model binding control in Settings: the
// scoped binding draft and its autosave, the target lists, the selected
// targets' option schemas and the option edits. `SettingsSpecializedModelsPanel`
// and the Conversation search panel present it differently; both create one
// during component initialization, because it registers its autosave
// participant and its lifecycle with the creating component.

import { onDestroy, untrack } from 'svelte';
import { SvelteMap } from 'svelte/reactivity';

import {
  getTaskModelOptions,
  listTaskModelTargets,
  updateTaskModelSettings,
} from '$lib/api.js';
import { createDebouncedAutosave, useAutosaveContext } from '$lib/autosave.js';
import { t, tOr } from '$lib/i18n.js';
import {
  favoritesFirst,
  modelFavoriteFields,
} from '$lib/modelFavorites.svelte.js';
import { withModelRetention } from '$lib/modelSelection.js';
import { shouldApplyReloadNow } from '$lib/resourceInvalidation.js';
import { createSettingsEditorDraft } from '$lib/settingsEditorDraft.svelte.js';
import {
  JSON_OPTION_TYPE,
  TASK_MODEL_ROWS,
  compatibleOptions,
  createTaskModelUpdatePayload,
  isOptionFieldHidden,
  normalizeOptionSchema,
  normalizeTargets,
  normalizeTaskModelSettings,
  parseJsonFieldValue,
  reconcileDependentOptions,
  stringifyJsonFieldValue,
  targetsForBinding,
  taskModelBindingsMatch,
  visibleFieldOptions,
} from '$lib/taskModelSettings.js';

const FALLBACK_KEY = '::fallback::';
const EMPTY_BINDING = Object.freeze({ target: '', options: {} });

/**
 * @param {object} params
 * @param {string[] | null} params.taskTypes - The task types this placement
 *   owns; null owns every Task Model row.
 * @param {() => object} params.getSettings - The current Settings prop.
 * @param {() => boolean} params.isActive - Whether the editor is visible.
 * @param {() => number} params.getModelsRefreshToken - Bumps when Models or
 *   Providers changed; the targets reload once the editor is idle.
 * @param {(settings: object) => void} params.onCommit - Receives saved Settings.
 * @param {(message: string) => void} params.onError - Sets/clears the error.
 */
export function createTaskModelEditor({
  taskTypes,
  getSettings,
  isActive,
  getModelsRefreshToken,
  onCommit,
  onError,
}) {
  // Each placement owns only its task types; another page's commit must
  // never make an untouched binding here look like a draft to be saved.
  const rows = TASK_MODEL_ROWS.filter(
    (row) => taskTypes === null || taskTypes.includes(row.taskType),
  );

  function scopedBindings(value) {
    const bindings = normalizeTaskModelSettings(value);
    return Object.fromEntries(
      rows.map((row) => [row.taskType, bindings[row.taskType]]),
    );
  }

  // Only this placement's bindings; with `origin`, only those the draft
  // changed, so an untouched binding is never written back.
  function bindingsPayload(bindings, origin) {
    // The shared draft may take a fresh snapshot on a conflict retry.
    if (origin && pendingOptions.size)
      throw new Error(t('settings.specializedModels.optionsLoadError'));
    const payload = createTaskModelUpdatePayload(bindings, origin);
    return {
      model_tasks: Object.fromEntries(
        rows
          .filter((row) => Object.hasOwn(payload, row.taskType))
          .map((row) => [row.taskType, payload[row.taskType]]),
      ),
    };
  }

  let bindings = $state(untrack(() => scopedBindings(getSettings())));
  // Counts user edits, so a save that finishes after another edit stays armed.
  let edits = 0;
  const draft = createSettingsEditorDraft({
    reload: reloadDraftSettings,
    getSettings,
    onError: (message) => onError(message),
    fromSettings: scopedBindings,
    read: () => bindings,
    write: replaceBindings,
    toPayload: bindingsPayload,
    submit: ({ model_tasks: modelTasks, base }) =>
      trackSettingsResponse(
        updateTaskModelSettings(modelTasks, { base: base.model_tasks }).then(
          (result) => ({
            ...getSettings(),
            model_tasks: result.model_tasks ?? {},
          }),
        ),
      ),
    // A binding is one choice: its options belong to its target, so a
    // binding saved elsewhere replaces the draft's binding as a whole.
    leafDepth: 1,
  });
  let targetsByType = $state({});
  const choicesByType = $derived(
    Object.fromEntries(
      Object.entries(targetsByType).map(([task, { token, targets }]) => {
        // Keep draft choices through a delayed or failed reload. Only the
        // current Provider response can supply a retention declaration.
        const current = token === getModelsRefreshToken();
        const choices = targetsForBinding(targets, binding(task));
        return [
          task,
          current
            ? choices
            : choices.map((target) =>
                target.facts?.zdr === true
                  ? { ...target, facts: { ...target.facts, zdr: undefined } }
                  : target,
              ),
        ];
      }),
    ),
  );
  let schemasByType = $state({});
  let loading = $state(false);
  // True once the target lists have loaded.
  let loaded = $state(false);
  let saving = $state(false);
  // Per-field JSON parse errors keyed by `${taskType}::${field.name}`. The
  // binding is never updated with an invalid value; this map only drives the
  // inline error message under the textarea.
  let jsonErrors = $state({});
  // Keep the user's JSON formatting while it still represents the binding.
  // Invalid text remains a draft until the user can complete it.
  let jsonDrafts = $state({});
  let autoSaveArmed = $state(false);
  // A queued target reload waits here while the user is actively editing,
  // since a reload replaces the available option controls.
  let pendingReload = $state(false);
  let lastModelsRefreshToken = null;
  const targetErrors = new SvelteMap();
  const schemaErrors = new SvelteMap();
  const targetRequests = {};
  const schemaRequests = new SvelteMap();
  // Keep the last real options across intermediate selections and failed
  // reads. An empty options object while loading is only a display state.
  const pendingOptions = new SvelteMap();
  let destroyed = false;

  // Returning to the saved target can temporarily look clean while an
  // unsaved option is waiting for that target's schema.
  let changed = $derived(
    pendingOptions.size > 0 ||
      (autoSaveArmed &&
        !taskModelBindingsMatch(bindings, scopedBindings(getSettings()))),
  );
  // "Busy" while loading, saving, or holding unsaved edits: a reload during
  // any of those would disturb in-progress work, so it waits until idle.
  let surfaceBusy = $derived(loading || saving || changed);
  const autosaveContext = useAutosaveContext();
  const autosave = createDebouncedAutosave({
    getSnapshot: () => ({ bindings, pending: [...pendingOptions] }),
    hasChanges: () => changed,
    save: saveBindings,
  });
  const unregisterAutosave = autosaveContext.register(autosave.participant);

  onDestroy(() => {
    destroyed = true;
    for (const key of schemaRequests.keys()) finishSchemaRead(key);
    unregisterAutosave();
    autosave.cancelPendingTimer();
  });

  // Auto-save is armed only after a real user edit. Schema defaults are
  // display fallbacks and remain owned by the backend.
  $effect(() => {
    if (!changed || saving || loading || pendingOptions.size) {
      return;
    }

    autosave.scheduleRun();

    return () => {
      autosave.cancelPendingTimer();
    };
  });

  // The row labels of an unconfigured binding are searchable without fetching
  // its picker. A configured binding needs the target's name and option rows.
  $effect(() => {
    if (!isActive() && !rows.some((row) => bindings[row.taskType]?.target))
      return;
    const token = getModelsRefreshToken();
    if (lastModelsRefreshToken === null) {
      lastModelsRefreshToken = token;
      untrack(() => void load());
      return;
    }
    if (token !== lastModelsRefreshToken) {
      lastModelsRefreshToken = token;
      pendingReload = true;
    }
  });

  // Run the queued reload once the surface is idle, so it never re-applies
  // option controls during an edit the user is mid-way through.
  $effect(() => {
    if (pendingReload && shouldApplyReloadNow({ savePending: surfaceBusy })) {
      pendingReload = false;
      void load();
    }
  });

  async function load() {
    if (destroyed || loading) {
      return;
    }

    loading = true;
    try {
      await Promise.all(
        rows.map(async ({ taskType }) => {
          await refreshTargets(taskType, { inline: true });
          if (destroyed) return;
          await Promise.all(
            schemaKeys(taskType).map((key) =>
              loadSchema(key, binding(key).target),
            ),
          );
        }),
      );
      if (!destroyed) loaded = true;
    } finally {
      loading = false;
    }
  }

  function schemaKeys(taskType) {
    const current = binding(taskType);
    if (!current.target) return [];
    return [
      taskType,
      ...(current.fallbacks ?? []).map((entry) =>
        fallbackKey(taskType, entry.target),
      ),
    ];
  }

  // One failed list or option schema cannot hide a sibling task's choices.
  function loadErrors(taskType) {
    const errors = [];
    if (targetErrors.has(taskType))
      errors.push({
        key: 'targets',
        message: targetErrors.get(taskType),
        retry: () => refreshTargets(taskType, { inline: true }),
      });
    for (const key of schemaKeys(taskType)) {
      if (schemaErrors.has(key))
        errors.push({
          key,
          message: schemaErrors.get(key),
          retry: () => loadSchema(key, binding(key).target),
        });
    }
    return errors;
  }

  async function refreshTargets(taskType, { inline = false } = {}) {
    const token = untrack(getModelsRefreshToken);
    const request = Symbol();
    targetRequests[taskType] = request;
    const current = () => !destroyed && targetRequests[taskType] === request;
    targetErrors.delete(taskType);
    try {
      const targets = await listTaskModelTargets(taskType);
      if (!current()) return;
      targetsByType = {
        ...targetsByType,
        [taskType]: { token, targets: normalizeTargets(targets) },
      };
    } catch (error) {
      if (!current()) return;
      if (!inline) throw error;
      targetErrors.set(
        taskType,
        `${t('settings.specializedModels.loadError')} ${error.message}`,
      );
    }
  }

  // A save waiting for an option read must follow a newer target immediately,
  // even if the old request never returns.
  function finishSchemaRead(taskType) {
    schemaRequests.get(taskType)?.resolve();
    schemaRequests.delete(taskType);
  }

  async function loadSchema(taskType, target, { addingFallback = false } = {}) {
    finishSchemaRead(taskType);
    schemaErrors.delete(taskType);
    if (!target || destroyed) return;
    const request = {
      ...Promise.withResolvers(),
      change: addingFallback || pendingOptions.has(taskType),
    };
    schemaRequests.set(taskType, request);
    const current = () =>
      schemaRequests.get(taskType) === request &&
      binding(taskType).target === target;
    try {
      const result = await getTaskModelOptions(
        taskType.split(FALLBACK_KEY)[0],
        target,
      );
      if (!current()) return;
      schemasByType = {
        ...schemasByType,
        [taskType]: normalizeOptionSchema(result),
      };
      if (pendingOptions.has(taskType)) {
        carryOptions(taskType, target, pendingOptions.get(taskType));
        pendingOptions.delete(taskType);
      }
    } catch (error) {
      if (current())
        schemaErrors.set(
          taskType,
          `${t('settings.specializedModels.optionsLoadError')} ${target} · ${error.message}`,
        );
    } finally {
      if (schemaRequests.get(taskType) === request) finishSchemaRead(taskType);
    }
  }

  function loadNewTargetSchema(taskType, target) {
    schemasByType = { ...schemasByType, [taskType]: [] };
    clearJsonEdits(taskType);
    return loadSchema(taskType, target);
  }

  async function saveBindings() {
    // Carrying compatible options is part of the user's target change. A
    // transition or autosave must include it even when the schema is slow.
    while (true) {
      const changes = [...schemaRequests.values()].filter(
        (request) => request.change,
      );
      if (!changes.length) break;
      await Promise.all(changes.map((request) => request.promise));
    }
    if (pendingOptions.size) return false;
    if (
      !autoSaveArmed ||
      taskModelBindingsMatch(bindings, scopedBindings(getSettings()))
    ) {
      return true;
    }

    const editsAtStart = edits;
    const saved = await draft.save({
      onCommit,
      onError,
      setSaving: (value) => (saving = value),
    });
    if (saved && edits === editsAtStart) {
      autoSaveArmed = false;
    }
    return saved;
  }

  // A rebase can replace a binding with one saved elsewhere; a changed target
  // needs its own option controls.
  function replaceBindings(next) {
    const previous = bindings;
    bindings = next;
    for (const row of rows) {
      forgetRemovedFallbacks(
        row.taskType,
        previous[row.taskType],
        next[row.taskType],
      );
      for (const entry of next[row.taskType]?.fallbacks ?? []) {
        const key = fallbackKey(row.taskType, entry.target);
        if (!schemasByType[key]) void loadSchema(key, entry.target);
      }
    }
    for (const row of rows) {
      const target = next[row.taskType]?.target ?? '';
      if (target !== (previous[row.taskType]?.target ?? '')) {
        pendingOptions.delete(row.taskType);
        void loadNewTargetSchema(row.taskType, target);
      }
    }
  }

  function markEdit() {
    edits += 1;
    autoSaveArmed = true;
  }

  // The new target starts from its defaults plus the previous options it
  // accepts unchanged, so switching between similar Models keeps the choices.
  function setTarget(taskType, target) {
    const previous = binding(taskType);
    if (previous.target === target) return;
    onError('');
    markEdit();
    if (!target) pendingOptions.delete(taskType);
    else if (!pendingOptions.has(taskType))
      pendingOptions.set(taskType, previous.options);
    writeBinding(taskType, {
      ...previous,
      target,
      options: {},
      ...(previous.fallbacks
        ? {
            fallbacks: target
              ? previous.fallbacks.filter((entry) => entry.target !== target)
              : [],
          }
        : {}),
    });

    return loadNewTargetSchema(taskType, target);
  }

  function carryOptions(taskType, target, previousOptions) {
    const current = binding(taskType);
    // An option set while the schema loaded wins over the carried ones.
    if (current.target !== target || Object.keys(current.options).length > 0) {
      return;
    }
    const options = compatibleOptions(
      schemasByType[taskType] ?? [],
      previousOptions,
    );
    if (Object.keys(options).length > 0) {
      writeBinding(taskType, { ...current, options });
    }
  }

  // An emptied JSON field clears its stored value; invalid text is kept only
  // in the textarea, with its error.
  function handleOptionInput(taskType, field, event) {
    if (field.type === JSON_OPTION_TYPE) {
      const text = event.currentTarget.value;
      const { value, error } = parseJsonFieldValue(text);
      jsonDrafts = {
        ...jsonDrafts,
        [jsonKey(taskType, field)]: {
          text,
          encodedValue: JSON.stringify(value),
        },
      };
      setJsonError(taskType, field, error);
      if (error === '') {
        setOption(taskType, field, value);
      }
      return;
    }
    setOption(taskType, field, valueFromOptionField(field, event));
  }

  // `undefined` removes the option, so the target's default applies.
  function setOption(taskType, field, value) {
    const currentBinding = binding(taskType);
    const nextOptions = { ...(currentBinding.options ?? {}) };
    if (value === undefined) {
      delete nextOptions[field.name];
    } else {
      nextOptions[field.name] = value;
    }
    // A select whose choices depend on this field never keeps a hidden value.
    const options = reconcileDependentOptions(
      schemasByType[taskType] ?? [],
      nextOptions,
      field.name,
    );
    writeBinding(taskType, { ...currentBinding, options });
    onError('');
    markEdit();
  }

  function resetOptions(taskType) {
    writeBinding(taskType, { ...binding(taskType), options: {} });
    clearJsonEdits(taskType);
    onError('');
    markEdit();
  }

  function valueFromOptionField(field, event) {
    if (field.type === 'boolean') {
      return event.currentTarget.checked === true;
    }
    if (field.type === 'number') {
      const value = event.currentTarget.value;
      if (value === '') {
        return '';
      }
      const numberValue = Number(value);
      return Number.isFinite(numberValue) ? numberValue : value;
    }
    return event.currentTarget.value;
  }

  function binding(taskType) {
    const [task, target] = taskType.split(FALLBACK_KEY);
    return target
      ? (bindings[task]?.fallbacks?.find((entry) => entry.target === target) ??
          EMPTY_BINDING)
      : (bindings[task] ?? EMPTY_BINDING);
  }

  function writeBinding(key, value) {
    const [task, target] = key.split(FALLBACK_KEY);
    if (target) {
      const current = bindings[task];
      if (!current?.fallbacks?.some((entry) => entry.target === target)) return;
      bindings = {
        ...bindings,
        [task]: {
          ...current,
          fallbacks: current.fallbacks.map((entry) =>
            entry.target === target ? value : entry,
          ),
        },
      };
    } else {
      forgetRemovedFallbacks(task, bindings[task], value);
      bindings = { ...bindings, [task]: value };
    }
  }

  function forgetRemovedFallbacks(task, previous, next) {
    for (const { target } of previous?.fallbacks ?? []) {
      if (next?.fallbacks?.some((entry) => entry.target === target)) continue;
      const key = fallbackKey(task, target);
      finishSchemaRead(key);
      schemaErrors.delete(key);
      delete schemasByType[key];
      clearJsonEdits(key);
    }
  }

  function fallbackKey(task, target) {
    return `${task}${FALLBACK_KEY}${target}`;
  }

  function fallbackOptions(task) {
    const used = [
      binding(task).target,
      ...(binding(task).fallbacks ?? []).map((entry) => entry.target),
    ];
    return targetOptions(task).filter(
      (entry) => entry.value && !used.includes(entry.value),
    );
  }

  function addFallback(task, target) {
    const current = binding(task);
    if (
      !target ||
      !current.target ||
      (current.fallbacks?.length ?? 0) >= 8 ||
      !fallbackOptions(task).some((entry) => entry.value === target)
    )
      return;
    writeBinding(task, {
      ...current,
      fallbacks: [...(current.fallbacks ?? []), { target, options: {} }],
    });
    markEdit();
    void loadSchema(fallbackKey(task, target), target, {
      addingFallback: true,
    });
  }

  function removeFallback(task, target) {
    writeBinding(task, {
      ...binding(task),
      fallbacks: (binding(task).fallbacks ?? []).filter(
        (entry) => entry.target !== target,
      ),
    });
    markEdit();
  }

  function reorderFallback(task, from, to) {
    const entries = [...(binding(task).fallbacks ?? [])];
    entries.splice(to, 0, entries.splice(from, 1)[0]);
    writeBinding(task, { ...binding(task), fallbacks: entries });
    markEdit();
  }

  function targets(taskType) {
    return choicesByType[taskType.split(FALLBACK_KEY)[0]] ?? [];
  }

  // The searchable picker's choices: "Not configured", every target with the
  // favorites first, and a saved target the server no longer lists.
  function targetOptions(taskType) {
    const current = binding(taskType);
    const options = [
      { value: '', label: t('settings.specializedModels.noTarget') },
      ...favoritesFirst(
        targets(taskType).map((target) =>
          withModelRetention(
            {
              value: target.id,
              label:
                target.kind === 'local'
                  ? `${target.label} (local)`
                  : target.label,
              searchText: `${target.label} ${target.id} ${target.kind === 'local' ? 'local' : ''}`,
              ...modelFavoriteFields(target.catalogId ?? target.id),
            },
            target.facts?.zdr,
          ),
        ),
      ),
    ];

    if (
      current.target &&
      !targets(taskType).some((target) => target.id === current.target)
    ) {
      options.push({
        value: current.target,
        label: t('settings.specializedModels.customTarget', {
          target: current.target,
        }),
      });
    }

    return options;
  }

  // The selected target's option fields, local engine labels translated;
  // fields another option's value makes irrelevant are left out.
  function visibleFields(taskType) {
    const fields = schemasByType[taskType] ?? [];
    const presented = binding(taskType).target.startsWith('local/')
      ? fields.map(localFieldPresentation)
      : fields;
    return presented.filter(
      (field) => !isOptionFieldHidden(field, fields, binding(taskType).options),
    );
  }

  function localFieldPresentation(field) {
    return {
      ...field,
      label: tOr(
        `settings.localSpeech.options.${field.name}.label`,
        field.label,
      ),
      description: field.description
        ? tOr(
            `settings.localSpeech.options.${field.name}.help`,
            field.description,
          )
        : '',
      options: field.options.map((option) => ({
        ...option,
        label: tOr(
          `settings.localSpeech.choices.${option.value}`,
          option.label,
        ),
      })),
    };
  }

  function canReset(taskType) {
    return Object.keys(binding(taskType).options).length > 0;
  }

  function fieldChoices(taskType, field) {
    return visibleFieldOptions(
      field,
      schemasByType[taskType] ?? [],
      binding(taskType).options,
    );
  }

  function optionValue(taskType, field) {
    const value = binding(taskType).options[field.name];
    if (field.type === JSON_OPTION_TYPE) {
      const key = jsonKey(taskType, field);
      const draft = jsonDrafts[key];
      if (
        draft &&
        (jsonErrors[key] || draft.encodedValue === JSON.stringify(value))
      ) {
        return draft.text;
      }
      return stringifyJsonFieldValue(value ?? field.default);
    }
    return value ?? field.default ?? '';
  }

  // A switch whose target sets no default offers "Provider default" besides
  // on and off; its value is '', 'true' or 'false'.
  function hasBooleanDefault(field) {
    return typeof field.default === 'boolean';
  }

  function booleanChoice(taskType, field) {
    const value = binding(taskType).options[field.name];
    return typeof value === 'boolean' ? String(value) : '';
  }

  function setBooleanChoice(taskType, field, choice) {
    setOption(taskType, field, choice === '' ? undefined : choice === 'true');
  }

  function jsonKey(taskType, field) {
    return `${taskType}::${field.name}`;
  }

  function jsonError(taskType, field) {
    return jsonErrors[jsonKey(taskType, field)] ?? '';
  }

  function setJsonError(taskType, field, message) {
    const key = jsonKey(taskType, field);
    const nextErrors = { ...jsonErrors };
    if (message) {
      nextErrors[key] = message;
    } else {
      delete nextErrors[key];
    }
    jsonErrors = nextErrors;
  }

  function clearJsonEdits(taskType) {
    const prefix = `${taskType}::`;
    const keep = ([key]) => !key.startsWith(prefix);
    jsonErrors = Object.fromEntries(Object.entries(jsonErrors).filter(keep));
    jsonDrafts = Object.fromEntries(Object.entries(jsonDrafts).filter(keep));
  }

  return {
    rows,
    participant: autosave.participant,
    get bindings() {
      return bindings;
    },
    get loading() {
      return loading;
    },
    get loaded() {
      return loaded;
    },
    get saving() {
      return saving;
    },
    get surfaceBusy() {
      return surfaceBusy;
    },
    binding,
    fallbackKey,
    fallbackOptions,
    addFallback,
    removeFallback,
    reorderFallback,
    targets,
    targetOptions,
    visibleFields,
    loadErrors,
    canReset,
    fieldChoices,
    optionValue,
    hasBooleanDefault,
    booleanChoice,
    setBooleanChoice,
    jsonError,
    setTarget,
    setOption,
    handleOptionInput,
    resetOptions,
    refreshTargets,
  };
}
