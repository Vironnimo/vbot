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
  import Button from '../ui/Button.svelte';
  import StatusChip from '../ui/StatusChip.svelte';
  import InfoHint from '../ui/InfoHint.svelte';
  import TextField from '../ui/TextField.svelte';
  import ContextMenu from '../ui/ContextMenu.svelte';
  import { contextMenuAnchor } from '../ui/contextMenu.js';
  import AgentSkillsPanel from '../skills/AgentSkillsPanel.svelte';
  import SkillDialogs from '../skills/SkillDialogs.svelte';
  import { createSkillActions } from '../skills/actions.svelte.js';
  import { agentSkillView, skillAccessOf } from '../skills/skillAccess.js';
  import { agentRowMenu } from '../skills/skillMenus.js';
  import AgentSelectionGroup from './AgentSelectionGroup.svelte';
  import {
    withSubagentAllowedAgents,
    subagentAllowedAgents,
  } from '$lib/agentForm.js';
  import { toolAccessIncludes } from '$lib/toolAccess.js';
  let {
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
    // The shared defaults (`defaults.agent`) of Tool access and Skills. While
    // they are set, the Agent can follow them (`*_inherited` in the form);
    // built-in Agents keep their own values and get none.
    toolAccessDefault = null,
    allowedSkillsDefault = null,
    navigateToExtensions,
    onToast = () => {},
    // Reloads `skillCatalog` after a Skill write.
    onSkillsChanged = async () => {},
    // Opens a Skill's page in the Skills manager: (agentId, skillId).
    onOpenSkill = () => {},
  } = $props();

  const WILDCARD_ACCESS = '*';
  const uid = $props.id();

  // Tools, Skills and Sub-Agent targets stay closed under a head that counts
  // the selection; their editors stay mounted, so search and validation
  // still reach them.
  let openParts = $state({ tools: false, skills: false, agents: false });
  let toolCount = $state({ enabled: 0, total: 0 });

  let projectAgentsOpen = $state(false);
  let helperAgentsOpen = $state(false);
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
  // Delete (the Agent's own Skills) and Turn this skill off write at once,
  // and Open skill shows the Skill's page in the Skills manager.
  const profileBinding = useAgentProfileBinding();
  const skillActions = createSkillActions({
    ownerBinding: (agentId) => agentProfileParams(profileBinding, agentId),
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
    skillMenu = {
      ...contextMenuAnchor(event),
      ...agentRowMenu(
        item,
        {
          agentName: skillAgent?.name || formValues.name || formValues.id,
          entry:
            skillCatalog.skills.find((entry) => entry.id === item.packageId) ??
            null,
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

  let skillCount = $derived(
    agentSkillView(skillAgent, skillAccessOf(formValues), {
      inventory: skillCatalog.skills,
      projects: skillCatalog.projects,
      agents: skillCatalog.agents,
      agentId: formValues.id,
    }),
  );

  let agentTargetCount = $derived({
    enabled:
      automaticItems.length +
      agentTargetItems.filter((item) => item.allowed).length,
    total: automaticItems.length + agentTargetItems.length,
  });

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

      {#snippet partHead(key, titleId, title, help, meta)}
        <div class="agents-access-part__head">
          <h4 class="agents-access-part__title" id={titleId}>
            <button
              type="button"
              class="agents-access-part__toggle"
              aria-expanded={openParts[key]}
              aria-controls={`${uid}-${key}`}
              onclick={() => (openParts[key] = !openParts[key])}
            >
              <span
                class="disclosure-chevron"
                class:disclosure-chevron--open={openParts[key]}
                aria-hidden="true"
              ></span>
              {title}
            </button>
          </h4>
          <InfoHint text={help} />
          <span class="agents-access-part__meta">{meta}</span>
        </div>
      {/snippet}

      <div class="agents-access-part">
        {@render partHead(
          'tools',
          'agent-section-tools',
          t('agents.form.toolAccess'),
          t('agents.form.toolAccessHelp'),
          t('toolAccess.selectionCount', toolCount),
        )}
        <div
          class="agents-access-part__body"
          id={`${uid}-tools`}
          hidden={!openParts.tools}
        >
          {#if toolAccessDefault}
            {@render sharedDefaultNote(formValues.tool_access_inherited, () => {
              formValues.tool_access = structuredClone(toolAccessDefault);
              formValues.tool_access_inherited = true;
            })}
          {/if}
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
              formValues.tool_access_inherited = false;
            }}
            onToolLoadingChange={(next) => (formValues.tool_loading = next)}
            onCountChange={(next) => (toolCount = next)}
            onOpenExtensions={navigateToExtensions}
          />
        </div>
      </div>

      <div class="agents-access-part">
        {@render partHead(
          'skills',
          'agent-section-skills',
          t('agents.form.skills'),
          t('agents.form.skillsDescription'),
          t('skills.panel.count', {
            active: skillCount.active,
            total: skillCount.total,
          }),
        )}
        <div
          class="agents-access-part__body"
          id={`${uid}-skills`}
          hidden={!openParts.skills}
        >
          {#if allowedSkillsDefault}
            {@render sharedDefaultNote(
              formValues.allowed_skills_inherited,
              () => {
                formValues.allowed_skills = [...allowedSkillsDefault];
                formValues.allowed_skills_inherited = true;
              },
            )}
          {/if}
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
              if (
                JSON.stringify(next.allowed) !==
                JSON.stringify(formValues.allowed_skills)
              )
                formValues.allowed_skills_inherited = false;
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
        </div>
      </div>

      {#if subagentToolEnabled}
        <div class="agents-access-part">
          {@render partHead(
            'agents',
            'agent-section-subagents',
            t('agents.form.subagentTargets'),
            agentsAreWildcard && visibleAgentTargetItems.length > 0
              ? t('agents.form.agentWildcardNote')
              : t('agents.form.agentAddressNote'),
            t('toolAccess.selectionCount', agentTargetCount),
          )}
          <div
            class="agents-access-part__body"
            id={`${uid}-agents`}
            hidden={!openParts.agents}
          >
            {#if agentTargetItems.length > 1}
              {@render filterToolbar(
                agentQuery,
                (next) => (agentQuery = next),
                t('agents.access.filterAgents'),
                t('agents.access.filterAgentsPlaceholder'),
              )}
            {/if}
            {#if automaticItems.length}
              <AgentSelectionGroup
                title={t('agents.access.alwaysAvailable')}
                titleId="agent-automatic-targets-label"
                items={automaticItems}
                query={agentQuery}
                groupToggle={false}
              />
            {/if}
            <AgentSelectionGroup
              title={t('agents.access.identityAgents')}
              titleId="agent-identity-targets-label"
              items={identityAgentItems}
              query={agentQuery}
              allLabel={t('agents.access.allIdentityAgents')}
              toggleLabel={agentToggleLabel}
              emptyLabel={t('agents.access.noIdentityAgentTargets')}
              onToggle={updateAgentTargetAccessItem}
              onSetAll={(next) => setAgentGroupAccess(identityAgentItems, next)}
            />
            {#if helperAgentItems.length > 0}
              <AgentSelectionGroup
                title={t('agents.access.helperAgents')}
                titleId="agent-helper-targets-label"
                items={helperAgentItems}
                query={agentQuery}
                allLabel={t('agents.access.helperAgents')}
                toggleLabel={agentToggleLabel}
                collapsible
                open={helperAgentsOpen}
                toggleId="agent-helper-targets-toggle"
                contentId="agent-helper-targets"
                onOpenChange={(next) => (helperAgentsOpen = next)}
                onToggle={updateAgentTargetAccessItem}
                onSetAll={(next) => setAgentGroupAccess(helperAgentItems, next)}
              />
            {/if}
            {#if projectAgentItems.length > 0}
              <AgentSelectionGroup
                class="agents-view__project-targets"
                title={t('agents.access.projectAgents')}
                titleId="agent-project-targets-label"
                items={projectAgentItems}
                query={agentQuery}
                allLabel={t('agents.access.allProjectAgents')}
                toggleLabel={agentToggleLabel}
                collapsible
                open={projectAgentsOpen}
                toggleId="agent-project-targets-toggle"
                contentId="agent-project-targets"
                onOpenChange={(next) => (projectAgentsOpen = next)}
                onToggle={updateAgentTargetAccessItem}
                onSetAll={(next) =>
                  setAgentGroupAccess(projectAgentItems, next)}
              />
            {/if}
            {#if agentTargetCatalogError}
              <p class="agents-view__catalog-error" role="status">
                {agentTargetCatalogError}
              </p>
            {/if}
          </div>
        </div>
      {/if}
    </div>
  </section>

  <!-- Inside the part: as direct children of the page's scroll container the
       dialog overlays would take the page's content measure and spacing. -->
  <SkillDialogs actions={skillActions} />
  <ContextMenu menu={skillMenu} onClose={() => (skillMenu = null)} />
</div>

<!-- Whether the Agent follows the shared default; changing the selection below
     gives it its own value. -->
{#snippet sharedDefaultNote(inherited, useDefault)}
  <div class="agents-view__shared-default">
    {#if inherited}
      <StatusChip variant="info">{t('agents.form.sharedDefault')}</StatusChip>
      <span class="agents-view__shared-default-text"
        >{t('agents.form.sharedDefaultFollowed')}</span
      >
    {:else}
      <StatusChip>{t('agents.form.ownSetting')}</StatusChip>
      <Button variant="tertiary" onClick={useDefault}
        >{t('agents.form.useSharedDefault')}</Button
      >
    {/if}
  </div>
{/snippet}

{#snippet filterToolbar(value, onInput, label, placeholder)}
  <div class="s-group-toolbar agents-view__filter-toolbar">
    <TextField
      type="search"
      class="agents-view__filter"
      {value}
      {placeholder}
      ariaLabel={label}
      {onInput}
    />
  </div>
{/snippet}
