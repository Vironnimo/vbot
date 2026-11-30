<script>
  import { t } from '$lib/i18n.js';
  import FormField from './FormField.svelte';
  import TextField from './TextField.svelte';

  const id = $props.id();
  let { value, onChange, disabled = false } = $props();
</script>

<FormField
  controlId={`${id}-host`}
  label={t('computers.sshHost')}
  help={t('computers.sshHostHelp')}
>
  {#snippet children({ controlId, describedBy })}
    <TextField
      id={controlId}
      aria-describedby={describedBy}
      variant="modal"
      code
      value={value.host}
      {disabled}
      required
      onInput={(host) => onChange({ ...value, host })}
    />
  {/snippet}
</FormField>
<FormField
  controlId={`${id}-path`}
  label={t('computers.sshDirectory')}
  help={t('computers.sshPathHelp')}
>
  {#snippet children({ controlId, describedBy })}
    <TextField
      id={controlId}
      aria-describedby={describedBy}
      variant="modal"
      code
      value={value.path}
      {disabled}
      required
      placeholder={t('computers.sshPathPlaceholder')}
      onInput={(path) => onChange({ ...value, path })}
    />
  {/snippet}
</FormField>
<p class="form-field__help">{t('computers.sshAccessHelp')}</p>
