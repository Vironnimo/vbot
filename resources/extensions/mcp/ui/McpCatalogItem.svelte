<script>
  import { t } from '@vbot/extension-sdk/lib/i18n.js';
  import Banner from '@vbot/extension-sdk/ui/Banner.svelte';
  import Button from '@vbot/extension-sdk/ui/Button.svelte';
  import TextField from '@vbot/extension-sdk/ui/TextField.svelte';

  let { kind, item, itemKey, inspector, enabled, controller } = $props();
  const id = $props.id();
  let uri = $state('');
  let values = $state([]);
  let args = $derived(kind === 'prompt' ? (item.arguments ?? []) : []);
  let preview = $derived(
    inspector.preview?.key === itemKey ? inspector.preview : null,
  );
  let pending = $derived(Boolean(inspector.preview?.loading));
  let allowed = $derived(
    enabled && inspector.data.agent_access?.allowed && item.allowed === true,
  );
  let ready = $derived(
    kind === 'template'
      ? uri.trim() && !/[{}]/.test(uri)
      : args.every((arg, i) => !arg.required || values[i]?.trim()),
  );

  function read() {
    if (!allowed || !ready || pending) return;
    const inputs =
      kind === 'prompt'
        ? {
            name: item.name,
            arguments: Object.fromEntries(
              args.flatMap((arg, i) =>
                values[i] ? [[arg.name, values[i]]] : [],
              ),
            ),
          }
        : { uri: kind === 'resource' ? item.uri : uri.trim() };
    void controller.readItem(itemKey, kind, inputs);
  }
</script>

<li class="mcp-inspector__item">
  <strong>{item.title || item.name}</strong>
  {#if item.title && item.name !== item.title}<code>{item.name}</code>{/if}
  {#if item.description}<p>{item.description}</p>{/if}
  {#if kind !== 'prompt'}
    <code>{item.uriTemplate ?? item.uri}</code>
    {#if item.mimeType}<small>{item.mimeType}</small>{/if}
  {/if}
  {#if kind === 'template'}
    <label for={id}>{t('mcp.resourceUri')}</label>
    <TextField
      {id}
      code
      disabled={!allowed || pending}
      placeholder={item.uriTemplate}
      value={uri}
      onInput={(value) => {
        uri = value;
      }}
    />
    <small>{t('mcp.templateHelp')}</small>
  {/if}
  {#each args as arg, index (index)}
    <label for={id + '-' + index}
      >{arg.required
        ? t('mcp.requiredArgument', { name: arg.name })
        : arg.name}</label
    >
    {#if arg.description}<small>{arg.description}</small>{/if}
    <TextField
      id={id + '-' + index}
      disabled={!allowed || pending}
      value={values[index] ?? ''}
      onInput={(value) => {
        values[index] = value;
      }}
    />
  {/each}
  <div class="mcp-actions">
    {#if item.allowed === false}<span>{t('mcp.toolDenied')}</span>{/if}
    <Button
      variant="secondary"
      disabled={!allowed || !ready || pending}
      onClick={read}
    >
      {kind === 'prompt' ? t('mcp.fetchPrompt') : t('mcp.readResource')}
    </Button>
    {#if preview?.loading}
      <span role="status">{t('mcp.reading')}</span>
      <Button
        variant="tertiary"
        disabled={!preview.jobId}
        onClick={controller.cancelRead}
      >
        {t('common.cancel')}
      </Button>
    {/if}
  </div>
  {#if preview?.error}
    <Banner variant="error" role="alert">{preview.error}</Banner>
  {:else if preview?.result}
    {@const result = preview.result.value ?? preview.result}
    <strong>{t('mcp.readResult')}</strong>
    <small>{t('mcp.externalContent', { server: inspector.id })}</small>
    {@const parts = kind === 'prompt' ? result.messages : result.contents}
    {#if Array.isArray(parts) && parts.length}
      {#each parts as part, index (index)}
        {#if part.role || part.uri}<strong>{part.role || part.uri}</strong>{/if}
        <pre class="mcp-guidance">{part.content?.text ??
            part.text ??
            JSON.stringify(part, null, 2)}</pre>
      {/each}
    {:else}
      <pre class="mcp-guidance">{JSON.stringify(result, null, 2)}</pre>
    {/if}
  {/if}
</li>
