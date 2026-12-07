<script>
  import {
    getSettings as reloadDraftSettings,
    updateSettings as submitDraftSettings,
  } from '$lib/api.js';

  // The skill-directory rows moved out of Settings: a read-only default
  // directory plus the autosaved additional-directories list. Ported from the
  // retired SettingsSkillsPanel with its exact save semantics.
  import { onDestroy, untrack } from 'svelte';

  import Button from '../ui/Button.svelte';
  import InfoHint from '../ui/InfoHint.svelte';
  import SaveStatus from '../ui/SaveStatus.svelte';
  import PathField from '../ui/PathField.svelte';
  import {
    createDebouncedAutosave,
    useAutosaveContext,
  } from '$lib/autosave.js';
  import { t } from '$lib/i18n.js';
  import { isImeComposing } from '$lib/keyboard.js';
  import { createSettingsEditorDraft } from '$lib/settingsEditorDraft.svelte.js';
  import {
    createSkillDirectoriesUpdatePayload,
    getDefaultSkillDirectoryValue,
    getSkillDirectories,
  } from '$lib/settingsView.js';

  const noop = () => {};

  let { settings = null, onCommit = noop, onError = noop } = $props();

  let skillDirectories = $state(untrack(() => getSkillDirectories(settings)));
  let newSkillDirectory = $state('');
  let saving = $state(false);
  let addElement = $state();
  const directoriesDraft = createSettingsEditorDraft({
    reload: reloadDraftSettings,
    submit: submitDraftSettings,
    getSettings: () => settings,
    onError: (message) => onError(message),
    fromSettings: getSkillDirectories,
    read: () => skillDirectories,
    write: (next) => (skillDirectories = next),
    toPayload: createSkillDirectoriesUpdatePayload,
  });

  export function focusNewDirectory() {
    addElement?.querySelector('input')?.focus();
  }

  let defaultSkillDirectoryValue = $derived(
    getDefaultSkillDirectoryValue(settings),
  );
  let saveDisabled = $derived(
    saving || directoriesMatch(skillDirectories, getSkillDirectories(settings)),
  );
  const autosaveContext = useAutosaveContext();
  const directoryAutosave = createDebouncedAutosave({
    getSnapshot: () => [...skillDirectories],
    hasChanges: () =>
      !directoriesMatch(skillDirectories, getSkillDirectories(settings)),
    save: saveSkillDirectories,
  });
  const unregisterDirectoryAutosave = autosaveContext.register(
    directoryAutosave.participant,
  );

  $effect(() => {
    if (saveDisabled) {
      return;
    }

    directoryAutosave.scheduleRun();

    return () => {
      directoryAutosave.cancelPendingTimer();
    };
  });

  onDestroy(() => {
    unregisterDirectoryAutosave();
    directoryAutosave.cancelPendingTimer();
  });

  function directoriesMatch(left, right) {
    if (left.length !== right.length) {
      return false;
    }

    return left.every((item, index) => item === right[index]);
  }

  function addSkillDirectories(paths) {
    const next = [
      ...new Set([
        ...skillDirectories,
        ...paths.map((path) => path.trim()).filter(Boolean),
      ]),
    ];
    if (next.length !== skillDirectories.length) skillDirectories = next;
    newSkillDirectory = '';
    onError('');
  }

  function removeSkillDirectory(directory) {
    skillDirectories = skillDirectories.filter((item) => item !== directory);
    onError('');
  }

  function handleSkillDirectoryKeydown(event) {
    if (event.key !== 'Enter' || isImeComposing(event)) {
      return;
    }

    event.preventDefault();
    addSkillDirectories([newSkillDirectory]);
  }

  async function saveSkillDirectories() {
    if (directoriesMatch(skillDirectories, getSkillDirectories(settings))) {
      return true;
    }

    return directoriesDraft.save({
      onCommit,
      onError,
      setSaving: (value) => (saving = value),
    });
  }
</script>

<!-- Two titled sections in the page grammar (styles/settings/sections.css):
     the editable additional directories with their save state on the
     heading line, then the read-only default directory. -->
<section class="s-section" aria-labelledby="skills-section-directories">
  <div class="s-section__head">
    <h3 class="s-section__title" id="skills-section-directories">
      {t('settings.skills.extraDirectories')}
      <InfoHint text={t('settings.skills.extraDirectoriesDescription')} />
    </h3>
    <div class="s-section__aside">
      <SaveStatus
        {saving}
        pending={directoryAutosave.participant.hasChanges()}
        onClick={() => directoryAutosave.participant.runSave('manual')}
      />
    </div>
  </div>
  <div class="s-section__body">
    <div class="s-group">
      {#if skillDirectories.length === 0}
        <p class="s-group__block s-group__note skills-directory-empty">
          {t('settings.skills.emptyDirectories')}
        </p>
      {:else}
        {#each skillDirectories as directory (directory)}
          <div class="skills-directory-item">
            <span class="skills-directory-path">{directory}</span>
            <Button
              variant="secondary"
              ariaLabel={t('settings.skills.removeDirectory', {
                path: directory,
              })}
              onClick={() => removeSkillDirectory(directory)}
            >
              {t('common.remove')}
            </Button>
          </div>
        {/each}
      {/if}

      <div class="s-group__block skills-directory-add" bind:this={addElement}>
        <PathField
          mode="directory"
          projectShortcuts
          rememberLocation="skill-directories"
          onSelectMany={addSkillDirectories}
          value={newSkillDirectory}
          onInput={(next) => (newSkillDirectory = next)}
          placeholder={t('settings.skills.pathPlaceholder')}
          ariaLabel={t('settings.skills.extraDirectories')}
          onkeydown={handleSkillDirectoryKeydown}
        />
        <Button
          variant="secondary"
          disabled={!newSkillDirectory.trim()}
          onClick={() => addSkillDirectories([newSkillDirectory])}
        >
          {t('settings.skills.addDirectory')}
        </Button>
      </div>
    </div>
  </div>
</section>

<section class="s-section" aria-labelledby="skills-section-default-directory">
  <div class="s-section__head">
    <h3 class="s-section__title" id="skills-section-default-directory">
      {t('settings.skills.defaultDirectory')}
      <InfoHint text={t('settings.skills.defaultDirectoryDescription')} />
    </h3>
  </div>
  <div class="s-section__body">
    <div class="s-group">
      <div class="skills-directory-item">
        <span class="skills-directory-path">{defaultSkillDirectoryValue}</span>
      </div>
    </div>
  </div>
</section>

<style>
  .skills-directory-add {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: var(--space-sm);
  }

  .skills-directory-add :global(.path-field) {
    flex: 1;
    min-width: 180px;
  }

  .skills-directory-empty {
    margin: 0;
  }

  .skills-directory-item {
    display: flex;
    min-height: 48px;
    align-items: center;
    justify-content: space-between;
    gap: var(--space-sm);
    padding: 8px 18px;
  }

  .skills-directory-path {
    min-width: 0;
    color: var(--text-hi);
    font-family: var(--font-mono);
    font-size: var(--fs-mono-sm);
    word-break: break-all;
  }

  @media (max-width: 640px) {
    .skills-directory-item {
      padding-inline: 14px;
    }
  }
</style>
