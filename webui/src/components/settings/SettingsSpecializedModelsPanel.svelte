<script>
  import { onDestroy, untrack } from 'svelte';
  import { SvelteSet } from 'svelte/reactivity';

  import LocalSpeechSupport from './LocalSpeechSupport.svelte';
  import TaskModelOptions from './TaskModelOptions.svelte';
  import TaskModelLoadErrors from './TaskModelLoadErrors.svelte';
  import TaskModelFallbacks from './TaskModelFallbacks.svelte';
  import { createTaskModelEditor } from './taskModelEditor.svelte.js';
  import ModelPicker from '../ModelPicker.svelte';
  import Banner from '../ui/Banner.svelte';
  import Button from '../ui/Button.svelte';
  import SaveStatus from '../ui/SaveStatus.svelte';
  import InfoHint from '../ui/InfoHint.svelte';
  import { getLocalSpeechMemory, unloadLocalSpeech } from '$lib/api.js';
  import { t } from '$lib/i18n.js';
  import { describeDecisionModel } from '$lib/taskModelSettings.js';
  import { createViewVisibility } from '$lib/viewVisibility.svelte.js';

  const noop = () => {};

  let {
    settings = null,
    onCommit = noop,
    onError = noop,
    modelsRefreshToken = 0,
    taskTypes = null,
    showTaskLabels = true,
    hiddenOptions = [],
    active = true,
    // More rows in the group can follow the draft's targets and options.
    children,
    // Replaces the save state; receives `{saving, pending, save}` of this
    // editor so a panel that saves more can show one state for all of it.
    footer,
  } = $props();

  const uid = $props.id();
  // A task row shows its target; the target's options, local setup and
  // fallback chain stay closed under it until opened.
  let openRows = $state({});

  function setRowOpen(taskType, open) {
    openRows = { ...openRows, [taskType]: open };
  }

  // The row's text toggles its details too; its controls keep their own
  // clicks.
  function handleRowClick(event, taskType) {
    if (
      event.target.closest('button, a, input, select, textarea') ||
      window.getSelection()?.toString()
    )
      return;
    setRowOpen(taskType, !openRows[taskType]);
  }

  function changeTarget(taskType, value) {
    editor.setTarget(taskType, value);
    // A newly chosen target shows its options and fallbacks.
    if (value) setRowOpen(taskType, true);
  }

  const editor = createTaskModelEditor({
    taskTypes: untrack(() => taskTypes),
    getHiddenOptions: () => hiddenOptions,
    getSettings: () => settings,
    isActive: () => active,
    getModelsRefreshToken: () => modelsRefreshToken,
    onCommit: (next) => onCommit(next),
    onError: (message) => onError(message),
  });
  const ownsSpeech = editor.rows.some((row) =>
    ['speech_to_text', 'text_to_speech'].includes(row.taskType),
  );
  const visibility = createViewVisibility(() => active);

  let destroyed = false;
  let speechMemory = $state(null);
  let speechMemoryError = $state('');
  const speechUnloading = new SvelteSet();
  let speechUnloadErrors = $state({});
  let speechMemoryTimer;
  let speechMemoryRequest = 0;
  let selectedSpeechTargets = $derived(
    ['speech_to_text', 'text_to_speech']
      .flatMap((task) => [
        editor.bindings[task]?.target,
        ...(editor.bindings[task]?.fallbacks ?? []).map(
          (entry) => entry.target,
        ),
      ])
      .filter((target) => target?.startsWith('local/')),
  );
  let speechMemoryModels = $derived(
    (speechMemory?.models ?? []).filter(
      (model) =>
        model.loaded ||
        model.busy ||
        selectedSpeechTargets.includes(model.target),
    ),
  );
  let showSpeechMemory = $derived(
    speechMemoryModels.length > 0 || selectedSpeechTargets.length > 0,
  );

  async function refreshSpeechMemory() {
    if (!visibility.visible || speechUnloading.size > 0) return;
    clearTimeout(speechMemoryTimer);
    const request = ++speechMemoryRequest;
    try {
      const result = await getLocalSpeechMemory();
      if (destroyed || request !== speechMemoryRequest) return;
      speechMemory = result;
      speechMemoryError = '';
    } catch {
      if (destroyed || request !== speechMemoryRequest) return;
      speechMemory = null;
      speechMemoryError = t('settings.localSpeech.memoryError');
    } finally {
      if (!destroyed && visibility.visible && request === speechMemoryRequest)
        speechMemoryTimer = setTimeout(refreshSpeechMemory, 2000);
    }
  }

  async function unloadSpeechMemory(model) {
    const target = model.target;
    if (speechUnloading.has(target) || !model.loaded || model.busy) return;
    speechUnloading.add(target);
    speechMemoryRequest += 1;
    clearTimeout(speechMemoryTimer);
    speechUnloadErrors = { ...speechUnloadErrors, [target]: '' };
    try {
      const result = await unloadLocalSpeech(target);
      if (!destroyed) {
        const updated = result.models.find((entry) => entry.target === target);
        if (updated)
          speechMemory = {
            models: speechMemory.models.map((entry) =>
              entry.target === target ? updated : entry,
            ),
          };
      }
    } catch {
      if (!destroyed)
        speechUnloadErrors = {
          ...speechUnloadErrors,
          [target]: t('settings.localSpeech.unloadError'),
        };
    } finally {
      speechUnloading.delete(target);
      if (!destroyed && visibility.visible && speechUnloading.size === 0)
        speechMemoryTimer = setTimeout(refreshSpeechMemory, 2000);
    }
  }

  $effect(() => {
    const visible = visibility.visible;
    untrack(() => {
      speechMemoryRequest += 1;
      clearTimeout(speechMemoryTimer);
      if (ownsSpeech && visible) void refreshSpeechMemory();
    });
  });

  onDestroy(() => {
    destroyed = true;
    speechMemoryRequest += 1;
    clearTimeout(speechMemoryTimer);
  });
</script>

{#if editor.loading}
  <Banner variant="neutral">
    {t('settings.specializedModels.loading')}
  </Banner>
{/if}

<div class="s-group s-task-model-list">
  {#each editor.rows as row (row.taskType)}
    {@const binding = editor.binding(row.taskType)}
    {@const hasOptions =
      editor.visibleFields(row.taskType).length > 0 ||
      editor.canReset(row.taskType)}
    {@const selectedTarget = editor
      .targets(row.taskType)
      .find((target) => target.id === binding.target)}
    {@const localSpeech =
      ['speech_to_text', 'text_to_speech'].includes(row.taskType) &&
      selectedTarget?.kind === 'local'}
    {@const decisionFacts =
      row.taskType === 'decision' ? describeDecisionModel(selectedTarget) : ''}
    {@const expandable = Boolean(
      binding.target &&
      (hasOptions || localSpeech || row.taskType !== 'text_embedding'),
    )}
    {@const open = expandable && openRows[row.taskType] === true}
    {@const detailsId = `${uid}-${row.taskType}-details`}
    <!-- svelte-ignore a11y_click_events_have_key_events, a11y_no_static_element_interactions (pointer shortcut for the row; the details button is the keyboard control) -->
    <div
      class="s-row s-task-model-row"
      class:s-entity__head--toggle={expandable}
      onclick={expandable
        ? (event) => handleRowClick(event, row.taskType)
        : undefined}
    >
      <div class="s-row-info">
        <div class="s-row-label">
          {showTaskLabels || !row.label ? row.title() : row.label()}
          <InfoHint
            text={row.help()}
            ariaLabel={t('settings.specializedModels.aboutAria', {
              name: row.title(),
            })}
          />
        </div>
        {#if row.description}
          <div class="s-row-desc">{row.description()}</div>
        {/if}
        {#if decisionFacts}
          <div class="s-row-desc" data-decision-target-facts>
            {decisionFacts}
          </div>
        {/if}
      </div>
      <div class="s-row-control s-row-control--task-model">
        <ModelPicker
          id={`settings-specialized-${row.taskType}`}
          value={binding.target}
          options={editor.targetOptions(row.taskType)}
          placeholder={t('settings.specializedModels.noTarget')}
          ariaLabel={row.title()}
          disabled={editor.loading}
          triggerClass="settings-view__dropdown"
          onValueChange={(value) => changeTarget(row.taskType, value)}
        />
        {#if expandable}
          <Button
            variant="tertiary"
            icon
            class="s-disclosure-btn"
            aria-controls={detailsId}
            aria-expanded={open}
            ariaLabel={t('settings.specializedModels.detailsAria', {
              name: row.title(),
            })}
            onClick={() => setRowOpen(row.taskType, !open)}
          >
            <span
              class="disclosure-chevron"
              class:disclosure-chevron--open={open}
              aria-hidden="true"
            ></span>
          </Button>
        {:else}
          <span class="s-disclosure-spacer" aria-hidden="true"></span>
        {/if}
      </div>
    </div>

    <TaskModelLoadErrors {editor} {row} />
    {#if expandable}
      <!-- The chosen target's options, local speech setup and fallback
           chain continue its row once opened. They stay mounted, so settings
           search finds and opens them. -->
      <div
        id={detailsId}
        class="s-group__block s-group__block--attached s-task-model-details"
        hidden={!open}
      >
        {#if hasOptions}
          <TaskModelOptions
            {editor}
            taskType={row.taskType}
            title={row.title()}
          />
        {/if}

        {#if localSpeech}
          {#key binding.target}
            <LocalSpeechSupport
              {active}
              target={binding.target}
              metadata={selectedTarget?.metadata}
              tts={row.taskType === 'text_to_speech'}
              taskSurfaceBusy={editor.surfaceBusy}
              onReady={() => editor.refreshTargets(row.taskType)}
            />
          {/key}
        {/if}

        {#if row.taskType !== 'text_embedding'}
          <TaskModelFallbacks
            {editor}
            taskType={row.taskType}
            title={row.title()}
            {active}
          />
        {/if}
      </div>
    {/if}
  {/each}
  {@render children?.(editor)}
</div>

{#if showSpeechMemory}
  <div class="s-task-memory" data-local-speech-memory>
    <header class="s-section__head s-section__head--inner">
      <h3 class="s-section__title">
        {t('settings.localSpeech.memoryTitle')}
        <InfoHint
          text={t('settings.localSpeech.memoryHelp')}
          ariaLabel={t('settings.specializedModels.aboutAria', {
            name: t('settings.localSpeech.memoryTitle'),
          })}
        />
      </h3>
    </header>
    {#if speechMemoryError}<div role="alert">{speechMemoryError}</div>{/if}
    {#if !speechMemory && !speechMemoryError}
      <div class="s-group__note" role="status">
        {t('settings.localSpeech.memoryChecking')}
      </div>
    {/if}
    {#if speechMemoryModels.length}
      <div class="s-group">
        {#each speechMemoryModels as model (model.target)}
          <div
            class="s-row s-row--compact"
            data-speech-memory-target={model.target}
          >
            <div class="s-row-info">
              <div class="s-row-label">{model.label}</div>
              <div class="s-row-desc" role="status" aria-live="polite">
                {#if speechUnloading.has(model.target)}
                  {t('settings.localSpeech.unloading')}
                {:else if model.busy}
                  {t('settings.localSpeech.memoryBusy')}
                {:else if model.loaded}
                  {t('settings.localSpeech.memoryLoaded')}
                {:else}
                  {t('settings.localSpeech.memoryEmpty')}
                {/if}
              </div>
              {#if speechUnloadErrors[model.target]}
                <div role="alert">{speechUnloadErrors[model.target]}</div>
              {/if}
            </div>
            <div class="s-row-control">
              <Button
                disabled={speechUnloading.has(model.target) ||
                  !model.loaded ||
                  model.busy}
                ariaLabel={t('settings.localSpeech.unloadAria', {
                  model: model.label,
                })}
                onClick={() => unloadSpeechMemory(model)}
                >{t('settings.localSpeech.unloadButton')}</Button
              >
            </div>
          </div>
        {/each}
      </div>
    {/if}
  </div>
{/if}

{#if footer}
  {@render footer({
    saving: editor.saving,
    pending: editor.participant.hasChanges(),
    save: () => editor.participant.runSave('manual'),
  })}
{:else}
  <div class="s-footer">
    <SaveStatus
      saving={editor.saving}
      pending={editor.participant.hasChanges()}
      onClick={() => editor.participant.runSave('manual')}
    />
  </div>
{/if}
