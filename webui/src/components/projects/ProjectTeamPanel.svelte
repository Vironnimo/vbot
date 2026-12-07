<script>
  import { untrack } from 'svelte';
  import { t, tOr } from '$lib/i18n.js';
  import InfoHint from '../ui/InfoHint.svelte';
  import Banner from '../ui/Banner.svelte';
  import Button from '../ui/Button.svelte';
  import Toggle from '../ui/Toggle.svelte';
  import EmptyState from '../ui/EmptyState.svelte';
  import { tooltip } from '$lib/tooltip.js';
  import SearchableDropdown from '../SearchableDropdown.svelte';
  import {
    selectModelValue,
    filterModelSelectOptions,
    buildModelSelectOptions,
    modelFilterFooterLabel,
    modelSelectionValue,
    parseModelSelectionValue,
  } from '$lib/modelSelection.js';
  import {
    memberFieldIsOverridden,
    projectAgentTargetSummary,
    projectTeamToolNames,
    sourceKind,
  } from '$lib/projectsView.js';
  import Dropdown from '../Dropdown.svelte';
  import CompactionPolicyEditor from '../compaction/CompactionPolicyEditor.svelte';
  import SamplingSettings from '../sampling/SamplingSettings.svelte';
  import StatusChip from '../ui/StatusChip.svelte';
  import ToolAccessEditor from '../tools/ToolAccessEditor.svelte';
  import { permissionProfileLabel } from '$lib/permissionRules.js';
  import PermissionProfilePicker from '../permissions/PermissionProfilePicker.svelte';
  import ProjectSourceList from './ProjectSourceList.svelte';
  import DisclosureRow from '../ui/DisclosureRow.svelte';
  import { sourceCountLabel } from './projectLabels.js';
  import ProjectModelMappings from './ProjectModelMappings.svelte';
  import {
    effortOptionsForReasoning,
    effortForReasoning,
    reasoningForModelValue,
    samplingRecommendationsForModelValue,
  } from '$lib/agentForm.js';
  let {
    projectsState = $bindable(),
    projectsController,
    requestedMember = '',
    scanAction,
    findingsExpanded = $bindable(false),
    trackModelDropdownOpen,
    updateToolAccessOverride,
    clearOverride,
    navigateToExtensions,
  } = $props();

  // A Team override may name any Project-configurable Tool.
  let teamToolNames = $derived(projectTeamToolNames(projectsState.toolCatalog));

  function agentTargetPolicyText(member) {
    const summary = projectAgentTargetSummary(member, projectsState.activeTeam);
    if (summary.mode === 'unavailable') {
      return t('projects.team.agentTargetsUnavailable');
    }
    if (summary.mode === 'self') {
      return t('projects.team.agentTargetsSelf');
    }
    if (summary.mode === 'all') {
      return t('projects.team.agentTargetsAll');
    }
    return t('projects.team.agentTargetsLimited', {
      agents: summary.agents.join(', '),
    });
  }

  const EFFECTIVE_FIELD_META = Object.freeze({
    model: {
      label: () => t('projects.team.effectiveModel'),
      empty: () => t('projects.team.valueNotConfigured'),
    },
    thinking_effort: {
      label: () => t('projects.team.effectiveThinkingEffort'),
      empty: () => t('projects.team.valueProviderDefault'),
    },
    temperature: {
      label: () => t('projects.team.effectiveTemperature'),
      empty: () => t('projects.team.valueProviderDefault'),
    },
    top_p: {
      label: () => t('projects.team.effectiveTopP'),
      empty: () => t('projects.team.valueProviderDefault'),
    },
  });
  const EFFECTIVE_FIELDS = Object.keys(EFFECTIVE_FIELD_META);

  // The collapsed row's details card: the description leads; the rows give
  // the Agent's address, its effective run values with where each comes
  // from, and the repository file that defines it.
  function memberDetails(member) {
    const effectiveRow = (field) => {
      const display = effectiveDisplay(member, field);
      return {
        label: display.label,
        value: display.sourceLabel
          ? t('projects.team.valueWithSource', {
              value: display.value,
              source: display.sourceLabel,
            })
          : display.value,
        tone: display.isEmpty ? 'muted' : undefined,
      };
    };
    const projectId = projectsState.selectedProjectId;
    return {
      title: member.display_name,
      text: member.description,
      rows: [
        {
          label: t('projects.team.address'),
          value: projectId ? `${member.agent_id}@${projectId}` : '',
          mono: true,
        },
        ...EFFECTIVE_FIELDS.map(effectiveRow),
        permissionsRow(member),
        {
          label: t('projects.team.sourceFileLabel'),
          value: member.source_path,
          mono: true,
        },
      ],
    };
  }

  // Whether Permission Rules limit the member, and the most specific level
  // that set them.
  function permissionsRow(member) {
    const entry = member?.effective?.permission_rules ?? {};
    const value = member.overrides?.permission_profile
      ? permissionProfileLabel(member.overrides.permission_profile)
      : entry.value === null || entry.value === undefined
        ? t('permissions.preset.full_access')
        : t('permissions.session.badge');
    const source = sourceLabel(entry.source);
    return {
      label: t('permissions.title'),
      value: source
        ? t('projects.team.valueWithSource', { value, source })
        : value,
    };
  }

  function permissionsSourceText(member) {
    const entry = member?.effective?.permission_rules ?? {};
    if (member.overrides?.permission_profile)
      return permissionProfileLabel(member.overrides.permission_profile);
    if (entry.value === null || entry.value === undefined) {
      return t('permissions.preset.full_access');
    }
    return t('projects.team.permissionsFrom', {
      source: sourceLabel(entry.source),
    });
  }

  function toggleMember(agentId) {
    projectsState.expandedMembers = {
      ...projectsState.expandedMembers,
      [agentId]: !projectsState.expandedMembers[agentId],
    };
  }

  function toggleFindings() {
    findingsExpanded = !findingsExpanded;
  }

  function overrideDraft(agentId) {
    return projectsController.overrideDraft(agentId);
  }

  function updateOverrideDraft(agentId, field, value) {
    projectsController.updateOverrideDraft(agentId, field, value);
  }

  function updateOverrideModelSelection(agentId, selectedValue) {
    const selection = parseModelSelectionValue(selectedValue);
    projectsController.updateOverrideDraft(
      agentId,
      'model',
      modelSelectionValue(selection.model, selection.connectionLocalId),
    );
    const member = projectsState.activeTeam.find(
      (entry) => entry.agent_id === agentId,
    );
    const draft = overrideDraft(agentId);
    const effort = effortForReasoning(
      draft.thinking_effort,
      reasoningForModelValue(
        draft.model || member?.effective?.model?.value,
        projectsState.availableModels,
      ),
    );
    if (effort !== draft.thinking_effort) {
      updateOverrideDraft(agentId, 'thinking_effort', effort);
    }
  }

  function effectiveDisplay(member, field) {
    const meta = EFFECTIVE_FIELD_META[field];
    const entry = member?.effective?.[field] ?? { value: null, source: null };
    const isEmpty = entry.value === null || entry.value === undefined;
    return {
      label: meta.label(),
      value: isEmpty ? meta.empty() : String(entry.value),
      isEmpty,
      sourceLabel: sourceLabel(entry.source),
    };
  }

  function sourceLabel(source) {
    switch (source) {
      case 'override':
        return t('projects.team.sourceOverride');
      case 'agent':
        return t('projects.team.sourceAgentFile');
      case 'repository':
        return t('projects.team.sourceRepository');
      case 'project_default':
        return t('projects.team.sourceProjectDefault');
      case 'global_default':
        return t('projects.team.sourceGlobalDefault');
      default:
        return '';
    }
  }

  function overrideEffortOptions(member) {
    const reasoning = reasoningForModelValue(
      overrideDraft(member.agent_id).model ||
        member?.effective?.model?.value ||
        '',
      projectsState.availableModels,
    );
    return effortOptionsForReasoning(reasoning).map((option) => ({
      value: option,
      label: t(`agents.form.thinkingEffortOption.${option}`),
    }));
  }

  // The sampling overrides with the recommendations of the Model this member
  // runs: the drafted override Model, else the effective one.
  function overrideSamplingFields(member) {
    const draft = overrideDraft(member.agent_id);
    const recommendations = samplingRecommendationsForModelValue(
      draft.model || member?.effective?.model?.value || '',
      projectsState.availableModels,
    );
    const field = (fieldName) => ({
      value: draft[fieldName] ?? '',
      hint: inheritedSamplingHint(member, fieldName),
      explicit: memberFieldIsOverridden(member, fieldName),
      recommended: recommendations[fieldName],
      clearLabel: t('projects.team.clearOverride'),
    });
    return { temperature: field('temperature'), top_p: field('top_p') };
  }

  // What applies while the box is empty: the repository, Project or global value
  // with its source, or the Provider default. An overridden field has no
  // inherited value to show, so it gets no hint.
  function inheritedSamplingHint(member, field) {
    if (memberFieldIsOverridden(member, field)) return '';
    const display = effectiveDisplay(member, field);
    const value = display.sourceLabel
      ? t('projects.team.valueWithSource', {
          value: display.value,
          source: display.sourceLabel,
        })
      : display.value;
    return t('projects.team.samplingInherited', { value });
  }

  function overrideModelOptions(member) {
    const selectedModelValue = overrideDraft(member.agent_id).model;
    return filterModelSelectOptions(allOverrideModelOptions(member), {
      showAll: Boolean(projectsState.showAllOverrideModels[member.agent_id]),
      selectedModelValue,
    });
  }

  function allOverrideModelOptions(member) {
    return buildModelSelectOptions({
      models: projectsState.availableModels,
      connections: projectsState.availableConnections,
      selectedModelValue: overrideDraft(member.agent_id).model,
      emptyLabel: t('projects.team.overrideModelPlaceholder'),
    });
  }

  function overrideModelFilterFooter(member) {
    const showAll = Boolean(
      projectsState.showAllOverrideModels[member.agent_id],
    );
    return modelFilterFooterLabel({
      showAll,
      hiddenCount:
        allOverrideModelOptions(member).length -
        overrideModelOptions(member).length,
    });
  }

  function toggleShowAllOverrideModels(agentId) {
    projectsState.showAllOverrideModels = {
      ...projectsState.showAllOverrideModels,
      [agentId]: !projectsState.showAllOverrideModels[agentId],
    };
  }

  function isOverrideBusy(agentId, field) {
    return projectsController.isOverrideBusy(agentId, field);
  }

  function applyClearOverride(agentId, field) {
    void clearOverride(agentId, field);
  }

  let agentSources = $derived(
    projectsState.editForm.sources.filter(
      (source) => sourceKind(source, projectsState.activeSources) === 'agents',
    ),
  );

  function groupLabel(type) {
    return tOr(`projects.report.group.${type}`, type);
  }
</script>

<div class="management-topic" id="project-detail-panel-team">
  <section class="s-section" aria-labelledby="project-section-team">
    <header class="s-section__head">
      <h3 class="s-section__title" id="project-section-team">
        {t('projects.detail.sectionTeam')}
      </h3>
      <InfoHint text={t('projects.detail.teamInfo')} />
      <div class="s-section__aside">{@render scanAction?.()}</div>
    </header>
    <div class="s-section__body">
      {#if projectsState.activeReport && !projectsState.activeReport.clean}
        <Banner variant="warn" role="status">
          <span>
            {projectsState.activeReport.findingCount === 1
              ? t('projects.report.findingCountOne')
              : t('projects.report.findingCountMany', {
                  count: projectsState.activeReport.findingCount,
                })}
          </span>
          <Button
            variant="tertiary"
            aria-expanded={findingsExpanded}
            onClick={toggleFindings}
          >
            {findingsExpanded
              ? t('projects.report.hideDetails')
              : t('projects.report.showDetails')}
          </Button>
        </Banner>
        {#if findingsExpanded}
          {#each projectsState.activeReport.groups as group (group.type)}
            <div class="s-subhead projects-finding-head">
              <h4 class="s-subhead__title">{groupLabel(group.type)}</h4>
            </div>
            <ul class="s-group projects-findings">
              {#each group.findings as finding, index (`${group.type}-${index}`)}
                <li class="projects-finding">
                  <span class="projects-finding-detail">
                    {finding.detail}
                  </span>
                  {#if finding.agent_id}
                    <span class="projects-finding-meta">
                      {t('projects.report.finding.agent', {
                        agentId: finding.agent_id,
                      })}
                    </span>
                  {/if}
                  {#if finding.source_path}
                    <span class="projects-finding-meta">
                      {t('projects.report.finding.source', {
                        source: finding.source_path,
                      })}
                    </span>
                  {/if}
                </li>
              {/each}
            </ul>
          {/each}
        {/if}
      {/if}

      {#if projectsState.scanLoading}
        <p class="projects-scan-loading" role="status">
          {t('projects.loading')}
        </p>
      {:else if projectsState.activeTeam.length === 0}
        <EmptyState density="compact" description={t('projects.team.empty')} />
      {:else}
        <ul class="s-group projects-team">
          {#each projectsState.activeTeam as member (member.agent_id)}
            {@const expanded =
              projectsState.expandedMembers[member.agent_id] === true}
            {@const summary = effectiveDisplay(member, 'model')}
            <li
              class="projects-team-member"
              class:projects-team-member--expanded={expanded}
              data-testid={`project-team-member-${member.agent_id}`}
            >
              <button
                type="button"
                class="projects-team-header"
                data-testid={`project-team-toggle-${member.agent_id}`}
                {@attach (element) => {
                  if (requestedMember !== member.agent_id) return;
                  untrack(() => {
                    projectsState.expandedMembers[member.agent_id] = true;
                    element.focus({ preventScroll: true });
                    element.scrollIntoView?.({ block: 'nearest' });
                  });
                }}
                aria-expanded={expanded}
                use:tooltip={() => memberDetails(member)}
                onclick={() => toggleMember(member.agent_id)}
              >
                <span
                  class="disclosure-chevron projects-team-chevron"
                  class:disclosure-chevron--open={expanded}
                  class:projects-team-chevron--open={expanded}
                  aria-hidden="true"
                ></span>
                <span class="projects-team-name">
                  {member.display_name}
                  <StatusChip
                    variant={member.status === 'ready' ? 'neutral' : 'warning'}
                    >{member.source} · {t(
                      `projects.status.${member.status}`,
                    )}</StatusChip
                  >
                </span>
                <span class="projects-team-summary">
                  {summary.value}
                </span>
              </button>

              {#if expanded}
                <div class="projects-team-detail">
                  <ul class="projects-effective-list">
                    {#each EFFECTIVE_FIELDS as field (field)}
                      {@const display = effectiveDisplay(member, field)}
                      <li class="projects-effective-row">
                        <span class="projects-effective-label">
                          {display.label}
                        </span>
                        <span
                          class="projects-effective-value"
                          class:projects-effective-value--muted={display.isEmpty}
                        >
                          {display.value}
                        </span>
                        {#if display.sourceLabel}
                          <span class="projects-effective-source">
                            {t('projects.team.fromSource', {
                              source: display.sourceLabel,
                            })}
                          </span>
                        {/if}
                      </li>
                    {/each}
                  </ul>

                  <div class="projects-member-block">
                    <div class="cfg-toolbar projects-member-toolbar">
                      <h4 class="cfg-toolbar__title">
                        {t('projects.team.overridesTitle')}
                        <InfoHint text={t('projects.team.overrideHelp')} />
                      </h4>
                    </div>

                    <div class="cfg-card projects-override-card">
                      <div class="cfg-pair projects-override-card__pair">
                        <div class="projects-override-field">
                          <div class="cfg-label">
                            <label
                              for={`project-override-model-${member.agent_id}`}
                            >
                              {t('projects.team.effectiveModel')}
                            </label>
                            {#if memberFieldIsOverridden(member, 'model')}
                              <Button
                                variant="tertiary"
                                class="projects-clear-override"
                                data-testid={`project-override-clear-model-${member.agent_id}`}
                                onClick={() =>
                                  applyClearOverride(member.agent_id, 'model')}
                              >
                                {t('projects.team.clearOverride')}
                              </Button>
                            {/if}
                          </div>
                          <div>
                            <SearchableDropdown
                              id={`project-override-model-${member.agent_id}`}
                              value={selectModelValue(
                                overrideDraft(member.agent_id).model,
                                overrideModelOptions(member),
                              )}
                              options={overrideModelOptions(member)}
                              placeholder={t(
                                'projects.team.overrideModelPlaceholder',
                              )}
                              searchPlaceholder={t(
                                'projects.manage.modelSearchPlaceholder',
                              )}
                              emptyLabel={t('projects.manage.modelSearchEmpty')}
                              ariaLabel={t('projects.team.effectiveModel')}
                              triggerClass="projects-dropdown"
                              panelClass="projects-view__search-panel"
                              footerActionLabel={overrideModelFilterFooter(
                                member,
                              )}
                              onFooterAction={() =>
                                toggleShowAllOverrideModels(member.agent_id)}
                              onOpenChange={trackModelDropdownOpen}
                              onValueChange={(value) =>
                                updateOverrideModelSelection(
                                  member.agent_id,
                                  value,
                                )}
                            />
                          </div>
                        </div>

                        <div class="projects-override-field">
                          <div class="cfg-label">
                            <label
                              for={`project-override-thinking-${member.agent_id}`}
                            >
                              {t('projects.team.effectiveThinkingEffort')}
                            </label>
                            {#if memberFieldIsOverridden(member, 'thinking_effort')}
                              <Button
                                variant="tertiary"
                                class="projects-clear-override"
                                data-testid={`project-override-clear-thinking-${member.agent_id}`}
                                onClick={() =>
                                  applyClearOverride(
                                    member.agent_id,
                                    'thinking_effort',
                                  )}
                              >
                                {t('projects.team.clearOverride')}
                              </Button>
                            {/if}
                          </div>
                          <div>
                            <Dropdown
                              id={`project-override-thinking-${member.agent_id}`}
                              value={overrideDraft(member.agent_id)
                                .thinking_effort}
                              options={overrideEffortOptions(member)}
                              ariaLabel={t(
                                'projects.team.effectiveThinkingEffort',
                              )}
                              triggerClass="projects-dropdown"
                              onValueChange={(value) =>
                                updateOverrideDraft(
                                  member.agent_id,
                                  'thinking_effort',
                                  value,
                                )}
                            />
                          </div>
                        </div>
                      </div>

                      <div class="projects-sampling">
                        <SamplingSettings
                          idPrefix={`project-override-${member.agent_id}`}
                          fields={overrideSamplingFields(member)}
                          onChange={(field, value) =>
                            updateOverrideDraft(member.agent_id, field, value)}
                          onClear={(field) =>
                            applyClearOverride(member.agent_id, field)}
                        />
                      </div>

                      <div
                        class="projects-member-field projects-override-row--policy"
                      >
                        <div class="projects-member-field__info">
                          <span class="s-row-label">
                            {t('projects.team.compactionPolicy')}
                          </span>
                          {#if overrideDraft(member.agent_id).compaction_policy}
                            <Button
                              variant="tertiary"
                              class="projects-clear-override"
                              onClick={() =>
                                memberFieldIsOverridden(
                                  member,
                                  'compaction_policy',
                                )
                                  ? applyClearOverride(
                                      member.agent_id,
                                      'compaction_policy',
                                    )
                                  : updateOverrideDraft(
                                      member.agent_id,
                                      'compaction_policy',
                                      null,
                                    )}
                            >
                              {memberFieldIsOverridden(
                                member,
                                'compaction_policy',
                              )
                                ? t('projects.team.clearOverride')
                                : t('common.cancel')}
                            </Button>
                          {/if}
                        </div>
                        {#if overrideDraft(member.agent_id).compaction_policy}
                          <div class="projects-member-field__wide">
                            <CompactionPolicyEditor
                              value={overrideDraft(member.agent_id)
                                .compaction_policy}
                              onChange={(value) =>
                                updateOverrideDraft(
                                  member.agent_id,
                                  'compaction_policy',
                                  value,
                                )}
                              idPrefix={`project-compaction-${member.agent_id}`}
                            />
                          </div>
                        {:else}
                          <div class="projects-member-field__control">
                            <Button
                              variant="secondary"
                              onClick={() =>
                                updateOverrideDraft(
                                  member.agent_id,
                                  'compaction_policy',
                                  $state.snapshot(
                                    projectsState.globalCompactionPolicy ?? {},
                                  ),
                                )}
                            >
                              {t('projects.team.customizeCompaction')}
                            </Button>
                          </div>
                        {/if}
                      </div>
                    </div>
                  </div>

                  <div class="s-group">
                    <div class="s-row s-row--compact">
                      <div class="s-row-info">
                        <div class="s-row-label">
                          {t('memory.projectUsage')}
                          <InfoHint text={t('memory.projectUsageHelp')} />
                        </div>
                        <div class="s-row-desc">
                          {overrideDraft(member.agent_id).project_memory_enabled
                            ? t('agents.form.projectMemoryOn')
                            : t('projects.team.projectMemoryOff')}
                          {#if memberFieldIsOverridden(member, 'project_memory_enabled')}
                            <Button
                              variant="tertiary"
                              onClick={() =>
                                applyClearOverride(
                                  member.agent_id,
                                  'project_memory_enabled',
                                )}>{t('projects.team.clearOverride')}</Button
                            >
                          {/if}
                        </div>
                      </div>
                      <div class="s-row-control">
                        <Toggle
                          checked={overrideDraft(member.agent_id)
                            .project_memory_enabled}
                          ariaLabel={t('memory.projectUsage')}
                          onChange={(value) =>
                            updateOverrideDraft(
                              member.agent_id,
                              'project_memory_enabled',
                              value,
                            )}
                        />
                      </div>
                    </div>
                  </div>

                  <div class="projects-member-block">
                    <div class="cfg-toolbar projects-member-toolbar">
                      <h4 class="cfg-toolbar__title">
                        {t('projects.team.toolAccessOverride')}
                        <InfoHint
                          text={t('projects.team.toolAccessOverrideHelp')}
                        />
                      </h4>
                      <StatusChip
                        class="cfg-toolbar__end"
                        variant={memberFieldIsOverridden(member, 'tool_access')
                          ? 'info'
                          : 'neutral'}
                      >
                        {memberFieldIsOverridden(member, 'tool_access')
                          ? t('projects.team.toolOverrideActive')
                          : t('projects.team.repositoryPolicyActive')}
                      </StatusChip>
                    </div>
                    <ToolAccessEditor
                      value={overrideDraft(member.agent_id).tool_access}
                      tools={projectsState.toolCatalog}
                      ceiling={teamToolNames}
                      memoryPromptMode="off"
                      projectMemoryEnabled={projectsState.editForm
                        .memory_enabled &&
                        overrideDraft(member.agent_id).project_memory_enabled}
                      disabled={isOverrideBusy(member.agent_id, 'tool_access')}
                      showReset={memberFieldIsOverridden(member, 'tool_access')}
                      toolLoadingEditable
                      toolLoading={overrideDraft(member.agent_id).tool_loading}
                      toolLoadingDefault={member.tool_loading_default ?? null}
                      toolLoadingDisabled={isOverrideBusy(
                        member.agent_id,
                        'tool_loading',
                      )}
                      onChange={(value) =>
                        updateToolAccessOverride(member.agent_id, value)}
                      onToolLoadingChange={(value) =>
                        updateOverrideDraft(
                          member.agent_id,
                          'tool_loading',
                          value,
                        )}
                      onReset={() =>
                        applyClearOverride(member.agent_id, 'tool_access')}
                      onOpenExtensions={navigateToExtensions}
                    />
                  </div>

                  <div class="projects-member-block">
                    <div class="cfg-toolbar projects-member-toolbar">
                      <h4 class="cfg-toolbar__title">
                        {t('permissions.title')}
                        <InfoHint text={t('permissions.overrideDescription')} />
                      </h4>
                      <StatusChip
                        class="cfg-toolbar__end"
                        variant={member.overrides?.permission_profile ||
                        memberFieldIsOverridden(member, 'permission_rules')
                          ? 'info'
                          : 'neutral'}
                      >
                        {permissionsSourceText(member)}
                      </StatusChip>
                    </div>
                    {#if member.effective?.permission_rules?.error}
                      <p class="s-row-error">
                        {member.effective.permission_rules.error}
                      </p>
                    {/if}
                    <PermissionProfilePicker
                      profile={overrideDraft(member.agent_id)
                        .permission_profile}
                      rules={overrideDraft(member.agent_id).permission_rules}
                      inherited={member.permission_rules_default ?? null}
                      level="override"
                      agentId={projectsState.selectedProjectId
                        ? `${member.agent_id}@${projectsState.selectedProjectId}`
                        : ''}
                      disabled={isOverrideBusy(
                        member.agent_id,
                        'permission_rules',
                      )}
                      idPrefix={`project-permission-rules-${member.agent_id}`}
                      onChange={(profile, rules) => {
                        const linking =
                          profile ||
                          overrideDraft(member.agent_id).permission_profile;
                        updateOverrideDraft(
                          member.agent_id,
                          linking ? 'permission_profile' : 'permission_rules',
                          linking ? profile : rules,
                        );
                      }}
                    />
                  </div>

                  <div class="projects-member-block">
                    <div class="cfg-toolbar projects-member-toolbar">
                      <h4 class="cfg-toolbar__title">
                        {t('projects.team.translation')}
                      </h4>
                    </div>
                    {#if member.unavailable_reason}<p>
                        {member.unavailable_reason}
                      </p>{/if}
                    <ul>
                      {#each member.translations as entry, index (`${entry.setting}:${index}`)}<li
                        >
                          <code>{entry.setting}</code>: {t(
                            `projects.translation.${entry.status}`,
                          )} — {entry.detail}
                        </li>{/each}
                    </ul>
                  </div>
                  <div class="projects-member-block projects-member-facts">
                    <p class="projects-tools-line">
                      {agentTargetPolicyText(member)}
                    </p>
                    <p class="projects-tools-follow">
                      {t('projects.team.agentTargetsRepoOwned')}
                    </p>
                    {#if member.denied_tools.length > 0}
                      <p class="projects-tools-line">
                        {t('projects.team.deniedToolsBaseline', {
                          tools: member.denied_tools.join(', '),
                        })}
                      </p>
                      <p class="projects-tools-follow">
                        {t('projects.team.deniedToolsBaselineHelp')}
                      </p>
                    {/if}
                    {#if member.source_path}
                      <p class="projects-source-line">
                        {t('projects.team.sourceFile', {
                          path: member.source_path,
                          format: member.source,
                        })}
                      </p>
                    {/if}
                  </div>
                </div>
              {/if}
            </li>
          {/each}
        </ul>
        {#if projectsState.shadowedTeam.length}
          <details>
            <summary>{t('projects.team.shadowed')}</summary>
            <ul>
              {#each projectsState.shadowedTeam as member (`${member.source_path}:${member.agent_id}`)}<li
                >
                  {member.display_name} · {member.source} · {member.source_path}
                </li>{/each}
            </ul>
          </details>
        {/if}
      {/if}

      <div class="s-group">
        <DisclosureRow
          label={t('projects.sources.agentsTitle')}
          help={t('projects.sources.agentsHelp')}
          summary={sourceCountLabel(agentSources)}
          attached={false}
          blockId="project-agent-sources-block"
          blockClass="s-group__block--list"
        >
          <ProjectSourceList
            {projectsState}
            {projectsController}
            kind="agents"
          />
        </DisclosureRow>
      </div>
      <ProjectModelMappings {projectsState} {projectsController} />
    </div>
  </section>
</div>
