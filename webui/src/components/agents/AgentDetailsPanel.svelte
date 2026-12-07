<script>
  import { t, activeLocaleTag } from '$lib/i18n.js';
  import TextField from '../ui/TextField.svelte';
  import PathField from '../ui/PathField.svelte';
  import {
    AGENT_FORM_MODE_EDIT,
    AGENT_FORM_MODE_CREATE,
  } from '$lib/agentForm.js';
  import Button from '../ui/Button.svelte';
  import DisclosureRow from '../ui/DisclosureRow.svelte';
  import AgentPlacementPanel from './AgentPlacementPanel.svelte';
  import { formatDateTimeInApplicationZone } from '$lib/dateTimePrefs.svelte.js';
  let {
    agent,
    agents = [],
    onPlacementChanged = async () => {},
    formValues = $bindable(),
    formMode,
    formErrors,
    isSaving,
    isDeleting,
    deleteSelectedAgent,
    openRenameDialog,
    resetWorkspaceToDefault,
    fieldError,
    workspaceIsCustom,
    canDeleteSelectedAgent,
    showLifecycleActions = true,
  } = $props();

  // Placement belongs to the Agent itself: built-in and Extension Agents and
  // a Team member's profile have none.
  let placementEditable = $derived(
    Boolean(
      agent &&
      formMode === AGENT_FORM_MODE_EDIT &&
      !agent.builtin &&
      !agent.extension_owner,
    ),
  );
  let lifecycle = $derived(
    showLifecycleActions && formMode === AGENT_FORM_MODE_EDIT,
  );
  let summary = $derived(
    placementEditable
      ? lifecycle
        ? t('agents.storageDetailsSummaryPlacement')
        : t('agents.storageDetailsSummaryPlacementNoDelete')
      : lifecycle
        ? t('agents.storageDetailsSummary')
        : t('agents.storageDetailsSummaryNoDelete'),
  );

  let expanded = $state(false);
  $effect(() => {
    if (formErrors.id || formErrors.workspace) expanded = true;
  });

  const EMPTY_VALUE = '—';

  function displayValue(value) {
    return value || EMPTY_VALUE;
  }

  function displayTimestamp(value) {
    if (!value) {
      return EMPTY_VALUE;
    }

    const parsedValue = Date.parse(value);
    if (Number.isNaN(parsedValue)) {
      return value;
    }

    return formatDateTimeInApplicationZone(
      new Date(parsedValue),
      activeLocaleTag(),
      { dateStyle: 'medium', timeStyle: 'short' },
    );
  }
</script>

<!-- "Workspace & advanced" ends the page as one closed disclosure row whose
     rows open below it in the same group (webui/design.md -> Configuration
     page design requirement). -->
<section
  class="s-section agents-view__part agents-view__advanced"
  id="agent-detail-panel-details"
  aria-label={t('agents.storageDetails')}
>
  <div class="s-group">
    <DisclosureRow
      label={t('agents.storageDetails')}
      {summary}
      bind:open={expanded}
      attached={false}
      blockId="agent-detail-advanced-block"
      blockClass="s-group__block--list s-group__rows s-group__rows--flush"
    >
      {#if placementEditable}
        <AgentPlacementPanel {agent} {agents} onChanged={onPlacementChanged} />
      {/if}
      <div class="s-row">
        <div class="s-row-info">
          <label class="s-row-label" for="agent-id">
            {t('agents.form.id')}
          </label>
          <div class="s-row-desc" id="agent-id-help">
            {t('agents.form.idHelp')}
          </div>
          {#if formErrors.id}
            <p class="agents-view__row-error" id="agent-id-error" role="alert">
              {fieldError('id')}
            </p>
          {/if}
        </div>
        <div class="s-row-control agents-view__field-with-action">
          <TextField
            id="agent-id"
            invalid={Boolean(formErrors.id)}
            value={formValues.id}
            onInput={(next) => (formValues.id = next)}
            disabled={formMode === AGENT_FORM_MODE_EDIT}
            aria-required={formMode === AGENT_FORM_MODE_CREATE || undefined}
            aria-describedby={formErrors.id
              ? 'agent-id-help agent-id-error'
              : 'agent-id-help'}
          />
          {#if showLifecycleActions && formMode === AGENT_FORM_MODE_EDIT}
            <Button
              variant="tertiary"
              onClick={openRenameDialog}
              disabled={isSaving || isDeleting}
            >
              {t('agents.rename.action')}
            </Button>
          {/if}
        </div>
      </div>

      <div class="s-row s-row--stacked">
        <div class="s-row-info">
          <label class="s-row-label" for="agent-workspace">
            {t('agents.form.workspace')}
          </label>
          <div class="s-row-desc" id="agent-workspace-help">
            {formMode === AGENT_FORM_MODE_CREATE
              ? t('agents.form.workspaceAssignedByServer')
              : t('agents.form.workspaceEditableHelp')}
          </div>
          {#if formErrors.workspace}
            <p
              class="agents-view__row-error"
              id="agent-workspace-error"
              role="alert"
            >
              {fieldError('workspace')}
            </p>
          {/if}
        </div>
        <div class="agents-view__field-with-action">
          <PathField
            id="agent-workspace"
            mode="directory"
            projectShortcuts
            invalid={Boolean(formErrors.workspace)}
            value={formValues.workspace}
            onInput={(next) => (formValues.workspace = next)}
            disabled={formMode === AGENT_FORM_MODE_CREATE}
            aria-describedby={formErrors.workspace
              ? 'agent-workspace-help agent-workspace-error'
              : 'agent-workspace-help'}
          />
          {#if workspaceIsCustom}
            <Button
              variant="tertiary"
              class="agents-view__reset-inherit"
              disabled={isSaving || isDeleting}
              onClick={resetWorkspaceToDefault}
            >
              {t('agents.form.workspaceSetToDefault')}
            </Button>
          {/if}
        </div>
      </div>

      <div class="s-row s-row--compact">
        <div class="s-row-info">
          <div class="s-row-label">
            {t('agents.detail.sessionId')}
          </div>
        </div>
        <div
          class="s-row-control agents-view__meta-value agents-view__meta-value--mono"
        >
          {displayValue(agent?.current_session_id)}
        </div>
      </div>
      <div class="s-row s-row--compact">
        <div class="s-row-info">
          <div class="s-row-label">{t('agents.detail.created')}</div>
        </div>
        <div class="s-row-control agents-view__meta-value">
          {displayTimestamp(agent?.created_at)}
        </div>
      </div>
      <div class="s-row s-row--compact">
        <div class="s-row-info">
          <div class="s-row-label">{t('agents.detail.updated')}</div>
        </div>
        <div class="s-row-control agents-view__meta-value">
          {displayTimestamp(agent?.updated_at)}
        </div>
      </div>

      {#if showLifecycleActions && formMode === AGENT_FORM_MODE_EDIT}
        <div class="s-row s-row--compact">
          <div class="s-row-info">
            <div class="s-row-label">
              {t('agents.deleteTitle')}
            </div>
            <div class="s-row-desc">
              {canDeleteSelectedAgent
                ? t('agents.deleteDescription')
                : t('agents.deleteDisabledMinimum')}
            </div>
          </div>
          <div class="s-row-control">
            <Button
              variant="danger"
              disabled={isDeleting || !canDeleteSelectedAgent}
              onClick={deleteSelectedAgent}
            >
              {isDeleting ? t('common.loading') : t('agents.delete')}
            </Button>
          </div>
        </div>
      {/if}
    </DisclosureRow>
  </div>
</section>
