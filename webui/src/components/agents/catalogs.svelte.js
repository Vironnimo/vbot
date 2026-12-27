import { onDestroy, onMount, untrack } from 'svelte';
import {
  listConnections,
  listModels,
  listProjects,
  listTools,
  skillInventory,
} from '$lib/api.js';
import { createAgentTargetCatalogLoader } from '$lib/agentTargetOptions.js';
import { createModelCatalogLoader } from '$lib/modelSelection.js';
import { t } from '$lib/i18n.js';
import { skillCatalogFromInventory } from '../skills/skillsView.js';

export function createAgentCatalogs(remembered, readTokens) {
  let destroyed = false;
  const initialCatalog = remembered && {
    models: remembered.availableModels,
    connections: remembered.availableConnections,
  };
  let availableModels = $state.raw(initialCatalog?.models ?? []);
  let availableConnections = $state.raw(initialCatalog?.connections ?? []);
  const modelCatalogLoader = createModelCatalogLoader({
    listModels,
    listConnections,
    initialCatalog,
    applyCatalogs(catalogs) {
      availableModels = catalogs.models;
      availableConnections = catalogs.connections;
    },
  });
  // Keep the last choices on a return visit. Only a fresh catalog read
  // can confirm the Provider's retention policy.
  let rememberedModels = $derived(
    availableModels.map((model) =>
      model.zdr === true ? { ...model, zdr: undefined } : model,
    ),
  );
  let availableTools = $state(remembered?.availableTools ?? []);
  // skill.inventory: packages plus each Agent's and Project's Skill access.
  let skillCatalog = $state(
    remembered?.skillCatalog ?? { skills: [], agents: [], projects: [] },
  );
  const requests = { skills: 0, tools: 0, models: 0 };
  const errors = $state({});
  let lastSkillTokens = null;
  let availableProjects = $state(remembered?.availableProjects ?? []);
  let projectTargetProjects = $state(remembered?.projectTargetProjects ?? []);
  let projectCatalogError = $state('');
  let agentTargetCatalogError = $state('');
  // A live model reload fetches in the background but holds the visible option
  // swap while a model picker in the editor is open, so an open selection is
  // never disturbed (the chosen value lives in the editor's form state).
  let lastModelsRefreshToken = null;
  let lastProjectsRefreshToken = null;
  const targetCatalog = createAgentTargetCatalogLoader({
    listProjects,
  });

  onMount(() => {
    void loadCatalog('models');
    void loadCatalog('tools');
    void loadCatalog('skills');
    void loadProjectCatalog();
  });

  onDestroy(() => {
    targetCatalog.dispose();
    destroyed = true;

    modelCatalogLoader.invalidate();
  });

  // Skill access depends on Skills, Agents (allowlists, rooting) and Projects
  // (their Skill lists), so any of their resource events refreshes it. The
  // editor draft is never replaced by a refresh.
  $effect(() => {
    const { skills, agents, projects, models } = readTokens();
    const tokens = [skills, agents, projects];
    const changed =
      lastSkillTokens &&
      tokens.some((token, index) => token !== lastSkillTokens[index]);
    lastSkillTokens = tokens;
    untrack(() => {
      if (changed) void loadCatalog('skills');
      if (
        lastProjectsRefreshToken !== null &&
        projects !== lastProjectsRefreshToken
      )
        void loadProjectCatalog();
      if (
        lastModelsRefreshToken !== null &&
        models !== lastModelsRefreshToken
      ) {
        modelCatalogLoader.invalidate();
        void loadCatalog('models');
      }
    });
    lastProjectsRefreshToken = projects;
    lastModelsRefreshToken = models;
  });

  async function loadProjectCatalog() {
    const catalog = await targetCatalog.load();
    if (!catalog) return;
    availableProjects = catalog.projects.map((project) => ({
      value: project.project_id,
      label: project.display_name || project.project_id,
    }));
    projectTargetProjects = catalog.projectTeams;
    projectCatalogError = catalog.projectError
      ? catalog.projectError.message || t('agents.form.projectLoadError')
      : '';
    agentTargetCatalogError =
      projectCatalogError ||
      (catalog.failedProjects.length
        ? t('agents.access.projectTargetsLoadError')
        : '');
  }

  async function loadCatalog(name) {
    const request = ++requests[name];
    const current = () => !destroyed && request === requests[name];
    try {
      if (name === 'models') {
        await modelCatalogLoader.load();
      } else if (name === 'tools') {
        const result = await listTools();
        if (!current()) return;
        availableTools = Array.isArray(result?.tools) ? result.tools : [];
      } else {
        const result = await skillInventory();
        if (!current()) return;
        skillCatalog = skillCatalogFromInventory(result);
      }
      if (current()) delete errors[name];
    } catch (error) {
      if (current()) errors[name] = error?.message || t('errors.generic');
    }
  }

  return {
    get models() {
      return availableModels;
    },
    get connections() {
      return availableConnections;
    },
    get tools() {
      return availableTools;
    },
    get skills() {
      return skillCatalog;
    },
    get projects() {
      return availableProjects;
    },
    get projectTeams() {
      return projectTargetProjects;
    },
    get projectError() {
      return projectCatalogError;
    },
    get targetError() {
      return agentTargetCatalogError;
    },
    snapshot() {
      return {
        availableModels: rememberedModels,
        availableConnections,
        availableTools,
        skillCatalog,
        availableProjects,
        projectTargetProjects,
      };
    },
    trackPickerOpen: modelCatalogLoader.trackPickerOpen,
    errors,
    loadCatalog,
    loadSkills: () => loadCatalog('skills'),
  };
}
