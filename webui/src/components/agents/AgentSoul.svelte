<script>
  // The Agent's SOUL.md as a setting row: its size and Edit, which opens a
  // docked editor with Write and Preview tabs. The Agent may rewrite
  // its own SOUL.md at any time, so the editor saves explicitly with the
  // revision it read; a conflict offers the current file instead of silently
  // overwriting it.
  import { untrack } from 'svelte';
  import { formatFileSize, t } from '$lib/i18n.js';
  import {
    agentProfileParams,
    useAgentProfileBinding,
  } from '$lib/agentProfileBinding.js';
  import { getAgentSoul, setAgentSoul } from '$lib/api.js';
  import { normalizeSoulText, soulStats } from '$lib/agentSoul.js';
  import MarkdownContent from '../chat/MarkdownContent.svelte';
  import Banner from '../ui/Banner.svelte';
  import Button from '../ui/Button.svelte';
  import InfoHint from '../ui/InfoHint.svelte';
  import ConfirmDialog from '../ui/ConfirmDialog.svelte';
  import Modal from '../ui/Modal.svelte';
  import TabList from '../ui/TabList.svelte';
  import TextArea from '../ui/TextArea.svelte';

  const binding = useAgentProfileBinding();

  let {
    agentId,
    agentName = '',
    // Changes whenever the roster delivers this Agent again, so another
    // window's save shows here too.
    refreshKey = undefined,
  } = $props();

  // `{content, revision, path, prompt_limit_bytes}` as the server sent it.
  let soul = $state(null);
  let loadError = $state('');
  let opening = $state(false);
  let editorOpen = $state(false);
  let draft = $state('');
  // The saved text and revision the draft started from.
  let baseline = $state('');
  let baseRevision = $state('');
  let tab = $state('write');
  let saving = $state(false);
  let saveError = $state('');
  // The file as it is now when a save found it changed: `{content, revision}`.
  let conflict = $state(null);
  let confirmDiscard = $state(false);
  let loadGeneration = 0;
  let refreshAfterClose = false;
  let hasContent = $derived(Boolean(soul?.content.trim()));

  let savedStats = $derived(soulStats(soul?.content));
  let draftStats = $derived(soulStats(draft));
  let dirty = $derived(
    editorOpen && normalizeSoulText(draft) !== normalizeSoulText(baseline),
  );
  let limitBytes = $derived(soul?.prompt_limit_bytes ?? 0);
  let tooLarge = $derived(limitBytes > 0 && draftStats.bytes > limitBytes);
  let editorTabs = $derived([
    { id: 'write', label: t('agents.soul.tabWrite') },
    { id: 'preview', label: t('agents.soul.tabPreview') },
  ]);

  $effect(() => {
    void agentId;
    void refreshKey;
    untrack(() => {
      // Refresh the row without replacing the open draft or its revision.
      if (editorOpen) refreshAfterClose = true;
      else void load();
    });
  });

  async function load() {
    const generation = ++loadGeneration;
    const requestedId = agentId;
    loadError = '';
    try {
      const result = await getAgentSoul(
        requestedId,
        agentProfileParams(binding, requestedId),
      );
      if (generation !== loadGeneration) return;
      soul = result;
      // Only the latest read can start a draft, including a roster refresh
      // that superseded the read started by Edit.
      if (opening) startDraft();
    } catch (error) {
      if (generation !== loadGeneration) return;
      soul = null;
      loadError = error?.message || t('errors.generic');
    } finally {
      if (generation === loadGeneration) opening = false;
    }
  }

  function openEditor() {
    if (opening || editorOpen) return;
    opening = true;
    void load();
  }

  function startDraft() {
    draft = normalizeSoulText(soul.content);
    baseline = draft;
    baseRevision = soul.revision;
    tab = 'write';
    saveError = '';
    conflict = null;
    editorOpen = true;
  }

  function closeEditor() {
    editorOpen = false;
    confirmDiscard = false;
    conflict = null;
    saveError = '';
    if (refreshAfterClose) {
      refreshAfterClose = false;
      void load();
    }
  }

  function requestClose() {
    if (saving) return;
    if (dirty) {
      confirmDiscard = true;
      return;
    }
    closeEditor();
  }

  async function save({ overwrite = false } = {}) {
    if (saving || (!overwrite && (!dirty || conflict))) return;
    saving = true;
    saveError = '';
    try {
      const result = await setAgentSoul(
        agentId,
        draft,
        overwrite && conflict ? conflict.revision : baseRevision,
        agentProfileParams(binding, agentId),
      );
      soul = result;
      closeEditor();
    } catch (error) {
      const current = error?.details?.data;
      if (error?.code === 'soul_conflict' && current) {
        conflict = {
          content: normalizeSoulText(current.content),
          revision: current.revision,
        };
        // Discarding our edits must also leave the saved row up to date.
        soul = { ...soul, ...conflict };
      } else {
        saveError = error?.message || t('errors.generic');
      }
    } finally {
      saving = false;
    }
  }

  // Drops the user's edits for the file as it is now.
  function takeCurrentVersion() {
    if (!conflict) return;
    draft = conflict.content;
    baseline = conflict.content;
    baseRevision = conflict.revision;
    saveError = '';
    conflict = null;
  }

  function onEditorKeydown(event) {
    if ((event.ctrlKey || event.metaKey) && event.key.toLowerCase() === 's') {
      event.preventDefault();
      void save();
    }
  }

  function statsText(stats) {
    const size = formatFileSize(stats.bytes);
    return stats.lines === 1
      ? t('agents.soul.statsOne', { size })
      : t('agents.soul.stats', { lines: stats.lines, size });
  }
</script>

<!-- One row of the Personality group: the size says whether there is a
     Soul and how much of it every Session carries; Edit opens the editor.
     The dialogs stay inside the row so they never become items of the group. -->
<div class="s-row s-row--compact agent-soul">
  <div class="s-row-info">
    <div class="s-row-label" id="agent-soul-label">
      {t('agents.soul.title')}
      <InfoHint text={t('agents.soul.help')} />
    </div>
    {#if loadError}
      <div class="s-row-desc cfg-error" role="alert">
        {t('agents.soul.loadError', { error: loadError })}
      </div>
    {:else}
      <div class="s-row-desc agent-soul__stats">
        {#if !soul}
          {t('agents.soul.loading')}
        {:else if !hasContent}
          {t('agents.soul.empty')}
        {:else}
          {statsText(savedStats)}
        {/if}
      </div>
    {/if}
  </div>
  <div class="s-row-control">
    {#if loadError}
      <Button variant="secondary" onClick={load}>{t('common.retry')}</Button>
    {:else if soul}
      <Button
        variant="secondary"
        aria-describedby="agent-soul-label"
        disabled={opening}
        onClick={openEditor}
      >
        {hasContent ? t('agents.soul.edit') : t('agents.soul.write')}
      </Button>
    {/if}
  </div>

  {#if editorOpen}
    <Modal
      title={t('agents.soul.editorTitle', { name: agentName || agentId })}
      description={t('agents.soul.editorDescription')}
      size="xl"
      variant="sheet"
      class="agent-soul-editor"
      closeDisabled={saving}
      onClose={requestClose}
    >
      {#snippet body()}
        <div class="modal-body agent-soul-editor__body">
          {#if conflict}
            <Banner variant="warn" role="alert">
              {t('agents.soul.conflict')}
              <div class="agent-soul-editor__banner-actions">
                <Button
                  variant="secondary"
                  disabled={saving}
                  onClick={takeCurrentVersion}
                >
                  {t('agents.soul.conflictLoad')}
                </Button>
                <Button
                  variant="tertiary"
                  disabled={saving}
                  onClick={() => save({ overwrite: true })}
                >
                  {t('agents.soul.conflictOverwrite')}
                </Button>
              </div>
            </Banner>
          {/if}
          {#if saveError}
            <Banner variant="error" role="alert">
              {t('agents.soul.saveError', { error: saveError })}
            </Banner>
          {/if}
          {#if tooLarge}
            <Banner variant="warn">
              {t('agents.soul.tooLarge', { limit: formatFileSize(limitBytes) })}
            </Banner>
          {/if}
          <TabList
            items={editorTabs}
            value={tab}
            appearance="segmented"
            density="compact"
            idPrefix="agent-soul"
            ariaLabel={t('agents.soul.viewLabel')}
            onChange={(next) => (tab = next)}
          />
          <div
            class="agent-soul-editor__panel"
            role="tabpanel"
            id={`agent-soul-panel-${tab}`}
            aria-labelledby={`agent-soul-tab-${tab}`}
          >
            {#if tab === 'write'}
              <TextArea
                id="agent-soul-content"
                class="agent-soul-editor__text"
                code
                rows="22"
                value={draft}
                ariaLabel={t('agents.soul.contentLabel')}
                placeholder={t('agents.soul.placeholder')}
                disabled={saving}
                onInput={(next) => (draft = next)}
                onkeydown={onEditorKeydown}
              />
            {:else if draft.trim()}
              <MarkdownContent
                class="msg-markdown md-document agent-soul-editor__preview"
                source={draft}
              />
            {:else}
              <p class="agent-soul__placeholder">
                {t('agents.soul.previewEmpty')}
              </p>
            {/if}
          </div>
        </div>
      {/snippet}
      {#snippet footer()}
        <div class="modal-footer__start agent-soul-editor__status">
          <span>{statsText(draftStats)}</span>
          {#if dirty}
            <span class="agent-soul-editor__dirty"
              >{t('agents.soul.unsaved')}</span
            >
          {/if}
        </div>
        <Button variant="secondary" disabled={saving} onClick={requestClose}>
          {t('common.cancel')}
        </Button>
        <Button
          variant="primary"
          disabled={!dirty || saving || Boolean(conflict)}
          onClick={() => save()}
        >
          {saving ? t('agents.soul.saving') : t('common.save')}
        </Button>
      {/snippet}
    </Modal>
  {/if}

  {#if confirmDiscard}
    <ConfirmDialog
      title={t('agents.soul.discardTitle')}
      body={t('agents.soul.discardMessage')}
      confirmLabel={t('agents.soul.discard')}
      onConfirm={closeEditor}
      onCancel={() => (confirmDiscard = false)}
    />
  {/if}
</div>
