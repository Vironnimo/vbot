<script>
  import MemoryEntriesEditor from '../memory/MemoryEntriesEditor.svelte';

  let { projectId, enabled, refreshToken = 0, onToast = () => {} } = $props();
</script>

<!-- The Project's Memory entries under Instructions & Memory
     (ProjectContextPanel); the Project Memory tile above turns them on. -->
<div class="s-group projects-memory-group">
  <MemoryEntriesEditor
    {projectId}
    scopes={['project']}
    activeScopes={enabled ? ['project'] : []}
    {refreshToken}
    onToast={(title) => onToast({ title, variant: 'success' })}
  />
</div>
