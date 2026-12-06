<script>
  import { t } from '$lib/i18n.js';
  import InfoHint from '../ui/InfoHint.svelte';
  import Toggle from '../ui/Toggle.svelte';
  import MemoryEntriesEditor from '../memory/MemoryEntriesEditor.svelte';

  let {
    projectId,
    enabled,
    onEnabledChange,
    refreshToken = 0,
    onToast = () => {},
  } = $props();
</script>

<!-- Rows of the Project's Instructions & Memory group (ProjectContextPanel). -->
<div class="s-row s-row--compact">
  <div class="s-row-info">
    <div class="s-row-label">
      {t('memory.projectEnabled')}
      <InfoHint text={t('memory.projectEnabledHelp')} />
    </div>
  </div>
  <div class="s-row-control">
    <Toggle
      checked={enabled}
      ariaLabel={t('memory.projectEnabled')}
      onChange={onEnabledChange}
    />
  </div>
</div>
<MemoryEntriesEditor
  {projectId}
  scopes={['project']}
  activeScopes={enabled ? ['project'] : []}
  {refreshToken}
  onToast={(title) => onToast({ title, variant: 'success' })}
/>
