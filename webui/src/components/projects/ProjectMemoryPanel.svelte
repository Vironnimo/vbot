<script>
  import MemoryEntriesEditor from '../memory/MemoryEntriesEditor.svelte';

  let { projectId, enabled, refreshToken = 0, onToast = () => {} } = $props();
</script>

<!-- The Project's Memory entries row in the Memory group of Instructions &
     Memory (ProjectContextPanel), under the row that turns them on. -->
<MemoryEntriesEditor
  {projectId}
  scopes={['project']}
  activeScopes={enabled ? ['project'] : []}
  {refreshToken}
  onToast={(title, variant = 'success') => onToast({ title, variant })}
/>
