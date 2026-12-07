<script>
  import { onMount } from 'svelte';
  import { SvelteSet } from 'svelte/reactivity';
  import { applyAgentAccessDefaults, listAgents } from '$lib/api.js';
  import { t } from '$lib/i18n.js';
  import { planAgentAccessDefaultsApply } from '$lib/settingsView.js';
  import Banner from '../ui/Banner.svelte';
  import Button from '../ui/Button.svelte';
  import Checkbox from '../ui/Checkbox.svelte';
  import Modal from '../ui/Modal.svelte';

  const noop = () => {};
  const MAX_NAMED_DIFF_TOOLS = 4;

  let {
    target = {
      tool_access: { mode: 'selected', allowed: [] },
      allowed_skills: ['*'],
    },
    onApplied = noop,
    onClose = noop,
  } = $props();

  let loading = $state(true);
  let loadError = $state('');
  let applyError = $state('');
  let applying = $state(false);
  let plan = $state({ changes: [], unchangedCount: 0 });
  let selected = new SvelteSet();

  let selectedIds = $derived(
    plan.changes.filter((item) => selected.has(item.id)).map((item) => item.id),
  );
  let allSelected = $derived(
    plan.changes.length > 0 && selectedIds.length === plan.changes.length,
  );
  let someSelected = $derived(
    selectedIds.length > 0 && selectedIds.length < plan.changes.length,
  );

  onMount(() => {
    void loadPreview();
  });

  async function loadPreview() {
    loading = true;
    loadError = '';
    try {
      const response = await listAgents();
      const nextPlan = planAgentAccessDefaultsApply(
        response?.agents ?? [],
        target,
      );
      plan = nextPlan;
      selected.clear();
      for (const item of nextPlan.changes) {
        selected.add(item.id);
      }
    } catch (error) {
      loadError = error?.message || t('agents.shared.applyLoadError');
    } finally {
      loading = false;
    }
  }

  function toggleAgent(agentId, checked) {
    if (checked) selected.add(agentId);
    else selected.delete(agentId);
  }

  function toggleAll(checked) {
    selected.clear();
    if (checked) {
      for (const item of plan.changes) selected.add(item.id);
    }
  }

  function formatToolMode(spec) {
    if (spec.mode === 'all') return t('agents.shared.applyToolsModeAll');
    if (spec.mode === 'none') return t('agents.shared.applyToolsModeNone');
    return t('agents.shared.applyToolsModeSelected', { count: spec.count });
  }

  function formatToolDiff(diff) {
    if (!diff) return '';
    const parts = [];
    if (diff.mode) {
      parts.push(
        t('agents.shared.applyToolsReplace', {
          from: formatToolMode(diff.mode.from),
          to: formatToolMode(diff.mode.to),
        }),
      );
    }
    const { allowed, denied, granted } = diff;
    if (allowed?.added.length) {
      parts.push(
        allowed.added.length <= MAX_NAMED_DIFF_TOOLS
          ? allowed.added.map((name) => `+${name}`).join(', ')
          : t('agents.shared.applyToolsAddedCount', {
              count: allowed.added.length,
            }),
      );
    }
    if (allowed?.removed.length) {
      parts.push(
        allowed.removed.length <= MAX_NAMED_DIFF_TOOLS
          ? allowed.removed.map((name) => `−${name}`).join(', ')
          : t('agents.shared.applyToolsRemovedCount', {
              count: allowed.removed.length,
            }),
      );
    }
    if (denied.added.length) {
      parts.push(
        t('agents.shared.applyToolDenialsAdded', {
          tools: denied.added.join(', '),
        }),
      );
    }
    if (denied.removed.length) {
      parts.push(
        t('agents.shared.applyToolDenialsRemoved', {
          tools: denied.removed.join(', '),
        }),
      );
    }
    if (granted.added.length) {
      parts.push(
        t('agents.shared.applyToolGrantsAdded', {
          tools: granted.added.join(', '),
        }),
      );
    }
    if (granted.removed.length) {
      parts.push(
        t('agents.shared.applyToolGrantsRemoved', {
          tools: granted.removed.join(', '),
        }),
      );
    }
    return t('agents.shared.applyToolsDelta', { changes: parts.join(' · ') });
  }

  function formatSkillScope(spec) {
    if (spec.kind === 'all') return t('agents.shared.skillsAll');
    if (spec.kind === 'none') return t('agents.shared.skillsNone');
    return t('agents.shared.skillsSelected', { count: spec.count });
  }

  function formatSkillDiff(diff) {
    if (!diff) return '';
    return t('agents.shared.applySkillsReplace', {
      from: formatSkillScope(diff.from),
      to: formatSkillScope(diff.to),
    });
  }

  function summarizeChanges(item) {
    return [
      item.toolsChanged ? formatToolDiff(item.toolDiff) : '',
      item.skillsChanged ? formatSkillDiff(item.skillDiff) : '',
    ]
      .filter(Boolean)
      .join(' · ');
  }

  async function confirmApply() {
    if (applying || selectedIds.length === 0) return;
    applying = true;
    applyError = '';
    try {
      const result = await applyAgentAccessDefaults({
        agentIds: selectedIds,
        toolAccess: target.tool_access,
        allowedSkills: target.allowed_skills,
      });
      await onApplied(result);
      onClose();
    } catch (error) {
      applyError = error?.message || t('agents.shared.applyError');
    } finally {
      applying = false;
    }
  }
</script>

<Modal
  title={t('agents.shared.applyDialogTitle')}
  labelledById="apply-agent-access-title"
  size="md"
  closeDisabled={applying}
  {onClose}
>
  {#snippet body()}
    <div class="modal-body apply-agent-access">
      <p class="apply-agent-access__lead">
        {t('agents.shared.applyDialogDescription')}
      </p>

      {#if loading}
        <p class="apply-agent-access__status" role="status">
          {t('agents.shared.applyLoading')}
        </p>
      {:else if loadError}
        <Banner variant="error" role="alert">{loadError}</Banner>
      {:else if plan.changes.length === 0}
        <p class="apply-agent-access__status">
          {t('agents.shared.applyNoneChanged')}
        </p>
      {:else}
        {#if plan.changes.length > 1}
          <div class="apply-agent-access__select-all">
            <Checkbox
              checked={allSelected}
              indeterminate={someSelected}
              disabled={applying}
              onChange={toggleAll}
            >
              {t('agents.shared.applySelectAll', {
                selected: selectedIds.length,
                total: plan.changes.length,
              })}
            </Checkbox>
          </div>
        {/if}

        <ul class="apply-agent-access__list">
          {#each plan.changes as item (item.id)}
            <li class="apply-agent-access__item">
              <Checkbox
                checked={selected.has(item.id)}
                disabled={applying}
                onChange={(checked) => toggleAgent(item.id, checked)}
              >
                <span class="apply-agent-access__agent">
                  <span class="apply-agent-access__name">
                    {item.name}
                    {#if item.name !== item.id}
                      <span class="apply-agent-access__id">({item.id})</span>
                    {/if}
                  </span>
                  <span class="apply-agent-access__diff">
                    {summarizeChanges(item)}
                  </span>
                </span>
              </Checkbox>
            </li>
          {/each}
        </ul>

        {#if plan.unchangedCount > 0}
          <p class="apply-agent-access__unchanged">
            {plan.unchangedCount === 1
              ? t('agents.shared.applyUnchangedOne')
              : t('agents.shared.applyUnchangedMany', {
                  count: plan.unchangedCount,
                })}
          </p>
        {/if}
      {/if}

      {#if applyError}
        <Banner variant="error" role="alert">{applyError}</Banner>
      {/if}
    </div>
  {/snippet}

  {#snippet footer()}
    <div class="modal-footer">
      <Button variant="secondary" disabled={applying} onClick={onClose}>
        {t('common.cancel')}
      </Button>
      <Button
        variant="primary"
        disabled={loading || applying || selectedIds.length === 0}
        onClick={confirmApply}
      >
        {#if applying}
          {t('agents.shared.applyApplying')}
        {:else if selectedIds.length === 1}
          {t('agents.shared.applyConfirmOne')}
        {:else}
          {t('agents.shared.applyConfirmMany', { count: selectedIds.length })}
        {/if}
      </Button>
    </div>
  {/snippet}
</Modal>

<style>
  .apply-agent-access {
    display: grid;
    gap: var(--space-md);
  }

  .apply-agent-access__lead,
  .apply-agent-access__status,
  .apply-agent-access__unchanged {
    margin: 0;
    color: var(--text-lo);
    font-size: var(--fs-body-sm);
  }

  .apply-agent-access__select-all {
    padding-bottom: var(--space-xs);
    border-bottom: 1px solid var(--border-subtle);
  }

  .apply-agent-access__list {
    list-style: none;
    margin: 0;
    padding: 0;
    display: grid;
    gap: var(--space-sm);
    max-height: 45vh;
    overflow-y: auto;
  }

  .apply-agent-access__item {
    display: flex;
  }

  .apply-agent-access__agent {
    display: grid;
    gap: 2px;
    text-align: left;
  }

  .apply-agent-access__name {
    color: var(--text-hi);
    font-weight: var(--fw-medium);
  }

  .apply-agent-access__id {
    color: var(--text-lo);
    font-weight: var(--fw-regular);
    margin-left: var(--space-xs);
  }

  .apply-agent-access__diff {
    color: var(--text-lo);
    font-size: var(--fs-body-sm);
  }
</style>
