<script>
  import { untrack } from 'svelte';
  import {
    clearSessionCeiling,
    getSessionPermissions,
    removeSessionGrants,
  } from '$lib/api.js';
  import { t } from '$lib/i18n.js';
  import { permissionProfileLabel } from '$lib/permissionRules.js';
  import { floatingHoverCard } from '$lib/tooltip.js';
  import Button from '../ui/Button.svelte';
  import ConfirmDialog from '../ui/ConfirmDialog.svelte';
  import InfoHint from '../ui/InfoHint.svelte';
  import Toggle from '../ui/Toggle.svelte';

  // The same picker serves drafts and existing Sessions. The Session settings
  // owner saves the profile, and remembers it for the Agent unless scoped here.
  let {
    agentAddress = '',
    agentName = '',
    sessionId = '',
    draftProfile,
    onSelectProfile,
    // A draft's choice whether its Runs refuse approvals without asking
    // (null: the Settings default); undefined for a Session.
    draftRefuseApprovals = undefined,
    // Saves that choice: true, false, or null for the Settings default.
    onSelectApprovals,
    onAgentAccess,
    // A draft's chosen Working Project (null: the Agent's Workspace);
    // undefined for a Session or a Team member, whose folder is known.
    workingProjectId = undefined,
    // Changes when the server may have changed the Agent or the Session.
    revision = '',
  } = $props();

  let summary = $state(null);
  // A clear action or the profile whose selection lifts inherited limits.
  let confirming = $state('');
  let reviewedCeiling = $state('');
  let clearing = $state(false);
  let clearError = $state('');
  let choosing = $state(false);
  const scopeControlId = $props.id();
  const approvalsControlId = `${scopeControlId}-approvals`;
  let savingApprovals = $state(false);
  let approvalsError = $state('');
  let sessionOnly = $state(false);
  let chooseError = $state('');
  let removingGrant = $state('');
  let grantError = $state('');
  let sequence = 0;

  let requestKey = $derived(
    JSON.stringify([
      agentAddress,
      sessionId,
      workingProjectId ?? '\u0000',
      draftProfile,
      revision,
    ]),
  );

  $effect(() => {
    const key = requestKey;
    untrack(() => void load(key));
    return () => {
      // A late reply must not read props from a removed Session or Agent.
      sequence += 1;
    };
  });

  async function load(key) {
    const ticket = ++sequence;
    if (!agentAddress) {
      summary = null;
      return;
    }
    try {
      const request = getSessionPermissions({
        agentId: agentAddress,
        sessionId,
        workingProjectId,
        ...(draftProfile ? { profile: draftProfile } : {}),
      });
      if (!sessionId) onAgentAccess?.(request);
      const response = await request;
      if (ticket !== sequence || key !== requestKey) return;
      summary = response;
    } catch {
      // Unknown limits show no mark; the Tools still enforce them.
      if (ticket === sequence && key === requestKey) {
        summary = null;
        if (!sessionId) onAgentAccess?.(null);
      }
    }
  }

  function errorText(error, fallback) {
    return typeof error?.message === 'string' && error.message.trim()
      ? error.message.trim()
      : fallback;
  }

  async function clearInherited() {
    clearing = true;
    clearError = '';
    try {
      await clearSessionCeiling({ agentId: agentAddress, sessionId });
      confirming = '';
      await load(requestKey);
    } catch (error) {
      clearError = errorText(error, t('permissions.session.clearFailed'));
    } finally {
      clearing = false;
    }
  }

  async function removeGrant(rule, folder, computer) {
    removingGrant = rule;
    grantError = '';
    try {
      await removeSessionGrants({
        agentId: agentAddress,
        sessionId,
        ...(folder
          ? { readFolder: folder, computerId: computer }
          : { rules: [rule] }),
      });
      await load(requestKey);
    } catch (error) {
      grantError = errorText(error, t('permissions.session.grantsFailed'));
    } finally {
      removingGrant = '';
    }
  }

  const DEFAULT_CHOICE = '';
  const RULES_CHOICE = 'rules';
  const FULL_ACCESS = 'full_access';

  function profileHint(profile) {
    if (profile.name === FULL_ACCESS)
      return t('permissions.session.fullAccessHint');
    if (profile.name === 'restricted')
      return t('permissions.session.restrictedHint');
    return profile.restricted
      ? t('permissions.session.customProfileHint')
      : t('permissions.session.fullAccessHint');
  }

  // The Session's choice: a profile name, older rules of its own, or the
  // Agent's default.
  let choice = $derived(
    summary?.session_profile
      ? `profile:${summary.session_profile}`
      : summary?.session_rules
        ? RULES_CHOICE
        : DEFAULT_CHOICE,
  );
  let profiles = $derived(summary?.profiles ?? []);
  let missingProfile = $derived(
    summary?.session_profile &&
      !profiles.some(({ name }) => name === summary.session_profile)
      ? summary.session_profile
      : '',
  );
  let restricted = $derived(Boolean(summary?.restricted));
  // The name on the lock: what the Session uses. Full Access under inherited
  // limits is no full access, so the lock then says Restricted.
  let accessLabel = $derived.by(() => {
    if (!summary) return '';
    let name = summary.session_profile ?? null;
    if (!name && summary.session_rules)
      return t('permissions.session.customRules');
    name ??= summary.agent_profile;
    if (!name || (name === FULL_ACCESS && restricted))
      return restricted
        ? t('permissions.session.badge')
        : permissionProfileLabel(FULL_ACCESS);
    return permissionProfileLabel(name);
  });

  function choose(value) {
    if (choosing) return;
    const profile = value.slice('profile:'.length);
    chooseError = '';
    // Full access also removes the limits the Session inherited.
    if (
      profiles.some((item) => item.name === profile && !item.restricted) &&
      summary?.stored_ceiling
    ) {
      confirming = value;
      reviewedCeiling = summary.ceiling_revision;
      return;
    }
    void applyAccess(value);
  }

  async function applyAccess(value) {
    choosing = true;
    clearError = '';
    try {
      const saved = await onSelectProfile(
        value === DEFAULT_CHOICE ? null : value.slice('profile:'.length),
        value === DEFAULT_CHOICE ||
          sessionOnly ||
          Boolean(summary?.session_only),
        ...(sessionId ? [confirming ? reviewedCeiling : ''] : []),
        ...(value === DEFAULT_CHOICE && sessionId ? [summary.agent_rules] : []),
      );
      if (!saved) {
        confirming = '';
        await load(requestKey);
        throw new Error(t('permissions.session.accessFailed'));
      }
      confirming = '';
      await load(requestKey);
    } catch (error) {
      const message = errorText(error, t('permissions.session.accessFailed'));
      if (confirming) clearError = message;
      else chooseError = message;
    } finally {
      choosing = false;
    }
  }

  // Whether approval requests are refused at once: the Session's or the
  // draft's own choice, else the Settings default.
  let refusesApprovals = $derived(
    Boolean(
      (sessionId ? summary?.session_refuse_approvals : draftRefuseApprovals) ??
      summary?.refuse_approvals_default,
    ),
  );

  async function chooseApprovals(refuse) {
    if (savingApprovals || !onSelectApprovals) return;
    savingApprovals = true;
    approvalsError = '';
    try {
      // The Settings default value is stored as no choice, so a later change
      // of the default reaches this Session too.
      await onSelectApprovals(
        refuse === Boolean(summary?.refuse_approvals_default) ? null : refuse,
      );
      await load(requestKey);
    } catch (error) {
      approvalsError = errorText(
        error,
        t('permissions.session.refuseApprovalsFailed'),
      );
    } finally {
      savingApprovals = false;
    }
  }

  function cancelConfirm() {
    if (clearing || choosing) return;
    confirming = '';
    clearError = '';
  }

  const SCRATCH = '{scratch}';
  const SEPARATOR = ', ';

  // A row's value as items: the folders or rules of a list (`mono`), or one
  // word for no limit or nothing. The rules keep `{scratch}`, the
  // conversation's scratch area, which has no folder before a Run creates it:
  // it reads as a name, and a rule below it is explained under the rows.
  function listed(values, anything) {
    if (values === null || values === undefined) return [{ text: anything }];
    if (values.length === 0)
      return [{ text: t('permissions.preview.nothing') }];
    return values.map((value) =>
      value === SCRATCH
        ? { text: t('permissions.session.scratch') }
        : { text: value, mono: true },
    );
  }

  function codes(values) {
    return values.map((value) => ({ text: value, mono: true }));
  }

  const SOURCE_LABELS = {
    agent: () => t('permissions.session.source.agent'),
    parent: () => t('permissions.session.source.parent'),
    extension: () => t('permissions.session.source.extension'),
    cron: () => t('permissions.session.source.cron'),
  };

  function sourceLabel(source) {
    return (
      SOURCE_LABELS[source] ?? (() => t('permissions.session.source.other'))
    )();
  }

  function layerRows(layer, withHeading) {
    const rows = [];
    if (withHeading) rows.push({ label: sourceLabel(layer.source), items: [] });
    if (layer.workdir) {
      rows.push({
        label: t('permissions.session.workdir'),
        items: codes([layer.workdir]),
      });
    }
    rows.push(
      {
        label: t('permissions.preview.read'),
        items: listed(layer.read, t('permissions.preview.anywhere')),
      },
      {
        label: t('permissions.preview.write'),
        items: listed(layer.write, t('permissions.preview.anywhere')),
      },
      {
        label: t('permissions.preview.commands'),
        items: listed(layer.commands, t('permissions.preview.anyCommand')),
      },
      {
        label: t('permissions.preview.web'),
        items: listed(layer.web, t('permissions.preview.anySite')),
      },
    );
    if ((layer.deny ?? []).length > 0) {
      rows.push({
        label: t('permissions.preview.deny'),
        items: codes(layer.deny),
      });
    }
    if ((layer.inactive ?? []).length > 0) {
      rows.push({
        label: t('permissions.preview.inactive'),
        items: codes(layer.inactive),
      });
    }
    return rows;
  }

  let layers = $derived(restricted ? (summary?.layers ?? []) : []);
  // A source heading only separates several sets of limits.
  let rows = $derived(
    layers.flatMap((layer) => layerRows(layer, layers.length > 1)),
  );
  // Limits the Session inherited, one line each in the card.
  let inherited = $derived(layers.filter(({ source }) => source !== 'agent'));
  // A folder or rule below the scratch area still names `{scratch}`.
  let namesScratch = $derived(
    rows.some((row) =>
      row.items.some((item) => item.mono && item.text.includes(SCRATCH)),
    ),
  );
  let clearable = $derived(
    Boolean(restricted && summary?.stored_ceiling && sessionId),
  );
  let grants = $derived(
    sessionId
      ? [
          ...(summary?.session_grants ?? []).map((rule) => ({ rule })),
          ...(summary?.session_read_folders ?? []).map(
            ({ folder, computer_id: computer }) => ({
              rule: t('permissions.session.readFolder', { folder, computer }),
              folder,
              computer,
            }),
          ),
        ]
      : [],
  );
</script>

{#snippet option(value, label, hint, disabled = false)}
  <button
    type="button"
    role="radio"
    class="session-permissions-card__choice"
    aria-checked={choice === value ||
      (choice === DEFAULT_CHOICE &&
        value === `profile:${summary?.agent_profile}`) ||
      (value === 'missing' && Boolean(missingProfile))}
    disabled={choosing || disabled}
    onclick={() => choose(value)}
    data-access-choice={value || 'agent'}
  >
    <span class="session-permissions-card__radio" aria-hidden="true"></span>
    <span class="session-permissions-card__choice-text">
      <span class="session-permissions-card__choice-label">{label}</span>
      {#if hint}
        <span class="session-permissions-card__choice-hint">{hint}</span>
      {/if}
    </span>
  </button>
{/snippet}

{#if summary}
  <span class="session-permissions-anchor">
    <button
      type="button"
      class="session-permissions"
      class:session-permissions--full={!restricted}
      onpointerenter={() => void load(requestKey)}
      onfocus={() => void load(requestKey)}
      aria-label={t('permissions.session.badgeLabel', { access: accessLabel })}
      data-session-permissions={restricted ? 'restricted' : 'full'}
    >
      <svg
        class="session-permissions__icon"
        viewBox="0 0 16 16"
        width="16"
        height="16"
        aria-hidden="true"
      >
        <!-- Two silhouettes, not one with a small gap: a solid closed lock,
             and an outlined one with its shackle swung out to the side. -->
        {#if restricted}
          <path d="M5.2 6.5V4.6a2.8 2.8 0 0 1 5.6 0v1.9" />
          <path
            class="session-permissions__icon-body"
            fill-rule="evenodd"
            d="M4.75 6.3h6.5a2.25 2.25 0 0 1 2.25 2.25v3.7a2.25 2.25 0 0 1-2.25 2.25h-6.5a2.25 2.25 0 0 1-2.25-2.25v-3.7A2.25 2.25 0 0 1 4.75 6.3zM8 8.7a1.15 1.15 0 0 0-.6 2.13v1.07a.6.6 0 0 0 1.2 0v-1.07A1.15 1.15 0 0 0 8 8.7z"
          />
        {:else}
          <path d="M8.25 7V4.6a2.8 2.8 0 0 1 5.6 0v1.9" />
          <rect x="1.5" y="7" width="9" height="7" rx="1.75" />
        {/if}
      </svg>
    </button>
    <div
      class="floating-card session-permissions-card"
      use:floatingHoverCard={{ openOnPress: true }}
      data-session-permissions-card
    >
      <div class="session-permissions-card__title">
        {sessionOnly || summary.session_only
          ? t('permissions.session.access')
          : t('permissions.session.agentAccess', {
              agent: agentName || agentAddress,
            })}
        <InfoHint
          text={summary.session_only || sessionOnly
            ? t('permissions.session.accessHelp')
            : t('permissions.session.agentAccessHelp')}
        />
      </div>

      {#if !summary.session_only}
        <label class="session-permissions-card__scope" for={scopeControlId}>
          <Toggle
            id={scopeControlId}
            size="sm"
            checked={sessionOnly}
            onChange={(checked) => (sessionOnly = checked)}
            disabled={choosing}
          />
          {t('permissions.session.only')}
        </label>
      {/if}
      <div
        class="session-permissions-card__choices"
        role="radiogroup"
        aria-label={t('permissions.session.access')}
        data-session-access
      >
        {#if summary.agent_rules || (!summary.agent_profile && choice === DEFAULT_CHOICE)}
          {@render option(
            DEFAULT_CHOICE,
            t('permissions.session.useAgentRules'),
            '',
            choice === DEFAULT_CHOICE,
          )}
        {/if}
        {#each profiles as profile (profile.name)}
          {@render option(
            `profile:${profile.name}`,
            permissionProfileLabel(profile.name),
            profile.name === summary.agent_profile
              ? t('permissions.session.defaultHint', {
                  hint: profileHint(profile),
                })
              : profileHint(profile),
          )}
        {/each}
        {#if missingProfile}
          {@render option(
            'missing',
            t('permissions.profile.missing', { name: missingProfile }),
            '',
            true,
          )}
        {/if}
        {#if choice === RULES_CHOICE}
          {@render option(
            RULES_CHOICE,
            t('permissions.session.customRules'),
            '',
            true,
          )}
        {/if}
      </div>
      {#if restricted && onSelectApprovals}
        <label
          class="session-permissions-card__scope session-permissions-card__approvals"
          for={approvalsControlId}
        >
          <Toggle
            id={approvalsControlId}
            size="sm"
            checked={refusesApprovals}
            onChange={(checked) => void chooseApprovals(checked)}
            disabled={savingApprovals}
          />
          {t('permissions.session.refuseApprovals')}
          <InfoHint text={t('permissions.session.refuseApprovalsHelp')} />
        </label>
        {#if approvalsError}
          <p class="session-permissions-card__error" role="alert">
            {approvalsError}
          </p>
        {/if}
      {/if}
      {#if summary.session_profile_error}
        <p class="session-permissions-card__error" role="alert">
          {summary.session_profile_error}
        </p>
      {/if}
      {#if chooseError}
        <p class="session-permissions-card__error" role="alert">
          {chooseError}
        </p>
      {/if}

      {#if inherited.length > 0}
        <div class="session-permissions-card__inherited" data-session-inherited>
          {#each inherited as layer, index (index)}
            <p>{sourceLabel(layer.source)}</p>
          {/each}
          {#if clearable}
            <Button
              variant="tertiary"
              class="session-permissions-card__action"
              onClick={() => (confirming = 'clear')}
            >
              {t('permissions.session.clear')}
            </Button>
          {/if}
        </div>
      {/if}

      {#if rows.length > 0 || grants.length > 0}
        <details
          class="session-permissions-card__details"
          data-session-permissions-details
        >
          <summary>
            {grants.length > 0
              ? t('permissions.session.detailsWithGrants', {
                  count: grants.length,
                })
              : t('permissions.session.details')}
          </summary>
          <!-- Only the details scroll: the choice stays in view on a short
               window. -->
          <div class="session-permissions-card__body">
            {#if rows.length > 0}
              <dl class="app-tooltip__rows">
                {#each rows as row, index (index)}
                  <dt class="app-tooltip__label">{row.label}</dt>
                  <dd class="app-tooltip__value">
                    {#each row.items as item, position (position)}
                      {#if position > 0}{SEPARATOR}{/if}<span
                        class:app-tooltip__mono={item.mono}>{item.text}</span
                      >
                    {/each}
                  </dd>
                {/each}
              </dl>
              {#if namesScratch}
                <p class="session-permissions-card__note">
                  {t('permissions.preview.scratch', { scratch: SCRATCH })}
                </p>
              {/if}
            {/if}
            {#if grants.length > 0}
              <div class="session-permissions-card__grants" data-session-grants>
                <div class="session-permissions-card__label">
                  {t('permissions.session.grants')}
                  <InfoHint text={t('permissions.session.grantsHelp')} />
                </div>
                <ul>
                  {#each grants as { rule, folder, computer } (rule)}
                    <li>
                      <span class="app-tooltip__mono">{rule}</span>
                      <Button
                        variant="tertiary"
                        icon
                        class="session-permissions-card__remove"
                        loading={removingGrant === rule}
                        disabled={Boolean(removingGrant)}
                        tooltip={t('permissions.session.grantRemove')}
                        ariaLabel={t('permissions.session.grantRemoveRule', {
                          rule,
                        })}
                        onClick={() => removeGrant(rule, folder, computer)}
                      >
                        <svg
                          viewBox="0 0 16 16"
                          width="12"
                          height="12"
                          aria-hidden="true"
                        >
                          <path d="m4 4 8 8M12 4l-8 8" />
                        </svg>
                      </Button>
                    </li>
                  {/each}
                </ul>
                {#if grantError}
                  <p class="session-permissions-card__error" role="alert">
                    {grantError}
                  </p>
                {/if}
              </div>
            {/if}
            {#if restricted}
              <p class="session-permissions-card__note">
                {t('permissions.limits')}
                <InfoHint text={t('permissions.limitsHelp')} />
              </p>
            {/if}
          </div>
        </details>
      {/if}
    </div>
  </span>
{/if}

{#if confirming === 'clear'}
  <ConfirmDialog
    title={t('permissions.session.clearTitle')}
    body={t('permissions.session.clearText')}
    confirmLabel={t('permissions.session.clearConfirm')}
    busy={clearing}
    error={clearError}
    onConfirm={clearInherited}
    onCancel={cancelConfirm}
  />
{:else if confirming.startsWith('profile:')}
  <ConfirmDialog
    title={t('permissions.session.fullConfirmTitle')}
    body={t('permissions.session.fullConfirmText')}
    confirmLabel={t('permissions.session.fullConfirm')}
    busy={choosing}
    error={clearError}
    onConfirm={() => applyAccess(confirming)}
    onCancel={cancelConfirm}
  />
{/if}

<style>
  .session-permissions-anchor {
    display: inline-flex;
    flex-shrink: 0;
  }
  .session-permissions {
    display: inline-flex;
    flex-shrink: 0;
    align-items: center;
    justify-content: center;
    width: 26px;
    height: 26px;
    padding: 0;
    border: 1px solid transparent;
    border-radius: var(--r-md);
    color: var(--amber);
    background: transparent;
    font: inherit;
    font-size: var(--fs-label-sm);
    cursor: default;
  }
  .session-permissions--full {
    color: var(--text-lo);
  }
  button.session-permissions:hover,
  button.session-permissions:focus-visible {
    background: var(--surface-3);
  }
  button.session-permissions:focus-visible {
    box-shadow: var(--field-focus-ring);
    outline: none;
  }
  .session-permissions__icon {
    flex-shrink: 0;
    fill: none;
    stroke: currentColor;
    stroke-linecap: round;
    stroke-linejoin: round;
    stroke-width: 1.4;
  }
  .session-permissions__icon-body {
    fill: currentColor;
    stroke: none;
  }
  /* The card on the shared floating card (styles/app/hints.css), portaled to
     <body>; the detail rows use the details-card styles of the quick tooltip. */
  .session-permissions-card.floating-card {
    display: flex;
    flex-direction: column;
    width: min(320px, calc(100vw - 16px));
    max-width: min(320px, calc(100vw - 16px));
    max-height: min(520px, calc(100vh - 16px));
    overflow: hidden;
    font-size: var(--fs-label-sm);
    line-height: 1.4;
    user-select: text;
  }
  .session-permissions-card__title {
    flex-shrink: 0;
    margin-bottom: 6px;
    color: var(--text-hi);
    font-weight: 600;
  }
  .session-permissions-card__title :global(.info-hint),
  .session-permissions-card__label :global(.info-hint),
  .session-permissions-card__note :global(.info-hint) {
    margin-left: 2px;
    vertical-align: -3px;
  }
  .session-permissions-card__choices {
    display: grid;
    flex-shrink: 0;
    gap: 2px;
  }
  .session-permissions-card__choice {
    display: flex;
    gap: 8px;
    align-items: flex-start;
    width: 100%;
    padding: 5px 6px;
    border: 0;
    border-radius: var(--r-md);
    color: var(--text-lo);
    background: transparent;
    font: inherit;
    text-align: left;
    cursor: pointer;
  }
  .session-permissions-card__choice:hover:not(:disabled) {
    background: var(--surface-3);
  }
  .session-permissions-card__choice:focus-visible {
    box-shadow: var(--field-focus-ring);
    outline: none;
  }
  .session-permissions-card__choice:disabled {
    cursor: default;
  }
  .session-permissions-card__choice[aria-checked='true'] {
    color: var(--text-hi);
  }
  .session-permissions-card__radio {
    flex-shrink: 0;
    width: 12px;
    height: 12px;
    margin-top: 2px;
    border: 1px solid var(--border-2);
    border-radius: 50%;
  }
  .session-permissions-card__choice[aria-checked='true']
    .session-permissions-card__radio {
    border: 4px solid var(--accent);
  }
  .session-permissions-card__choice-text {
    display: grid;
    min-width: 0;
  }
  .session-permissions-card__choice-hint {
    color: var(--text-lo);
  }
  .session-permissions-card__scope {
    display: flex;
    align-items: center;
    gap: 6px;
    margin-bottom: 5px;
    color: var(--text-med);
  }
  .session-permissions-card__approvals {
    margin: 8px 0 0;
  }
  .session-permissions-card__inherited {
    flex-shrink: 0;
    margin-top: 8px;
    padding-top: 7px;
    border-top: 1px solid var(--border-2);
    color: var(--amber);
  }
  .session-permissions-card__inherited p {
    margin: 0;
  }
  .session-permissions-card__details {
    display: flex;
    flex: 0 1 auto;
    flex-direction: column;
    min-height: 0;
    margin-top: 8px;
    padding-top: 7px;
    border-top: 1px solid var(--border-2);
  }
  .session-permissions-card__details summary {
    color: var(--text-lo);
    cursor: pointer;
  }
  .session-permissions-card__details summary:hover {
    color: var(--text-hi);
  }
  .session-permissions-card__body {
    min-height: 0;
    margin-top: 6px;
    overflow-y: auto;
    overscroll-behavior: contain;
  }
  .session-permissions-card__note {
    margin: 6px 0 0;
    color: var(--text-lo);
  }
  .session-permissions-card__label {
    color: var(--text-lo);
  }
  .session-permissions-card__grants {
    margin-top: 8px;
  }
  .session-permissions-card__grants ul {
    display: grid;
    gap: 2px;
    margin: 4px 0 0;
    padding: 0;
    list-style: none;
  }
  .session-permissions-card__grants li {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 6px;
    overflow-wrap: anywhere;
  }
  .session-permissions-card__error {
    margin: 4px 0 0;
    color: var(--red);
  }
</style>
