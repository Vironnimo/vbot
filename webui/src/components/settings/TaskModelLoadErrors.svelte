<script>
  import { t } from '$lib/i18n.js';
  import Banner from '../ui/Banner.svelte';
  import Button from '../ui/Button.svelte';

  let { editor, row } = $props();
</script>

{#each editor.loadErrors(row.taskType) as error (error.key)}
  <Banner variant="error" role="alert">
    <span>{row.title()} · {error.message}</span>
    <Button variant="tertiary" onClick={error.retry}>{t('common.retry')}</Button
    >
  </Banner>
{/each}
