<script module>
  export const DEFAULTS_SECTIONS = [
    'tool_loading',
    'permission_rules',
    'compaction',
  ];
</script>

<script>
  import { onDestroy, tick, untrack } from 'svelte';
  import { getSettings } from '$lib/api.js';
  import { t } from '$lib/i18n.js';
  import SettingsDefaultsPanel from '../settings/SettingsDefaultsPanel.svelte';
  import SettingsCompactionPanel from '../settings/SettingsCompactionPanel.svelte';
  import SettingsToolLoadingPanel from '../settings/SettingsToolLoadingPanel.svelte';
  import InfoHint from '../ui/InfoHint.svelte';
  import SettingsPermissionRulesPanel from '../settings/SettingsPermissionRulesPanel.svelte';
  import SettingsRefuseApprovalsToggle from '../settings/SettingsRefuseApprovalsToggle.svelte';
  import SettingsAgentAccessPanel from '../settings/SettingsAgentAccessPanel.svelte';
  import Banner from '../ui/Banner.svelte';
  import Button from '../ui/Button.svelte';
  let {
    place,
    availableTools,
    catalogWarnings,
    modelsRefreshToken,
    onBack,
    onToast,
    loadAgents,
  } = $props();
  const sharedDefaultsOpen = $derived(Boolean(place));
  let sharedSettings = $state(null);
  let sharedSettingsError = $state('');
  let sharedSettingsLoading = $state(false);
  let sharedContent = $state(null);
  let defaultsRequestId = 0;
  let defaultsShowRequestId = 0;
  let destroyed = false;

  $effect(() => {
    const destination = place;
    if (destination) untrack(() => void showSharedDefaults(destination[1]));
  });
  onDestroy(() => {
    destroyed = true;
  });

  // Shows the shared defaults, scrolled to the section the place names (the
  // jump links inside the pane only scroll).
  async function showSharedDefaults(panelId) {
    const requestId = ++defaultsShowRequestId;
    if (!sharedSettings) await loadSharedSettings();
    await tick();
    if (destroyed || requestId !== defaultsShowRequestId || !sharedDefaultsOpen)
      return;
    if (DEFAULTS_SECTIONS.includes(panelId)) jumpToDefaultsSection(panelId);
    else sharedContent?.scrollTo?.({ top: 0 });
  }

  function jumpToDefaultsSection(panelId) {
    sharedContent
      ?.querySelector(`[data-settings-section="${panelId}"]`)
      ?.scrollIntoView?.({ block: 'start' });
  }

  async function loadSharedSettings() {
    const requestId = ++defaultsRequestId;
    sharedSettingsLoading = true;
    sharedSettingsError = '';
    try {
      const result = await getSettings();
      if (!destroyed && requestId === defaultsRequestId)
        sharedSettings = result;
    } catch (error) {
      if (!destroyed && requestId === defaultsRequestId)
        sharedSettingsError = error?.message || t('settings.loadError');
    } finally {
      if (!destroyed && requestId === defaultsRequestId)
        sharedSettingsLoading = false;
    }
  }

  function commitSharedAgentDefaults(nextSettings, fields) {
    // Each editor's response can predate a separate Shared defaults save.
    const agent = { ...sharedSettings.defaults?.agent };
    for (const field of fields)
      agent[field] = nextSettings.defaults?.agent?.[field];
    sharedSettings = {
      ...sharedSettings,
      defaults: { ...sharedSettings.defaults, agent },
    };
    void loadAgents({ showLoading: false });
  }

  function commitSharedCompaction(nextSettings) {
    sharedSettings = { ...sharedSettings, compaction: nextSettings.compaction };
    void loadAgents({ showLoading: false });
  }

  function sharedSettingsFailure(message) {
    if (message)
      onToast({
        title: t('errors.appError'),
        message,
        variant: 'error',
      });
  }
</script>

{#if sharedDefaultsOpen || sharedSettings}
  <div class="agent-shared-pane" hidden={!sharedDefaultsOpen}>
    <div
      class="agent-detail-scroll agent-shared-content page-scroll"
      bind:this={sharedContent}
    >
      <div class="management-header agent-shared-header">
        <div class="detail-top agent-shared-title">
          <div>
            <h2 class="detail-heading view-header__title">
              {t('agents.shared.title')}
            </h2>
            <p class="agent-shared-scope">
              {t('agents.shared.scope')}
            </p>
          </div>
          <Button variant="secondary" onClick={onBack}
            >{t('agents.shared.back')}</Button
          >
        </div>
        <nav
          class="agent-shared-jumps"
          aria-label={t('agents.shared.sections')}
        >
          <Button
            variant="tertiary"
            onClick={() => jumpToDefaultsSection('defaults')}
            >{t('agents.shared.modelTitle')}</Button
          >
          <Button
            variant="tertiary"
            onClick={() => jumpToDefaultsSection('tool_access')}
            >{t('agents.shared.toolAccessTitle')}</Button
          >
          <Button
            variant="tertiary"
            onClick={() => jumpToDefaultsSection('tool_loading')}
            >{t('agents.shared.toolLoadingTitle')}</Button
          >
          <Button
            variant="tertiary"
            onClick={() => jumpToDefaultsSection('permission_rules')}
            >{t('permissions.defaultsTitle')}</Button
          >
          <Button
            variant="tertiary"
            onClick={() => jumpToDefaultsSection('compaction')}
            >{t('settings.compaction.title')}</Button
          >
        </nav>
      </div>
      {#if sharedSettingsLoading}
        <Banner variant="neutral">{t('settings.loading')}</Banner>
      {:else if sharedSettingsError}
        <Banner variant="error"
          >{sharedSettingsError}<Button
            variant="secondary"
            onClick={loadSharedSettings}>{t('common.retry')}</Button
          ></Banner
        >
      {:else if sharedSettings}
        {@render catalogWarnings?.(true)}
        <section
          class="s-section"
          data-settings-section="defaults"
          aria-labelledby="agent-shared-model-title"
        >
          <header class="s-section__head">
            <h3 class="s-section__title" id="agent-shared-model-title">
              {t('agents.shared.modelTitle')}
            </h3>
            <InfoHint text={t('agents.shared.modelDescription')} />
          </header>
          <div class="s-section__body">
            <SettingsDefaultsPanel
              settings={sharedSettings}
              onCommit={(next) =>
                commitSharedAgentDefaults(next, [
                  'model',
                  'fallback_models',
                  'temperature',
                  'top_p',
                  'thinking_effort',
                ])}
              onError={sharedSettingsFailure}
              {modelsRefreshToken}
            />
          </div>
        </section>

        <section
          class="s-section"
          data-settings-section="tool_access"
          aria-labelledby="agent-shared-tool-access-title"
        >
          <header class="s-section__head">
            <h3 class="s-section__title" id="agent-shared-tool-access-title">
              {t('agents.shared.toolAccessTitle')}
            </h3>
            <InfoHint text={t('agents.shared.toolAccessDescription')} />
          </header>
          <div class="s-section__body">
            <SettingsAgentAccessPanel
              settings={sharedSettings}
              tools={availableTools}
              onCommit={(next) =>
                commitSharedAgentDefaults(next, [
                  'tool_access',
                  'allowed_skills',
                ])}
              onApplied={async (result) => {
                const count = Array.isArray(result?.updated)
                  ? result.updated.length
                  : 0;
                if (count > 0) {
                  onToast({
                    title:
                      count === 1
                        ? t('agents.shared.applyDoneOne')
                        : t('agents.shared.applyDoneMany', { count }),
                    variant: 'success',
                  });
                }
                await loadAgents();
              }}
              onError={sharedSettingsFailure}
            />
          </div>
        </section>

        <section
          class="s-section"
          data-settings-section="tool_loading"
          aria-labelledby="agent-shared-tool-loading-title"
        >
          <header class="s-section__head">
            <h3 class="s-section__title" id="agent-shared-tool-loading-title">
              {t('agents.shared.toolLoadingTitle')}
            </h3>
            <InfoHint text={t('agents.shared.toolLoadingDescription')} />
          </header>
          <div class="s-section__body">
            <SettingsToolLoadingPanel
              settings={sharedSettings}
              tools={availableTools}
              onCommit={(next) =>
                commitSharedAgentDefaults(next, ['tool_loading'])}
              onError={sharedSettingsFailure}
            />
          </div>
        </section>

        <section
          class="s-section"
          data-settings-section="permission_rules"
          aria-labelledby="agent-shared-permissions-title"
        >
          <header class="s-section__head">
            <h3 class="s-section__title" id="agent-shared-permissions-title">
              {t('permissions.defaultsTitle')}
            </h3>
            <InfoHint text={t('permissions.defaultsDescription')} />
          </header>
          <div class="s-section__body">
            <SettingsRefuseApprovalsToggle
              settings={sharedSettings}
              onCommit={(next) =>
                (sharedSettings = {
                  ...sharedSettings,
                  permissions: next.permissions,
                })}
              onError={sharedSettingsFailure}
            />
            <SettingsPermissionRulesPanel
              settings={sharedSettings}
              onCommit={(next) =>
                commitSharedAgentDefaults(next, ['permission_rules'])}
              onError={sharedSettingsFailure}
            />
          </div>
        </section>

        <section
          class="s-section"
          data-settings-section="compaction"
          aria-labelledby="agent-shared-compaction-title"
        >
          <header class="s-section__head">
            <h3 class="s-section__title" id="agent-shared-compaction-title">
              {t('settings.compaction.title')}
            </h3>
            <InfoHint text={t('agents.shared.compactionDescription')} />
          </header>
          <div id="agent-shared-compaction" class="s-section__body">
            <SettingsCompactionPanel
              settings={sharedSettings}
              onCommit={commitSharedCompaction}
              onError={sharedSettingsFailure}
              {modelsRefreshToken}
            />
          </div>
        </section>
      {/if}
    </div>
  </div>
{/if}
