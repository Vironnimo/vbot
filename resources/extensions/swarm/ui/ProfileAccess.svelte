<script>
  // The Tool access and Skills sections of the Swarm editor: what every
  // participant may use. It edits the editor's bound draft.
  // `allowed_skills` is `['*']` while new Skills are added automatically and
  // names the allowed Skills otherwise. A change keeps saved names of the
  // chosen Project's own Skills, which the list does not show, but drops names
  // of Skills that no longer exist: the list cannot show them either.
  // Each Swarm stores its own `tool_access` and `allowed_skills` (seeded from
  // `catalog.agent_defaults` when creating a new Swarm).
  import { SvelteSet } from 'svelte/reactivity';
  import InfoHint from '@vbot/extension-sdk/ui/InfoHint.svelte';
  import PermissionProfileSelect from '@vbot/extension-sdk/ui/PermissionProfileSelect.svelte';
  import { t } from '@vbot/extension-sdk/lib/i18n.js';
  import SkillSelectionPanel from '@vbot/extension-sdk/ui/SkillSelectionPanel.svelte';
  import ToolAccessEditor from '@vbot/extension-sdk/ui/ToolAccessEditor.svelte';
  import { changeToolAccessMode } from '@vbot/extension-sdk/lib/toolAccess.js';

  let { draft = $bindable(), catalog = {} } = $props();

  let skillQuery = $state('');

  const toolAccess = $derived(
    draft.tool_access ?? { mode: 'selected', allowed: [] },
  );
  const allowedSkills = $derived(draft.allowed_skills ?? ['*']);

  const tools = $derived(
    (catalog.tools ?? []).filter(
      (tool) => !(tool.constraints ?? []).includes('identity_agent'),
    ),
  );
  const skillNames = $derived(
    (catalog.skills ?? []).map((skill) => skill.name),
  );
  const projectSkillNames = $derived(
    (catalog.projects ?? []).find(
      (project) => project.id === draft.working_directory?.project_id,
    )?.allowed_skills ?? [],
  );
  const everySkill = $derived(allowedSkills.includes('*'));
  const skillItems = $derived(
    (catalog.skills ?? []).map((skill) => ({
      key: skill.name,
      name: skill.name,
      allowed: everySkill || allowedSkills.includes(skill.name),
      detail: skill.description || '',
    })),
  );
  const skillGroups = $derived(
    skillItems.length
      ? [
          {
            id: 'installed',
            title: t('swarm.profile.skillGroup'),
            allLabel: t('skills.panel.allInGroup', {
              group: t('swarm.profile.skillGroup'),
            }),
            items: skillItems,
          },
        ]
      : [],
  );

  function setToolAccess(next) {
    // Swarms pin the current selection. Materialize All/None through the
    // shared policy owner instead of relabeling an incompatible policy shape.
    draft.tool_access = changeToolAccessMode(next, 'selected', tools);
    if (next.mode === 'none' || next.mode === 'all') {
      const denied = new SvelteSet(draft.tool_access.denied ?? []);
      for (const tool of tools.filter((item) => item.family === 'swarm')) {
        if (next.mode === 'none') denied.add(tool.name);
        else denied.delete(tool.name);
      }
      if (denied.size) draft.tool_access.denied = [...denied];
      else delete draft.tool_access.denied;
    }
  }

  // Changing single Skills ends automatic adding: the list then names every
  // Skill that stays allowed.
  function setSkills(names, allowed) {
    if (everySkill && allowed) return;
    const known = new Set([...skillNames, ...projectSkillNames]);
    const next = new SvelteSet(
      everySkill ? skillNames : allowedSkills.filter((name) => known.has(name)),
    );
    for (const name of names) {
      if (allowed) next.add(name);
      else next.delete(name);
    }
    draft.allowed_skills = [...next];
  }

  function setAutoAdd(on) {
    draft.allowed_skills = on ? ['*'] : [...skillNames];
  }
</script>

<section class="s-section" aria-labelledby="swarm-permissions-heading">
  <header class="s-section__head">
    <h3 class="s-section__title" id="swarm-permissions-heading">
      {t('permissions.profile.groupLimit')}
    </h3>
  </header>
  <p class="s-section__desc">{t('permissions.profile.groupLimitHelp')}</p>
  <div class="s-section__body">
    <div class="s-group">
      <div class="s-row">
        <div class="s-row-info">
          <label class="s-row-label" for="swarm-permission-limit"
            >{t('permissions.profile.label')}</label
          >
        </div>
        <div class="s-row-control">
          <PermissionProfileSelect
            id="swarm-permission-limit"
            label={t('permissions.profile.groupLimit')}
            emptyLabel={t('permissions.profile.noGroupLimit')}
            names={catalog.permission_profiles}
            value={draft.permission_ceiling_profile}
            onChange={(value) => {
              if (value) draft.permission_ceiling_profile = value;
              else delete draft.permission_ceiling_profile;
            }}
          />
        </div>
      </div>
    </div>
  </div>
</section>

<section class="s-section" aria-labelledby="swarm-section-tools">
  <header class="s-section__head">
    <h3 class="s-section__title" id="swarm-section-tools">
      {t('swarm.profile.tools')}
    </h3>
    <InfoHint text={t('swarm.profile.toolSelectionHelp')} />
  </header>
  <div class="s-section__body">
    <ToolAccessEditor
      value={toolAccess}
      memoryPromptMode="off"
      {tools}
      onChange={setToolAccess}
    />
  </div>
</section>

<section class="s-section" aria-labelledby="swarm-section-skills">
  <header class="s-section__head">
    <h3 class="s-section__title" id="swarm-section-skills">
      {t('swarm.profile.skillsHeading')}
    </h3>
    <InfoHint text={t('swarm.profile.skillsHelp')} />
  </header>
  <div class="s-section__body">
    <SkillSelectionPanel
      groups={skillGroups}
      active={skillItems.filter((item) => item.allowed).length}
      total={skillItems.length}
      query={skillQuery}
      showFilter
      onQuery={(next) => (skillQuery = next)}
      autoAdd={{ checked: everySkill, onChange: setAutoAdd }}
      onToggle={(_group, name, allowed) => setSkills([name], allowed)}
      onSetAll={(_group, allowed) => setSkills(skillNames, allowed)}
      emptyTitle={t('swarm.profile.noSkills')}
    />
  </div>
</section>
