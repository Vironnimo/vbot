<script>
  // The composer's footer row: the Project the displayed conversation works
  // in (left), and the Model and thinking effort it uses (right). The view
  // model comes from `view/sessionSettings.svelte.js`; this component only
  // presents it and reports choices.
  //
  // - Project: a picker in a draft of an Identity Agent; afterwards, and for
  //   a Project team Agent, a read-only name.
  // - Agent: in a draft only, the Agents that can work in its Project; a
  //   choice moves the draft to that Agent.
  // - Fast: a Session-only toggle for supported routes, initially off.
  // - Model: the Session's concrete choice, initially copied from the Agent;
  //   the row names the Model by its catalog name, the tooltip by its id.
  // - Thinking effort: a level the effective Model offers, the Agent's own
  //   marked; hidden for a Model without reasoning.
  // - Computer: only where another computer can be chosen or already is; it
  //   names a default other than the server, its dot says more are allowed.
  // - Add file and context ring: placed for the composer, after the
  //   permissions lock and at the row's end.
  import { createComposerProject } from './composerProject.svelte.js';
  import { parseAgentAddress } from '$lib/agentAddress.js';
  import ContributionSurface from '../extensions/ContributionSurface.svelte';
  import {
    THINKING_EFFORT_OPTIONS,
    effortOptionsForReasoning,
    inheritedEffortForReasoning,
    reasoningForModelValue,
  } from '$lib/agentForm.js';
  import { t } from '$lib/i18n.js';
  import {
    modelEffortMap,
    modelSupportsFastMode,
    modelSelectionParts,
  } from '$lib/modelSelection.js';
  import {
    computersWithSelection,
    executionLabel,
    executionLeavesServer,
    useComputers,
  } from '$lib/computers.svelte.js';
  import { tooltip } from '$lib/tooltip.js';
  import Dropdown from '../Dropdown.svelte';
  import ModelPicker from '../ModelPicker.svelte';
  import Button from '../ui/Button.svelte';
  import Banner from '../ui/Banner.svelte';
  import Modal from '../ui/Modal.svelte';
  import SshDirectoryFields from '../ui/SshDirectoryFields.svelte';
  import SaveStatus from '../ui/SaveStatus.svelte';
  import SessionPermissionsBadge from '../permissions/SessionPermissionsBadge.svelte';
  import SessionComputerSettings from './SessionComputerSettings.svelte';

  const noop = () => {};

  let {
    view,
    active = true,
    uiContext = {},
    commands = {},
    // Renders the composer's context ring.
    usage = null,
    // Renders the composer's Add file button.
    attachment = null,
    projects = [],
    // Until the Project list is read, a Project missing from it is unknown.
    projectsLoaded = false,
    onSelectProject = noop,
    onSelectSshDirectory = noop,
    onSelectAgent = noop,
    onSelectModel = noop,
    onSelectFastMode = noop,
    onSelectThinkingEffort = noop,
    onSelectExecution = noop,
    onModelPickerOpenChange = noop,
  } = $props();

  let modelPicker = $state(null);

  export function openModelPicker() {
    return modelPicker?.open();
  }

  let models = $derived(view.catalog?.models ?? []);
  let connections = $derived(view.catalog?.connections ?? []);

  const project = createComposerProject({
    get active() {
      return active;
    },
    get view() {
      return view;
    },
    get projects() {
      return projects;
    },
    get projectsLoaded() {
      return projectsLoaded;
    },
    get onSelectProject() {
      return onSelectProject;
    },
    get onSelectSshDirectory() {
      return onSelectSshDirectory;
    },
  });

  // --- Agent -----------------------------------------------------------

  let agentOptions = $derived.by(() => {
    if (!view.agent) {
      return [];
    }
    const options = view.agent.choices.map((choice) => ({
      value: choice.address,
      label: choice.name,
      secondaryLabel: choice.projectId
        ? project.projectName(choice.projectId)
        : '',
    }));
    if (!options.some((option) => option.value === view.agent.value)) {
      options.unshift({ value: view.agent.value, label: view.agent.value });
    }
    return options;
  });
  let agentTooltip = $derived({
    title:
      agentOptions.find((option) => option.value === view.agent?.value)
        ?.label ?? t('chat.sessionSettings.agent'),
    text: t('chat.sessionSettings.agentDraftHint'),
    placement: 'top',
  });

  // --- Model -----------------------------------------------------------

  // A Connection pinned by the Agent's Model shows in the tooltip, not the
  // label.
  let modelTooltip = $derived.by(() => {
    const value = view.model || view.defaultModel;
    const text = t('chat.sessionSettings.modelHint');
    if (!value) {
      return { title: t('chat.sessionSettings.model'), text, placement: 'top' };
    }
    const parts = modelSelectionParts(value, connections);
    return {
      text,
      rows: [
        {
          label: t('chat.sessionSettings.model'),
          value: parts.model,
        },
        ...(parts.connection
          ? [{ label: t('agents.details.connection'), value: parts.connection }]
          : []),
      ],
      placement: 'top',
    };
  });

  let fastModeVisible = $derived(modelSupportsFastMode(view.model, models));
  let fastModeTooltip = $derived({
    title: view.fastMode
      ? t('chat.sessionSettings.fastOn')
      : t('chat.sessionSettings.fastOff'),
    text: t('chat.sessionSettings.fastHint'),
    placement: 'top',
  });

  // --- Thinking effort -------------------------------------------------

  let effectiveModel = $derived(view.model || view.defaultModel);
  let reasoning = $derived(reasoningForModelValue(effectiveModel, models));
  let efforts = $derived(modelEffortMap(effectiveModel, models));
  // Shown once the catalog says whether the effective Model reasons (or
  // could not say); a Model without reasoning has no effort to steer.
  let effortVisible = $derived(
    Boolean(effectiveModel) &&
      (Boolean(view.catalog) || view.catalogFailed) &&
      reasoning?.supported !== false,
  );
  // The selected Connection can remap an effort, including "none".
  // Display the result without overwriting the saved preference.
  function displayedEffort(preference) {
    return (
      efforts[preference] ?? inheritedEffortForReasoning(preference, reasoning)
    );
  }
  let selectedEffort = $derived(
    displayedEffort(view.thinkingEffort || view.defaultThinkingEffort),
  );
  let effortOptions = $derived.by(() => {
    const levels = new Set([
      ...effortOptionsForReasoning(reasoning).filter(
        (level) => !Object.hasOwn(efforts, level),
      ),
      ...Object.values(efforts),
    ]);
    // The Agent's own effort is marked like its default Project.
    const agentDefault = t('chat.sessionSettings.agentDefault');
    const defaultEffort = displayedEffort(view.defaultThinkingEffort);
    return THINKING_EFFORT_OPTIONS.filter((level) => levels.has(level)).map(
      (level) => ({
        value: level,
        label: effortLabel(level),
        secondaryLabel: level === defaultEffort ? agentDefault : '',
      }),
    );
  });
  let effortTooltip = $derived({
    title: t('chat.sessionSettings.thinkingEffort'),
    text: t('chat.sessionSettings.effortHint'),
    placement: 'top',
  });

  function effortLabel(level) {
    return level && THINKING_EFFORT_OPTIONS.includes(level)
      ? t(`agents.form.thinkingEffortOption.${level}`)
      : level;
  }

  // --- Computer --------------------------------------------------------

  const computers = useComputers();
  let computersOpen = $state(false);
  const sshSelected = $derived(
    project.remote || view.execution?.computer_id?.startsWith('ssh_'),
  );
  const leavesServer = $derived(executionLeavesServer(view.execution));
  // A failed catalog read still needs a way to retry. A remote directory
  // already names its host in the Project picker.
  const computerVisible = $derived(
    !sshSelected &&
      (computers?.error ||
        leavesServer ||
        computersWithSelection(computers?.computers ?? []).length > 1),
  );
  const computerLabel = $derived(
    executionLabel(view.execution, computers?.computers ?? []),
  );
  const computerNamed = $derived(
    leavesServer && view.execution.computer_id !== 'server',
  );
  const computerTooltip = $derived({
    title: t('computers.sessionTitle'),
    text: computerLabel,
    placement: 'top',
  });

  function openComputers() {
    computersOpen = true;
    void computers?.refresh();
  }
  const contributionContext = $derived({
    ...uiContext,
    agent_id: parseAgentAddress(view.agentAddress ?? '').agentId,
    session_id: view.sessionId ?? '',
    project_id: parseAgentAddress(view.agentAddress ?? '').projectId ?? '',
    has_session: view.kind !== 'draft',
  });
</script>

{#snippet projectContribution()}
  {#if view.project.editable || view.project.known}
    <span
      class="session-settings__field session-settings__field--icon"
      class:session-settings__field--override={project.chosen}
      class:session-settings__field--warning={project.missing}
    >
      <svg
        class="session-settings__icon"
        viewBox="0 0 16 16"
        width="13"
        height="13"
        aria-hidden="true"
      >
        <path
          d="M2 4.5V12a1 1 0 0 0 1 1h10a1 1 0 0 0 1-1V6a1 1 0 0 0-1-1H8L6.5 3H3a1 1 0 0 0-1 1.5z"
        />
      </svg>
      {#if view.project.editable}
        <Dropdown
          value={project.value}
          options={project.options}
          ariaLabel={t('chat.sessionSettings.project')}
          triggerClass="session-settings__picker"
          triggerTooltip={project.tooltip}
          panelMinWidth={200}
          onValueChange={project.chooseProject}
        />
      {:else}
        <span
          class="session-settings__value"
          role="group"
          aria-label={t('chat.sessionSettings.project')}
          use:tooltip={project.tooltip}
        >
          <span class="session-settings__value-label">{project.label}</span>
        </span>
      {/if}
    </span>
  {/if}
{/snippet}

{#snippet agentContribution()}
  {#if view.agent}
    <span class="session-settings__field session-settings__field--icon">
      <svg
        class="session-settings__icon"
        viewBox="0 0 16 16"
        width="13"
        height="13"
        aria-hidden="true"
      >
        <circle cx="8" cy="5.5" r="2.5" />
        <path d="M3 13.5a5 5 0 0 1 10 0" />
      </svg>
      <Dropdown
        value={view.agent.value}
        options={agentOptions}
        ariaLabel={t('chat.sessionSettings.agent')}
        triggerClass="session-settings__picker"
        triggerTooltip={agentTooltip}
        panelMinWidth={200}
        onValueChange={(next) => onSelectAgent(next)}
      />
    </span>
  {/if}
{/snippet}

{#snippet permissionsContribution()}
  {#key [view?.agentAddress, view?.sessionId].join('::')}
    <SessionPermissionsBadge
      agentName={view?.agentName}
      onSelectProfile={view?.selectAccess}
      onAgentAccess={view?.reportAgentAccess}
      draftProfile={view?.permissionProfile}
      draftRefuseApprovals={view?.refuseApprovals}
      onSelectApprovals={view?.selectApprovals}
      agentAddress={view?.agentAddress}
      sessionId={view?.sessionId}
      revision={view?.revision}
      workingProjectId={view?.kind === 'draft' && !view.project.team
        ? (view.project.value ?? null)
        : undefined}
    />
  {/key}
{/snippet}

{#snippet computersContribution()}
  {#if computerVisible}
    <button
      type="button"
      class="session-settings__computer"
      class:session-settings__computer--named={computerNamed}
      aria-label={`${t('computers.sessionTitle')}: ${computerLabel}`}
      aria-haspopup="dialog"
      use:tooltip={computerTooltip}
      onclick={openComputers}
    >
      <svg viewBox="0 0 16 16" width="13" height="13" aria-hidden="true">
        <rect x="2" y="3" width="12" height="8" rx="1" />
        <path d="M6 13.5h4M8 11v2.5" />
      </svg>
      {#if computerNamed}
        <span class="session-settings__value-label">{computerLabel}</span>
      {:else if leavesServer}
        <span class="session-settings__computer-dot" data-computers-changed
        ></span>
      {/if}
    </button>
  {/if}
{/snippet}

{#snippet saveContribution()}
  <SaveStatus saving={view.saving} pending={view.pending} onClick={view.save} />
{/snippet}

{#snippet fastContribution()}
  {#if fastModeVisible}
    <button
      type="button"
      class="session-settings__fast"
      class:session-settings__fast--enabled={view.fastMode}
      aria-label={t('chat.sessionSettings.fastMode')}
      aria-pressed={view.fastMode === true}
      use:tooltip={fastModeTooltip}
      onclick={() => onSelectFastMode(!view.fastMode)}
    >
      <svg width="16" height="16" viewBox="0 0 24 24" aria-hidden="true">
        <path d="m13 2-10 12h8l-1 8 11-12h-8z" />
      </svg>
    </button>
  {/if}
{/snippet}

{#snippet modelContribution()}
  <span
    class="session-settings__field session-settings__field--model"
    class:session-settings__field--override={Boolean(view.model)}
  >
    <ModelPicker
      bind:this={modelPicker}
      catalog={view.catalog ?? null}
      value={view.model}
      modelOnly
      showModelName
      selectionKnown={view.modelKnown !== false}
      ariaLabel={t('chat.sessionSettings.model')}
      triggerClass="session-settings__picker"
      triggerTooltip={modelTooltip}
      panelMinWidth={300}
      onOpenChange={onModelPickerOpenChange}
      onValueChange={(next) => onSelectModel(next)}
    />
  </span>
{/snippet}

{#snippet effortContribution()}
  {#if effortVisible}
    <span
      class="session-settings__field session-settings__field--icon"
      class:session-settings__field--override={Boolean(view.thinkingEffort)}
    >
      <svg
        class="session-settings__icon"
        viewBox="0 0 16 16"
        width="13"
        height="13"
        aria-hidden="true"
      >
        <path
          d="M8 2a4 4 0 0 0-4 4c0 1.5.8 2.8 2 3.5V11h4V9.5A4 4 0 0 0 12 6a4 4 0 0 0-4-4z"
        />
        <path d="M6 13h4" />
      </svg>
      <Dropdown
        value={selectedEffort}
        options={effortOptions}
        ariaLabel={t('chat.sessionSettings.thinkingEffort')}
        triggerClass="session-settings__picker"
        triggerTooltip={effortTooltip}
        panelMinWidth={170}
        onValueChange={(next) => onSelectThinkingEffort(next)}
      />
    </span>
  {/if}
{/snippet}

<div
  class="session-settings"
  role="group"
  aria-label={t('chat.sessionSettings.label')}
>
  <div class="session-settings__start">
    <ContributionSurface
      surface="chat.composer.footer.start"
      context={contributionContext}
      {commands}
      builtins={[
        {
          id: 'core:session-settings.project',
          title: t('chat.sessionSettings.project'),
          order: 10,
          render: projectContribution,
        },
        {
          id: 'core:session-settings.agent',
          title: t('chat.sessionSettings.agent'),
          order: 20,
          render: agentContribution,
        },
        {
          id: 'core:session-settings.permissions',
          title: t('permissions.session.access'),
          order: 30,
          render: permissionsContribution,
        },
        ...(attachment
          ? [
              {
                id: 'core:composer.attachment',
                title: t('chat.attachment.addFile'),
                order: 35,
                render: attachment,
              },
            ]
          : []),
        {
          id: 'core:session-settings.computers',
          title: t('computers.label'),
          order: 40,
          render: computersContribution,
        },
      ]}
    />
  </div>
  <div class="session-settings__end">
    <ContributionSurface
      surface="chat.composer.footer.end"
      context={contributionContext}
      {commands}
      builtins={[
        {
          id: 'core:session-settings.save',
          title: t('common.save'),
          order: 10,
          render: saveContribution,
        },
        {
          id: 'core:session-settings.fast',
          title: t('chat.sessionSettings.fastMode'),
          order: 20,
          render: fastContribution,
        },
        {
          id: 'core:session-settings.model',
          title: t('chat.sessionSettings.model'),
          order: 30,
          render: modelContribution,
        },
        {
          id: 'core:session-settings.effort',
          title: t('chat.sessionSettings.thinkingEffort'),
          order: 40,
          render: effortContribution,
        },
        ...(usage
          ? [
              {
                id: 'core:composer.usage',
                title: t('chat.contextRingLabel'),
                order: 50,
                render: usage,
              },
            ]
          : []),
      ]}
    />
  </div>
  <ContributionSurface
    surface="chat.composer.footer"
    context={contributionContext}
    {commands}
  />
</div>

{#if project.editor}
  {@const editor = project.editor}
  <Modal
    title={t('computers.sshDirectory')}
    description={t('computers.sshSessionCheck')}
    size="sm"
    onClose={project.closeSshEditor}
  >
    {#snippet body()}
      <form onsubmit={project.useSsh} aria-busy={editor.checking}>
        <div class="modal-body">
          <SshDirectoryFields
            value={editor.directory}
            disabled={editor.checking}
            onChange={project.updateDirectory}
          />
          {#if editor.error}
            <Banner variant="error" role="alert">{editor.error}</Banner>
          {/if}
        </div>
        <div class="modal-footer">
          <Button variant="secondary" onClick={project.closeSshEditor}
            >{t('common.cancel')}</Button
          >
          <Button variant="primary" type="submit" disabled={!project.canUseSsh}>
            {editor.checking
              ? t('computers.checkingSsh')
              : editor.error
                ? t('common.retry')
                : t('computers.useDirectory')}
          </Button>
        </div>
      </form>
    {/snippet}
  </Modal>
{/if}

{#if computersOpen}
  <SessionComputerSettings
    value={view.execution}
    disabled={view.executionLocked}
    onClose={() => (computersOpen = false)}
    onChange={onSelectExecution}
    onRetry={view.retryExecution}
  />
{/if}

<style>
  /* A quiet row under the input box: transparent triggers in small muted
     text, a neutral surface on hover, the shared focus ring. A Session's own
     choice reads in full-strength text; the Agent's default stays muted. */
  /* When the row runs out of width, Model and effort wrap below the
     Project, still right-aligned; within them the Model id truncates first. */
  .session-settings {
    display: flex;
    min-width: 0;
    flex-wrap: wrap;
    align-items: center;
    justify-content: space-between;
    gap: 2px 8px;
    padding: 4px 2px 0;
  }

  .session-settings__start,
  .session-settings__end {
    display: flex;
    min-width: 0;
    align-items: center;
    gap: 2px;
  }

  .session-settings__start {
    flex: 0 1 auto;
  }

  .session-settings__end {
    flex: 0 1 auto;
    justify-content: flex-end;
    margin-left: auto;
  }

  .session-settings__computer {
    position: relative;
    display: inline-flex;
    min-width: 26px;
    height: 26px;
    align-items: center;
    justify-content: center;
    gap: 4px;
    padding: 0 6px;
    border: 1px solid transparent;
    border-radius: var(--r-md);
    color: var(--text-lo);
    background: transparent;
    font-size: var(--fs-label-sm);
    cursor: pointer;
  }
  .session-settings__computer--named {
    max-width: 180px;
    color: var(--text-hi);
  }
  .session-settings__computer svg {
    flex-shrink: 0;
    fill: none;
    stroke: currentColor;
    stroke-linecap: round;
    stroke-linejoin: round;
    stroke-width: 1.3;
  }
  .session-settings__computer:hover {
    color: var(--text-hi);
    background: var(--surface-3);
  }
  .session-settings__computer:focus-visible {
    outline: 2px solid var(--accent);
    outline-offset: 2px;
  }

  .session-settings__computer-dot {
    position: absolute;
    top: 3px;
    right: 3px;
    width: 6px;
    height: 6px;
    border-radius: 50%;
    background: var(--accent);
    pointer-events: none;
  }

  .session-settings__fast {
    display: inline-flex;
    flex-shrink: 0;
    align-items: center;
    justify-content: center;
    width: 28px;
    height: 28px;
    padding: 4px;
    border: 1px solid transparent;
    border-radius: var(--r-md);
    color: var(--text-lo);
    background: transparent;
    cursor: pointer;
  }
  .session-settings__fast svg {
    fill: none;
    stroke: currentColor;
    stroke-width: 1.7;
    stroke-linejoin: round;
  }
  .session-settings__fast--enabled {
    color: var(--text-hi);
  }
  .session-settings__fast--enabled svg {
    fill: currentColor;
  }
  .session-settings__fast:hover {
    color: var(--text-hi);
    background: var(--surface-3);
  }
  .session-settings__fast:focus-visible {
    outline: 2px solid var(--accent);
    outline-offset: 2px;
  }

  .session-settings__field {
    position: relative;
    display: flex;
    min-width: 0;
    align-items: center;
    color: var(--text-lo);
  }

  .session-settings__end .session-settings__field--icon {
    flex-shrink: 0;
  }

  .session-settings__field--override {
    color: var(--text-hi);
  }

  .session-settings__field--warning {
    color: var(--amber);
  }

  /* The icon sits over the trigger's start, above its hover and open
     background; clicks pass through to it. */
  .session-settings__icon {
    position: absolute;
    z-index: 1;
    left: 7px;
    flex-shrink: 0;
    fill: none;
    pointer-events: none;
    stroke: currentColor;
    stroke-linecap: round;
    stroke-linejoin: round;
    stroke-width: 1.3;
  }

  .session-settings__field :global(.session-settings__picker) {
    width: auto;
    min-width: 0;
    max-width: 240px;
  }

  /* The Model name takes the room the row has and truncates only without it. */
  .session-settings__field--model {
    flex: 0 1 auto;
  }

  .session-settings__field--model :global(.session-settings__picker) {
    max-width: 100%;
  }

  .session-settings__field :global(.session-settings__picker .dropdown-trigger),
  .session-settings__field
    :global(.session-settings__picker .s-dropdown-trigger),
  .session-settings__value {
    min-height: 26px;
    gap: 4px;
    padding: 2px 6px;
    border: 1px solid transparent;
    border-radius: var(--r-md);
    color: inherit;
    background: transparent;
    font-size: var(--fs-label-sm);
    line-height: 1.4;
  }

  .session-settings__field--icon
    :global(.session-settings__picker .dropdown-trigger),
  .session-settings__field--icon .session-settings__value {
    padding-left: 23px;
  }

  .session-settings__field
    :global(.session-settings__picker .dropdown-trigger:hover:not(:disabled)),
  .session-settings__field
    :global(.session-settings__picker .s-dropdown-trigger:hover:not(:disabled)),
  .session-settings__field
    :global(.session-settings__picker.open .dropdown-trigger),
  .session-settings__field
    :global(.session-settings__picker.open .s-dropdown-trigger) {
    border-color: transparent;
    color: var(--text-hi);
    background: var(--surface-3);
  }

  .session-settings__field--icon:has(
      :global(.dropdown-trigger:hover:not(:disabled))
    )
    .session-settings__icon,
  .session-settings__field--icon:has(:global(.session-settings__picker.open))
    .session-settings__icon {
    color: var(--text-hi);
  }

  .session-settings__field
    :global(.session-settings__picker .dropdown-chevron) {
    color: currentColor;
    opacity: 0.7;
  }

  .session-settings__value {
    display: flex;
    min-width: 0;
    max-width: 240px;
    align-items: center;
    cursor: default;
  }

  .session-settings__value-label {
    min-width: 0;
    overflow: hidden;
    text-overflow: ellipsis;
    white-space: nowrap;
  }

  @media (max-width: 640px) {
    .session-settings__field :global(.session-settings__picker),
    .session-settings__value {
      max-width: 150px;
    }

    .session-settings__field--model :global(.session-settings__picker) {
      max-width: 170px;
    }
  }
</style>
