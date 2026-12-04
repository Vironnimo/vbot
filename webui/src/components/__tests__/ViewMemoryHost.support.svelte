<script>
  import { provideViewMemory } from '../../lib/viewMemory.svelte.js';

  // Mounts a view under an App view memory the test keeps across mounts.
  let { component: Component, componentProps = {}, memory } = $props();
  // svelte-ignore state_referenced_locally
  provideViewMemory(memory);
</script>

<Component {...componentProps} />
