<script>
  // The Agent page's Personality & Memory section (webui/design.md ->
  // Configuration page design requirement): the Soul card, the Personal
  // Memory card with its mode segment, entries and Session-start commands,
  // then tiles for the on/off settings. An Agent compaction policy opens its
  // fields under the tiles.
  import { contextCommandsSummary } from '$lib/contextCommands.js';
  import { t } from '$lib/i18n.js';
  import Button from '../ui/Button.svelte';
  import DisclosureRow from '../ui/DisclosureRow.svelte';
  import InfoHint from '../ui/InfoHint.svelte';
  import SegmentedControl from '../ui/SegmentedControl.svelte';
  import SettingTile from '../ui/SettingTile.svelte';
  import CompactionPolicyEditor from '../compaction/CompactionPolicyEditor.svelte';
  import {
    AGENT_FORM_MODE_EDIT,
    AGENT_FORM_MODE_CREATE,
    AGENT_MEMORY_PROMPT_MODES,
  } from '$lib/agentForm.js';
  import TextArea from '../ui/TextArea.svelte';
  import MemoryEntriesEditor from '../memory/MemoryEntriesEditor.svelte';
  import AgentSoul from './AgentSoul.svelte';

  let {
    agent,
    onNavigateToSettingsPanel,
    memoriesRefreshToken,
    formValues = $bindable(),
    formMode,
    handleCustomPromptToggle,
    navigateToAgentPrompt,
    showAgentToast,
    viewErrorMessage,
  } = $props();

  // Richest first, so the segment reads from "more" to "off".
  let memoryModeOptions = $derived(
    [...AGENT_MEMORY_PROMPT_MODES]
      .sort(
        (a, b) =>
          ['agent_user', 'agent', 'off'].indexOf(a) -
          ['agent_user', 'agent', 'off'].indexOf(b),
      )
      .map((option) => ({
        value: option,
        label: t(`agents.form.memoryModeShort.${option}`),
        tooltip: t(`agents.form.memoryPromptModeOption.${option}`),
      })),
  );

  function setOwnCompactionPolicy(enabled) {
    formValues.compaction_policy = enabled
      ? $state.snapshot(agent?.effective_compaction_policy ?? {})
      : null;
  }
</script>

<div class="agents-view__part" id="agent-detail-panel-behavior">
  <section class="s-section" aria-labelledby="agent-section-context">
    <header class="s-section__head">
      <h3 class="s-section__title" id="agent-section-context">
        {t('agents.personalityMemory')}
      </h3>
    </header>
    <div class="s-section__body cfg-stack">
      {#if formMode === AGENT_FORM_MODE_EDIT && agent}
        <AgentSoul
          agentId={agent.id}
          agentName={agent.name}
          refreshKey={agent}
        />
      {/if}

      <div class="s-group agents-view__memory-group">
        <div class="s-group__block agents-view__memory-mode">
          <div class="cfg-pair cfg-pair--center">
            <div class="cfg-label agents-view__memory-label">
              <span id="agent-memory-prompt-mode-label"
                >{t('agents.form.memoryPromptMode')}</span
              >
              <InfoHint text={t('agents.form.memoryModeHelp')} />
            </div>
            <SegmentedControl
              id="agent-memory-prompt-mode"
              ariaLabelledby="agent-memory-prompt-mode-label"
              value={formValues.memory_prompt_mode}
              options={memoryModeOptions}
              onChange={(next) => (formValues.memory_prompt_mode = next)}
            />
          </div>
        </div>

        {#if formMode === AGENT_FORM_MODE_EDIT}
          <MemoryEntriesEditor
            agentId={agent?.id ?? ''}
            activeScopes={formValues.memory_prompt_mode === 'agent_user'
              ? ['agent', 'user']
              : formValues.memory_prompt_mode === 'agent'
                ? ['agent']
                : []}
            refreshToken={memoriesRefreshToken}
            onToast={showAgentToast}
            {viewErrorMessage}
          />

          <DisclosureRow
            label={t('agents.form.contextCommands')}
            labelFor="agent-context-commands"
            help={t('agents.form.contextCommandsHelp')}
            summary={contextCommandsSummary(formValues.context_commands)}
            toggleLabel={t('contextCommands.aria')}
            blockId="agent-context-commands-block"
            blockClass="agents-view__commands"
          >
            <TextArea
              id="agent-context-commands"
              code
              autoGrow
              rows={2}
              value={formValues.context_commands}
              placeholder={t('agents.form.contextCommandsPlaceholder')}
              ariaLabel={t('agents.form.contextCommands')}
              onInput={(next) => {
                formValues.context_commands = next;
              }}
            />
          </DisclosureRow>
        {/if}
      </div>

      <div class="cfg-tiles">
        <SettingTile
          label={t('memory.projectUsage')}
          help={t('memory.projectUsageHelp')}
          summary={formValues.project_memory_enabled
            ? t('agents.form.projectMemoryOn')
            : t('agents.form.projectMemoryOff')}
          checked={formValues.project_memory_enabled}
          onChange={(next) => (formValues.project_memory_enabled = next)}
        />
        <SettingTile
          label={t('agents.form.librarian')}
          help={`${t('agents.form.librarianDescription')}\n\n${t('agents.form.librarianHelp')}`}
          summary={formValues.librarian_enabled !== false
            ? t('agents.form.librarianOn')
            : t('agents.form.librarianOff')}
          toggleClass="agents-view__librarian-toggle"
          checked={formValues.librarian_enabled !== false}
          onChange={(next) => (formValues.librarian_enabled = next)}
        />
        <SettingTile
          label={t('agents.customCompaction')}
          help={t('agents.customCompactionHelp')}
          ariaLabel={t('compaction.scope.agentOwn')}
          checked={formValues.compaction_policy !== null}
          onChange={setOwnCompactionPolicy}
        >
          {#if formValues.compaction_policy}
            {t('agents.form.compactionOwn')}
          {:else}
            {t('agents.form.compactionShared')}
            <Button
              variant="tertiary"
              onClick={() => onNavigateToSettingsPanel('compaction')}
              >{t('agents.shared.title')}</Button
            >
          {/if}
        </SettingTile>
        <SettingTile
          label={t('agents.form.customSystemPrompt')}
          help={t('agents.form.customPromptDescription')}
          toggleClass="agents-view__prompt-toggle"
          checked={formValues.custom_system_prompt_enabled}
          disabled={formMode === AGENT_FORM_MODE_CREATE}
          onChange={(next) => {
            void handleCustomPromptToggle(next);
          }}
        >
          {#if formMode === AGENT_FORM_MODE_EDIT && formValues.custom_system_prompt_enabled}
            <Button variant="tertiary" onClick={navigateToAgentPrompt}>
              {t('agents.form.editAgentPrompt')}
            </Button>
          {:else}
            {t('agents.form.customPromptOff')}
          {/if}
        </SettingTile>
      </div>

      {#if formValues.compaction_policy}
        <div class="s-group">
          <CompactionPolicyEditor
            layout="rows"
            value={formValues.compaction_policy}
            onChange={(next) => (formValues.compaction_policy = next)}
            idPrefix="agent-compaction"
          />
        </div>
      {/if}
    </div>
  </section>
</div>
