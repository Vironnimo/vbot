<script>
  // The Agent page's Personality & Memory section (webui/design.md ->
  // Configuration page design requirement): two groups of setting rows. The
  // first says who the Agent is (Soul, custom System Prompt); the second
  // what it remembers (Personal Memory with its entries, Project Memory,
  // Session-start commands, compaction with its policy rows, Librarian).
  import { contextCommandsSummary } from '$lib/contextCommands.js';
  import { t } from '$lib/i18n.js';
  import Button from '../ui/Button.svelte';
  import DisclosureRow from '../ui/DisclosureRow.svelte';
  import InfoHint from '../ui/InfoHint.svelte';
  import SegmentedControl from '../ui/SegmentedControl.svelte';
  import Toggle from '../ui/Toggle.svelte';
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
    availableModels,
    availableConnections,
    onModelDropdownOpenChange,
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
      <!-- Who the Agent is: its Soul and its own System Prompt. -->
      <div class="s-group agents-view__personality">
        {#if formMode === AGENT_FORM_MODE_EDIT && agent}
          <AgentSoul
            agentId={agent.id}
            agentName={agent.name}
            refreshKey={agent}
          />
        {/if}
        <div class="s-row s-row--compact">
          <div class="s-row-info">
            <div class="s-row-label">
              {t('agents.form.customSystemPrompt')}
              <InfoHint text={t('agents.form.customPromptDescription')} />
            </div>
            <div class="s-row-desc">
              {#if formMode === AGENT_FORM_MODE_EDIT && formValues.custom_system_prompt_enabled}
                <Button variant="tertiary" onClick={navigateToAgentPrompt}>
                  {t('agents.form.editAgentPrompt')}
                </Button>
              {:else}
                {t('agents.form.customPromptOff')}
              {/if}
            </div>
          </div>
          <div class="s-row-control">
            <Toggle
              class="agents-view__prompt-toggle"
              checked={formValues.custom_system_prompt_enabled}
              disabled={formMode === AGENT_FORM_MODE_CREATE}
              ariaLabel={t('agents.form.customSystemPrompt')}
              onChange={(next) => {
                void handleCustomPromptToggle(next);
              }}
            />
          </div>
        </div>
      </div>

      <!-- What the Agent remembers and carries between Sessions. -->
      <div class="s-group agents-view__memory-group">
        <div class="s-row s-row--compact">
          <div class="s-row-info">
            <div class="s-row-label">
              <span id="agent-memory-prompt-mode-label"
                >{t('agents.form.memoryPromptMode')}</span
              >
              <InfoHint text={t('agents.form.memoryModeHelp')} />
            </div>
          </div>
          <div class="s-row-control">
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
        {/if}

        <div class="s-row s-row--compact">
          <div class="s-row-info">
            <div class="s-row-label">
              {t('memory.projectUsage')}
              <InfoHint text={t('memory.projectUsageHelp')} />
            </div>
            <div class="s-row-desc">
              {formValues.project_memory_enabled
                ? t('agents.form.projectMemoryOn')
                : t('agents.form.projectMemoryOff')}
            </div>
          </div>
          <div class="s-row-control">
            <Toggle
              checked={formValues.project_memory_enabled}
              ariaLabel={t('memory.projectUsage')}
              onChange={(next) => (formValues.project_memory_enabled = next)}
            />
          </div>
        </div>

        {#if formMode === AGENT_FORM_MODE_EDIT}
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

        <div class="s-row s-row--compact">
          <div class="s-row-info">
            <div class="s-row-label">
              {t('agents.customCompaction')}
              <InfoHint text={t('agents.customCompactionHelp')} />
            </div>
            <div class="s-row-desc">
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
            </div>
          </div>
          <div class="s-row-control">
            <Toggle
              checked={formValues.compaction_policy !== null}
              ariaLabel={t('compaction.scope.agentOwn')}
              onChange={setOwnCompactionPolicy}
            />
          </div>
        </div>
        {#if formValues.compaction_policy}
          <div class="s-group__rows">
            <CompactionPolicyEditor
              layout="rows"
              value={formValues.compaction_policy}
              onChange={(next) => (formValues.compaction_policy = next)}
              idPrefix="agent-compaction"
              summaryModelPicker={{
                models: availableModels,
                connections: availableConnections,
                onOpenChange: onModelDropdownOpenChange,
              }}
            />
          </div>
        {/if}

        <div class="s-row s-row--compact">
          <div class="s-row-info">
            <div class="s-row-label">
              {t('agents.form.librarian')}
              <InfoHint
                text={`${t('agents.form.librarianDescription')}\n\n${t('agents.form.librarianHelp')}`}
              />
            </div>
            <div class="s-row-desc">
              {formValues.librarian_enabled !== false
                ? t('agents.form.librarianOn')
                : t('agents.form.librarianOff')}
            </div>
          </div>
          <div class="s-row-control">
            <Toggle
              class="agents-view__librarian-toggle"
              checked={formValues.librarian_enabled !== false}
              ariaLabel={t('agents.form.librarian')}
              onChange={(next) => (formValues.librarian_enabled = next)}
            />
          </div>
        </div>
      </div>
    </div>
  </section>
</div>
