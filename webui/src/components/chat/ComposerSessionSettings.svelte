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
  // - Output speed: keep the last measured rate across requests. Until the
  //   first rate, show the latest first-token latency. The tooltip describes
  //   the same sample as the row.
  // - More menu: rarely needed Session settings, so they do not crowd the
  //   row; its dot says one of them differs from the default.
  import { onDestroy } from 'svelte';
  import { checkSshDirectory } from '$lib/api.js';
  import { parseAgentAddress } from '$lib/agentAddress.js';
  import ContributionSurface from '../extensions/ContributionSurface.svelte';
  import {
    THINKING_EFFORT_OPTIONS,
    effortOptionsForReasoning,
    inheritedEffortForReasoning,
    reasoningForModelValue,
  } from '$lib/agentForm.js';
  import { activeLocaleTag, t } from '$lib/i18n.js';
  import {
    buildModelSelectOptions,
    filterModelSelectOptions,
    modelEffortMap,
    modelFilterFooterLabel,
    modelIdParts,
    modelSupportsFastMode,
    modelSelectionParts,
    parseModelSelectionValue,
    selectModelValue,
  } from '$lib/modelSelection.js';
  import { formatDurationMs } from '$lib/chatTimelinePresentation/time.js';
  import {
    executionLabel,
    executionLeavesServer,
    sshLocation,
    useComputers,
  } from '$lib/computers.svelte.js';
  import { sshSetupError } from '$lib/sshSetup.js';
  import { tooltip } from '$lib/tooltip.js';
  import Dropdown from '../Dropdown.svelte';
  import SearchableDropdown from '../SearchableDropdown.svelte';
  import Button from '../ui/Button.svelte';
  import Banner from '../ui/Banner.svelte';
  import Modal from '../ui/Modal.svelte';
  import SshDirectoryFields from '../ui/SshDirectoryFields.svelte';
  import ContextMenu from '../ui/ContextMenu.svelte';
  import { contextMenuAnchor } from '../ui/contextMenu.js';
  import SaveStatus from '../ui/SaveStatus.svelte';
  import SessionPermissionsBadge from '../permissions/SessionPermissionsBadge.svelte';
  import SessionComputerSettings from './SessionComputerSettings.svelte';

  const noop = () => {};

  let {
    view,
    active = true,
    uiContext = {},
    commands = {},
    outputSpeed = null,
    outputLatency = null,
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

  let showAllModels = $state(false);
  let modelPicker = $state(null);

  export function openModelPicker() {
    return modelPicker?.open();
  }

  let models = $derived(view.catalog?.models ?? []);
  let connections = $derived(view.catalog?.connections ?? []);

  // --- Project ---------------------------------------------------------

  const sshChoice = ':ssh';
  let sshEditor = $state(null);
  let sshForm = $derived(
    active && sshEditor && sshEditor.key === view.key && view.kind === 'draft'
      ? sshEditor.directory
      : null,
  );
  $effect(() => {
    if (sshEditor && !sshForm) closeSshEditor();
  });
  onDestroy(closeSshEditor);
  let projectValue = $derived(view.project.value ?? null);
  let remoteDirectory = $derived(
    view.sshDirectory ??
      projects.find((project) => project.project_id === projectValue)
        ?.ssh_directory,
  );
  let remoteLabel = $derived(sshLocation(remoteDirectory));
  function chooseProject(value) {
    if (value === sshChoice) {
      sshEditor = {
        key: view.key,
        directory: { ...(view.sshDirectory ?? { host: '', path: '' }) },
        error: '',
        checking: false,
      };
    } else {
      onSelectProject(value);
    }
  }

  function closeSshEditor() {
    sshEditor = null;
  }

  async function useSsh(event) {
    event.preventDefault();
    const editor = sshEditor;
    if (editor?.checking || !sshForm?.host.trim() || !sshForm.path.trim())
      return;
    const directory = { host: sshForm.host, path: sshForm.path };
    editor.checking = true;
    editor.error = '';
    try {
      await checkSshDirectory(directory);
      if (sshEditor === editor && sshForm) {
        onSelectSshDirectory(directory);
        closeSshEditor();
      }
    } catch (error) {
      if (sshEditor === editor && sshForm) {
        editor.error =
          sshSetupError(error) ||
          t('computers.sshCheckFailed', {
            reason: error?.message || t('common.unknown'),
          });
      }
    } finally {
      editor.checking = false;
    }
  }
  let projectListed = $derived(
    !projectValue ||
      projects.some((project) => project.project_id === projectValue),
  );
  // Only a loaded list can say a Project is no longer registered.
  let projectMissing = $derived(
    view.project.known &&
      !view.project.team &&
      projectsLoaded &&
      !projectListed,
  );
  // A draft's own choice reads like a Model or effort override.
  let projectChosen = $derived(
    view.project.editable &&
      (Boolean(view.sshDirectory) ||
        projectValue !== (view.project.defaultValue ?? null)),
  );
  let projectLabel = $derived(
    view.sshDirectory ? remoteLabel : projectName(projectValue),
  );
  let projectOptions = $derived.by(() => {
    const defaultValue = view.project.defaultValue ?? null;
    const agentDefault = t('chat.sessionSettings.agentDefault');
    const options = [
      {
        value: '',
        label: t('chat.sessionSettings.workspace'),
        secondaryLabel: defaultValue === null ? agentDefault : '',
      },
      ...projects.map((project) => ({
        value: project.project_id,
        label: project.display_name || project.project_id,
        secondaryLabel: [
          sshLocation(project.ssh_directory),
          project.project_id === defaultValue && agentDefault,
        ]
          .filter(Boolean)
          .join(' · '),
      })),
    ];
    if (!projectListed) {
      // Not (yet) listed: shown by id, marked unavailable once the list says
      // so.
      options.push({
        value: projectValue,
        label: projectValue,
        secondaryLabel: projectMissing
          ? t('chat.sessionSettings.projectUnavailable')
          : '',
        disabled: projectMissing,
      });
    }
    options.push({
      value: sshChoice,
      label: view.sshDirectory
        ? remoteLabel
        : t('computers.chooseSshDirectory'),
      secondaryLabel: view.sshDirectory
        ? t('computers.chooseSshDirectory')
        : '',
    });
    return options;
  });
  let projectTooltip = $derived({
    title: projectLabel,
    text: remoteDirectory && !view.sshDirectory ? remoteLabel : projectHint(),
    placement: 'top',
  });

  function projectName(projectId) {
    if (!projectId) {
      return t('chat.sessionSettings.workspace');
    }
    const project = projects.find(
      (candidate) => candidate.project_id === projectId,
    );
    return project?.display_name || projectId;
  }

  function projectHint() {
    if (view.project.team) {
      return t('chat.sessionSettings.teamProjectHint');
    }
    if (projectMissing) {
      return t('chat.sessionSettings.projectMissing');
    }
    if (view.sshDirectory) return t('computers.sshDirectory');
    return view.project.editable
      ? t('chat.sessionSettings.projectDraftHint')
      : t('chat.sessionSettings.projectFixedHint');
  }

  // --- Agent -----------------------------------------------------------

  let agentOptions = $derived.by(() => {
    if (!view.agent) {
      return [];
    }
    const options = view.agent.choices.map((choice) => ({
      value: choice.address,
      label: choice.name,
      secondaryLabel: choice.projectId ? projectName(choice.projectId) : '',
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
  let allModelOptions = $derived.by(() => {
    if (!view.catalog) {
      // Until the catalog answers, offer what is known without calling a
      // chosen Model unavailable.
      const { model } = parseModelSelectionValue(view.model);
      return view.model
        ? [
            {
              value: view.model,
              label: model,
              labelLead: modelIdParts(model).lead,
            },
          ]
        : [];
    }
    // Keep an existing pin visible. New choices leave Connection routing
    // to the Runtime.
    const [, ...catalogOptions] = buildModelSelectOptions({
      models,
      connections,
      modelOnly: true,
      selectedModelValue: view.model,
    });
    return catalogOptions;
  });
  let modelOptions = $derived(
    filterModelSelectOptions(allModelOptions, {
      showAll: showAllModels,
      selectedModelValue: view.model,
    }),
  );
  let modelFilterFooter = $derived(
    modelFilterFooterLabel({
      showAll: showAllModels,
      hiddenCount: allModelOptions.length - modelOptions.length,
    }),
  );
  let modelValue = $derived(selectModelValue(view.model, modelOptions));
  // The quiet row shows a Model's catalog name (its id until the catalog
  // answers); the list keeps the ids it is searched by.
  let modelNames = $derived(
    new Map(models.map((model) => [model.id, model.name])),
  );
  let modelPickerOptions = $derived(
    modelOptions.map((option) => {
      const value = option.value || view.defaultModel;
      if (!value) return option;
      const { model } = parseModelSelectionValue(value);
      const name = modelNames.get(model);
      // Without a catalog name, an option already labelled with the id shows
      // it as is, its provider path muted.
      if (!name && option.labelLead) return option;
      return {
        ...option,
        triggerLabel: name || model,
        disabled: option.isUnavailable,
      };
    }),
  );
  let modelTooltip = $derived.by(() => {
    const value = view.model || view.defaultModel;
    const text = t('chat.sessionSettings.modelHint');
    if (!value) {
      return { title: t('chat.sessionSettings.model'), text, placement: 'top' };
    }
    const parts = modelSelectionParts(value, connections);
    // A Session can temporarily display the Agent's default while its actual
    // selection is loading. Only a known, available route can claim ZDR.
    const retentionHint =
      view.modelKnown !== false &&
      modelOptions.find((option) => option.value === value)?.retentionHint;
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
        ...(retentionHint ? [{ value: retentionHint }] : []),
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

  // --- Output speed ----------------------------------------------------

  let speedLabel = $derived.by(() => {
    const rate = outputSpeed?.output_tokens_per_second;
    if (
      outputSpeed?.basis !== 'streaming' ||
      !Number.isFinite(rate) ||
      rate <= 0
    )
      return '';
    const label = t('chat.sessionSettings.speedValue', {
      rate: new Intl.NumberFormat(activeLocaleTag(), {
        maximumFractionDigits: rate < 10 ? 1 : 0,
        minimumFractionDigits: rate < 10 ? 1 : 0,
      }).format(rate),
    });
    return outputSpeed.estimated
      ? t('chat.sessionSettings.approximateValue', { value: label })
      : label;
  });
  let latencyLabel = $derived(
    Number.isFinite(outputLatency?.first_token_ms)
      ? t('chat.sessionSettings.latencyValue', {
          duration: formatDurationMs(outputLatency.first_token_ms),
        })
      : '',
  );
  let measureLabel = $derived(speedLabel || latencyLabel);

  let measureTooltip = $derived.by(() => {
    if (!measureLabel) return null;
    const rows = [];
    const speed = speedLabel ? outputSpeed : null;
    const sample = speed ?? outputLatency;
    if (sample.model) {
      rows.push({
        label: t('chat.sessionSettings.model'),
        value: sample.model,
      });
    }
    if (speed) {
      const rate = speed.output_tokens_per_second.toLocaleString(
        activeLocaleTag(),
        {
          minimumFractionDigits: 1,
          maximumFractionDigits: 1,
        },
      );
      rows.push({
        label: t('chat.sessionSettings.speedRate'),
        value: speed.estimated
          ? t('chat.sessionSettings.approximateValue', { value: rate })
          : rate,
      });
    }
    const provider = sample.provider;
    if (Number.isFinite(provider?.output_tokens_per_second)) {
      rows.push({
        label: t('chat.sessionSettings.providerSpeed'),
        value: t('chat.sessionSettings.speedValue', {
          rate: provider.output_tokens_per_second.toLocaleString(
            activeLocaleTag(),
            { maximumFractionDigits: 1 },
          ),
        }),
      });
    }
    if (Number.isFinite(sample.first_token_ms)) {
      rows.push({
        label: t('chat.sessionSettings.firstToken'),
        value: formatDurationMs(sample.first_token_ms),
      });
    }
    if (Number.isFinite(speed?.tokens) && Number.isFinite(speed.window_ms)) {
      const count = speed.tokens.toLocaleString(activeLocaleTag());
      const tokens = speed.estimated
        ? t('chat.sessionSettings.approximateValue', { value: count })
        : count;
      const seconds = (speed.window_ms / 1000).toLocaleString(
        activeLocaleTag(),
        {
          maximumFractionDigits: speed.window_ms >= 10000 ? 0 : 3,
        },
      );
      rows.push({
        label: t('chat.sessionSettings.speedSample'),
        value: t('chat.sessionSettings.speedSampleValue', { tokens, seconds }),
      });
    }
    return {
      title: t('chat.sessionSettings.lastMeasurement'),
      rows,
      placement: 'top',
    };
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

  // --- More menu -------------------------------------------------------

  const computers = useComputers();
  let moreMenu = $state.raw(null);
  let computersOpen = $state(false);
  let computerLabel = $derived(
    executionLabel(view.execution, computers?.computers ?? []),
  );
  const sshSelected = $derived(
    Boolean(remoteDirectory) || view.execution?.computer_id?.startsWith('ssh_'),
  );
  let moreChanged = $derived(
    !sshSelected && executionLeavesServer(view.execution),
  );
  let moreTooltip = $derived({
    title: t('chat.sessionSettings.more'),
    text: sshSelected
      ? remoteLabel || t('computers.sshDirectory')
      : moreChanged
        ? computerLabel
        : '',
    placement: 'top',
  });

  function openMoreMenu(event) {
    moreMenu = {
      ...contextMenuAnchor(event),
      label: t('chat.sessionSettings.more'),
      items: [
        {
          id: 'computers',
          label: t('computers.label'),
          hint: sshSelected
            ? remoteLabel || t('computers.sshDirectory')
            : computerLabel,
          disabled: sshSelected,
          onSelect: () => {
            computersOpen = true;
            void computers?.refresh();
          },
        },
      ],
    };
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
      class:session-settings__field--override={projectChosen}
      class:session-settings__field--warning={projectMissing}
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
          value={view.sshDirectory ? sshChoice : (projectValue ?? '')}
          options={projectOptions}
          ariaLabel={t('chat.sessionSettings.project')}
          triggerClass="session-settings__picker"
          triggerTooltip={projectTooltip}
          panelMinWidth={200}
          onValueChange={chooseProject}
        />
      {:else}
        <span
          class="session-settings__value"
          role="group"
          aria-label={t('chat.sessionSettings.project')}
          use:tooltip={projectTooltip}
        >
          <span class="session-settings__value-label">{projectLabel}</span>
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

{#snippet moreContribution()}
  <Button
    variant="tertiary"
    icon
    class="session-settings__more"
    ariaLabel={t('chat.sessionSettings.more')}
    tooltip={moreTooltip}
    aria-haspopup="menu"
    aria-expanded={moreMenu !== null}
    onClick={openMoreMenu}
  >
    <svg
      viewBox="0 0 16 16"
      width="14"
      height="14"
      fill="currentColor"
      aria-hidden="true"
    >
      <circle cx="3.5" cy="8" r="1.25" />
      <circle cx="8" cy="8" r="1.25" />
      <circle cx="12.5" cy="8" r="1.25" />
    </svg>
    {#if moreChanged}
      <span class="session-settings__more-dot" data-more-changed></span>
    {/if}
  </Button>
{/snippet}

{#snippet performanceContribution()}
  {#if measureLabel}
    <span class="session-settings__field session-settings__field--icon">
      <svg
        class="session-settings__icon"
        viewBox="0 0 16 16"
        width="13"
        height="13"
        aria-hidden="true"
      >
        <path d="M2.5 11.5a5.5 5.5 0 1 1 11 0" />
        <path d="M8 11.5l2.5-3.5" />
      </svg>
      <!-- svelte-ignore a11y_no_noninteractive_tabindex (The measurement details are keyboard-accessible.) -->
      <span
        class="session-settings__value session-settings__value--speed"
        role="group"
        tabindex="0"
        aria-label={speedLabel
          ? t('chat.sessionSettings.speed')
          : t('chat.sessionSettings.latency')}
        use:tooltip={measureTooltip}
      >
        <span class="session-settings__value-label">{measureLabel}</span>
      </span>
    </span>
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
    <SearchableDropdown
      bind:this={modelPicker}
      value={modelValue}
      options={modelPickerOptions}
      ariaLabel={t('chat.sessionSettings.model')}
      searchPlaceholder={t('agents.form.modelSearchPlaceholder')}
      emptyLabel={t('agents.form.modelSearchEmpty')}
      triggerClass="session-settings__picker"
      triggerTooltip={modelTooltip}
      panelMinWidth={300}
      footerActionLabel={modelFilterFooter}
      onFooterAction={() => (showAllModels = !showAllModels)}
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
        {
          id: 'core:session-settings.more',
          title: t('chat.sessionSettings.more'),
          order: 40,
          render: moreContribution,
        },
        {
          id: 'core:session-settings.performance',
          title: t('chat.sessionSettings.speed'),
          order: 50,
          render: performanceContribution,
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
      ]}
    />
  </div>
  <ContributionSurface
    surface="chat.composer.footer"
    context={contributionContext}
    {commands}
  />
</div>

<ContextMenu menu={moreMenu} onClose={() => (moreMenu = null)} />

{#if sshForm && view.kind === 'draft'}
  <Modal
    title={t('computers.sshDirectory')}
    description={t('computers.sshSessionCheck')}
    size="sm"
    onClose={closeSshEditor}
  >
    {#snippet body()}
      <form onsubmit={useSsh} aria-busy={sshEditor.checking}>
        <div class="modal-body">
          <SshDirectoryFields
            value={sshForm}
            disabled={sshEditor.checking}
            onChange={(next) => {
              sshEditor.directory = next;
              sshEditor.error = '';
            }}
          />
          {#if sshEditor.error}
            <Banner variant="error" role="alert">{sshEditor.error}</Banner>
          {/if}
        </div>
        <div class="modal-footer">
          <Button variant="secondary" onClick={closeSshEditor}
            >{t('common.cancel')}</Button
          >
          <Button
            variant="primary"
            type="submit"
            disabled={sshEditor.checking ||
              !sshForm.host.trim() ||
              !sshForm.path.trim()}
          >
            {sshEditor.checking
              ? t('computers.checkingSsh')
              : sshEditor.error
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

  .session-settings__start
    :global(.btn-tertiary.btn-icon.session-settings__more) {
    position: relative;
    flex-shrink: 0;
    width: 26px;
    height: 26px;
    min-width: 26px;
    min-height: 26px;
    padding: 0;
  }

  .session-settings__more-dot {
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

  .session-settings__value--speed {
    font-variant-numeric: tabular-nums;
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
