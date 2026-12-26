import { onMount, onDestroy } from 'svelte';
import { skillInventory, skillUsage } from '$lib/api.js';
import { t } from '$lib/i18n.js';
import { useViewMemory } from '$lib/viewMemory.svelte.js';
import { skillCatalogFromInventory } from './skillsView.js';
import { withSkillUsage } from './skillRecords.js';

export function createSkillInventory(readTokens, onLoaded) {
  // The last inventory this view showed, so a revisit starts from it and
  // refreshes silently (lib/viewMemory.svelte.js).
  const memory = useViewMemory('skills');
  const remembered = memory.read();
  let inventory = $state(remembered?.inventory ?? []);
  let archived = $state(remembered?.archived ?? []);
  let unavailableArchives = $state(remembered?.unavailableArchives ?? []);
  let agents = $state(remembered?.agents ?? []);
  let projects = $state(remembered?.projects ?? []);
  let staleShared = $state(remembered?.staleShared ?? []);
  let policyDiagnostics = $state(remembered?.policyDiagnostics ?? []);
  let loading = $state(true);
  let loaded = $state(Boolean(remembered));
  let fresh = $state(false);
  let loadError = $state('');
  let usage = $state(remembered?.usage ?? null);
  let usageError = $state(false);

  let overviewVersion = $state(0);
  let inventoryVersion = 0;
  let usageVersion = 0;
  let usageInventoryVersion = 0;
  let disposed = false;

  let inventoryWithUsage = $derived(
    usage === null ? inventory : withSkillUsage(inventory, usage),
  );
  onMount(() => {
    void loadInventory();
  });

  onDestroy(() => {
    disposed = true;
    inventoryVersion++;
  });

  // Skills, Agent and Project resource events (our own writes included) bump
  // these tokens; refresh server truth without tearing down open drafts.
  let lastTokens = null;
  $effect(() => {
    const tokens = readTokens();
    const changed =
      lastTokens && tokens.some((token, index) => token !== lastTokens[index]);
    lastTokens = tokens;
    if (changed) void loadInventory();
  });

  async function loadInventory(alreadyInspectedId = null) {
    const version = ++inventoryVersion;
    loading = true;
    loadError = '';
    // Both Overview and the package page use the same per-package counts.
    // Never block navigation or changes on Statistics.
    void loadUsage(version);
    try {
      const result = await skillInventory();
      if (disposed || version !== inventoryVersion) return;
      const catalog = skillCatalogFromInventory(result);
      agents = catalog.agents;
      inventory = catalog.skills;
      projects = catalog.projects;
      archived = Array.isArray(result?.archived) ? result.archived : [];
      unavailableArchives = result?.unavailable_archives ?? [];
      staleShared = result?.stale_shared ?? [];
      policyDiagnostics = result?.policy_diagnostics ?? [];
      loaded = true;
      fresh = true;
      overviewVersion = version;
      if (usageInventoryVersion !== version) usage = null;
      remember();
      onLoaded(alreadyInspectedId);
    } catch (error) {
      if (!disposed && version === inventoryVersion)
        loadError = `${t('skills.loadError')} ${error.message}`;
    } finally {
      if (!disposed && version === inventoryVersion) loading = false;
    }
  }

  async function loadUsage(version = inventoryVersion) {
    const request = ++usageVersion;
    usageError = false;
    try {
      const result = await skillUsage({ includeOverview: true });
      if (disposed || version !== inventoryVersion || request !== usageVersion)
        return;
      if (!Array.isArray(result?.usage))
        throw new Error('Invalid Skill usage response');
      usage = result.usage;
      usageInventoryVersion = version;
      if (loaded) remember();
    } catch {
      if (
        !disposed &&
        version === inventoryVersion &&
        request === usageVersion
      ) {
        usage = null;
        usageError = true;
      }
    }
  }

  function remember() {
    memory.write({
      inventory,
      archived,
      unavailableArchives,
      agents,
      projects,
      staleShared,
      policyDiagnostics,
      usage,
    });
  }

  return {
    get inventory() {
      return inventory;
    },
    get inventoryWithUsage() {
      return inventoryWithUsage;
    },
    get archived() {
      return archived;
    },
    get unavailableArchives() {
      return unavailableArchives;
    },
    get agents() {
      return agents;
    },
    get projects() {
      return projects;
    },
    get staleShared() {
      return staleShared;
    },
    get policyDiagnostics() {
      return policyDiagnostics;
    },
    get loading() {
      return loading;
    },
    get loaded() {
      return loaded;
    },
    get fresh() {
      return fresh;
    },
    get loadError() {
      return loadError;
    },
    get usageError() {
      return usageError;
    },
    get usagePending() {
      return usage === null && !usageError;
    },
    get overviewVersion() {
      return overviewVersion;
    },
    loadInventory,
    loadUsage,
  };
}
