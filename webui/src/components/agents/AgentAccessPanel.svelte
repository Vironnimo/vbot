<script>
  import {
    agentPlacement,
    automaticAgentTargets,
  } from '$lib/agentPlacement.js';
  import { t } from '$lib/i18n.js';
  import {
    agentProfileParams,
    useAgentProfileBinding,
  } from '$lib/agentProfileBinding.js';
  import ToolAccessEditor from '../tools/ToolAccessEditor.svelte';
  import PermissionProfilePicker from '../permissions/PermissionProfilePicker.svelte';
  import StatusChip from '../ui/StatusChip.svelte';
  import TextField from '../ui/TextField.svelte';
  import ContextMenu from '../ui/ContextMenu.svelte';
  import { contextMenuAnchor } from '../ui/contextMenu.js';
  import AgentSkillsPanel from '../skills/AgentSkillsPanel.svelte';
  import SkillDialogs from '../skills/SkillDialogs.svelte';
  import { createSkillActions } from '../skills/actions.svelte.js';
  import { skillAccessOf } from '../skills/skillAccess.js';
  import { agentRowMenu } from '../skills/skillMenus.js';
  import AgentSelectionGroup, {
    filterSelectionItems,
  } from './AgentSelectionGroup.svelte';
  import SelectionActions from '../ui/SelectionActions.svelte';
  import AgentUsedBy from './AgentUsedBy.svelte';
  import InfoHint from '../ui/InfoHint.svelte';
  import {
    withSubagentAllowedAgents,
    subagentAllowedAgents,
  } from '$lib/agentForm.js';
  import { toolAccessIncludes } from '$lib/toolAccess.js';
  let {
    // The saved Agent and the whole roster, for a Helper's "Used by" row;
    // `agents` below is the delegation roster.
    agent = null,
    standaloneProfile = false,
    placementAgents = [],
    onPlacementChanged = async () => {},
    agents = [],
    availableTools,
    skillCatalog = { skills: [], agents: [], projects: [] },
    availableAgentTargets,
    agentTargetCatalogError,
    formValues = $bindable(),
    // Built-in Agents never load Tools on demand, so their editor has no
    // switch for it.
    toolLoadingEditable = true,
    // What the Agent inherits for each On-demand Tools part it does not set.
    toolLoadingDefault = null,
    // Non-built-in Agents edit their Permission Rules here; the inherited
    // value applies to each part the Agent does not set. A new Agent
    // (`permissionRulesNewAgent`) is checked against the shared default.
    permissionRulesEditable = false,
    permissionRulesDefault = null,
    permissionRulesNewAgent = false,
    navigateToExtensions,
    onToast = () => {},
    // Reloads `skillCatalog` after a Skill write.
    onSkillsChanged = async () => {},
    // Opens a Skill's page in the Skills manager: (agentId, skillId).
    onOpenSkill = () => {},
  } = $props();

  const WILDCARD_ACCESS = '*';

  let showUsedBy = $derived(
    Boolean(agent && !agent.builtin && !agent.extension_owner) &&
      agentPlacement(agent).kind === 'helper' &&
      !standaloneProfile,
  );
  let caller = $derived(
    agents.find((agent) => agent.id === formValues.id) ?? formValues,
  );
  let automaticTargets = $derived(automaticAgentTargets(agents, caller));
  let automaticItems = $derived(
    automaticTargets.map((agent) => ({
      name: agent.id,
      detailTitle: agent.name || agent.id,
      allowed: true,
      locked: true,
      lockedReason: t('agents.access.alwaysAvailable'),
    })),
  );

  // Filter text shared by the groups of the Skills and Sub-Agent sections.
  let skillQuery = $state('');

  let agentQuery = $state('');

  let visibleAgentTargetItems = $derived(agentTargetAccessItems());

  // The saved Skill projection of this Agent (null before it exists); the
  // checked state of allowlist-governed Skills comes from the draft.
  let skillAgent = $derived(
    skillCatalog.agents.find((agent) => agent.id === formValues.id) ?? null,
  );

  // A Skill row's menu offers the Skills manager's Agent-row actions in
  // place: the on/off item edits the draft like the row's checkbox, Edit and
  // Delete and Turn this skill off write to the package at once,
  // and Open skill shows the Skill's page in the Skills manager.
  const profileBinding = useAgentProfileBinding();
  const skillActions = createSkillActions({
    get inventory() {
      return skillCatalog.skills;
    },
    get agents() {
      return skillCatalog.agents;
    },
    inspected: null,
    get onToast() {
      return onToast;
    },
    get loadInventory() {
      return onSkillsChanged;
    },
  });
  const skillMenuActions = {
    open: (entry) => onOpenSkill(formValues.id, entry.id),
    edit: (entry) => void skillActions.startEdit(entry),
    copyName: (name) => void skillActions.copyName(name),
    setDisabled: (entry, disabled) => skillActions.setDisabled(entry, disabled),
    remove: (entry) => skillActions.requestDelete(entry),
  };
  let skillMenu = $state(null);

  function openSkillMenu(item, event, toggle) {
    // Capture our own profile or the shared package's inventory binding now.
    // A rename can move the open editor to the former owner's id.
    let entry =
      skillCatalog.skills.find((entry) => entry.id === item.packageId) ?? null;
    const binding = agentProfileParams(profileBinding, entry?.owner_id);
    if (binding.expected_incarnation)
      entry = { ...entry, ownerBinding: binding };
    skillMenu = {
      ...contextMenuAnchor(event),
      ...agentRowMenu(
        item,
        {
          agentName: skillAgent?.name || formValues.name || formValues.id,
          entry,
          toggle,
        },
        skillMenuActions,
      ),
    };
  }

  // Packages this Agent could see that fail to load.
  let invalidSkills = $derived(
    skillCatalog.skills.filter(
      (entry) =>
        entry.status === 'invalid' &&
        (entry.origin === 'global' ||
          entry.origin === 'bundled' ||
          entry.owner_id === formValues.id ||
          (entry.project_id &&
            entry.project_id === skillAgent?.root_project_id)),
    ),
  );

  let agentTargetItems = $derived(
    visibleAgentTargetItems.map((target) => ({
      name: target.name,
      kind: target.kind,
      placement: target.placement,
      allowed: target.isAllowed,
      detailTitle:
        target.displayName && target.displayName !== target.name
          ? target.displayName
          : '',
      detail: target.unavailable
        ? t('agents.access.unavailableAgentTarget')
        : '',
      detailRows:
        target.kind === 'project'
          ? [
              {
                label: t('agents.access.project'),
                value: target.projectName || target.projectId || '',
              },
            ]
          : [],
      state: target.unavailable
        ? {
            text: t('agents.access.unavailableAgentState'),
            tone: 'warn',
          }
        : null,
    })),
  );

  let identityAgentItems = $derived(
    agentTargetItems.filter(
      (target) =>
        target.kind !== 'project' && target.placement?.kind !== 'helper',
    ),
  );

  let helperAgentItems = $derived(
    agentTargetItems.filter((target) => target.placement?.kind === 'helper'),
  );

  let projectAgentItems = $derived(
    agentTargetItems.filter((target) => target.kind === 'project'),
  );

  let agentTargetCount = $derived({
    enabled:
      automaticItems.length +
      agentTargetItems.filter((item) => item.allowed).length,
    total: automaticItems.length + agentTargetItems.length,
  });

  // All / None act on the changeable targets the filter shows.
  let shownAgentTargets = $derived(
    filterSelectionItems(agentTargetItems, agentQuery).filter(
      (item) => !item.locked,
    ),
  );

  let configuredAgentTargets = $derived(
    subagentAllowedAgents(formValues.tools),
  );

  let agentsAreWildcard = $derived(isWildcardAccess(configuredAgentTargets));

  let subagentToolEnabled = $derived(
    toolAccessIncludes(formValues.tool_access, 'subagent'),
  );

  function setAgentGroupAccess(items, isAllowed) {
    if (items.every((item) => item.allowed === isAllowed)) return;
    const groupNames = new Set(items.map((item) => item.name));
    const helpersOnly = items.every(
      (item) => item.placement?.kind === 'helper',
    );
    const selectedNames =
      agentsAreWildcard && !helpersOnly
        ? agentTargetItems
            .filter((item) => item.allowed)
            .map((item) => item.name)
        : configuredAgentTargets;
    const nextNames = selectedNames.filter((name) => !groupNames.has(name));
    if (isAllowed) nextNames.push(...groupNames);
    formValues.tools = withSubagentAllowedAgents(formValues.tools, nextNames);
  }

  function isWildcardAccess(items) {
    return Array.isArray(items) && items.includes(WILDCARD_ACCESS);
  }

  function agentTargetAccessItems() {
    const currentItems = configuredAgentTargets;
    const hasWildcard = currentItems.includes(WILDCARD_ACCESS);
    const callerPlacement = agentPlacement(caller);
    const fullCatalog = Array.isArray(availableAgentTargets)
      ? availableAgentTargets
      : [];
    const catalog = fullCatalog.filter(
      (target) =>
        target.kind !== 'identity' ||
        (target.name !== formValues.id &&
          target.placement?.kind !== 'private' &&
          !(
            callerPlacement.kind === 'private' &&
            !callerPlacement.orphaned &&
            target.name === callerPlacement.owner_id
          )),
    );
    const knownNames = new Set(fullCatalog.map((target) => target.name));
    const missingTargets = hasWildcard
      ? []
      : currentItems
          .filter((name) => name !== formValues.id && !knownNames.has(name))
          .map((name) => ({
            name,
            kind: name.includes('@') ? 'project' : 'identity',
            unavailable: true,
          }));
    return [...catalog, ...missingTargets].map((target) => ({
      ...target,
      isAllowed:
        currentItems.includes(target.name) ||
        (hasWildcard && target.placement?.kind !== 'helper'),
    }));
  }

  function agentToggleLabel(name) {
    return t('agents.access.toggleAgent', { name });
  }

  function updateAgentTargetAccessItem(itemName, isAllowed) {
    const catalog = agentTargetAccessItems();
    const target = catalog.find((item) => item.name === itemName);
    const currentItems = [...configuredAgentTargets];
    const nextItems =
      currentItems.includes(WILDCARD_ACCESS) &&
      target?.placement?.kind !== 'helper'
        ? catalog.filter((item) => item.isAllowed).map((item) => item.name)
        : currentItems;
    const next = nextItems.filter((name) => name !== itemName);
    if (isAllowed) next.push(itemName);
    formValues.tools = withSubagentAllowedAgents(formValues.tools, next);
  }
</script>

<div class="agents-view__part" id="agent-detail-panel-access">
  <section class="s-section" aria-labelledby="agent-section-access">
    <header class="s-section__head">
      <h3 class="s-section__title" id="agent-section-access">
        {t('agents.access.title')}
      </h3>
    </header>
    <div class="s-section__body">
      {#if permissionRulesEditable}
        <PermissionProfilePicker
          card
          profile={formValues.permission_profile}
          rules={formValues.permission_rules}
          inherited={permissionRulesDefault}
          agentId={permissionRulesNewAgent ? '' : formValues.id}
          idPrefix="agent-permission-rules"
          onChange={(profile, rules) => {
            formValues.permission_profile = profile;
            formValues.permission_rules = rules;
          }}
        />
      {/if}

      <section class="agents-access-list" aria-labelledby="agent-section-tools">
        {@render listHead(
          'agent-section-tools',
          t('agents.form.toolAccess'),
          t('agents.form.toolAccessHelp'),
        )}
        <ToolAccessEditor
          value={formValues.tool_access}
          tools={availableTools}
          memoryPromptMode={formValues.memory_prompt_mode}
          projectMemoryEnabled={formValues.project_memory_enabled}
          {toolLoadingEditable}
          toolLoading={formValues.tool_loading}
          {toolLoadingDefault}
          onChange={(next) => {
            formValues.tool_access = next;
          }}
          onToolLoadingChange={(next) => (formValues.tool_loading = next)}
          onOpenExtensions={navigateToExtensions}
        />
      </section>

      <section
        class="agents-access-list"
        aria-labelledby="agent-section-skills"
      >
        {@render listHead(
          'agent-section-skills',
          t('agents.form.skills'),
          t('agents.form.skillsDescription'),
        )}
        <AgentSkillsPanel
          agent={skillAgent}
          agentId={formValues.id}
          access={skillAccessOf(formValues)}
          inventory={skillCatalog.skills}
          agents={skillCatalog.agents}
          projects={skillCatalog.projects}
          query={skillQuery}
          showFilter
          onQuery={(next) => (skillQuery = next)}
          onChange={(next) => {
            formValues.allowed_skills = next.allowed;
            formValues.excluded_skills = next.excluded;
          }}
          onContextMenu={skillAgent ? openSkillMenu : null}
          columns
        />
        {#if invalidSkills.length > 0}
          <div class="s-subhead">
            <h4 class="s-subhead__title">
              {t('agents.access.invalidSkillsTitle')}
            </h4>
          </div>
          <div class="s-group agents-view__invalid-skills">
            {#each invalidSkills as item (item.id)}
              <div class="s-row s-row--compact">
                <div class="s-row-info">
                  <div class="agents-view__invalid-skill-name">
                    {item.name || t('agents.access.unknownSkillName')}
                  </div>
                  {#if Array.isArray(item.warnings) && item.warnings.length > 0}
                    <ul class="agents-view__skill-warnings">
                      {#each item.warnings as warning, index (`${item.id}-warning-${index}`)}
                        <li>{warning}</li>
                      {/each}
                    </ul>
                  {/if}
                </div>
                <div class="s-row-control">
                  <StatusChip variant="warn">
                    {t('agents.access.notLoadable')}
                  </StatusChip>
                </div>
              </div>
            {/each}
          </div>
        {/if}
      </section>

      {#if subagentToolEnabled}
        <section
          class="agents-access-list"
          aria-labelledby="agent-section-subagents"
        >
          {@render listHead(
            'agent-section-subagents',
            t('agents.form.subagentTargets'),
            agentsAreWildcard && visibleAgentTargetItems.length > 0
              ? t('agents.form.agentWildcardNote')
              : t('agents.form.agentAddressNote'),
          )}
          <div class="s-check-panel agents-view__targets">
            <div class="s-check-panel__head">
              <div class="s-check-panel__line">
                <span class="s-check-panel__meta">
                  {t('toolAccess.selectionCount', {
                    enabled: agentTargetCount.enabled,
                    total: agentTargetCount.total,
                  })}
                </span>
                {#if agentTargetItems.length > 0}
                  <SelectionActions
                    filtered={Boolean(agentQuery.trim())}
                    disabled={shownAgentTargets.length === 0}
                    onAll={() => setAgentGroupAccess(shownAgentTargets, true)}
                    onNone={() => setAgentGroupAccess(shownAgentTargets, false)}
                  />
                {/if}
                {#if agentTargetItems.length > 3}
                  <TextField
                    type="search"
                    class="s-check-panel__filter"
                    value={agentQuery}
                    placeholder={t('agents.access.filterAgentsPlaceholder')}
                    ariaLabel={t('agents.access.filterAgents')}
                    onInput={(next) => (agentQuery = next)}
                  />
                {/if}
              </div>
            </div>
            <div class="cfg-rows">
              {#if automaticItems.length}
                <AgentSelectionGroup
                  layout="chips"
                  title={t('agents.access.alwaysAvailable')}
                  titleId="agent-automatic-targets-label"
                  items={automaticItems}
                  query={agentQuery}
                />
              {/if}
              <AgentSelectionGroup
                layout="chips"
                title={t('agents.access.identityAgents')}
                titleId="agent-identity-targets-label"
                items={identityAgentItems}
                query={agentQuery}
                allLabel={t('agents.access.allIdentityAgents')}
                toggleLabel={agentToggleLabel}
                emptyLabel={t('agents.access.noIdentityAgentTargets')}
                onToggle={updateAgentTargetAccessItem}
                onSetAll={(next) =>
                  setAgentGroupAccess(identityAgentItems, next)}
              />
              {#if helperAgentItems.length > 0}
                <AgentSelectionGroup
                  layout="chips"
                  title={t('agents.access.helperAgents')}
                  titleId="agent-helper-targets-label"
                  items={helperAgentItems}
                  query={agentQuery}
                  allLabel={t('agents.access.helperAgents')}
                  toggleLabel={agentToggleLabel}
                  contentId="agent-helper-targets"
                  onToggle={updateAgentTargetAccessItem}
                  onSetAll={(next) =>
                    setAgentGroupAccess(helperAgentItems, next)}
                />
              {/if}
              {#if projectAgentItems.length > 0}
                <AgentSelectionGroup
                  layout="chips"
                  class="agents-view__project-targets"
                  title={t('agents.access.projectAgents')}
                  titleId="agent-project-targets-label"
                  items={projectAgentItems}
                  query={agentQuery}
                  allLabel={t('agents.access.allProjectAgents')}
                  toggleLabel={agentToggleLabel}
                  contentId="agent-project-targets"
                  onToggle={updateAgentTargetAccessItem}
                  onSetAll={(next) =>
                    setAgentGroupAccess(projectAgentItems, next)}
                />
              {/if}
            </div>
          </div>
          {#if agentTargetCatalogError}
            <p class="agents-view__catalog-error" role="status">
              {agentTargetCatalogError}
            </p>
          {/if}
        </section>
      {/if}

      {#if showUsedBy}
        <AgentUsedBy
          {agent}
          agents={placementAgents}
          onChanged={onPlacementChanged}
        />
      {/if}
    </div>
  </section>

  <!-- Inside the part: as direct children of the page's scroll container the
       dialog overlays would take the page's content measure and spacing. -->
  <SkillDialogs actions={skillActions} />
  <ContextMenu menu={skillMenu} onClose={() => (skillMenu = null)} />
</div>

<!-- A list's title with its "?"; its controls sit inside its panel. -->
{#snippet listHead(id, title, help)}
  <div class="cfg-toolbar">
    <h4 class="cfg-toolbar__title" {id}>
      {title}
      {#if help}<InfoHint text={help} />{/if}
    </h4>
  </div>
{/snippet}
